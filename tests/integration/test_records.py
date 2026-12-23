import json

import pytest
from fastmcp.exceptions import ToolError

from boss_zhipin_mcp.storage import candidates
from tests.support import call, reopen


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"expect_ids": []},
        {"expect_ids": ["a", " "]},
        {"status": " "},
        {"before_date": "tomorrow"},
        {"before_date": "2025-02-29"},
        {"before_date": "20250102"},
        {"status": "new", "before_date": "2025-01-03"},
        {"status": "new", "expect_ids": []},
    ],
)
def test_invalid_cleanup_never_writes(app, args):
    path = app.runtime.root / "candidates_db.json"
    before = path.read_bytes()
    assert call(app.tools["boss_clear_dedup"], **args)["status"] == "error"
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "args",
    [{"expect_ids": ["a", "a"]}, {"status": "greeted"}, {"before_date": "2025-01-02"}],
)
def test_confirm_exact_preview_once(app, args):
    preview = call(app.tools["boss_clear_dedup"], **args)
    assert preview["status"] == "preview" and preview["matched"] == 1
    assert "private" not in str(preview)
    assert reopen(app).stats()["total"] == 3
    confirmed = dict(args, confirmation_token=preview["confirmation_token"])
    result = call(app.tools["boss_clear_dedup"], **confirmed)
    assert result["cleared"] == 1 and result["remaining"] == 2
    assert reopen(app).get("a") is None
    assert call(app.tools["boss_clear_dedup"], **confirmed)["status"] == "error"


def test_no_matches_no_token(app):
    result = call(app.tools["boss_clear_dedup"], expect_ids=["missing"])
    assert result["matched"] == 0 and "confirmation_token" not in result


@pytest.mark.parametrize(
    "change", ["filter", "record", "other_process", "expiry", "restart", "token"]
)
def test_reject_changed_preview(app, change, monkeypatch):
    tool = app.tools["boss_clear_dedup"]
    token = call(tool, status="new")["confirmation_token"]
    args = {"status": "new", "confirmation_token": token}
    if change == "filter":
        args = {"expect_ids": ["c"], "confirmation_token": token}
    elif change == "record":
        app.runtime.db.update("c", notes="changed")
    elif change == "other_process":
        reopen(app).bulk_add([{"expectId": "d"}])
    elif change == "expiry":
        monkeypatch.setattr(candidates, "monotonic", lambda: float("inf"))
    elif change == "restart":
        app.runtime.db = reopen(app)
    else:
        args["confirmation_token"] += "x"
    path = app.runtime.root / "candidates_db.json"
    before = path.read_bytes()
    assert call(tool, **args)["status"] == "error"
    assert path.read_bytes() == before
    assert app.runtime.db.has("c")


def test_write_failure_leaves_previewed_records_intact(app, monkeypatch):
    token = call(app.tools["boss_clear_dedup"], status="new")["confirmation_token"]

    def fail(*args):
        raise OSError("storage unavailable")

    monkeypatch.setattr(candidates.os, "replace", fail)
    result = call(app.tools["boss_clear_dedup"], status="new", confirmation_token=token)
    assert result["status"] == "error"
    assert app.runtime.db.has("c") and reopen(app).has("c")


def test_stale_writer_cannot_restore_deleted_records(app):
    stale = reopen(app)
    token = call(app.tools["boss_clear_dedup"], status="new")["confirmation_token"]
    call(app.tools["boss_clear_dedup"], status="new", confirmation_token=token)
    with pytest.raises(ValueError, match="重载"):
        stale.update("b", notes="stale")
    assert not reopen(app).has("c")
    assert not stale.has("c")


def test_preview_superseded_or_locked(app):
    tool = app.tools["boss_clear_dedup"]
    first = call(tool, status="new")["confirmation_token"]
    second = call(tool, status="new")["confirmation_token"]
    assert call(tool, status="new", confirmation_token=first)["status"] == "error"
    pending = app.runtime.root / "candidates_db.json.tmp"
    pending.write_text("busy")
    assert call(tool, status="new", confirmation_token=second)["status"] == "error"
    assert pending.read_text() == "busy"
    assert reopen(app).has("c") and app.runtime.db.has("c")


def test_default_query_is_bounded_and_private(app):
    app.runtime.db.update(
        "c",
        name="示例",
        share_url="private",
        fullText="private",
        geekId="private",
        custom="private",
    )
    before = (app.runtime.root / "candidates_db.json").read_bytes()
    result = call(app.tools["boss_query_db"])
    assert [row["expectId"] for row in result] == ["a", "b", "c"]
    assert result[-1] == {"expectId": "c", "name": "示例", "status": "new"}
    assert "private" not in str(result)
    assert call(app.tools["boss_query_db"], expect_id="missing", detail="full") == []
    assert call(app.tools["boss_query_db"], expect_id="c", status="rejected") == []
    assert (
        call(app.tools["boss_query_db"], expect_id="a", detail="full")[0]["notes"]
        == "private"
    )
    assert call(app.tools["boss_query_db"], expect_id="c", detail="full") == [
        reopen(app).get("c")
    ]
    assert (
        call(app.tools["boss_query_db"], date_from="2025-01-02", limit=1, offset=1)
        == result[2:]
    )
    assert call(app.tools["boss_query_db"], has_share_url=True, offset=1) == []
    assert (app.runtime.root / "candidates_db.json").read_bytes() == before
    app.runtime.actions.search.search_candidates.assert_not_called()


def test_serialization_failure_discards_uncommitted_state(app):
    cursor = app.runtime.db.cursor()
    with pytest.raises(OSError):
        app.runtime.db.update("c", notes="\ud800")
    assert app.runtime.db.cursor() == cursor
    assert app.runtime.db.get("c") == reopen(app).get("c")
    app.runtime.db.update("c", notes="valid")
    assert reopen(app).get("c")["notes"] == "valid"


def test_read_busy_is_retryable_without_exposing_error(app, monkeypatch):
    def busy():
        raise BlockingIOError("private filename")

    monkeypatch.setattr(app.runtime.db, "refresh", busy)
    with pytest.raises(ToolError) as error:
        call(app.tools["boss_pipeline_status"])
    issue = json.loads(str(error.value))
    assert issue["retryable"] and issue["error_code"] == "READ_BUSY"
    assert not issue["requires_user_action"] and "private" not in issue["message"]
