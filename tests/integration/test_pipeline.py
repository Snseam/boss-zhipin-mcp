import pytest
from fastmcp.exceptions import ToolError

from boss_zhipin_mcp import diagnostics
from tests.support import call, reopen


def test_preserve_decisions_when_viewing_and_rescoring(app):
    app.runtime.actions.resume.get_visible_expect_ids.return_value = ["a", "b", "c"]
    for index, eid in enumerate("abc"):
        app.runtime.actions.resume.view_candidate_by_index.return_value = {
            "ids": {"expectId": eid},
            "share_url": eid,
        }
        call(app.tools["boss_view_by_index"], index=index)
    assert reopen(app).get("c")["status"] == "viewed"
    call(app.tools["boss_filter_and_score"])
    call(app.tools["boss_view_by_expect_id"], expect_id="c")
    db = reopen(app)
    assert [db.get(eid)["status"] for eid in "abc"] == [
        "greeted",
        "rejected",
        "shortlisted",
    ]
    assert db.get("a")["share_url"] == "a"
    assert "_score" not in db.get("c")


@pytest.mark.parametrize("multi", [True, False])
@pytest.mark.parametrize("detail", ["compact", "full"])
def test_search_modes_filters_and_limits(app, multi, detail):
    app.runtime.actions.search.search_candidates.return_value = [
        {
            "expectId": eid,
            "index": i,
            "name": "示例",
            "fullText": "private",
            "lid": "private",
        }
        for i, eid in enumerate(("d", "e"))
    ]
    args = {"city": "杭州", "experience": "3-5年", "detail": detail}
    if multi:
        results = call(
            app.tools["boss_multi_search"],
            keywords=["demo"],
            count_per_keyword=1,
            auto_view=False,
            **args,
        )
    else:
        results = call(
            app.tools["boss_search_candidates"], keyword="demo", count=1, **args
        )
    assert results[0]["unapplied_filters"] == ["city", "experience"]
    assert results[-1]["expectId"] == "d"
    assert ("private" in str(results)) == (detail == "full")
    assert reopen(app).get("d")["fullText"] == "private"
    assert not reopen(app).has("e")


def test_compact_score_and_missing_age(app):
    app.runtime.db.update("c", age="55岁", fullText="private")
    app.runtime.db.bulk_add([{"expectId": "d", "fullText": "private"}])
    compact = call(app.tools["boss_filter_and_score"])
    assert {r["expectId"] for r in compact[1:]} == {"c", "d"}
    assert all("rank" in r and "score" in r for r in compact[1:])
    assert "private" not in str(compact)
    app.runtime.profile = {"filter": {"max_age": 35}}
    full = call(app.tools["boss_filter_and_score"], detail="full")
    assert full[0]["filtered_out"]["age"] == 1
    assert full[1]["expectId"] == "d" and full[1]["fullText"] == "private"


def test_stale_duplicate_and_missing_update_report_conflict(app):
    reopen(app).bulk_add([{"expectId": "d"}])
    app.runtime.actions.search.search_candidates.return_value = [{"expectId": "c"}]
    with pytest.raises(ToolError, match="DATA_CONFLICT"):
        call(app.tools["boss_search_candidates"], keyword="demo")
    with pytest.raises(ToolError, match="DATA_CONFLICT"):
        call(app.tools["boss_update_candidate"], expect_id="d", notes="pending")
    assert "notes" not in reopen(app).get("d")


def test_same_second_score_batch_paginates_without_skips(app):
    app.runtime.db.bulk_add([{"expectId": f"p{i}"} for i in range(7)])
    cursor = call(app.tools["boss_pipeline_status"])["cursor"]
    call(app.tools["boss_filter_and_score"], top_n=8)
    seen = []
    for _ in range(4):
        header, *rows = call(app.tools["boss_query_db"], since=cursor, limit=2)
        seen.extend(row["expectId"] for row in rows)
        cursor = header["next_cursor"]
    assert not header["has_more"] and len(set(seen)) == 8
    assert cursor == call(app.tools["boss_pipeline_status"])["cursor"]


@pytest.mark.parametrize(
    "invalid",
    [
        {"scoring": {"tech_keywords": "ai"}},
        {"filter": {"exclude_status": None}},
        {"scoring": {"domain_keywords": [12]}},
    ],
)
def test_invalid_scoring_settings_do_not_write(app, invalid):
    app.runtime.profile.update(invalid)
    before = app.runtime.db.cursor()
    assert not diagnostics.valid_profile(app.runtime.profile)
    with pytest.raises(ToolError, match="INVALID_ARGUMENT"):
        call(app.tools["boss_filter_and_score"])
    assert reopen(app).cursor() == before


def test_rule_scores_stay_within_manual_score_range(app):
    app.runtime.profile["scoring"] = {
        "domain_keywords": list("abc"),
        "tech_keywords": list("defg"),
        "bonus_keywords": ["AI"],
    }
    app.runtime.db.update("c", fullText="abcdefg ai", education="博士")
    result = call(app.tools["boss_filter_and_score"])
    assert result[1]["score"] == reopen(app).get("c")["score"] == 100


def test_rc_report_explains_cumulative_scope(app):
    app.runtime.db.update("c", salary="20K", name="prior", status="shortlisted")
    app.runtime.db.bulk_add([{"expectId": "d", "name": "current", "salary": "10K"}])
    app.runtime.profile = {"filter": {"max_salary_k": 15}}
    assert call(app.tools["boss_filter_and_score"])[0]["shortlisted"] == 1
    report = call(app.tools["boss_export_report"])
    assert "累计入围" in report.splitlines()[0] and "本轮" in report
    assert "prior" in report and "current" in report
