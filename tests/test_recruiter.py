import asyncio
import importlib
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastmcp import Client
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def app(tmp_path, monkeypatch):
    modules = (
        "server",
        "browser",
        "scraper",
        "config",
        "candidate_db",
        "evaluator",
        "tool_errors",
        "local_reads",
        "diagnostics",
    )
    for name in modules:
        shutil.copy(ROOT / f"{name}.py", tmp_path)
        monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.syspath_prepend(str(tmp_path))
    try:
        server = importlib.import_module("server")
        assert Path(server.CANDIDATE_DB_FILE).parent == tmp_path
        server._db.bulk_add(
            [{"expectId": eid, "age": "28岁"} for eid in ("a", "b", "c")]
        )
        server._db.update(
            "a", first_seen="2025-01-01", status="greeted", notes="private"
        )
        server._db.update("b", first_seen="2025-01-02", status="rejected")
        server._db.update("c", first_seen="2025-01-03")
        server._browser = SimpleNamespace(
            is_alive=True,
            check_and_screenshot_verification=AsyncMock(return_value=None),
        )
        server._scraper = AsyncMock()
        yield server
    finally:
        for name in modules:
            sys.modules.pop(name, None)


def call(tool, **kwargs):
    return asyncio.run(getattr(tool, "fn", tool)(**kwargs))


def reopen(app):
    return app.CandidateDB(app.CANDIDATE_DB_FILE)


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
    path = Path(app.CANDIDATE_DB_FILE)
    before = path.read_bytes()
    assert call(app.boss_clear_dedup, **args)["status"] == "error"
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "args",
    [{"expect_ids": ["a", "a"]}, {"status": "greeted"}, {"before_date": "2025-01-02"}],
)
def test_confirm_exact_preview_once(app, args):
    preview = call(app.boss_clear_dedup, **args)
    assert preview["status"] == "preview" and preview["matched"] == 1
    assert "private" not in str(preview)
    assert reopen(app).stats()["total"] == 3
    confirmed = dict(args, confirmation_token=preview["confirmation_token"])
    result = call(app.boss_clear_dedup, **confirmed)
    assert result["cleared"] == 1 and result["remaining"] == 2
    assert reopen(app).get("a") is None
    assert call(app.boss_clear_dedup, **confirmed)["status"] == "error"


def test_no_matches_no_token(app):
    result = call(app.boss_clear_dedup, expect_ids=["missing"])
    assert result["matched"] == 0 and "confirmation_token" not in result


@pytest.mark.parametrize(
    "change", ["filter", "record", "other_process", "expiry", "restart", "token"]
)
def test_reject_changed_preview(app, change, monkeypatch):
    tool = app.boss_clear_dedup
    token = call(tool, status="new")["confirmation_token"]
    args = {"status": "new", "confirmation_token": token}
    if change == "filter":
        args = {"expect_ids": ["c"], "confirmation_token": token}
    elif change == "record":
        app._db.update("c", notes="changed")
    elif change == "other_process":
        reopen(app).bulk_add([{"expectId": "d"}])
    elif change == "expiry":
        monkeypatch.setattr(app.candidate_db_mod, "monotonic", lambda: float("inf"))
    elif change == "restart":
        app._db = reopen(app)
    else:
        args["confirmation_token"] += "x"
    path = Path(app.CANDIDATE_DB_FILE)
    before = path.read_bytes()
    assert call(tool, **args)["status"] == "error"
    assert path.read_bytes() == before
    assert app._db.has("c")


def test_write_failure_leaves_previewed_records_intact(app, monkeypatch):
    token = call(app.boss_clear_dedup, status="new")["confirmation_token"]

    def fail(*args):
        raise OSError("storage unavailable")

    monkeypatch.setattr(app.candidate_db_mod.os, "replace", fail)
    result = call(app.boss_clear_dedup, status="new", confirmation_token=token)
    assert result["status"] == "error"
    assert app._db.has("c") and reopen(app).has("c")


@pytest.mark.parametrize(
    "result",
    [
        {"error": "failed"},
        {"ids": {"expectId": "b"}, "share_url": "wrong"},
        {"ids": {}, "share_url": "unknown"},
    ],
)
def test_view_requires_matching_result(app, result):
    app._scraper.get_visible_expect_ids.return_value = ["a"]
    app._scraper.view_candidate_by_index.return_value = result
    assert "error" in call(app.boss_view_by_expect_id, expect_id="a")
    assert reopen(app).get("a")["status"] == "greeted"
    assert not reopen(app).get("b")["share_url"]


def test_preserve_decisions_when_viewing_and_rescoring(app):
    app._scraper.get_visible_expect_ids.return_value = ["a", "b", "c"]
    for index, eid in enumerate("abc"):
        app._scraper.view_candidate_by_index.return_value = {
            "ids": {"expectId": eid},
            "share_url": eid,
        }
        call(app.boss_view_by_index, index=index)
    assert reopen(app).get("c")["status"] == "viewed"
    call(app.boss_filter_and_score)
    call(app.boss_view_by_expect_id, expect_id="c")
    db = reopen(app)
    assert [db.get(eid)["status"] for eid in "abc"] == [
        "greeted",
        "rejected",
        "shortlisted",
    ]
    assert db.get("a")["share_url"] == "a"
    assert "_score" not in db.get("c")


def test_batch_view_rejects_errors_and_wrong_person(app):
    app._scraper.search_candidates.return_value = [
        {"expectId": eid, "index": i} for i, eid in enumerate("def")
    ]
    app._scraper.view_candidate_by_index.side_effect = [
        {"error": "failed"},
        {"ids": {"expectId": "a"}, "share_url": "wrong"},
        {"ids": {"expectId": "f"}, "share_url": "ok"},
    ]
    results = call(app.boss_multi_search, keywords=["test"])
    assert results[0]["error_code"] == "TARGET_MISMATCH" and results[0]["_partial"]
    assert results[1]["viewed"] == 0 and results[1]["view_failed"] == 2
    assert app._scraper.view_candidate_by_index.await_count == 2
    assert not reopen(app).get("e")["share_url"]


@pytest.mark.parametrize("status", ["error", "unknown", "success"])
def test_unverified_greeting_never_changes_status(app, status):
    app._scraper.greet_by_index.return_value = {
        "status": status,
        "ids": {"expectId": "c"},
    }
    result = call(app.boss_greet_by_index, index=0, expect_id="c")
    assert result["status"] in ("error", "unknown")
    assert reopen(app).get("c")["status"] == "new"


def mock_page():
    page = AsyncMock()
    page.url = "https://www.zhipin.com/"
    page.evaluate.return_value = None
    return page


def candidate_dialog(eid):
    dialog = AsyncMock()
    dialog.evaluate.return_value = {"expectId": eid, "geekId": "mock", "jid": "job"}
    return dialog


@pytest.mark.parametrize("button", [True, False])
def test_greeting_outcome_without_delivery_receipt(app, button, monkeypatch):
    browser = app._browser
    browser.page = mock_page()
    browser.random_delay = AsyncMock()
    dialog = candidate_dialog("c")
    contact = AsyncMock()
    contact.evaluate.return_value = "c"
    buttons = [contact] if button else []
    browser.page.query_selector_all.side_effect = lambda selector: (
        buttons if "btn-greet" in selector else [dialog]
    )
    dialog.query_selector_all.side_effect = lambda selector: (
        buttons if "btn-getcontact" in selector else []
    )
    scraper = app.BossScraper(browser)
    scraper._find_existing_search_frame = AsyncMock(
        return_value=AsyncMock(evaluate=AsyncMock(return_value=True))
    )
    scraper.get_visible_expect_ids = AsyncMock(return_value=["c"])
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    expected = "unknown" if button else "error"
    assert (
        asyncio.run(scraper.greet_by_index(0, "test", expect_id="c"))["status"]
        == expected
    )
    assert (
        asyncio.run(scraper.send_greeting("https://www.zhipin.com/", "test"))["status"]
        == expected
    )


