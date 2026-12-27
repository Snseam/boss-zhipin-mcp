"""Phase 2 HR inbox triage, human-takeover safety gates, and local draft helpers."""

from __future__ import annotations

import re

_CONTACT_RE = re.compile(
    r"加微信|微信[号联系]?|加个?[Vv]|(?<![a-z])(?:wx|vx|wechat|email)(?![a-z])|联系方式|手机号?|留个?电话|方便电话|电联|打个电话|交换微信|交换电话|邮箱",
    re.I,
)
_INTERVIEW_RE = re.compile(
    r"约面|面试|视频面|现场面|一面|二面|终面|笔试|HR面|技术面|安排.*时间|方便.*面",
    re.I,
)
_SALARY_RE = re.compile(
    r"期望薪资|目前薪资|薪资范围|薪资要求|谈薪|年包|总包|底薪|试用期薪资|薪资多少|税前|报价|期权|年薪"
)
_RESUME_RE = re.compile(
    r"附件简历|发一份简历|发下简历|完整简历|简历发我|发个简历|投递简历|请求.*简历"
)
_REJECTION_RE = re.compile(
    r"暂不匹配|不太合适|不合适|岗位已停招|已招满|招满了|非常遗憾|感谢关注|暂未通过"
)
_WORK_POLICY_RE = re.compile(r"外包|驻场|劳务派遣|单休|大小周|接受出差|接受加班")
_SCREENING_RE = re.compile(
    r"到岗|在职|离职|为什么离职|工作年限|几年经验|学历|毕业|项目经验|通勤|base|工作地点",
    re.I,
)
_GREETING_RE = re.compile(r"您好|你好|方便聊聊|看到您|有兴趣|了解下|欢迎了解")

_PHONE_SEP_RE = re.compile(r"[\s\-—_.·]+")
_PHONE_OUT_RE = re.compile(r"(?<!\d)(?:\+?86)?1[3-9]\d{9}(?!\d)")
_EMAIL_OUT_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_WECHAT_OUT_RE = re.compile(
    r"(?:(?:微信|v信)[\s:：是为号]*|(?<![a-z0-9])(?:vx|wx|wechat|v)(?:[\s:：是为号]+|\s*id[\s:：是为]+))[A-Za-z0-9][A-Za-z0-9_-]{4,}"
    r"|(?<![a-z0-9])wxid_[A-Za-z0-9_-]{4,}",
    re.I,
)
_WORK_POLICY_OUT_RE = re.compile(r"接受(?:外包|驻场|劳务派遣|单休|大小周|出差|加班)")
_SALARY_OUT_RE = re.compile(
    r"\d+(?:\.\d+)?\s*(?:[kKwW万]|元\s*/\s*月)|年薪\s*\d+|总包\s*\d+|期望薪资|底薪|税前|年包|接受降薪"
)
_INTERVIEW_OUT_RE = re.compile(
    r"(?:明天|后天|大后天|周[一二三四五六日天]|星期[一二三四五六日天]|\d{1,2}[点时]).*(?:面试|方便|可以)"
    r"|(?:可以|方便|安排|约在).*(?:明天|后天|周[一二三四五六日天]|星期[一二三四五六日天]|\d{1,2}[点时]).*(?:面试|面)?"
    r"|面试.*(?:明天|后天|周[一二三四五六日天]|星期[一二三四五六日天]|\d{1,2}[点时])"
    r"|确定面试|约在"
)

HUMAN_TAKEOVER_CATEGORIES = frozenset(
    ("contact_exchange", "interview_invite", "salary_negotiation", "resume_request")
)

_CATEGORY_REASONS = {
    "contact_exchange": "涉及交换微信/电话/邮箱等联系方式",
    "interview_invite": "涉及预约或确认面试/笔试",
    "salary_negotiation": "涉及期望薪资或报价谈判",
    "resume_request": "涉及发送附件简历",
}

_SENSITIVE_RULES = (
    (_CONTACT_RE, "contact_exchange", _CATEGORY_REASONS["contact_exchange"]),
    (_INTERVIEW_RE, "interview_invite", _CATEGORY_REASONS["interview_invite"]),
    (_SALARY_RE, "salary_negotiation", _CATEGORY_REASONS["salary_negotiation"]),
    (_RESUME_RE, "resume_request", _CATEGORY_REASONS["resume_request"]),
    (_WORK_POLICY_RE, "screening_question", "涉及确认外包/驻场/单休/出差等关键条件"),
)


