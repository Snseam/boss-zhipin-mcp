"""Playwright browser management — connects to existing Chrome via CDP."""

import asyncio
import json
import logging
import os
import random
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from playwright.async_api import Browser, BrowserContext, Page, async_playwright
from playwright.async_api import Error as PlaywrightError

from ..config import BOSS_BASE_URL, MAX_DELAY, MIN_DELAY
from ..diagnostics import find_system_chrome, local_cdp, probe_cdp
from ..paths import data_dir

log = logging.getLogger("boss-browser")


def is_boss_url(url):
    if not isinstance(url, str) or "\\" in url or any(ord(c) < 33 for c in url):
        return False
    try:
        address = urlsplit(url)
        return address.scheme == "https" and address.netloc.lower() in {
            "www.zhipin.com",
            "zhipin.com",
            "login.zhipin.com",
        }
    except ValueError:
        return False


def _page_url(page):
    try:
        return "" if page is None or page.is_closed() else page.url or ""
    except PlaywrightError:
        return ""


def _boss_cookies(cookies):
    if not isinstance(cookies, list):
        return []
    return [
        cookie
        for cookie in cookies
        if isinstance(cookie, dict)
        and "url" not in cookie
        and cookie.get("domain")
        in (".zhipin.com", "zhipin.com", "www.zhipin.com", ".www.zhipin.com")
    ]