def test_check_does_not_migrate_legacy_data(app, tmp_path):
    folder = tmp_path / "legacy"
    folder.mkdir()
    for path in tmp_path.glob("*.py"):
        shutil.copy(path, folder)
    old = folder / "seen_candidates.json"
    old.write_text('{"ids": ["old"]}')
    result = subprocess.run(
        [sys.executable, "-IB", "-X", "utf8", str(folder / "server.py"), "--check"],
        capture_output=True,
        encoding="utf-8",
        check=True,
        timeout=30,
    )
    assert not result.stdout
    assert json.loads(result.stderr.splitlines()[-1])["status"] == "ok"
    assert old.exists() and not (folder / "candidates_db.json").exists()
    migrated = app.CandidateDB(str(folder / "candidates_db.json"), str(old))
    assert migrated.get("old")["status"] == "legacy"
    assert (folder / "seen_candidates.json.bak").exists()


def test_stale_writer_cannot_restore_deleted_records(app):
    stale = reopen(app)
    token = call(app.boss_clear_dedup, status="new")["confirmation_token"]
    call(app.boss_clear_dedup, status="new", confirmation_token=token)
    with pytest.raises(ValueError, match="重载"):
        stale.update("b", notes="stale")
    assert not reopen(app).has("c")
    assert not stale.has("c")


def test_preview_superseded_or_locked(app):
    tool = app.boss_clear_dedup
    first = call(tool, status="new")["confirmation_token"]
    second = call(tool, status="new")["confirmation_token"]
    assert call(tool, status="new", confirmation_token=first)["status"] == "error"
    pending = Path(app.CANDIDATE_DB_FILE + ".tmp")
    pending.write_text("busy")
    assert call(tool, status="new", confirmation_token=second)["status"] == "error"
    assert pending.read_text() == "busy"
    assert reopen(app).has("c") and app._db.has("c")


def test_batch_stops_on_verification(app):
    scraper = app._scraper
    scraper.search_candidates.return_value = [
        {"expectId": "d", "index": 0},
        {"expectId": "e", "index": 1},
    ]
    scraper.view_candidate_by_index.return_value = {
        "error": "risk_control",
        "needs_verification": True,
    }
    results = call(app.boss_multi_search, keywords=["one", "two"])
    assert results[0]["needs_verification"] and results[0]["_partial"]
    assert results[1]["view_failed"] == 1 and results[1]["viewed"] == 0
    assert (
        scraper.search_candidates.await_count
        == scraper.view_candidate_by_index.await_count
        == 1
    )
    assert reopen(app).get("d")["status"] == "new"


def test_greeting_identity_mismatch_stops_before_contact(app, monkeypatch):
    app._browser.page = mock_page()
    wrong_dialog = candidate_dialog("b")
    app._browser.page.query_selector_all.return_value = [wrong_dialog]
    scraper = app.BossScraper(app._browser)
    scraper._find_existing_search_frame = AsyncMock(
        return_value=AsyncMock(evaluate=AsyncMock(return_value=True))
    )
    scraper.get_visible_expect_ids = AsyncMock(return_value=["c"])
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    assert asyncio.run(scraper.greet_by_index(0, expect_id="c"))["status"] == "error"
    wrong_dialog.query_selector_all.assert_not_called()


def test_read_only_status_then_single_search(app):
    state = call(app.boss_pipeline_status)
    assert state["total"] == 3
    app._scraper.search_candidates.assert_not_called()
    app._scraper.search_candidates.return_value = [{"expectId": "d"}, {"expectId": "a"}]
    results = call(app.boss_search_candidates, keyword="sample")
    assert results[0]["new"] == 1 and results[0]["duplicates"] == 1
    assert reopen(app).get("d")["source_keyword"] == "sample"
    assert reopen(app).get("a")["status"] == "greeted"


def test_report_uses_configured_job_and_excludes_protected_records(app):
    app.PROFILE = {"job": {"city": "杭州", "title": "测试工程师"}}
    call(app.boss_filter_and_score)
    report = call(app.boss_export_report)
    assert "杭州 测试工程师" in report and "不限当前岗位" in report
    assert "累计入围" in report and "Top 1" in report


def test_view_with_screenshot_but_no_link(app, tmp_path, monkeypatch):
    app._browser.page = page = mock_page()
    dialog = candidate_dialog("c")
    dialog.screenshot.return_value = b"sample"
    dialog.query_selector.return_value = None
    page.query_selector_all.return_value = [dialog]
    scraper = app.BossScraper(app._browser)
    scraper._find_existing_search_frame = AsyncMock(
        return_value=AsyncMock(evaluate=AsyncMock(return_value=True))
    )
    scraper._extract_share_link = AsyncMock(return_value=("", ""))
    scraper.get_visible_expect_ids = AsyncMock(return_value=["c"])
    monkeypatch.setattr(app.scraper_mod, "SCREENSHOT_DIR", str(tmp_path))
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    app._scraper = scraper
    result = call(app.boss_view_by_expect_id, expect_id="c")
    assert Path(result["screenshots"][0]).read_bytes() == b"sample"
    assert not result["share_url"]
    assert reopen(app).get("c")["status"] == "viewed"


def test_reordered_card_stops_before_screenshot(app, monkeypatch):
    app._browser.page = page = mock_page()
    frame = AsyncMock()
    frame.evaluate.return_value = False
    scraper = app.BossScraper(app._browser)
    scraper._find_existing_search_frame = AsyncMock(return_value=frame)
    scraper.get_visible_expect_ids = AsyncMock(return_value=["", "c"])
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    app._scraper = scraper
    assert "error" in call(app.boss_view_by_expect_id, expect_id="c")
    assert frame.evaluate.await_args.args[1] == {"index": 1, "expected": "c"}
    page.query_selector_all.assert_not_called()
    assert reopen(app).get("c")["status"] == "new"


def test_chat_change_stops_before_send(app, monkeypatch):
    app._browser.page = page = mock_page()
    scraper = app.BossScraper(app._browser)
    editor = candidate_dialog("c")
    field = AsyncMock()
    editor.query_selector_all.return_value = [field]
    other = candidate_dialog("b")
    page.query_selector_all.side_effect = [[editor], [other]]
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    asyncio.run(scraper._fill_verified_chat("c", "sample", True))
    field.type.assert_awaited_once()
    other.query_selector_all.assert_not_called()
    page.query_selector.assert_not_called()


def test_verified_chat_uses_only_matching_dialog(app, monkeypatch):
    app._browser.page = page = mock_page()
    scraper = app.BossScraper(app._browser)
    editor = candidate_dialog("c")
    field, send = AsyncMock(), AsyncMock()
    editor.query_selector_all.side_effect = [[field], [send]]
    editor.evaluate.side_effect = [{"expectId": "c"}, {"expectId": "c"}, True]
    page.query_selector_all.return_value = [editor]
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    asyncio.run(scraper._fill_verified_chat("c", "sample", True))
    field.type.assert_awaited_once_with("sample", delay=50)
    send.click.assert_awaited_once()


def test_zero_height_canvas_keeps_first_screenshot(app):
    scraper = app.BossScraper(app._browser)
    dialog = AsyncMock()
    dialog.screenshot.return_value = b"sample"
    iframe = AsyncMock()
    frame = iframe.content_frame.return_value
    frame.evaluate.return_value = {"containerH": 0, "canvasH": 1200}
    assert asyncio.run(scraper._resume_screenshots(dialog, iframe)) == [b"sample"]
    frame.evaluate.assert_awaited_once()


def test_invalid_share_image_is_optional(app, monkeypatch):
    scraper = app.BossScraper(app._browser)
    scraper._find_share_icon_position = AsyncMock(return_value=(10, 10))
    page = AsyncMock()
    page.query_selector.return_value = None
    image = AsyncMock()
    image.get_attribute.return_value = "data:image/png;base64"
    page.query_selector_all.side_effect = [[AsyncMock()], [image], []]
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    assert asyncio.run(scraper._extract_share_link(page, AsyncMock(), 0)) == ("", "")


