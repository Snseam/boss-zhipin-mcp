"""Platform browser MCP tools for BOSS Zhipin job seekers (search, recommend, view, greet)."""

from __future__ import annotations

from urllib.parse import urlsplit

from fastmcp.exceptions import ToolError

from ..browser.driver import loaded_driver_errors
from ..browser.urls import is_boss_url, valid_job_id
from ..errors import _failure, guarded, problem
from ..seeker_runtime import SeekerToolGroup, seeker_browser_action
from ..services import chat_triage
from ..storage.backend import DatabaseChanged
from .seeker_reads import Detail, PositiveCount, compact_job

_NO_GREET_STATUSES = frozenset(
    ("greeted", "replied", "interviewing", "offer", "ignored", "expired")
)


def _format_jobs(db, rows, detail):
    if detail == "full":
        return rows
    return [compact_job(db.get(r["encryptJobId"]) or r) for r in rows]


def _store_jobs(db, rows, source, keyword, detail):
    new_rows, refreshed = db.add_jobs(rows, source=source, source_keyword=keyword)
    return new_rows, refreshed, db.total, _format_jobs(db, new_rows, detail)


class SeekerPlatformTools(SeekerToolGroup):
    @guarded
    @seeker_browser_action
    async def boss_seeker_login(self) -> dict:
        """检查或等待 BOSS 直聘求职者（牛人）账号登录，若为招聘者身份会阻断提示切换。"""
        browser = await self.runtime.get_browser()
        return await browser.login()

    def _resolve_keywords(self, keyword: str, keywords: list[str] | None) -> list[str]:
        if keywords is not None:
            if not keywords or any(
                not isinstance(kw, str) or not kw.strip() for kw in keywords
            ):
                raise ToolError("keywords 必须是非空字符串列表，请移除空白项。")
            return list(dict.fromkeys(kw.strip() for kw in keywords))
        if keyword.strip():
            return [keyword.strip()]
        configured = (self.runtime.profile or {}).get("keywords")
        if isinstance(configured, list) and configured:
            return list(
                dict.fromkeys(
                    kw.strip()
                    for kw in configured
                    if isinstance(kw, str) and kw.strip()
                )
            )
        raise ToolError("请提供搜索关键词，或在 seeker_profile.yaml 中配置 keywords。")

    async def _search_one_term(self, actions, term: str, filters: dict, count: int):
        try:
            return await actions.search.search_jobs(
                term,
                city=filters["city"],
                experience=filters["experience"],
                degree=filters["degree"],
                salary=filters["salary"],
                count=count,
            )
        except (*loaded_driver_errors(), RuntimeError, TimeoutError):
            return (
                [
                    {
                        "error": "search_failed",
                        "message": "岗位搜索失败，请检查浏览器。",
                    }
                ],
                [],
            )

    @guarded
    @seeker_browser_action
    async def boss_seeker_search_jobs(
        self,
        keyword: str = "",
        city: str = "",
        experience: str = "",
        degree: str = "",
        salary: str = "",
        *,
        keywords: list[str] | None = None,
        count_per_keyword: PositiveCount = 30,
        detail: Detail = "compact",
    ) -> list[dict]:
        """在 BOSS 求职端按关键词和城市/经验/学历/薪资筛选搜索岗位，拦截明文 JSON 并去重入库。"""
        terms = self._resolve_keywords(keyword, keywords)
        actions = await self.runtime.get_actions()
        db = self.runtime.db
        filters = {
            "city": city,
            "experience": experience,
            "degree": degree,
            "salary": salary,
        }
        all_new: list[dict] = []
        total_fetched = total_refreshed = 0
        unapplied_all: list[str] = []

        for idx, term in enumerate(terms):
            raw, unapplied = await self._search_one_term(
                actions, term, filters, count_per_keyword
            )
            unapplied_all.extend(f for f in unapplied if f not in unapplied_all)
            if raw and (raw[0].get("error") or raw[0].get("needs_verification")):
                return await self._partial_search(
                    raw[0], idx, unapplied_all, all_new, detail
                )
            try:
                new_rows, refreshed, _, _ = await db.run(
                    _store_jobs, db, raw, "search", term, detail
                )
            except (DatabaseChanged, OSError) as exc:
                issue = _failure("boss_seeker_search_jobs", exc)
                return await self._partial_search(
                    issue, idx, unapplied_all, all_new, detail
                )
            total_fetched += len(raw)
            total_refreshed += refreshed
            all_new.extend(new_rows)

        formatted = await db.run(_format_jobs, db, all_new, detail)
        stats = {
            "_stats": True,
            "keywords": terms,
            "total_fetched": total_fetched,
            "new": len(all_new),
            "refreshed": total_refreshed,
            "duplicates": max(0, total_fetched - len(all_new)),
            "cumulative_seen": await db.run(lambda: db.total),
        }
        if unapplied_all:
            stats["unapplied_filters"] = unapplied_all
            stats["warning"] = "部分筛选条件未映射到平台代码，请在本地排雷筛选中复核。"
        return [stats] + formatted

    async def _partial_search(
        self, head: dict, completed: int, unapplied: list[str], rows: list[dict], detail
    ) -> list[dict]:
        notice = {**head, "_partial": True, "completed_keywords": completed}
        if unapplied:
            notice["unapplied_filters"] = unapplied
        try:
            formatted = await self.runtime.db.run(
                _format_jobs, self.runtime.db, rows, detail
            )
        except (DatabaseChanged, OSError):
            formatted = rows if detail == "full" else [compact_job(r) for r in rows]
        return [notice] + formatted

    @guarded
    @seeker_browser_action
    async def boss_seeker_recommend_jobs(
        self,
        count: PositiveCount = 30,
        *,
        detail: Detail = "compact",
    ) -> list[dict]:
        """拉取 BOSS 求职端个性化推荐职位流，拦截明文 JSON 并去重入库。"""
        actions = await self.runtime.get_actions()
        raw = await actions.search.recommend_jobs(count=count)
        if raw and (raw[0].get("error") or raw[0].get("needs_verification")):
            return [raw[0]]
        db = self.runtime.db
        new_rows, refreshed, total, rows = await db.run(
            _store_jobs, db, raw, "recommend", "", detail
        )
        stats = {
            "_stats": True,
            "source": "recommend",
            "total_fetched": len(raw),
            "new": len(new_rows),
            "refreshed": refreshed,
            "duplicates": max(0, len(raw) - len(new_rows)),
            "cumulative_seen": total,
        }
        return [stats] + rows

    @guarded
    @seeker_browser_action
    async def boss_seeker_view_job(self, encrypt_job_id: str) -> dict:
        """按 encrypt_job_id 打开岗位详情页，补齐完整 JD、真实福利标签、HR 活跃度及上下线状态。"""
        if not valid_job_id(encrypt_job_id):
            raise ToolError("encrypt_job_id 格式无效，请提供确切的岗位编号。")
        db = self.runtime.db
        existing = await db.run(db.get, encrypt_job_id) or {}
        actions = await self.runtime.get_actions()
        result = await actions.search.view_job(
            encrypt_job_id,
            job_url=existing.get("jobUrl", ""),
            security_id=existing.get("securityId", ""),
            lid=existing.get("lid", ""),
        )
        if result.get("error") == "target_mismatch":
            return problem(
                "TARGET_MISMATCH", result["message"], error="target_mismatch"
            )
        if result.get("error") or result.get("needs_verification"):
            return result
        if existing:
            await db.run(db.record_view, encrypt_job_id, result)
        return result

    @guarded
    @seeker_browser_action
    async def boss_seeker_debug_page(self) -> dict:
        """只返回 BOSS 求职端页面结构，不返回正文、HTML、表单值或链接参数。"""
        browser = await self.runtime.get_browser()
        page = browser.page
        if not is_boss_url(page.url):
            return problem(
                "BROWSER_UNAVAILABLE", "请先在 BOSS 求职者页面核对登录状态。"
            )
        origin = f"https://{urlsplit(page.url).hostname}"
        structure = await page.evaluate("""() => {
            const shape = el => ({
                tag: el.tagName, childCount: el.children.length, visible: el.offsetParent !== null
            });
            const sample = (sel, limit) => Array.from(document.querySelectorAll(sel)).slice(0, limit).map(shape);
            return {
                forms: sample('input, textarea, select, [contenteditable="true"]', 20),
                iframes: sample('iframe', 5),
                topLevel: sample('body > *', 15),
                mainChildren: sample('main > *, .main > *, .chat-wrap > *', 40),
                contentHtml: ''
            };
        }""")
        return {"url": origin, "title": "", "structure": structure}

    @guarded
    @seeker_browser_action
    async def boss_seeker_greet_job(
        self,
        encrypt_job_id: str,
        message: str = "",
        *,
        expected_title: str = "",
        expected_company: str = "",
    ) -> dict:
        """对用户明确确认的单个岗位发起沟通（受日上限、冷却与身份核对保护）。

        结果返回 unknown 表示无法核实平台送达，禁止自动重试或自动写入 greeted。
        """
        if not valid_job_id(encrypt_job_id):
            raise ToolError("请提供用户确认的有效 encrypt_job_id，编号格式须合法。")
        if message:
            out_check = chat_triage.check_outgoing_safety(message)
            if out_check["blocked"]:
                return problem(
                    "HUMAN_TAKEOVER_REQUIRED",
                    f"招呼语触发安全闸门（{'；'.join(out_check['reasons'])}），已阻止发送，请修改文案或由本人处理。",
                    reasons=out_check["reasons"],
                )
        db = self.runtime.db
        record = await db.run(db.get, encrypt_job_id)
        if record and record.get("status") in _NO_GREET_STATUSES:
            return problem(
                "INVALID_ARGUMENT",
                f"该岗位当前状态为 {record['status']}，已阻止重复或无效沟通。",
            )
        title = expected_title.strip() or (record or {}).get("jobName", "").strip()
        company = (
            expected_company.strip() or (record or {}).get("brandName", "").strip()
        )
        if not title or not company:
            raise ToolError(
                "缺少 expected_title 或 expected_company 核对信息，请先入库该岗位或显式传入职位名与公司名。"
            )
        actions = await self.runtime.get_actions()
        result = await actions.contact.greet_job(
            encrypt_job_id,
            message,
            job_url=(record or {}).get("jobUrl", ""),
            security_id=(record or {}).get("securityId", ""),
            lid=(record or {}).get("lid", ""),
            expected_title=title,
            expected_company=company,
        )
        if result.get("error") == "target_mismatch":
            return problem(
                "TARGET_MISMATCH", result["message"], error="target_mismatch"
            )
        if result.get("status") in ("error", "blocked", "unknown", "already_greeted"):
            return result
        return {
            **result,
            "status": "unknown",
            "message": "未核实沟通结果，请人工检查会话，不要重复发送。",
        }
