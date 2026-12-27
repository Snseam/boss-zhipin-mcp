"""Job-seeker database — persistent storage for discovered jobs, drafts, and HR chats."""

from __future__ import annotations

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

log = logging.getLogger("boss-job-db")

JOB_STATUSES = frozenset(
    (
        "new",
        "inspected",
        "shortlisted",
        "greeted",
        "replied",
        "interviewing",
        "offer",
        "rejected",
        "ignored",
        "expired",
    )
)
SCORABLE_STATUSES = frozenset(("new", "inspected", "shortlisted"))
REPLIABLE_ADVANCE_STATUSES = frozenset(("new", "inspected", "shortlisted", "greeted"))

_JOB_FIELDS = (
    "encryptJobId",
    "securityId",
    "lid",
    "jobUrl",
    "jobName",
    "salaryDesc",
    "salaryMinK",
    "salaryMaxK",
    "salaryMonths",
    "salaryFromDom",
    "cityName",
    "areaDistrict",
    "businessDistrict",
    "experience",
    "degree",
    "skills",
    "welfareList",
    "jobDescription",
    "brandName",
    "brandScaleName",
    "brandStageName",
    "brandIndustry",
    "bossName",
    "bossTitle",
    "bossOnline",
    "activeTimeDesc",
    "match_score",
    "risk_flags",
    "draft_greeting",
    "notes",
)
_REFRESHABLE_FIELDS = ("securityId", "lid", "jobUrl", "bossOnline", "activeTimeDesc")
_DETAIL_FIELDS = (
    "jobDescription",
    "welfareList",
    "skills",
    "activeTimeDesc",
    "bossOnline",
    "bossName",
    "bossTitle",
    "jobUrl",
    "securityId",
    "lid",
    "salaryDesc",
    "salaryMinK",
    "salaryMaxK",
    "salaryMonths",
)
_PROTECTED_FROM_EXPIRED = frozenset(("greeted", "replied", "interviewing", "offer"))
_STICKY_CHAT_META = frozenset(
    ("encryptJobId", "securityId", "bossTitle", "brandName", "jobName")
)
_CHAT_FIELDS = (
    "chatId",
    "encryptJobId",
    "securityId",
    "bossName",
    "bossTitle",
    "brandName",
    "jobName",
    "lastMessage",
    "lastMessageFrom",
    "lastMessageTime",
    "unreadCount",
    "category",
    "requiresHuman",
    "humanReasons",
    "draftReply",
)
_JSON_ENCODE = json.JSONEncoder(
    ensure_ascii=False, allow_nan=False, separators=(",", ":")
).encode


class InvalidPreview(ValueError):
    pass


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


def _selector(encrypt_job_ids, status, before_date):
    if sum(arg is not None for arg in (encrypt_job_ids, status, before_date)) != 1:
        raise ValueError(
            "请只提供一项删除条件：encrypt_job_ids、status 或 before_date。"
        )
    if encrypt_job_ids is not None:
        if not encrypt_job_ids or any(
            not jid.strip() or jid != jid.strip() for jid in encrypt_job_ids
        ):
            raise ValueError("请提供非空岗位 ID 列表，ID 不能为空或包含首尾空格。")
        return "encrypt_job_ids", frozenset(encrypt_job_ids)
    if status is not None:
        if not status.strip() or status != status.strip():
            raise ValueError("请指定非空状态，去掉首尾空格。")
        return "status", status
    cutoff = _date(before_date)
    if not cutoff:
        raise ValueError("日期无效，请使用真实的 YYYY-MM-DD 日期。")
    return "before_date", cutoff


def _validate_job_row(jid, row):
    if not jid.strip() or not isinstance(row, dict):
        raise ValueError("岗位编号与记录不匹配，请检查求职数据库备份。")
    job_id = row.get("encryptJobId", "")
    if job_id != jid and str(job_id) != jid:
        raise ValueError("岗位编号与记录不匹配，请检查求职数据库备份。")