def test_same_index_never_overwrites_screenshots(app, tmp_path, monkeypatch):
    monkeypatch.setattr(app.scraper_mod, "SCREENSHOT_DIR", str(tmp_path))
    scraper = app.BossScraper(app._browser)
    first = Path(scraper._save_screenshots(0, [b"first"])[0])
    second = Path(scraper._save_screenshots(0, [b"second"])[0])
    assert first != second and first.read_bytes() == b"first"
    assert second.read_bytes() == b"second"
    monkeypatch.setattr(app.scraper_mod, "HAS_QR_DECODER", False)
    image = "data:image/png;base64,c2FtcGxl"
    _, card = scraper._save_share_card(0, image)
    _, other = scraper._save_share_card(0, image)
    assert card != other and Path(card).read_bytes() == b"sample"
    if sys.platform != "win32":
        assert first.stat().st_mode & 0o077 == 0


async def stdio_cleanup(folder, previous=None):
    options = StdioServerParameters(
        command=sys.executable, args=["-IB", str(folder / "server.py")], cwd=str(folder)
    )
    async with stdio_client(options) as streams, ClientSession(*streams) as client:
        info = (await client.initialize()).server_info
        assert info.name == "boss-recruiter"
        assert f"v{info.version} " in (ROOT / "README.md").read_text(encoding="utf-8")
        tools = {
            t.name: t.model_dump(by_alias=True)
            for t in (await client.list_tools()).tools
        }
        assert (
            "confirmation_token"
            in tools["boss_clear_dedup"]["inputSchema"]["properties"]
        )

        async def cleanup(**args):
            response = await client.call_tool("boss_clear_dedup", args)
            assert not response.model_dump(by_alias=True)["isError"]
            return json.loads(response.content[0].text)

        assert (await cleanup())["status"] == "error"
        if previous:
            stale = await cleanup(status="new", confirmation_token=previous)
            assert stale["status"] == "error"
        preview = await cleanup(status="new")
        assert preview["matched"] == 1 and preview["cleared"] == 0
        token = preview["confirmation_token"]
        if previous:
            confirmed = await cleanup(status="new", confirmation_token=token)
            assert confirmed["cleared"] == 1 and confirmed["remaining"] == 2
        return token


def test_stdio_restart_invalidates_preview(app, tmp_path):
    path = Path(app.CANDIDATE_DB_FILE)
    before = path.read_bytes()
    token = asyncio.run(stdio_cleanup(tmp_path))
    assert path.read_bytes() == before
    asyncio.run(stdio_cleanup(tmp_path, token))
    assert not reopen(app).has("c")


def test_default_query_is_bounded_and_private(app):
    app._db.update(
        "c",
        name="示例",
        share_url="private",
        fullText="private",
        geekId="private",
        custom="private",
    )
    before = Path(app.CANDIDATE_DB_FILE).read_bytes()
    result = call(app.boss_query_db)
    assert [row["expectId"] for row in result] == ["a", "b", "c"]
    assert result[-1] == {"expectId": "c", "name": "示例", "status": "new"}
    assert "private" not in str(result)
    assert call(app.boss_query_db, expect_id="missing", detail="full") == []
    assert call(app.boss_query_db, expect_id="c", status="rejected") == []
    assert (
        call(app.boss_query_db, expect_id="a", detail="full")[0]["notes"] == "private"
    )
    assert call(app.boss_query_db, expect_id="c", detail="full") == [
        reopen(app).get("c")
    ]
    assert (
        call(app.boss_query_db, date_from="2025-01-02", limit=1, offset=1) == result[2:]
    )
    assert call(app.boss_query_db, has_share_url=True, offset=1) == []
    assert Path(app.CANDIDATE_DB_FILE).read_bytes() == before
    app._scraper.search_candidates.assert_not_called()


@pytest.mark.parametrize(
    "name, args",
    [
        ("boss_query_db", {"limit": 0}),
        ("boss_query_db", {"limit": -1}),
        ("boss_query_db", {"offset": -1}),
        ("boss_query_db", {"expect_id": " "}),
        ("boss_query_db", {"date_from": "2025-02-29"}),
        ("boss_query_db", {"detail": "all"}),
        ("boss_filter_and_score", {"top_n": -1}),
        ("boss_export_report", {"top_n": 0}),
        ("boss_search_candidates", {"keyword": " ", "count": 10}),
        ("boss_search_candidates", {"keyword": "demo", "count": -1}),
        ("boss_multi_search", {"keywords": ["demo", " "]}),
        ("boss_multi_search", {"keywords": []}),
        ("boss_multi_search", {"count_per_keyword": 0}),
        ("boss_update_candidate", {"expect_id": "a", "score": 101}),
        ("boss_update_candidate", {"expect_id": "a", "status": "invalid"}),
    ],
)
def test_invalid_inputs_return_tool_error_before_side_effects(app, name, args):
    async def check():
        async with Client(app.mcp) as client:
            result = await client.call_tool(name, args, raise_on_error=False)
            assert result.is_error

    before = Path(app.CANDIDATE_DB_FILE).read_bytes()
    asyncio.run(check())
    assert Path(app.CANDIDATE_DB_FILE).read_bytes() == before
    app._scraper.search_candidates.assert_not_called()


@pytest.mark.parametrize("multi", [True, False])
@pytest.mark.parametrize("detail", ["compact", "full"])
def test_search_modes_filters_and_limits(app, multi, detail):
    app._scraper.search_candidates.return_value = [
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
            app.boss_multi_search,
            keywords=["demo"],
            count_per_keyword=1,
            auto_view=False,
            **args,
        )
    else:
        results = call(app.boss_search_candidates, keyword="demo", count=1, **args)
    assert results[0]["unapplied_filters"] == ["city", "experience"]
    assert results[-1]["expectId"] == "d"
    assert ("private" in str(results)) == (detail == "full")
    assert reopen(app).get("d")["fullText"] == "private"
    assert not reopen(app).has("e")


def test_partial_search_is_not_a_full_data_leak(app):
    app._scraper.search_candidates.side_effect = [
        [{"expectId": "d", "fullText": "private"}],
        [{"error": "login_required", "message": "请登录"}],
    ]
    result = call(
        app.boss_multi_search, keywords=["one", "two"], city="杭州", auto_view=False
    )
    assert result[0]["error"] == "login_required"
    assert result[0]["unapplied_filters"] == ["city"]
    assert "private" not in str(result)


def test_compact_score_and_missing_age(app):
    app._db.update("c", age="55岁", fullText="private")
    app._db.bulk_add([{"expectId": "d", "fullText": "private"}])
    compact = call(app.boss_filter_and_score)
    assert {r["expectId"] for r in compact[1:]} == {"c", "d"}
    assert all("rank" in r and "score" in r for r in compact[1:])
    assert "private" not in str(compact)
    app.PROFILE = {"filter": {"max_age": 35}}
    full = call(app.boss_filter_and_score, detail="full")
    assert full[0]["filtered_out"]["age"] == 1
    assert full[1]["expectId"] == "d" and full[1]["fullText"] == "private"


