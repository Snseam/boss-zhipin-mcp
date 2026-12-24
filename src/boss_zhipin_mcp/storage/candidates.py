"""Candidate database — persistent storage for all searched candidates."""

import asyncio
import hashlib
import json
import logging
import os
import secrets
from bisect import bisect_right
from datetime import date, datetime
from functools import lru_cache
from itertools import islice
from threading import Event, Lock
from time import monotonic

from .backend import (
    DatabaseChanged,
    FileStore,
    SnapshotStore,
    WriteRejected,
    WriteUnconfirmed,
    cancellation,
    check_active,
    check_revision,
    revision,
)
from .sync import CursorExpired, parse_cursor, validate_sync

log = logging.getLogger("boss-candidate-db")

# Fields to persist from search results
_CANDIDATE_FIELDS = (
    "expectId",
    "name",
    "age",
    "experience",
    "education",
    "salary",
    "company",
    "title",
    "school",
    "major",
    "skills",
    "jobStatus",
    "expectCity",
    "fullText",
    "geekId",
    "lid",
    "jid",
)
_JSON_ENCODE = json.JSONEncoder(
    ensure_ascii=False, allow_nan=False, separators=(",", ":")
).encode
_STANDARD_TOP_KEYS = frozenset(("version", "candidates", "sync"))


@lru_cache(maxsize=4096)
def _parse_date(value: str):
    if len(value) != 10:
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.isoformat() == value else None


def _date(value):
    return _parse_date(value) if isinstance(value, str) else None


def _selector(expect_ids, status, before_date):
    if sum(arg is not None for arg in (expect_ids, status, before_date)) != 1:
        raise ValueError("请只提供一项删除条件：expect_ids、status 或 before_date。")
    if expect_ids is not None:
        if not expect_ids or any(
            not eid.strip() or eid != eid.strip() for eid in expect_ids
        ):
            raise ValueError("请提供非空 ID 列表，ID 不能为空或包含首尾空格。")
        return "expect_ids", frozenset(expect_ids)
    if status is not None:
        if not status.strip() or status != status.strip():
            raise ValueError("请指定非空状态，去掉首尾空格。")
        return "status", status
    cutoff = _date(before_date)
    if not cutoff:
        raise ValueError("日期无效，请使用真实的 YYYY-MM-DD 日期。")
    return "before_date", cutoff


class InvalidPreview(ValueError):
    pass


def read_legacy(path):
    try:
        with open(path, encoding="utf-8") as stream:
            data = json.load(stream)
        ids = data.get("ids") if isinstance(data, dict) else None
        if not isinstance(ids, list) or not all(
            type(eid) in (int, str) and str(eid).strip() for eid in ids
        ):
            raise ValueError("Invalid legacy candidate identifiers")
        return {str(eid) for eid in ids}
    except (ValueError, OSError) as exc:
        raise OSError("旧去重库无效或无法读取，请先检查原文件和备份。") from exc


def _validate_row(eid, row):
    if not eid.strip() or not isinstance(row, dict):
        raise ValueError("候选人编号与记录不匹配，请检查数据库备份。")
    expect_id = row.get("expectId", "")
    if expect_id != eid and str(expect_id) != eid:
        raise ValueError("候选人编号与记录不匹配，请检查数据库备份。")


def validate_database(data):
    if not isinstance(data, dict) or not isinstance(data.get("candidates"), dict):
        raise TypeError("候选人库结构无效，请检查文件或恢复备份。")
    rows = data["candidates"]
    for eid, row in rows.items():
        _validate_row(eid, row)
    if "sync" in data:
        validate_sync(data["sync"], rows)


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("候选人库包含重复字段，请核对备份。")
    return result


def decode_snapshot(data):
    try:
        parsed = json.loads(data, object_pairs_hook=_unique_fields)
        validate_database(parsed)
        return parsed
    except (ValueError, TypeError, RecursionError) as exc:
        raise OSError("候选人库无法解析，请运行 --check 并核对备份。") from exc


def _encode_row(eid, row):
    return b"," + (_JSON_ENCODE(eid) + ":" + _JSON_ENCODE(row)).encode()


def _encode_change(eid, pair):
    return b"," + f"{_JSON_ENCODE(eid)}:[{pair[0]},{pair[1]}]".encode()


def _encode_sync_prefix(sync):
    meta = {k: v for k, v in sync.items() if k != "changes"}
    return _JSON_ENCODE(meta).encode()[:-1] + b',"changes":{'


def _append_comma_entries(parts, entries):
    if entries:
        it = iter(entries.values())
        parts.append(next(it)[1:])
        parts.extend(it)


