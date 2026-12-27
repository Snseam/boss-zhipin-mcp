"""Runtime container for the BOSS Zhipin job-seeker (Geek) MCP server."""

from __future__ import annotations

import asyncio
import importlib
import logging
import math
import os
import sys
from functools import wraps
from pathlib import Path

from fastmcp.exceptions import ToolError

from .browser.driver import loaded_driver_errors
from .config import load_profile, load_resume
from .diagnostics import search_limits, seeker_greet_limits, valid_seeker_profile
from .errors import problem
from .services import chat_triage, seeker_report, seeker_scoring
from .storage import jobs as job_storage
from .storage.backend import FileStore

_SEEKER_BROWSER_MODULES = (
    "driver",
    "session",
    "throttle",
    "seeker_page",
    "seeker_search",
    "seeker_contact",
)


def _int_setting(profile_val, env_key, default):
    if env_key in os.environ:
        return default
    return profile_val if type(profile_val) is int and profile_val >= 0 else default


def _float_setting(profile_val, env_key, default):
    if env_key in os.environ:
        return default
    return (
        float(profile_val)
        if not isinstance(profile_val, bool)
        and isinstance(profile_val, (int, float))
        and math.isfinite(profile_val)
        and profile_val >= 0
        else default
    )


class SeekerBrowserActions:
    def __init__(self, browser, *, root: Path, profile: dict):
        from .browser import seeker_contact, seeker_search

        min_s, jitter_s, max_s = search_limits()
        min_g, jitter_g, max_g = seeker_greet_limits()
        greet_cfg = (profile or {}).get("greeting") or {}
        self.search = seeker_search.JobSearch(
            browser,
            min_search_interval=min_s,
            search_jitter_max=jitter_s,
            max_searches_per_day=max_s,
            throttle_file=str(root / "search_throttle.json"),
        )
        self.contact = seeker_contact.JobContact(
            browser,
            max_greets_per_day=_int_setting(
                greet_cfg.get("daily_limit"),
                "BOSS_SEEKER_MAX_GREETS_PER_DAY",
                max_g,
            ),
            min_greet_interval=_float_setting(
                greet_cfg.get("min_interval_sec"),
                "BOSS_SEEKER_GREET_MIN_INTERVAL",
                min_g,
            ),
            greet_jitter_max=_float_setting(
                greet_cfg.get("jitter_max_sec"),
                "BOSS_SEEKER_GREET_JITTER_MAX",
                jitter_g,
            ),
            throttle_file=str(root / "greet_throttle.json"),
        )


class SeekerRuntime:
    def __init__(self, root, *, cloud_only: bool = False):
        self.base_root = Path(root)
        self.root = self.base_root / "seeker"
        self.cloud_only = cloud_only
        self.page_lock = asyncio.Lock()
        self.browser = None
        self.actions = None
        self.load()

    def load(self):
        self.profile = load_profile(self.root / "seeker_profile.yaml")
        self.resume_text = load_resume(self.root / "resume.md")
        self.db = job_storage.JobDB(self.root / "jobs_db.json")
        self.actions = None

    def require_profile(self):
        if not valid_seeker_profile(self.profile):
            raise ToolError(
                "求职偏好配置无效，请运行 server.py --role seeker --check 并按示例修复后重启。"
            )
        if self.resume_text is None:
            raise ToolError(
                "本地简历文件 resume.md 无法读取，请检查 UTF-8 编码和权限。"
            )

    def reload(self):
        for mod in (job_storage, chat_triage, seeker_scoring, seeker_report):
            importlib.reload(mod)
        for name in _SEEKER_BROWSER_MODULES:
            module = sys.modules.get(f"{__package__}.browser.{name}")
            if module is not None:
                importlib.reload(module)
        self.load()

    def quota_snapshot(self) -> dict:
        if self.actions is not None:
            return {
                "search": self.actions.search.throttle.snapshot(),
                "greet": self.actions.contact.greet_throttle.snapshot(),
            }
        from .browser.throttle import DailyThrottle
        from .diagnostics import search_limits

        min_s, jitter_s, max_s = search_limits()
        min_g, jitter_g, max_g = seeker_greet_limits()
        greet_cfg = (self.profile or {}).get("greeting") or {}
        search_t = DailyThrottle(
            label="求职搜索",
            throttle_file=str(self.root / "search_throttle.json"),
            min_interval=min_s,
            jitter_max=jitter_s,
            max_per_day=max_s,
        )
        greet_t = DailyThrottle(
            label="求职打招呼",
            throttle_file=str(self.root / "greet_throttle.json"),
            min_interval=min_g,
            jitter_max=jitter_g,
            max_per_day=_int_setting(
                greet_cfg.get("daily_limit"),
                "BOSS_SEEKER_MAX_GREETS_PER_DAY",
                max_g,
            ),
        )
        return {"search": search_t.snapshot(), "greet": greet_t.snapshot()}

    async def get_browser(self):
        if self.cloud_only:
            raise ToolError("云端求职浏览器未连接，请管理员检查登录会话。")
        if self.browser and self.browser.is_alive:
            return self.browser
        self.actions = None
        if self.browser is not None:
            if self.browser.recover_role_page():
                return self.browser
            try:
                await self.browser.close()
            except (*loaded_driver_errors(), RuntimeError, OSError):
                logging.getLogger(__name__).warning(
                    "Could not close the previous seeker browser; check the connection."
                )
        from .browser import session

        self.browser = session.BossBrowser(self.root, role="seeker")
        await self.browser.launch()
        return self.browser

    async def get_actions(self):
        browser = await self.get_browser()
        if self.actions is None:
            self.actions = SeekerBrowserActions(
                browser, root=self.root, profile=self.profile or {}
            )
        return self.actions


class SeekerToolGroup:
    def __init__(self, runtime: SeekerRuntime):
        self.runtime = runtime


def seeker_browser_action(fn):
    @wraps(fn)
    async def run(self, *args, **kwargs):
        if self.runtime.page_lock.locked():
            issue = problem(
                "BROWSER_UNAVAILABLE",
                "已有求职浏览器操作进行中，本次未执行。请等待后核对页面。",
            )
            if fn.__name__ in (
                "boss_seeker_search_jobs",
                "boss_seeker_recommend_jobs",
            ):
                return [issue]
            return issue
        async with self.runtime.page_lock:
            try:
                db = self.runtime.db
                if not isinstance(db.store, FileStore):
                    await db.run(db.refresh)
                return await fn(self, *args, **kwargs)
            except loaded_driver_errors() as exc:
                raise RuntimeError("请核对求职浏览器状态。") from exc

    return run
