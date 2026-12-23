import re


def _exceeds_age_limit(value, maximum):
    if maximum is None:
        return False
    match = re.fullmatch(r"\s*(\d{1,3})\s*岁?\s*", str(value))
    return bool(match and int(match.group(1)) > maximum)


def _parse_max_salary(s):
    nums = re.findall(r"(\d+)", str(s).replace("面议", ""))
    return max(int(x) for x in nums) if nums else 0


def _score_candidate(c, scoring_cfg):
    domain_kw = scoring_cfg.get("domain_keywords", [])
    tech_kw = scoring_cfg.get("tech_keywords", [])
    bonus_kw = scoring_cfg.get("bonus_keywords", [])
    text = (c.get("fullText", "") + " " + " ".join(c.get("skills", []))).lower()
    score = 50
    domain_hits = [kw for kw in domain_kw if kw.lower() in text]
    score += min(len(domain_hits) * 8, 24)
    tech_hits = [kw for kw in tech_kw if kw.lower() in text]
    score += min(len(tech_hits) * 6, 24)
    bonus_hits = [kw for kw in bonus_kw if kw.lower() in text]
    if bonus_hits:
        score += 10
    edu = c.get("education", "")
    if "博士" in edu:
        score += 8
    elif "硕士" in edu:
        score += 4
    score += _salary_score(c.get("salary", ""))
    score += _experience_and_availability_score(c)
    return min(100, score), domain_hits, tech_hits


def _salary_score(salary):
    sal_max = _parse_max_salary(salary)
    if 0 < sal_max <= 25:
        return 6
    if 25 < sal_max <= 30:
        return 3
    return -5 if sal_max > 35 else 0


def _experience_and_availability_score(c):
    score = 0
    exp_m = re.search(r"(\d+)", c.get("experience", ""))
    if exp_m:
        yrs = int(exp_m.group(1))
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


def score_candidates(db, profile, top_n):
    filter_cfg = profile.get("filter", {})
    scoring_cfg = profile.get("scoring", {})
    max_age = filter_cfg.get("max_age")
    max_salary_k = filter_cfg.get("max_salary_k") or 35
    exclude_status = filter_cfg.get("exclude_status", ["暂不考虑"])
    # Get all candidates with data
    db.refresh()
    all_candidates = db.query(limit=None)
    all_candidates = [
        dict(c)
        for c in all_candidates
        if c.get("status") in ("new", "viewed", "shortlisted")
    ]

    # Hard filter
    passed = []
    filtered = {"age": 0, "salary": 0, "status": 0}
    for c in all_candidates:
        if _exceeds_age_limit(c.get("age"), max_age):
            filtered["age"] += 1
            continue
        sal_max = _parse_max_salary(c.get("salary", ""))
        if sal_max > max_salary_k and sal_max != 0:
            filtered["salary"] += 1
            continue
        if any(ex in c.get("jobStatus", "") for ex in exclude_status):
            filtered["status"] += 1
            continue
        passed.append(c)

    # Score and sort
    for c in passed:
        s, d, t = _score_candidate(c, scoring_cfg)
        c["_score"] = s
        c["_domain_hits"] = d
        c["_tech_hits"] = t
    passed.sort(key=lambda x: x["_score"], reverse=True)

    # Update top N in database
    top = passed[:top_n]
    db.shortlist({c["expectId"]: c["_score"] for c in top})

    return top, len(all_candidates), filtered, len(passed)
