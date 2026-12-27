"""Browser management — external CDP attachment or Patchright managed persistent context."""

import asyncio
import json
import logging
import os
import random
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

try:
    from playwright.async_api import (
        Browser,
        BrowserContext,
        Page,
        async_playwright,
    )
except ImportError:
    from patchright.async_api import (
        Browser,
        BrowserContext,
        Page,
        async_playwright,
    )

try:
    from patchright.async_api import async_playwright as async_patchright
except ImportError:
    async_patchright = None

from ..config import BOSS_BASE_URL, MAX_DELAY, MIN_DELAY
from ..diagnostics import find_system_chrome, local_cdp, probe_cdp
from ..paths import data_dir
from .driver import driver_errors
from .urls import is_boss_url

log = logging.getLogger("boss-browser")
BrowserError = driver_errors() or (RuntimeError,)
ROLES = frozenset(("recruiter", "seeker"))


def _page_url(page):
    try:
        return "" if page is None or page.is_closed() else page.url or ""
    except BrowserError:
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


def _cdp_env_configured(role: str) -> bool:
    if role == "seeker":
        return bool(os.getenv("BOSS_SEEKER_CDP_URL"))
    return bool(os.getenv("BOSS_CDP_URL"))


def _driver_label(factory) -> str:
    mod = getattr(factory, "__module__", "") or ""
    return "patchright" if mod.startswith("patchright") else "playwright"


