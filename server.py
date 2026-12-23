"""BOSS 直聘招聘者 MCP Server — 候选人筛选与评估."""

import argparse
import asyncio
import importlib
import inspect
import logging
import os
import re
import sys
from functools import wraps
from typing import Annotated, Literal
from urllib.parse import urlsplit

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if _BASE_DIR not in sys.path:
    sys.path.insert(0, _BASE_DIR)

from diagnostics import SERVER_VERSION, run_check, valid_profile


def parse_cli_args(argv=None) -> argparse.Namespace:
    """Parse CLI arguments for MCP server startup."""
    parser = argparse.ArgumentParser(description="BOSS 直聘招聘者 MCP Server")
    parser.add_argument(
        "--transport",
        default="stdio",
        choices=["stdio", "http", "streamable-http"],
        help="MCP transport mode (default: stdio)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8090,
        help="Port for streamable-http transport (default: 8090)",
    )
    parser.add_argument(
        "--show-banner",
        action="store_true",
        help="Show FastMCP startup banner on stderr",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Run startup self-check and exit without starting the server",
    )
    return parser.parse_args(argv)


if __name__ == "__main__" and parse_cli_args().check:
    raise SystemExit(run_check())

logging.basicConfig(stream=sys.stderr, level=logging.INFO)

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from playwright.async_api import Error as PlaywrightError
from pydantic import Field

import browser as browser_mod
import candidate_db as candidate_db_mod
import evaluator as evaluator_mod
import scraper as scraper_mod
from browser import BossBrowser
from candidate_db import CandidateDB
from config import CANDIDATE_DB_FILE, DEDUP_FILE, PROFILE, PROFILE_INVALID
from evaluator import CandidateEvaluator
from local_reads import (
    LOCAL_READ,
    Detail,
    PositiveCount,
    _compact,
    register_local_reads,
)
from scraper import BossScraper
from tool_errors import _failure, guarded, problem

mcp = FastMCP("boss-recruiter", version=SERVER_VERSION)

# Shared instances
_browser: BossBrowser | None = None
_scraper: BossScraper | None = None
_evaluator = CandidateEvaluator()

# --- Candidate database (replaces bare-ID dedup set) ---

_db = CandidateDB(CANDIDATE_DB_FILE)


# --- Browser/scraper helpers ---


async def get_browser() -> BossBrowser:
    global _browser, _scraper
    if _browser is None or not _browser.is_alive:
        if _browser is not None:
            if _browser.recover_recruiter_page():
                _scraper = None
                return _browser
            try:
                await _browser.close()
            except (PlaywrightError, RuntimeError, OSError):
                logging.getLogger(__name__).warning(
                    "Could not close the previous browser; check the CDP connection."
                )
        _browser = BossBrowser()
        await _browser.launch()
        _scraper = None
    return _browser


async def get_scraper() -> BossScraper:
    global _scraper
    browser = await get_browser()
    if _scraper is None:
        _scraper = BossScraper(browser)
    return _scraper


_page_lock = asyncio.Lock()


def browser_action(fn):
    @wraps(fn)
    async def run(*args, **kwargs):
        if _page_lock.locked():
            issue = problem(
                "BROWSER_UNAVAILABLE",
                "已有浏览器操作进行中，本次未执行。请等待后核对页面。",
            )
            if fn.__name__ in ("boss_search_candidates", "boss_multi_search"):
                return [issue]
            return issue
        async with _page_lock:
            return await fn(*args, **kwargs)

    return run


# --- Tools ---


@mcp.tool()
@guarded
@browser_action
async def boss_login() -> dict:
    """登录 BOSS 直聘招聘者账号。

    首次使用需要在弹出的浏览器中手动完成登录（扫码或短信验证）。
    登录失效或需要安全验证时请人工处理。
    """
    browser = await get_browser()
    return await browser.login()


boss_query_db, boss_pipeline_status = register_local_reads(mcp, lambda: _db)


