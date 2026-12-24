from typing import Annotated, Literal

from pydantic import Field

from ..errors import guarded, problem, storage_failure
from ..runtime import ToolGroup
from ..storage import candidates as candidate_db_mod


class CandidateTools(ToolGroup):
    @guarded
    async def boss_clear_dedup(
        self,
        expect_ids: list[str] | None = None,
        status: str | None = None,
        before_date: str | None = None,
        confirmation_token: str | None = None,
    ) -> dict:
        """按条件永久删除完整候选人记录（包括备注、评分和链接），不支持无条件清空。

        仅提供一个条件：非空 expect_ids、精确 status 或首次发现日期早于 before_date
        （YYYY-MM-DD，不含当天）。首次不传 confirmation_token，只预览 matched 数量。
        先向用户说明范围、数量和不可恢复性，停止等待明确同意。不得自动确认。
        确认后 5 分钟内在同一服务提交相同条件及最新预览的单次 confirmation_token。
        """
        try:
            db = self.runtime.db
            return await db.run(
                db.cleanup,
                expect_ids=expect_ids,
                status=status,
                before_date=before_date,
                confirmation_token=confirmation_token,
            )
        except candidate_db_mod.DatabaseChanged as exc:
            return problem("DATA_CONFLICT", str(exc), cleared=0)
        except candidate_db_mod.InvalidPreview as exc:
            return problem("PREVIEW_INVALID", str(exc), cleared=0)
        except ValueError as exc:
            return problem("INVALID_ARGUMENT", str(exc), cleared=0)
        except OSError as exc:
            result = storage_failure(exc)
            if result["status"] != "unknown":
                result["cleared"] = 0
            return result

    @guarded
    async def boss_update_candidate(
        self,
        expect_id: str,
        *,
        status: Literal["", "new", "viewed", "shortlisted", "greeted", "rejected"] = "",
        score: Annotated[int, Field(ge=0, le=100, strict=True)] | None = None,
        notes: str = "",
        share_url: str = "",
    ) -> dict:
        """更新候选人状态、评分或备注。

        Claude 在对话中评估候选人后，调用此工具将评分结果写回数据库。

        Args:
            expect_id: 候选人 expectId
            status: 新状态（new/viewed/shortlisted/greeted/rejected）
            score: 匹配度评分（0-100）
            notes: 备注信息
            share_url: 分享链接

        Returns:
            更新结果
        """
        fields = {}
        if status:
            fields["status"] = status
        if score is not None:
            fields["score"] = score
        if notes:
            fields["notes"] = notes
        if share_url:
            fields["share_url"] = share_url

        if not fields:
            return problem(
                "INVALID_ARGUMENT", "没有更新内容，请指定状态、评分、备注或链接。"
            )

        db = self.runtime.db
        if await db.run(db.update, expect_id, **fields):
            return {"status": "success", "expect_id": expect_id, "updated": fields}
        return problem("NOT_FOUND", "未找到候选人，请核对 expect_id。")