class BossBrowser:
    """Attach to an existing local CDP Chrome or launch a Patchright persistent context."""

    def __init__(self, root=None, *, role: str = "recruiter"):
        if role not in ROLES:
            raise ValueError(f"Unsupported browser role: {role!r}")
        self.role = role
        self.root = root or data_dir()
        self.cookie_file = self.root / "cookies" / "boss_cookies.json"
        self._playwright = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self.connection_mode: str = "disconnected"
        self.driver_name: str = "none"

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
        if self._playwright is not None:
            await self.close()
        address = local_cdp(role=self.role)
        if not address:
            env_name = (
                "BOSS_SEEKER_CDP_URL" if self.role == "seeker" else "BOSS_CDP_URL"
            )
            raise RuntimeError(f"请将 {env_name} 配置为本机 HTTP 调试地址。")
        explicit_cdp = _cdp_env_configured(self.role)
        try:
            endpoint = await asyncio.to_thread(probe_cdp, *address)
            if endpoint and await self._connect_cdp_endpoint(endpoint):
                return
            if explicit_cdp:
                raise RuntimeError("指定的本机调试端点不可用，请检查端口。")
            await self._launch_new_browser()
        finally:
            if self._page is None:
                await self.close()

    async def _connect_cdp_endpoint(self, endpoint: str) -> bool:
        self._playwright = await async_playwright().start()
        if await self._try_cdp_connect(endpoint):
            self.connection_mode = "cdp"
            self.driver_name = _driver_label(async_playwright)
            return True
        driver = self._playwright
        self._playwright = None
        if driver:
            await driver.stop()
        return False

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
                    self._select_role_page(pages) or await self._context.new_page()
                )
            else:
                self._context = await self._browser.new_context(
                    viewport={"width": 1440, "height": 900},
                    locale="zh-CN",
                )
                self._page = await self._context.new_page()
            return True
        except (*BrowserError, OSError):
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
        if not url or cls._is_verification_url(url):
            return False
        parsed = urlsplit(url.lower())
        if parsed.hostname == "login.zhipin.com":
            return True
        return any(kw in parsed.path for kw in ("/web/user", "/bticket", "/login"))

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
    def _is_seeker_url(cls, url: str) -> bool:
        if (
            not is_boss_url(url)
            or cls._is_login_url(url)
            or cls._is_verification_url(url)
        ):
            return False
        path = urlsplit(url).path
        return path == "/web/geek" or path.startswith(("/web/geek/", "/job_detail/"))

    def _is_role_url(self, url: str) -> bool:
        if self.role == "seeker":
            return self._is_seeker_url(url)
        return self._is_recruiter_url(url)

    def _is_opposite_role_url(self, url: str) -> bool:
        if self.role == "seeker":
            return self._is_recruiter_url(url)
        return self._is_seeker_url(url)

    @classmethod
    def _select_best_page(cls, pages: list[Page]) -> Page | None:
        return cls._select_page_for_role(pages, "recruiter")

    @classmethod
    def _select_page_for_role(cls, pages: list[Page], role: str) -> Page | None:
        matcher = cls._is_seeker_url if role == "seeker" else cls._is_recruiter_url
        fallback = None
        for candidate in pages:
            url = _page_url(candidate)
            if matcher(url):
                return candidate
            if is_boss_url(url) and fallback is None:
                fallback = candidate
        return fallback

    def _select_role_page(self, pages: list[Page]) -> Page | None:
        return self._select_page_for_role(pages, self.role)

    async def _launch_new_browser(self):
        """Launch a managed persistent browser context via Patchright."""
        if async_patchright is None:
            raise RuntimeError(
                "托管启动浏览器需要 Patchright，请运行 install.py 或安装 browser 扩展。"
            )
        profile_dir = str(self.root / "chrome-profile")
        os.makedirs(profile_dir, mode=0o700, exist_ok=True)
        self._playwright = await async_patchright().start()
        launch_kwargs = {
            "headless": False,
            "no_viewport": True,
            "locale": "zh-CN",
        }
        chrome_override = os.getenv("BOSS_CHROME_PATH", "").strip()
        primary_extra = (
            {"executable_path": chrome_override}
            if chrome_override and find_system_chrome() == chrome_override
            else {"channel": "chrome"}
        )
        try:
            self._context = await self._playwright.chromium.launch_persistent_context(
                profile_dir,
                **primary_extra,
                **launch_kwargs,
            )
            self.connection_mode = "patchright_chrome"
        except BrowserError:
            log.warning(
                "Chrome unavailable for Patchright. Trying Patchright Chromium."
            )
            self._context = await self._playwright.chromium.launch_persistent_context(
                profile_dir,
                **launch_kwargs,
            )
            self.connection_mode = "patchright_chromium"

        self.driver_name = "patchright"
        self._browser = getattr(self._context, "browser", None)
        await self._load_cookies()
        pages = self._context.pages
        self._page = self._select_role_page(pages) or await self._context.new_page()

    async def close(self):
        """Disconnect (does NOT close the user's external CDP Chrome)."""
        try:
            if self._context and self.connection_mode.startswith(
                ("persistent_", "patchright_")
            ):
                await self._save_cookies()
                await self._context.close()
        except BrowserError:
            log.warning("Could not close the managed context. Check Chrome manually.")
        finally:
            driver = self._playwright
            self._playwright = self._browser = self._context = self._page = None
            self.connection_mode = "disconnected"
            self.driver_name = "none"
            if driver:
                await driver.stop()

    @property
    def page(self) -> Page:
        url = _page_url(self._page)
        if url != "about:blank" and not is_boss_url(url):
            role_label = "求职者" if self.role == "seeker" else "招聘者"
            raise RuntimeError(f"当前标签页不可用，请重新连接 BOSS {role_label}页面。")
        return self._page

    @property
    def is_alive(self) -> bool:
        try:
            url = _page_url(self._page)
            return (url == "about:blank" or is_boss_url(url)) and (
                self._browser is None or self._browser.is_connected()
            )
        except BrowserError:
            return False

    def recover_role_page(self):
        if not self._context or (self._browser and not self._browser.is_connected()):
            return False
        matches = [
            page for page in self._context.pages if self._is_role_url(_page_url(page))
        ]
        if len(matches) == 1:
            self._page = matches[0]
            return True
        if matches or _page_url(self._page):
            role_label = "求职者" if self.role == "seeker" else "招聘者"
            raise RuntimeError(f"无法唯一确定{role_label}标签页，请手动检查浏览器。")
        return False

    def recover_recruiter_page(self):
        return self.recover_role_page()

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
        except (OSError, ValueError, *BrowserError):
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
        except (OSError, ValueError, *BrowserError):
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

    async def _has_opposite_role_page(self) -> bool:
        pages = [self._page]
        if self._context:
            pages.extend(p for p in self._context.pages if p is not self._page)
        for candidate in pages:
            url = _page_url(candidate)
            if url and self._is_opposite_role_url(url):
                return True
        return False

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

        if not self._is_role_url(lower_url):
            return False
        if self.role == "seeker":
            markers = (
                '.nav-figure,.user-nav .label-text,a[ka="header-username"],'
                'a[ka="header-resume"],.geek-info,.chat-container .friend-content'
            )
            blockers = (
                ".login-form,.sign-form,.qr-code-box,.verify-wrap,"
                '.slider-verify,.captcha,a[ka="header-login"],.header-login-btn,.btn-sign-switch'
            )
        else:
            markers = '.menu-list,.nav-chat,dl.menu-geeksearch,a[ka="menu-geek-search"],.boss-info'
            blockers = (
                ".login-form,.sign-form,.qr-code-box,.verify-wrap,"
                ".slider-verify,.captcha"
            )
        script = f"""() => {{
            const visible = selector => Array.from(document.querySelectorAll(selector))
                .some(el => el.offsetWidth > 0 && el.offsetHeight > 0);
            if (!document.body || document.body.classList.contains('login')) return false;
            if (visible({json.dumps(blockers)})) return false;
            return visible({json.dumps(markers)});
        }}"""
        try:
            return await page.evaluate(script) is True
        except BrowserError:
            return False

    async def needs_verification(self) -> bool:
        page = self.page
        if page.url == "about:blank":
            return False
        url_is_verify = self._is_verification_url(page.url)
        try:
            has_verify = await self.page.evaluate("""() => {
                const selectors = [
                    '.verify-wrap', '.captcha', '.slider-verify',
                    '[class*="verify"]', '[class*="captcha"]',
                    '.boss-popup__wrapper'
                ];
                for (const sel of selectors) {
                    const el = document.querySelector(sel);
                    if (el && el.offsetWidth > 0) return true;
                }
                const text = (document.body && document.body.innerText) || '';
                return /安全验证|滑动验证|请完成验证|操作过于频繁|行为异常|访问异常/.test(text);
            }""")
        except BrowserError:
            if not url_is_verify:
                raise
            has_verify = True
        return bool(url_is_verify or has_verify)

    async def check_and_screenshot_verification(self) -> dict | None:
        if not await self.needs_verification():
            return None
        result = {
            "needs_verification": True,
            "message": "检测到安全验证，请在本人浏览器中处理。",
        }
        try:
            image = await self.page.screenshot()
            result["screenshot"] = await asyncio.to_thread(_save_verification, image)
        except (OSError, *BrowserError):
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
            if await self._has_opposite_role_page():
                return self._role_mismatch_status()
            return None
        self._page = logged_page
        saved = await self._save_cookies()
        message = (
            "已登录，Cookie 已保存。"
            if saved
            else "已登录，但未保存 Cookie，请检查目录权限。"
        )
        return {
            "status": "success",
            "role": self.role,
            "driver": self.driver_name,
            "connection_mode": self.connection_mode,
            "message": message,
            "url": BOSS_BASE_URL,
        }

    def _role_mismatch_status(self) -> dict:
        if self.role == "seeker":
            return {
                "status": "error",
                "error": "role_mismatch",
                "message": "当前登录的是招聘者（BOSS）身份，请在 BOSS 直聘 App「我的 -> 设置 -> 切换身份」切换为牛人（求职者）后再试。",
            }
        return {
            "status": "error",
            "error": "role_mismatch",
            "message": "当前登录的是求职者（牛人）身份，请在 BOSS 直聘 App 切换为招聘者（BOSS）后再试。",
        }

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
