from fastmcp.exceptions import ToolError

from ..errors import _failure, guarded
from ..runtime import ToolGroup, browser_action, playwright_error
from ..storage import candidates as candidate_db_mod
from .local_reads import Detail, PositiveCount, compact
from .pages import checked_view


def _store_and_format(db, all_candidates, keyword, detail):
    new_candidates = db.add_candidates(all_candidates, keyword)
    if detail == "full":
        rows = new_candidates
    else:
        rows = [compact(db.get(row["expectId"]) or row) for row in new_candidates]
    return new_candidates, db.total, rows


def _total_and_rows(db, rows, detail):
    formatted = (
        rows
        if detail == "full"
        else [compact(db.get(row["expectId"]) or row) for row in rows]
    )
    return db.total, formatted


class SearchTools(ToolGroup):
    async def _search_rows(self, rows, detail):
        if detail == "full":
            return rows
        db = self.runtime.db
        try:
            return await db.run(
                lambda: [compact(db.get(row["expectId"]) or row) for row in rows]
            )
        except OSError:
            return [compact(row) for row in rows]

    def _filter_notice(self, **filters):
        ignored = [key for key, value in filters.items() if value]
        if not ignored:
            return {}
        return {
            "unapplied_filters": ignored,
            "warning": "仅按关键词搜索，列出的条件未应用，请人工核对。",
        }

    @guarded
    @browser_action
    async def boss_search_candidates(
        self,
        keyword: str,
        city: str = "",
        experience: str = "",
        salary: str = "",
        *,
        count: PositiveCount = 30,
        detail: Detail = "compact",
    ) -> list[dict]:
        """按关键词在招聘者端搜索，最多处理 count 张卡片，去重后写入本地库。

        返回统计和新增摘要。city、experience、salary 暂不生效，见 unapplied_filters。
        detail=full 才返回原搜索字段。已有数据请优先用 boss_query_db。
        """
        if not keyword.strip():
            raise ToolError("搜索关键词不能为空，请提供一个明确的岗位关键词。")
        notice = self._filter_notice(city=city, experience=experience, salary=salary)
        all_candidates, stop = await self._search_keyword(keyword.strip(), count)
        if stop:
            return [{**stop, **notice}]
        db = self.runtime.db
        new_candidates, total, rows = await db.run(
            _store_and_format, db, all_candidates, keyword.strip(), detail
        )

        stats = {
            "_stats": True,
            "total_fetched": len(all_candidates),
            "new": len(new_candidates),
            "duplicates": len(all_candidates) - len(new_candidates),
            "cumulative_seen": total,
            **notice,
        }
        return [stats] + rows

    def _stop_required(self, result):
        return (
            result.get("needs_verification")
            or result.get("error_code") == "TARGET_MISMATCH"
            or result.get("error")
            in ("risk_control", "login_required", "rate_limit", "share_panel_open")
        )

    async def _search_keyword(self, keyword, count):
        scraper = await self.runtime.get_actions()
        try:
            raw = await scraper.search.search_candidates(keyword, count=count)
        except (*playwright_error(), RuntimeError, TimeoutError):
            raw = [
                {"error": "search_failed", "message": "搜索失败，请检查浏览器状态。"}
            ]
        if not raw or not (raw[0].get("error") or raw[0].get("needs_verification")):
            return raw[:count], None
        if self._stop_required(raw[0]):
            return [], raw[0]
        browser = await self.runtime.get_browser()
        return [], await browser.check_and_screenshot_verification() or raw[0]

    async def _view_batch(self, rows, stats):
        stats.update(viewed=0, view_failed=0)
        if not rows:
            return None
        try:
            scraper = await self.runtime.get_actions()
            browser = await self.runtime.get_browser()
        except (*playwright_error(), RuntimeError, OSError) as exc:
            return _failure("boss_multi_search", exc)
        return await self._view_rows(scraper, browser, rows, stats)

    async def _view_rows(self, scraper, browser, rows, stats):
        for row in rows:
            try:
                result = await checked_view(
                    self.runtime.db, scraper, row.get("index"), row["expectId"]
                )
            except (
                *playwright_error(),
                RuntimeError,
                candidate_db_mod.DatabaseChanged,
                OSError,
            ) as exc:
                stats["view_failed"] += 1
                return _failure("boss_multi_search", exc)
            if result.get("error") or result.get("needs_verification"):
                stats["view_failed"] += 1
                if self._stop_required(result):
                    return result
                try:
                    verify = await browser.check_and_screenshot_verification()
                except (*playwright_error(), RuntimeError, OSError) as exc:
                    return _failure("boss_multi_search", exc)
                if verify:
                    return verify
                continue
            stats["viewed"] += 1
            if result.get("share_url"):
                row["share_url"] = result["share_url"]
        return None

    async def _batch_search_keyword(self, keyword, count):
        try:
            raw, stop = await self._search_keyword(keyword, count)
        except (*playwright_error(), RuntimeError, OSError) as exc:
            return [], [], _failure("boss_multi_search", exc)
        if stop:
            return [], [], stop
        try:
            db = self.runtime.db
            return raw, await db.run(db.add_candidates, raw, keyword), None
        except (candidate_db_mod.DatabaseChanged, OSError) as exc:
            return [], [], _failure("boss_multi_search", exc)

    def _keywords(self, keywords):
        if keywords is None:
            keywords = self.runtime.profile.get("keywords")
        if not isinstance(keywords, list) or not keywords:
            raise ToolError("没有搜索关键词，请传入非空 keywords 列表或在配置中设置。")
        if any(not isinstance(kw, str) or not kw.strip() for kw in keywords):
            raise ToolError("keywords 包含无效关键词，请移除空白或非文本项。")
        return list(dict.fromkeys(kw.strip() for kw in keywords))

    @guarded
    @browser_action
    async def boss_multi_search(
        self,
        keywords: list[str] | None = None,
        city: str = "",
        experience: str = "",
        count_per_keyword: PositiveCount = 50,
        *,
        auto_view: bool = True,
        detail: Detail = "compact",
    ) -> list[dict]:
        """按指定或配置中的关键词搜索并写库。city、experience 未应用，见 unapplied_filters。

        auto_view 默认会逐人查看并保存截图；只需列表时设为 false。
        返回统计和新增摘要，detail=full 返回原搜索字段。遇验证、限流或登录要求停止。
        """
        self.runtime.require_profile()
        keywords = self._keywords(keywords)
        city = city or self.runtime.profile.get("job", {}).get("city", "")
        filters = self._filter_notice(city=city, experience=experience)
        initial_total = await self.runtime.db.run(lambda: self.runtime.db.total)
        all_new_candidates = []
        per_keyword_stats = []
        for i, kw in enumerate(keywords):
            raw, new, stop = await self._batch_search_keyword(kw, count_per_keyword)
            if stop:
                notice = {**stop, **filters, "_partial": True, "completed_keywords": i}
                return (
                    [notice]
                    + per_keyword_stats
                    + await self._search_rows(all_new_candidates, detail)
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
                stop = await self._view_batch(new, stats)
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
                        + await self._search_rows(all_new_candidates, detail)
                    )

        db = self.runtime.db
        current_total, rows = await db.run(
            _total_and_rows, db, all_new_candidates, detail
        )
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

        return [summary] + per_keyword_stats + rows
