"""Geek greeting initiation and Phase 2 chat inbox sync / reading / gated reply."""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
from urllib.parse import parse_qs, urlsplit

from .. import config as config_mod
from ..services.chat_triage import (
    check_outgoing_safety,
    check_reply_safety,
    classify_hr_message,
)
from .driver import driver_errors
from .seeker_page import (
    SeekerPage,
    build_job_detail_url,
    matches_job_detail_url,
    normalize_chat_item,
)
from .throttle import DailyThrottle
from .urls import is_boss_url

log = logging.getLogger("boss-seeker-contact")
BrowserError = driver_errors() or (RuntimeError,)
SEEKER_TEMP_DIR = os.path.join(tempfile.gettempdir(), "boss-seeker-runtime")
SEEKER_GREET_THROTTLE_FILE = os.path.join(SEEKER_TEMP_DIR, "greet_throttle.json")

_DOM_JOB_IDENTITY_JS = """() => {
    const textOf = sel => (document.querySelector(sel)?.innerText || '').trim();
    const body = (document.body && document.body.innerText) || '';
    return {
        title: textOf('.job-banner .name h1, .job-detail-header h1, h1'),
        company: textOf('.sider-company .company-info a, .company-name'),
        expired: /该职位已关闭|职位已下线|岗位已停招|职位不存在/.test(body),
    };
}"""

_DOM_CHAT_LIST_JS = """() => {
    const rawItems = Array.from(document.querySelectorAll('.friend-content, .geek-item, li.chat-item'));
    const items = rawItems.filter(el => !rawItems.some(other => other !== el && other.contains(el)));
    const results = [];
    for (const el of items) {
        const cid = el.getAttribute('data-id') || el.getAttribute('data-bossid')
            || el.getAttribute('data-friendid') || '';
        const textOf = sel => (el.querySelector(sel)?.innerText || '').trim();
        const unreadText = textOf('.notice-badge, .unread-num');
        const unread = parseInt(unreadText, 10) || 0;
        const bossName = textOf('.name-text, .boss-name, .name');
        if (!cid && !bossName) continue;
        results.push({
            chatId: cid || bossName,
            encryptJobId: el.getAttribute('data-jobid') || '',
            bossName,
            brandName: textOf('.company-name, .brand-name'),
            jobName: textOf('.job-name, .position-name'),
            lastMessage: textOf('.last-msg-text, .msg-text'),
            lastMessageTime: textOf('.time, .msg-time'),
            unreadCount: unread,
        });
    }
    return results;
}"""

_DOM_CHAT_MESSAGES_JS = """() => {
    const header = (document.querySelector('.chat-record .boss-info, .top-info, .chat-header')?.innerText || '').trim();
    const nodes = document.querySelectorAll('.message-item, .chat-message li');
    const messages = [];
    for (const node of nodes) {
        const cls = node.className || '';
        const text = (node.querySelector('.text, .msg-text, .message-content')?.innerText || node.innerText || '').trim();
        if (!text) continue;
        let sender = 'hr';
        if (cls.includes('item-myself') || cls.includes('myself')) sender = 'me';
        else if (cls.includes('item-system') || cls.includes('system')) sender = 'system';
        const hasResumeCard = Boolean(node.querySelector('[class*="resume"], .card-resume'))
            || /请求.*简历|发送附件简历/.test(text);
        const time = (node.querySelector('.time, .message-time')?.innerText || '').trim();
        messages.push({sender, text: text.slice(0, 600), time, hasResumeRequest: hasResumeCard});
    }
    return {header, messages};
}"""

_SEND_BUTTON_SELECTOR = (
    "button.btn-send:visible, .btn-send:visible, button:visible:text-is('发送')"
)


def _target_matches(actual: str, expected: str) -> bool:
    if not expected:
        return True
    exp = expected.strip().lower()
    act = (actual or "").strip().lower()
    return bool(act) and (exp in act or act in exp)


def _normalize_history_msg(raw: dict) -> dict | None:
    if not isinstance(raw, dict):
        return None
    text = str(raw.get("pushText") or raw.get("body") or raw.get("text") or "").strip()
    msg_type = raw.get("type")
    has_resume_req = bool(raw.get("hasResumeRequest")) or msg_type in (7, 8, 12)
    if not text and not has_resume_req:
        return None
    sender = str(raw.get("sender") or "")
    if sender not in ("hr", "me", "system"):
        if raw.get("isSystem") or msg_type in (7, 8, 12):
            sender = "system"
        else:
            sender = "me" if raw.get("isSelf") or raw.get("fromSelf") else "hr"
    return {
        "sender": sender,
        "text": (text or "请求附件简历")[:600],
        "time": str(raw.get("time") or raw.get("timeDesc") or "").strip(),
        "hasResumeRequest": has_resume_req,
    }


