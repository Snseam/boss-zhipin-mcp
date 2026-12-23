import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from boss_zhipin_mcp.browser import session
from boss_zhipin_mcp.browser.session import BossBrowser
from tests.support import call, mock_page


def test_parallel_browser_operation_refuses_without_side_effect(app):
    async def check():
        async with app.runtime.page_lock:
            result = await app.tools["boss_greet_by_index"](index=0, expect_id="c")
            assert result["error_code"] == "BROWSER_UNAVAILABLE"
            assert (await app.tools["boss_pipeline_status"]())["total"] == 3
        app.runtime.actions.contact.greet_by_index.assert_not_called()

    asyncio.run(check())


def test_browser_closed_page_and_cdp_disconnect(app):
    browser = BossBrowser()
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
    monkeypatch.setattr(session, "async_playwright", start)
    with pytest.raises(RuntimeError):
        asyncio.run(BossBrowser().launch())
    start.assert_not_called()


def test_debug_page_no_title_url_or_body(app):
    app.runtime.browser.page = page = mock_page()
    page.url = "https://www.zhipin.com/web/chat/?token=private"
    page.evaluate.return_value = {"forms": []}
    result = call(app.tools["boss_debug_page"])
    assert "private" not in str(result)
    page.title.assert_not_called()
    js = page.evaluate.await_args.args[0]
    assert "innerHTML" not in js and "innerText" not in js and ".value" not in js


def test_no_cookie_save_claim_on_failed_write(app, monkeypatch):
    browser = BossBrowser()
    browser._page = page = mock_page()
    page.is_closed = lambda: False
    page.url = "https://www.zhipin.com/web/chat/index?private"
    page.evaluate.side_effect = [False, True]
    browser._context = SimpleNamespace(
        pages=[page], cookies=AsyncMock(return_value=[{"domain": ".zhipin.com"}])
    )

    def fail(path, cookies):
        raise OSError("private")

    monkeypatch.setattr(session, "_write_cookies", fail)
    result = asyncio.run(browser.login())
    assert result["status"] == "success" and "未保存" in result["message"]
    assert "private" not in str(result)


def test_rc_unrelated_tab_recovers_without_touching_it(app):
    browser = app.runtime.browser = BossBrowser()
    wrong = SimpleNamespace(url="https://example.invalid/", is_closed=lambda: False)
    right = SimpleNamespace(
        url="https://www.zhipin.com/web/chat/index", is_closed=lambda: False
    )
    browser._context = SimpleNamespace(pages=[wrong, right])
    browser._page = wrong
    browser._browser = SimpleNamespace(is_connected=lambda: True)
    assert asyncio.run(app.runtime.get_browser()).page is right
    assert app.runtime.actions is None
    assert wrong.url == "https://example.invalid/"


def test_rc_ambiguous_recovery_requires_user(app):
    browser = app.runtime.browser = BossBrowser()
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
        asyncio.run(app.runtime.get_browser())
    assert browser._page is wrong
