"""Candidate evaluation — keyword-based scoring."""

_POSITIVE_KEYWORDS = (
    "产品经理",
    "ai",
    "大模型",
    "saas",
    "b端",
    "需求分析",
    "prd",
    "数据分析",
)
_NEGATIVE_KEYWORDS = ("应届", "实习", "兼职")
_SECTION_FIELDS = (("education", "教育", "; "), ("skills", "技能", ", "))
_EXPERIENCE_FIELDS = (("work_history", "工作经历"), ("project_experience", "项目经验"))


class CandidateEvaluator:
    """Evaluates candidates against job requirements using keyword matching.

    For full AI evaluation, use Claude directly in the conversation
    and write scores back via boss_update_candidate.
    """

    def evaluate(self, resume: dict, job_requirements: str = "") -> dict:
        """Evaluate a candidate's resume against job requirements.

        Returns:
            {score: 0-100, strengths: [], weaknesses: [], recommendation: str, summary: str}
        """
        resume_text = self._format_resume(resume).lower()
        score = 50
        strengths = []
        weaknesses = []

        for kw in _POSITIVE_KEYWORDS:
            if kw in resume_text:
                score += 5
                strengths.append(f"包含关键词: {kw}")

        for kw in _NEGATIVE_KEYWORDS:
            if kw in resume_text:
                score -= 10
                weaknesses.append(f"包含风险词: {kw}")

        score = max(0, min(100, score))
        recommendation = "yes" if score >= 70 else "maybe" if score >= 50 else "no"

        return {
            "score": score,
            "strengths": strengths or ["需要人工评估"],
            "weaknesses": weaknesses or ["无明显风险"],
            "recommendation": recommendation,
            "summary": f"关键词匹配分数 {score}/100（简易评估，建议在对话中让 Claude 详细评估）",
        }

    def _format_resume(self, resume: dict) -> str:
        """Format resume dict into readable text."""
        parts = []
        if resume.get("name"):
            parts.append(f"姓名：{resume['name']}")
        for key, label, separator in _SECTION_FIELDS:
            value = resume.get(key)
            if value:
                text = (
                    separator.join(map(str, value))
                    if isinstance(value, list)
                    else str(value)
                )
                parts.append(f"{label}：{text}")
        self._append_experience(parts, resume)
        if resume.get("self_description"):
            parts.append(f"自我描述：{resume['self_description']}")
        if resume.get("full_text") and not resume.get("work_history"):
            parts.append(f"简历全文：{resume['full_text'][:2000]}")
        return "\n".join(parts)

    @staticmethod
    def _append_experience(parts, resume):
        for key, label in _EXPERIENCE_FIELDS:
            value = resume.get(key)
            if value:
                parts.append(f"{label}：")
                if isinstance(value, list):
                    for item in value:
                        parts.append(f"  - {item}")
                else:
                    parts.append(f"  - {value}")
