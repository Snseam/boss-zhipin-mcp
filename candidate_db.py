"""Candidate database — persistent storage for all searched candidates."""

import hashlib
import json
import logging
import os
import re
import secrets
from datetime import date, datetime
from itertools import islice
from time import monotonic

log = logging.getLogger("boss-candidate-db")

# Fields to persist from search results
_CANDIDATE_FIELDS = [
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
]


def _date(value):
    try:
        parsed = date.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed.isoformat() == value else None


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


class DatabaseChanged(ValueError):
    pass


class CursorExpired(ValueError):
    pass


class InvalidPreview(ValueError):
    pass


def parse_cursor(value):
    number = r"(?:0|[1-9][0-9]{0,19})"
    if not re.fullmatch(rf"[0-9a-f]{{32}}:{number}(?::{number}:{number})?", value):
        raise CursorExpired("游标格式无效，请重新同步本地摘要。")
    epoch, position, *bounds = value.split(":")
    position = int(position)
    if not bounds:
        return epoch, position, position, None
    start, end = map(int, bounds)
    if not start < position < end:
        raise CursorExpired("分页边界无效，请重新同步本地摘要。")
    return epoch, position, start, end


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


def validate_database(data):
    if not isinstance(data, dict) or not isinstance(data.get("candidates"), dict):
        raise TypeError("候选人库结构无效，请检查文件或恢复备份。")
    rows = data["candidates"]
    if not all(
        isinstance(row, dict) and str(row.get("expectId", "")) == eid
        for eid, row in rows.items()
    ):
        raise ValueError("候选人编号与记录不匹配，请检查数据库备份。")
    if "sync" in data:
        _validate_sync(data["sync"], rows)


def _sync_header(sync):
    if not isinstance(sync, dict) or not isinstance(sync.get("epoch"), str):
        raise TypeError("同步标识无效，请检查数据库备份。")
    if not re.fullmatch(r"[0-9a-f]{32}", sync["epoch"]):
        raise ValueError("同步标识格式无效，请检查数据库备份。")
    if "initial_epoch" in sync and not re.fullmatch(
        r"[0-9a-f]{32}", sync["initial_epoch"]
    ):
        raise ValueError("初始同步标识无效，请检查数据库备份。")
    version = sync.get("version")
    changes = sync.get("changes")
    if (
        type(version) is not int
        or not 0 <= version < 10**20
        or not isinstance(changes, dict)
    ):
        raise ValueError("同步版本无效，请检查数据库备份。")
    return version, changes


def _validate_sync(sync, rows):
    version, changes = _sync_header(sync)
    seen = set()
    for eid, pair in changes.items():
        if eid not in rows or not _valid_versions(pair, version) or pair[1] in seen:
            raise ValueError("同步索引与候选人库不一致，请检查数据库备份。")
        created, updated = pair
        if created and created != updated:
            if created in seen:
                raise ValueError("同步索引包含重复版本，请检查数据库备份。")
            seen.add(created)
        seen.add(updated)
    if version and version not in seen:
        raise ValueError("同步索引缺少最新变更，请检查数据库备份。")


def _valid_versions(pair, version):
    return (
        isinstance(pair, list)
        and len(pair) == 2
        and all(type(value) is int for value in pair)
        and 0 <= pair[0] <= pair[1] <= version
        and pair[1] > 0
    )


