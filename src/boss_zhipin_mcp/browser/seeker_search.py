"""Geek job search, recommendation feed, and full JD detail extraction via XHR interception."""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile

from .. import config as config_mod
from .driver import driver_errors, timeout_errors
from .page import LoginRequiredError, RiskControlError
from .seeker_page import (
    RoleMismatchError,
    SeekerPage,
    build_job_detail_url,
    build_jobs_search_url,
    matches_job_detail_url,
    normalize_job_detail,
    normalize_job_item,
)
from .throttle import DailyThrottle
from .urls import is_boss_url

log = logging.getLogger("boss-seeker-search")
BrowserError = driver_errors() or (RuntimeError,)
BrowserTimeoutError = timeout_errors() or (TimeoutError,)
SEEKER_TEMP_DIR = os.path.join(tempfile.gettempdir(), "boss-seeker-runtime")
SEEKER_SEARCH_THROTTLE_FILE = os.path.join(SEEKER_TEMP_DIR, "search_throttle.json")

_DOM_JOB_CARDS_JS = """() => {
    const cards = document.querySelectorAll('li.job-card-wrapper, .job-card-box, .rec-job-list li');
    const results = [];
    for (const card of cards) {
        const link = card.querySelector('a[href*="/job_detail/"]');
        const href = link ? link.getAttribute('href') || '' : '';
        const match = /\\/job_detail\\/([^./?]+)\\.html/.exec(href);
        if (!match) continue;
        const textOf = sel => (card.querySelector(sel)?.innerText || '').trim();
        const tags = Array.from(card.querySelectorAll('.tag-list li, .job-tag-list span'))
            .map(el => (el.innerText || '').trim()).filter(Boolean);
        results.push({
            encryptJobId: match[1],
            jobUrl: new URL(href, 'https://www.zhipin.com').href,
            jobName: textOf('.job-name, .job-title'),
            salaryDesc: textOf('.salary, .job-salary'),
            salaryFromDom: true,
            cityName: textOf('.job-area, .company-location'),
            brandName: textOf('.company-name, .boss-name'),
            bossName: textOf('.info-public, .boss-info-attr'),
            activeTimeDesc: textOf('.boss-online-tag, .boss-active-time'),
            skills: tags.slice(0, 8),
        });
    }
    return results;
}"""

_DOM_JOB_DETAIL_JS = """() => {
    const textOf = sel => (document.querySelector(sel)?.innerText || '').trim();
    const welfare = Array.from(document.querySelectorAll('.job-tags span, .welfare-list span'))
        .map(el => (el.innerText || '').trim()).filter(Boolean);
    const bodyText = (document.body && document.body.innerText) || '';
    const expired = /该职位已关闭|职位已下线|岗位已停招|职位不存在/.test(bodyText);
    return {
        jobDescription: textOf('.job-sec-text, .job-detail-section .text'),
        welfareList: welfare,
        activeTimeDesc: textOf('.boss-active-time, .boss-online-tag'),
        bossName: textOf('.boss-info-attr, .job-boss-info .name'),
        bossTitle: textOf('.boss-info-attr .title, .job-boss-info .title'),
        expired,
    };
}"""


def _check_api_guard(payload: dict) -> tuple[str | None, str]:
    code = payload.get("code")
    msg = str(payload.get("message") or "")
    if code == 37 or "验证" in msg or "异常" in msg:
        return "risk_control", msg or f"api_code:{code}"
    if code == 24 or "切换身份" in msg:
        return "role_mismatch", msg or f"api_code:{code}"
    if code in (1001, 401) or "未登录" in msg:
        return "login_required", msg or f"api_code:{code}"
    return None, ""