def _search_rows(rows, detail):
    if detail == "full":
        return rows
    try:
        return [_compact(_db.get(row["expectId"]) or row) for row in rows]
    except OSError:
        return [_compact(row) for row in rows]


def _filter_notice(**filters):
    ignored = [key for key, value in filters.items() if value]
    if not ignored:
        return {}
    return {
        "unapplied_filters": ignored,
        "warning": "仅按关键词搜索，列出的条件未应用，请人工核对。",
    }


@mcp.tool()
@guarded
@browser_action
async def boss_search_candidates(
    keyword: str,
    city: str = "",
    experience: str = "",
    salary: str = "",
    count: PositiveCount = 30,
    *,
    detail: Detail = "compact",
) -> list[dict]:
    """按关键词在招聘者端搜索，最多处理 count 张卡片，去重后写入本地库。

    返回统计和新增摘要。city、experience、salary 暂不生效，见 unapplied_filters。
    detail=full 才返回原搜索字段。已有数据请优先用 boss_query_db。
    """
    if not keyword.strip():
        raise ToolError("搜索关键词不能为空，请提供一个明确的岗位关键词。")
    notice = _filter_notice(city=city, experience=experience, salary=salary)
    all_candidates, stop = await _search_keyword(keyword.strip(), count)
    if stop:
        return [{**stop, **notice}]
    new_candidates = _save_search(all_candidates, keyword.strip())

    stats = {
        "_stats": True,
        "total_fetched": len(all_candidates),
        "new": len(new_candidates),
        "duplicates": len(all_candidates) - len(new_candidates),
        "cumulative_seen": _db.total,
        **notice,
    }
    return [stats] + _search_rows(new_candidates, detail)


def _stop_required(result):
    return (
        result.get("needs_verification")
        or result.get("error_code") == "TARGET_MISMATCH"
        or result.get("error")
        in ("risk_control", "login_required", "rate_limit", "share_panel_open")
    )


async def _search_keyword(keyword, count):
    scraper = await get_scraper()
    try:
        raw = await scraper.search_candidates(keyword, count=count)
    except (PlaywrightError, RuntimeError, TimeoutError):
        raw = [{"error": "search_failed", "message": "搜索失败，请检查浏览器状态。"}]
    if not raw or not (raw[0].get("error") or raw[0].get("needs_verification")):
        return raw[:count], None
    if _stop_required(raw[0]):
        return [], raw[0]
    browser = await get_browser()
    return [], await browser.check_and_screenshot_verification() or raw[0]


def _save_search(raw, keyword):
    new = []
    for row in raw:
        if row.get("expectId") and _db.add(row, source_keyword=keyword):
            new.append(row)
    if new:
        _db._save()
    else:
        _db._check_revision()
    return new


async def _checked_view(scraper, index, expected):
    if not expected or index is None or index < 0:
        return {"error": "候选人标识或索引无效，请重新核对当前列表。"}
    result = await scraper.view_candidate_by_index(index, expected=expected)
    if result.get("error") == "target_mismatch":
        return problem("TARGET_MISMATCH", result["message"], error="target_mismatch")
    if result.get("error") or result.get("needs_verification"):
        return result
    if (result.get("ids") or {}).get("expectId") != expected:
        message = "无法核实候选人身份，未写入记录。请重新核对当前列表。"
        return problem("TARGET_MISMATCH", message, error=message)
    if not result.get("screenshots") and not result.get("share_url"):
        return {"error": "未取得简历或分享链接，请人工核对页面。"}
    _save_view(expected, result.get("share_url"))
    return result


def _save_view(expected, share_url):
    record = _db.get(expected)
    if not record:
        _db._check_revision()
        return
    _db.update(
        expected,
        status="viewed" if record.get("status") == "new" else None,
        share_url=share_url or None,
    )


async def _view_batch(rows, stats):
    stats.update(viewed=0, view_failed=0)
    if not rows:
        return None
    try:
        scraper = await get_scraper()
        browser = await get_browser()
    except (PlaywrightError, RuntimeError, OSError) as exc:
        return _failure("boss_multi_search", exc)
    return await _view_rows(scraper, browser, rows, stats)