def classify_hr_message(text: str, *, has_resume_request: bool = False) -> dict:
    """Classify an HR or system message and determine whether human takeover is required."""
    content = (text or "").strip()
    reasons: list[str] = []
    category = "other"

    for pattern, rule_cat, reason in _SENSITIVE_RULES:
        if pattern.search(content):
            if category == "other":
                category = rule_cat
            reasons.append(reason)
    if has_resume_request:
        if category == "other":
            category = "resume_request"
        reasons.append(_CATEGORY_REASONS["resume_request"])

    if category == "other":
        category = _classify_routine(content)
    return {
        "category": category,
        "requires_human": bool(reasons),
        "human_reasons": list(dict.fromkeys(reasons)),
    }


def _classify_routine(content: str) -> str:
    if _REJECTION_RE.search(content):
        return "rejection"
    if _SCREENING_RE.search(content):
        return "screening_question"
    if _GREETING_RE.search(content):
        return "greeting"
    return "other"


def _outgoing_risks(message: str) -> tuple[list[str], bool]:
    reasons: list[str] = []
    hard_block = False
    compact_digits = _PHONE_SEP_RE.sub("", message)
    if _PHONE_OUT_RE.search(message) or _PHONE_OUT_RE.search(compact_digits):
        reasons.append("回复包含手机号等敏感隐私信息")
        hard_block = True
    if _EMAIL_OUT_RE.search(message):
        reasons.append("回复包含邮箱地址")
        hard_block = True
    if _WECHAT_OUT_RE.search(message):
        reasons.append("回复包含微信号等联系方式")
        hard_block = True
    if _SALARY_OUT_RE.search(message):
        reasons.append("回复包含薪资数字或薪资承诺")
    if _INTERVIEW_OUT_RE.search(message):
        reasons.append("回复包含面试时间承诺")
    if _WORK_POLICY_OUT_RE.search(message):
        reasons.append("回复包含外包/单休/出差等关键条件承诺")
    return reasons, hard_block


def check_outgoing_safety(message: str) -> dict:
    """Check outgoing greeting or reply text for privacy leaks or sensitive commitments."""
    reasons, hard_block = _outgoing_risks(message or "")
    deduped = list(dict.fromkeys(reasons))
    return {
        "safe": not deduped,
        "blocked": bool(deduped),
        "hard_block": hard_block,
        "reasons": deduped,
    }


def _thread_context_risks(
    *,
    thread_category: str,
    last_hr_message: str,
    recent_messages: tuple[str, ...] | list[str],
    requires_human: bool,
    human_reasons: tuple[str, ...] | list[str],
) -> tuple[list[str], bool]:
    reasons: list[str] = []
    hard_block = False
    if requires_human:
        reasons.extend(human_reasons or ("该会话已标记为需人工接管",))
    if thread_category in HUMAN_TAKEOVER_CATEGORIES:
        reasons.append(_CATEGORY_REASONS[thread_category])
        if thread_category in ("contact_exchange", "resume_request"):
            hard_block = True
    snippets = [m for m in (*recent_messages, last_hr_message) if m]
    if snippets:
        triage = classify_hr_message("\n".join(snippets))
        if triage["requires_human"]:
            reasons.extend(triage["human_reasons"])
            if triage["category"] in ("contact_exchange", "resume_request"):
                hard_block = True
    return reasons, hard_block


def check_reply_safety(
    message: str,
    *,
    thread_category: str = "",
    last_hr_message: str = "",
    recent_messages: tuple[str, ...] | list[str] = (),
    requires_human: bool = False,
    human_reasons: tuple[str, ...] | list[str] = (),
) -> dict:
    """Block automated sending on sensitive topics, sticky human flags, or privacy leaks."""
    reasons, hard_block = _thread_context_risks(
        thread_category=thread_category,
        last_hr_message=last_hr_message,
        recent_messages=recent_messages,
        requires_human=requires_human,
        human_reasons=human_reasons,
    )
    out_reasons, out_hard = _outgoing_risks(message or "")
    reasons.extend(out_reasons)
    hard_block = hard_block or out_hard
    deduped = list(dict.fromkeys(reasons))
    return {
        "safe": not deduped,
        "blocked": bool(deduped),
        "hard_block": hard_block,
        "reasons": deduped,
    }


