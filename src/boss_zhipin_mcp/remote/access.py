from fastmcp.exceptions import AuthorizationError, ToolError
from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import Middleware

from .approval import Approvals

READ_TOOLS = {
    "boss_pipeline_status",
    "boss_query_db",
    "boss_evaluate_candidate",
    "boss_export_report",
}
DELETE = "boss_clear_dedup"
CONTACT = "boss_greet_by_index"
REQUIRED = {
    **{name: {"read"} for name in READ_TOOLS},
    "boss_update_candidate": {"read", "write"},
    "boss_filter_and_score": {"read", "write"},
    "boss_search_candidates": {"read", "write", "browser"},
    "boss_multi_search": {"read", "write", "browser"},
    "boss_view_by_expect_id": {"read", "write", "browser"},
    CONTACT: {"read", "browser", "contact"},
    DELETE: {"read", "write", "admin"},
}

SEEKER_READ_TOOLS = {
    "boss_seeker_status",
    "boss_seeker_query_jobs",
    "boss_seeker_query_chats",
    "boss_seeker_export_report",
}
SEEKER_DELETE = "boss_seeker_clear_jobs"
SEEKER_CONTACT_TOOLS = {"boss_seeker_greet_job", "boss_seeker_reply_chat"}
SEEKER_REQUIRED = {
    **{name: {"read"} for name in SEEKER_READ_TOOLS},
    "boss_seeker_update_job": {"read", "write"},
    "boss_seeker_filter_and_score": {"read", "write"},
    "boss_seeker_draft_greeting": {"read", "write"},
    "boss_seeker_draft_reply": {"read", "write"},
    "boss_seeker_search_jobs": {"read", "write", "browser"},
    "boss_seeker_recommend_jobs": {"read", "write", "browser"},
    "boss_seeker_view_job": {"read", "write", "browser"},
    "boss_seeker_sync_chats": {"read", "write", "browser"},
    "boss_seeker_read_chat": {"read", "write", "browser"},
    **{name: {"read", "browser", "contact"} for name in SEEKER_CONTACT_TOOLS},
    SEEKER_DELETE: {"read", "write", "admin"},
}


class RemoteAccess(Middleware):
    def __init__(self, runtime, *, cloud_browser, role="recruiter"):
        self.runtime = runtime
        self.cloud_browser = cloud_browser
        self.role = role
        self.required = SEEKER_REQUIRED if role == "seeker" else REQUIRED
        self.delete_tool = SEEKER_DELETE if role == "seeker" else DELETE
        self.contact_tools = SEEKER_CONTACT_TOOLS if role == "seeker" else {CONTACT}
        self.approvals = Approvals()
        self.preview = None

    def allows(self, token, name):
        required = self.required.get(name)
        if not required or not token or not required.issubset(token.scopes):
            return False
        return self.cloud_browser or "browser" not in required

    async def on_list_tools(self, context, call_next):
        token = get_access_token()
        tools = await call_next(context)
        return [tool for tool in tools if self.allows(token, tool.name)]

    async def on_call_tool(self, context, call_next):
        token = get_access_token()
        name = context.message.name
        if not self.allows(token, name):
            raise AuthorizationError("无权调用此工具，请核对客户端权限和部署模式。")
        identity = (
            token.client_id,
            token.claims["credential_id"],
            frozenset(token.scopes),
            token.expires_at,
        )
        args = context.message.arguments or {}
        if name == self.delete_tool:
            return await self._delete(identity, args, context, call_next)
        if name in self.contact_tools:
            browser = self.runtime.browser
            login_epoch = getattr(browser, "login_epoch", None)
            if (
                not browser
                or not browser.is_alive
                or login_epoch is None
                or self.runtime.page_lock.locked()
            ):
                raise ToolError(
                    "请管理员先在容器终端完成扫码登录，并等待当前浏览器操作结束。"
                )
            self.approvals.require(identity, name, args, login_epoch=login_epoch)
        return await call_next(context)

    async def _delete(self, identity, args, context, call_next):
        selector = dict(args)
        confirmation = selector.pop("confirmation_token", None)
        if confirmation is None:
            self.preview = None
            result = await call_next(context)
            data = result.structured_content or {}
            if data.get("status") == "preview" and data.get("confirmation_token"):
                self.preview = (identity, selector, data["confirmation_token"]), data[
                    "matched"
                ]
            return result
        if not self.preview or self.preview[0] != (identity, selector, confirmation):
            raise ToolError("此客户端没有匹配的删除预览，请重新预览。")
        self.approvals.require(
            identity, self.delete_tool, args, matched=self.preview[1]
        )
        self.preview = None
        return await call_next(context)
