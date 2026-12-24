import asyncio
import os
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, call

import pytest
from PIL import Image
from playwright.async_api import Error as PlaywrightError

from boss_zhipin_mcp.browser import cloud, console, session
from boss_zhipin_mcp.browser.cloud import LOGIN_URL, RECRUITER_URL


@pytest.fixture
def login(tmp_path, monkeypatch):
    qr = SimpleNamespace(
        count=AsyncMock(return_value=1), screenshot=AsyncMock(return_value=b"fixture")
    )
    switch = SimpleNamespace(
        count=AsyncMock(return_value=1),
        is_visible=AsyncMock(return_value=True),
        click=AsyncMock(),
    )
    page = SimpleNamespace(
        url="about:blank",
        is_closed=lambda: False,
        goto=AsyncMock(),
        evaluate=AsyncMock(return_value=False),
        locator=Mock(return_value=qr),
        get_by_text=Mock(return_value=switch),
        screenshot=AsyncMock(),
    )
    page.goto.side_effect = lambda url, **kw: setattr(page, "url", url)
    context = SimpleNamespace(
        cookies=AsyncMock(return_value=[]),
        pages=[page],
        new_page=AsyncMock(return_value=page),
        add_cookies=AsyncMock(),
    )
    browser = SimpleNamespace(
        new_context=AsyncMock(return_value=context),
        close=AsyncMock(),
        is_connected=lambda: True,
    )
    launch = AsyncMock(return_value=browser)
    driver = SimpleNamespace(chromium=SimpleNamespace(launch=launch), stop=AsyncMock())
    monkeypatch.setattr(
        cloud,
        "async_playwright",
        lambda: SimpleNamespace(start=AsyncMock(return_value=driver)),
    )
    monkeypatch.setattr(
        session,
        "async_playwright",
        Mock(side_effect=AssertionError("Unexpected local browser")),
    )
    monkeypatch.setattr(
        session, "probe_cdp", Mock(side_effect=AssertionError("Unexpected CDP"))
    )
    save = Mock()
    monkeypatch.setattr(session, "_write_cookies", save)
    runtime = SimpleNamespace(
        root=tmp_path, browser=None, actions=None, page_lock=asyncio.Lock()
    )
    return SimpleNamespace(
        runtime=runtime,
        launch=launch,
        browser=browser,
        driver=driver,
        context=context,
        page=page,
        qr=qr,
        display=AsyncMock(),
        save=save,
        switch=switch,
    )


def confirm(login):
    login.page.url = RECRUITER_URL
    login.page.evaluate.side_effect = lambda js: "menu-list" in js
    login.context.cookies.return_value = [
        {"domain": ".zhipin.com", "name": "fixture"},
        {"domain": "example.invalid"},
    ]


def test_scan_selects_once_refreshes_and_saves_only_confirmed_session(
    login, monkeypatch
):
    login.qr.count.side_effect = [0, 0, 1, 1, 1]
    login.qr.screenshot.side_effect = [b"first", b"first", b"second"]

    async def advance(_seconds):
        login.save.assert_not_called()
        if login.display.await_count == 2:
            confirm(login)

    monkeypatch.setattr(cloud, "asyncio", SimpleNamespace(sleep=advance))
    assert asyncio.run(console.scan(login.runtime, login.display)) == "success"
    login.launch.assert_awaited_once_with(headless=False, chromium_sandbox=True)
    login.page.goto.assert_awaited_once_with(LOGIN_URL, wait_until="domcontentloaded")
    login.switch.click.assert_awaited_once()
    assert login.display.await_args_list == [call(b"first"), call(b"second")]
    login.page.screenshot.assert_not_called()
    login.save.assert_called_once_with(
        login.runtime.root / "cloud-session/cookies/boss_cookies.json",
        [{"domain": ".zhipin.com", "name": "fixture"}],
    )
    assert login.runtime.browser.is_alive
    assert not login.runtime.page_lock.locked()


def test_restored_session_requires_recruiter_dom_and_reports_save_failure(
    login, caplog
):
    confirm(login)
    login.page.url = "about:blank"
    login.save.side_effect = OSError("private")
    assert asyncio.run(console.scan(login.runtime, login.display)) == "session_only"
    login.page.goto.assert_awaited_once_with(
        RECRUITER_URL, wait_until="domcontentloaded"
    )
    login.display.assert_not_called()
    assert "private" not in caplog.text


