"""Rule-based hard screening, risk detection, and resume-aware job scoring."""

from __future__ import annotations

import heapq
import re
from functools import lru_cache
from operator import itemgetter

from ..storage.jobs import SCORABLE_STATUSES

_RANK_KEY = itemgetter(0, 1)
_UNIT_RANGE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*[-~～]\s*(\d+(?:\.\d+)?)\s*([KkWw万])")
_MONTHS_RE = re.compile(r"[·・•\s]+(\d+)\s*薪")
_YUAN_MONTH_RE = re.compile(r"(\d+(?:\.\d+)?)\s*[-~～]\s*(\d+(?:\.\d+)?)\s*元\s*/\s*月")
_YUAN_DAY_RE = re.compile(r"(\d+(?:\.\d+)?)\s*[-~～]\s*(\d+(?:\.\d+)?)\s*元\s*/\s*天")
_YUAN_HOUR_RE = re.compile(r"(\d+(?:\.\d+)?)\s*[-~～]\s*(\d+(?:\.\d+)?)\s*元\s*/\s*时")
_YUAN_WEEK_RE = re.compile(r"(\d+(?:\.\d+)?)\s*[-~～]\s*(\d+(?:\.\d+)?)\s*元\s*/\s*周")
_ASCII_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9+#.-]{1,20}")
_ZH_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]{2,6}")
_OUTSOURCE_WORD_RE = re.compile(r"(?<![a-z0-9])od(?![a-z0-9])", re.I)

_DEFAULT_OUTSOURCE_TERMS = (
    "外包",
    "驻场",
    "派驻",
    "劳务派遣",
    "人力外派",
    "华为od",
    "软通",
    "中软国际",
    "法本",
    "博彦",
    "文思海辉",
    "德科",
)
_ACTIVE_RANK = {
    "刚刚活跃": 5,
    "在线": 5,
    "今日活跃": 4,
    "昨日活跃": 3,
    "3日内活跃": 3,
    "本周活跃": 2,
    "2周内活跃": 1,
    "本月活跃": 1,
}


def _ordered_pair(low: float, high: float) -> tuple[int, int]:
    a, b = round(low), round(high)
    return (b, a) if a > b else (a, b)


@lru_cache(maxsize=2048)
def parse_salary_range(text: str) -> tuple[int, int, int]:
    """Parse BOSS salary string into (min_k, max_k, months). Returns (0, 0, 12) if unclear."""
    if not text or "面议" in text:
        return 0, 0, 12
    months_match = _MONTHS_RE.search(text)
    months = int(months_match.group(1)) if months_match else 12
    for pattern, factor in (
        (_YUAN_MONTH_RE, 1 / 1000),
        (_YUAN_DAY_RE, 21.75 / 1000),
        (_YUAN_HOUR_RE, 174 / 1000),
        (_YUAN_WEEK_RE, 4.33 / 1000),
    ):
        match = pattern.search(text)
        if match:
            low, high = _ordered_pair(
                float(match.group(1)) * factor, float(match.group(2)) * factor
            )
            return low, high, months
    match = _UNIT_RANGE_RE.search(text)
    if not match:
        return 0, 0, months
    mult = 10.0 if match.group(3).lower() in ("w", "万") else 1.0
    low, high = _ordered_pair(
        float(match.group(1)) * mult, float(match.group(2)) * mult
    )
    return low, high, months


def _activity_score(job: dict) -> int:
    if job.get("bossOnline"):
        return 5
    desc = (job.get("activeTimeDesc") or "").strip()
    for label, rank in _ACTIVE_RANK.items():
        if label in desc:
            return rank
    if any(token in desc for token in ("月前", "半年前", "年前")):
        return -1
    return 0


def _job_searchable_text(job: dict) -> str:
    parts = [
        job.get("jobName") or "",
        job.get("brandName") or "",
        job.get("brandIndustry") or "",
        " ".join(job.get("skills") or ()),
        " ".join(job.get("welfareList") or ()),
        job.get("jobDescription") or "",
    ]
    return " ".join(parts).lower()


