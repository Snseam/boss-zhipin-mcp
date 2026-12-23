import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from playwright.async_api import Error as PlaywrightError

from boss_zhipin_mcp.browser import resume
from boss_zhipin_mcp.browser.resume import ResumeReader
from boss_zhipin_mcp.browser.session import BossBrowser
from tests.support import call, candidate_dialog, mock_page, reopen


@pytest.mark.parametrize(
    "result",
    [
        {"error": "failed"},
        {"ids": {"expectId": "b"}, "share_url": "wrong"},
        {"ids": {}, "share_url": "unknown"},
    ],
)
def test_view_requires_matching_result(app, result):
    app.runtime.actions.resume.get_visible_expect_ids.return_value = ["a"]
    app.runtime.actions.resume.view_candidate_by_index.return_value = result
    assert "error" in call(app.tools["boss_view_by_expect_id"], expect_id="a")
    assert reopen(app).get("a")["status"] == "greeted"
    assert not reopen(app).get("b")["share_url"]


def test_view_with_screenshot_but_no_link(app, tmp_path, monkeypatch):
    app.runtime.browser.page = page = mock_page()
    dialog = candidate_dialog("c")
    dialog.screenshot.return_value = b"sample"
    dialog.query_selector.return_value = None
    page.query_selector_all.return_value = [dialog]
    scraper = ResumeReader(app.runtime.browser)
    scraper._find_existing_search_frame = AsyncMock(
        return_value=AsyncMock(evaluate=AsyncMock(return_value=True))
    )
    scraper._extract_share_link = AsyncMock(return_value=("", ""))
    scraper.get_visible_expect_ids = AsyncMock(return_value=["c"])
    monkeypatch.setattr(resume, "SCREENSHOT_DIR", str(tmp_path))
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    app.runtime.actions.resume = scraper
    result = call(app.tools["boss_view_by_expect_id"], expect_id="c")
    assert Path(result["screenshots"][0]).read_bytes() == b"sample"
    assert not result["share_url"]
    assert reopen(app).get("c")["status"] == "viewed"


def test_reordered_card_stops_before_screenshot(app, monkeypatch):
    app.runtime.browser.page = page = mock_page()
    frame = AsyncMock()
    frame.evaluate.return_value = False
    scraper = ResumeReader(app.runtime.browser)
    scraper._find_existing_search_frame = AsyncMock(return_value=frame)
    scraper.get_visible_expect_ids = AsyncMock(return_value=["", "c"])
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    app.runtime.actions.resume = scraper
    assert "error" in call(app.tools["boss_view_by_expect_id"], expect_id="c")
    assert frame.evaluate.await_args.args[1] == {"index": 1, "expected": "c"}
    page.query_selector_all.assert_not_called()
    assert reopen(app).get("c")["status"] == "new"


def test_zero_height_canvas_keeps_first_screenshot(app):
    scraper = ResumeReader(app.runtime.browser)
    dialog = AsyncMock()
    dialog.screenshot.return_value = b"sample"
    iframe = AsyncMock()
    frame = iframe.content_frame.return_value
    frame.evaluate.return_value = {"containerH": 0, "canvasH": 1200}
    assert asyncio.run(scraper._resume_screenshots(dialog, iframe)) == [b"sample"]
    frame.evaluate.assert_awaited_once()


def test_invalid_share_image_is_optional(app, monkeypatch):
    scraper = ResumeReader(app.runtime.browser)
    scraper._find_share_icon_position = AsyncMock(return_value=(10, 10))
    page = AsyncMock()
    page.query_selector.return_value = None
    image = AsyncMock()
    image.get_attribute.return_value = "data:image/png;base64"
    page.query_selector_all.side_effect = [[AsyncMock()], [image], []]
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    assert asyncio.run(scraper._extract_share_link(page, AsyncMock(), 0)) == ("", "")


def test_same_index_never_overwrites_screenshots(app, tmp_path, monkeypatch):
    monkeypatch.setattr(resume, "SCREENSHOT_DIR", str(tmp_path))
    scraper = ResumeReader(app.runtime.browser)
    first = Path(scraper._save_screenshots(0, [b"first"])[0])
    second = Path(scraper._save_screenshots(0, [b"second"])[0])
    assert first != second and first.read_bytes() == b"first"
    assert second.read_bytes() == b"second"
    monkeypatch.setattr(resume, "HAS_QR_DECODER", False)
    image = "data:image/png;base64,c2FtcGxl"
    _, card = scraper._save_share_card(0, image)
    _, other = scraper._save_share_card(0, image)
    assert card != other and Path(card).read_bytes() == b"sample"
    if sys.platform != "win32":
        assert first.stat().st_mode & 0o077 == 0


def test_verification_survives_screenshot_error(app):
    browser = BossBrowser()
    browser._page = page = mock_page()
    page.is_closed = lambda: False
    page.url = "https://www.zhipin.com/safe/verify"
    page.screenshot.side_effect = PlaywrightError("sensitive")
    result = asyncio.run(browser.login())
    assert result["needs_verification"] and "screenshot" not in result
    assert "sensitive" not in str(result)
    page.goto.assert_not_called()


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
    scraper = ResumeReader(app.runtime.browser)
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
    page = app.runtime.browser.page = mock_page()
    page.query_selector.return_value = AsyncMock()
    scraper = app.runtime.actions.resume = ResumeReader(app.runtime.browser)
    app.runtime.actions.search.search_candidates = AsyncMock(
        return_value=[{"expectId": "d", "index": 0}, {"expectId": "e", "index": 1}]
    )
    scraper._find_existing_search_frame = AsyncMock()
    scraper._click_card = AsyncMock(return_value=True)
    scraper._candidate_dialog = AsyncMock(return_value=(AsyncMock(), {"expectId": "d"}))
    scraper._resume_screenshots = AsyncMock(return_value=[b"dummy"])
    monkeypatch.setattr(resume, "SCREENSHOT_DIR", str(tmp_path))
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    result = call(app.tools["boss_multi_search"], keywords=["first"])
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
    scraper = ResumeReader(app.runtime.browser)
    with pytest.raises(resume.SharePanelBlocked):
        asyncio.run(scraper._finish_share(page))
    if panels != 1:
        panel.query_selector_all.assert_not_called()
