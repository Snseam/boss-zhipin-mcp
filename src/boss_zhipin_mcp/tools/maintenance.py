from ..errors import guarded
from ..runtime import ToolGroup, browser_action


class MaintenanceTools(ToolGroup):
    @guarded
    @browser_action
    async def boss_reload(self) -> dict:
        """重载浏览器适配、评估和候选人库，重新读取岗位配置。工具签名变化需重启服务。"""
        try:
            self.runtime.reload()
            return {"status": "success", "message": "已重载适配器、配置和本地记录。"}
        except (ImportError, SyntaxError, OSError, ValueError, RuntimeError):
            return {
                "status": "error",
                "message": "重载失败，请检查依赖和数据库格式后重启服务。",
            }
