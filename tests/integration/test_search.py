import asyncio
from unittest.mock import AsyncMock

import pytest
from playwright.async_api import Error as PlaywrightError

from boss_zhipin_mcp.browser.contact import CandidateContact
from boss_zhipin_mcp.browser.search import CandidateSearch
from tests.support import call, mock_page, reopen


def test_batch_view_rejects_errors_and_wrong_person(app):
    app.runtime.actions.search.search_candidates.return_value = [
        {"expectId": eid, "index": i} for i, eid in enumerate("def")
    ]
    app.runtime.actions.resume.view_candidate_by_index.side_effect = [
        {"error": "failed"},
        {"ids": {"expectId": "a"}, "share_url": "wrong"},
        {"ids": {"expectId": "f"}, "share_url": "ok"},
    ]
    results = call(app.tools["boss_multi_search"], keywords=["test"])
    assert results[0]["error_code"] == "TARGET_MISMATCH" and results[0]["_partial"]
    assert results[1]["viewed"] == 0 and results[1]["view_failed"] == 2
    assert app.runtime.actions.resume.view_candidate_by_index.await_count == 2
    assert not reopen(app).get("e")["share_url"]


def test_batch_stops_on_verification(app):
    scraper = app.runtime.actions
    scraper.search.search_candidates.return_value = [
        {"expectId": "d", "index": 0},
        {"expectId": "e", "index": 1},
    ]
    scraper.resume.view_candidate_by_index.return_value = {
        "error": "risk_control",
        "needs_verification": True,
    }
    results = call(app.tools["boss_multi_search"], keywords=["one", "two"])
    assert results[0]["needs_verification"] and results[0]["_partial"]
    assert results[1]["view_failed"] == 1 and results[1]["viewed"] == 0
    assert (
        scraper.search.search_candidates.await_count
        == scraper.resume.view_candidate_by_index.await_count
        == 1
    )
    assert reopen(app).get("d")["status"] == "new"


def test_read_only_status_then_single_search(app):
    state = call(app.tools["boss_pipeline_status"])
    assert state["total"] == 3
    app.runtime.actions.search.search_candidates.assert_not_called()
    app.runtime.actions.search.search_candidates.return_value = [
        {"expectId": "d"},
        {"expectId": "a"},
    ]
    results = call(app.tools["boss_search_candidates"], keyword="sample")
    assert results[0]["new"] == 1 and results[0]["duplicates"] == 1
    assert reopen(app).get("d")["source_keyword"] == "sample"
    assert reopen(app).get("a")["status"] == "greeted"


def test_partial_search_is_not_a_full_data_leak(app):
    app.runtime.actions.search.search_candidates.side_effect = [
        [{"expectId": "d", "fullText": "private"}],
        [{"error": "login_required", "message": "请登录"}],
    ]
    result = call(
        app.tools["boss_multi_search"],
        keywords=["one", "two"],
        city="杭州",
        auto_view=False,
    )
    assert result[0]["error"] == "login_required"
    assert result[0]["unapplied_filters"] == ["city"]
    assert "private" not in str(result)


@pytest.mark.parametrize("auto_view", [False, True])
def test_partial_batch_survives_database_conflict(app, auto_view):
    def conflict(*args, **kwargs):
        reopen(app).update("a", notes="other window")
        if auto_view:
            return {"ids": {"expectId": "d"}, "screenshots": ["image"]}
        return [{"expectId": "e"}]

    first = [{"expectId": "d", "index": 0, "fullText": "private"}]
    scraper = app.runtime.actions
    if auto_view:
        scraper.search.search_candidates.return_value = first
        scraper.resume.view_candidate_by_index.side_effect = conflict
    else:
        results = iter([first, None])
        scraper.search.search_candidates.side_effect = (
            lambda *args, **kwargs: next(results) or conflict()
        )
    result = call(
        app.tools["boss_multi_search"],
        keywords=["one", "two", "three"],
        auto_view=auto_view,
    )
    assert result[0]["error_code"] == "DATA_CONFLICT" and result[0]["_partial"]
    assert result[0]["completed_keywords"] == (0 if auto_view else 1)
    assert result[1]["new"] == 1 and result[2]["expectId"] == "d"
    assert "private" not in str(result)
    assert reopen(app).has("d") and not reopen(app).has("e")
    assert scraper.search.search_candidates.await_count == (1 if auto_view else 2)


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
    app.runtime.actions.search.search_candidates.return_value = [payload]
    issue = call(app.tools["boss_search_candidates"], keyword="demo")[0]
    assert issue["error_code"] == code and issue["message"]
    assert issue["requires_user_action"] and not issue["retryable"]
    assert app.runtime.actions.search.search_candidates.await_count == 1