def _is_outsource_suspected(text: str) -> bool:
    return any(term in text for term in _DEFAULT_OUTSOURCE_TERMS) or bool(
        _OUTSOURCE_WORD_RE.search(text)
    )


def detect_risk_flags(job: dict, filter_cfg: dict) -> list[str]:
    """Identify non-fatal risk signals to display alongside job summaries."""
    flags: list[str] = []
    text = _job_searchable_text(job)
    if _is_outsource_suspected(text):
        flags.append("outsource_suspected")
    if _activity_score(job) <= 0:
        flags.append("inactive_hr")
    min_k, max_k, _ = parse_salary_range(job.get("salaryDesc") or "")
    if max_k == 0 and min_k == 0:
        flags.append("salary_unclear")
    if not (job.get("jobDescription") or "").strip():
        flags.append("jd_missing")
    require_welfare = filter_cfg.get("require_welfare") or ()
    has_welfare_info = bool(job.get("welfareList") or job.get("jobDescription"))
    if require_welfare and not has_welfare_info:
        flags.append("welfare_unverified")
    return flags


def _check_welfare_filter(job: dict, require_welfare: tuple[str, ...]) -> bool:
    if not require_welfare:
        return True
    welfare_blob = " ".join(
        [*(job.get("welfareList") or ()), job.get("jobDescription") or ""]
    ).lower()
    if not welfare_blob.strip():
        return True
    return all(term.lower() in welfare_blob for term in require_welfare)


def _check_activity_filter(job: dict, active_levels: tuple[str, ...]) -> bool:
    if not active_levels or job.get("bossOnline"):
        return True
    desc = (job.get("activeTimeDesc") or "").strip()
    if not desc:
        return True
    return any(level in desc for level in active_levels)


def _hard_filter_reason(job: dict, cfg: dict) -> str | None:
    company = (job.get("brandName") or "").lower()
    if any(blocked in company for blocked in cfg["exclude_companies"]):
        return "company"
    text = _job_searchable_text(job)
    if any(kw in text for kw in cfg["exclude_keywords"]):
        return "keyword"
    min_salary_k = cfg["min_salary_k"]
    if min_salary_k:
        _, max_k, _ = parse_salary_range(job.get("salaryDesc") or "")
        if max_k and max_k < min_salary_k:
            return "salary"
    if not _check_activity_filter(job, cfg["active_levels"]):
        return "activity"
    if not _check_welfare_filter(job, cfg["require_welfare"]):
        return "welfare"
    return None


def _extract_tokens(text: str) -> frozenset[str]:
    ascii_toks = (tok.lower() for tok in _ASCII_TOKEN_RE.findall(text or ""))
    zh_toks = _ZH_TOKEN_RE.findall(text or "")
    return frozenset((*ascii_toks, *zh_toks))


def _prepare_config(profile: dict, resume_text: str) -> dict:
    target = profile.get("target") or {}
    flt = profile.get("filter") or {}
    scoring = profile.get("scoring") or {}
    return {
        "min_salary_k": target.get("min_salary_k") or 0,
        "max_salary_k": target.get("max_salary_k") or 0,
        "exclude_companies": tuple(
            c.lower() for c in (flt.get("exclude_companies") or ()) if c
        ),
        "exclude_keywords": tuple(
            k.lower() for k in (flt.get("exclude_keywords") or ()) if k
        ),
        "require_welfare": tuple(w for w in (flt.get("require_welfare") or ()) if w),
        "active_levels": tuple(a for a in (flt.get("active_levels") or ()) if a),
        "must_skills": tuple(
            (s, s.lower()) for s in (scoring.get("must_skills") or ()) if s
        ),
        "bonus_skills": tuple(
            (s, s.lower()) for s in (scoring.get("bonus_skills") or ()) if s
        ),
        "preferred_stages": frozenset(scoring.get("preferred_stages") or ()),
        "preferred_scales": frozenset(scoring.get("preferred_scales") or ()),
        "resume_tokens": _extract_tokens(resume_text or ""),
        "filter_raw": flt,
    }