class JobSearch(SeekerPage):
    def __init__(
        self,
        browser,
        *,
        min_search_interval: float | None = None,
        search_jitter_max: float | None = None,
        max_searches_per_day: int | None = None,
        throttle_file: str | None = None,
    ):
        super().__init__(browser)
        self._lock = asyncio.Lock()
        self.throttle = DailyThrottle(
            label="求职搜索",
            throttle_file=(
                SEEKER_SEARCH_THROTTLE_FILE if throttle_file is None else throttle_file
            ),
            min_interval=(
                float(getattr(config_mod, "SEARCH_MIN_INTERVAL", 15.0))
                if min_search_interval is None
                else float(min_search_interval)
            ),
            jitter_max=(
                float(getattr(config_mod, "SEARCH_JITTER_MAX", 3.0))
                if search_jitter_max is None
                else float(search_jitter_max)
            ),
            max_per_day=(
                int(getattr(config_mod, "MAX_SEARCHES_PER_DAY", 60))
                if max_searches_per_day is None
                else int(max_searches_per_day)
            ),
        )

    async def search_jobs(
        self,
        keyword: str,
        *,
        city: str = "",
        experience: str = "",
        degree: str = "",
        salary: str = "",
        count: int = 30,
    ) -> tuple[list[dict], list[str]]:
        url, unapplied = build_jobs_search_url(
            keyword, city=city, experience=experience, degree=degree, salary=salary
        )
        async with self._lock:
            rows = await self._guarded_collect(
                url,
                api_tokens=("/wapi/zpgeek/search/joblist.json",),
                source="search",
                count=count,
                use_throttle=True,
            )
        return rows, unapplied

    async def recommend_jobs(self, *, count: int = 30) -> list[dict]:
        async with self._lock:
            return await self._guarded_collect(
                config_mod.BOSS_GEEK_RECOMMEND_URL,
                api_tokens=("/wapi/zpgeek/pc/recommend/job/list.json",),
                source="recommend",
                count=count,
                use_throttle=True,
            )

    async def _guarded_collect(
        self, url, *, api_tokens, source, count, use_throttle
    ) -> list[dict]:
        try:
            return await self._collect_jobs(
                url,
                api_tokens=api_tokens,
                source=source,
                count=count,
                use_throttle=use_throttle,
            )
        except RiskControlError as exc:
            return [await self._build_risk_control_response(str(exc))]
        except RoleMismatchError as exc:
            return [self._build_role_mismatch_response(str(exc))]
        except LoginRequiredError as exc:
            return [{"error": "login_required", "message": str(exc)}]

    async def _collect_jobs(
        self, url, *, api_tokens, source, count, use_throttle
    ) -> list[dict]:
        if use_throttle:
            limit_error = await asyncio.to_thread(self.throttle.check_limit)
            if limit_error:
                return [limit_error]
            await self.throttle.wait_cooldown()
        page = self.browser.page
        await self._check_page(page)
        if use_throttle:
            await asyncio.to_thread(self.throttle.record)

        captured: list[dict] = []
        api_error: list[tuple[str, str]] = []

        async def on_response(response):
            await self._capture_job_list(response, api_tokens, captured, api_error)

        page.on("response", on_response)
        try:
            await page.goto(url, wait_until="domcontentloaded")
            await asyncio.sleep(2.5)
            await self._check_page(page)
            if api_error:
                return [await self._translate_api_error(*api_error[0])]
            await self._scroll_for_more(page, captured, count)
            await self._check_page(page)
            if api_error:
                return [await self._translate_api_error(*api_error[0])]
            rows = self._dedup_normalized(captured, source=source)
            if not rows:
                dom_rows = await page.evaluate(_DOM_JOB_CARDS_JS)
                rows = self._dedup_normalized(dom_rows or [], source=source)
        finally:
            page.remove_listener("response", on_response)
        return rows[:count]

    async def _translate_api_error(self, kind: str, reason: str) -> dict:
        if kind == "risk_control":
            return await self._build_risk_control_response(reason)
        if kind == "role_mismatch":
            return self._build_role_mismatch_response(reason)
        return {"error": "login_required", "message": reason or "请先登录求职者账号。"}

    async def _scroll_for_more(self, page, captured: list[dict], count: int):
        for _ in range(min(max(count // 15, 1), 6)):
            if len(captured) >= count:
                break
            await self._check_page(page)
            before = len(captured)
            await page.evaluate(
                "window.scrollTo(0, document.documentElement.scrollHeight)"
            )
            await asyncio.sleep(1.5)
            if len(captured) <= before:
                break

    @staticmethod
    async def _capture_job_list(response, api_tokens, records, api_error):
        url = getattr(response, "url", "") or ""
        if not is_boss_url(url) or not any(tok in url for tok in api_tokens):
            return
        try:
            data = await response.json()
        except (*BrowserError, ValueError):
            return
        if not isinstance(data, dict):
            return
        kind, reason = _check_api_guard(data)
        if kind:
            api_error.append((kind, reason))
            return
        zp = data.get("zpData")
        if not isinstance(zp, dict):
            return
        items = zp.get("jobList") or zp.get("list") or []
        if isinstance(items, list):
            records.extend(item for item in items if isinstance(item, dict))

    @staticmethod
    def _dedup_normalized(items: list[dict], *, source: str) -> list[dict]:
        seen = set()
        results = []
        for raw in items:
            normalized = normalize_job_item(raw, source=source)
            if not normalized:
                continue
            jid = normalized["encryptJobId"]
            if jid not in seen:
                seen.add(jid)
                results.append(normalized)
        return results

    async def view_job(
        self,
        encrypt_job_id: str,
        *,
        job_url: str = "",
        security_id: str = "",
        lid: str = "",
    ) -> dict:
        target_url = (
            job_url
            if matches_job_detail_url(job_url, encrypt_job_id)
            else build_job_detail_url(encrypt_job_id, security_id=security_id, lid=lid)
        )
        page = self.browser.page
        if blocked := await self._page_blocker(page):
            return blocked

        captured_detail: list[dict] = []
        api_error: list[tuple[str, str]] = []

        async def on_response(response):
            await self._capture_job_detail(response, captured_detail, api_error)

        page.on("response", on_response)
        try:
            await page.goto(target_url, wait_until="domcontentloaded")
            await self.browser.random_delay()
            if blocked := await self._page_blocker(page):
                return blocked
            if api_error:
                return await self._translate_api_error(*api_error[0])
            if not matches_job_detail_url(page.url, encrypt_job_id):
                return {
                    "status": "error",
                    "error": "target_mismatch",
                    "message": "岗位详情页已跳转至其他页面，未写入记录。请人工核对该岗位是否已下线。",
                }
            dom_detail = await page.evaluate(_DOM_JOB_DETAIL_JS)
        except (*BrowserError, BrowserTimeoutError):
            return {"status": "error", "error": "无法读取岗位详情，请人工核对页面。"}
        finally:
            page.remove_listener("response", on_response)

        merged = self._merge_job_detail(
            dom_detail, captured_detail, encrypt_job_id, page.url, target_url
        )
        return {"status": "success", **merged}

    @staticmethod
    def _merge_job_detail(
        dom_detail, captured_detail, encrypt_job_id, current_url, target_url
    ) -> dict:
        merged = dict(dom_detail) if isinstance(dom_detail, dict) else {}
        if captured_detail:
            for k, v in captured_detail[-1].items():
                if v not in (None, "", []):
                    merged[k] = v
        merged["encryptJobId"] = encrypt_job_id
        merged["jobUrl"] = current_url if is_boss_url(current_url) else target_url
        return merged

    @staticmethod
    async def _capture_job_detail(response, records, api_error):
        url = getattr(response, "url", "") or ""
        if not is_boss_url(url) or "/wapi/zpgeek/job/detail.json" not in url:
            return
        try:
            data = await response.json()
        except (*BrowserError, ValueError):
            return
        if not isinstance(data, dict):
            return
        kind, reason = _check_api_guard(data)
        if kind:
            api_error.append((kind, reason))
            return
        detail = normalize_job_detail(data.get("zpData") or {})
        if detail:
            records.append(detail)