async def _view_rows(scraper, browser, rows, stats):
    for row in rows:
        try:
            result = await _checked_view(scraper, row.get("index"), row["expectId"])
        except (
            PlaywrightError,
            RuntimeError,
            candidate_db_mod.DatabaseChanged,
            OSError,
        ) as exc:
            stats["view_failed"] += 1
            return _failure("boss_multi_search", exc)
        if result.get("error") or result.get("needs_verification"):
            stats["view_failed"] += 1
            if _stop_required(result):
                return result
            try:
                verify = await browser.check_and_screenshot_verification()
            except (PlaywrightError, RuntimeError, OSError) as exc:
                return _failure("boss_multi_search", exc)
            if verify:
                return verify
            continue
        stats["viewed"] += 1
        if result.get("share_url"):
            row["share_url"] = result["share_url"]
    return None


async def _batch_search_keyword(keyword, count):
    try:
        raw, stop = await _search_keyword(keyword, count)
    except (PlaywrightError, RuntimeError, OSError) as exc:
        return [], [], _failure("boss_multi_search", exc)
    if stop:
        return [], [], stop
    try:
        return raw, _save_search(raw, keyword), None
    except (candidate_db_mod.DatabaseChanged, OSError) as exc:
        return [], [], _failure("boss_multi_search", exc)


def _require_profile():
    if PROFILE_INVALID or not valid_profile(PROFILE):
        raise ToolError(
            "岗位配置无效，请运行 server.py --check 并按示例修复后重启服务。"
        )


def _keywords(keywords):
    if keywords is None:
        keywords = PROFILE.get("keywords")
    if not isinstance(keywords, list) or not keywords:
        raise ToolError("没有搜索关键词，请传入非空 keywords 列表或在配置中设置。")
    if any(not isinstance(kw, str) or not kw.strip() for kw in keywords):
        raise ToolError("keywords 包含无效关键词，请移除空白或非文本项。")
    return list(dict.fromkeys(kw.strip() for kw in keywords))


@mcp.tool()
@guarded
@browser_action
async def boss_multi_search(
    keywords: list[str] | None = None,
    city: str = "",
    experience: str = "",
    count_per_keyword: PositiveCount = 50,
    auto_view: bool = True,
    *,
    detail: Detail = "compact",
) -> list[dict]:
    """按指定或配置中的关键词搜索并写库。city、experience 未应用，见 unapplied_filters。

    auto_view 默认会逐人查看并保存截图；只需列表时设为 false。
    返回统计和新增摘要，detail=full 返回原搜索字段。遇验证、限流或登录要求停止。
    """
    _require_profile()
    keywords = _keywords(keywords)
    city = city or PROFILE.get("job", {}).get("city", "")
    filters = _filter_notice(city=city, experience=experience)
    initial_total = _db.total
    all_new_candidates = []
    per_keyword_stats = []
    for i, kw in enumerate(keywords):
        raw, new, stop = await _batch_search_keyword(kw, count_per_keyword)
        if stop:
            notice = {**stop, **filters, "_partial": True, "completed_keywords": i}
            return (
                [notice] + per_keyword_stats + _search_rows(all_new_candidates, detail)
            )
        stats = {
            "_keyword_stats": True,
            "keyword": kw,
            "order": i + 1,
            "fetched": len(raw),
            "new": len(new),
            "duplicates": len(raw) - len(new),
        }
        per_keyword_stats.append(stats)
        for row in new:
            row["_source_keyword"] = kw
        all_new_candidates.extend(new)
        if auto_view:
            stop = await _view_batch(new, stats)
            if stop:
                notice = {
                    **stop,
                    **filters,
                    "_partial": True,
                    "completed_keywords": i,
                    "viewed_before_stop": stats["viewed"],
                }
                return (
                    [notice]
                    + per_keyword_stats
                    + _search_rows(all_new_candidates, detail)
                )

    current_total = _db.total
    summary = {
        **filters,
        "_stats": True,
        "_multi_search": True,
        "keywords_count": len(keywords),
        "total_new": len(all_new_candidates),
        "total_fetched": sum(s["fetched"] for s in per_keyword_stats),
        "total_duplicates": sum(s["duplicates"] for s in per_keyword_stats),
        "cumulative_seen": current_total,
        "new_this_session": current_total - initial_total,
    }
    if auto_view:
        summary["total_viewed"] = sum(s.get("viewed", 0) for s in per_keyword_stats)
        summary["total_view_failed"] = sum(
            s.get("view_failed", 0) for s in per_keyword_stats
        )

    return [summary] + per_keyword_stats + _search_rows(all_new_candidates, detail)


