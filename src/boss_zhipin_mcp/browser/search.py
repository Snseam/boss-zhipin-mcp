import asyncio
import contextlib
import json
import logging
import os
import random
import tempfile
import time
from datetime import date

from .. import config as config_mod
from .driver import driver_errors, timeout_errors
from .page import (
    SEARCH_MENU_SELECTOR,
    LoginRequiredError,
    RecruiterPage,
    RiskControlError,
)
from .session import BossBrowser, is_boss_url

log = logging.getLogger(__name__)
BrowserError = driver_errors() or (RuntimeError,)
BrowserTimeoutError = timeout_errors() or (TimeoutError,)
SCREENSHOT_DIR = os.path.join(tempfile.gettempdir(), "boss-recruiter-screenshots")
SEARCH_THROTTLE_FILE = os.path.join(SCREENSHOT_DIR, "search_throttle.json")

EXTRACT_CARDS_JS = """() => {
    const cards = document.querySelectorAll("li.geek-info-card");
    const results = [];
    const EDU_RE = /本科|硕士|博士|大专|高中/;
    const STATUS_RE = /离职|在职|到岗/;
    const SALARY_RE = /[Kk]|面议|薪/;
    const SPLIT_RE = /\\s{2,}/;

    for (let idx = 0; idx < cards.length; idx++) {
        const card = cards[idx];
        const text = card.innerText || "";
        const link = card.querySelector("a[data-contact]");
        const rawLines = text.split("\\n");
        const lines = [];
        for (let i = 0; i < rawLines.length; i++) {
            const trimmed = rawLines[i].trim();
            if (trimmed) lines.push(trimmed);
        }

        const name = lines[0] || "未知";

        let age = "", experience = "", education = "", jobStatus = "", salary = "";
        let expectCity = "", fallbackCity = "", company = "", title = "", school = "", major = "";
        let parsedSummary = false;

        for (let i = 0; i < lines.length; i++) {
            const line = lines[i];
            if (!parsedSummary) {
                const parts = line.split(SPLIT_RE);
                if (parts.length >= 3) {
                    for (let j = 0; j < parts.length; j++) {
                        const part = parts[j];
                        if (part.includes("岁")) age = part;
                        else if (part.includes("年")) experience = part;
                        else if (EDU_RE.test(part)) education = part;
                        else if (STATUS_RE.test(part)) jobStatus = part;
                        else if (SALARY_RE.test(part)) salary = part;
                    }
                    if (age || experience) parsedSummary = true;
                }
            }
            if (!expectCity && line === "期望城市" && lines[i + 1]) {
                expectCity = lines[i + 1];
            } else if (!fallbackCity && line === "期望" && lines[i + 1]) {
                fallbackCity = lines[i + 1];
            } else if (!company && !title && line === "职位") {
                company = lines[i + 1] || "";
                title = lines[i + 2] || "";
            } else if (!school && !major && line === "院校") {
                school = lines[i + 1] || "";
                major = lines[i + 2] || "";
            }
        }
        if (!expectCity) expectCity = fallbackCity;

        const skillEls = card.querySelectorAll(".rcd-tags span, .tag-item, [class*='tag']");
        const skills = [];
        for (let i = 0; i < skillEls.length && skills.length < 8; i++) {
            const s = (skillEls[i].innerText || "").trim();
            if (s.length > 0 && s.length < 20) skills.push(s);
        }

        const expectId = link ? link.getAttribute("data-expect") : "";
        const lid = link ? link.getAttribute("data-lid") : "";
        const jid = link ? link.getAttribute("data-jid") : "";

        results.push({
            index: idx, name, age, experience, education, jobStatus, salary,
            skills,
            expectCity, company, title, school, major,
            expectId, lid, jid,
            fullText: text.slice(0, 500)
        });
    }
    return results;
}"""


