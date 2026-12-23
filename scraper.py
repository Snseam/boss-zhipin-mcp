"""BOSS 直聘 page scraper — works with SPA iframe-based search UI."""

import asyncio
import base64
import json
import logging
import os
import random
import tempfile
import time
from datetime import date

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

import config as config_mod
from browser import BossBrowser, is_boss_url

try:
    import io

    from PIL import Image
    from pyzbar.pyzbar import decode as decode_qr

    HAS_QR_DECODER = True
except (ImportError, OSError):
    HAS_QR_DECODER = False

log = logging.getLogger("boss-scraper")

SCREENSHOT_DIR = os.path.join(tempfile.gettempdir(), "boss-recruiter-screenshots")
SEARCH_THROTTLE_FILE = os.path.join(SCREENSHOT_DIR, "search_throttle.json")

SEARCH_MENU_SELECTOR = 'dl.menu-geeksearch, a[ka="menu-geek-search"]'
SEARCH_IFRAME_SELECTOR = "#searchContent iframe"
SEARCH_FRAME_URL_KEYWORDS = ("/web/frame/search", "/web/frame/recommend")
SHARE_MARKERS = "img.share-image:visible, .c-pay-4-another:visible"


class SharePanelBlocked(Exception):
    pass


class RiskControlError(Exception):
    """Raised when BOSS 直聘 triggers a verification or risk-control gate."""


class LoginRequiredError(Exception):
    """Raised when the page is on a login screen and user authentication is required."""


# JS to extract candidate info from cards (reused in search_candidates)
EXTRACT_CARDS_JS = """() => {
    const cards = document.querySelectorAll("li.geek-info-card");
    const results = [];

    for (let idx = 0; idx < cards.length; idx++) {
        const card = cards[idx];
        const text = card.innerText || "";
        const link = card.querySelector("a[data-contact]");
        const lines = text.split("\\n").map(l => l.trim()).filter(l => l);

        const name = lines[0] || "未知";

        let age = "", experience = "", education = "", jobStatus = "", salary = "";
        for (const line of lines) {
            const parts = line.split(/\\s{2,}/);
            if (parts.length >= 3) {
                for (const part of parts) {
                    if (part.includes("岁")) age = part;
                    else if (part.includes("年")) experience = part;
                    else if (["本科", "硕士", "博士", "大专", "高中"].some(e => part.includes(e))) education = part;
                    else if (part.includes("离职") || part.includes("在职") || part.includes("到岗")) jobStatus = part;
                    else if (part.includes("K") || part.includes("k") || part.includes("面议") || part.includes("薪")) salary = part;
                }
                if (age || experience) break;
            }
        }

        const skillEls = card.querySelectorAll(".rcd-tags span, .tag-item, [class*='tag']");
        const skills = Array.from(skillEls).map(el => el.innerText.trim()).filter(s => s.length > 0 && s.length < 20);

        let expectCity = "";
        const cityIdx = lines.findIndex(l => l === "期望城市");
        if (cityIdx >= 0 && lines[cityIdx + 1]) expectCity = lines[cityIdx + 1];
        // Also check "期望" line
        if (!expectCity) {
            const expIdx = lines.findIndex(l => l === "期望");
            if (expIdx >= 0 && lines[expIdx + 1]) expectCity = lines[expIdx + 1];
        }

        let company = "", title = "";
        const posIdx = lines.findIndex(l => l === "职位");
        if (posIdx >= 0) {
            company = lines[posIdx + 1] || "";
            title = lines[posIdx + 2] || "";
        }

        let school = "", major = "";
        const eduIdx = lines.findIndex(l => l === "院校");
        if (eduIdx >= 0) {
            school = lines[eduIdx + 1] || "";
            major = lines[eduIdx + 2] || "";
        }

        const expectId = link ? link.getAttribute("data-expect") : "";
        const lid = link ? link.getAttribute("data-lid") : "";
        const jid = link ? link.getAttribute("data-jid") : "";

        results.push({
            index: idx, name, age, experience, education, jobStatus, salary,
            skills: skills.slice(0, 8),
            expectCity, company, title, school, major,
            expectId, lid, jid,
            fullText: text.slice(0, 500)
        });
    }
    return results;
}"""