@mcp.tool()
@guarded
async def boss_clear_dedup(
    expect_ids: list[str] | None = None,
    status: str | None = None,
    before_date: str | None = None,
    confirmation_token: str | None = None,
) -> dict:
    """按条件永久删除完整候选人记录（包括备注、评分和链接），不支持无条件清空。

    仅提供一个条件：非空 expect_ids、精确 status 或首次发现日期早于 before_date
    （YYYY-MM-DD，不含当天）。首次不传 confirmation_token，只预览 matched 数量。
    先向用户说明范围、数量和不可恢复性，停止等待明确同意。不得自动确认。
    确认后 5 分钟内在同一服务提交相同条件及最新预览的单次 confirmation_token。
    """
    try:
        return _db.cleanup(
            expect_ids=expect_ids,
            status=status,
            before_date=before_date,
            confirmation_token=confirmation_token,
        )
    except candidate_db_mod.DatabaseChanged as exc:
        return problem("DATA_CONFLICT", str(exc), cleared=0)
    except candidate_db_mod.InvalidPreview as exc:
        return problem("PREVIEW_INVALID", str(exc), cleared=0)
    except ValueError as exc:
        return problem("INVALID_ARGUMENT", str(exc), cleared=0)
    except OSError:
        return problem(
            "STORAGE_ERROR",
            "无法读写候选人库，请检查权限和其他写入进程后重新预览。",
            cleared=0,
        )


@mcp.tool()
@guarded
@browser_action
async def boss_view_candidate(profile_url: str) -> dict:
    """查看候选人详细简历。

    Args:
        profile_url: 候选人的 BOSS 直聘个人页面 URL

    Returns:
        结构化简历数据
    """
    if not browser_mod.is_boss_url(profile_url):
        raise ToolError("仅允许 BOSS 直聘 HTTPS 地址，请核对个人页面链接。")
    scraper = await get_scraper()
    return await scraper.view_candidate(profile_url)


@mcp.tool()
@guarded
@browser_action
async def boss_view_by_index(index: int) -> dict:
    """点击搜索结果中第 N 个候选人，查看详细简历并提取分享链接。

    仅在已确认当前列表和索引时使用，优先用 boss_view_by_expect_id。
    页面变化、身份不明时停止，获取链接后仅更新匹配的已有记录。

    Args:
        index: 候选人在搜索结果中的索引（0-based，来自搜索结果的 index 字段）

    Returns:
        候选人简历截图路径 + 分享链接
    """
    scraper = await get_scraper()
    visible = await scraper.get_visible_expect_ids()
    if not 0 <= index < len(visible):
        return {"error": "索引超出范围，请重新核对当前列表。"}
    return await _checked_view(scraper, index, visible[index])


@mcp.tool()
@guarded
@browser_action
async def boss_view_by_expect_id(expect_id: str) -> dict:
    """通过 expectId 在当前搜索页面查找候选人并查看简历。

    自动在当前页面的候选人卡片中查找匹配的 expectId，
    找到后点击查看简历并提取分享链接。

    Args:
        expect_id: 候选人的 expectId

    Returns:
        候选人简历截图路径 + 分享链接，或错误信息
    """
    scraper = await get_scraper()
    visible = await scraper.get_visible_expect_ids()
    if not expect_id or visible.count(expect_id) != 1:
        return {
            "error": "无法在当前页面唯一定位候选人，请人工核对列表。",
            "visible_count": len(visible),
        }
    return await _checked_view(scraper, visible.index(expect_id), expect_id)