def _score_single_job(job: dict, cfg: dict, flags: list[str]):
    text = _job_searchable_text(job)
    score = 45
    must_hits = [orig for orig, low in cfg["must_skills"] if low in text]
    bonus_hits = [orig for orig, low in cfg["bonus_skills"] if low in text]
    score += min(len(must_hits) * 8, 24)
    score += min(len(bonus_hits) * 4, 12)
    score += _resume_overlap_bonus(text, cfg["resume_tokens"])
    score += _liveness_and_company_bonus(job, cfg)
    score += _salary_fit_bonus(job, cfg)
    if "outsource_suspected" in flags:
        score -= 15
    if "inactive_hr" in flags:
        score -= 10
    return max(0, min(100, score)), must_hits, bonus_hits


def _resume_overlap_bonus(text: str, resume_tokens: frozenset[str]) -> int:
    if not resume_tokens:
        return 0
    hits = len(_extract_tokens(text) & resume_tokens)
    return min(hits * 2, 8)


def _liveness_and_company_bonus(job: dict, cfg: dict) -> int:
    bonus = 0
    act = _activity_score(job)
    if act >= 5:
        bonus += 6
    elif act >= 3:
        bonus += 4
    elif act >= 2:
        bonus += 2
    if job.get("brandStageName") in cfg["preferred_stages"]:
        bonus += 2
    if job.get("brandScaleName") in cfg["preferred_scales"]:
        bonus += 2
    if (
        cfg["require_welfare"]
        and _check_welfare_filter(job, cfg["require_welfare"])
        and (job.get("welfareList") or job.get("jobDescription"))
    ):
        bonus += 4
    return bonus


def _salary_fit_bonus(job: dict, cfg: dict) -> int:
    min_k, max_k, _ = parse_salary_range(job.get("salaryDesc") or "")
    target_min = cfg["min_salary_k"]
    target_max = cfg["max_salary_k"]
    if not max_k or not target_min:
        return 0
    if target_max and min_k > target_max:
        return 1
    if min_k >= target_min:
        return 5
    if max_k >= target_min:
        return 3
    return 0


def _select_top(scored, top_n):
    if top_n < len(scored) // 2:
        return heapq.nlargest(top_n, scored, key=_RANK_KEY)
    scored.sort(key=_RANK_KEY, reverse=True)
    return scored[:top_n]


def score_jobs(db, profile: dict, resume_text: str, top_n: int):
    """Filter, risk-tag, score, and shortlist top jobs without overwriting protected statuses."""
    cfg = _prepare_config(profile or {}, resume_text or "")
    db.refresh()
    total = 0
    filtered = {"company": 0, "keyword": 0, "salary": 0, "activity": 0, "welfare": 0}
    risk_updates: dict[str, list[str]] = {}
    scored = []

    for job in db.iter_jobs():
        if job.get("status") not in SCORABLE_STATUSES:
            continue
        total += 1
        flags = detect_risk_flags(job, cfg["filter_raw"])
        risk_updates[job["encryptJobId"]] = flags
        reason = _hard_filter_reason(job, cfg)
        if reason is not None:
            filtered[reason] += 1
            continue
        score, must_hits, bonus_hits = _score_single_job(job, cfg, flags)
        scored.append((score, -total, job, must_hits, bonus_hits, flags))

    winners = _select_top(scored, top_n)
    top = [
        {
            **job,
            "_score": score,
            "_must_hits": must_hits,
            "_bonus_hits": bonus_hits,
            "_risk_flags": flags,
        }
        for score, _, job, must_hits, bonus_hits, flags in winners
    ]
    shortlist_map = {
        row["encryptJobId"]: (row["_score"], row["_risk_flags"]) for row in top
    }
    db.apply_scoring(shortlist_map, risk_updates=risk_updates)
    return top, total, filtered, len(scored)
