import heapq
import re
from functools import lru_cache
from operator import itemgetter

_AGE_RE = re.compile(r"\s*(\d{1,3})\s*岁?\s*")
_NUM_RE = re.compile(r"\d+")
_SCORABLE_STATUSES = frozenset(("new", "viewed", "shortlisted"))
_RANK_KEY = itemgetter(0, 1)


@lru_cache(maxsize=2048)
def _parse_age(text: str) -> int | None:
    match = _AGE_RE.fullmatch(text)
    return int(match.group(1)) if match else None


def _exceeds_age_limit(value, maximum):
    if maximum is None or value is None or value == "":
        return False
    text = value if isinstance(value, str) else str(value)
    age = _parse_age(text)
    return age is not None and age > maximum


@lru_cache(maxsize=2048)
def _parse_max_salary_text(text: str) -> int:
    if "面议" in text:
        text = text.replace("面议", "")
    nums = _NUM_RE.findall(text)
    if not nums:
        return 0
    if len(nums) == 1:
        return int(nums[0])
    if len(nums) == 2:
        a, b = int(nums[0]), int(nums[1])
        return a if a >= b else b
    return max(map(int, nums))


def _parse_max_salary(s):
    if not s:
        return 0
    return _parse_max_salary_text(s if isinstance(s, str) else str(s))


@lru_cache(maxsize=512)
def _parse_experience_years(text: str) -> int | None:
    match = _NUM_RE.search(text)
    return int(match.group()) if match else None


def _prepare_scoring(scoring_cfg):
    return (
        tuple((kw, kw.lower()) for kw in scoring_cfg.get("domain_keywords", ())),
        tuple((kw, kw.lower()) for kw in scoring_cfg.get("tech_keywords", ())),
        tuple(kw.lower() for kw in scoring_cfg.get("bonus_keywords", ())),
    )


def _score_candidate(c, terms, sal_max):
    domain_kw, tech_kw, bonus_kw = terms
    full_text = c.get("fullText", "")
    skills = c.get("skills")
    text = f"{full_text} {' '.join(skills)}".lower() if skills else full_text.lower()
    score = 50
    domain_hits = [kw for kw, low in domain_kw if low in text]
    score += min(len(domain_hits) * 8, 24)
    tech_hits = [kw for kw, low in tech_kw if low in text]
    score += min(len(tech_hits) * 6, 24)
    if bonus_kw and any(low in text for low in bonus_kw):
        score += 10
    edu = c.get("education", "")
    if "博士" in edu:
        score += 8
    elif "硕士" in edu:
        score += 4
    score += _salary_score(sal_max)
    score += _experience_and_availability_score(c)
    return min(100, score), domain_hits, tech_hits


def _salary_score(sal_max):
    if 0 < sal_max <= 25:
        return 6
    if 25 < sal_max <= 30:
        return 3
    return -5 if sal_max > 35 else 0


def _experience_and_availability_score(c):
    score = 0
    exp = c.get("experience", "")
    yrs = _parse_experience_years(exp) if isinstance(exp, str) and exp else None
    if yrs is not None:
        if 3 <= yrs <= 7:
            score += 5
        elif yrs < 2:
            score -= 5
    status = c.get("jobStatus", "")
    if "离职" in status:
        score += 4
    elif "月内" in status:
        score += 2
    return score


def _filter_reason(c, max_age, max_salary_k, exclude_status):
    if _exceeds_age_limit(c.get("age"), max_age):
        return "age", 0
    sal_max = _parse_max_salary(c.get("salary", ""))
    if sal_max > max_salary_k and sal_max != 0:
        return "salary", sal_max
    status = c.get("jobStatus", "")
    if exclude_status and status and any(ex in status for ex in exclude_status):
        return "status", sal_max
    return None, sal_max


def _select_top(scored, top_n):
    if top_n < len(scored) // 2:
        return heapq.nlargest(top_n, scored, key=_RANK_KEY)
    scored.sort(key=_RANK_KEY, reverse=True)
    return scored[:top_n]


def score_candidates(db, profile, top_n):
    filter_cfg = profile.get("filter", {})
    terms = _prepare_scoring(profile.get("scoring", {}))
    max_age = filter_cfg.get("max_age")
    max_salary_k = filter_cfg.get("max_salary_k") or 35
    exclude_status = tuple(filter_cfg.get("exclude_status", ("暂不考虑",)))

    db.refresh()
    total = 0
    filtered = {"age": 0, "salary": 0, "status": 0}
    scored = []
    for c in db.iter_candidates():
        if c.get("status") not in _SCORABLE_STATUSES:
            continue
        total += 1
        reason, sal_max = _filter_reason(c, max_age, max_salary_k, exclude_status)
        if reason is not None:
            filtered[reason] += 1
            continue
        score, domain_hits, tech_hits = _score_candidate(c, terms, sal_max)
        scored.append((score, -total, c, domain_hits, tech_hits))

    winners = _select_top(scored, top_n)
    top = [
        {**c, "_score": score, "_domain_hits": d, "_tech_hits": t}
        for score, _, c, d, t in winners
    ]
    db.shortlist({c["expectId"]: c["_score"] for c in top})
    return top, total, filtered, len(scored)
