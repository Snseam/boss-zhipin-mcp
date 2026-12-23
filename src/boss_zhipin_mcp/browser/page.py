import logging

from playwright.async_api import Error as PlaywrightError

from .session import is_boss_url

log = logging.getLogger(__name__)
SEARCH_MENU_SELECTOR = 'dl.menu-geeksearch, a[ka="menu-geek-search"]'
SEARCH_IFRAME_SELECTOR = "#searchContent iframe"
SEARCH_FRAME_URL_KEYWORDS = ("/web/frame/search", "/web/frame/recommend")


class RiskControlError(Exception):
    """Raised when BOSS 直聘 triggers a verification or risk-control gate."""


class LoginRequiredError(Exception):
    """Raised when the page is on a login screen and user authentication is required."""


class RecruiterPage:
    def __init__(self, browser):
        self.browser = browser
        self._search_frame = None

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