class CandidateDB:
    """JSON-backed candidate store. Replaces the bare-ID dedup set."""

    def __init__(self, db_path: str, legacy_dedup_path: str | None = None):
        self._path = db_path
        self._preview = None
        self._revision = None
        self._read_stamp = None
        self._state = {"version": 2, "candidates": {}}
        if os.path.exists(db_path):
            self._load()
        elif legacy_dedup_path and os.path.exists(legacy_dedup_path):
            self._migrate_legacy(legacy_dedup_path)
        log.info(f"CandidateDB loaded: {len(self._data['candidates'])} candidates")

    @property
    def _data(self):
        if self._state is None:
            self._load()
        return self._state

    def _load(self):
        with open(self._path, "rb") as f:
            data = f.read()
        try:
            parsed = json.loads(data)
            validate_database(parsed)
        except (ValueError, TypeError) as exc:
            raise OSError("候选人库无法解析，请运行 --check 并核对备份。") from exc
        self._state = parsed
        self._revision = hashlib.sha256(data).digest()
        self._read_stamp = None
        self._preview = None

    def refresh(self):
        try:
            info = os.stat(self._path)
        except FileNotFoundError:
            if self._revision is None:
                return
            raise DatabaseChanged(
                "候选人库已移除，请核对本地文件后重启服务。"
            ) from None
        stamp = (
            info.st_dev,
            info.st_ino,
            info.st_mtime_ns,
            info.st_ctime_ns,
            info.st_size,
        )
        if stamp == self._read_stamp:
            return
        try:
            self._check_revision()
        except DatabaseChanged:
            self._load()
        self._read_stamp = stamp

    def _sync(self):
        if "sync" not in self._data:
            seed = os.fsencode(os.path.realpath(self._path)) + (self._revision or b"")
            epoch = hashlib.sha256(seed).hexdigest()[:32]
            self._data["sync"] = {"epoch": epoch, "version": 0, "changes": {}}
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

    def changes_since(self, cursor, limit):
        position, start, boundary = self.validate_cursor(cursor)
        sync = self._sync()
        epoch = sync["epoch"]
        latest = sync["version"]
        end = latest if boundary is None else boundary
        if position == latest:
            return [], self.cursor(), False

        pending = []
        for eid, (created, updated) in sync["changes"].items():
            added = created > start
            key = created if added else updated
            if position < key <= end:
                pending.append((key, eid, "added" if added else "updated"))
        pending.sort()
        page = pending[:limit]
        rows = [(kind, self.get(eid)) for _, eid, kind in page]
        if len(pending) > limit:
            return rows, f"{epoch}:{page[-1][0]}:{start}:{end}", True
        return rows, f"{epoch}:{end}", end < latest

    def _check_revision(self):
        try:
            with open(self._path, "rb") as f:
                current = hashlib.file_digest(f, "sha256").digest()
        except FileNotFoundError:
            current = None
        if current != self._revision:
            self._preview = None
            raise DatabaseChanged("候选人库已在其他窗口变更，请重载服务并重新预览。")

    def _save(self):
        self._preview = None
        self._read_stamp = None
        try:
            data = json.dumps(
                self._data, ensure_ascii=False, separators=(",", ":")
            ).encode()
            self._write(data)
        except (OSError, ValueError, TypeError, RecursionError) as exc:
            self._state = None
            if self._revision is None and not os.path.exists(self._path):
                self._state = {"version": 2, "candidates": {}}
            if isinstance(exc, (OSError, DatabaseChanged)):
                raise
            raise OSError("无法编码候选人记录，请检查字段格式和文本编码。") from exc
        self._revision = hashlib.sha256(data).digest()

    def _write(self, data):
        tmp = self._path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as f:
                self._check_revision()
                f.write(data)
            os.replace(tmp, self._path)
        except (OSError, DatabaseChanged):
            os.unlink(tmp)
            raise

    def _migrate_legacy(self, legacy_path: str):
        ids = read_legacy(legacy_path)
        now = datetime.now().isoformat(timespec="seconds")
        for eid in ids:
            self._data["candidates"][eid] = {
                "expectId": eid,
                "status": "legacy",
                "first_seen": "",
                "last_updated": now,
            }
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

    def add(self, candidate: dict, source_keyword: str = "") -> bool:
        """Add a candidate from search results. Returns True if new."""
        eid = str(candidate.get("expectId", ""))
        if not eid or eid in self._data["candidates"]:
            return False
        now = datetime.now().isoformat(timespec="seconds")
        entry = {
            "status": "new",
            "source_keyword": source_keyword,
            "first_seen": datetime.now().strftime("%Y-%m-%d"),
            "last_updated": now,
            "share_url": "",
        }
        for field in _CANDIDATE_FIELDS:
            if field in candidate:
                entry[field] = candidate[field]
        self._data["candidates"][eid] = entry
        self._mark_changed(eid, added=True)
        return True

    def bulk_add(
        self, candidates: list[dict], source_keyword: str = ""
    ) -> tuple[int, int]:
        """Add multiple candidates. Returns (new_count, dup_count)."""
        new_count = 0
        for c in candidates:
            if self.add(c, source_keyword):
                new_count += 1
        if new_count > 0:
            self._save()
        else:
            self._check_revision()
        return new_count, len(candidates) - new_count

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

    def _patch(self, eid, row, fields):
        edits = {k: v for k, v in fields.items() if v is not None and row.get(k) != v}
        if not edits:
            return False
        row.update(edits)
        row["last_updated"] = datetime.now().isoformat(timespec="seconds")
        self._mark_changed(eid)
        return True

    def shortlist(self, scores):
        changed = False
        for eid, score in scores.items():
            row = self._data["candidates"][str(eid)]
            if row.get("status") in ("new", "viewed", "shortlisted"):
                changed |= self._patch(
                    str(eid), row, {"status": "shortlisted", "score": score}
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
        rows = self._data["candidates"].values()
        if expect_id is not None:
            row = self.get(expect_id)
            rows = [row] if row else []
        matches = (
            row
            for row in rows
            if (not status or row.get("status") == status)
            and (has_share_url is None or bool(row.get("share_url")) == has_share_url)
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
            return frozenset(eid for eid, row in rows.items() if row.get(key) == value)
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
        self._data["sync"] = {
            "epoch": secrets.token_hex(16),
            "version": 0,
            "changes": {},
        }
        self._save()
        return {
            "status": "success",
            "cleared": len(ids),
            "remaining": len(rows),
            "message": f"已删除 {len(ids)} 条完整候选人记录。",
        }

    def stats(self) -> dict:
        """Return summary statistics."""
        candidates = self._data["candidates"]
        by_status: dict[str, int] = {}
        without_share = 0
        today = date.today().isoformat()
        today_new = 0
        for c in candidates.values():
            s = c.get("status", "unknown")
            by_status[s] = by_status.get(s, 0) + 1
            if not c.get("share_url"):
                without_share += 1
            if c.get("first_seen") == today:
                today_new += 1
        return {
            "total": len(candidates),
            "by_status": by_status,
            "without_share_url": without_share,
            "today_new": today_new,
        }