@mcp.tool()
@guarded
@browser_action
async def boss_greet_by_index(
    index: Annotated[int, Field(ge=0, strict=True)],
    message: str = "",
    *,
    expect_id: str,
) -> dict:
    """按当前索引和用户事先确认的 expect_id 联系一人。不得用当前页面编号代替已确认编号。

    点击可能产生外部操作。unknown 表示无法核实结果，请人工检查，禁止自动重试。
    不自动写入 greeted。
    """
    if not expect_id or expect_id.strip() != expect_id:
        raise ToolError("请提供用户确认的非空 expect_id，编号两端不能带空格。")
    scraper = await get_scraper()
    result = await scraper.greet_by_index(index, message, expect_id=expect_id)
    if result.get("error") == "target_mismatch":
        return problem("TARGET_MISMATCH", result["message"], error="target_mismatch")
    return _greeting_outcome(result)


def _greeting_outcome(result):
    if result.get("status") in ("error", "unknown"):
        return result
    return {
        **result,
        "status": "unknown",
        "message": "未核实沟通结果，请人工检查会话，不要重复发送。",
    }


@mcp.tool()
@guarded
async def boss_evaluate_candidate(
    resume: dict,
    job_requirements: str = "",
) -> dict:
    """用固定关键词进行简易评估。

    不调用模型，当前规则不使用 JD。评分仅供人工复核参考。
    建议直接在 Claude 对话中评估候选人，然后用 boss_update_candidate 回写评分。

    Args:
        resume: 候选人简历数据
        job_requirements: 岗位要求文本（当前规则不使用）

    Returns:
        评估结果：score (0-100), strengths, weaknesses, recommendation, summary
    """
    return _evaluator.evaluate(resume, job_requirements)


@mcp.tool()
@guarded
@browser_action
async def boss_send_greeting(
    profile_url: str,
    message: str = "",
) -> dict:
    """尝试联系候选人，须事先核对地址、内容及授权。unknown 时人工核实，不自动重试。

    Args:
        profile_url: 候选人的 BOSS 直聘个人页面 URL
        message: 自定义消息内容（可选）

    Returns:
        发送结果
    """
    if not browser_mod.is_boss_url(profile_url):
        raise ToolError("仅允许 BOSS 直聘 HTTPS 地址，请核对个人页面链接。")
    scraper = await get_scraper()
    return _greeting_outcome(await scraper.send_greeting(profile_url, message))


@mcp.tool()
@guarded
async def boss_update_candidate(
    expect_id: str,
    status: Literal["", "new", "viewed", "shortlisted", "greeted", "rejected"] = "",
    score: Annotated[int, Field(ge=0, le=100, strict=True)] | None = None,
    notes: str = "",
    share_url: str = "",
) -> dict:
    """更新候选人状态、评分或备注。

    Claude 在对话中评估候选人后，调用此工具将评分结果写回数据库。

    Args:
        expect_id: 候选人 expectId
        status: 新状态（new/viewed/shortlisted/greeted/rejected）
        score: 匹配度评分（0-100）
        notes: 备注信息
        share_url: 分享链接

    Returns:
        更新结果
    """
    fields = {}
    if status:
        fields["status"] = status
    if score is not None:
        fields["score"] = score
    if notes:
        fields["notes"] = notes
    if share_url:
        fields["share_url"] = share_url

    if not fields:
        return problem(
            "INVALID_ARGUMENT", "没有更新内容，请指定状态、评分、备注或链接。"
        )

    if _db.update(expect_id, **fields):
        return {"status": "success", "expect_id": expect_id, "updated": fields}
    return problem("NOT_FOUND", "未找到候选人，请核对 expect_id。")


# --- Pipeline tools: filter, score, export ---


def _exceeds_age_limit(value, maximum):
    if maximum is None:
        return False
    match = re.fullmatch(r"\s*(\d{1,3})\s*岁?\s*", str(value))
    return bool(match and int(match.group(1)) > maximum)