def test_cookie_scope_in_both_directions(app, tmp_path, monkeypatch):
    mod = app.browser_mod
    folder = tmp_path / "cookies"
    folder.mkdir()
    file = folder / "test.json"
    monkeypatch.setattr(mod, "COOKIES_DIR", str(folder))
    monkeypatch.setattr(mod, "COOKIES_FILE", str(file))
    browser = app.BossBrowser()
    browser._context = context = AsyncMock()
    valid = [
        {"name": "a", "value": "sample", "domain": domain, "path": "/"}
        for domain in (".zhipin.com", "www.zhipin.com")
    ]
    unrelated = [
        {"name": "b", "value": "other", "domain": domain, "path": "/"}
        for domain in ("notzhipin.com", "zhipin.com.example.org", "example.org", None)
    ]
    file.write_text(json.dumps(valid + unrelated))
    context.cookies.return_value = unrelated
    asyncio.run(browser._load_cookies())
    context.add_cookies.assert_awaited_once_with(valid)
    context.cookies.return_value = valid + unrelated
    asyncio.run(browser._save_cookies())
    assert json.loads(file.read_text()) == valid
    context.cookies.assert_awaited_with("https://www.zhipin.com")
    asyncio.run(browser._load_cookies())
    assert context.add_cookies.await_count == 1


def test_mcp_compact_payload(app, tmp_path):
    app._db = app.CandidateDB(str(tmp_path / "payload.json"))
    app._db.bulk_add(
        [
            {
                "expectId": f"mock-{i:03}",
                "name": f"测试{i}",
                "title": "测试工程师",
                "experience": "3年",
                "expectCity": "杭州",
                "education": "本科",
                "salary": "面议",
                "skills": ["测试", "文档"],
                "company": "示例企业",
                "fullText": "仅用于模拟简历材料。" * 60,
                "geekId": "mock",
                "lid": "mock",
                "jid": "mock",
            }
            for i in range(50)
        ],
        "测试",
    )

    async def check():
        async with Client(app.mcp) as client:
            tools = {
                t.name: t.model_dump(by_alias=True) for t in await client.list_tools()
            }
            for name in (
                "boss_query_db",
                "boss_search_candidates",
                "boss_multi_search",
                "boss_filter_and_score",
            ):
                mode = tools[name]["inputSchema"]["properties"]["detail"]
                assert mode["default"] == "compact" and set(mode["enum"]) == {
                    "compact",
                    "full",
                }
            assert tools["boss_query_db"]["annotations"]["readOnlyHint"]
            compact = await client.call_tool("boss_query_db", {})
            full = await client.call_tool("boss_query_db", {"detail": "full"})
            single = await client.call_tool(
                "boss_query_db", {"detail": "full", "expect_id": "mock-046"}
            )
            assert single.data == [full.data[46]]
            assert len(compact.data) == len(full.data) == 50
            assert "fullText" not in str(compact.data)
            small = "".join(item.text for item in compact.content).encode()
            large = "".join(item.text for item in full.content).encode()
            assert b"fullText" not in small and b"fullText" in large
            assert len(small) < len(large) / 10

    asyncio.run(check())


def test_same_second_changes_survive_restart(app, monkeypatch):
    from datetime import datetime

    class FixedTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 1, 1, tzinfo=tz)

    monkeypatch.setattr(app.candidate_db_mod, "datetime", FixedTime)
    initial = call(app.boss_pipeline_status)["cursor"]
    app._db.bulk_add([{"expectId": "first"}, {"expectId": "second"}])
    app._db.update("first", notes="sensitive")
    app._db.update("b", notes="another")
    app._db = reopen(app)
    page = call(app.boss_query_db, since=initial, limit=2)
    assert page[0]["has_more"] and page[0]["count"] == 2
    assert [(row["expectId"], row["change"]) for row in page[1:]] == [
        ("first", "added"),
        ("second", "added"),
    ]
    assert "sensitive" not in str(page)
    app._db.update("second", status="greeted")
    remaining = call(app.boss_query_db, since=page[0]["next_cursor"], limit=2)
    assert remaining[0]["has_more"]
    assert [(r["expectId"], r["change"]) for r in remaining[1:]] == [("b", "updated")]
    last = call(app.boss_query_db, since=remaining[0]["next_cursor"], limit=2)
    assert not last[0]["has_more"]
    assert [(r["expectId"], r["change"]) for r in last[1:]] == [("second", "updated")]
    cursor = last[0]["next_cursor"]
    assert call(app.boss_query_db, since=cursor) == [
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
    app._db = app.CandidateDB(str(path))
    baseline = call(app.boss_pipeline_status)["cursor"]
    assert call(app.boss_query_db, since=baseline)[0]["count"] == 0
    assert path.read_bytes() == before
    app._db = app.CandidateDB(str(path))
    app._db.update("x", status="viewed")
    app._db = app.CandidateDB(str(path))
    assert call(app.boss_query_db, since=baseline)[1]["change"] == "updated"
    assert "sync" not in call(app.boss_query_db, detail="full")[0]


def test_delete_invalidates_other_process_without_tombstone(app):
    marker = "erase-this-synthetic-id"
    app._db.bulk_add([{"expectId": marker, "fullText": "erase-this-content"}])
    cursor = call(app.boss_pipeline_status)["cursor"]
    other = reopen(app)
    args = {"expect_ids": [marker], "status": None, "before_date": None}
    token = other.cleanup(**args, confirmation_token=None)["confirmation_token"]
    other.cleanup(**args, confirmation_token=token)
    assert "erase-this" not in Path(app.CANDIDATE_DB_FILE).read_text()
    result = call(app.boss_query_db, since=cursor)
    assert len(result) == 1 and result[0]["error_code"] == "CURSOR_EXPIRED"
    assert result[0]["resync_required"] and not result[0]["retryable"]
    assert not call(app.boss_query_db, expect_id=marker)
    assert call(app.boss_pipeline_status)["cursor"] != cursor
    app._db = reopen(app)
    assert call(app.boss_query_db, since=cursor)[0]["resync_required"]


def test_failed_save_and_noop_do_not_advance_cursor(app, monkeypatch):
    call(app.boss_filter_and_score)
    cursor = call(app.boss_pipeline_status)["cursor"]
    call(app.boss_filter_and_score)
    app._db.update("a", notes="private")
    assert call(app.boss_pipeline_status)["cursor"] == cursor

    def fail(*args):
        raise OSError("fake failure")

    monkeypatch.setattr(app.candidate_db_mod.os, "replace", fail)
    with pytest.raises(OSError):
        app._db.update("c", score=1)
    assert app._db.cursor() == reopen(app).cursor() == cursor


def test_serialization_failure_discards_uncommitted_state(app):
    cursor = app._db.cursor()
    with pytest.raises(OSError):
        app._db.update("c", notes="\ud800")
    assert app._db.cursor() == cursor
    assert app._db.get("c") == reopen(app).get("c")
    app._db.update("c", notes="valid")
    assert reopen(app).get("c")["notes"] == "valid"


@pytest.mark.parametrize("damage", [{"epoch": "bad"}, {"changes": {}}])
def test_invalid_sync_header_rejected_on_load(app, damage):
    path = Path(app.CANDIDATE_DB_FILE)
    data = json.loads(path.read_bytes())
    data["sync"].update(damage)
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(OSError):
        reopen(app)


def test_stale_duplicate_and_missing_update_report_conflict(app):
    reopen(app).bulk_add([{"expectId": "d"}])
    app._scraper.search_candidates.return_value = [{"expectId": "c"}]
    with pytest.raises(app.ToolError, match="DATA_CONFLICT"):
        call(app.boss_search_candidates, keyword="demo")
    with pytest.raises(app.ToolError, match="DATA_CONFLICT"):
        call(app.boss_update_candidate, expect_id="d", notes="pending")
    assert "notes" not in reopen(app).get("d")


@pytest.mark.parametrize("auto_view", [False, True])
def test_partial_batch_survives_database_conflict(app, auto_view):
    def conflict(*args, **kwargs):
        reopen(app).update("a", notes="other window")
        if auto_view:
            return {"ids": {"expectId": "d"}, "screenshots": ["image"]}
        return [{"expectId": "e"}]

    first = [{"expectId": "d", "index": 0, "fullText": "private"}]
    scraper = app._scraper
    if auto_view:
        scraper.search_candidates.return_value = first
        scraper.view_candidate_by_index.side_effect = conflict
    else:
        results = iter([first, None])
        scraper.search_candidates.side_effect = (
            lambda *args, **kwargs: next(results) or conflict()
        )
    result = call(
        app.boss_multi_search, keywords=["one", "two", "three"], auto_view=auto_view
    )
    assert result[0]["error_code"] == "DATA_CONFLICT" and result[0]["_partial"]
    assert result[0]["completed_keywords"] == (0 if auto_view else 1)
    assert result[1]["new"] == 1 and result[2]["expectId"] == "d"
    assert "private" not in str(result)
    assert reopen(app).has("d") and not reopen(app).has("e")
    assert scraper.search_candidates.await_count == (1 if auto_view else 2)


@pytest.mark.parametrize("since", ["", "bad", "a:99", "fake:0", "x:-1"])
def test_invalid_cursor_fails_closed(app, since):
    result = call(app.boss_query_db, since=since)
    assert len(result) == 1 and result[0]["error_code"] == "CURSOR_EXPIRED"
    assert "expectId" not in result[0]


def test_mcp_delta_and_error_contract(app):
    async def check():
        async with Client(app.mcp) as client:
            initial = await client.call_tool("boss_pipeline_status", {})
            cursor = initial.data["cursor"]
            await client.call_tool(
                "boss_update_candidate", {"expect_id": "a", "notes": "secret"}
            )
            result = await client.call_tool("boss_query_db", {"since": cursor})
            assert (
                result.data[0]["count"] == 1 and result.data[1]["change"] == "updated"
            )
            assert "secret" not in str(result.data)
            invalid = await client.call_tool(
                "boss_query_db",
                {"since": cursor, "status": "new"},
                raise_on_error=False,
            )
            assert invalid.is_error and "INVALID_ARGUMENT" in invalid.content[0].text
            app._scraper.search_candidates.return_value = [
                {"error": "login_required", "message": "请手动登录"}
            ]
            blocked = await client.call_tool(
                "boss_multi_search", {"keywords": ["demo"]}
            )
            head = blocked.data[0]
            assert (
                head["status"] == "blocked"
                and head["error_code"] == "LOGIN_REQUIRED"
                and head["_partial"]
            )
            assert head["requires_user_action"] and not head["retryable"]

    asyncio.run(check())


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        ({"error": "rate_limit"}, "RATE_LIMITED"),
        ({"needs_verification": True}, "VERIFICATION_REQUIRED"),
        ({"error": "risk_control"}, "VERIFICATION_REQUIRED"),
        ({"error": "login_required"}, "LOGIN_REQUIRED"),
    ],
)
def test_search_errors_are_machine_readable(app, payload, code):
    app._scraper.search_candidates.return_value = [payload]
    issue = call(app.boss_search_candidates, keyword="demo")[0]
    assert issue["error_code"] == code and issue["message"]
    assert issue["requires_user_action"] and not issue["retryable"]
    assert app._scraper.search_candidates.await_count == 1


