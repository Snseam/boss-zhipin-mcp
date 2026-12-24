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


class RemoteAccess(Middleware):
    def __init__(self, runtime, *, cloud_browser):
        self.runtime = runtime
        self.cloud_browser = cloud_browser
        self.approvals = Approvals()
        self.preview = None

    def allows(self, token, name):
        required = REQUIRED.get(name)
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
        if name == DELETE:
            return await self._delete(identity, args, context, call_next)
        if name == CONTACT:
            browser = self.runtime.browser
            if not browser or not browser.is_alive or self.runtime.page_lock.locked():
                raise ToolError(
                    "请管理员先在容器终端完成扫码登录，并等待当前浏览器操作结束。"
                )
            self.approvals.require(
                identity, name, args, login_epoch=browser.login_epoch
            )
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
        self.approvals.require(identity, DELETE, args, matched=self.preview[1])
        self.preview = None
        return await call_next(context)
