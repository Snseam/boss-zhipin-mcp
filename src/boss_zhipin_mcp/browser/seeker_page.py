"""Shared BOSS Zhipin Geek (job-seeker) page checks, filter mapping, and JSON normalizers."""

from __future__ import annotations

import logging
from urllib.parse import quote, urlencode, urlsplit

from ..config import BOSS_GEEK_JOB_DETAIL_URL, BOSS_GEEK_JOBS_URL
from ..services.seeker_scoring import parse_salary_range
from .driver import driver_errors
from .page import LoginRequiredError, RiskControlError
from .urls import is_boss_url, matches_job_detail_url, valid_job_id

log = logging.getLogger(__name__)
BrowserError = driver_errors() or (RuntimeError,)

CITY_CODES = {
    "全国": "100010000",
    "北京": "101010100",
    "上海": "101020100",
    "广州": "101280100",
    "深圳": "101280600",
    "杭州": "101210100",
    "成都": "101270100",
    "南京": "101190100",
    "武汉": "101200100",
    "西安": "101110100",
    "苏州": "101190400",
    "天津": "101030100",
    "重庆": "101040100",
    "厦门": "101230200",
    "长沙": "101250100",
    "合肥": "101220100",
    "青岛": "101120200",
    "郑州": "101180100",
    "宁波": "101210400",
    "佛山": "101280800",
    "东莞": "101281600",
}
EXPERIENCE_CODES = {
    "在校/应届": "108",
    "应届生": "102",
    "经验不限": "101",
    "1年以内": "103",
    "1-3年": "104",
    "3-5年": "105",
    "5-10年": "106",
    "10年以上": "107",
}
DEGREE_CODES = {
    "大专": "202",
    "本科": "203",
    "硕士": "204",
    "博士": "205",
}
SALARY_CODES = {
    "3K以下": "402",
    "3-5K": "403",
    "5-10K": "404",
    "10-20K": "405",
    "20-50K": "406",
    "50K以上": "407",
}


class RoleMismatchError(Exception):
    """Raised when the browser session is authenticated as Recruiter instead of Seeker."""


def build_jobs_search_url(
    keyword: str,
    *,
    city: str = "",
    experience: str = "",
    degree: str = "",
    salary: str = "",
) -> tuple[str, list[str]]:
    """Build Geek job search URL with real platform filter codes and report unmapped ones."""
    params = {"query": keyword}
    unapplied: list[str] = []
    mappings = (
        ("city", city, CITY_CODES),
        ("experience", experience, EXPERIENCE_CODES),
        ("degree", degree, DEGREE_CODES),
        ("salary", salary, SALARY_CODES),
    )
    for key, raw, table in mappings:
        val = (raw or "").strip()
        if not val:
            continue
        code = table.get(val) or (val if val.isdigit() else None)
        if code:
            params[key] = code
        else:
            unapplied.append(key)
    return f"{BOSS_GEEK_JOBS_URL}?{urlencode(params)}", unapplied


def build_job_detail_url(
    encrypt_job_id: str, *, security_id: str = "", lid: str = ""
) -> str:
    safe_id = quote(encrypt_job_id.strip(), safe="")
    base = BOSS_GEEK_JOB_DETAIL_URL.format(job_id=safe_id)
    params = {}
    if security_id:
        params["securityId"] = security_id
    if lid:
        params["lid"] = lid
    return f"{base}?{urlencode(params)}" if params else base


def _clean_str_list(values) -> list[str]:
    if not isinstance(values, list):
        return []
    return [str(v).strip() for v in values if isinstance(v, str) and v.strip()]