def _merge_changes(created_span, updated_span, start, limit):
    created_idx, ci, c_end = created_span
    updated_idx, ui, u_end = updated_span
    collected = []
    target = limit + 1
    while len(collected) < target:
        while ui < u_end and updated_idx[ui][2] > start:
            ui += 1
        has_c = ci < c_end
        has_u = ui < u_end
        if not has_c and not has_u:
            break
        if has_c and (not has_u or created_idx[ci][0] < updated_idx[ui][0]):
            key, eid = created_idx[ci]
            collected.append((key, eid, "added"))
            ci += 1
        else:
            key, eid, _ = updated_idx[ui]
            collected.append((key, eid, "updated"))
            ui += 1
    return collected


class CandidateDB:
    def __init__(
        self, db_path: str | os.PathLike | SnapshotStore, legacy_dedup_path=None
    ):
        self.store = (
            FileStore(db_path) if isinstance(db_path, (str, os.PathLike)) else db_path
        )
        self._preview = self._revision = self._read_stamp = self._state = None
        self._trusted = False
        self._row_bytes: dict[str, bytes] | None = None
        self._chg_bytes: dict[str, bytes] | None = None
        self._dirty_rows: set[str] = set()
        self._dirty_changes: set[str] = set()
        self._stats_cache = None
        self._status_index = None
        self._change_index = None
        self._queue = asyncio.Lock()
        self._lock = Lock()
        if isinstance(self.store, FileStore):
            self.refresh()
            if (
                self._revision is None
                and legacy_dedup_path
                and os.path.exists(legacy_dedup_path)
            ):
                self._migrate_legacy(legacy_dedup_path)

    def _reset_caches(self):
        self._row_bytes = None
        self._chg_bytes = None
        self._dirty_rows.clear()
        self._dirty_changes.clear()
        self._stats_cache = None
        self._status_index = None
        self._change_index = None

    async def run(self, operation, *args, **kwargs):
        if isinstance(self.store, FileStore):
            return operation(*args, **kwargs)

        cancelled = Event()

        def serialized():
            # A cancelled waiter can leave a worker finishing an in-flight commit.
            with self._lock:
                check_active()
                return operation(*args, **kwargs)

        async with self._queue:
            token = cancellation.set(cancelled)
            try:
                return await asyncio.to_thread(serialized)
            except asyncio.CancelledError:
                cancelled.set()
                raise
            finally:
                cancellation.reset(token)

    @property
    def _data(self):
        if self._state is None:
            self.refresh()
        return self._state

    def _decode_from_store(self, data, current):
        take = getattr(self.store, "take_decoded", None)
        parsed = take(current) if take is not None else None
        return decode_snapshot(data) if parsed is None else parsed

    def _clear_store_decoded(self):
        take = getattr(self.store, "take_decoded", None)
        if take is not None:
            take(None)

    def refresh(self):
        stamp = self.store.stamp() if isinstance(self.store, FileStore) else None
        if stamp is not None and stamp == self._read_stamp and self._state is not None:
            return
        data = self.store.read()
        current = revision(data)
        if self._state is None or current != self._revision:
            self._preview = None
            if data is None and self._revision is not None:
                self._clear_store_decoded()
                raise DatabaseChanged("候选人库已移除，请核对存储后重启服务。")
            self._state = (
                self._decode_from_store(data, current)
                if data is not None
                else {"version": 2, "candidates": {}}
            )
            self._revision = current
            self._trusted = True
            self._reset_caches()
        else:
            self._clear_store_decoded()
        self._read_stamp = stamp

    def _sync(self):
        if "sync" not in self._data:
            identity = (
                self.store.cursor_identity()
                if isinstance(self.store, FileStore)
                else self.store.identity
            )
            seed = identity + (self._revision or b"")
            epoch = hashlib.sha256(seed).hexdigest()[:32]
            self._data["sync"] = {"epoch": epoch, "version": 0, "changes": {}}
            self._chg_bytes = None
            self._dirty_changes.clear()
        return self._data["sync"]

    def _mark_changed(self, eid, *, added=False):
        sync = self._sync()
        if self._revision is None and not sync["version"]:
            sync["initial_epoch"] = sync["epoch"]
            sync["epoch"] = secrets.token_hex(16)
        sync["version"] += 1
        version = sync["version"]
        created = version if added else sync["changes"].get(eid, [0])[0]
        sync["changes"][eid] = [created, version]
        self._dirty_changes.add(eid)
        self._change_index = None

    def cursor(self):
        sync = self._sync()
        return f"{sync['epoch']}:{sync['version']}"

    def validate_cursor(self, cursor):
        sync = self._sync()
        epoch, position, start, boundary = parse_cursor(cursor)
        initial = position == 0 and epoch == sync.get("initial_epoch")
        same_store = initial or epoch == sync["epoch"]
        if not same_store or (boundary or position) > sync["version"]:
            raise CursorExpired("同步基准已失效，请重新同步本地摘要。")
        return position, start, boundary

    def _get_change_index(self, changes):
        if self._change_index is not None:
            return self._change_index
        created_idx = []
        updated_idx = []
        for eid, (created, updated) in changes.items():
            if created:
                created_idx.append((created, eid))
            if created < updated:
                updated_idx.append((updated, eid, created))
        created_idx.sort()
        updated_idx.sort()
        created_keys = [item[0] for item in created_idx]
        updated_keys = [item[0] for item in updated_idx]
        self._change_index = (created_keys, created_idx, updated_keys, updated_idx)
        return self._change_index

    def changes_since(self, cursor, limit):
        position, start, boundary = self.validate_cursor(cursor)
        sync = self._sync()
        epoch = sync["epoch"]
        latest = sync["version"]
        end = latest if boundary is None else boundary
        if position == latest:
            return [], self.cursor(), False

        created_keys, created_idx, updated_keys, updated_idx = self._get_change_index(
            sync["changes"]
        )
        ci = bisect_right(created_keys, position)
        c_end = bisect_right(created_keys, end)
        ui = bisect_right(updated_keys, position)
        u_end = bisect_right(updated_keys, end)
        collected = _merge_changes(
            (created_idx, ci, c_end), (updated_idx, ui, u_end), start, limit
        )
        has_more_in_window = len(collected) > limit
        page = collected[:limit]
        candidates_map = self._data["candidates"]
        rows = [(kind, candidates_map.get(eid)) for _, eid, kind in page]
        if has_more_in_window:
            return rows, f"{epoch}:{page[-1][0]}:{start}:{end}", True
        return rows, f"{epoch}:{end}", end < latest

    def _check_revision(self):
        if self._state is None:
            self.refresh()
            return
        try:
            data = self.store.read()
            self._clear_store_decoded()
            check_revision(data, self._revision)
        except (DatabaseChanged, OSError):
            self._preview = None
            raise

    def _validate_for_save(self, data):
        if not self._trusted:
            validate_database(data)
            self._trusted = True
            return
        rows = data["candidates"]
        for eid in self._dirty_rows:
            row = rows.get(eid)
            if row is not None:
                _validate_row(eid, row)

    def _sync_entry_cache(self, cache, source, dirty, encoder):
        if cache is None:
            return {eid: encoder(eid, val) for eid, val in source.items()}
        added = sum(1 for eid in dirty if eid in source and eid not in cache)
        if len(cache) + added != len(source):
            return {eid: encoder(eid, val) for eid, val in source.items()}
        for eid in dirty:
            if eid in source:
                cache[eid] = encoder(eid, source[eid])
            else:
                cache.pop(eid, None)
        return cache

    def _encode_state(self, data):
        if data.get("version") != 2 or not _STANDARD_TOP_KEYS.issuperset(data):
            return _JSON_ENCODE(data).encode()
        rows = data["candidates"]
        self._row_bytes = self._sync_entry_cache(
            self._row_bytes, rows, self._dirty_rows, _encode_row
        )
        parts = [b'{"version":2,"candidates":{']
        _append_comma_entries(parts, self._row_bytes)
        sync = data.get("sync")
        if sync is not None:
            changes = sync["changes"]
            self._chg_bytes = self._sync_entry_cache(
                self._chg_bytes, changes, self._dirty_changes, _encode_change
            )
            parts.append(b'},"sync":')
            parts.append(_encode_sync_prefix(sync))
            _append_comma_entries(parts, self._chg_bytes)
            parts.append(b"}}}")
        else:
            parts.append(b"}}")
        return b"".join(parts)

    def _save(self):
        self._preview = None
        self._read_stamp = None
        try:
            data_obj = self._data
            self._validate_for_save(data_obj)
            data = self._encode_state(data_obj)
            check_active()
            self.store.write(data, self._revision)
        except (WriteRejected, WriteUnconfirmed, DatabaseChanged):
            self._state = None
            self._reset_caches()
            raise
        except OSError:
            self._state = None
            self._reset_caches()
            if isinstance(self.store, FileStore):
                raise
            raise WriteUnconfirmed("远程写入结果未知，请核对存储后再操作。") from None
        except (ValueError, TypeError, RecursionError) as exc:
            self._state = None
            self._reset_caches()
            raise OSError("无法编码候选人记录，请检查字段格式和文本编码。") from exc
        self._dirty_rows.clear()
        self._dirty_changes.clear()
        self._revision = revision(data)
        if isinstance(self.store, FileStore):
            self._read_stamp = self.store.last_write_stamp

    def _migrate_legacy(self, legacy_path: str):
        ids = read_legacy(legacy_path)
        now = datetime.now().isoformat(timespec="seconds")
        rows = self._data["candidates"]
        for eid in ids:
            rows[eid] = {
                "expectId": eid,
                "status": "legacy",
                "first_seen": "",
                "last_updated": now,
            }
            self._dirty_rows.add(eid)
        self._stats_cache = None
        self._status_index = None
        self._save()
        backup = legacy_path + ".bak"
        if not os.path.exists(backup):
            try:
                os.rename(legacy_path, backup)
            except OSError:
                log.warning(
                    "Migrated records, but could not rename the old file. Check its backup manually."
                )
        log.info("Migrated %d legacy records", len(ids))

    # --- Core operations ---

    def has(self, expect_id: str) -> bool:
        return str(expect_id) in self._data["candidates"]

    def _insert_candidate(self, candidate, source_keyword, now, today):
        eid = str(candidate.get("expectId", ""))
        rows = self._data["candidates"]
        if not eid.strip() or eid in rows:
            return False
        entry = {
            "status": "new",
            "source_keyword": source_keyword,
            "first_seen": today,
            "last_updated": now,
            "share_url": "",
        }
        for field in _CANDIDATE_FIELDS:
            if field in candidate:
                entry[field] = candidate[field]
        rows[eid] = entry
        self._dirty_rows.add(eid)
        self._stats_cache = None
        if self._status_index is not None:
            self._status_index.setdefault("new", []).append((eid, entry))
        self._mark_changed(eid, added=True)
        return True

    def add(self, candidate: dict, source_keyword: str = "") -> bool:
        """Add a candidate from search results. Returns True if new."""
        current = datetime.now()
        return self._insert_candidate(
            candidate,
            source_keyword,
            current.isoformat(timespec="seconds"),
            current.strftime("%Y-%m-%d"),
        )

    def bulk_add(
        self, candidates: list[dict], source_keyword: str = ""
    ) -> tuple[int, int]:
        """Add multiple candidates. Returns (new_count, dup_count)."""
        new = self.add_candidates(candidates, source_keyword)
        return len(new), len(candidates) - len(new)

    def add_candidates(self, candidates, source_keyword):
        current = datetime.now()
        now = current.isoformat(timespec="seconds")
        today = current.strftime("%Y-%m-%d")
        new = [
            row
            for row in candidates
            if row.get("expectId")
            and self._insert_candidate(row, source_keyword, now, today)
        ]
        if new:
            self._save()
        else:
            self._check_revision()
        return new

    def record_view(self, expect_id, share_url):
        record = self.get(expect_id)
        if not record:
            self._check_revision()
            return
        self.update(
            expect_id,
            status="viewed" if record.get("status") == "new" else None,
            share_url=share_url or None,
        )

    def update(self, expect_id: str, **fields) -> bool:
        """Update specific fields on a candidate. Returns True if found."""
        eid = str(expect_id)
        entry = self._data["candidates"].get(eid)
        if not entry:
            self._check_revision()
            return False
        if self._patch(eid, entry, fields):
            self._save()
        else:
            self._check_revision()
        return True

    def _patch(self, eid, row, fields, now=None):
        edits = {k: v for k, v in fields.items() if v is not None and row.get(k) != v}
        if not edits:
            return False
        row.update(edits)
        row["last_updated"] = now or datetime.now().isoformat(timespec="seconds")
        self._dirty_rows.add(eid)
        self._stats_cache = None
        if "status" in edits:
            self._status_index = None
        self._mark_changed(eid)
        return True

    def shortlist(self, scores):
        changed = False
        now = datetime.now().isoformat(timespec="seconds")
        rows = self._data["candidates"]
        for eid, score in scores.items():
            key = str(eid)
            row = rows[key]
            if row.get("status") in ("new", "viewed", "shortlisted"):
                changed |= self._patch(
                    key, row, {"status": "shortlisted", "score": score}, now=now
                )
        if changed:
            self._save()
        else:
            self._check_revision()

    def get(self, expect_id: str) -> dict | None:
        return self._data["candidates"].get(str(expect_id))

    @property
    def total(self):
        return len(self._data["candidates"])

    def iter_candidates(self):
        return self._data["candidates"].values()

    def _get_status_index(self):
        if self._status_index is None:
            index: dict[str, list[tuple[str, dict]]] = {}
            for eid, row in self._data["candidates"].items():
                status = row.get("status")
                if isinstance(status, str):
                    index.setdefault(status, []).append((eid, row))
            self._status_index = index
        return self._status_index

    def query(
        self,
        *,
        status: str | None = None,
        has_share_url: bool | None = None,
        source_keyword: str | None = None,
        date_from: str | None = None,
        expect_id: str | None = None,
        offset: int = 0,
        limit: int | None = 50,
    ) -> list[dict]:
        if date_from and not _date(date_from):
            raise ValueError("date_from 无效，请使用真实的 YYYY-MM-DD 日期。")
        if offset < 0 or (limit is not None and limit <= 0):
            raise ValueError("分页参数错误，请使用正整数 limit 和非负 offset。")
        if expect_id is not None:
            row = self.get(expect_id)
            rows = [row] if row and (not status or row.get("status") == status) else []
        elif status:
            rows = [row for _, row in self._get_status_index().get(status, ())]
        else:
            rows = self._data["candidates"].values()
        if has_share_url is None and not source_keyword and not date_from:
            matches = rows
        else:
            matches = (
                row
                for row in rows
                if (
                    has_share_url is None or bool(row.get("share_url")) == has_share_url
                )
                and (not source_keyword or row.get("source_keyword") == source_keyword)
                and (not date_from or row.get("first_seen", "") >= date_from)
            )
        start = min(offset, self.total)
        end = None if limit is None else min(start + limit, self.total)
        return list(islice(matches, start, end))

    def _matching_ids(self, key, value):
        rows = self._data["candidates"]
        if key == "expect_ids":
            return value.intersection(rows)
        if key == "status":
            return frozenset(eid for eid, _ in self._get_status_index().get(value, ()))
        return frozenset(
            eid
            for eid, row in rows.items()
            if (seen := _date(row.get("first_seen"))) and seen < value
        )

    def cleanup(self, *, expect_ids, status, before_date, confirmation_token):
        selector = _selector(expect_ids, status, before_date)
        self._check_revision()
        ids = self._matching_ids(*selector)
        if confirmation_token is None:
            self._preview = None
            result = {"status": "preview", "matched": len(ids), "cleared": 0}
            if not ids:
                return {**result, "message": "没有匹配记录，未删除。"}
            token = secrets.token_urlsafe(24)
            self._preview = (token, selector, ids, monotonic() + 300)
            return {
                **result,
                "confirmation_token": token,
                "message": f"将永久删除 {len(ids)} 条完整候选人记录。请先征得用户确认，再于 5 分钟内携原条件和令牌提交。",
            }

        preview = self._preview
        if (
            not preview
            or preview[:3] != (confirmation_token, selector, ids)
            or monotonic() >= preview[3]
        ):
            raise InvalidPreview("预览已失效或条件不匹配，请重新预览并由用户确认。")
        rows = self._data["candidates"]
        for eid in ids:
            del rows[eid]
            if self._row_bytes is not None:
                self._row_bytes.pop(eid, None)
            self._dirty_rows.discard(eid)
        self._data["sync"] = {
            "epoch": secrets.token_hex(16),
            "version": 0,
            "changes": {},
        }
        self._chg_bytes = None
        self._dirty_changes.clear()
        self._stats_cache = None
        self._status_index = None
        self._change_index = None
        self._save()
        return {
            "status": "success",
            "cleared": len(ids),
            "remaining": len(rows),
            "message": f"已删除 {len(ids)} 条完整候选人记录。",
        }

    def stats(self) -> dict:
        """Return summary statistics."""
        today = date.today().isoformat()
        cached = self._stats_cache
        if cached is not None and cached[0] == today:
            return {**cached[1], "by_status": dict(cached[1]["by_status"])}
        candidates = self._data["candidates"]
        by_status: dict[str, int] = {}
        without_share = 0
        today_new = 0
        for c in candidates.values():
            s = c.get("status", "unknown")
            by_status[s] = by_status.get(s, 0) + 1
            if not c.get("share_url"):
                without_share += 1
            if c.get("first_seen") == today:
                today_new += 1
        result = {
            "total": len(candidates),
            "by_status": by_status,
            "without_share_url": without_share,
            "today_new": today_new,
        }
        self._stats_cache = (today, result)
        return {**result, "by_status": dict(by_status)}