def _safe_unread(value) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _validate_chats(chats):
    if not isinstance(chats, dict):
        raise TypeError("会话记录结构无效，请检查求职数据库备份。")
    for cid, row in chats.items():
        if not cid.strip() or not isinstance(row, dict):
            raise ValueError("会话编号与记录不匹配，请检查求职数据库备份。")
        if str(row.get("chatId", "")) != cid:
            raise ValueError("会话编号与记录不匹配，请检查求职数据库备份。")


def validate_jobs_database(data):
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), dict):
        raise TypeError("求职岗位库结构无效，请检查文件或恢复备份。")
    rows = data["jobs"]
    for jid, row in rows.items():
        _validate_job_row(jid, row)
    if "chats" in data:
        _validate_chats(data["chats"])
    if "sync" in data:
        validate_sync(data["sync"], rows)


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("求职岗位库包含重复字段，请核对备份。")
    return result


def decode_jobs_snapshot(data):
    try:
        parsed = json.loads(data, object_pairs_hook=_unique_fields)
        validate_jobs_database(parsed)
        return parsed
    except (ValueError, TypeError, RecursionError) as exc:
        raise OSError("求职岗位库无法解析，请运行 --check 并核对备份。") from exc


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
            key, jid = created_idx[ci]
            collected.append((key, jid, "added"))
            ci += 1
        else:
            key, jid, _ = updated_idx[ui]
            collected.append((key, jid, "updated"))
            ui += 1
    return collected