def normalize_job_item(raw: dict, *, source: str = "search") -> dict | None:
    """Normalize a /wapi/zpgeek/ jobList item into the canonical JobDB schema."""
    if not isinstance(raw, dict):
        return None
    jid = str(raw.get("encryptJobId") or raw.get("jobId") or "").strip()
    if not valid_job_id(jid):
        return None
    salary_desc = str(raw.get("salaryDesc") or "").strip()
    min_k, max_k, months = parse_salary_range(salary_desc)
    security_id = str(raw.get("securityId") or "").strip()
    lid = str(raw.get("lid") or "").strip()
    job_url = str(raw.get("jobUrl") or "").strip()
    if not matches_job_detail_url(job_url, jid):
        job_url = build_job_detail_url(jid, security_id=security_id, lid=lid)
    return {
        "encryptJobId": jid,
        "securityId": security_id,
        "lid": lid,
        "jobUrl": job_url,
        "jobName": str(raw.get("jobName") or "").strip(),
        "salaryDesc": salary_desc,
        "salaryMinK": min_k,
        "salaryMaxK": max_k,
        "salaryMonths": months,
        "salaryFromDom": bool(raw.get("salaryFromDom", False)),
        "cityName": str(raw.get("cityName") or "").strip(),
        "areaDistrict": str(raw.get("areaDistrict") or "").strip(),
        "businessDistrict": str(raw.get("businessDistrict") or "").strip(),
        "experience": str(
            raw.get("jobExperience") or raw.get("experience") or ""
        ).strip(),
        "degree": str(raw.get("jobDegree") or raw.get("degree") or "").strip(),
        "skills": _clean_str_list(raw.get("skills") or raw.get("jobLabels") or []),
        "welfareList": _clean_str_list(raw.get("welfareList") or []),
        "brandName": str(raw.get("brandName") or "").strip(),
        "brandScaleName": str(raw.get("brandScaleName") or "").strip(),
        "brandStageName": str(raw.get("brandStageName") or "").strip(),
        "brandIndustry": str(raw.get("brandIndustry") or "").strip(),
        "bossName": str(raw.get("bossName") or "").strip(),
        "bossTitle": str(raw.get("bossTitle") or "").strip(),
        "bossOnline": bool(raw.get("bossOnline")),
        "activeTimeDesc": str(
            raw.get("activeTimeDesc") or ("刚刚活跃" if raw.get("bossOnline") else "")
        ).strip(),
        "source": source,
    }


def normalize_job_detail(zp_data: dict) -> dict:
    """Normalize a /wapi/zpgeek/job/detail.json zpData payload."""
    if not isinstance(zp_data, dict):
        return {}
    job_info = (
        zp_data.get("jobInfo") if isinstance(zp_data.get("jobInfo"), dict) else {}
    )
    boss_info = (
        zp_data.get("bossInfo") if isinstance(zp_data.get("bossInfo"), dict) else {}
    )
    brand_info = (
        zp_data.get("brandComInfo")
        if isinstance(zp_data.get("brandComInfo"), dict)
        else {}
    )
    salary_desc = str(job_info.get("salaryDesc") or "").strip()
    min_k, max_k, months = parse_salary_range(salary_desc)
    expired = bool(job_info.get("invalidStatus")) or job_info.get("jobStatusDesc") in (
        "已关闭",
        "已下线",
    )
    welfare = _clean_str_list(
        brand_info.get("welfareList")
        or job_info.get("welfareList")
        or zp_data.get("welfareList")
        or []
    )
    skills = _clean_str_list(job_info.get("showSkills") or [])
    detail = {
        "jobDescription": str(job_info.get("postDescription") or "").strip(),
        "welfareList": welfare,
        "skills": skills,
        "activeTimeDesc": str(boss_info.get("activeTimeDesc") or "").strip(),
        "bossOnline": bool(boss_info.get("bossOnline")),
        "bossName": str(boss_info.get("name") or "").strip(),
        "bossTitle": str(boss_info.get("title") or "").strip(),
        "expired": expired,
    }
    if salary_desc and max_k > 0:
        detail.update(
            salaryDesc=salary_desc,
            salaryMinK=min_k,
            salaryMaxK=max_k,
            salaryMonths=months,
        )
    elif salary_desc:
        detail["salaryDesc"] = salary_desc
    return detail


def normalize_chat_item(raw: dict) -> dict | None:
    """Normalize a Geek chat list item into canonical chat metadata."""
    if not isinstance(raw, dict):
        return None
    cid = str(
        raw.get("chatId")
        or raw.get("encryptBossId")
        or raw.get("friendId")
        or raw.get("uid")
        or ""
    ).strip()
    if not cid:
        return None
    last_from = str(raw.get("lastMessageFrom") or "").strip()
    if last_from not in ("hr", "me", "system"):
        last_from = "me" if raw.get("lastIsSelf") else "hr"
    try:
        unread = int(raw.get("unreadCount") or raw.get("unreadMsgCount") or 0)
    except (TypeError, ValueError):
        unread = 0
    return {
        "chatId": cid,
        "encryptJobId": str(raw.get("encryptJobId") or raw.get("jobId") or "").strip(),
        "securityId": str(raw.get("securityId") or "").strip(),
        "bossName": str(raw.get("bossName") or raw.get("name") or "").strip(),
        "bossTitle": str(raw.get("bossTitle") or raw.get("title") or "").strip(),
        "brandName": str(raw.get("brandName") or raw.get("company") or "").strip(),
        "jobName": str(raw.get("jobName") or "").strip(),
        "lastMessage": str(raw.get("lastMessage") or raw.get("lastMsg") or "").strip(),
        "lastMessageFrom": last_from,
        "lastMessageTime": str(
            raw.get("lastMessageTime") or raw.get("lastTS") or ""
        ).strip(),
        "unreadCount": max(0, unread),
    }


