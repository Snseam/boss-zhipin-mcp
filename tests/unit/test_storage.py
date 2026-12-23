import pytest

from boss_zhipin_mcp.services.report import render_report
from boss_zhipin_mcp.services.scoring import score_candidates
from boss_zhipin_mcp.storage.candidates import CandidateDB, DatabaseChanged


def test_reading_empty_store_does_not_create_data_dir(tmp_path):
    root = tmp_path / "new" / "records"
    path = root / "candidates_db.json"
    store = CandidateDB(str(path))
    before = store.cursor()
    assert not root.exists()
    rows = [{"expectId": "A"}, {"expectId": "A"}, {"expectId": "B"}]
    assert store.add_candidates(rows, "test") == [rows[0], rows[2]]
    changed, _, more = CandidateDB(str(path)).changes_since(before, 5)
    assert [row["expectId"] for _, row in changed] == ["A", "B"]
    assert not more


def test_storage_owns_view_status_and_conflict_detection(tmp_path):
    path = str(tmp_path / "db.json")
    db = CandidateDB(path)
    db.bulk_add([{"expectId": "a"}, {"expectId": "b"}])
    stale = CandidateDB(path)
    db.update("a", status="greeted")
    db.record_view("a", "link")
    db.record_view("b", "")
    assert db.get("a")["status"] == "greeted"
    assert db.get("b")["status"] == "viewed"
    with pytest.raises(DatabaseChanged):
        stale.record_view("a", "another-link")
    assert CandidateDB(path).get("a")["share_url"] == "link"


def test_scoring_and_report_do_not_require_mcp_or_a_browser(tmp_path):
    db = CandidateDB(str(tmp_path / "db.json"))
    db.bulk_add([{"expectId": "A", "name": "Sample", "fullText": "python"}])
    profile = {"scoring": {"tech_keywords": ["Python"]}}
    top, total, _, passed = score_candidates(db, profile, 1)
    assert total == passed == 1 and top[0]["expectId"] == "A"
    cursor = db.cursor()
    assert "Sample" in render_report(db, {}, 1, False)
    assert db.cursor() == cursor