def _parse_max_salary(s):
    nums = re.findall(r"(\d+)", str(s).replace("面议", ""))
    return max(int(x) for x in nums) if nums else 0


def _score_candidate(c, scoring_cfg):
    domain_kw = scoring_cfg.get("domain_keywords", [])
    tech_kw = scoring_cfg.get("tech_keywords", [])
    bonus_kw = scoring_cfg.get("bonus_keywords", [])
    text = (c.get("fullText", "") + " " + " ".join(c.get("skills", []))).lower()
    score = 50
    domain_hits = [kw for kw in domain_kw if kw.lower() in text]
    score += min(len(domain_hits) * 8, 24)
    tech_hits = [kw for kw in tech_kw if kw.lower() in text]
    score += min(len(tech_hits) * 6, 24)
    bonus_hits = [kw for kw in bonus_kw if kw.lower() in text]
    if bonus_hits:
        score += 10
    edu = c.get("education", "")
    if "博士" in edu:
        score += 8
    elif "硕士" in edu:
        score += 4
    score += _salary_score(c.get("salary", ""))
    score += _experience_and_availability_score(c)
    return min(100, score), domain_hits, tech_hits


def _salary_score(salary):
    sal_max = _parse_max_salary(salary)
    if 0 < sal_max <= 25:
        return 6
    if 25 < sal_max <= 30:
        return 3
    return -5 if sal_max > 35 else 0


def _experience_and_availability_score(c):
    score = 0
    exp_m = re.search(r"(\d+)", c.get("experience", ""))
    if exp_m:
        yrs = int(exp_m.group(1))
        if 3 <= yrs <= 7:
            score += 5
        elif yrs < 2:
            score -= 5
    status = c.get("jobStatus", "")
    if "离职" in status:
        score += 4
    elif "月内" in status:
        score += 2
    return score


@mcp.tool()
@guarded
async def boss_filter_and_score(
    top_n: PositiveCount = 20,
    *,
    detail: Detail = "compact",
) -> list[dict]:
    """按本地规则评分并写库，不是只读查询。仅处理 new、viewed、shortlisted。

    Top N 标记为 shortlisted。返回统计、排名和摘要，detail=full 含命中词和正文片段。
    """
    _require_profile()
    filter_cfg = PROFILE.get("filter", {})
    scoring_cfg = PROFILE.get("scoring", {})
    max_age = filter_cfg.get("max_age")
    max_salary_k = filter_cfg.get("max_salary_k") or 35
    exclude_status = filter_cfg.get("exclude_status", ["暂不考虑"])
    # Get all candidates with data
    _db.refresh()
    all_candidates = _db.query(limit=None)
    all_candidates = [
        dict(c)
        for c in all_candidates
        if c.get("status") in ("new", "viewed", "shortlisted")
    ]

    # Hard filter
    passed = []
    filtered = {"age": 0, "salary": 0, "status": 0}
    for c in all_candidates:
        if _exceeds_age_limit(c.get("age"), max_age):
            filtered["age"] += 1
            continue
        sal_max = _parse_max_salary(c.get("salary", ""))
        if sal_max > max_salary_k and sal_max != 0:
            filtered["salary"] += 1
            continue
        if any(ex in c.get("jobStatus", "") for ex in exclude_status):
            filtered["status"] += 1
            continue
        passed.append(c)

    # Score and sort
    for c in passed:
        s, d, t = _score_candidate(c, scoring_cfg)
        c["_score"] = s
        c["_domain_hits"] = d
        c["_tech_hits"] = t
    passed.sort(key=lambda x: x["_score"], reverse=True)

    # Update top N in database
    top = passed[:top_n]
    _db.shortlist({c["expectId"]: c["_score"] for c in top})

    # Build result
    results = []
    for i, c in enumerate(top):
        if detail == "compact":
            results.append({"rank": i + 1, **_compact(_db.get(c["expectId"]))})
            continue
        results.append(
            {
                "rank": i + 1,
                "expectId": c.get("expectId", ""),
                "name": c.get("name", ""),
                "age": c.get("age", ""),
                "experience": c.get("experience", ""),
                "education": c.get("education", ""),
                "salary": c.get("salary", ""),
                "company": c.get("company", ""),
                "title": c.get("title", ""),
                "school": c.get("school", ""),
                "jobStatus": c.get("jobStatus", ""),
                "score": c["_score"],
                "domain_hits": c["_domain_hits"],
                "tech_hits": c["_tech_hits"],
                "share_url": c.get("share_url", ""),
                "fullText": c.get("fullText", "")[:300],
            }
        )

    return [
        {
            "_stats": True,
            "total_candidates": len(all_candidates),
            "filtered_out": filtered,
            "passed_filter": len(passed),
            "shortlisted": len(top),
        }
    ] + results