def _triage_messages(messages: list[dict]) -> dict:
    incoming = [
        m
        for m in messages
        if m.get("sender") in ("hr", "system")
        and (m.get("text") or m.get("hasResumeRequest"))
    ]
    recent_slice = incoming[-5:]
    recent_texts = [m.get("text", "") for m in recent_slice if m.get("text")]
    has_resume = any(bool(m.get("hasResumeRequest")) for m in recent_slice)
    triage = classify_hr_message("\n".join(recent_texts), has_resume_request=has_resume)
    latest_hr = recent_texts[-1] if recent_texts else ""
    return {
        **triage,
        "latest_hr_message": latest_hr,
        "recent_incoming_messages": recent_texts,
    }


async def _is_leaf_button(btn, others) -> bool:
    if not hasattr(btn, "evaluate"):
        return True
    for other in others:
        if other is not btn and await btn.evaluate(
            "(el, child) => el.contains(child)", other
        ):
            return False
    return True


async def _find_exact_send_button(page):
    candidates = await page.query_selector_all(_SEND_BUTTON_SELECTOR)
    verified = []
    for btn in candidates:
        label = (await btn.inner_text() or "").strip()
        if label == "发送" and "简历" not in label and "位置" not in label:
            verified.append(btn)
    if len(verified) <= 1:
        return verified[0] if verified else None
    leaves = [btn for btn in verified if await _is_leaf_button(btn, verified)]
    return leaves[0] if len(leaves) == 1 else None