class BossScraper:
    """Scrapes candidate data from BOSS 直聘 recruiter SPA (iframe-based)."""

    def __init__(
        self,
        browser: BossBrowser,
        *,
        min_search_interval: float | None = None,
        search_jitter_max: float | None = None,
        max_searches_per_day: int | None = None,
        throttle_file: str | None = None,
    ):
        self.browser = browser
        self._search_frame = None  # cache the search iframe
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

    async def get_visible_expect_ids(self) -> list[str]:
        """Return all expectIds currently visible on the search page."""
        frame = await self._find_existing_search_frame(
            self.browser.page, require_visible=False
        )
        if not frame:
            return []
        try:
            return await frame.evaluate("""() => {
                const cards = document.querySelectorAll("li.geek-info-card");
                return Array.from(cards, card =>
                    card.querySelector('a[data-contact]')?.getAttribute('data-expect') || ''
                );
            }""")
        except PlaywrightError:
            if not self._is_frame_alive(frame):
                self._search_frame = None
            return []

    async def _close_resume(self, dialog):
        try:
            close = await dialog.query_selector(
                "button[aria-label='关闭'], .dialog-close"
            )
            if close and await close.is_visible():
                await close.click(timeout=2000)
        except PlaywrightError:
            log.warning("Resume dialog could not be closed. Check it manually.")

    def _load_throttle_state(self) -> tuple[str, int, float]:
        """Load today's search count and last search timestamp."""
        today = date.today().isoformat()
        count = self._daily_search_count if self._daily_search_date == today else 0
        last_ts = self._last_search_ts

        if self._throttle_file and os.path.exists(self._throttle_file):
            try:
                with open(self._throttle_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    file_last_ts = float(data.get("last_search_ts", 0.0) or 0.0)
                    last_ts = max(last_ts, file_last_ts)
                    if data.get("date") == today:
                        count = max(count, int(data.get("count", 0) or 0))
                else:
                    raise TypeError("Invalid counter")
            except (OSError, ValueError, TypeError, OverflowError) as exc:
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
        if not self._throttle_file:
            return
        parent = os.path.dirname(os.path.abspath(self._throttle_file))
        os.makedirs(parent, mode=0o700, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=parent) as folder:
            temp = os.path.join(folder, "counter.json")
            with open(temp, "w", encoding="utf-8") as stream:
                json.dump(
                    {"date": today, "count": count, "last_search_ts": last_ts}, stream
                )
            os.replace(temp, self._throttle_file)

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

    def _is_frame_alive(self, frame) -> bool:
        try:
            return (
                frame is not None and not frame.is_detached() and is_boss_url(frame.url)
            )
        except PlaywrightError:
            return False

    async def _is_search_frame_usable(self, frame, require_visible=True):
        if not self._is_frame_alive(frame):
            return False
        try:
            if not await (await frame.frame_element()).is_visible():
                return False
            if not require_visible:
                return True
            search_input = await frame.query_selector("input.search-input")
            return bool(search_input and await search_input.is_visible())
        except PlaywrightError:
            return False

    async def _find_existing_search_frame(self, p, require_visible=True):
        if await self._is_search_frame_usable(self._search_frame, require_visible):
            return self._search_frame
        self._search_frame = None
        try:
            element = await p.query_selector(SEARCH_IFRAME_SELECTOR)
            primary = await element.content_frame() if element else None
        except PlaywrightError:
            primary = None
        candidates = [primary] + [
            frame
            for frame in p.frames
            if any(key in frame.url for key in SEARCH_FRAME_URL_KEYWORDS)
        ]
        for frame in candidates:
            if await self._is_search_frame_usable(frame, require_visible):
                self._search_frame = frame
                return frame
        return None

    async def _detect_risk_control(self, p) -> str | None:
        """Detect BOSS 直聘 risk-control / verification gates on the current page."""
        url = (getattr(p, "url", "") or "").lower()
        for token in ("verify-slider", "/safe/verify", "captcha", "/web/user/safe"):
            if token in url:
                return f"url:{token}"

        try:
            reason = await p.evaluate("""() => {
                const selectors = [
                    '.verify-wrap', '.captcha', '.slider-verify',
                    '#wrap-verify', '.geetest_holder', '.geetest_panel',
                    '[class*="verify-slider"]', '[class*="captcha"]'
                ];
                for (const sel of selectors) {
                    const el = document.querySelector(sel);
                    if (el && el.offsetWidth > 0 && el.offsetHeight > 0) {
                        return 'selector:' + sel;
                    }
                }
                const text = (document.body && document.body.innerText) || '';
                const keywords = [
                    '安全验证', '滑动验证', '请完成验证',
                    '请进行安全验证', '操作过于频繁', '行为异常',
                    '访问异常', '账号存在异常'
                ];
                for (const kw of keywords) {
                    if (text.includes(kw)) return 'text:' + kw;
                }
                return null;
            }""")
            return reason or None
        except PlaywrightError as exc:
            raise RuntimeError("无法核对页面状态，请检查浏览器。") from exc

    async def _is_login_page(self, p) -> bool:
        """Return True if the page is currently a login screen."""
        url = (getattr(p, "url", "") or "").lower()
        if not any(token in url for token in ("login", "/web/user", "bticket")):
            return False
        try:
            body_class = await p.evaluate(
                "(document.body && document.body.className) || ''"
            )
            if "login" in str(body_class).lower():
                return True
            return await p.query_selector(SEARCH_MENU_SELECTOR) is None
        except PlaywrightError:
            return True

    async def _build_risk_control_response(self, reason: str) -> dict:
        """Build a structured risk-control error payload, capturing screenshot when possible."""
        payload = {
            "error": "risk_control",
            "needs_verification": True,
            "reason": reason,
            "message": f"检测到风控/安全验证（{reason}），已停止后续操作，请在浏览器中手动处理",
        }
        checker = getattr(self.browser, "check_and_screenshot_verification", None)
        if callable(checker):
            try:
                verify = await checker()
                if isinstance(verify, dict) and verify.get("screenshot"):
                    payload["screenshot"] = verify["screenshot"]
            except (PlaywrightError, RuntimeError, OSError):
                log.warning("Verification detected. Check the browser manually.")
        return payload

    async def _check_page(self, page):
        if page.url != "about:blank" and not is_boss_url(page.url):
            raise RuntimeError("当前页面不是 BOSS 招聘者端，请重新核对。")
        reason = await self._detect_risk_control(page)
        if reason:
            raise RiskControlError(reason)
        if await self._is_login_page(page):
            raise LoginRequiredError("当前处于登录页或登录已失效，请先完成登录。")

    async def _page_blocker(self, page):
        try:
            await self._check_page(page)
        except RiskControlError as exc:
            return {
                "status": "error",
                **await self._build_risk_control_response(str(exc)),
            }
        except LoginRequiredError as exc:
            return {"status": "error", "error": "login_required", "message": str(exc)}
        return None

    async def _find_share_icon_position(self, resume_frame) -> tuple[int, int] | None:
        """Dynamically calculate the forward icon position on canvas."""
        canvas_size = await resume_frame.evaluate("""() => {
            const c = document.querySelector('canvas');
            return c ? {w: c.offsetWidth, h: c.offsetHeight} : null;
        }""")
        if not canvas_size:
            return None
        # Forward icon is at ~94% width, ~9.5% height of canvas
        x = int(canvas_size["w"] * 0.938)
        y = int(canvas_size["h"] * 0.095)
        return (x, y)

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
        except PlaywrightTimeoutError:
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
        if not is_boss_url(url) or not (
            "geeks.json" in url
            or "searchGeek" in url
            or ("zpgeek" in url and "search" in url)
        ):
            return
        try:
            data = await response.json()
        except (PlaywrightError, ValueError):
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

    async def _click_card(self, frame, index, expected):
        return await frame.evaluate(
            """({index, expected}) => {
                const card = document.querySelectorAll('li.geek-info-card')[index];
                const link = card?.querySelector('a[data-contact]');
                if (!expected || link?.getAttribute('data-expect') !== expected) return false;
                link.click();
                return true;
            }""",
            {"index": index, "expected": expected},
        )

    async def _candidate_dialog(self, page, expected):
        dialogs = await page.query_selector_all("div.dialog-wrap.active:visible")
        if not dialogs:
            dialogs = await page.query_selector_all("div.boss-dialog__body:visible")
        if len(dialogs) != 1:
            return None, {}
        dialog = dialogs[0]
        ids = await dialog.evaluate("""root => {
            const selector = '[data-geekid][data-expectid]';
            const nodes = Array.from(root.querySelectorAll(selector));
            if (root.matches(selector)) nodes.push(root);
            const el = nodes[0];
            if (!el || nodes.some(n => n.dataset.expectid !== el.dataset.expectid)) return {};
            return {
                geekId: el.dataset.geekid || '',
                encryptUserId: el.dataset.encryptuserid || '',
                expectId: el.dataset.expectid || '',
                jid: el.dataset.jid || '',
            };
        }""")
        if not expected or ids.get("expectId") != expected:
            return None, {}
        return dialog, ids

    async def view_candidate_by_index(self, index: int, *, expected: str) -> dict:
        """Return local screenshot paths, dialog identifiers and any available link."""
        p = self.browser.page

        frame = await self._find_existing_search_frame(p, require_visible=False)
        if not frame:
            return {"error": "当前列表已失效，请重新核对候选人和页面。"}

        if blocked := await self._page_blocker(p):
            return blocked
        if not await self._click_card(frame, index, expected):
            return {
                "error": "target_mismatch",
                "message": "候选人列表已变化，请重新核对编号。",
            }

        await asyncio.sleep(3)
        if blocked := await self._page_blocker(p):
            return blocked
        dialog, ids = await self._candidate_dialog(p, expected)
        if not dialog:
            return {
                "error": "target_mismatch",
                "message": "无法唯一核实简历弹窗，请重新核对页面。",
            }

        return await self._read_verified_resume(p, dialog, ids, index)

    async def _read_verified_resume(self, p, dialog, ids, index):
        expected = ids["expectId"]
        resume_iframe_el = await dialog.query_selector("iframe[src*='c-resume']")
        shots = await self._resume_screenshots(dialog, resume_iframe_el)

        if not (await self._candidate_dialog(p, expected))[0]:
            return {
                "error": "target_mismatch",
                "message": "截图期间页面已变化，请重新核对。",
            }
        paths = await asyncio.to_thread(self._save_screenshots, index, shots)
        # Extract share link by clicking the forward icon on canvas
        share_url = ""
        share_card_path = ""
        try:
            share_url, share_card_path = await self._extract_share_link(
                p, resume_iframe_el, index
            )
        except SharePanelBlocked:
            return {
                "error": "share_panel_open",
                "message": "无法确认分享面板已关闭，已停止。请人工核对并关闭面板。",
            }
        except (PlaywrightError, OSError, ValueError, RuntimeError):
            log.warning("Share link unavailable; check the original profile manually.")

        if not (await self._candidate_dialog(p, expected))[0]:
            return {
                "error": "target_mismatch",
                "message": "页面已变化，未更新分享链接。请人工核对。",
            }
        await self._close_resume(dialog)

        return {
            "screenshots": paths,
            "ids": ids,
            "share_url": share_url,
            "share_card": share_card_path,
            "pages": len(paths),
        }

    async def _resume_screenshots(self, dialog, resume_iframe_el):
        # Screenshot the dialog (captures the canvas-rendered resume)
        screenshot = await dialog.screenshot()

        # Check if resume is scrollable and capture full content
        all_screenshots = [screenshot]

        if resume_iframe_el:
            resume_frame = await resume_iframe_el.content_frame()
            if resume_frame:
                # Check canvas height vs container height
                scroll_info = await resume_frame.evaluate("""() => {
                    const canvas = document.querySelector('canvas');
                    const container = canvas?.parentElement;
                    if (!canvas || !container) return null;
                    return {
                        canvasH: canvas.height,
                        containerH: container.clientHeight,
                        styleH: parseInt(canvas.style.height) || 0
                    };
                }""")

                if (
                    scroll_info
                    and scroll_info.get("containerH", 0) > 0
                    and scroll_info.get("canvasH", 0) > scroll_info["containerH"] * 2
                ):
                    # Canvas is taller than viewport, need to scroll
                    container_h = scroll_info["containerH"]
                    canvas_h = scroll_info["styleH"] or scroll_info["canvasH"] // 2
                    scroll_steps = max(1, (canvas_h // container_h))

                    for step in range(1, min(scroll_steps + 1, 5)):
                        await resume_frame.evaluate(f"""() => {{
                            const canvas = document.querySelector('canvas');
                            if (canvas) {{
                                canvas.style.transform = 'translateY(-{step * container_h}px)';
                            }}
                        }}""")
                        await asyncio.sleep(0.5)
                        shot = await dialog.screenshot()
                        all_screenshots.append(shot)

                    # Reset scroll
                    await resume_frame.evaluate("""() => {
                        const canvas = document.querySelector('canvas');
                        if (canvas) canvas.style.transform = 'translateY(0px)';
                    }""")

        return all_screenshots

    def _save_image(self, prefix, data):
        os.makedirs(SCREENSHOT_DIR, mode=0o700, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            prefix=prefix, suffix=".png", dir=SCREENSHOT_DIR, delete=False
        ) as stream:
            stream.write(data)
            return stream.name

    def _save_screenshots(self, index, all_screenshots):
        return [
            self._save_image(f"resume_{index}_p{i}_", shot)
            for i, shot in enumerate(all_screenshots)
        ]

    async def _extract_share_link(
        self, p, resume_iframe_el, index: int
    ) -> tuple[str, str]:
        """Click the forward icon on canvas, extract QR code, decode share URL.

        Returns:
            (share_url, share_card_path) tuple
        """
        if not resume_iframe_el:
            return "", ""

        resume_frame = await resume_iframe_el.content_frame()
        if not resume_frame:
            return "", ""

        if await p.query_selector(SHARE_MARKERS):
            raise SharePanelBlocked
        position = await self._find_share_icon_position(resume_frame)
        if not position:
            return "", ""
        canvas = await resume_frame.query_selector("canvas")
        if not canvas:
            return "", ""
        try:
            await canvas.click(
                position={"x": position[0], "y": position[1]}, timeout=2000
            )
            return await self._read_share_card(p, index)
        finally:
            await self._finish_share(p)

    async def _finish_share(self, page):
        try:
            panels = await page.query_selector_all(
                ".boss-popup__wrapper:visible:has(img.share-image:visible), "
                ".boss-popup__wrapper:visible:has(.c-pay-4-another:visible)"
            )
            if len(panels) > 1:
                raise SharePanelBlocked
            if panels:
                buttons = await panels[0].query_selector_all(
                    "button[aria-label='关闭']:visible, .close:visible, .dialog-close:visible"
                )
                if len(buttons) != 1:
                    raise SharePanelBlocked
                await buttons[0].click(timeout=2000)
                await panels[0].wait_for_element_state("hidden", timeout=2000)
            if await page.query_selector(SHARE_MARKERS):
                raise SharePanelBlocked
        except (PlaywrightError, RuntimeError, OSError) as exc:
            raise SharePanelBlocked from exc

    async def _read_share_card(self, p, index):
        await asyncio.sleep(0.5)
        options = await p.query_selector_all(
            ".c-pay-4-another .item:visible:has-text('转发至其他')"
        )
        if len(options) != 1:
            return "", ""
        await options[0].click(timeout=2000)
        await asyncio.sleep(2)
        images = await p.query_selector_all("img.share-image:visible")
        if len(images) != 1:
            return "", ""
        img_data = await images[0].get_attribute("src") or ""
        return await asyncio.to_thread(self._save_share_card, index, img_data)

    def _save_share_card(self, index, img_data):
        header, _, b64 = img_data.partition(",")
        if (
            not header.startswith("data:image/")
            or not header.endswith(";base64")
            or not b64
        ):
            return "", ""
        try:
            image = base64.b64decode(b64, validate=True)
        except ValueError:
            return "", ""
        path = self._save_image(f"share_{index}_", image)
        if not HAS_QR_DECODER:
            return "", path
        try:
            with Image.open(io.BytesIO(image)) as img:
                results = decode_qr(img)
            return results[0].data.decode("utf-8") if results else "", path
        except (OSError, ValueError, RuntimeError, Image.DecompressionBombError):
            log.warning(
                "Could not decode the share card QR code; check the saved image manually."
            )
            return "", path

    async def greet_by_index(
        self, index: int, message: str = "", *, expect_id: str
    ) -> dict:
        """Attempt contact only if the card and dialog identify the same person."""
        p = self.browser.page
        visible = await self.get_visible_expect_ids()
        if (
            not 0 <= index < len(visible)
            or not expect_id
            or visible[index] != expect_id
            or visible.count(expect_id) != 1
        ):
            return {
                "status": "error",
                "error": "target_mismatch",
                "message": "当前列表与用户确认的编号不符或目标不唯一，未联系。请重新确认。",
            }
        frame = await self._find_existing_search_frame(p, require_visible=False)
        if not frame:
            return {"status": "error", "message": "搜索页面不可用，请重新检查页面。"}

        expected = expect_id
        if blocked := await self._page_blocker(p):
            return blocked
        if not await self._click_card(frame, index, expected):
            return {
                "status": "error",
                "error": "target_mismatch",
                "message": "列表已变化，未联系。请重新核对编号。",
            }

        await asyncio.sleep(3)
        if blocked := await self._page_blocker(p):
            return blocked
        dialog, ids = await self._candidate_dialog(p, expected)
        if not dialog:
            return {
                "status": "error",
                "error": "target_mismatch",
                "message": "候选人身份不匹配，未联系。请人工核对页面。",
            }
        result = await self._attempt_contact(dialog, message, expected=expected)
        return {
            **result,
            "ids": {key: ids[key] for key in ("geekId", "expectId", "jid")},
        }

    async def _open_profile(self, page, url):
        if not is_boss_url(url):
            return {
                "status": "error",
                "error": "仅允许 BOSS 直聘 HTTPS 地址，请核对链接。",
            }
        if blocked := await self._page_blocker(page):
            return blocked
        await page.goto(url, wait_until="domcontentloaded")
        await self.browser.random_delay()
        if page.url != url:
            message = "页面发生跳转，请重新核对目标。"
            return {"status": "error", "error": message, "message": message}
        return await self._page_blocker(page)

    async def view_candidate(self, profile_url: str) -> dict:
        """View detailed candidate resume by URL (legacy, may not work in SPA)."""
        p = self.browser.page
        if blocked := await self._open_profile(p, profile_url):
            return blocked

        resume = {"profile_url": profile_url}
        try:
            body = await p.query_selector("body")
            if body:
                resume["full_text"] = (await body.inner_text())[:5000]
        except PlaywrightError:
            resume["error"] = "无法读取简历，请核对当前页面。"
        return resume

    async def send_greeting(self, profile_url: str, message: str = "") -> dict:
        """Attempt contact without assuming that a click proves delivery."""
        p = self.browser.page
        if blocked := await self._open_profile(p, profile_url):
            return blocked
        return await self._attempt_contact(p, message)

    async def _attempt_contact(self, root, message, *, expected=None):
        selector = (
            ".btn-getcontact:visible"
            if expected
            else "button:visible:has-text('打招呼'), button:visible:has-text('沟通'), .btn-greet:visible, .btn-chat:visible"
        )
        buttons = await root.query_selector_all(selector)
        if len(buttons) != 1:
            return {
                "status": "error",
                "message": "无法唯一定位联系按钮，未发起沟通。请人工检查页面。",
            }
        button = buttons[0]
        by_index = bool(expected)
        if not expected:
            expected = await button.evaluate(
                "el => el.closest('[data-expectid]')?.dataset.expectid || ''"
            )
            if not expected:
                return {
                    "status": "error",
                    "message": "无法核实收件人，未联系。请人工核对页面。",
                }
        unknown = {
            "status": "unknown",
            "message": "无法确认沟通结果，请人工核对会话，不要重复发送。",
        }
        try:
            await button.click()
            if not message:
                return unknown
            if by_index:
                await asyncio.sleep(3)
            else:
                await self.browser.random_delay()
            await self._fill_verified_chat(expected, message, by_index)
        except (PlaywrightError, RuntimeError, TimeoutError):
            return unknown
        return unknown

    async def _fill_verified_chat(self, expected, message, by_index):
        if await self._page_blocker(self.browser.page):
            return
        dialog, _ = await self._candidate_dialog(self.browser.page, expected)
        if not dialog:
            return
        fields = await dialog.query_selector_all(
            "textarea:visible, .chat-input:visible, [contenteditable='true']:visible"
        )
        if len(fields) != 1:
            return
        field = fields[0]
        await field.fill("")
        await field.type(message, delay=50)
        await (asyncio.sleep(0.5) if by_index else self.browser.random_delay())
        if await self._page_blocker(self.browser.page):
            return
        active, _ = await self._candidate_dialog(self.browser.page, expected)
        if not active or not await active.evaluate(
            "(root, el) => root.contains(el)", field
        ):
            return
        buttons = await active.query_selector_all(
            "button:visible:has-text('发送'), .btn-send:visible"
        )
        if len(buttons) == 1:
            await buttons[0].click()
