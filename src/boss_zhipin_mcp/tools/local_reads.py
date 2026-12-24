from copy import deepcopy
from typing import Annotated, Literal

from fastmcp.exceptions import ToolError
from pydantic import Field

from ..errors import guarded, problem
from ..storage import sync

Detail = Literal["compact", "full"]
PositiveCount = Annotated[int, Field(gt=0, strict=True)]
COMPACT_FIELDS = (
    "expectId",
    "name",
    "status",
    "title",
    "experience",
    "expectCity",
    "score",
)
LOCAL_READ = {"readOnlyHint": True, "openWorldHint": False}
_IMMUTABLE_TYPES = (str, int, float, bool)


def _detach(value):
    if value is None or type(value) in _IMMUTABLE_TYPES:
        return value
    if isinstance(value, list):
        return [_detach(item) for item in value]
    if isinstance(value, dict):
        return {k: _detach(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return tuple(_detach(item) for item in value)
    return deepcopy(value)


def compact(row):
    return {key: _detach(row[key]) for key in COMPACT_FIELDS if key in row}


def _query(db, *, detail="full", **filters):
    db.refresh()
    try:
        rows = db.query(**filters)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    if detail == "compact":
        return [compact(row) for row in rows]
    return [{k: _detach(v) for k, v in row.items()} for row in rows]


def _delta(db, since, limit):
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
    return [summary] + [{**compact(row), "change": kind} for kind, row in changes]


def _status(db, demo_baseline):
    db.refresh()
    s = db.stats()
    suggestions = []
    if s["by_status"].get("legacy", 0) > 0:
        suggestions.append(
            f"有 {s['by_status']['legacy']} 条 legacy 历史记录，仅含旧版编号。"
        )
    non_legacy = s["total"] - s["by_status"].get("legacy", 0)
    no_url = s["without_share_url"] - s["by_status"].get("legacy", 0)
    if no_url > 0 and non_legacy > 0:
        suggestions.append(
            f"有 {no_url} 条非历史记录缺少链接。需要名单时可用 boss_query_db(has_share_url=False)。"
        )

    return {
        **s,
        **({"demo": True, "demo_baseline": demo_baseline} if demo_baseline else {}),
        "cursor": db.cursor(),
        "suggestions": suggestions,
    }


def register_local_reads(mcp, get_db, *, demo_baseline=None):
    @mcp.tool(annotations=LOCAL_READ)
    @guarded
    async def boss_query_db(
        status: str = "",
        has_share_url: bool | None = None,
        keyword: str = "",
        date_from: str = "",
        limit: PositiveCount = 50,
        *,
        offset: Annotated[int, Field(ge=0, strict=True)] = 0,
        expect_id: str | None = None,
        detail: Detail = "compact",
        since: str | None = None,
    ) -> list[dict]:
        """只读本地库，按状态、链接、来源关键词或日期（含当天）筛选后分页，无匹配返回 []。

        单人详情用 expect_id 和 detail=full。增量用上次 cursor 作为 since，仅可搭配 limit；
        首项含 next_cursor 和 has_more，处理成功后再推进。CURSOR_EXPIRED 时必须重新同步。
        """
        db = get_db()
        if since is not None:
            if any(
                (
                    status,
                    has_share_url is not None,
                    keyword,
                    date_from,
                    offset,
                    expect_id is not None,
                    detail != "compact",
                )
            ):
                raise ToolError(
                    "增量查询只支持 since 和 limit，请移除其他筛选、偏移和完整模式。"
                )
            return await db.run(_delta, db, since, limit)
        if expect_id is not None and not expect_id.strip():
            raise ToolError("expect_id 不能为空，请提供确切编号或省略该参数。")
        return await db.run(
            _query,
            db,
            detail=detail,
            status=status or None,
            has_share_url=has_share_url,
            source_keyword=keyword or None,
            date_from=date_from or None,
            limit=limit,
            offset=offset,
            expect_id=expect_id,
        )

    @mcp.tool(annotations=LOCAL_READ)
    @guarded
    async def boss_pipeline_status() -> dict:
        """只读本地进度、今日新增和状态分布。仅需统计时不必再查名单；增量沿用旧游标，不能用最新 cursor 覆盖未读进度。"""
        db = get_db()
        return await db.run(_status, db, demo_baseline)

    return boss_query_db, boss_pipeline_status