class JobContact(SeekerPage):
    def __init__(
        self,
        browser,
        *,
        max_greets_per_day: int = 25,
        min_greet_interval: float = 10.0,
        greet_jitter_max: float = 5.0,
        throttle_file: str | None = None,
    ):
        super().__init__(browser)
        self.greet_throttle = DailyThrottle(
            label="求职打招呼",
            throttle_file=(
                SEEKER_GREET_THROTTLE_FILE if throttle_file is None else throttle_file
            ),
            min_interval=min_greet_interval,
            jitter_max=greet_jitter_max,
            max_per_day=max_greets_per_day,
        )

    async def greet_job(
        self,
        encrypt_job_id: str,
        message: str = "",
        *,
        job_url: str = "",
        security_id: str = "",
        lid: str = "",
        expected_title: str = "",
        expected_company: str = "",
    ) -> dict:
        """Initiate contact for one user-confirmed job with strict identity and quota guards."""
        if message:
            out_check = check_outgoing_safety(message)
            if out_check["blocked"]:
                return {
                    "status": "blocked",
                    "error": "human_takeover_required",
                    "reasons": out_check["reasons"],
                    "message": f"招呼语触发安全闸门（{'；'.join(out_check['reasons'])}），已阻止发送，请修改文案或由本人处理。",
                }
        limit_err = await asyncio.to_thread(self.greet_throttle.check_limit)
        if limit_err:
            return limit_err
        target_url = (
            job_url
            if matches_job_detail_url(job_url, encrypt_job_id)
            else build_job_detail_url(encrypt_job_id, security_id=security_id, lid=lid)
        )
        page = self.browser.page
        if blocked := await self._page_blocker(page):
            return blocked

        await self.greet_throttle.wait_cooldown()
        await page.goto(target_url, wait_until="domcontentloaded")
        await self.browser.random_delay()
        if blocked := await self._page_blocker(page):
            return blocked
        mismatch = await self._verify_job_page(
            page, encrypt_job_id, expected_title, expected_company
        )
        if mismatch:
            return mismatch
        return await self._click_greet_button(page, encrypt_job_id, message)

    async def _verify_job_page(
        self, page, encrypt_job_id: str, expected_title: str, expected_company: str
    ) -> dict | None:
        if not matches_job_detail_url(page.url or "", encrypt_job_id):
            return {
                "status": "error",
                "error": "target_mismatch",
                "message": "岗位页面发生跳转且编号不匹配，未打招呼。请重新核对。",
            }
        identity = await page.evaluate(_DOM_JOB_IDENTITY_JS)
        if not isinstance(identity, dict):
            return {
                "status": "error",
                "error": "target_mismatch",
                "message": "无法读取岗位页面身份信息，未打招呼。",
            }
        if identity.get("expired"):
            return {
                "status": "error",
                "error": "job_expired",
                "message": "该岗位已关闭或下线，未发起沟通。",
            }
        if not _target_matches(
            identity.get("title", ""), expected_title
        ) or not _target_matches(identity.get("company", ""), expected_company):
            return {
                "status": "error",
                "error": "target_mismatch",
                "message": "岗位名称或公司与确认记录不一致，未打招呼。请重新核对。",
            }
        return None

    async def _click_greet_button(
        self, page, encrypt_job_id: str, message: str
    ) -> dict:
        continued = await page.query_selector_all(
            "a.btn-startchat:visible:text-is('继续沟通'), button:visible:text-is('继续沟通')"
        )
        if continued:
            return {
                "status": "already_greeted",
                "encryptJobId": encrypt_job_id,
                "message": "该岗位已沟通过（按钮显示「继续沟通」），未重复发送。",
            }
        buttons = await page.query_selector_all(
            "a.btn-startchat:visible:text-is('立即沟通'), button:visible:text-is('立即沟通')"
        )
        if len(buttons) != 1:
            return {
                "status": "error",
                "message": "无法唯一定位「立即沟通」按钮，未发起沟通。请人工检查页面。",
            }
        unknown = {
            "status": "unknown",
            "encryptJobId": encrypt_job_id,
            "message": "已尝试发起沟通，但无法确认平台送达结果，请人工核对会话，禁止自动重试。",
        }
        api_outcome: list[dict] = []

        async def on_add(response):
            await self._capture_friend_add(response, api_outcome)

        page.on("response", on_add)
        try:
            await asyncio.to_thread(self.greet_throttle.record)
            await buttons[0].click()
            await self.browser.random_delay()
            if api_outcome and api_outcome[-1].get("blocked"):
                return api_outcome[-1]["payload"]
            if message:
                await self._send_optional_greeting_message(page, message)
        except (*BrowserError, RuntimeError, TimeoutError):
            return unknown
        finally:
            page.remove_listener("response", on_add)
        return unknown

    async def _capture_friend_add(self, response, outcomes: list[dict]):
        url = getattr(response, "url", "") or ""
        if not is_boss_url(url) or "/wapi/zpgeek/friend/add.json" not in url:
            return
        try:
            data = await response.json()
        except (*BrowserError, ValueError):
            return
        if not isinstance(data, dict):
            return
        code = data.get("code")
        msg = str(data.get("message") or "")
        if code == 37 or "验证" in msg:
            outcomes.append(
                {
                    "blocked": True,
                    "payload": await self._build_risk_control_response(
                        msg or "friend_add:37"
                    ),
                }
            )
        elif "上限" in msg or "频繁" in msg:
            outcomes.append(
                {
                    "blocked": True,
                    "payload": {
                        "status": "blocked",
                        "error": "rate_limit",
                        "message": msg or "触发平台沟通次数上限，已停止。",
                    },
                }
            )

    async def _send_optional_greeting_message(self, page, message: str):
        if await self._page_blocker(page):
            return
        inputs = await page.query_selector_all(
            "#chat-input:visible, .chat-input:visible, textarea.input-area:visible, [contenteditable='true']:visible"
        )
        if len(inputs) != 1:
            return
        send_btn = await _find_exact_send_button(page)
        if send_btn is None:
            return
        await inputs[0].fill("")
        await inputs[0].type(message, delay=50)
        await asyncio.sleep(0.5)
        if await self._page_blocker(page):
            return
        send_btn = await _find_exact_send_button(page)
        if send_btn is not None:
            await send_btn.click()

    # --- Phase 2: Chat inbox sync, reading, and human-gated replies ---

    async def sync_chats(self, *, limit: int = 30) -> list[dict]:
        page = self.browser.page
        if blocked := await self._page_blocker(page):
            return [blocked]
        captured: list[dict] = []

        async def on_response(response):
            await self._capture_chat_list(response, captured)

        page.on("response", on_response)
        try:
            await page.goto(
                config_mod.BOSS_GEEK_CHAT_URL, wait_until="domcontentloaded"
            )
            await asyncio.sleep(2.5)
            if blocked := await self._page_blocker(page):
                return [blocked]
            rows = self._finalize_chats(captured)
            if not rows:
                dom_rows = await page.evaluate(_DOM_CHAT_LIST_JS)
                rows = self._finalize_chats(dom_rows or [])
        except (*BrowserError, RuntimeError):
            return [{"status": "error", "error": "无法读取沟通收件箱，请检查页面。"}]
        finally:
            page.remove_listener("response", on_response)
        return rows[:limit]

    @staticmethod
    async def _capture_chat_list(response, records: list[dict]):
        url = getattr(response, "url", "") or ""
        if not is_boss_url(url) or not any(
            tok in url for tok in ("getFriendList", "chat/geek/list", "friendList")
        ):
            return
        try:
            data = await response.json()
        except (*BrowserError, ValueError):
            return
        if not isinstance(data, dict):
            return
        zp = data.get("zpData")
        if not isinstance(zp, dict):
            return
        items = zp.get("result") or zp.get("friendList") or zp.get("list") or []
        if isinstance(items, list):
            records.extend(item for item in items if isinstance(item, dict))

    @staticmethod
    def _finalize_chats(items: list[dict]) -> list[dict]:
        seen = set()
        results = []
        for raw in items:
            item = normalize_chat_item(raw)
            if not item or item["chatId"] in seen:
                continue
            seen.add(item["chatId"])
            triage = classify_hr_message(item.get("lastMessage", ""))
            item.update(
                category=triage["category"],
                requiresHuman=triage["requires_human"],
                humanReasons=triage["human_reasons"],
            )
            results.append(item)
        return results

    async def _open_chat_thread(
        self,
        page,
        chat_id: str,
        *,
        expected_boss: str = "",
        expected_company: str = "",
    ) -> tuple[dict | None, list[dict]]:
        if "/web/geek/chat" not in (page.url or ""):
            await page.goto(
                config_mod.BOSS_GEEK_CHAT_URL, wait_until="domcontentloaded"
            )
            await asyncio.sleep(2.5)
        if blocked := await self._page_blocker(page):
            return blocked, []

        captured_msgs: list[dict] = []

        async def on_history(response):
            await self._capture_history(response, captured_msgs, chat_id)

        page.on("response", on_history)
        try:
            clicked = await page.evaluate(
                """({chatId, expectedBoss, expectedCompany}) => {
                    const raw = Array.from(document.querySelectorAll('.friend-content, .geek-item, li.chat-item'));
                    const items = raw.filter(el => !raw.some(o => o !== el && o.contains(el)));
                    const matches = items.filter(el => {
                        const cid = el.getAttribute('data-id') || el.getAttribute('data-bossid')
                            || el.getAttribute('data-friendid') || '';
                        if (cid) return cid === chatId;
                        const name = (el.querySelector('.name-text, .boss-name, .name')?.innerText || '').trim();
                        const comp = (el.querySelector('.company-name, .brand-name')?.innerText || '').trim();
                        if (expectedBoss && expectedCompany) {
                            return name === expectedBoss && comp.includes(expectedCompany);
                        }
                        return name === chatId && (!expectedCompany || comp.includes(expectedCompany));
                    });
                    if (matches.length !== 1) return matches.length;
                    matches[0].click();
                    return 1;
                }""",
                {
                    "chatId": chat_id,
                    "expectedBoss": expected_boss,
                    "expectedCompany": expected_company,
                },
            )
            if clicked != 1:
                return (
                    {
                        "status": "error",
                        "error": "target_mismatch",
                        "message": "无法唯一定位目标会话，未读取或发送。请先同步收件箱并核对会话。",
                    },
                    [],
                )
            await asyncio.sleep(1.5)
            if blocked := await self._page_blocker(page):
                return blocked, []
        finally:
            page.remove_listener("response", on_history)
        return None, captured_msgs

    @staticmethod
    def _history_url_matches(url: str, chat_id: str) -> bool:
        if not is_boss_url(url) or "/wapi/zpchat/geek/historyMsg" not in url:
            return False
        query = parse_qs(urlsplit(url).query)
        id_keys = ("gid", "bossId", "encryptBossId", "friendId")
        present = [val for key in id_keys for val in query.get(key, ())]
        if chat_id and present:
            return chat_id in present
        return True

    @classmethod
    async def _capture_history(cls, response, records: list[dict], chat_id: str):
        url = getattr(response, "url", "") or ""
        if not cls._history_url_matches(url, chat_id):
            return
        try:
            data = await response.json()
        except (*BrowserError, ValueError):
            return
        zp = data.get("zpData") if isinstance(data, dict) else None
        msgs = (
            (zp.get("messages") or zp.get("list") or []) if isinstance(zp, dict) else []
        )
        if isinstance(msgs, list):
            records.extend(
                item for raw in msgs if (item := _normalize_history_msg(raw))
            )

    async def read_chat(
        self,
        chat_id: str,
        *,
        expected_boss: str = "",
        expected_company: str = "",
        limit: int = 20,
    ) -> dict:
        page = self.browser.page
        err, captured = await self._open_chat_thread(
            page,
            chat_id,
            expected_boss=expected_boss,
            expected_company=expected_company,
        )
        if err:
            return err
        dom = await page.evaluate(_DOM_CHAT_MESSAGES_JS)
        header = dom.get("header", "") if isinstance(dom, dict) else ""
        if (expected_boss and not _target_matches(header, expected_boss)) or (
            expected_company and not _target_matches(header, expected_company)
        ):
            return {
                "status": "error",
                "error": "target_mismatch",
                "message": "打开的会话对象与预期 HR 或公司不一致，已停止读取。",
            }
        messages = (
            captured or (dom.get("messages") if isinstance(dom, dict) else []) or []
        )
        recent = messages[-limit:]
        triage = _triage_messages(recent)
        return {
            "status": "success",
            "chatId": chat_id,
            "messages": recent,
            **triage,
        }

    async def reply_chat(
        self,
        chat_id: str,
        message: str,
        *,
        expected_boss: str = "",
        expected_company: str = "",
        thread_category: str = "",
        requires_human: bool = False,
        human_reasons: list[str] | None = None,
    ) -> dict:
        """Send a confirmed routine reply; hard-block sensitive HR topics for human takeover."""
        precheck = check_reply_safety(
            message,
            thread_category=thread_category,
            requires_human=requires_human,
            human_reasons=human_reasons or (),
        )
        if precheck["blocked"]:
            return {
                "status": "blocked",
                "error": "human_takeover_required",
                "reasons": precheck["reasons"],
                "message": f"触发人工接管闸门（{'；'.join(precheck['reasons'])}），已阻止自动发送，请本人在平台处理。",
            }
        page = self.browser.page
        err, captured = await self._open_chat_thread(
            page,
            chat_id,
            expected_boss=expected_boss,
            expected_company=expected_company,
        )
        if err:
            return err
        dom = await page.evaluate(_DOM_CHAT_MESSAGES_JS)
        header = dom.get("header", "") if isinstance(dom, dict) else ""
        if not _target_matches(header, expected_boss) or not _target_matches(
            header, expected_company
        ):
            return {
                "status": "error",
                "error": "target_mismatch",
                "message": "当前会话标题与确认的 HR 或公司不一致，未发送。",
            }
        messages = (
            captured or (dom.get("messages") if isinstance(dom, dict) else []) or []
        )
        live_triage = _triage_messages(messages)
        live_check = check_reply_safety(
            message,
            thread_category=live_triage["category"],
            last_hr_message=live_triage["latest_hr_message"],
            recent_messages=live_triage["recent_incoming_messages"],
            requires_human=live_triage["requires_human"],
            human_reasons=live_triage["human_reasons"],
        )
        if live_check["blocked"]:
            return {
                "status": "blocked",
                "error": "human_takeover_required",
                "reasons": live_check["reasons"],
                "message": f"最新消息触发人工接管闸门（{'；'.join(live_check['reasons'])}），未发送，请本人处理。",
            }
        return await self._submit_verified_reply(
            page,
            chat_id,
            message,
            expected_boss=expected_boss,
            expected_company=expected_company,
        )

    async def _submit_verified_reply(
        self,
        page,
        chat_id: str,
        message: str,
        *,
        expected_boss: str,
        expected_company: str,
    ) -> dict:
        unknown = {
            "status": "unknown",
            "chatId": chat_id,
            "message": "已尝试发送回复，但无法确认平台送达结果，请人工核对会话，禁止自动重试。",
        }
        inputs = await page.query_selector_all(
            "#chat-input:visible, .chat-input:visible, textarea.input-area:visible, [contenteditable='true']:visible"
        )
        if len(inputs) != 1:
            return {
                "status": "error",
                "message": "无法唯一定位聊天输入框，未发送。请人工检查页面。",
            }
        send_btn = await _find_exact_send_button(page)
        if send_btn is None:
            return {
                "status": "error",
                "message": "无法唯一定位精确的「发送」按钮，未发送。请人工检查页面。",
            }
        try:
            await inputs[0].fill("")
            await inputs[0].type(message, delay=50)
            await asyncio.sleep(0.5)
            if await self._page_blocker(page):
                return unknown
            dom = await page.evaluate(_DOM_CHAT_MESSAGES_JS)
            header = dom.get("header", "") if isinstance(dom, dict) else ""
            if not _target_matches(header, expected_boss) or not _target_matches(
                header, expected_company
            ):
                return unknown
            send_btn = await _find_exact_send_button(page)
            if send_btn is None:
                return {
                    "status": "error",
                    "message": "发送前按钮状态异常，未点击发送。请人工检查页面。",
                }
            await send_btn.click()
        except (*BrowserError, RuntimeError, TimeoutError):
            return unknown
        return unknown
