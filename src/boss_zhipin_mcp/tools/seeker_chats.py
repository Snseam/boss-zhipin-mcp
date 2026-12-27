"""Phase 2 MCP tools for HR inbox sync, thread reading, reply drafting, and gated reply."""

from __future__ import annotations

from fastmcp.exceptions import ToolError

from ..errors import guarded, problem
from ..seeker_runtime import SeekerToolGroup, seeker_browser_action
from ..services import chat_triage
from .seeker_reads import PositiveCount, compact_chat


class SeekerChatTools(SeekerToolGroup):
    @guarded
    @seeker_browser_action
    async def boss_seeker_sync_chats(
        self,
        limit: PositiveCount = 30,
    ) -> dict:
        """只读同步 BOSS 求职端收件箱会话到本地库，分类 HR 消息并标注需人工接管的会话。"""
        actions = await self.runtime.get_actions()
        threads = await actions.contact.sync_chats(limit=limit)
        if threads and (
            threads[0].get("error") or threads[0].get("needs_verification")
        ):
            return threads[0]
        db = self.runtime.db
        summary = await db.run(db.sync_chats, threads)
        stored = [
            await db.run(db.get_chat, t["chatId"]) or t
            for t in threads
            if t.get("chatId")
        ]
        needs_human = [compact_chat(t) for t in stored if t.get("requiresHuman")]
        return {
            "status": "success",
            **summary,
            "human_takeover_count": len(needs_human),
            "human_takeover_chats": needs_human,
            "chats": [compact_chat(t) for t in stored],
        }

    @guarded
    @seeker_browser_action
    async def boss_seeker_read_chat(
        self,
        chat_id: str,
        *,
        expected_boss: str = "",
        expected_company: str = "",
        limit: PositiveCount = 20,
    ) -> dict:
        """只读打开指定会话并拉取最近消息与风控/人工接管分类，不发送消息。"""
        if not chat_id or chat_id.strip() != chat_id:
            raise ToolError("请提供非空且无首尾空格的 chat_id。")
        db = self.runtime.db
        cached = await db.run(db.get_chat, chat_id)
        boss = expected_boss.strip() or (cached or {}).get("bossName", "").strip()
        company = (
            expected_company.strip() or (cached or {}).get("brandName", "").strip()
        )
        actions = await self.runtime.get_actions()
        result = await actions.contact.read_chat(
            chat_id, expected_boss=boss, expected_company=company, limit=limit
        )
        if result.get("error") == "target_mismatch":
            return problem(
                "TARGET_MISMATCH", result["message"], error="target_mismatch"
            )
        if result.get("status") == "success" and cached is not None:
            sticky_human = bool(cached.get("requiresHuman")) or bool(
                result.get("requires_human")
            )
            merged_reasons = list(
                dict.fromkeys(
                    [
                        *(cached.get("humanReasons") or ()),
                        *(result.get("human_reasons") or ()),
                    ]
                )
            )
            await db.run(
                db.save_chat_draft,
                chat_id,
                cached.get("draftReply", ""),
                category=result.get("category") or cached.get("category"),
                requires_human=sticky_human,
                human_reasons=merged_reasons,
            )
        return result

    @guarded
    async def boss_seeker_draft_reply(
        self,
        chat_id: str,
        message: str = "",
    ) -> dict:
        """为已同步的 HR 会话起草或保存回复草稿（本地只写，尚未发送，附带人工接管评估）。"""
        if not chat_id or chat_id.strip() != chat_id:
            return problem("INVALID_ARGUMENT", "请提供非空且无首尾空格的 chat_id。")
        db = self.runtime.db
        thread = await db.run(db.get_chat, chat_id)
        if not thread:
            return problem(
                "NOT_FOUND", "未找到对应会话，请先同步收件箱并核对 chat_id。"
            )
        job = (
            await db.run(db.get, thread["encryptJobId"])
            if thread.get("encryptJobId")
            else None
        )
        generated = chat_triage.build_reply_draft(
            thread, job=job, resume_text=self.runtime.resume_text or ""
        )
        draft = message.strip() or generated["draft_reply"]
        safety = chat_triage.check_reply_safety(
            draft,
            thread_category=generated["category"],
            last_hr_message=thread.get("lastMessage", ""),
            requires_human=bool(thread.get("requiresHuman")),
            human_reasons=thread.get("humanReasons") or (),
        )
        requires_human = (
            bool(thread.get("requiresHuman"))
            or generated["requires_human"]
            or safety["blocked"]
        )
        reasons = list(
            dict.fromkeys(
                [
                    *(thread.get("humanReasons") or ()),
                    *generated["human_reasons"],
                    *safety["reasons"],
                ]
            )
        )
        await db.run(
            db.save_chat_draft,
            chat_id,
            draft,
            category=generated["category"],
            requires_human=requires_human,
            human_reasons=reasons,
        )
        return {
            "status": "draft_saved",
            "sent": False,
            "chat_id": chat_id,
            "bossName": thread.get("bossName", ""),
            "brandName": thread.get("brandName", ""),
            "category": generated["category"],
            "requires_human": requires_human,
            "human_reasons": reasons,
            "draft_reply": draft,
            "message": (
                "已保存草稿（尚未发送）。该会话触发人工接管条件，请本人在平台处理。"
                if requires_human
                else "回复草稿已保存（尚未发送）。请人工确认文案后再决定是否发送。"
            ),
        }

    @guarded
    @seeker_browser_action
    async def boss_seeker_reply_chat(
        self,
        chat_id: str,
        message: str,
        *,
        expected_boss: str = "",
        expected_company: str = "",
    ) -> dict:
        """向已确认的 HR 会话发送常规回复。涉及约面、谈薪、换微信/电话、发简历时强制阻断交还人工。"""
        if not chat_id or chat_id.strip() != chat_id:
            raise ToolError("请提供非空且无首尾空格的 chat_id。")
        text = (message or "").strip()
        if not text:
            raise ToolError("回复内容不能为空，请先起草并由用户确认回复文本。")
        db = self.runtime.db
        thread = await db.run(db.get_chat, chat_id)
        boss = expected_boss.strip() or (thread or {}).get("bossName", "").strip()
        company = (
            expected_company.strip() or (thread or {}).get("brandName", "").strip()
        )
        category = (thread or {}).get("category", "")
        sticky_human = bool((thread or {}).get("requiresHuman"))
        sticky_reasons = list((thread or {}).get("humanReasons") or ())
        if not boss or not company:
            raise ToolError(
                "缺少 expected_boss 或 expected_company 核对信息，请先同步收件箱或显式传入 HR 姓名与公司名。"
            )

        precheck = chat_triage.check_reply_safety(
            text,
            thread_category=category,
            last_hr_message=(thread or {}).get("lastMessage", ""),
            requires_human=sticky_human,
            human_reasons=sticky_reasons,
        )
        if precheck["blocked"]:
            return problem(
                "HUMAN_TAKEOVER_REQUIRED",
                f"触发人工接管闸门（{'；'.join(precheck['reasons'])}），已阻止自动发送，请本人在 BOSS 平台处理。",
                reasons=precheck["reasons"],
            )

        actions = await self.runtime.get_actions()
        result = await actions.contact.reply_chat(
            chat_id,
            text,
            expected_boss=boss,
            expected_company=company,
            thread_category=category,
            requires_human=sticky_human,
            human_reasons=sticky_reasons,
        )
        if result.get("error") == "target_mismatch":
            return problem(
                "TARGET_MISMATCH", result["message"], error="target_mismatch"
            )
        if result.get("status") in ("error", "blocked", "unknown"):
            return result
        return {
            **result,
            "status": "unknown",
            "message": "未核实回复结果，请人工检查会话，不要重复发送。",
        }