class SeekerPage:
    """Base page controller for BOSS Zhipin Geek (job-seeker) pages."""

    def __init__(self, browser):
        self.browser = browser

    async def _detect_risk_control(self, page) -> str | None:
        url = (getattr(page, "url", "") or "").lower()
        for token in ("verify-slider", "/safe/verify", "captcha", "/web/user/safe"):
            if token in url:
                return f"url:{token}"
        try:
            reason = await page.evaluate("""() => {
                const selectors = [
                    '.verify-wrap', '.captcha', '.slider-verify',
                    '#wrap-verify', '.geetest_holder', '.geetest_panel',
                    '[class*="verify-slider"]', '[class*="captcha"]'
                ];
                for (const sel of selectors) {
                    const el = document.querySelector(sel);
                    if (el && el.offsetWidth > 0 && el.offsetHeight > 0) {
                        return 'selector:' + sel;
                    }
                }
                const text = (document.body && document.body.innerText) || '';
                const match = /安全验证|滑动验证|请完成验证|请进行安全验证|操作过于频繁|行为异常|访问异常|账号存在异常/.exec(text);
                return match ? 'text:' + match[0] : null;
            }""")
            return reason or None
        except BrowserError as exc:
            raise RuntimeError("无法核对求职页面状态，请检查浏览器。") from exc

    async def _detect_role_mismatch(self, page) -> str | None:
        url = getattr(page, "url", "") or ""
        if is_boss_url(url):
            path = urlsplit(url).path
            if path.startswith(("/web/boss/", "/web/chat/")):
                return f"url:{path}"
        try:
            return await page.evaluate("""() => {
                const visible = sel => Array.from(document.querySelectorAll(sel))
                    .some(el => el.offsetWidth > 0 && el.offsetHeight > 0);
                if (visible('dl.menu-geeksearch, a[ka="menu-geek-search"], .menu-geek-recommend')) {
                    return 'recruiter_dom';
                }
                const text = (document.body && document.body.innerText) || '';
                if (/请切换身份|当前为招聘者|切换为牛人/.test(text)) {
                    return 'switch_identity_prompt';
                }
                return null;
            }""")
        except BrowserError:
            return None

    async def _is_login_page(self, page) -> bool:
        url = getattr(page, "url", "") or ""
        parsed = urlsplit(url.lower())
        is_login_route = parsed.hostname == "login.zhipin.com" or any(
            token in parsed.path for token in ("/web/user", "/bticket", "/login")
        )
        if not is_login_route:
            return False
        try:
            body_class = await page.evaluate(
                "(document.body && document.body.className) || ''"
            )
            if "login" in str(body_class).lower():
                return True
            return (
                await page.query_selector(
                    '.nav-figure, .user-nav .label-text, a[ka="header-username"], .chat-container .friend-content'
                )
                is None
            )
        except BrowserError:
            return True

    async def _build_risk_control_response(self, reason: str) -> dict:
        payload = {
            "error": "risk_control",
            "needs_verification": True,
            "reason": reason,
            "message": f"检测到风控/安全验证（{reason}），已停止后续操作，请在浏览器中手动处理",
        }
        checker = getattr(self.browser, "check_and_screenshot_verification", None)
        if callable(checker):
            try:
                verify = await checker()
                if isinstance(verify, dict) and verify.get("screenshot"):
                    payload["screenshot"] = verify["screenshot"]
            except (*BrowserError, RuntimeError, OSError):
                log.warning("Verification detected. Check the browser manually.")
        return payload

    @staticmethod
    def _build_role_mismatch_response(reason: str) -> dict:
        return {
            "status": "blocked",
            "error": "role_mismatch",
            "reason": reason,
            "message": "当前登录的是招聘者（BOSS）身份，请在 BOSS 直聘 App「我的 -> 设置 -> 切换身份」切换为牛人（求职者）后再试。",
        }

    async def _check_page(self, page):
        if page.url != "about:blank" and not is_boss_url(page.url):
            raise RuntimeError("当前页面不是 BOSS 求职者端，请重新核对。")
        reason = await self._detect_risk_control(page)
        if reason:
            raise RiskControlError(reason)
        mismatch = await self._detect_role_mismatch(page)
        if mismatch:
            raise RoleMismatchError(mismatch)
        if await self._is_login_page(page):
            raise LoginRequiredError("当前处于登录页或登录已失效，请先完成登录。")

    async def _page_blocker(self, page):
        try:
            await self._check_page(page)
        except RiskControlError as exc:
            return {
                "status": "error",
                **await self._build_risk_control_response(str(exc)),
            }
        except RoleMismatchError as exc:
            return self._build_role_mismatch_response(str(exc))
        except LoginRequiredError as exc:
            return {"status": "error", "error": "login_required", "message": str(exc)}
        return None