def test_unknown_contact_is_not_retryable(app):
    app._scraper.send_greeting.side_effect = TimeoutError("do not disclose")
    result = call(app.boss_send_greeting, profile_url="https://www.zhipin.com/")
    assert (
        result["status"] == "unknown" and result["error_code"] == "CONTACT_UNCONFIRMED"
    )
    assert not result["retryable"] and result["requires_user_action"]
    assert "disclose" not in str(result)


def run_diagnostic(folder, flags="-IB"):
    import os

    env = {**os.environ, "BOSS_CDP_URL": "http://remote.invalid:9222"}
    run = subprocess.run(
        [sys.executable, flags, "-X", "utf8", str(folder / "server.py"), "--check"],
        cwd=folder,
        env=env,
        encoding="utf-8",
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert not run.stdout
    report = json.loads(run.stderr)
    assert report["checks"]["cdp"]["status"] == "skipped"
    return run.returncode, report


def test_diagnostics_before_dependencies_and_storage(app, tmp_path):
    profile = tmp_path / "search_profile.yaml"
    profile.write_text("private_company: [invalid")
    db = Path(app.CANDIDATE_DB_FILE)
    db.write_text("bad_private_data")
    exit_code, report = run_diagnostic(tmp_path)
    assert exit_code == 1 and report["status"] == "error"
    assert (
        report["checks"]["profile"]["status"]
        == report["checks"]["database"]["status"]
        == "error"
    )
    assert "private" not in str(report) and str(tmp_path) not in str(report)
    assert db.read_text() == "bad_private_data"
    exit_code, report = run_diagnostic(tmp_path, "-ISB")
    assert exit_code == 1 and "fastmcp" in report["checks"]["dependencies"]["missing"]
    assert report["checks"]["profile"]["status"] == "skipped"


def test_diagnostics_are_read_only(app, tmp_path):
    db = Path(app.CANDIDATE_DB_FILE)
    before = db.read_bytes()
    files = set(tmp_path.iterdir())
    exit_code, report = run_diagnostic(tmp_path)
    assert exit_code == 0 and report["candidates_in_db"] == 3
    assert report["checks"]["profile"]["status"] == "warning"
    assert not report["profile_loaded"] and "private" not in str(report)
    assert files == set(tmp_path.iterdir()) and db.read_bytes() == before


def test_same_second_score_batch_paginates_without_skips(app):
    app._db.bulk_add([{"expectId": f"p{i}"} for i in range(7)])
    cursor = call(app.boss_pipeline_status)["cursor"]
    call(app.boss_filter_and_score, top_n=8)
    seen = []
    for _ in range(4):
        header, *rows = call(app.boss_query_db, since=cursor, limit=2)
        seen.extend(row["expectId"] for row in rows)
        cursor = header["next_cursor"]
    assert not header["has_more"] and len(set(seen)) == 8
    assert cursor == call(app.boss_pipeline_status)["cursor"]


def test_foreign_change_reloaded_on_read(app):
    cursor = call(app.boss_pipeline_status)["cursor"]
    reopen(app).update("c", notes="only-other-window")
    result = call(app.boss_query_db, since=cursor)
    assert result[0]["count"] == 1 and result[1]["expectId"] == "c"
    assert "only-other-window" not in str(result)
    preview = call(app.boss_clear_dedup, status="new")
    reopen(app).update("c", notes="another-edit")
    stale = call(
        app.boss_clear_dedup,
        status="new",
        confirmation_token=preview["confirmation_token"],
    )
    assert stale["error_code"] == "DATA_CONFLICT" and stale["cleared"] == 0


def test_read_busy_is_retryable_without_exposing_error(app, monkeypatch):
    def busy():
        raise BlockingIOError("private filename")

    monkeypatch.setattr(app._db, "refresh", busy)
    with pytest.raises(app.ToolError) as error:
        call(app.boss_pipeline_status)
    issue = json.loads(str(error.value))
    assert issue["retryable"] and issue["error_code"] == "READ_BUSY"
    assert not issue["requires_user_action"] and "private" not in issue["message"]


def test_diagnostics_check_cdp_without_exposing_session(app, monkeypatch):
    from unittest.mock import Mock

    diagnostics = sys.modules["diagnostics"]
    monkeypatch.setenv("BOSS_CDP_URL", "http://127.0.0.1:19001")
    connection = Mock()
    request = connection.return_value
    response = request.getresponse.return_value
    response.status = 200
    response.read.return_value = b'{"webSocketDebuggerUrl":"ws://127.0.0.1:19001/devtools/browser/private-session"}'
    monkeypatch.setattr(diagnostics.http.client, "HTTPConnection", connection)
    cdp = diagnostics._cdp()
    assert cdp["status"] == "ok" and "private-session" not in str(cdp)
    request.request.assert_called_once_with("GET", "/json/version")
    request.close.assert_called_once()
    response.read.return_value = b"{}"
    assert diagnostics._cdp()["status"] == "warning"
    monkeypatch.setenv("BOSS_CDP_URL", "https://remote.invalid:9222")
    assert diagnostics._cdp()["status"] == "skipped"
    assert connection.call_count == 2


def test_readme_lists_registered_tools_once(app):
    async def discover():
        async with Client(app.mcp) as client:
            return [tool.name for tool in await client.list_tools()]

    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    documented = re.findall(r"^\|\s*`(boss_[a-z_]+)`\s*\|", readme, re.MULTILINE)
    assert len(documented) == 17
    assert sorted(documented) == sorted(asyncio.run(discover()))


def test_mcp_skill_contract(app):
    async def check():
        async with Client(app.mcp) as client:
            tools = {tool.name for tool in await client.list_tools()}
            skill_dir = ROOT / ".claude/skills/boss-recruiter"
            sources = [skill_dir / "SKILL.md", *skill_dir.glob("references/*.txt")]
            skill = "\n".join(path.read_text(encoding="utf-8") for path in sources)
            names = set(re.findall(r"\bboss_[a-z_]+\b", skill))
            assert "boss_clear_dedup" in names and names <= tools
            args = {"status": "new"}
            preview = await client.call_tool("boss_clear_dedup", args)
            assert preview.data["matched"] == 1
            assert reopen(app).has("c")
            args["confirmation_token"] = preview.data["confirmation_token"]
            confirmed = await client.call_tool("boss_clear_dedup", args)
            assert confirmed.data["cleared"] == 1

    asyncio.run(check())


@pytest.mark.parametrize("page_size", [1, 2, 4])
def test_added_classification_survives_checkpoint_and_restart(app, tmp_path, page_size):
    shutil.copy(ROOT / "checkpoint.py", tmp_path)

    def checkpoint(*args):
        process = subprocess.run(
            [sys.executable, "-IB", str(tmp_path / "checkpoint.py"), "codex", *args],
            capture_output=True,
            check=True,
            timeout=10,
        )
        return json.loads(process.stdout)["cursor"]

    baseline = app._db.cursor()
    checkpoint("--save", baseline)
    ids = [f"new-{index}" for index in range(5)]
    app._db.bulk_add([{"expectId": eid} for eid in ids])
    for eid in reversed(ids):
        app._db.update(eid, notes="not a checkpoint")
    app._db.update("a", notes="changed")
    seen = []
    for _ in range(7):
        app._db = reopen(app)
        previous = checkpoint()
        header, *rows = call(app.boss_query_db, since=previous, limit=page_size)
        next_cursor = header["next_cursor"]
        assert checkpoint("--save", next_cursor, "--previous", previous) == next_cursor
        seen.extend((row["expectId"], row["change"]) for row in rows)
        if not header["has_more"]:
            break
        assert len(next_cursor.split(":")) == 4
    assert seen == [(eid, "added") for eid in ids] + [("a", "updated")]
    assert next_cursor == app._db.cursor()


def test_changes_during_paging_are_not_skipped(app):
    initial = app._db.cursor()
    app._db.update("a", notes="first")
    app._db.update("b", notes="pending")
    page = call(app.boss_query_db, since=initial, limit=1)
    assert page[1]["expectId"] == "a"
    app._db.update("b", notes="latest")
    app._db.bulk_add([{"expectId": "after"}])
    pending = call(app.boss_query_db, since=page[0]["next_cursor"])
    assert pending[0]["has_more"] and pending[0]["count"] == 0
    header, *rows = call(app.boss_query_db, since=pending[0]["next_cursor"])
    assert [(r["expectId"], r["change"]) for r in rows] == [
        ("b", "updated"),
        ("after", "added"),
    ]
    assert not header["has_more"]


@pytest.mark.parametrize(
    "suffix", ["2:3:4", "1:0:9000", "1:0", "2:0:2", "01", "1:0:2:4"]
)
def test_rejects_invalid_page_boundaries(app, suffix):
    epoch = app._db.cursor().split(":")[0]
    result = call(app.boss_query_db, since=f"{epoch}:{suffix}")
    assert result[0]["error_code"] == "CURSOR_EXPIRED"


@pytest.mark.parametrize(
    "url",
    [
        "file:///private",
        "https://www.zhipin.com.example.invalid/",
        "https://www.zhipin.com@localhost/",
        "https://example.invalid/?www.zhipin.com/web/chat/",
        "http://www.zhipin.com/",
        "https://www.zhipin.com:8443/",
    ],
)
def test_offsite_urls_never_start_browser(app, url):
    assert not app.BossBrowser._is_recruiter_url(url)
    tab = SimpleNamespace(url=url, is_closed=lambda: False)
    assert app.BossBrowser._select_best_page([tab]) is None
    app._browser = None
    with pytest.raises(app.ToolError, match="INVALID_ARGUMENT"):
        call(app.boss_view_candidate, profile_url=url)
    result = call(app.boss_send_greeting, profile_url=url)
    assert result["error_code"] == "INVALID_ARGUMENT" and app._browser is None


def test_redirect_stops_before_contact_or_read(app):
    browser = app._browser
    browser.page = page = mock_page()
    browser.random_delay = AsyncMock()

    async def redirect(*args, **kwargs):
        page.url = "https://example.invalid/"

    page.goto.side_effect = redirect
    scraper = app.BossScraper(browser)
    for action in (scraper.view_candidate, scraper.send_greeting):
        page.url = "https://www.zhipin.com/"
        assert asyncio.run(action(page.url))["status"] == "error"
    page.query_selector_all.assert_not_called()
    page.query_selector.assert_not_called()


def test_parallel_browser_operation_refuses_without_side_effect(app):
    async def check():
        async with app._page_lock:
            result = await app.boss_greet_by_index(index=0, expect_id="c")
            assert result["error_code"] == "BROWSER_UNAVAILABLE"
            assert (await app.boss_pipeline_status())["total"] == 3
        app._scraper.greet_by_index.assert_not_called()

    asyncio.run(check())


def test_verification_survives_screenshot_error(app):
    browser = app.BossBrowser()
    browser._page = page = mock_page()
    page.is_closed = lambda: False
    page.url = "https://www.zhipin.com/safe/verify"
    page.screenshot.side_effect = app.PlaywrightError("sensitive")
    result = asyncio.run(browser.login())
    assert result["needs_verification"] and "screenshot" not in result
    assert "sensitive" not in str(result)
    page.goto.assert_not_called()


def test_browser_closed_page_and_cdp_disconnect(app):
    browser = app.BossBrowser()
    browser._browser = SimpleNamespace(is_connected=lambda: True)
    browser._page = SimpleNamespace(is_closed=lambda: True)
    browser._context = context = AsyncMock()
    browser._playwright = driver = AsyncMock()
    browser.connection_mode = "cdp"
    assert not browser.is_alive
    asyncio.run(browser.close())
    context.close.assert_not_called()
    context.cookies.assert_not_called()
    driver.stop.assert_awaited_once()
    assert browser.connection_mode == "disconnected" and browser._browser is None


def test_remote_debug_endpoint_rejected_before_driver_start(app, monkeypatch):
    monkeypatch.setenv("BOSS_CDP_URL", "http://example.invalid:9222")
    start = AsyncMock()
    monkeypatch.setattr(app.browser_mod, "async_playwright", start)
    with pytest.raises(RuntimeError):
        asyncio.run(app.BossBrowser().launch())
    start.assert_not_called()


def test_legacy_corruption_never_creates_empty_database(app, tmp_path):
    path = tmp_path / "broken-legacy"
    path.mkdir()
    old = path / "seen_candidates.json"
    old.write_text('{"ids":"not-a-list"}', encoding="utf-8")
    with pytest.raises(OSError):
        app.CandidateDB(str(path / "candidates_db.json"), str(old))
    assert list(path.iterdir()) == [old]


def test_verification_blocks_search_input_and_contact(app):
    browser = app._browser
    browser.page = page = mock_page()
    page.evaluate.return_value = "text:安全验证"
    scraper = app.BossScraper(browser, throttle_file="")
    scraper.get_visible_expect_ids = AsyncMock(return_value=["c"])
    frame = AsyncMock()
    scraper._find_existing_search_frame = AsyncMock(return_value=frame)
    assert asyncio.run(scraper.search_candidates("test"))[0]["needs_verification"]
    assert asyncio.run(scraper.greet_by_index(0, expect_id="c"))["needs_verification"]
    frame.evaluate.assert_not_called()
    frame.query_selector.assert_not_called()


def test_debug_page_no_title_url_or_body(app):
    app._browser.page = page = mock_page()
    page.url = "https://www.zhipin.com/web/chat/?token=private"
    page.evaluate.return_value = {"forms": []}
    result = call(app.boss_debug_page)
    assert "private" not in str(result)
    page.title.assert_not_called()
    js = page.evaluate.await_args.args[0]
    assert "innerHTML" not in js and "innerText" not in js and ".value" not in js


@pytest.mark.parametrize(
    "invalid",
    [
        {"scoring": {"tech_keywords": "ai"}},
        {"filter": {"exclude_status": None}},
        {"scoring": {"domain_keywords": [12]}},
    ],
)
def test_invalid_scoring_settings_do_not_write(app, invalid):
    app.PROFILE.update(invalid)
    before = app._db.cursor()
    assert not app.valid_profile(app.PROFILE)
    with pytest.raises(app.ToolError, match="INVALID_ARGUMENT"):
        call(app.boss_filter_and_score)
    assert reopen(app).cursor() == before


def test_rule_scores_stay_within_manual_score_range(app):
    app.PROFILE["scoring"] = {
        "domain_keywords": list("abc"),
        "tech_keywords": list("defg"),
        "bonus_keywords": ["AI"],
    }
    app._db.update("c", fullText="abcdefg ai", education="博士")
    result = call(app.boss_filter_and_score)
    assert result[1]["score"] == reopen(app).get("c")["score"] == 100


def test_non_browser_or_remote_ws_is_not_a_local_endpoint(app, monkeypatch):
    from unittest.mock import Mock

    diagnostics = sys.modules["diagnostics"]
    connection = Mock()
    monkeypatch.setattr(diagnostics.http.client, "HTTPConnection", connection)
    response = connection.return_value.getresponse.return_value
    response.status = 200
    for url in (
        "ws://example.invalid:9222/devtools/browser/abc",
        "ws://localhost:9000/devtools/browser/abc",
        "ws://127.0.0.1:9222/devtools/page/abc",
    ):
        response.read.return_value = json.dumps({"webSocketDebuggerUrl": url}).encode()
        assert diagnostics.probe_cdp("127.0.0.1", 9222) is None


def test_no_cookie_save_claim_on_failed_write(app, monkeypatch):
    browser = app.BossBrowser()
    browser._page = page = mock_page()
    page.is_closed = lambda: False
    page.url = "https://www.zhipin.com/web/chat/index?private"
    page.evaluate.side_effect = [False, True]
    browser._context = SimpleNamespace(
        pages=[page], cookies=AsyncMock(return_value=[{"domain": ".zhipin.com"}])
    )

    def fail(_):
        raise OSError("private")

    monkeypatch.setattr(app.browser_mod, "_write_cookies", fail)
    result = asyncio.run(browser.login())
    assert result["status"] == "success" and "未保存" in result["message"]
    assert "private" not in str(result)


def test_search_cleans_listener_on_failed_input(app, tmp_path):
    from unittest.mock import Mock

    browser = app._browser
    browser.page = page = mock_page()
    page.on = Mock()
    page.remove_listener = Mock()
    scraper = app.BossScraper(browser, throttle_file=str(tmp_path / "counter.json"))
    frame = AsyncMock()
    frame.is_detached = lambda: False
    frame.url = "https://www.zhipin.com/web/frame/search"
    scraper._get_search_frame = AsyncMock(return_value=frame)
    frame.query_selector.return_value.fill.side_effect = app.PlaywrightError(
        "interrupted"
    )
    with pytest.raises(app.PlaywrightError):
        asyncio.run(scraper.search_candidates("example"))
    page.remove_listener.assert_called_once_with(*page.on.call_args.args)
    frame.query_selector.return_value.press.assert_not_called()


def test_unreadable_profile_stops_scoring_and_redacts_logs(app, tmp_path, caplog):
    config = sys.modules["config"]
    (tmp_path / "search_profile.yaml").write_text(
        "company: [private-name", encoding="utf-8"
    )
    app.PROFILE_INVALID = config.load_profile() is None
    assert app.PROFILE_INVALID and "private-name" not in caplog.text
    before = app._db.cursor()
    with pytest.raises(app.ToolError, match="INVALID_ARGUMENT"):
        call(app.boss_filter_and_score)
    assert call(app.boss_pipeline_status)["cursor"] == before


def test_rc_new_store_cannot_reuse_old_epoch(app, tmp_path):
    old = app._db.cursor()
    path = Path(app.CANDIDATE_DB_FILE)
    path.rename(tmp_path / "original.json")
    start = reopen(app).cursor()
    assert not path.exists()
    writer = reopen(app)
    writer.bulk_add([{"expectId": str(i)} for i in range(8)])
    app._db = reopen(app)
    result = call(app.boss_query_db, since=old)
    assert result[0]["error_code"] == "CURSOR_EXPIRED"
    page = call(app.boss_query_db, since=start, limit=3)
    assert page[0]["has_more"] and all(r["change"] == "added" for r in page[1:])
    assert page[0]["next_cursor"].split(":")[0] != start.split(":")[0]
    assert len(call(app.boss_query_db, since=page[0]["next_cursor"])) == 6
    args = {"expect_ids": ["2"]}
    token = call(app.boss_clear_dedup, **args)["confirmation_token"]
    call(app.boss_clear_dedup, **args, confirmation_token=token)
    assert call(app.boss_query_db, since=start)[0]["resync_required"]


def test_rc_greeting_binds_user_confirmed_id(app):
    browser = app._browser
    browser.page = mock_page()
    sc = app._scraper = app.BossScraper(browser)
    sc.get_visible_expect_ids = AsyncMock(return_value=["different"])
    sc._click_card = AsyncMock()
    sc._find_existing_search_frame = AsyncMock()
    result = call(app.boss_greet_by_index, index=0, expect_id="confirmed")
    assert result["error_code"] == "TARGET_MISMATCH"
    sc._click_card.assert_not_called()
    sc._find_existing_search_frame.assert_not_called()


def test_rc_missing_greeting_id_rejected_by_protocol(app):
    app._scraper.greet_by_index.return_value = {"status": "unknown"}

    async def check():
        async with Client(app.mcp) as client:
            result = await client.call_tool(
                "boss_greet_by_index", {"index": 0}, raise_on_error=False
            )
            assert result.is_error
            app._scraper.greet_by_index.assert_not_called()

    asyncio.run(check())


def test_rc_unrelated_tab_recovers_without_touching_it(app):
    browser = app._browser = app.BossBrowser()
    wrong = SimpleNamespace(url="https://example.invalid/", is_closed=lambda: False)
    right = SimpleNamespace(
        url="https://www.zhipin.com/web/chat/index", is_closed=lambda: False
    )
    browser._context = SimpleNamespace(pages=[wrong, right])
    browser._page = wrong
    browser._browser = SimpleNamespace(is_connected=lambda: True)
    assert asyncio.run(app.get_browser()).page is right
    assert app._scraper is None
    assert wrong.url == "https://example.invalid/"


def test_rc_partial_on_disconnect_before_view(app, monkeypatch):
    scraper = app._scraper
    scraper.search_candidates.return_value = [
        {"expectId": "saved", "index": 0, "notes": "private"}
    ]
    monkeypatch.setattr(
        app, "get_scraper", AsyncMock(side_effect=[scraper, RuntimeError("disconnect")])
    )
    rows = call(app.boss_multi_search, keywords=["first", "second"])
    assert rows[0]["_partial"] and rows[0]["error_code"] == "BROWSER_UNAVAILABLE"
    assert rows[0]["viewed_before_stop"] == 0 and rows[1]["new"] == 1
    assert rows[2]["expectId"] == "saved" and "private" not in str(rows)
    assert reopen(app).has("saved") and scraper.search_candidates.await_count == 1


@pytest.mark.parametrize(
    "key,value",
    [
        ("BOSS_SEARCH_MIN_INTERVAL", "nan"),
        ("BOSS_SEARCH_JITTER_MAX", "-1"),
        ("BOSS_MAX_SEARCHES_PER_DAY", "not-a-number"),
        ("BOSS_MAX_SEARCHES_PER_DAY", "-5"),
    ],
)
def test_rc_invalid_environment_fails_before_startup(
    app, tmp_path, monkeypatch, key, value
):
    monkeypatch.setenv(key, value)
    code, report = run_diagnostic(tmp_path)
    assert code == 1 and report["checks"]["environment"]["status"] == "error"
    assert key in str(report) and "not-a-number" not in str(report)


def test_rc_report_rejects_list_city(app, tmp_path):
    (tmp_path / "search_profile.yaml").write_text(
        "job: {city: [one, two]}", encoding="utf-8"
    )
    code, report = run_diagnostic(tmp_path)
    assert code == 1 and report["checks"]["profile"]["status"] == "error"
    app.PROFILE = {"job": {"city": ["one", "two"]}}
    app._db.update("c", status="shortlisted")
    with pytest.raises(app.ToolError, match="INVALID_ARGUMENT"):
        call(app.boss_export_report)


def test_rc_report_explains_cumulative_scope(app):
    app._db.update("c", salary="20K", name="prior", status="shortlisted")
    app._db.bulk_add([{"expectId": "d", "name": "current", "salary": "10K"}])
    app.PROFILE = {"filter": {"max_salary_k": 15}}
    assert call(app.boss_filter_and_score)[0]["shortlisted"] == 1
    report = call(app.boss_export_report)
    assert "累计入围" in report.splitlines()[0] and "本轮" in report
    assert "prior" in report and "current" in report


def rc_search_fixture(app, monkeypatch):
    from unittest.mock import Mock

    browser = app._browser
    browser.page = page = mock_page()
    browser.random_delay = AsyncMock()
    page.on = Mock()
    page.remove_listener = Mock()
    frame = AsyncMock()
    frame.url = "https://www.zhipin.com/web/frame/search"
    frame.is_detached = lambda: False
    frame.query_selector.return_value.input_value.return_value = "first"
    scraper = app._scraper = app.BossScraper(
        browser, throttle_file="", min_search_interval=0
    )
    scraper._get_search_frame = AsyncMock(return_value=frame)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    return page, frame


def test_rc_explicit_empty_continues_next_keyword(app, monkeypatch):
    from playwright.async_api import TimeoutError as WaitTimeout

    page, frame = rc_search_fixture(app, monkeypatch)
    frame.wait_for_selector.side_effect = [WaitTimeout("no card"), True]
    frame.evaluate.side_effect = [True, 50, [{"expectId": "second-id"}]]
    results = call(app.boss_multi_search, keywords=["first", "second"], auto_view=False)
    assert results[0]["total_new"] == 1
    assert results[1]["fetched"] == 0 and results[2]["fetched"] == 1
    assert page.remove_listener.call_count == 2


@pytest.mark.parametrize(
    "state", ["unconfirmed", "login", "verification", "keyword_changed"]
)
def test_rc_unknown_timeout_or_gate_never_means_zero(app, monkeypatch, state):
    from playwright.async_api import TimeoutError as WaitTimeout

    page, frame = rc_search_fixture(app, monkeypatch)

    async def interrupted(*args, **kwargs):
        if state == "verification":
            page.evaluate.return_value = "text:安全验证"
        if state == "login":
            page.url = "https://www.zhipin.com/web/user/login"
            page.evaluate.side_effect = [None, "login"]
        if state == "keyword_changed":
            frame.query_selector.return_value.input_value.return_value = "other"
        raise WaitTimeout("no card")

    frame.wait_for_selector.side_effect = interrupted
    frame.evaluate.return_value = state != "unconfirmed"
    result = call(app.boss_multi_search, keywords=["first", "second"], auto_view=False)
    assert result[0]["_partial"] and result[0]["completed_keywords"] == 0
    expected = {"verification": "VERIFICATION_REQUIRED", "login": "LOGIN_REQUIRED"}
    assert result[0]["error_code"] == expected.get(state, "SEARCH_FAILED")
    assert page.remove_listener.call_count == 1


@pytest.mark.parametrize("failed", [False, True])
def test_rc_share_panel_closed_even_after_decode_failure(app, monkeypatch, failed):
    page = mock_page()
    page.query_selector.return_value = None
    panel = AsyncMock()
    close = AsyncMock()
    panel.query_selector_all.return_value = [close]
    image = AsyncMock()
    image.get_attribute.return_value = "data:image/png;base64,aQ=="
    page.query_selector_all.side_effect = [[AsyncMock()], [image], [panel]]
    scraper = app.BossScraper(app._browser)
    scraper._find_share_icon_position = AsyncMock(return_value=(1, 2))

    def save(*args):
        if failed:
            raise OSError("simulated write failure")
        return "url", "image"

    scraper._save_share_card = save
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    if failed:
        with pytest.raises(OSError):
            asyncio.run(scraper._extract_share_link(page, AsyncMock(), 0))
    else:
        assert asyncio.run(scraper._extract_share_link(page, AsyncMock(), 0)) == (
            "url",
            "image",
        )
    close.click.assert_awaited_once()
    panel.wait_for_element_state.assert_awaited_once()


def test_rc_existing_share_panel_stops_without_clicking(app, monkeypatch, tmp_path):
    page = app._browser.page = mock_page()
    page.query_selector.return_value = AsyncMock()
    scraper = app._scraper = app.BossScraper(app._browser)
    scraper.search_candidates = AsyncMock(
        return_value=[{"expectId": "d", "index": 0}, {"expectId": "e", "index": 1}]
    )
    scraper._find_existing_search_frame = AsyncMock()
    scraper._click_card = AsyncMock(return_value=True)
    scraper._candidate_dialog = AsyncMock(return_value=(AsyncMock(), {"expectId": "d"}))
    scraper._resume_screenshots = AsyncMock(return_value=[b"dummy"])
    monkeypatch.setattr(app.scraper_mod, "SCREENSHOT_DIR", str(tmp_path))
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    result = call(app.boss_multi_search, keywords=["first"])
    assert result[0]["_partial"] and result[0]["error"] == "share_panel_open"
    assert scraper._click_card.await_count <= 1
    page.query_selector_all.assert_not_called()


@pytest.mark.parametrize("panels", [0, 1, 2])
def test_rc_unverified_share_cleanup_stops(app, panels):
    page = mock_page()
    panel = AsyncMock()
    panel.query_selector_all.return_value = []
    page.query_selector_all.return_value = [panel] * panels
    page.query_selector.return_value = AsyncMock()
    scraper = app.BossScraper(app._browser)
    with pytest.raises(app.scraper_mod.SharePanelBlocked):
        asyncio.run(scraper._finish_share(page))
    if panels != 1:
        panel.query_selector_all.assert_not_called()


def test_rc_ambiguous_recovery_requires_user(app):
    browser = app._browser = app.BossBrowser()
    wrong = SimpleNamespace(url="https://example.invalid/", is_closed=lambda: False)
    tabs = [
        SimpleNamespace(
            url="https://www.zhipin.com/web/chat/index", is_closed=lambda: False
        )
        for _ in range(2)
    ]
    browser._context = SimpleNamespace(pages=[wrong, *tabs])
    browser._page = wrong
    with pytest.raises(RuntimeError, match="无法唯一"):
        asyncio.run(app.get_browser())
    assert browser._page is wrong
