"""BOSS Zhipin job-seeker (Geek) MCP server."""

from __future__ import annotations

from fastmcp import FastMCP

from . import __version__
from .seeker_runtime import SeekerRuntime
from .tools.seeker_chats import SeekerChatTools
from .tools.seeker_jobs import SeekerJobTools
from .tools.seeker_platform import SeekerPlatformTools
from .tools.seeker_reads import LOCAL_READ, register_seeker_reads

LOCAL_WRITE = {"readOnlyHint": False, "openWorldHint": False, "destructiveHint": True}
PLATFORM = {"readOnlyHint": False, "openWorldHint": True, "idempotentHint": False}
CONTACT = {**PLATFORM, "destructiveHint": True}


class SeekerServer:
    def __init__(self, root, *, remote_auth=None, cloud_browser=False):
        if remote_auth is not None and cloud_browser:
            raise ValueError(
                "求职者远程服务暂不支持云端浏览器模式，请使用本地模式或关闭 cloud_browser。"
            )
        self.runtime = SeekerRuntime(root, cloud_only=remote_auth is not None)
        self.mcp = FastMCP(
            "boss-seeker",
            auth=remote_auth,
            version=__version__,
            instructions=(
                "正式求职岗位库（牛人端）。查进度先用 boss_seeker_status；查单岗用 boss_seeker_query_jobs(encrypt_job_id=...)。"
                "起草不等于发送；打招呼、回复和删除前等待明确确认；遇约面试、谈薪、换联系方式或发附件简历必须交还人工处理；结果未知禁止补发。"
            ),
        )
        if remote_auth is not None:
            from .remote.access import RemoteAccess

            self.access = RemoteAccess(
                self.runtime, cloud_browser=cloud_browser, role="seeker"
            )
            self.mcp.add_middleware(self.access)
        reads = register_seeker_reads(
            self.mcp,
            lambda: self.runtime.db,
            get_quotas=self.runtime.quota_snapshot,
        )
        self.tools = {fn.__name__: fn for fn in reads}
        jobs = SeekerJobTools(self.runtime)
        platform = SeekerPlatformTools(self.runtime)
        chats = SeekerChatTools(self.runtime)
        groups = [
            (LOCAL_READ, (jobs.boss_seeker_export_report,)),
            (
                LOCAL_WRITE,
                (
                    jobs.boss_seeker_filter_and_score,
                    jobs.boss_seeker_draft_greeting,
                    jobs.boss_seeker_update_job,
                    jobs.boss_seeker_clear_jobs,
                    jobs.boss_seeker_reload,
                    chats.boss_seeker_draft_reply,
                ),
            ),
            (
                PLATFORM,
                (
                    platform.boss_seeker_login,
                    platform.boss_seeker_search_jobs,
                    platform.boss_seeker_recommend_jobs,
                    platform.boss_seeker_view_job,
                    platform.boss_seeker_debug_page,
                    chats.boss_seeker_sync_chats,
                    chats.boss_seeker_read_chat,
                ),
            ),
            (
                CONTACT,
                (
                    platform.boss_seeker_greet_job,
                    chats.boss_seeker_reply_chat,
                ),
            ),
        ]
        for hints, tools in groups:
            for fn in tools:
                self.tools[fn.__name__] = fn
                self.mcp.tool(annotations=hints)(fn)