class CandidateSearch(RecruiterPage):
    def __init__(
        self,
        browser: BossBrowser,
        *,
        min_search_interval: float | None = None,
        search_jitter_max: float | None = None,
        max_searches_per_day: int | None = None,
        throttle_file: str | None = None,
    ):
        super().__init__(browser)
        self._search_lock = asyncio.Lock()
        self._min_search_interval = (
            float(getattr(config_mod, "SEARCH_MIN_INTERVAL", 15.0))
            if min_search_interval is None
            else float(min_search_interval)
        )
        self._search_jitter_max = (
            float(getattr(config_mod, "SEARCH_JITTER_MAX", 3.0))
            if search_jitter_max is None
            else float(search_jitter_max)
        )
        self._max_searches_per_day = (
            int(getattr(config_mod, "MAX_SEARCHES_PER_DAY", 60))
            if max_searches_per_day is None
            else int(max_searches_per_day)
        )
        self._throttle_file = (
            SEARCH_THROTTLE_FILE if throttle_file is None else throttle_file
        )
        self._last_search_ts = 0.0
        self._daily_search_date = ""
        self._daily_search_count = 0
        self._throttle_stamp = None

    def _throttle_file_stamp(self):
        if not self._throttle_file:
            return None
        try:
            info = os.stat(self._throttle_file)
        except FileNotFoundError:
            return None
        return (
            info.st_dev,
            info.st_ino,
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
        )

    def _load_throttle_state(self) -> tuple[str, int, float]:
        """Load today's search count and last search timestamp."""
        today = date.today().isoformat()
        if self._daily_search_date != today:
            self._throttle_stamp = None
        count = self._daily_search_count if self._daily_search_date == today else 0
        last_ts = self._last_search_ts
        try:
            stamp = self._throttle_file_stamp()
            if stamp is None:
                self._throttle_stamp = None
            elif stamp != self._throttle_stamp:
                with open(self._throttle_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    file_last_ts = float(data.get("last_search_ts", 0.0) or 0.0)
                    last_ts = max(last_ts, file_last_ts)
                    if data.get("date") == today:
                        count = max(count, int(data.get("count", 0) or 0))
                else:
                    raise TypeError("Invalid counter")
                self._throttle_stamp = stamp
        except (OSError, ValueError, TypeError, OverflowError) as exc:
            self._throttle_stamp = None
            raise OSError("搜索计数不可用，请检查文件和目录权限。") from exc

        self._daily_search_date = today
        self._daily_search_count = count
        self._last_search_ts = last_ts
        return today, count, last_ts

    def _save_throttle_state(self, today: str, count: int, last_ts: float):
        """Persist search throttle state to temp storage."""
        self._daily_search_date = today
        self._daily_search_count = count
        self._last_search_ts = last_ts
        self._throttle_stamp = None
        if not self._throttle_file:
            return
        parent = os.path.dirname(os.path.abspath(self._throttle_file))
        os.makedirs(parent, mode=0o700, exist_ok=True)
        fd, temp = tempfile.mkstemp(prefix=".counter-", suffix=".tmp", dir=parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(
                    {"date": today, "count": count, "last_search_ts": last_ts}, stream
                )
                stream.flush()
                written = os.fstat(stream.fileno())
            os.replace(temp, self._throttle_file)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temp)
            raise
        with contextlib.suppress(OSError):
            after = self._throttle_file_stamp()
            if (
                after is not None
                and written.st_ino != 0
                and after[:4]
                == (
                    written.st_dev,
                    written.st_ino,
                    written.st_size,
                    written.st_mtime_ns,
                )
            ):
                self._throttle_stamp = after

    def _check_daily_search_limit(self) -> dict | None:
        """Return an error dict if today's search quota is exhausted."""
        if self._max_searches_per_day <= 0:
            return None
        _, count, _ = self._load_throttle_state()
        if count >= self._max_searches_per_day:
            return {
                "error": "rate_limit",
                "message": (
                    f"今日搜索次数已达上限（{count}/{self._max_searches_per_day}），"
                    "已停止，请稍后由用户核对。"
                ),
            }
        return None

    async def _wait_for_search_cooldown(self):
        """Enforce minimum interval plus jitter between consecutive searches."""
        if self._min_search_interval <= 0:
            return
        _, _, last_ts = await asyncio.to_thread(self._load_throttle_state)
        if last_ts <= 0:
            return
        remaining = self._min_search_interval - (time.time() - last_ts)
        if remaining > 0:
            jitter = (
                random.uniform(0, self._search_jitter_max)
                if self._search_jitter_max > 0
                else 0.0
            )
            wait_seconds = remaining + jitter
            log.info(f"Search cooldown active, sleeping {wait_seconds:.1f}s")
            await asyncio.sleep(wait_seconds)

    def _record_search_timestamp(self):
        """Record a search execution timestamp and increment today's counter."""
        today, count, _ = self._load_throttle_state()
        self._save_throttle_state(today, count + 1, time.time())

    async def _get_search_frame(self, p):
        await self._check_page(p)
        frame = await self._find_existing_search_frame(p)
        if frame:
            return frame
        menu = await p.query_selector(SEARCH_MENU_SELECTOR)
        if not menu and not BossBrowser._is_recruiter_url(p.url):
            await p.goto(config_mod.BOSS_SEARCH_URL, wait_until="domcontentloaded")
            await asyncio.sleep(3)
            await self._check_page(p)
            frame = await self._find_existing_search_frame(p)
            if frame:
                return frame
            menu = await p.query_selector(SEARCH_MENU_SELECTOR)
        if menu:
            await menu.click(timeout=3000)
        for _ in range(20):
            await self._check_page(p)
            frame = await self._find_existing_search_frame(p)
            if frame:
                return frame
            await asyncio.sleep(0.5)
        return None

    async def search_candidates(
        self,
        keyword: str,
        count: int = 30,
    ) -> list[dict]:
        async with self._search_lock:
            try:
                return await self._search_candidates(keyword, count)
            except RiskControlError as exc:
                return [await self._build_risk_control_response(str(exc))]
            except LoginRequiredError as exc:
                return [{"error": "login_required", "message": str(exc)}]

    async def _search_candidates(self, keyword, count):
        limit_error = await asyncio.to_thread(self._check_daily_search_limit)
        if limit_error:
            return [limit_error]
        page = self.browser.page
        frame = await self._get_search_frame(page)
        if not frame:
            return [{"error": "无法找到搜索 iframe，请核对招聘者页面。"}]
        await self._wait_for_search_cooldown()
        await self._check_page(page)
        if not self._is_frame_alive(frame):
            return [{"error": "搜索页面已变化，请重新核对。"}]
        field = await frame.query_selector("input.search-input")
        if not field:
            return [{"error": "无法找到搜索输入框，请检查页面。"}]
        await asyncio.to_thread(self._record_search_timestamp)
        api_candidates = []

        async def capture(response):
            await self._capture_details(response, api_candidates)

        page.on("response", capture)
        try:
            await field.fill(keyword, timeout=5000)
            await field.press("Enter")
            await asyncio.sleep(3)
            await self._check_page(page)
            if not await self._cards_available(page, frame, field, keyword):
                return []
            candidates = await self._result_cards(page, frame, count)
        finally:
            page.remove_listener("response", capture)
        self._merge_details(candidates, api_candidates)
        return candidates

    async def _result_cards(self, page, frame, count):
        await self.browser.random_delay()
        if count > 30:
            await self._scroll_cards(page, frame, count)
        await self._check_page(page)
        if not self._is_frame_alive(frame):
            raise RuntimeError("搜索页面已变化，请重新核对。")
        rows = await frame.evaluate(EXTRACT_CARDS_JS)
        if not rows:
            raise RuntimeError("候选人列表已变化，请重新核对。")
        return rows

    async def _cards_available(self, page, frame, field, keyword):
        try:
            await frame.wait_for_selector("li.geek-info-card", timeout=10000)
        except BrowserTimeoutError:
            await self._check_page(page)
            if not self._is_frame_alive(frame) or await field.input_value() != keyword:
                raise
            empty = await frame.evaluate("""() => {
                if (document.querySelector('li.geek-info-card,[aria-busy="true"]')) return false;
                const states = document.querySelectorAll('.empty, .empty-wrap, .no-data, .no-result, [role="status"]');
                return Array.from(states).some(el => el.offsetWidth && el.offsetHeight &&
                    /^(暂无相关人才|暂无匹配的候选人|没有找到匹配的候选人|未找到相关人才|暂无搜索结果)[。！!]?$/.test(el.innerText.trim()));
            }""")
            if empty is not True:
                raise
            return False
        return True

    async def _scroll_cards(self, page, frame, count):
        check_count = 'document.querySelectorAll("li.geek-info-card").length'
        loaded = await frame.evaluate(check_count)
        for _ in range(min((count - loaded) // 14 + 2, 25)):
            if loaded >= count or not self._is_frame_alive(frame):
                break
            await self._check_page(page)
            await frame.evaluate(
                "document.documentElement.scrollTop = document.documentElement.scrollHeight"
            )
            await asyncio.sleep(2)
            current = await frame.evaluate(check_count)
            if current <= loaded:
                break
            loaded = current

    @staticmethod
    async def _capture_details(response, records):
        url = response.url
        if not (
            "geeks.json" in url
            or "searchGeek" in url
            or ("zpgeek" in url and "search" in url)
        ) or not is_boss_url(url):
            return
        try:
            data = await response.json()
        except (*BrowserError, ValueError):
            return
        if not isinstance(data, dict):
            return
        for key, field in (("zpData", "geekList"), ("data", "list")):
            section = data.get(key)
            items = section.get(field) if isinstance(section, dict) else None
            if isinstance(items, list) and items:
                records.extend(item for item in items if isinstance(item, dict))
                break

    @staticmethod
    def _merge_details(candidates, records):
        by_id = {
            str(r.get("expectId", r.get("encryptExpectId", ""))): r for r in records
        }
        for row in candidates:
            extra = by_id.get(row.get("expectId"))
            if not row.get("expectId") or not extra:
                continue
            if not row.get("salary") and extra.get("salaryDesc"):
                row["salary"] = extra["salaryDesc"]
            if extra.get("geekName"):
                row["_apiName"] = extra["geekName"]
            if extra.get("encryptGeekId"):
                row["geekId"] = extra["encryptGeekId"]