def _write_cookies(path, cookies):
    os.makedirs(path.parent, mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as folder:
        temp = Path(folder) / "cookies.json"
        temp.write_text(json.dumps(cookies, ensure_ascii=False), encoding="utf-8")
        temp.chmod(0o600)
        os.replace(temp, path)


def _save_verification(image):
    with tempfile.NamedTemporaryFile(
        prefix="boss-verify-", suffix=".png", delete=False
    ) as stream:
        stream.write(image)
        return stream.name


class BossBrowser:
    """Use a local Chrome endpoint or a dedicated persistent browser context."""

    def __init__(self, root=None):
        self.root = root or data_dir()
        self.cookie_file = self.root / "cookies" / "boss_cookies.json"
        self._playwright = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self.connection_mode: str = "disconnected"

    @staticmethod
    def _ensure_no_proxy_localhost():
        """Ensure localhost and 127.0.0.1 bypass system HTTP proxies for CDP."""
        for env_key in ("NO_PROXY", "no_proxy"):
            existing = os.environ.get(env_key, "")
            entries = [item.strip() for item in existing.split(",") if item.strip()]
            lowered = {item.lower() for item in entries}
            updated = False
            for host in ("localhost", "127.0.0.1"):
                if host not in lowered:
                    entries.append(host)
                    lowered.add(host)
                    updated = True
            if updated:
                os.environ[env_key] = ",".join(entries)

    async def launch(self):
        self._ensure_no_proxy_localhost()
        address = local_cdp()
        if not address:
            raise RuntimeError("请将 BOSS_CDP_URL 配置为本机 HTTP 调试地址。")
        self._playwright = await async_playwright().start()
        try:
            endpoint = await asyncio.to_thread(probe_cdp, *address)
            if not endpoint and not os.getenv("BOSS_CDP_URL"):
                endpoint = await self._launch_system_chrome()
            if endpoint and await self._try_cdp_connect(endpoint):
                self.connection_mode = "cdp"
                return
            if os.getenv("BOSS_CDP_URL"):
                raise RuntimeError("指定的本机调试端点不可用，请检查端口。")
            await self._launch_new_browser()
        finally:
            if self._page is None:
                await self.close()

    async def _launch_system_chrome(self):
        chrome_path = find_system_chrome()
        if not chrome_path:
            return None
        profile_dir = str(self.root / "chrome-profile")
        try:
            process = await asyncio.create_subprocess_exec(
                chrome_path,
                "--remote-debugging-port=9222",
                f"--user-data-dir={profile_dir}",
                "--no-first-run",
                "--no-default-browser-check",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError:
            log.warning(
                "Could not start Chrome. Check the browser executable and profile permissions."
            )
            return None
        for _ in range(15):
            await asyncio.sleep(1)
            endpoint = await asyncio.to_thread(probe_cdp, "127.0.0.1", 9222)
            if endpoint:
                return endpoint
            if process.returncode is not None:
                break
        return None

    async def _try_cdp_connect(self, url: str) -> bool:
        """Try to connect to Chrome via CDP at the given URL."""
        try:
            self._browser = await self._playwright.chromium.connect_over_cdp(
                url, timeout=5000
            )
            contexts = self._browser.contexts
            if contexts:
                self._context = contexts[0]
                pages = self._context.pages
                self._page = (
                    self._select_best_page(pages) or await self._context.new_page()
                )
            else:
                self._context = await self._browser.new_context(
                    viewport={"width": 1440, "height": 900},
                    locale="zh-CN",
                )
                self._page = await self._context.new_page()
            return True
        except (PlaywrightError, OSError):
            self._browser = self._context = self._page = None
            log.warning("Local Chrome connection failed. Check the debugging port.")
            return False

    @staticmethod
    def _is_verification_url(url: str) -> bool:
        lower = (url or "").lower()
        return any(
            kw in lower
            for kw in ("verify-slider", "/safe/verify", "captcha", "/web/user/safe")
        )

    @classmethod
    def _is_login_url(cls, url: str) -> bool:
        lower = (url or "").lower()
        if not lower or cls._is_verification_url(lower):
            return False
        return any(
            kw in lower for kw in ("login.zhipin.com", "/web/user", "bticket", "/login")
        )

    @classmethod
    def _is_recruiter_url(cls, url: str) -> bool:
        if (
            not is_boss_url(url)
            or cls._is_login_url(url)
            or cls._is_verification_url(url)
        ):
            return False
        return urlsplit(url).path.startswith(("/web/chat/", "/web/boss/"))

    @classmethod
    def _select_best_page(cls, pages: list[Page]) -> Page | None:
        fallback = None
        for candidate in pages:
            url = _page_url(candidate)
            if cls._is_recruiter_url(url):
                return candidate
            if is_boss_url(url) and fallback is None:
                fallback = candidate
        return fallback

    async def _launch_new_browser(self):
        profile_dir = str(self.root / "chrome-profile")
        os.makedirs(profile_dir, mode=0o700, exist_ok=True)
        launch_kwargs = {
            "headless": False,
            "viewport": {"width": 1440, "height": 900},
            "locale": "zh-CN",
            "args": ["--no-first-run", "--no-default-browser-check"],
        }
        try:
            self._context = await self._playwright.chromium.launch_persistent_context(
                profile_dir,
                channel="chrome",
                **launch_kwargs,
            )
            self.connection_mode = "persistent_chrome"
        except PlaywrightError:
            log.warning("Chrome unavailable. Check the installation; trying Chromium.")
            self._context = await self._playwright.chromium.launch_persistent_context(
                profile_dir,
                **launch_kwargs,
            )
            self.connection_mode = "persistent_chromium"

        self._browser = getattr(self._context, "browser", None)
        await self._load_cookies()
        pages = self._context.pages
        self._page = self._select_best_page(pages) or await self._context.new_page()

    async def close(self):
        """Disconnect (does NOT close the user's Chrome)."""
        try:
            if self._context and self.connection_mode.startswith("persistent_"):
                await self._save_cookies()
                await self._context.close()
        except PlaywrightError:
            log.warning("Could not close the managed context. Check Chrome manually.")
        finally:
            driver = self._playwright
            self._playwright = self._browser = self._context = self._page = None
            self.connection_mode = "disconnected"
            if driver:
                await driver.stop()

    @property
    def page(self) -> Page:
        url = _page_url(self._page)
        if url != "about:blank" and not is_boss_url(url):
            raise RuntimeError("当前标签页不可用，请重新连接 BOSS 招聘者页面。")
        return self._page

    @property
    def is_alive(self) -> bool:
        try:
            url = _page_url(self._page)
            return (url == "about:blank" or is_boss_url(url)) and (
                self._browser is None or self._browser.is_connected()
            )
        except PlaywrightError:
            return False

    def recover_recruiter_page(self):
        if not self._context or (self._browser and not self._browser.is_connected()):
            return False
        matches = [
            page
            for page in self._context.pages
            if self._is_recruiter_url(_page_url(page))
        ]
        if len(matches) == 1:
            self._page = matches[0]
            return True
        if matches or _page_url(self._page):
            raise RuntimeError("无法唯一确定招聘者标签页，请手动检查浏览器。")
        return False

    async def _load_cookies(self):
        """Load cookies from file when the context has no existing BOSS cookies."""
        if not self._context or not await asyncio.to_thread(self.cookie_file.is_file):
            return
        try:
            existing = await self._context.cookies(BOSS_BASE_URL)
            if _boss_cookies(existing):
                return
            raw = await asyncio.to_thread(self.cookie_file.read_text, encoding="utf-8")
            cookies = _boss_cookies(json.loads(raw))
            if cookies:
                await self._context.add_cookies(cookies)
        except (OSError, ValueError, PlaywrightError):
            log.warning(
                "Could not restore BOSS cookies; check file permissions or sign in manually."
            )

    async def _save_cookies(self):
        if not self._context:
            return
        try:
            cookies = await self._context.cookies(BOSS_BASE_URL)
            scoped = _boss_cookies(cookies)
            if not scoped:
                return False
            await asyncio.to_thread(_write_cookies, self.cookie_file, scoped)
            return True
        except (OSError, ValueError, PlaywrightError):
            log.warning(
                "Could not save BOSS cookies; check the directory permissions and browser connection."
            )

    async def _find_logged_in_page(self) -> Page | None:
        if self._is_verification_url(_page_url(self._page)):
            return None
        candidates = [self._page]
        if self._context:
            candidates.extend(p for p in self._context.pages if p is not self._page)
        for candidate in candidates:
            if candidate and await self._check_current_page_logged_in(candidate):
                return candidate
        return None

    async def _check_current_page_logged_in(
        self, target_page: Page | None = None
    ) -> bool:
        page = target_page or self.page
        lower_url = _page_url(page).lower()
        if (
            not is_boss_url(lower_url)
            or self._is_verification_url(lower_url)
            or self._is_login_url(lower_url)
        ):
            return False

        if not self._is_recruiter_url(lower_url):
            return False
        try:
            return await page.evaluate("""() => {
                const visible = selector => Array.from(document.querySelectorAll(selector))
                    .some(el => el.offsetWidth > 0 && el.offsetHeight > 0);
                if (!document.body || document.body.classList.contains('login')) return false;
                if (visible('.login-form,.sign-form,.qr-code-box,.verify-wrap,.slider-verify,.captcha')) return false;
                return visible('.menu-list,.nav-chat,dl.menu-geeksearch,a[ka="menu-geek-search"],.boss-info');
            }""") is True
        except PlaywrightError:
            return False

    async def check_and_screenshot_verification(self) -> dict | None:
        """Check if the current page has a verification/CAPTCHA overlay.

        Returns screenshot info if verification detected, None otherwise.
        """
        page = self.page
        if page.url == "about:blank":
            return None
        url_is_verify = self._is_verification_url(page.url)
        try:
            has_verify = await self.page.evaluate("""() => {
                const text = document.body.innerText || '';
                const selectors = [
                    '.verify-wrap', '.captcha', '.slider-verify',
                    '[class*="verify"]', '[class*="captcha"]',
                    '.boss-popup__wrapper'
                ];
                for (const sel of selectors) {
                    const el = document.querySelector(sel);
                    if (el && el.offsetWidth > 0) return true;
                }
                return text.includes('安全验证') || text.includes('滑动验证')
                    || text.includes('请完成验证') || text.includes('操作过于频繁')
                    || text.includes('行为异常') || text.includes('访问异常');
            }""")
        except PlaywrightError:
            if not url_is_verify:
                raise
            has_verify = True
        if not (url_is_verify or has_verify):
            return None
        result = {
            "needs_verification": True,
            "message": "检测到安全验证，请在本人浏览器中处理。",
        }
        try:
            image = await self.page.screenshot()
            result["screenshot"] = await asyncio.to_thread(_save_verification, image)
        except (OSError, PlaywrightError):
            log.warning(
                "Verification screenshot unavailable. Check the browser manually."
            )
        return result

    async def _login_status(self):
        verify = await self.check_and_screenshot_verification()
        if verify:
            return verify
        logged_page = await self._find_logged_in_page()
        if logged_page is None:
            return None
        self._page = logged_page
        saved = await self._save_cookies()
        message = (
            "已登录，Cookie 已保存。"
            if saved
            else "已登录，但未保存 Cookie，请检查目录权限。"
        )
        return {"status": "success", "message": message, "url": BOSS_BASE_URL}

    async def login(self, poll_interval: float = 2.0, max_polls: int = 90) -> dict:
        status = await self._login_status()
        if status:
            return status
        if not self._is_login_url(self.page.url):
            await self.page.goto(
                f"{BOSS_BASE_URL}/web/user/?ka=header-login",
                wait_until="domcontentloaded",
            )
        blank_hits = 0
        for _ in range(max_polls):
            await asyncio.sleep(poll_interval)
            status = await self._login_status()
            if status:
                return status
            blank_hits = blank_hits + 1 if self.page.url == "about:blank" else 0
            if blank_hits >= 2:
                return {
                    "status": "blocked_about_blank",
                    "connection_mode": self.connection_mode,
                    "message": "登录页面未正常加载，请人工检查浏览器及连接。",
                }
        return {"status": "timeout", "message": "登录超时，请在浏览器中确认登录状态。"}

    async def random_delay(self):
        delay = random.uniform(MIN_DELAY, MAX_DELAY)
        await asyncio.sleep(delay)