@pytest.mark.parametrize(
    "gate",
    ["url", "overlay", "during_capture", "multiple_tabs", "multiple_codes", "foreign"],
)
def test_unverified_pages_never_emit_frames_or_save(login, gate):
    expected = "verification_required"
    if gate == "url":
        login.page.url = "https://www.zhipin.com/web/user/safe"
    elif gate == "overlay":
        login.page.evaluate.return_value = True
    elif gate == "during_capture":
        login.page.evaluate.side_effect = [False, True]
    elif gate == "multiple_tabs":
        login.context.pages.append(object())
        expected = "ambiguous_page"
    elif gate == "multiple_codes":
        login.qr.count.return_value = 2
        expected = "ambiguous_page"
    else:
        login.page.url = "https://example.invalid/web/user/"
        expected = "unavailable"
    assert asyncio.run(console.scan(login.runtime, login.display)) == expected
    login.page.screenshot.assert_not_called()
    login.display.assert_not_called()
    login.save.assert_not_called()
    login.browser.close.assert_awaited_once()
    login.driver.stop.assert_awaited_once()
    assert login.runtime.browser is None


@pytest.mark.parametrize("restore", [False, True])
def test_operator_can_recover_from_home_after_session_expiry(
    login, monkeypatch, restore
):
    home = "https://www.zhipin.com/"
    login.page.url = "about:blank" if restore else home
    login.context.cookies.return_value = [{"domain": ".zhipin.com"}]

    async def navigate(url, **kwargs):
        login.page.url = home if url == RECRUITER_URL else url

    async def after_scan(_seconds):
        login.display.assert_awaited_once_with(b"fixture")
        confirm(login)

    login.page.goto.side_effect = navigate
    monkeypatch.setattr(cloud, "asyncio", SimpleNamespace(sleep=after_scan))
    assert asyncio.run(console.scan(login.runtime, login.display)) == "success"
    targets = [c.args[0] for c in login.page.goto.await_args_list]
    assert targets == ([RECRUITER_URL, LOGIN_URL] if restore else [LOGIN_URL])


@pytest.mark.parametrize("blocked", [True, False])
def test_home_redirect_is_bounded_and_never_crosses_verification(login, blocked):
    login.page.url = "https://www.zhipin.com/"
    login.page.evaluate.return_value = blocked
    login.page.goto.side_effect = None
    status = asyncio.run(console.scan(login.runtime, login.display))
    assert status == ("verification_required" if blocked else "unavailable")
    assert login.page.goto.await_count == (0 if blocked else 1)
    login.display.assert_not_called()
    login.save.assert_not_called()


def test_cloud_preflight_checks_sandbox_on_blank_page_only(login, monkeypatch):
    context = MagicMock()
    context.__aenter__.return_value = login.driver
    monkeypatch.setattr(cloud, "async_playwright", lambda: context)
    login.browser.new_page = AsyncMock(return_value=login.page)
    login.page.evaluate.return_value = 1
    asyncio.run(cloud.verify_cloud_runtime())
    login.launch.assert_awaited_once_with(headless=False, chromium_sandbox=True)
    login.browser.close.assert_awaited_once()
    login.page.goto.assert_not_called()
    login.context.cookies.assert_not_called()


def test_preflight_never_retries_with_weaker_security(login, monkeypatch):
    context = MagicMock()
    context.__aenter__.return_value = login.driver
    monkeypatch.setattr(cloud, "async_playwright", lambda: context)
    login.launch.side_effect = PlaywrightError("private")
    with pytest.raises(ValueError, match="seccomp") as exc:
        asyncio.run(cloud.verify_cloud_runtime())
    assert "private" not in str(exc.value)
    login.launch.assert_awaited_once_with(headless=False, chromium_sandbox=True)


def test_timeout_does_not_trust_recruiter_url_alone(login, monkeypatch):
    login.page.url = RECRUITER_URL
    monkeypatch.setattr(console, "SCAN_SECONDS", 0.05)
    assert asyncio.run(console.scan(login.runtime, login.display)) == "timeout"
    login.save.assert_not_called()
    login.display.assert_not_called()
    login.browser.close.assert_awaited_once()
    assert not login.runtime.page_lock.locked()