@mcp.tool(annotations=LOCAL_READ)
@guarded
async def boss_export_report(
    top_n: PositiveCount = 10,
    include_detail: bool = True,
) -> str:
    """从数据库导出候选人报告（Markdown 格式）。

    导出 shortlisted 状态的候选人，按评分排序，生成与 260325 文档一致的格式。
    包含 Top N 表格、跟进状态表、候选人详情卡片。

    Args:
        top_n: 导出前 N 名候选人，默认 10
        include_detail: 是否包含详情卡片，默认 True

    Returns:
        Markdown 格式的候选人报告文本
    """
    from datetime import datetime

    _db.refresh()
    shortlisted = _db.query(status="shortlisted", limit=None)
    shortlisted.sort(key=lambda x: x.get("score", 0), reverse=True)
    top = shortlisted[:top_n]

    if not top:
        return "没有 shortlisted 状态的候选人。请先运行 boss_filter_and_score。"

    today = datetime.now().strftime("%Y-%m-%d")
    _require_profile()
    job = PROFILE.get("job", {})

    lines = []
    title = job.get("title") or "未指定岗位"
    city = job.get("city") or ""
    lines.append(f"# {city + ' ' if city else ''}{title}候选人\n")
    lines.append(f"> 来源：BOSS 直聘搜索（{today}）")
    lines.append(f"> 岗位：{title} | {job.get('salary', '')} | {city}")

    db_stats = _db.stats()
    lines.append(f"> 搜索总量：{db_stats['total']} 人 → 精筛 Top {len(top)}")
    lines.append("")

    # Top N table
    lines.append(f"## Top {len(top)} 候选人\n")
    lines.append(
        "| # | 姓名 | 分数 | 年龄 | 经验 | 学历 | 公司 | 薪资 | 状态 | 院校 | BOSS链接 | 核心优势 |"
    )
    lines.append(
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"
    )
    for i, c in enumerate(top):
        url = c.get("share_url", "")
        link = f"[链接]({url})" if url else "待获取"
        ft = c.get("fullText", "")[:120].replace("\n", " ").replace("|", "/")
        lines.append(
            f"| {i+1} | **{c.get('name', '?')}** | {c.get('score', '?')} "
            f"| {c.get('age', '?')} | {c.get('experience', '?')} | {c.get('education', '?')} "
            f"| {c.get('company', '?')} | {c.get('salary', '?')} | {c.get('jobStatus', '?')} "
            f"| {c.get('school', '?')} | {link} | {ft} |"
        )
    lines.append("")

    # Follow-up table
    lines.append("## 跟进状态\n")
    lines.append("| 姓名 | 分数 | BOSS链接 | 沟通 | 简历 | 一面 | 二面 | 备注 |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
    for c in top:
        url = c.get("share_url", "")
        link = f"[链接]({url})" if url else "待获取"
        lines.append(
            f"| {c.get('name', '?')} | {c.get('score', '?')} "
            f"| {link} | - | - | - | - | |"
        )
    lines.append("")

    # Detail cards
    if include_detail:
        lines.append("---\n")
        lines.append("## 候选人详情\n")
        for i, c in enumerate(top):
            url = c.get("share_url", "")
            lines.append(
                f"### {i+1}. {c.get('name', '?')}（{c.get('company', '?')}）{c.get('score', '?')}分\n"
            )
            if url:
                lines.append(f"> BOSS 链接：{url}\n")
            lines.append(
                f"**{c.get('age', '?')} | {c.get('experience', '?')} | {c.get('education', '?')} "
                f"| {c.get('jobStatus', '?')} | {c.get('salary', '?')} | {c.get('school', '?')}**\n"
            )
            ft = c.get("fullText", "")
            # Extract the description part (skip name/tags lines)
            desc_lines = [
                line.strip() for line in ft.split("\n") if len(line.strip()) > 20
            ]
            desc = " ".join(desc_lines[1:4]) if len(desc_lines) > 1 else ft[:300]
            lines.append(f"{desc[:400]}\n")
            lines.append("---\n")

    return "\n".join(lines)


# --- Utility tools ---


@mcp.tool()
@guarded
@browser_action
async def boss_debug_page() -> dict:
    """只返回 BOSS 页面结构，不返回表单值、正文、HTML 和链接参数。"""
    browser = await get_browser()
    page = browser.page
    if not browser_mod.is_boss_url(page.url):
        return problem("BROWSER_UNAVAILABLE", "请先在 BOSS 招聘者页面核对登录状态。")
    origin = f"https://{urlsplit(page.url).hostname}"
    structure = await page.evaluate("""() => {
        const shape = el => ({
            tag: el.tagName, childCount: el.children.length, visible: el.offsetParent !== null
        });
        const sample = (selector, limit) => Array.from(document.querySelectorAll(selector)).slice(0,limit).map(shape);
        return {
            forms: sample('input, textarea, select, [contenteditable="true"]', 20),
            iframes: sample('iframe', 5), topLevel: sample('body > *',15),
            mainChildren: sample('main > *, .main > *',40), contentHtml: ''
        };
    }""")
    return {
        "url": origin,
        "title": "",
        "structure": structure,
    }


@mcp.tool()
@guarded
@browser_action
async def boss_reload() -> dict:
    """热重载所有模块代码，无需重启 server。

    修改 scraper.py / browser.py / evaluator.py / candidate_db.py 后调用此工具即可生效。
    浏览器连接会保持不变。

    Returns:
        重载结果
    """
    global _scraper, _evaluator, _db

    try:
        importlib.reload(browser_mod)
        importlib.reload(scraper_mod)
        importlib.reload(evaluator_mod)
        importlib.reload(candidate_db_mod)

        if _browser is not None and _browser.is_alive:
            _scraper = scraper_mod.BossScraper(_browser)
        else:
            _scraper = None

        _evaluator = evaluator_mod.CandidateEvaluator()
        _db = candidate_db_mod.CandidateDB(
            CANDIDATE_DB_FILE, legacy_dedup_path=DEDUP_FILE
        )

        return {
            "status": "success",
            "message": "已重载 browser, scraper, evaluator, candidate_db 模块",
        }
    except (ImportError, SyntaxError, OSError, ValueError, RuntimeError):
        return {
            "status": "error",
            "message": "重载失败，请检查依赖和数据库格式后重启服务。",
        }


def run_server(argv: list[str] | None = None) -> int:
    """Run the MCP server with clean stdio hygiene."""
    global _db
    args = parse_cli_args(argv)
    if args.check:
        return run_check()

    if not os.path.exists(CANDIDATE_DB_FILE) and os.path.exists(DEDUP_FILE):
        _db = CandidateDB(CANDIDATE_DB_FILE, legacy_dedup_path=DEDUP_FILE)
    run_kwargs = {}
    try:
        params = inspect.signature(mcp.run).parameters
        if "show_banner" in params and not args.show_banner:
            run_kwargs["show_banner"] = False
    except (TypeError, ValueError):
        pass

    if args.transport in ("http", "streamable-http"):
        mcp.run(transport="streamable-http", port=args.port, **run_kwargs)
    else:
        mcp.run(**run_kwargs)
    return 0


if __name__ == "__main__":
    raise SystemExit(run_server())
