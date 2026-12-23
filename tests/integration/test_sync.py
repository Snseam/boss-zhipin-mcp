import json
import os
import subprocess
import sys

import pytest

from boss_zhipin_mcp.storage import candidates
from boss_zhipin_mcp.storage.candidates import CandidateDB
from tests.support import ROOT, call, reopen


def test_check_does_not_migrate_legacy_data(app, tmp_path):
    folder = tmp_path / "legacy"
    folder.mkdir()
    old = folder / "seen_candidates.json"
    old.write_text('{"ids": ["old"]}')
    result = subprocess.run(
        [sys.executable, "-IB", "-X", "utf8", str(ROOT / "server.py"), "--check"],
        env={
            **os.environ,
            "BOSS_DATA_DIR": str(folder),
            "BOSS_CDP_URL": "https://example.invalid",
        },
        capture_output=True,
        encoding="utf-8",
        check=True,
        timeout=30,
    )
    assert not result.stdout
    assert json.loads(result.stderr.splitlines()[-1])["status"] == "ok"
    assert old.exists() and not (folder / "candidates_db.json").exists()
    migrated = CandidateDB(str(folder / "candidates_db.json"), str(old))
    assert migrated.get("old")["status"] == "legacy"
    assert (folder / "seen_candidates.json.bak").exists()


def test_same_second_changes_survive_restart(app, monkeypatch):
    from datetime import datetime

    class FixedTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 1, 1, tzinfo=tz)

    monkeypatch.setattr(candidates, "datetime", FixedTime)
    initial = call(app.tools["boss_pipeline_status"])["cursor"]
    app.runtime.db.bulk_add([{"expectId": "first"}, {"expectId": "second"}])
    app.runtime.db.update("first", notes="sensitive")
    app.runtime.db.update("b", notes="another")
    app.runtime.db = reopen(app)
    page = call(app.tools["boss_query_db"], since=initial, limit=2)
    assert page[0]["has_more"] and page[0]["count"] == 2
    assert [(row["expectId"], row["change"]) for row in page[1:]] == [
        ("first", "added"),
        ("second", "added"),
    ]
    assert "sensitive" not in str(page)
    app.runtime.db.update("second", status="greeted")
    remaining = call(app.tools["boss_query_db"], since=page[0]["next_cursor"], limit=2)
    assert remaining[0]["has_more"]
    assert [(r["expectId"], r["change"]) for r in remaining[1:]] == [("b", "updated")]
    last = call(app.tools["boss_query_db"], since=remaining[0]["next_cursor"], limit=2)
    assert not last[0]["has_more"]
    assert [(r["expectId"], r["change"]) for r in last[1:]] == [("second", "updated")]
    cursor = last[0]["next_cursor"]
    assert call(app.tools["boss_query_db"], since=cursor) == [
        {"_delta": True, "count": 0, "has_more": False, "next_cursor": cursor}
    ]


def test_read_only_legacy_json_baseline(app, tmp_path):
    path = tmp_path / "original.json"
    path.write_text(
        json.dumps(
            {"version": 2, "candidates": {"x": {"expectId": "x", "status": "new"}}}
        )
    )
    before = path.read_bytes()
    app.runtime.db = CandidateDB(str(path))
    baseline = call(app.tools["boss_pipeline_status"])["cursor"]
    assert call(app.tools["boss_query_db"], since=baseline)[0]["count"] == 0
    assert path.read_bytes() == before
    app.runtime.db = CandidateDB(str(path))
    app.runtime.db.update("x", status="viewed")
    app.runtime.db = CandidateDB(str(path))
    assert call(app.tools["boss_query_db"], since=baseline)[1]["change"] == "updated"
    assert "sync" not in call(app.tools["boss_query_db"], detail="full")[0]


def test_delete_invalidates_other_process_without_tombstone(app):
    marker = "erase-this-synthetic-id"
    app.runtime.db.bulk_add([{"expectId": marker, "fullText": "erase-this-content"}])
    cursor = call(app.tools["boss_pipeline_status"])["cursor"]
    other = reopen(app)
    args = {"expect_ids": [marker], "status": None, "before_date": None}
    token = other.cleanup(**args, confirmation_token=None)["confirmation_token"]
    other.cleanup(**args, confirmation_token=token)
    assert "erase-this" not in (app.runtime.root / "candidates_db.json").read_text()
    result = call(app.tools["boss_query_db"], since=cursor)
    assert len(result) == 1 and result[0]["error_code"] == "CURSOR_EXPIRED"
    assert result[0]["resync_required"] and not result[0]["retryable"]
    assert not call(app.tools["boss_query_db"], expect_id=marker)
    assert call(app.tools["boss_pipeline_status"])["cursor"] != cursor
    app.runtime.db = reopen(app)
    assert call(app.tools["boss_query_db"], since=cursor)[0]["resync_required"]


def test_failed_save_and_noop_do_not_advance_cursor(app, monkeypatch):
    call(app.tools["boss_filter_and_score"])
    cursor = call(app.tools["boss_pipeline_status"])["cursor"]
    call(app.tools["boss_filter_and_score"])
    app.runtime.db.update("a", notes="private")
    assert call(app.tools["boss_pipeline_status"])["cursor"] == cursor

    def fail(*args):
        raise OSError("fake failure")

    monkeypatch.setattr(candidates.os, "replace", fail)
    with pytest.raises(OSError):
        app.runtime.db.update("c", score=1)
    assert app.runtime.db.cursor() == reopen(app).cursor() == cursor


