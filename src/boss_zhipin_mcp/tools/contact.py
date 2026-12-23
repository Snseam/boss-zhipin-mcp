from typing import Annotated

from fastmcp.exceptions import ToolError
from pydantic import Field

from ..browser import session as browser_mod
from ..errors import guarded, problem
from ..runtime import ToolGroup, browser_action


class ContactTools(ToolGroup):
    @guarded
    @browser_action
    async def boss_greet_by_index(
        self,
        index: Annotated[int, Field(ge=0, strict=True)],
        message: str = "",
        *,
        expect_id: str,
    ) -> dict:
        """按当前索引和用户事先确认的 expect_id 联系一人。不得用当前页面编号代替已确认编号。

        点击可能产生外部操作。unknown 表示无法核实结果，请人工检查，禁止自动重试。
        不自动写入 greeted。
        """
        if not expect_id or expect_id.strip() != expect_id:
            raise ToolError("请提供用户确认的非空 expect_id，编号两端不能带空格。")
        scraper = await self.runtime.get_actions()
        result = await scraper.contact.greet_by_index(
            index, message, expect_id=expect_id
        )
        if result.get("error") == "target_mismatch":
            return problem(
                "TARGET_MISMATCH", result["message"], error="target_mismatch"
            )
        return self._greeting_outcome(result)

    def _greeting_outcome(self, result):
        if result.get("status") in ("error", "unknown"):
            return result
        return {
            **result,
            "status": "unknown",
            "message": "未核实沟通结果，请人工检查会话，不要重复发送。",
        }

    @guarded
    @browser_action
    async def boss_send_greeting(
        self,
        profile_url: str,
        message: str = "",
    ) -> dict:
        """尝试联系候选人，须事先核对地址、内容及授权。unknown 时人工核实，不自动重试。

        Args:
            profile_url: 候选人的 BOSS 直聘个人页面 URL
            message: 自定义消息内容（可选）

        Returns:
            发送结果
        """
        if not browser_mod.is_boss_url(profile_url):
            raise ToolError("仅允许 BOSS 直聘 HTTPS 地址，请核对个人页面链接。")
        scraper = await self.runtime.get_actions()
        return self._greeting_outcome(
            await scraper.contact.send_greeting(profile_url, message)
        )
