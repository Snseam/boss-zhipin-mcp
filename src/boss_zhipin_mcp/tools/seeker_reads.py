"""Local read-only MCP tools shared by boss-seeker and boss-seeker-demo."""

from __future__ import annotations

from copy import deepcopy
from typing import Annotated, Literal

from fastmcp.exceptions import ToolError
from pydantic import Field

from ..errors import guarded, problem
from ..storage import sync

Detail = Literal["compact", "full"]
PositiveCount = Annotated[int, Field(gt=0, strict=True)]
LOCAL_READ = {"readOnlyHint": True, "openWorldHint": False}

COMPACT_JOB_FIELDS = (
    "encryptJobId",
    "jobName",
    "brandName",
    "salaryDesc",
    "cityName",
    "activeTimeDesc",
    "status",
    "match_score",
    "risk_flags",
    "source",
)
COMPACT_CHAT_FIELDS = (
    "chatId",
    "encryptJobId",
    "bossName",
    "brandName",
    "jobName",
    "category",
    "requiresHuman",
    "humanReasons",
    "unreadCount",
    "lastMessageFrom",
    "lastMessageTime",
)
_IMMUTABLE = (str, int, float, bool)


def _detach(value):
    if value is None or type(value) in _IMMUTABLE:
        return value
    if isinstance(value, list):
        return [_detach(item) for item in value]
    if isinstance(value, dict):
        return {k: _detach(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return tuple(_detach(item) for item in value)
    return deepcopy(value)


def compact_job(row: dict) -> dict:
    return {k: _detach(row[k]) for k in COMPACT_JOB_FIELDS if k in row}


def compact_chat(row: dict) -> dict:
    return {k: _detach(row[k]) for k in COMPACT_CHAT_FIELDS if k in row}


def _query_jobs(db, *, detail="compact", **filters):
    db.refresh()
    try:
        rows = db.query(**filters)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    if detail == "compact":
        return [compact_job(row) for row in rows]
    return [{k: _detach(v) for k, v in row.items()} for row in rows]


def _delta_jobs(db, since, limit):
    db.refresh()
    try:
        changes, cursor, more = db.changes_since(since, limit)
    except sync.CursorExpired as exc:
        return [problem("CURSOR_EXPIRED", str(exc), resync_required=True)]
    summary = {
        "_delta": True,
        "next_cursor": cursor,
        "has_more": more,
        "count": len(changes),
    }
    return [summary] + [
        {**compact_job(row), "change": kind} for kind, row in changes if row
    ]


def _query_chats(db, *, detail="compact", **filters):
    db.refresh()
    try:
        rows = db.query_chats(**filters)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    if detail == "compact":
        return [compact_chat(row) for row in rows]
    return [{k: _detach(v) for k, v in row.items()} for row in rows]


def _status(db, get_quotas, demo_baseline):
    db.refresh()
    stats = db.stats()
    suggestions = []
    if stats["human_takeover_chats"] > 0:
        suggestions.append(
            f"有 {stats['human_takeover_chats']} 条 HR 会话触发人工接管条件，请用 boss_seeker_query_chats(requires_human=True) 核对。"
        )
    if stats["by_status"].get("new", 0) > 0:
        suggestions.append(
            f"有 {stats['by_status']['new']} 个新岗位尚未抓取完整 JD，可按需用 boss_seeker_view_job 补全后再评分。"
        )
    payload = {
        **stats,
        "cursor": db.cursor(),
        "suggestions": suggestions,
    }
    if get_quotas is not None:
        payload["quotas"] = get_quotas()
    if demo_baseline:
        payload.update(demo=True, demo_baseline=demo_baseline)
    return payload


def register_seeker_reads(mcp, get_db, *, get_quotas=None, demo_baseline=None):
    @mcp.tool(annotations=LOCAL_READ)
    @guarded
    async def boss_seeker_status() -> dict:
        """只读求职本地进度、状态分布、待人工接管会话数与当日安全配额，无需浏览器。"""
        db = get_db()
        return await db.run(_status, db, get_quotas, demo_baseline)

    @mcp.tool(annotations=LOCAL_READ)
    @guarded
    async def boss_seeker_query_jobs(
        status: str = "",
        city: str = "",
        source: str = "",
        keyword: str = "",
        *,
        min_salary_k: Annotated[int, Field(gt=0, strict=True)] | None = None,
        has_risk: bool | None = None,
        date_from: str = "",
        limit: PositiveCount = 50,
        offset: Annotated[int, Field(ge=0, strict=True)] = 0,
        encrypt_job_id: str | None = None,
        detail: Detail = "compact",
        since: str | None = None,
    ) -> list[dict]:
        """只读本地求职岗位库。默认返回 compact 摘要；查单个岗位 JD 用 encrypt_job_id + detail=full。

        增量同步仅传 since（上次 cursor）和 limit，不可混用其他筛选、offset 或 detail=full。
        """
        db = get_db()
        if since is not None:
            if any(
                (
                    status,
                    city,
                    source,
                    keyword,
                    min_salary_k is not None,
                    has_risk is not None,
                    date_from,
                    offset,
                    encrypt_job_id is not None,
                    detail != "compact",
                )
            ):
                raise ToolError(
                    "增量查询只支持 since 和 limit，请移除其他筛选、偏移和完整模式。"
                )
            return await db.run(_delta_jobs, db, since, limit)
        if encrypt_job_id is not None and not encrypt_job_id.strip():
            raise ToolError("encrypt_job_id 不能为空，请提供确切岗位编号或省略该参数。")
        return await db.run(
            _query_jobs,
            db,
            detail=detail,
            status=status or None,
            min_salary_k=min_salary_k,
            city=city or None,
            source=source or None,
            source_keyword=keyword or None,
            has_risk=has_risk,
            date_from=date_from or None,
            encrypt_job_id=encrypt_job_id,
            offset=offset,
            limit=limit,
        )

    @mcp.tool(annotations=LOCAL_READ)
    @guarded
    async def boss_seeker_query_chats(
        category: str = "",
        *,
        requires_human: bool | None = None,
        unread_only: bool = False,
        encrypt_job_id: str = "",
        chat_id: str | None = None,
        offset: Annotated[int, Field(ge=0, strict=True)] = 0,
        limit: PositiveCount = 50,
        detail: Detail = "compact",
    ) -> list[dict]:
        """只读本地已同步的 HR 收件箱摘要，不打开浏览器。可按人工接管标记、消息类别或未读筛选。"""
        if chat_id is not None and not chat_id.strip():
            raise ToolError("chat_id 不能为空，请提供确切会话编号或省略该参数。")
        db = get_db()
        return await db.run(
            _query_chats,
            db,
            detail=detail,
            requires_human=requires_human,
            category=category or None,
            unread_only=unread_only,
            encrypt_job_id=encrypt_job_id or None,
            chat_id=chat_id,
            offset=offset,
            limit=limit,
        )

    return boss_seeker_status, boss_seeker_query_jobs, boss_seeker_query_chats
