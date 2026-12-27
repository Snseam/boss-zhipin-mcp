"""Local write and reporting MCP tools for BOSS Zhipin job seekers."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from ..errors import guarded, problem, storage_failure
from ..seeker_runtime import SeekerToolGroup
from ..services import chat_triage, seeker_report, seeker_scoring
from ..storage import jobs as job_db_mod
from .seeker_reads import Detail, PositiveCount, compact_job

JobStatusInput = Literal[
    "",
    "new",
    "inspected",
    "shortlisted",
    "greeted",
    "replied",
    "interviewing",
    "offer",
    "rejected",
    "ignored",
    "expired",
]


class SeekerJobTools(SeekerToolGroup):
    @guarded
    async def boss_seeker_filter_and_score(
        self,
        top_n: PositiveCount = 20,
        *,
        detail: Detail = "compact",
    ) -> list[dict]:
        """按求职偏好与本地简历执行硬筛排雷和打分并写库，仅处理 new/inspected/shortlisted。

        Top N 标记为 shortlisted 并保存风险标记，不会覆盖已沟通、已回复、面试中或已忽略岗位。
        """
        self.runtime.require_profile()
        db = self.runtime.db
        top, total, filtered, passed = await db.run(
            seeker_scoring.score_jobs,
            db,
            self.runtime.profile,
            self.runtime.resume_text or "",
            top_n,
        )
        rows = []
        for idx, job in enumerate(top, start=1):
            if detail == "compact":
                rows.append(
                    {
                        "rank": idx,
                        **compact_job(job),
                        "status": "shortlisted",
                        "match_score": job["_score"],
                        "risk_flags": job["_risk_flags"],
                    }
                )
                continue
            rows.append(
                {
                    "rank": idx,
                    **compact_job(job),
                    "status": "shortlisted",
                    "match_score": job["_score"],
                    "risk_flags": job["_risk_flags"],
                    "must_hits": job["_must_hits"],
                    "bonus_hits": job["_bonus_hits"],
                    "welfareList": job.get("welfareList", []),
                    "jobUrl": job.get("jobUrl", ""),
                    "jobDescription": (job.get("jobDescription") or "")[:400],
                }
            )
        return [
            {
                "_stats": True,
                "total_scorable": total,
                "filtered_out": filtered,
                "passed_filter": passed,
                "shortlisted": len(top),
            }
        ] + rows

    @guarded
    async def boss_seeker_export_report(
        self,
        top_n: PositiveCount = 20,
        include_detail: bool = True,
        *,
        format: Literal["markdown", "html"] = "markdown",
    ) -> str:
        """导出本地累计 shortlisted 拟投递清单（Markdown 或单文件离线交互式 HTML 看板）。"""
        self.runtime.require_profile()
        db = self.runtime.db
        target = (self.runtime.profile or {}).get("target") or {}
        if format == "html":
            return await db.run(seeker_report.render_seeker_html, db, target, top_n)
        return await db.run(
            seeker_report.render_seeker_markdown, db, target, top_n, include_detail
        )

    @guarded
    async def boss_seeker_draft_greeting(
        self,
        encrypt_job_id: str,
        message: str = "",
    ) -> dict:
        """为指定岗位生成或保存本地招呼语草稿（尚未发送，不打开浏览器）。"""
        if not encrypt_job_id or encrypt_job_id.strip() != encrypt_job_id:
            return problem(
                "INVALID_ARGUMENT", "请提供非空且无首尾空格的 encrypt_job_id。"
            )
        db = self.runtime.db
        job = await db.run(db.get, encrypt_job_id)
        if not job:
            return problem("NOT_FOUND", "未找到对应岗位，请核对 encrypt_job_id。")
        draft = message.strip() or chat_triage.build_greeting_draft(
            job, self.runtime.resume_text or ""
        )
        await db.run(db.update, encrypt_job_id, draft_greeting=draft)
        return {
            "status": "draft_saved",
            "sent": False,
            "encrypt_job_id": encrypt_job_id,
            "jobName": job.get("jobName", ""),
            "brandName": job.get("brandName", ""),
            "draft_greeting": draft,
            "message": "招呼语草稿已保存（尚未发送）。请人工确认文案后再决定是否联系。",
        }

    @guarded
    async def boss_seeker_update_job(
        self,
        encrypt_job_id: str,
        *,
        status: JobStatusInput = "",
        match_score: Annotated[int, Field(ge=0, le=100, strict=True)] | None = None,
        notes: str = "",
        draft_greeting: str = "",
    ) -> dict:
        """更新本地岗位状态、匹配分、备注或招呼语草稿。"""
        fields = {}
        if status:
            fields["status"] = status
        if match_score is not None:
            fields["match_score"] = match_score
        if notes:
            fields["notes"] = notes
        if draft_greeting:
            fields["draft_greeting"] = draft_greeting
        if not fields:
            return problem(
                "INVALID_ARGUMENT", "没有更新内容，请指定状态、评分、备注或草稿。"
            )
        db = self.runtime.db
        if await db.run(db.update, encrypt_job_id, **fields):
            return {
                "status": "success",
                "encrypt_job_id": encrypt_job_id,
                "updated": fields,
            }
        return problem("NOT_FOUND", "未找到对应岗位，请核对 encrypt_job_id。")

    @guarded
    async def boss_seeker_clear_jobs(
        self,
        encrypt_job_ids: list[str] | None = None,
        status: str | None = None,
        before_date: str | None = None,
        confirmation_token: str | None = None,
    ) -> dict:
        """按单条件永久删除本地岗位记录（两阶段预览 + 5 分钟单次 confirmation_token 确认）。"""
        try:
            db = self.runtime.db
            return await db.run(
                db.cleanup,
                encrypt_job_ids=encrypt_job_ids,
                status=status,
                before_date=before_date,
                confirmation_token=confirmation_token,
            )
        except job_db_mod.DatabaseChanged as exc:
            return problem("DATA_CONFLICT", str(exc), cleared=0)
        except job_db_mod.InvalidPreview as exc:
            return problem("PREVIEW_INVALID", str(exc), cleared=0)
        except ValueError as exc:
            return problem("INVALID_ARGUMENT", str(exc), cleared=0)
        except OSError as exc:
            result = storage_failure(exc)
            if result["status"] != "unknown":
                result["cleared"] = 0
            return result

    @guarded
    async def boss_seeker_reload(self) -> dict:
        """重载求职端模块、偏好配置、简历文本和本地岗位库。"""
        if self.runtime.page_lock.locked():
            return problem(
                "BROWSER_UNAVAILABLE", "已有求职浏览器操作进行中，请等待后再重载。"
            )
        async with self.runtime.page_lock:
            self.runtime.reload()
            return {
                "status": "success",
                "message": "已重载求职端配置、简历与本地岗位库。",
            }
