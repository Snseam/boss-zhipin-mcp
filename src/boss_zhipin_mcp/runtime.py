import asyncio
import importlib
import logging
import sys
from functools import wraps

from fastmcp.exceptions import ToolError

from .config import load_profile
from .diagnostics import valid_profile
from .errors import problem
from .services import evaluator
from .storage import candidates
from .storage.backend import FileStore
from .storage.factory import open_database

_BROWSER_MODULES = ("session", "page", "search", "resume", "contact")


def playwright_error():
    errors = []
    for name in ("playwright.async_api", "playwright._impl._errors"):
        err = getattr(sys.modules.get(name), "Error", None)
        if (
            isinstance(err, type)
            and issubclass(err, BaseException)
            and err not in errors
        ):
            errors.append(err)
    return tuple(errors)


class BrowserActions:
    def __init__(self, browser, *, throttle_file=None):
        from .browser import contact, resume, search

        self.search = search.CandidateSearch(browser, throttle_file=throttle_file)
        self.resume = resume.ResumeReader(browser)
        self.contact = contact.CandidateContact(browser)


class Runtime:
    def __init__(self, root, *, cloud_only=False):
        self.root = root
        self.cloud_only = cloud_only
        self.page_lock = asyncio.Lock()
        self.browser = None
        self.actions = None
        self.load()

    def load(self):
        self.profile = load_profile(self.root / "search_profile.yaml")
        self.db = open_database(self.root, allow_connector=self.cloud_only)
        self.evaluator = evaluator.CandidateEvaluator()
        self.actions = None

    def require_profile(self):
        if not valid_profile(self.profile):
            raise ToolError(
                "岗位配置无效，请运行 server.py --check 并按示例修复后重启服务。"
            )

    def reload(self):
        for name in _BROWSER_MODULES:
            module = sys.modules.get(f"{__package__}.browser.{name}")
            if module is not None:
                importlib.reload(module)
        for module in (evaluator, candidates):
            importlib.reload(module)
        self.load()

    async def get_browser(self):
        if self.cloud_only:
            from .browser.cloud import CloudBrowser

            if not isinstance(self.browser, CloudBrowser) or not self.browser.is_alive:
                raise ToolError("云端浏览器未连接，请管理员在容器终端扫码登录。")
            await self.browser.require_authenticated()
            return self.browser
        if self.browser and self.browser.is_alive:
            return self.browser
        self.actions = None
        if self.browser is not None:
            if self.browser.recover_recruiter_page():
                return self.browser
            try:
                await self.browser.close()
            except (*playwright_error(), RuntimeError, OSError):
                logging.getLogger(__name__).warning(
                    "Could not close the previous browser; check the CDP connection."
                )
        from .browser import session

        self.browser = session.BossBrowser(self.root)
        await self.browser.launch()
        return self.browser

    async def get_actions(self):
        browser = await self.get_browser()
        if self.actions is None:
            throttle_file = None
            if self.cloud_only:
                throttle_file = str(
                    self.root / "cloud-session" / "search_throttle.json"
                )
            self.actions = BrowserActions(browser, throttle_file=throttle_file)
        return self.actions


class ToolGroup:
    def __init__(self, runtime):
        self.runtime = runtime


def browser_action(fn):
    @wraps(fn)
    async def run(self, *args, **kwargs):
        if self.runtime.page_lock.locked():
            issue = problem(
                "BROWSER_UNAVAILABLE",
                "已有浏览器操作进行中，本次未执行。请等待后核对页面。",
            )
            if fn.__name__ in ("boss_search_candidates", "boss_multi_search"):
                return [issue]
            return issue
        async with self.runtime.page_lock:
            try:
                db = self.runtime.db
                if not isinstance(db.store, FileStore):
                    await db.run(db.refresh)
                return await fn(self, *args, **kwargs)
            except playwright_error() as exc:
                raise RuntimeError("请核对浏览器状态。") from exc

    return run