def _extract_resume_highlights(resume_text: str, skills: list[str]) -> list[str]:
    if not resume_text:
        return []
    low = resume_text.lower()
    matched = [
        s for s in skills if isinstance(s, str) and s.strip() and s.lower() in low
    ]
    return matched[:3]


def build_greeting_draft(job: dict, resume_text: str = "") -> str:
    """Create a concise, personalized greeting draft (never auto-sent)."""
    boss = (job.get("bossName") or "您好").strip()
    title = (job.get("jobName") or "贵司岗位").strip()
    company = (job.get("brandName") or "贵司").strip()
    skills = job.get("skills") or []
    hits = _extract_resume_highlights(resume_text, skills)
    prefix = f"{boss}您好" if boss and boss != "您好" else "您好"
    if hits:
        skill_part = f"，过往项目中有 {'、'.join(hits)} 相关的落地经验"
    else:
        skill_part = "，过往背景与岗位要求比较契合"
    return (
        f"{prefix}，看到{company}正在招聘「{title}」{skill_part}。"
        "非常希望有机会进一步了解岗位具体方向和团队情况，方便沟通一下吗？"
    )


def build_reply_draft(
    thread: dict,
    *,
    job: dict | None = None,
    resume_text: str = "",
) -> dict:
    """Draft a safe suggested reply or explicit human-takeover prompt (never auto-sent)."""
    last_msg = (thread.get("lastMessage") or "").strip()
    triage = classify_hr_message(last_msg)
    existing_human = bool(thread.get("requiresHuman"))
    existing_reasons = list(thread.get("humanReasons") or ())
    category = triage["category"]
    if (
        existing_human
        and category not in HUMAN_TAKEOVER_CATEGORIES
        and thread.get("category") in HUMAN_TAKEOVER_CATEGORIES
    ):
        category = thread["category"]
    requires_human = triage["requires_human"] or existing_human
    human_reasons = list(dict.fromkeys([*existing_reasons, *triage["human_reasons"]]))
    boss = (thread.get("bossName") or "您好").strip()
    title = (thread.get("jobName") or (job or {}).get("jobName") or "这个岗位").strip()
    prefix = f"{boss}您好" if boss and boss != "您好" else "您好"

    draft = _draft_reply_text(category, prefix, title, job, resume_text)
    return {
        "draft_reply": draft,
        "sent": False,
        "category": category,
        "requires_human": requires_human,
        "human_reasons": human_reasons,
        "notice": (
            "该会话触发人工接管条件，请由本人在 BOSS 客户端或浏览器亲自处理，勿直接代发。"
            if requires_human
            else "草稿尚未发送，请人工确认文案后再决定是否发送。"
        ),
    }


def _draft_reply_text(
    category: str, prefix: str, title: str, job: dict | None, resume_text: str
) -> str:
    templates = {
        "contact_exchange": f"{prefix}，感谢联系，我稍后在 BOSS 端亲自确认联系方式并回复您。",
        "interview_invite": f"{prefix}，感谢面试邀请，我核对好日程后尽快在平台直接与您确认具体时间。",
        "salary_negotiation": f"{prefix}，感谢沟通，关于薪资范围和岗位职责我希望结合业务细节进一步了解后再沟通。",
        "resume_request": f"{prefix}，好的，我稍后在平台直接发送附件简历给您，请查收。",
        "rejection": f"{prefix}，理解，感谢您的及时反馈，祝招聘顺利。",
    }
    if category in templates:
        return templates[category]
    skills = (job or {}).get("skills") or []
    hits = _extract_resume_highlights(resume_text, skills)
    detail = f"（重点熟悉 {'、'.join(hits)}）" if hits else ""
    return f"{prefix}，感谢回复！我对「{title}」很感兴趣{detail}，方便进一步了解一下团队业务和岗位侧重点吗？"