def test_sandbox_failure_is_not_retried_or_disclosed(login, caplog):
    login.launch.side_effect = PlaywrightError("private")
    assert asyncio.run(console.scan(login.runtime, login.display)) == "unavailable"
    login.launch.assert_awaited_once()
    login.driver.stop.assert_awaited_once()
    assert "private" not in caplog.text


@pytest.mark.parametrize("reset", [False, True])
def test_operator_disconnect_cancels_and_releases_lock(login, reset):
    async def exercise():
        reader = asyncio.StreamReader()
        reader.feed_data(b"scan\n")
        ready = asyncio.Event()
        writer = SimpleNamespace(
            write=Mock(), drain=AsyncMock(side_effect=ready.set), close=Mock()
        )
        task = asyncio.create_task(console.operator(login.runtime, reader, writer))
        await asyncio.wait_for(ready.wait(), timeout=1)
        assert await console.scan(login.runtime, login.display) == "busy"
        if reset:
            reader.set_exception(ConnectionResetError())
        else:
            reader.feed_eof()
        await asyncio.wait_for(task, timeout=1)
        writer.close.assert_called_once()
        assert not login.runtime.page_lock.locked()

    asyncio.run(exercise())
    login.browser.close.assert_awaited_once()
    login.save.assert_not_called()


@pytest.mark.parametrize("request_bytes", [b"", b"invalid", b"scan\n"])
def test_operator_returns_status_only_for_explicit_request(login, request_bytes):
    async def exercise():
        confirm(login)
        reader = asyncio.StreamReader()
        reader.feed_data(request_bytes)
        if not request_bytes:
            reader.feed_eof()
        writer = SimpleNamespace(write=Mock(), drain=AsyncMock(), close=Mock())
        await console.operator(login.runtime, reader, writer)
        writer.close.assert_called_once()
        if request_bytes == b"scan\n":
            writer.write.assert_called_once_with(b"success\n")
        else:
            writer.write.assert_not_called()
            login.launch.assert_not_called()

    asyncio.run(exercise())


@pytest.mark.skipif(os.name != "posix", reason="Linux container entry point")
@pytest.mark.parametrize("enabled", [False, True])
def test_container_console_does_not_expand_http_access(login, monkeypatch, enabled):
    from fastmcp import FastMCP

    from deploy.docker import serve

    root = login.runtime.root
    root.chmod(0o700)
    listener = SimpleNamespace(close=Mock(), wait_closed=AsyncMock())
    bind = AsyncMock(return_value=listener)
    monkeypatch.setattr(serve, "DATA", root)
    monkeypatch.setattr(console, "SOCKET", root / "operator.sock")
    monkeypatch.setattr(asyncio, "start_unix_server", bind)

    async def inspect_tools(server, **options):
        assert options["host_origin_protection"]
        assert {tool.name for tool in await server.list_tools()} == {
            "boss_pipeline_status",
            "boss_query_db",
            "boss_evaluate_candidate",
            "boss_export_report",
        }

    monkeypatch.setattr(FastMCP, "run_async", inspect_tools)
    asyncio.run(serve.serve("127.0.0.1", cloud_browser=enabled))
    assert bind.await_count == listener.wait_closed.await_count == int(enabled)
    login.launch.assert_not_called()


@pytest.mark.skipif(os.name != "posix", reason="Linux socket permissions")
def test_socket_directory_must_be_private(login, monkeypatch):
    root = login.runtime.root
    root.chmod(0o750)
    monkeypatch.setattr(console, "SOCKET", root / "operator.sock")
    bind = AsyncMock()
    monkeypatch.setattr(asyncio, "start_unix_server", bind)

    async def exercise():
        async with console.login_console(login.runtime):
            pytest.fail("Unexpected public login console")

    with pytest.raises(ValueError, match="private"):
        asyncio.run(exercise())
    bind.assert_not_called()


def test_terminal_refuses_redirects(monkeypatch):
    monkeypatch.setattr(console.sys, "stdin", SimpleNamespace(isatty=lambda: False))
    with pytest.raises(SystemExit, match="交互终端"):
        console.main()


def test_terminal_geometry_uses_blank_placeholder_only():
    image = BytesIO()
    Image.new("L", (100, 100), color=255).save(image, "PNG")
    frame = console.render_qr(image.getvalue(), os.terminal_size((90, 47)))
    assert len(frame.splitlines()) == 44
    with pytest.raises(ValueError, match="Terminal too small"):
        console.render_qr(image.getvalue(), os.terminal_size((60, 20)))