@pytest.mark.parametrize("damage", [{"epoch": "bad"}, {"changes": {}}])
def test_invalid_sync_header_rejected_on_load(app, damage):
    path = app.runtime.root / "candidates_db.json"
    data = json.loads(path.read_bytes())
    data["sync"].update(damage)
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(OSError):
        reopen(app)


@pytest.mark.parametrize("since", ["", "bad", "a:99", "fake:0", "x:-1"])
def test_invalid_cursor_fails_closed(app, since):
    result = call(app.tools["boss_query_db"], since=since)
    assert len(result) == 1 and result[0]["error_code"] == "CURSOR_EXPIRED"
    assert "expectId" not in result[0]


def test_foreign_change_reloaded_on_read(app):
    cursor = call(app.tools["boss_pipeline_status"])["cursor"]
    reopen(app).update("c", notes="only-other-window")
    result = call(app.tools["boss_query_db"], since=cursor)
    assert result[0]["count"] == 1 and result[1]["expectId"] == "c"
    assert "only-other-window" not in str(result)
    preview = call(app.tools["boss_clear_dedup"], status="new")
    reopen(app).update("c", notes="another-edit")
    stale = call(
        app.tools["boss_clear_dedup"],
        status="new",
        confirmation_token=preview["confirmation_token"],
    )
    assert stale["error_code"] == "DATA_CONFLICT" and stale["cleared"] == 0


@pytest.mark.parametrize("page_size", [1, 2, 4])
def test_added_classification_survives_checkpoint_and_restart(app, tmp_path, page_size):

    def checkpoint(*args):
        process = subprocess.run(
            [sys.executable, "-IB", str(ROOT / "checkpoint.py"), "codex", *args],
            capture_output=True,
            check=True,
            timeout=10,
        )
        return json.loads(process.stdout)["cursor"]

    baseline = app.runtime.db.cursor()
    checkpoint("--save", baseline)
    ids = [f"new-{index}" for index in range(5)]
    app.runtime.db.bulk_add([{"expectId": eid} for eid in ids])
    for eid in reversed(ids):
        app.runtime.db.update(eid, notes="not a checkpoint")
    app.runtime.db.update("a", notes="changed")
    seen = []
    for _ in range(7):
        app.runtime.db = reopen(app)
        previous = checkpoint()
        header, *rows = call(
            app.tools["boss_query_db"], since=previous, limit=page_size
        )
        next_cursor = header["next_cursor"]
        assert checkpoint("--save", next_cursor, "--previous", previous) == next_cursor
        seen.extend((row["expectId"], row["change"]) for row in rows)
        if not header["has_more"]:
            break
        assert len(next_cursor.split(":")) == 4
    assert seen == [(eid, "added") for eid in ids] + [("a", "updated")]
    assert next_cursor == app.runtime.db.cursor()


def test_changes_during_paging_are_not_skipped(app):
    initial = app.runtime.db.cursor()
    app.runtime.db.update("a", notes="first")
    app.runtime.db.update("b", notes="pending")
    page = call(app.tools["boss_query_db"], since=initial, limit=1)
    assert page[1]["expectId"] == "a"
    app.runtime.db.update("b", notes="latest")
    app.runtime.db.bulk_add([{"expectId": "after"}])
    pending = call(app.tools["boss_query_db"], since=page[0]["next_cursor"])
    assert pending[0]["has_more"] and pending[0]["count"] == 0
    header, *rows = call(app.tools["boss_query_db"], since=pending[0]["next_cursor"])
    assert [(r["expectId"], r["change"]) for r in rows] == [
        ("b", "updated"),
        ("after", "added"),
    ]
    assert not header["has_more"]


@pytest.mark.parametrize(
    "suffix", ["2:3:4", "1:0:9000", "1:0", "2:0:2", "01", "1:0:2:4"]
)
def test_rejects_invalid_page_boundaries(app, suffix):
    epoch = app.runtime.db.cursor().split(":")[0]
    result = call(app.tools["boss_query_db"], since=f"{epoch}:{suffix}")
    assert result[0]["error_code"] == "CURSOR_EXPIRED"


def test_legacy_corruption_never_creates_empty_database(app, tmp_path):
    path = tmp_path / "broken-legacy"
    path.mkdir()
    old = path / "seen_candidates.json"
    old.write_text('{"ids":"not-a-list"}', encoding="utf-8")
    with pytest.raises(OSError):
        CandidateDB(str(path / "candidates_db.json"), str(old))
    assert list(path.iterdir()) == [old]


def test_rc_new_store_cannot_reuse_old_epoch(app, tmp_path):
    old = app.runtime.db.cursor()
    path = app.runtime.root / "candidates_db.json"
    path.rename(tmp_path / "original.json")
    start = reopen(app).cursor()
    assert not path.exists()
    writer = reopen(app)
    writer.bulk_add([{"expectId": str(i)} for i in range(8)])
    app.runtime.db = reopen(app)
    result = call(app.tools["boss_query_db"], since=old)
    assert result[0]["error_code"] == "CURSOR_EXPIRED"
    page = call(app.tools["boss_query_db"], since=start, limit=3)
    assert page[0]["has_more"] and all(r["change"] == "added" for r in page[1:])
    assert page[0]["next_cursor"].split(":")[0] != start.split(":")[0]
    assert len(call(app.tools["boss_query_db"], since=page[0]["next_cursor"])) == 6
    args = {"expect_ids": ["2"]}
    token = call(app.tools["boss_clear_dedup"], **args)["confirmation_token"]
    call(app.tools["boss_clear_dedup"], **args, confirmation_token=token)
    assert call(app.tools["boss_query_db"], since=start)[0]["resync_required"]