def test_verification_blocks_search_input_and_contact(app):
    browser = app.runtime.browser
    browser.page = page = mock_page()
    page.evaluate.return_value = "text:安全验证"
    scraper = CandidateContact(browser)
    scraper.get_visible_expect_ids = AsyncMock(return_value=["c"])
    frame = AsyncMock()
    scraper._find_existing_search_frame = AsyncMock(return_value=frame)
    assert asyncio.run(
        CandidateSearch(browser, throttle_file="").search_candidates("test")
    )[0]["needs_verification"]
    assert asyncio.run(scraper.greet_by_index(0, expect_id="c"))["needs_verification"]
    frame.evaluate.assert_not_called()
    frame.query_selector.assert_not_called()


def test_search_cleans_listener_on_failed_input(app, tmp_path):
    from unittest.mock import Mock

    browser = app.runtime.browser
    browser.page = page = mock_page()
    page.on = Mock()
    page.remove_listener = Mock()
    scraper = CandidateSearch(browser, throttle_file=str(tmp_path / "counter.json"))
    frame = AsyncMock()
    frame.is_detached = lambda: False
    frame.url = "https://www.zhipin.com/web/frame/search"
    scraper._get_search_frame = AsyncMock(return_value=frame)
    frame.query_selector.return_value.fill.side_effect = PlaywrightError("interrupted")
    with pytest.raises(PlaywrightError):
        asyncio.run(scraper.search_candidates("example"))
    page.remove_listener.assert_called_once_with(*page.on.call_args.args)
    frame.query_selector.return_value.press.assert_not_called()


def test_rc_partial_on_disconnect_before_view(app, monkeypatch):
    scraper = app.runtime.actions
    scraper.search.search_candidates.return_value = [
        {"expectId": "saved", "index": 0, "notes": "private"}
    ]
    monkeypatch.setattr(
        app.runtime,
        "get_actions",
        AsyncMock(side_effect=[scraper, RuntimeError("disconnect")]),
    )
    rows = call(app.tools["boss_multi_search"], keywords=["first", "second"])
    assert rows[0]["_partial"] and rows[0]["error_code"] == "BROWSER_UNAVAILABLE"
    assert rows[0]["viewed_before_stop"] == 0 and rows[1]["new"] == 1
    assert rows[2]["expectId"] == "saved" and "private" not in str(rows)
    assert (
        reopen(app).has("saved") and scraper.search.search_candidates.await_count == 1
    )


def rc_search_fixture(app, monkeypatch):
    from unittest.mock import Mock

    browser = app.runtime.browser
    browser.page = page = mock_page()
    browser.random_delay = AsyncMock()
    page.on = Mock()
    page.remove_listener = Mock()
    frame = AsyncMock()
    frame.url = "https://www.zhipin.com/web/frame/search"
    frame.is_detached = lambda: False
    frame.query_selector.return_value.input_value.return_value = "first"
    scraper = app.runtime.actions.search = CandidateSearch(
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
    results = call(
        app.tools["boss_multi_search"], keywords=["first", "second"], auto_view=False
    )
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
    result = call(
        app.tools["boss_multi_search"], keywords=["first", "second"], auto_view=False
    )
    assert result[0]["_partial"] and result[0]["completed_keywords"] == 0
    expected = {"verification": "VERIFICATION_REQUIRED", "login": "LOGIN_REQUIRED"}
    assert result[0]["error_code"] == expected.get(state, "SEARCH_FAILED")
    assert page.remove_listener.call_count == 1
