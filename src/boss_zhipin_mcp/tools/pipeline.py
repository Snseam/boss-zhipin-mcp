from ..errors import guarded
from ..runtime import ToolGroup
from ..services import report, scoring
from .local_reads import Detail, PositiveCount, compact


class PipelineTools(ToolGroup):
    @guarded
    async def boss_evaluate_candidate(
        self,
        resume: dict,
        job_requirements: str = "",
    ) -> dict:
        """用固定关键词进行简易评估。

        不调用模型，当前规则不使用 JD。评分仅供人工复核参考。
        建议直接在 Claude 对话中评估候选人，然后用 boss_update_candidate 回写评分。

        Args:
            resume: 候选人简历数据
            job_requirements: 岗位要求文本（当前规则不使用）

        Returns:
            评估结果：score (0-100), strengths, weaknesses, recommendation, summary
        """
        return self.runtime.evaluator.evaluate(resume, job_requirements)

    @guarded
    async def boss_filter_and_score(
        self,
        top_n: PositiveCount = 20,
        *,
        detail: Detail = "compact",
    ) -> list[dict]:
        """按本地规则评分并写库，不是只读查询。仅处理 new、viewed、shortlisted。

        Top N 标记为 shortlisted。返回统计、排名和摘要，detail=full 含命中词和正文片段。
        """
        self.runtime.require_profile()
        db = self.runtime.db
        top, total, filtered, count = await db.run(
            scoring.score_candidates, db, self.runtime.profile, top_n
        )
        # Build result
        results = []
        for i, c in enumerate(top):
            if detail == "compact":
                results.append(
                    {
                        "rank": i + 1,
                        **compact(c),
                        "status": "shortlisted",
                        "score": c["_score"],
                    }
                )
                continue
            results.append(
                {
                    "rank": i + 1,
                    "expectId": c.get("expectId", ""),
                    "name": c.get("name", ""),
                    "age": c.get("age", ""),
                    "experience": c.get("experience", ""),
                    "education": c.get("education", ""),
                    "salary": c.get("salary", ""),
                    "company": c.get("company", ""),
                    "title": c.get("title", ""),
                    "school": c.get("school", ""),
                    "jobStatus": c.get("jobStatus", ""),
                    "score": c["_score"],
                    "domain_hits": c["_domain_hits"],
                    "tech_hits": c["_tech_hits"],
                    "share_url": c.get("share_url", ""),
                    "fullText": c.get("fullText", "")[:300],
                }
            )

        return [
            {
                "_stats": True,
                "total_candidates": total,
                "filtered_out": filtered,
                "passed_filter": count,
                "shortlisted": len(top),
            }
        ] + results

    @guarded
    async def boss_export_report(
        self,
        top_n: PositiveCount = 10,
        include_detail: bool = True,
    ) -> str:
        """导出本地累计入围名单（Markdown），不是本轮评分结果。

        按评分汇总当前仍为 shortlisted 的记录，含人工和历史入围，不按岗位隔离。
        用 top_n 限制人数，include_detail 控制是否附详情。仅需本轮名单时直接读取当次
        boss_filter_and_score 的结果，不要为生成报告重新评分。
        """
        self.runtime.require_profile()
        db = self.runtime.db
        return await db.run(
            report.render_report,
            db,
            self.runtime.profile.get("job", {}),
            top_n,
            include_detail,
        )
