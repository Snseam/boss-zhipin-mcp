"""Integration tests for Patchright managed launch, SeekerServer, Phase 2 chat, and isolation."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
import tomllib
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx2
import pytest
from patchright.async_api import Error as PatchrightError

import install
from boss_zhipin_mcp import diagnostics
from boss_zhipin_mcp.browser import seeker_contact, seeker_page, seeker_search, session
from boss_zhipin_mcp.browser.session import BossBrowser
from boss_zhipin_mcp.remote.access import SEEKER_DELETE, SEEKER_READ_TOOLS
from boss_zhipin_mcp.remote.auth import ClientVerifier
from boss_zhipin_mcp.seeker_runtime import _float_setting, _int_setting
from boss_zhipin_mcp.seeker_server import SeekerServer
from boss_zhipin_mcp.storage.jobs import JobDB
from tests.support import call, mock_page, script


@pytest.fixture
def seeker_app(tmp_path, monkeypatch):
    monkeypatch.setenv("BOSS_DATA_DIR", str(tmp_path))
    server = SeekerServer(tmp_path)
    db = server.runtime.db
    db.bulk_add(
        [
            {
                "encryptJobId": "job-a",
                "securityId": "sec-a",
                "lid": "lid-a",
                "jobUrl": "https://www.zhipin.com/job_detail/job-a.html",
                "jobName": "AI Agent 工程师",
                "brandName": "星海科技",
                "salaryDesc": "30-45K",
                "salaryMinK": 30,
                "salaryMaxK": 45,
                "cityName": "上海",
                "activeTimeDesc": "刚刚活跃",
                "bossName": "林女士",
                "skills": ["Python", "LLM"],
            },
            {
                "encryptJobId": "job-b",
                "jobName": "Python 工程师",
                "brandName": "云帆科技",
                "salaryDesc": "25-35K",
                "salaryMinK": 25,
                "salaryMaxK": 35,
                "cityName": "杭州",
                "activeTimeDesc": "今日活跃",
                "bossName": "陈经理",
            },
        ],
        source_keyword="AI",
    )
    db.update("job-b", status="greeted")
    server.runtime.browser = SimpleNamespace(
        is_alive=True, check_and_screenshot_verification=AsyncMock(return_value=None)
    )
    server.runtime.actions = SimpleNamespace(search=AsyncMock(), contact=AsyncMock())
    return server


def test_patchright_replaces_managed_launch_even_when_chrome_exists(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("BOSS_CDP_URL", raising=False)
    monkeypatch.delenv("BOSS_SEEKER_CDP_URL", raising=False)
    monkeypatch.delenv("BOSS_CHROME_PATH", raising=False)
    monkeypatch.setattr(session, "probe_cdp", lambda *_: None)
    # Even when system Chrome is present, managed launch must go straight to Patchright.
    monkeypatch.setattr(session, "find_system_chrome", lambda: "/usr/bin/google-chrome")

    page = SimpleNamespace(url="about:blank", is_closed=lambda: False)
    context = SimpleNamespace(
        pages=[page],
        new_page=AsyncMock(return_value=page),
        cookies=AsyncMock(return_value=[{"domain": ".zhipin.com", "name": "wt2"}]),
        add_cookies=AsyncMock(),
        close=AsyncMock(),
        browser=None,
    )
    launch_ctx = AsyncMock(side_effect=[PatchrightError("no chrome"), context])
    patchright_driver = SimpleNamespace(
        chromium=SimpleNamespace(launch_persistent_context=launch_ctx),
        stop=AsyncMock(),
    )
    pw_mock = Mock(
        side_effect=AssertionError("Playwright must not be used for managed launch")
    )
    monkeypatch.setattr(session, "async_playwright", pw_mock)
    monkeypatch.setattr(
        session,
        "async_patchright",
        lambda: SimpleNamespace(start=AsyncMock(return_value=patchright_driver)),
    )

    browser = BossBrowser(tmp_path / "seeker", role="seeker")
    asyncio.run(browser.launch())
    assert browser.driver_name == "patchright"
    assert browser.connection_mode == "patchright_chromium"
    assert launch_ctx.await_count == 2
    assert launch_ctx.await_args_list[0].kwargs["channel"] == "chrome"
    assert launch_ctx.await_args_list[0].kwargs["no_viewport"] is True
    assert "channel" not in launch_ctx.await_args_list[1].kwargs

    asyncio.run(browser.close())
    context.close.assert_awaited_once()
    patchright_driver.stop.assert_awaited_once()
    assert (tmp_path / "seeker/cookies/boss_cookies.json").is_file()


def test_managed_launch_fails_closed_when_patchright_missing(tmp_path, monkeypatch):
    monkeypatch.delenv("BOSS_CDP_URL", raising=False)
    monkeypatch.delenv("BOSS_SEEKER_CDP_URL", raising=False)
    monkeypatch.setattr(session, "probe_cdp", lambda *_: None)
    monkeypatch.setattr(session, "async_patchright", None)

    browser = BossBrowser(tmp_path / "seeker", role="seeker")
    with pytest.raises(RuntimeError, match="Patchright"):
        asyncio.run(browser.launch())


def test_seeker_browser_detects_recruiter_role_mismatch(tmp_path):
    browser = BossBrowser(tmp_path / "seeker", role="seeker")
    page = mock_page()
    page.is_closed = lambda: False
    page.url = "https://www.zhipin.com/web/boss/recommend"
    page.evaluate.return_value = False
    browser._page = page
    browser._context = SimpleNamespace(pages=[page])

    result = asyncio.run(browser.login(poll_interval=0.01, max_polls=1))
    assert result["error"] == "role_mismatch" and "切换身份" in result["message"]

    controller = seeker_page.SeekerPage(browser)
    blocker = asyncio.run(controller._page_blocker(page))
    assert blocker["error"] == "role_mismatch"


def test_seeker_search_recommend_view_draft_and_greet_guards(seeker_app):
    seeker_app.runtime.actions.search.search_jobs.return_value = (
        [
            {
                "encryptJobId": "job-new",
                "jobName": "大模型工程师",
                "brandName": "新星科技",
                "salaryDesc": "35-50K",
                "salaryMinK": 35,
                "salaryMaxK": 50,
                "cityName": "上海",
                "activeTimeDesc": "刚刚活跃",
                "source": "search",
            }
        ],
        ["salary"],
    )
    res = call(
        seeker_app.tools["boss_seeker_search_jobs"],
        keyword="大模型",
        city="上海",
        salary="custom-range",
    )
    assert res[0]["new"] == 1 and res[0]["unapplied_filters"] == ["salary"]
    assert seeker_app.runtime.db.has("job-new")

    # Draft greeting locally (never invokes browser contact).
    draft = call(seeker_app.tools["boss_seeker_draft_greeting"], encrypt_job_id="job-a")
    assert draft["status"] == "draft_saved" and draft["sent"] is False
    seeker_app.runtime.actions.contact.greet_job.assert_not_called()

    # Greet refuses already-greeted job without touching browser.
    blocked = call(seeker_app.tools["boss_seeker_greet_job"], encrypt_job_id="job-b")
    assert blocked["error_code"] == "INVALID_ARGUMENT"
    seeker_app.runtime.actions.contact.greet_job.assert_not_called()

    # Greet blocks outgoing phone/WeChat/email before touching browser.
    privacy_greet = call(
        seeker_app.tools["boss_seeker_greet_job"],
        encrypt_job_id="job-a",
        message="您好，我电话 138-1234-5678",
    )
    assert privacy_greet["error_code"] == "HUMAN_TAKEOVER_REQUIRED"
    seeker_app.runtime.actions.contact.greet_job.assert_not_called()

    # Greet returns CONTACT_UNCONFIRMED on unknown without mutating status to greeted.
    seeker_app.runtime.actions.contact.greet_job.return_value = {"status": "unknown"}
    outcome = call(
        seeker_app.tools["boss_seeker_greet_job"],
        encrypt_job_id="job-a",
        message="您好，想进一步了解岗位",
    )
    assert outcome["error_code"] == "CONTACT_UNCONFIRMED"
    assert seeker_app.runtime.db.get("job-a")["status"] == "new"


def test_phase2_inbox_sync_draft_and_human_takeover_gate(seeker_app):
    seeker_app.runtime.actions.contact.sync_chats.return_value = [
        {
            "chatId": "chat-interview",
            "encryptJobId": "job-a",
            "bossName": "林女士",
            "brandName": "星海科技",
            "jobName": "AI Agent 工程师",
            "lastMessage": "您好，方便明天下午2点视频面试吗？",
            "lastMessageFrom": "hr",
            "lastMessageTime": "10:20",
            "unreadCount": 1,
            "category": "interview_invite",
            "requiresHuman": True,
            "humanReasons": ["涉及预约或确认面试/笔试"],
        },
        {
            "chatId": "chat-routine",
            "encryptJobId": "job-b",
            "bossName": "陈经理",
            "brandName": "云帆科技",
            "jobName": "Python 工程师",
            "lastMessage": "您好，有兴趣了解下我们团队吗？",
            "lastMessageFrom": "hr",
            "lastMessageTime": "10:25",
            "unreadCount": 1,
            "category": "greeting",
            "requiresHuman": False,
            "humanReasons": [],
        },
    ]
    synced = call(seeker_app.tools["boss_seeker_sync_chats"])
    assert synced["status"] == "success" and synced["human_takeover_count"] == 1
    assert seeker_app.runtime.db.get("job-a")["status"] == "replied"

    # Draft reply saves locally and warns about human takeover.
    drafted = call(
        seeker_app.tools["boss_seeker_draft_reply"], chat_id="chat-interview"
    )
    assert drafted["sent"] is False and drafted["requires_human"] is True

    # Sending reply to an interview thread is blocked BEFORE calling browser.
    gated = call(
        seeker_app.tools["boss_seeker_reply_chat"],
        chat_id="chat-interview",
        message="好的，没问题",
    )
    assert (
        gated["status"] == "blocked"
        and gated["error_code"] == "HUMAN_TAKEOVER_REQUIRED"
    )
    seeker_app.runtime.actions.contact.reply_chat.assert_not_called()

    # Sending privacy info on a routine thread is also blocked BEFORE calling browser.
    privacy_gated = call(
        seeker_app.tools["boss_seeker_reply_chat"],
        chat_id="chat-routine",
        message="可以，我手机号是 13900139000",
    )
    assert privacy_gated["error_code"] == "HUMAN_TAKEOVER_REQUIRED"
    seeker_app.runtime.actions.contact.reply_chat.assert_not_called()

    # Safe routine reply reaches browser contact and yields CONTACT_UNCONFIRMED on unknown.
    seeker_app.runtime.actions.contact.reply_chat.return_value = {"status": "unknown"}
    routine = call(
        seeker_app.tools["boss_seeker_reply_chat"],
        chat_id="chat-routine",
        message="您好，很感兴趣，方便介绍下业务方向吗？",
    )
    assert routine["error_code"] == "CONTACT_UNCONFIRMED"
    seeker_app.runtime.actions.contact.reply_chat.assert_awaited_once()


def test_live_inbox_gate_blocks_multi_bubble_and_system_cards(tmp_path):
    page = mock_page()
    page.on = Mock()
    page.remove_listener = Mock()
    page.url = "https://www.zhipin.com/web/geek/chat"
    page.evaluate.side_effect = [
        None,  # _detect_risk_control
        None,  # _detect_role_mismatch
        1,  # _open_chat_thread click unique match
        None,  # _detect_risk_control after click
        None,  # _detect_role_mismatch after click
        {
            "header": "陈经理 · 云帆科技",
            "messages": [
                {
                    "sender": "hr",
                    "text": "岗位是外包驻场且单休，能接受吗？",
                    "time": "10:00",
                },
                {
                    "sender": "system",
                    "text": "对方请求查看您的附件简历",
                    "hasResumeRequest": True,
                    "time": "10:01",
                },
                {"sender": "hr", "text": "在吗？", "time": "10:02"},
            ],
        },
    ]
    browser = SimpleNamespace(page=page, check_and_screenshot_verification=AsyncMock())
    contact = seeker_contact.JobContact(
        browser, throttle_file=str(tmp_path / "greet.json")
    )
    res = asyncio.run(
        contact.reply_chat(
            "chat-routine",
            "您好，方便介绍下团队吗？",
            expected_boss="陈经理",
            expected_company="云帆科技",
            thread_category="greeting",
        )
    )
    assert res["status"] == "blocked" and res["error"] == "human_takeover_required"
    page.query_selector_all.assert_not_called()


def test_exact_send_button_never_clicks_send_resume():
    resume_btn = SimpleNamespace(
        inner_text=AsyncMock(return_value="发送简历"), click=AsyncMock()
    )
    page = SimpleNamespace(
        query_selector_all=AsyncMock(side_effect=[[SimpleNamespace()], [resume_btn]])
    )
    contact = seeker_contact.JobContact(SimpleNamespace(page=page))
    res = asyncio.run(
        contact._submit_verified_reply(
            page,
            "c1",
            "您好",
            expected_boss="陈经理",
            expected_company="云帆科技",
        )
    )
    assert res["status"] == "error" and "发送" in res["message"]
    resume_btn.click.assert_not_called()

    # Exact URL-decoded query param match avoids prefix collision (123 vs 12345) and handles %7E.
    match = seeker_contact.JobContact._history_url_matches
    assert match(
        "https://www.zhipin.com/wapi/zpchat/geek/historyMsg?gid=abc%7E1", "abc~1"
    )
    assert not match(
        "https://www.zhipin.com/wapi/zpchat/geek/historyMsg?gid=12345", "123"
    )
    assert match(
        "https://www.zhipin.com/wapi/zpchat/geek/historyMsg?encryptBossId=b1", "b1"
    )


def test_seeker_page_detail_welfare_login_query_and_redirect_guards(tmp_path):
    detail = seeker_page.normalize_job_detail(
        {
            "jobInfo": {"postDescription": "完整JD", "showSkills": ["Python", "LLM"]},
            "brandComInfo": {"welfareList": ["双休", "五险一金"]},
            "bossInfo": {"name": "林女士", "activeTimeDesc": "刚刚活跃"},
        }
    )
    assert detail["welfareList"] == ["双休", "五险一金"]
    assert detail["skills"] == ["Python", "LLM"]

    # Searching keyword="login" must not false-positive as a login page.
    page = mock_page()
    page.on = Mock()
    page.remove_listener = Mock()
    page.url = "https://www.zhipin.com/web/geek/jobs?query=login"
    ctrl = seeker_page.SeekerPage(SimpleNamespace(page=page))
    assert asyncio.run(ctrl._is_login_page(page)) is False

    # view_job rejects redirect away from target job detail path.
    page.url = "https://www.zhipin.com/web/geek/jobs"
    page.evaluate.return_value = None
    searcher = seeker_search.JobSearch(
        SimpleNamespace(page=page, random_delay=AsyncMock()),
        throttle_file=str(tmp_path / "s.json"),
    )
    res = asyncio.run(searcher.view_job("job-123"))
    assert res["error"] == "target_mismatch"

    # YAML boolean daily_limit: false must not disable daily quota or cooldown.
    assert _int_setting(False, "UNSET_KEY", 25) == 25
    assert _float_setting(False, "UNSET_KEY", 10.0) == 10.0


def test_seeker_diagnostics_checkpoint_and_installer_isolation(project, monkeypatch):
    data = project.parent / "dual-role-data"
    monkeypatch.setenv("BOSS_DATA_DIR", str(data))
    seeker_dir = data / "seeker"
    seeker_dir.mkdir(parents=True)
    (seeker_dir / "seeker_profile.yaml").write_text(
        "target:\n  titles: ['AI工程师']\n  min_salary_k: 25\n", encoding="utf-8"
    )
    (seeker_dir / "resume.md").write_text("# 简历\nPython LLM", encoding="utf-8")
    db = JobDB(seeker_dir / "jobs_db.json")
    db.bulk_add([{"encryptJobId": "j1", "jobName": "AI"}])

    check = script(project, "server.py", "--role", "seeker", "--check")
    report = json.loads(check.stderr)
    assert report["server"] == "boss-seeker" and report["role"] == "seeker"
    assert (
        report["jobs_in_db"] == 1
        and report["profile_loaded"]
        and report["resume_loaded"]
    )
    assert report["patchright_available"] is True

    script(project, "checkpoint.py", "--role", "seeker", "codex", "--save", db.cursor())
    assert (seeker_dir / ".boss-checkpoints/codex").read_text() == db.cursor()
    assert not (data / ".boss-checkpoints").exists()

    codex_cfg = tomllib.loads(
        install.configuration("codex", sys.executable, False, role="seeker")
    )
    entry = codex_cfg["mcp_servers"]["boss-seeker"]
    assert entry["args"] == [str(project / "server.py"), "--role", "seeker"]
    demo_cfg = json.loads(
        install.configuration("claude-code", sys.executable, True, role="seeker")
    )
    assert demo_cfg["mcpServers"]["boss-seeker-demo"]["args"] == [
        str(project / "demo.py"),
        "--role",
        "seeker",
        "--stdio",
    ]


def test_seeker_remote_access_policy(tmp_path):
    reader_tok = "r" * 43
    manager_tok = "m" * 43
    clients = tmp_path / "clients.json"
    clients.write_text(
        json.dumps(
            [
                {
                    "client_id": "reader",
                    "sha256": hashlib.sha256(reader_tok.encode()).hexdigest(),
                    "scopes": ["read"],
                    "expires_at": 4000000000,
                },
                {
                    "client_id": "manager",
                    "sha256": hashlib.sha256(manager_tok.encode()).hexdigest(),
                    "scopes": ["read", "write", "admin", "browser", "contact"],
                    "expires_at": 4000000000,
                },
            ]
        )
    )
    with pytest.raises(ValueError, match="云端浏览器"):
        SeekerServer(tmp_path, remote_auth=ClientVerifier(clients), cloud_browser=True)
    server = SeekerServer(
        tmp_path, remote_auth=ClientVerifier(clients), cloud_browser=False
    )

    @asynccontextmanager
    async def transport():
        app = server.mcp.http_app(
            stateless_http=True,
            json_response=True,
            host_origin_protection=True,
            allowed_hosts=["example.invalid"],
            allowed_origins=[],
        )
        async with (
            app.router.lifespan_context(app),
            httpx2.AsyncClient(
                base_url="https://example.invalid",
                transport=httpx2.ASGITransport(app=app),
                trust_env=False,
                headers={
                    "accept": "application/json, text/event-stream",
                    "mcp-protocol-version": "2025-11-25",
                },
            ) as client,
        ):
            yield client

    async def exercise():
        async with transport() as client:
            r = await client.post(
                "/mcp",
                headers={"authorization": f"Bearer {reader_tok}"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            )
            assert {t["name"] for t in r.json()["result"]["tools"]} == SEEKER_READ_TOOLS
            m = await client.post(
                "/mcp",
                headers={"authorization": f"Bearer {manager_tok}"},
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            )
            mgr_tools = {t["name"] for t in m.json()["result"]["tools"]}
            assert SEEKER_DELETE in mgr_tools
            assert "boss_seeker_draft_reply" in mgr_tools
            assert "boss_seeker_greet_job" not in mgr_tools
            assert "boss_seeker_login" not in mgr_tools

    asyncio.run(exercise())


def test_diagnostics_seeker_cdp_isolated_from_recruiter_env(monkeypatch):
    monkeypatch.setenv("BOSS_CDP_URL", "http://127.0.0.1:9222")
    monkeypatch.delenv("BOSS_SEEKER_CDP_URL", raising=False)
    assert diagnostics.local_cdp(role="recruiter") == ("127.0.0.1", 9222)
    assert diagnostics.local_cdp(role="seeker") == ("127.0.0.1", 9223)
    monkeypatch.setenv("BOSS_SEEKER_CDP_URL", "http://127.0.0.1:9333")
    assert diagnostics.local_cdp(role="seeker") == ("127.0.0.1", 9333)
