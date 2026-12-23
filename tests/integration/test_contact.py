import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from boss_zhipin_mcp.browser.contact import CandidateContact
from boss_zhipin_mcp.browser.resume import ResumeReader
from boss_zhipin_mcp.browser.session import BossBrowser
from tests.support import call, candidate_dialog, mock_page, reopen


@pytest.mark.parametrize("status", ["error", "unknown", "success"])
def test_unverified_greeting_never_changes_status(app, status):
    app.runtime.actions.contact.greet_by_index.return_value = {
        "status": status,
        "ids": {"expectId": "c"},
    }
    result = call(app.tools["boss_greet_by_index"], index=0, expect_id="c")
    assert result["status"] in ("error", "unknown")
    assert reopen(app).get("c")["status"] == "new"


@pytest.mark.parametrize("button", [True, False])
def test_greeting_outcome_without_delivery_receipt(app, button, monkeypatch):
    browser = app.runtime.browser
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
    scraper = CandidateContact(browser)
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


def test_greeting_identity_mismatch_stops_before_contact(app, monkeypatch):
    app.runtime.browser.page = mock_page()
    wrong_dialog = candidate_dialog("b")
    app.runtime.browser.page.query_selector_all.return_value = [wrong_dialog]
    scraper = CandidateContact(app.runtime.browser)
    scraper._find_existing_search_frame = AsyncMock(
        return_value=AsyncMock(evaluate=AsyncMock(return_value=True))
    )
    scraper.get_visible_expect_ids = AsyncMock(return_value=["c"])
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    assert asyncio.run(scraper.greet_by_index(0, expect_id="c"))["status"] == "error"
    wrong_dialog.query_selector_all.assert_not_called()


def test_chat_change_stops_before_send(app, monkeypatch):
    app.runtime.browser.page = page = mock_page()
    scraper = CandidateContact(app.runtime.browser)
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
    app.runtime.browser.page = page = mock_page()
    scraper = CandidateContact(app.runtime.browser)
    editor = candidate_dialog("c")
    field, send = AsyncMock(), AsyncMock()
    editor.query_selector_all.side_effect = [[field], [send]]
    editor.evaluate.side_effect = [{"expectId": "c"}, {"expectId": "c"}, True]
    page.query_selector_all.return_value = [editor]
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    asyncio.run(scraper._fill_verified_chat("c", "sample", True))
    field.type.assert_awaited_once_with("sample", delay=50)
    send.click.assert_awaited_once()


def test_unknown_contact_is_not_retryable(app):
    app.runtime.actions.contact.send_greeting.side_effect = TimeoutError(
        "do not disclose"
    )
    result = call(
        app.tools["boss_send_greeting"], profile_url="https://www.zhipin.com/"
    )
    assert (
        result["status"] == "unknown" and result["error_code"] == "CONTACT_UNCONFIRMED"
    )
    assert not result["retryable"] and result["requires_user_action"]
    assert "disclose" not in str(result)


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
    assert not BossBrowser._is_recruiter_url(url)
    tab = SimpleNamespace(url=url, is_closed=lambda: False)
    assert BossBrowser._select_best_page([tab]) is None
    app.runtime.browser = None
    with pytest.raises(ToolError, match="INVALID_ARGUMENT"):
        call(app.tools["boss_view_candidate"], profile_url=url)
    result = call(app.tools["boss_send_greeting"], profile_url=url)
    assert result["error_code"] == "INVALID_ARGUMENT" and app.runtime.browser is None


def test_redirect_stops_before_contact_or_read(app):
    browser = app.runtime.browser
    browser.page = page = mock_page()
    browser.random_delay = AsyncMock()

    async def redirect(*args, **kwargs):
        page.url = "https://example.invalid/"

    page.goto.side_effect = redirect
    reader = ResumeReader(browser)
    contact = CandidateContact(browser)
    for action in (reader.view_candidate, contact.send_greeting):
        page.url = "https://www.zhipin.com/"
        assert asyncio.run(action(page.url))["status"] == "error"
    page.query_selector_all.assert_not_called()
    page.query_selector.assert_not_called()


def test_rc_missing_greeting_id_rejected_by_protocol(app):
    app.runtime.actions.contact.greet_by_index.return_value = {"status": "unknown"}

    async def check():
        async with Client(app.mcp) as client:
            result = await client.call_tool(
                "boss_greet_by_index", {"index": 0}, raise_on_error=False
            )
            assert result.is_error
            app.runtime.actions.contact.greet_by_index.assert_not_called()

    asyncio.run(check())


def test_rc_greeting_binds_user_confirmed_id(app):
    browser = app.runtime.browser
    browser.page = mock_page()
    sc = app.runtime.actions.contact = CandidateContact(browser)
    sc.get_visible_expect_ids = AsyncMock(return_value=["different"])
    sc._click_card = AsyncMock()
    sc._find_existing_search_frame = AsyncMock()
    result = call(app.tools["boss_greet_by_index"], index=0, expect_id="confirmed")
    assert result["error_code"] == "TARGET_MISMATCH"
    sc._click_card.assert_not_called()
    sc._find_existing_search_frame.assert_not_called()
