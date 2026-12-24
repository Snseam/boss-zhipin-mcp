"""Dedicated Chromium session for an operator-initiated cloud login."""

import asyncio
from urllib.parse import urlsplit

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import async_playwright

from ..config import BOSS_BASE_URL
from .session import BossBrowser, is_boss_url

LOGIN_URL = f"{BOSS_BASE_URL}/web/user/?ka=header-login"
RECRUITER_URL = f"{BOSS_BASE_URL}/web/chat/index"
QR_SELECTOR = ", ".join(
    f"{box} {image}:visible"
    for box in (".qr-code-box", ".qrcode-box", ".login-qrcode")
    for image in ("canvas", "img")
)


def is_scan_page(url):
    if not is_boss_url(url) or BossBrowser._is_verification_url(url):
        return False
    address = urlsplit(url)
    return address.hostname == "login.zhipin.com" or address.path.rstrip("/") in {
        "/web/user",
        "/web/user/login",
        "/login",
    }


def _is_home(url):
    if not is_boss_url(url) or BossBrowser._is_verification_url(url):
        return False
    address = urlsplit(url)
    return address.hostname in ("zhipin.com", "www.zhipin.com") and address.path in (
        "",
        "/",
        "/index.html",
    )


async def verify_cloud_runtime():
    """Check a sandboxed, blank renderer without loading the operator's profile."""
    try:
        async with asyncio.timeout(20), async_playwright() as driver:
            browser = await driver.chromium.launch(
                headless=False, chromium_sandbox=True
            )
            try:
                page = await browser.new_page()
                if page.url != "about:blank" or await page.evaluate("() => 1") != 1:
                    raise ValueError(
                        "Chromium renderer unavailable. Check the browser image and display."
                    )
            finally:
                await browser.close()
    except (PlaywrightError, OSError):
        raise ValueError(
            "Sandboxed Chromium failed its startup check. Verify Xvfb, non-root user namespaces and the host seccomp policy. Do not disable the browser sandbox."
        ) from None


class CloudBrowser(BossBrowser):
    def __init__(self, root):
        super().__init__(root / "cloud-session")
        self.login_epoch = object()
        self._scan_selected = False

    async def launch(self):
        self._playwright = await async_playwright().start()
        try:
            self._browser = await self._playwright.chromium.launch(
                headless=False, chromium_sandbox=True
            )
            self.connection_mode = "cloud_chromium"
            self._context = await self._browser.new_context(
                locale="zh-CN",
                viewport={"width": 1440, "height": 900},
                accept_downloads=False,
            )
            await self._load_cookies()
            self._page = await self._context.new_page()
        finally:
            if self._page is None:
                await self.close()

    async def close(self):
        try:
            if self._browser:
                await self._browser.close()
        finally:
            await super().close()

    async def _state(self):
        page = self.page
        if self._is_verification_url(page.url) or await self.needs_verification():
            return "verification_required"
        if self._context.pages != [page]:
            return "ambiguous_page"
        if await self._check_current_page_logged_in(page) and self._is_recruiter_url(
            self.page.url
        ):
            return (
                "authenticated" if self._context.pages == [page] else "ambiguous_page"
            )
        return "waiting"

    async def require_authenticated(self):
        if await self._state() != "authenticated":
            raise RuntimeError("无法确认云端招聘者会话，请管理员检查登录与安全验证。")

    async def _observe(self):
        state = await self._state()
        if state != "waiting" or not is_scan_page(self.page.url):
            return state, None
        qr = self.page.locator(QR_SELECTOR)
        count = await qr.count()
        if count > 1:
            return "ambiguous_page", None
        if not count:
            await self._select_scan_tab()
            return "waiting", None
        self._scan_selected = True
        image = await qr.screenshot(type="png", timeout=3000)
        state = await self._state()
        if state != "waiting" or not is_scan_page(self.page.url):
            return state, None
        return state, image

    async def _select_scan_tab(self):
        if self._scan_selected:
            return
        switch = self.page.get_by_text("扫码登录", exact=True)
        if (
            await switch.count() == 1
            and await switch.is_visible()
            and is_scan_page(self.page.url)
        ):
            self._scan_selected = True
            await switch.click(timeout=3000)

    async def _open_session(self):
        if self.page.url != "about:blank":
            return
        restore = await self._context.cookies(BOSS_BASE_URL)
        await self.page.goto(
            RECRUITER_URL if restore else LOGIN_URL, wait_until="domcontentloaded"
        )

    async def scan_login(self, display):
        self.login_epoch = object()
        self._scan_selected = False
        await self._open_session()
        redirected = False
        previous = None
        while True:
            state, image = await self._observe()
            if state == "authenticated":
                return "success" if await self._save_cookies() else "session_only"
            if state != "waiting":
                return state
            if image != previous:
                await display(image)
                previous = image
            if _is_home(self.page.url):
                if redirected:
                    return "unavailable"
                redirected = True
                self._scan_selected = False
                await self.page.goto(LOGIN_URL, wait_until="domcontentloaded")
                continue
            await asyncio.sleep(2)