class JobDB:
    def __init__(self, db_path: str | os.PathLike | SnapshotStore):
        self.store = (
            FileStore(db_path) if isinstance(db_path, (str, os.PathLike)) else db_path
        )
        self._preview = self._revision = self._read_stamp = self._state = None
        self._stats_cache = None
        self._status_index = None
        self._change_index = None
        self._queue = asyncio.Lock()
        self._lock = Lock()
        if isinstance(self.store, FileStore):
            self.refresh()

    def _reset_caches(self):
        self._stats_cache = None
        self._status_index = None
        self._change_index = None

    async def run(self, operation, *args, **kwargs):
        if isinstance(self.store, FileStore):
            return operation(*args, **kwargs)
        cancelled = Event()

        def serialized():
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

    def _chats(self) -> dict[str, dict]:
        return self._data.setdefault("chats", {})

    def refresh(self):
        stamp = self.store.stamp() if isinstance(self.store, FileStore) else None
        if stamp is not None and stamp == self._read_stamp and self._state is not None:
            return
        data = self.store.read()
        current = revision(data)
        if self._state is None or current != self._revision:
            self._preview = None
            if data is None and self._revision is not None:
                raise DatabaseChanged("求职岗位库已移除，请核对存储后重启服务。")
            self._state = (
                decode_jobs_snapshot(data)
                if data is not None
                else {"version": 2, "jobs": {}, "chats": {}}
            )
            self._state.setdefault("chats", {})
            self._revision = current
            self._reset_caches()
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
        return self._data["sync"]

    def _mark_changed(self, jid, *, added=False):
        sync = self._sync()
        if self._revision is None and not sync["version"]:
            sync["initial_epoch"] = sync["epoch"]
            sync["epoch"] = secrets.token_hex(16)
        sync["version"] += 1
        version = sync["version"]
        created = version if added else sync["changes"].get(jid, [0])[0]
        sync["changes"][jid] = [created, version]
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
        for jid, (created, updated) in changes.items():
            if created:
                created_idx.append((created, jid))
            if created < updated:
                updated_idx.append((updated, jid, created))
        created_idx.sort()
        updated_idx.sort()
        self._change_index = (
            [item[0] for item in created_idx],
            created_idx,
            [item[0] for item in updated_idx],
            updated_idx,
        )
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
        has_more = len(collected) > limit
        page = collected[:limit]
        jobs_map = self._data["jobs"]
        rows = [(kind, jobs_map.get(jid)) for _, jid, kind in page]
        if has_more:
            return rows, f"{epoch}:{page[-1][0]}:{start}:{end}", True
        return rows, f"{epoch}:{end}", end < latest

    def _check_revision(self):
        if self._state is None:
            self.refresh()
            return
        try:
            check_revision(self.store.read(), self._revision)
        except (DatabaseChanged, OSError):
            self._preview = None
            raise

    def _save(self):
        self._preview = None
        self._read_stamp = None
        try:
            data_obj = self._data
            validate_jobs_database(data_obj)
            encoded = _JSON_ENCODE(data_obj).encode("utf-8")
            check_active()
            self.store.write(encoded, self._revision)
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
            raise OSError("无法编码求职岗位记录，请检查字段格式和文本编码。") from exc
        self._revision = revision(encoded)
        if isinstance(self.store, FileStore):
            self._read_stamp = self.store.last_write_stamp

    # --- Core job operations ---

    def has(self, encrypt_job_id: str) -> bool:
        return str(encrypt_job_id) in self._data["jobs"]

    def get(self, encrypt_job_id: str) -> dict | None:
        return self._data["jobs"].get(str(encrypt_job_id))

    @property
    def total(self) -> int:
        return len(self._data["jobs"])

    def iter_jobs(self):
        return self._data["jobs"].values()

    def _insert_job(self, job, *, source, source_keyword, now, today):
        jid = str(job.get("encryptJobId", "")).strip()
        rows = self._data["jobs"]
        if not jid or jid in rows:
            return False
        entry = {
            "encryptJobId": jid,
            "status": "new",
            "source": source,
            "source_keyword": source_keyword,
            "risk_flags": [],
            "draft_greeting": "",
            "notes": "",
            "chat_id": "",
            "chat_category": "",
            "last_hr_message": "",
            "last_hr_at": "",
            "unread_count": 0,
            "greeted_at": "",
            "first_seen": today,
            "last_updated": now,
        }
        for field in _JOB_FIELDS:
            if field in job and field != "encryptJobId":
                entry[field] = job[field]
        rows[jid] = entry
        self._stats_cache = None
        if self._status_index is not None:
            self._status_index.setdefault("new", []).append((jid, entry))
        self._mark_changed(jid, added=True)
        return True

    def _refresh_existing_job(self, job, now):
        jid = str(job.get("encryptJobId", "")).strip()
        existing = self._data["jobs"].get(jid)
        if not existing:
            return False
        updates = {}
        for field in _REFRESHABLE_FIELDS:
            val = job.get(field)
            if val not in (None, "") and existing.get(field) != val:
                updates[field] = val
        return self._patch(jid, existing, updates, now=now) if updates else False

    def add_jobs(
        self,
        jobs: list[dict],
        *,
        source: str = "search",
        source_keyword: str = "",
    ) -> tuple[list[dict], int]:
        current = datetime.now()
        now = current.isoformat(timespec="seconds")
        today = current.strftime("%Y-%m-%d")
        new_rows = []
        refreshed = 0
        for row in jobs:
            jid = str(row.get("encryptJobId", "")).strip()
            if not jid:
                continue
            if self._insert_job(
                row, source=source, source_keyword=source_keyword, now=now, today=today
            ):
                new_rows.append(self._data["jobs"][jid])
            elif self._refresh_existing_job(row, now):
                refreshed += 1
        if new_rows or refreshed:
            self._save()
        else:
            self._check_revision()
        return new_rows, refreshed

    def bulk_add(
        self,
        jobs: list[dict],
        source_keyword: str = "",
        *,
        source: str = "search",
    ) -> tuple[int, int]:
        new_rows, _ = self.add_jobs(jobs, source=source, source_keyword=source_keyword)
        return len(new_rows), len(jobs) - len(new_rows)

    def _patch(self, jid, row, fields, now=None):
        edits = {k: v for k, v in fields.items() if v is not None and row.get(k) != v}
        if not edits:
            return False
        row.update(edits)
        row["last_updated"] = now or datetime.now().isoformat(timespec="seconds")
        self._stats_cache = None
        if "status" in edits:
            self._status_index = None
        self._mark_changed(jid)
        return True

    def update(self, encrypt_job_id: str, **fields) -> bool:
        jid = str(encrypt_job_id)
        entry = self._data["jobs"].get(jid)
        if not entry:
            self._check_revision()
            return False
        if self._patch(jid, entry, fields):
            self._save()
        else:
            self._check_revision()
        return True

    @staticmethod
    def _extract_detail_fields(detail: dict) -> dict:
        fields = {}
        for key in _DETAIL_FIELDS:
            val = detail.get(key)
            if val in (None, "", []):
                continue
            if key in ("salaryMinK", "salaryMaxK") and not val:
                continue
            fields[key] = val
        return fields

    def record_view(self, encrypt_job_id: str, detail: dict) -> bool:
        jid = str(encrypt_job_id)
        entry = self._data["jobs"].get(jid)
        if not entry:
            self._check_revision()
            return False
        fields = self._extract_detail_fields(detail)
        status = entry.get("status")
        if detail.get("expired") and status not in _PROTECTED_FROM_EXPIRED:
            fields["status"] = "expired"
        elif status == "new":
            fields["status"] = "inspected"
        if self._patch(jid, entry, fields):
            self._save()
        else:
            self._check_revision()
        return True

    def apply_scoring(
        self,
        shortlisted: dict[str, tuple[int, list[str]]],
        risk_updates: dict[str, list[str]] | None = None,
    ):
        changed = False
        now = datetime.now().isoformat(timespec="seconds")
        rows = self._data["jobs"]
        for jid, flags in (risk_updates or {}).items():
            row = rows.get(str(jid))
            if row and row.get("status") in SCORABLE_STATUSES:
                changed |= self._patch(str(jid), row, {"risk_flags": flags}, now=now)
        for jid, (score, flags) in shortlisted.items():
            row = rows.get(str(jid))
            if row and row.get("status") in SCORABLE_STATUSES:
                changed |= self._patch(
                    str(jid),
                    row,
                    {
                        "status": "shortlisted",
                        "match_score": score,
                        "risk_flags": flags,
                    },
                    now=now,
                )
        if changed:
            self._save()
        else:
            self._check_revision()

    def _get_status_index(self):
        if self._status_index is None:
            index: dict[str, list[tuple[str, dict]]] = {}
            for jid, row in self._data["jobs"].items():
                status = row.get("status")
                if isinstance(status, str):
                    index.setdefault(status, []).append((jid, row))
            self._status_index = index
        return self._status_index

    @staticmethod
    def _salary_matches(row, min_salary):
        if min_salary is None:
            return True
        max_k = row.get("salaryMaxK") or 0
        return bool(max_k) and max_k >= min_salary

    def _job_matches(self, row, filters):
        if not self._salary_matches(row, filters["min_salary_k"]):
            return False
        if filters["city"] and filters["city"] not in (row.get("cityName") or ""):
            return False
        if filters["source"] and row.get("source") != filters["source"]:
            return False
        if (
            filters["source_keyword"]
            and row.get("source_keyword") != filters["source_keyword"]
        ):
            return False
        if (
            filters["has_risk"] is not None
            and bool(row.get("risk_flags")) != filters["has_risk"]
        ):
            return False
        return not (
            filters["date_from"] and row.get("first_seen", "") < filters["date_from"]
        )

    def query(
        self,
        *,
        status: str | None = None,
        min_salary_k: int | None = None,
        city: str | None = None,
        source: str | None = None,
        source_keyword: str | None = None,
        has_risk: bool | None = None,
        date_from: str | None = None,
        encrypt_job_id: str | None = None,
        offset: int = 0,
        limit: int | None = 50,
    ) -> list[dict]:
        if date_from and not _date(date_from):
            raise ValueError("date_from 无效，请使用真实的 YYYY-MM-DD 日期。")
        if offset < 0 or (limit is not None and limit <= 0):
            raise ValueError("分页参数错误，请使用正整数 limit 和非负 offset。")
        if encrypt_job_id is not None:
            row = self.get(encrypt_job_id)
            rows = [row] if row and (not status or row.get("status") == status) else []
        elif status:
            rows = [row for _, row in self._get_status_index().get(status, ())]
        else:
            rows = self._data["jobs"].values()
        filters = {
            "min_salary_k": min_salary_k,
            "city": city,
            "source": source,
            "source_keyword": source_keyword,
            "has_risk": has_risk,
            "date_from": date_from,
        }
        if any(v is not None and v != "" for v in filters.values()):
            matches = (row for row in rows if self._job_matches(row, filters))
        else:
            matches = rows
        start = min(offset, self.total)
        end = None if limit is None else min(start + limit, self.total)
        return list(islice(matches, start, end))

    # --- Phase 2: Chat inbox & reply draft storage ---

    def get_chat(self, chat_id: str) -> dict | None:
        return self._chats().get(str(chat_id))

    def _merge_chat_entry(self, existing: dict | None, thread: dict, now: str) -> dict:
        cid = str(thread["chatId"]).strip()
        entry = dict(existing) if existing else {"chatId": cid, "draftReply": ""}
        old_msg = entry.get("lastMessage", "")
        old_from = entry.get("lastMessageFrom", "")
        prev_human = bool(entry.get("requiresHuman"))
        prev_reasons = list(entry.get("humanReasons") or ())
        prev_cat = entry.get("category", "")
        for field in _CHAT_FIELDS:
            if field in ("chatId", "draftReply") or field not in thread:
                continue
            val = thread[field]
            if field in _STICKY_CHAT_META and val in (None, "") and entry.get(field):
                continue
            entry[field] = val
        if prev_human:
            entry["requiresHuman"] = True
            entry["humanReasons"] = list(
                dict.fromkeys([*prev_reasons, *(entry.get("humanReasons") or ())])
            )
            if not thread.get("requiresHuman") and prev_cat:
                entry["category"] = prev_cat
        if existing and (
            entry.get("lastMessage") != old_msg
            or entry.get("lastMessageFrom") != old_from
        ):
            entry["draftReply"] = ""
        entry["unreadCount"] = _safe_unread(entry.get("unreadCount"))
        entry["lastSynced"] = now
        return entry

    def _sync_job_from_chat(self, entry: dict, now: str) -> bool:
        jid = str(entry.get("encryptJobId") or "").strip()
        if not jid:
            return False
        job = self._data["jobs"].get(jid)
        if not job:
            return False
        fields = {
            "chat_id": entry["chatId"],
            "chat_category": entry.get("category", ""),
            "unread_count": _safe_unread(entry.get("unreadCount")),
        }
        if entry.get("lastMessageFrom") == "hr":
            fields["last_hr_message"] = entry.get("lastMessage", "")
            fields["last_hr_at"] = entry.get("lastMessageTime", "")
            if job.get("status") in REPLIABLE_ADVANCE_STATUSES:
                fields["status"] = "replied"
        return self._patch(jid, job, fields, now=now)

    def sync_chats(self, threads: list[dict]) -> dict:
        now = datetime.now().isoformat(timespec="seconds")
        chats = self._chats()
        added = updated = jobs_linked = 0
        changed = False
        for thread in threads:
            cid = str(thread.get("chatId", "")).strip()
            if not cid:
                continue
            existing = chats.get(cid)
            merged = self._merge_chat_entry(existing, thread, now)
            if existing is None:
                chats[cid] = merged
                added += 1
                changed = True
            elif {k: v for k, v in existing.items() if k != "lastSynced"} != {
                k: v for k, v in merged.items() if k != "lastSynced"
            }:
                chats[cid] = merged
                updated += 1
                changed = True
            if self._sync_job_from_chat(chats[cid], now):
                jobs_linked += 1
                changed = True
        if changed:
            self._stats_cache = None
            self._save()
        else:
            self._check_revision()
        return {
            "synced": len(threads),
            "added": added,
            "updated": updated,
            "jobs_linked": jobs_linked,
            "total_chats": len(chats),
        }

    def save_chat_draft(
        self,
        chat_id: str,
        draft_reply: str,
        *,
        category: str | None = None,
        requires_human: bool | None = None,
        human_reasons: list[str] | None = None,
    ) -> bool:
        cid = str(chat_id)
        entry = self._chats().get(cid)
        if not entry:
            self._check_revision()
            return False
        updates = {"draftReply": draft_reply}
        if category is not None:
            updates["category"] = category
        if requires_human is not None:
            updates["requiresHuman"] = requires_human
        if human_reasons is not None:
            updates["humanReasons"] = list(human_reasons)
        changed = any(entry.get(k) != v for k, v in updates.items())
        if changed:
            entry.update(updates)
            entry["lastSynced"] = datetime.now().isoformat(timespec="seconds")
            self._stats_cache = None
            self._save()
        else:
            self._check_revision()
        return True

    def query_chats(
        self,
        *,
        requires_human: bool | None = None,
        category: str | None = None,
        unread_only: bool = False,
        encrypt_job_id: str | None = None,
        chat_id: str | None = None,
        offset: int = 0,
        limit: int | None = 50,
    ) -> list[dict]:
        if offset < 0 or (limit is not None and limit <= 0):
            raise ValueError("分页参数错误，请使用正整数 limit 和非负 offset。")
        chats = self._chats()
        if chat_id is not None:
            row = chats.get(str(chat_id))
            rows = [row] if row else []
        else:
            rows = list(chats.values())
        matches = [
            row
            for row in rows
            if (
                requires_human is None
                or bool(row.get("requiresHuman")) == requires_human
            )
            and (not category or row.get("category") == category)
            and (not unread_only or _safe_unread(row.get("unreadCount")) > 0)
            and (not encrypt_job_id or row.get("encryptJobId") == encrypt_job_id)
        ]
        end = None if limit is None else offset + limit
        return matches[offset:end]

    # --- Two-stage safe cleanup ---

    def _matching_ids(self, key, value):
        rows = self._data["jobs"]
        if key == "encrypt_job_ids":
            return value.intersection(rows)
        if key == "status":
            return frozenset(jid for jid, _ in self._get_status_index().get(value, ()))
        return frozenset(
            jid
            for jid, row in rows.items()
            if (seen := _date(row.get("first_seen"))) and seen < value
        )

    def cleanup(self, *, encrypt_job_ids, status, before_date, confirmation_token):
        selector = _selector(encrypt_job_ids, status, before_date)
        self._check_revision()
        ids = self._matching_ids(*selector)
        if confirmation_token is None:
            self._preview = None
            result = {"status": "preview", "matched": len(ids), "cleared": 0}
            if not ids:
                return {**result, "message": "没有匹配岗位记录，未删除。"}
            token = secrets.token_urlsafe(24)
            self._preview = (token, selector, ids, monotonic() + 300)
            return {
                **result,
                "confirmation_token": token,
                "message": f"将永久删除 {len(ids)} 条完整岗位记录。请先征得用户确认，再于 5 分钟内携原条件和令牌提交。",
            }

        preview = self._preview
        if (
            not preview
            or preview[:3] != (confirmation_token, selector, ids)
            or monotonic() >= preview[3]
        ):
            raise InvalidPreview("预览已失效或条件不匹配，请重新预览并由用户确认。")
        rows = self._data["jobs"]
        for jid in ids:
            del rows[jid]
        self._data["sync"] = {
            "epoch": secrets.token_hex(16),
            "version": 0,
            "changes": {},
        }
        self._reset_caches()
        self._save()
        return {
            "status": "success",
            "cleared": len(ids),
            "remaining": len(rows),
            "message": f"已删除 {len(ids)} 条完整岗位记录。",
        }

    def stats(self) -> dict:
        today = date.today().isoformat()
        cached = self._stats_cache
        if cached is not None and cached[0] == today:
            return {**cached[1], "by_status": dict(cached[1]["by_status"])}
        jobs = self._data["jobs"]
        chats = self._chats()
        by_status: dict[str, int] = {}
        today_new = 0
        inspected = 0
        for row in jobs.values():
            st = row.get("status", "unknown")
            by_status[st] = by_status.get(st, 0) + 1
            if row.get("first_seen") == today:
                today_new += 1
            if row.get("jobDescription"):
                inspected += 1
        result = {
            "total": len(jobs),
            "by_status": by_status,
            "today_new": today_new,
            "with_jd": inspected,
            "chats_total": len(chats),
            "unread_chats": sum(
                1 for c in chats.values() if _safe_unread(c.get("unreadCount")) > 0
            ),
            "human_takeover_chats": sum(
                1 for c in chats.values() if c.get("requiresHuman")
            ),
        }
        self._stats_cache = (today, result)
        return {**result, "by_status": dict(by_status)}
