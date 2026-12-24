from urllib.parse import urlsplit

from fastmcp.exceptions import ToolError

from ..browser import session as browser_mod
from ..errors import guarded, problem
from ..runtime import ToolGroup, browser_action


async def checked_view(db, scraper, index, expected):
    if not expected or index is None or index < 0:
        return {"error": "候选人标识或索引无效，请重新核对当前列表。"}
    result = await scraper.resume.view_candidate_by_index(index, expected=expected)
    if result.get("error") == "target_mismatch":
        return problem("TARGET_MISMATCH", result["message"], error="target_mismatch")
    if result.get("error") or result.get("needs_verification"):
        return result
    if (result.get("ids") or {}).get("expectId") != expected:
        message = "无法核实候选人身份，未写入记录。请重新核对当前列表。"
        return problem("TARGET_MISMATCH", message, error=message)
    if not result.get("screenshots") and not result.get("share_url"):
        return {"error": "未取得简历或分享链接，请人工核对页面。"}
    await db.run(db.record_view, expected, result.get("share_url"))
    return result


class PageTools(ToolGroup):
    @guarded
    @browser_action
    async def boss_login(self) -> dict:
        """登录 BOSS 直聘招聘者账号。

        首次使用需要在弹出的浏览器中手动完成登录（扫码或短信验证）。
        登录失效或需要安全验证时请人工处理。
        """
        browser = await self.runtime.get_browser()
        return await browser.login()

    @guarded
    @browser_action
    async def boss_view_candidate(self, profile_url: str) -> dict:
        """查看候选人详细简历。

        Args:
            profile_url: 候选人的 BOSS 直聘个人页面 URL

        Returns:
            结构化简历数据
        """
        if not browser_mod.is_boss_url(profile_url):
            raise ToolError("仅允许 BOSS 直聘 HTTPS 地址，请核对个人页面链接。")
        scraper = await self.runtime.get_actions()
        return await scraper.resume.view_candidate(profile_url)

    @guarded
    @browser_action
    async def boss_view_by_index(self, index: int) -> dict:
        """点击搜索结果中第 N 个候选人，查看详细简历并提取分享链接。

        仅在已确认当前列表和索引时使用，优先用 boss_view_by_expect_id。
        页面变化、身份不明时停止，获取链接后仅更新匹配的已有记录。

        Args:
            index: 候选人在搜索结果中的索引（0-based，来自搜索结果的 index 字段）

        Returns:
            候选人简历截图路径 + 分享链接
        """
        scraper = await self.runtime.get_actions()
        visible = await scraper.resume.get_visible_expect_ids()
        if not 0 <= index < len(visible):
            return {"error": "索引超出范围，请重新核对当前列表。"}
        return await checked_view(self.runtime.db, scraper, index, visible[index])

    @guarded
    @browser_action
    async def boss_view_by_expect_id(self, expect_id: str) -> dict:
        """通过 expectId 在当前搜索页面查找候选人并查看简历。

        自动在当前页面的候选人卡片中查找匹配的 expectId，
        找到后点击查看简历并提取分享链接。

        Args:
            expect_id: 候选人的 expectId

        Returns:
            候选人简历截图路径 + 分享链接，或错误信息
        """
        scraper = await self.runtime.get_actions()
        visible = await scraper.resume.get_visible_expect_ids()
        if not expect_id or visible.count(expect_id) != 1:
            return {
                "error": "无法在当前页面唯一定位候选人，请人工核对列表。",
                "visible_count": len(visible),
            }
        return await checked_view(
            self.runtime.db, scraper, visible.index(expect_id), expect_id
        )

    @guarded
    @browser_action
    async def boss_debug_page(self) -> dict:
        """只返回 BOSS 页面结构，不返回表单值、正文、HTML 和链接参数。"""
        browser = await self.runtime.get_browser()
        page = browser.page
        if not browser_mod.is_boss_url(page.url):
            return problem(
                "BROWSER_UNAVAILABLE", "请先在 BOSS 招聘者页面核对登录状态。"
            )
        origin = f"https://{urlsplit(page.url).hostname}"
        structure = await page.evaluate("""() => {
            const shape = el => ({
                tag: el.tagName, childCount: el.children.length, visible: el.offsetParent !== null
            });
            const sample = (selector, limit) => Array.from(document.querySelectorAll(selector)).slice(0,limit).map(shape);
            return {
                forms: sample('input, textarea, select, [contenteditable="true"]', 20),
                iframes: sample('iframe', 5), topLevel: sample('body > *',15),
                mainChildren: sample('main > *, .main > *',40), contentHtml: ''
            };
        }""")
        return {
            "url": origin,
            "title": "",
            "structure": structure,
        }
