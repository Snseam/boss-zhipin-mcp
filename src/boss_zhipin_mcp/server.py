from fastmcp import FastMCP

from . import __version__
from .runtime import Runtime
from .tools.candidates import CandidateTools
from .tools.contact import ContactTools
from .tools.local_reads import LOCAL_READ, register_local_reads
from .tools.maintenance import MaintenanceTools
from .tools.pages import PageTools
from .tools.pipeline import PipelineTools
from .tools.search import SearchTools

LOCAL_WRITE = {"readOnlyHint": False, "openWorldHint": False, "destructiveHint": True}
PLATFORM = {"readOnlyHint": False, "openWorldHint": True, "idempotentHint": False}
CONTACT = {**PLATFORM, "destructiveHint": True}


class RecruiterServer:
    def __init__(self, root, *, remote_auth=None, cloud_browser=False):
        self.runtime = Runtime(root, cloud_only=remote_auth is not None)
        self.mcp = FastMCP(
            "boss-recruiter",
            auth=remote_auth,
            version=__version__,
            instructions=(
                "正式招聘库。查进度先用 boss_pipeline_status；查单人用 boss_query_db(expect_id=...)。"
                "读取增量沿用旧游标。起草不等于发送，联系和删除前等待明确确认。结果未知不得补发。"
            ),
        )
        if remote_auth is not None:
            from .remote.access import RemoteAccess
            from .storage.connector import ROUTE, ConnectorStore

            store = self.runtime.db.store
            if isinstance(store, ConnectorStore):
                self.mcp.custom_route(ROUTE, methods=["POST"])(store.handle)
            self.access = RemoteAccess(self.runtime, cloud_browser=cloud_browser)
            self.mcp.add_middleware(self.access)
        reads = register_local_reads(self.mcp, lambda: self.runtime.db)
        self.tools = {fn.__name__: fn for fn in reads}
        search = SearchTools(self.runtime)
        candidates = CandidateTools(self.runtime)
        pages = PageTools(self.runtime)
        contact = ContactTools(self.runtime)
        pipeline = PipelineTools(self.runtime)
        maintenance = MaintenanceTools(self.runtime)
        groups = [
            (
                LOCAL_READ,
                (pipeline.boss_evaluate_candidate, pipeline.boss_export_report),
            ),
            (
                LOCAL_WRITE,
                (
                    candidates.boss_clear_dedup,
                    candidates.boss_update_candidate,
                    pipeline.boss_filter_and_score,
                    maintenance.boss_reload,
                ),
            ),
            (
                PLATFORM,
                (
                    search.boss_search_candidates,
                    search.boss_multi_search,
                    pages.boss_login,
                    pages.boss_view_candidate,
                    pages.boss_view_by_index,
                    pages.boss_view_by_expect_id,
                    pages.boss_debug_page,
                ),
            ),
            (CONTACT, (contact.boss_greet_by_index, contact.boss_send_greeting)),
        ]
        for hints, tools in groups:
            for fn in tools:
                self.tools[fn.__name__] = fn
                self.mcp.tool(annotations=hints)(fn)
