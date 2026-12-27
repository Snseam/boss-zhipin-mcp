import asyncio

from .driver import driver_errors
from .page import RecruiterPage

BrowserError = driver_errors() or (RuntimeError,)


class CandidateContact(RecruiterPage):
    async def greet_by_index(
        self, index: int, message: str = "", *, expect_id: str
    ) -> dict:
        """Attempt contact only if the card and dialog identify the same person."""
        p = self.browser.page
        visible = await self.get_visible_expect_ids()
        if (
            not 0 <= index < len(visible)
            or not expect_id
            or visible[index] != expect_id
            or visible.count(expect_id) != 1
        ):
            return {
                "status": "error",
                "error": "target_mismatch",
                "message": "当前列表与用户确认的编号不符或目标不唯一，未联系。请重新确认。",
            }
        frame = await self._find_existing_search_frame(p, require_visible=False)
        if not frame:
            return {"status": "error", "message": "搜索页面不可用，请重新检查页面。"}

        expected = expect_id
        if blocked := await self._page_blocker(p):
            return blocked
        if not await self._click_card(frame, index, expected):
            return {
                "status": "error",
                "error": "target_mismatch",
                "message": "列表已变化，未联系。请重新核对编号。",
            }

        await asyncio.sleep(3)
        if blocked := await self._page_blocker(p):
            return blocked
        dialog, ids = await self._candidate_dialog(p, expected)
        if not dialog:
            return {
                "status": "error",
                "error": "target_mismatch",
                "message": "候选人身份不匹配，未联系。请人工核对页面。",
            }
        result = await self._attempt_contact(dialog, message, expected=expected)
        return {
            **result,
            "ids": {key: ids[key] for key in ("geekId", "expectId", "jid")},
        }

    async def send_greeting(self, profile_url: str, message: str = "") -> dict:
        """Attempt contact without assuming that a click proves delivery."""
        p = self.browser.page
        if blocked := await self._open_profile(p, profile_url):
            return blocked
        return await self._attempt_contact(p, message)

    async def _attempt_contact(self, root, message, *, expected=None):
        selector = (
            ".btn-getcontact:visible"
            if expected
            else "button:visible:has-text('打招呼'), button:visible:has-text('沟通'), .btn-greet:visible, .btn-chat:visible"
        )
        buttons = await root.query_selector_all(selector)
        if len(buttons) != 1:
            return {
                "status": "error",
                "message": "无法唯一定位联系按钮，未发起沟通。请人工检查页面。",
            }
        button = buttons[0]
        by_index = bool(expected)
        if not expected:
            expected = await button.evaluate(
                "el => el.closest('[data-expectid]')?.dataset.expectid || ''"
            )
            if not expected:
                return {
                    "status": "error",
                    "message": "无法核实收件人，未联系。请人工核对页面。",
                }
        unknown = {
            "status": "unknown",
            "message": "无法确认沟通结果，请人工核对会话，不要重复发送。",
        }
        try:
            await button.click()
            if not message:
                return unknown
            if by_index:
                await asyncio.sleep(3)
            else:
                await self.browser.random_delay()
            await self._fill_verified_chat(expected, message, by_index)
        except (*BrowserError, RuntimeError, TimeoutError):
            return unknown
        return unknown

    async def _fill_verified_chat(self, expected, message, by_index):
        if await self._page_blocker(self.browser.page):
            return
        dialog, _ = await self._candidate_dialog(self.browser.page, expected)
        if not dialog:
            return
        fields = await dialog.query_selector_all(
            "textarea:visible, .chat-input:visible, [contenteditable='true']:visible"
        )
        if len(fields) != 1:
            return
        field = fields[0]
        await field.fill("")
        await field.type(message, delay=50)
        await (asyncio.sleep(0.5) if by_index else self.browser.random_delay())
        if await self._page_blocker(self.browser.page):
            return
        active, _ = await self._candidate_dialog(self.browser.page, expected)
        if not active or not await active.evaluate(
            "(root, el) => root.contains(el)", field
        ):
            return
        buttons = await active.query_selector_all(
            "button:visible:has-text('发送'), .btn-send:visible"
        )
        if len(buttons) == 1:
            await buttons[0].click()
