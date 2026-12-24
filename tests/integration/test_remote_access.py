import asyncio
import hashlib
import json
import os
from contextlib import asynccontextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx2
import pytest
from fastmcp import FastMCP

from boss_zhipin_mcp.browser.cloud import CloudBrowser
from boss_zhipin_mcp.remote import approval
from boss_zhipin_mcp.remote.access import CONTACT, DELETE, READ_TOOLS
from boss_zhipin_mcp.remote.auth import ClientVerifier
from boss_zhipin_mcp.server import RecruiterServer

READER = "r" * 43
EDITOR = "e" * 43
MANAGER = "m" * 43
OTHER = "o" * 43
ADMIN = ["read", "write", "admin", "browser", "contact"]


def grant(client, token, scopes, expires=4000000000):
    return {
        "client_id": client,
        "sha256": hashlib.sha256(token.encode()).hexdigest(),
        "scopes": scopes,
        "expires_at": expires,
    }


@pytest.fixture
def clients(tmp_path):
    path = tmp_path / "clients.json"
    path.write_text(
        json.dumps(
            [
                grant("reader", READER, ["read"]),
                grant("editor", EDITOR, ["read", "write"]),
                grant("manager", MANAGER, ADMIN),
                grant("other", OTHER, ADMIN),
            ]
        )
    )
    return path


@pytest.fixture
def server(clients):
    app = RecruiterServer(
        clients.parent, remote_auth=ClientVerifier(clients), cloud_browser=True
    )
    app.runtime.db.bulk_add([{"expectId": "fixture"}])
    return app


@asynccontextmanager
async def transport(server, scheme="https"):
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
            base_url=f"{scheme}://example.invalid",
            transport=httpx2.ASGITransport(app=app),
            trust_env=False,
            headers={
                "accept": "application/json, text/event-stream",
                "mcp-protocol-version": "2025-11-25",
            },
        ) as client,
    ):
        yield client


async def rpc(client, token, tool=None, **arguments):
    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    if tool:
        payload.update(
            method="tools/call", params={"name": tool, "arguments": arguments}
        )
    headers = {"authorization": f"Bearer {token}"} if token else {}
    return await client.post("/mcp", headers=headers, json=payload)


def result(response):
    assert response.status_code == 200
    return response.json()["result"]


async def names(client, token):
    return {t["name"] for t in result(await rpc(client, token))["tools"]}


def test_transport_and_credential_failures(server, caplog):
    async def exercise():
        async with transport(server, "http") as client:
            assert (await rpc(client, READER)).status_code == 403
        async with transport(server) as client:
            for token in (None, "missing", "x" * 43):
                assert (await rpc(client, token)).status_code == 401
            duplicates = [("authorization", f"Bearer {t}") for t in (MANAGER, READER)]
            assert (await client.post("/mcp", headers=duplicates)).status_code == 400
            assert (await client.post("/mcp?token=invalid")).status_code == 400
            response = await client.post(
                "/mcp", headers={"origin": "https://example.invalid"}
            )
            assert response.status_code == 403

    asyncio.run(exercise())
    assert MANAGER not in caplog.text and READER not in caplog.text


def test_revoke_rotate_expire_and_fail_closed(server, clients):
    async def exercise():
        async with transport(server) as client:
            assert await names(client, READER) == READ_TOOLS
            clients.write_text(json.dumps([grant("reader", OTHER, ["read"])]))
            assert (await rpc(client, READER)).status_code == 401
            assert await names(client, OTHER) == READ_TOOLS
            clients.write_text(
                json.dumps([grant("reader", OTHER, ["read"], expires=1)])
            )
            assert (await rpc(client, OTHER)).status_code == 401
            clients.write_text("not a policy")
            assert (await rpc(client, OTHER)).status_code == 401
            clients.rename(clients.with_suffix(".disabled"))
            assert (await rpc(client, OTHER)).status_code == 401

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "changed",
    [
        {"client_id": "reader"},
        {"sha256": hashlib.sha256(READER.encode()).hexdigest()},
        {"scopes": ["*"]},
        {"sha256": "plaintext"},
        {"token": "sensitive"},
    ],
)
def test_malformed_policy_does_not_leak(clients, changed):
    grants = json.loads(clients.read_text())
    grants[1].update(changed)
    clients.write_text(json.dumps(grants))
    with pytest.raises(ValueError) as exc:
        ClientVerifier(clients)
    assert "sensitive" not in str(exc.value) and "plaintext" not in str(exc.value)


def test_list_and_call_use_same_policy(server):
    async def exercise():
        async with transport(server) as client:
            assert await names(client, EDITOR) == READ_TOOLS | {
                "boss_update_candidate",
                "boss_filter_and_score",
            }
            tools = await names(client, MANAGER)
            assert {CONTACT, DELETE, "boss_search_candidates"} <= tools
            for name in [
                "boss_login",
                "boss_debug_page",
                "boss_reload",
                "boss_send_greeting",
                "boss_view_by_index",
            ]:
                assert name not in tools
                assert result(await rpc(client, MANAGER, name))["isError"]
            args = {"expect_id": "fixture", "status": "rejected"}
            assert result(await rpc(client, READER, "boss_update_candidate", **args))[
                "isError"
            ]
            assert server.runtime.db.get("fixture")["status"] == "new"
            assert not result(
                await rpc(client, EDITOR, "boss_update_candidate", **args)
            ).get("isError")
            assert server.runtime.db.get("fixture")["status"] == "rejected"
            assert result(await rpc(client, EDITOR, DELETE, status="rejected"))[
                "isError"
            ]

    asyncio.run(exercise())


def test_browser_requires_cloud_mode_and_manual_login(server, clients, monkeypatch):
    local = RecruiterServer(clients.parent, remote_auth=ClientVerifier(clients))
    launch = AsyncMock(side_effect=AssertionError("No browser startup allowed"))
    monkeypatch.setattr("boss_zhipin_mcp.browser.session.BossBrowser.launch", launch)

    async def exercise():
        async with transport(local) as client:
            assert CONTACT not in await names(client, MANAGER)
            assert result(
                await rpc(
                    client, MANAGER, "boss_view_by_expect_id", expect_id="fixture"
                )
            )["isError"]
        async with transport(server) as client:
            outcome = result(
                await rpc(
                    client, MANAGER, "boss_view_by_expect_id", expect_id="fixture"
                )
            )
            assert "扫码登录" in str(outcome)

    asyncio.run(exercise())
    launch.assert_not_called()


async def decide(approvals, decision=b"approve\n"):
    request = approvals.pending["manager"]
    reader = asyncio.StreamReader()
    reader.feed_data(request.request_id.encode() + b"\n" + decision)
    writer = SimpleNamespace(write=Mock(), drain=AsyncMock(), close=Mock())
    await approvals.operator(reader, writer)
    return json.loads(writer.write.call_args_list[0].args[0])


def test_delete_requires_own_preview_and_separate_operator(server):
    async def exercise():
        async with transport(server) as client:
            preview = result(await rpc(client, MANAGER, DELETE, status="new"))[
                "structuredContent"
            ]
            args = {
                "status": "new",
                "confirmation_token": preview["confirmation_token"],
            }
            assert result(await rpc(client, OTHER, DELETE, **args))["isError"]
            changed = {**args, "status": "rejected"}
            assert result(await rpc(client, MANAGER, DELETE, **changed))["isError"]
            assert not server.access.approvals.pending
            pending = result(await rpc(client, MANAGER, DELETE, **args))
            assert pending["isError"] and server.runtime.db.total == 1
            assert (
                server.access.approvals.pending["manager"].request_id
                in pending["content"][0]["text"]
            )
            summary = await decide(server.access.approvals)
            assert summary == {
                "tool": DELETE,
                "client": "manager",
                "arguments": {"status": "new"},
                "matched": 1,
            }
            assert (
                result(await rpc(client, MANAGER, DELETE, **args))["structuredContent"][
                    "cleared"
                ]
                == 1
            )
            assert result(await rpc(client, MANAGER, DELETE, **args))["isError"]

    asyncio.run(exercise())


def test_contact_is_bound_to_request_and_consumed_before_unknown(server):
    contact = AsyncMock(return_value={"status": "unknown"})
    server.runtime.browser = Mock(
        spec=CloudBrowser, is_alive=True, login_epoch=object()
    )
    server.runtime.actions = SimpleNamespace(
        contact=SimpleNamespace(greet_by_index=contact)
    )
    approvals = server.access.approvals

    async def exercise():
        async with transport(server) as client:
            args = {"index": 0, "expect_id": "fixture", "message": "fixture only"}
            assert result(await rpc(client, MANAGER, CONTACT, **args))["isError"]
            await decide(approvals, b"reject\n")
            assert not approvals.pending
            assert result(await rpc(client, MANAGER, CONTACT, **args))["isError"]
            await decide(approvals)
            args["expect_id"] = "different"
            assert result(await rpc(client, MANAGER, CONTACT, **args))["isError"]
            await decide(approvals)
            server.runtime.browser.login_epoch = object()
            assert result(await rpc(client, MANAGER, CONTACT, **args))["isError"]
            contact.assert_not_called()
            await decide(approvals)
            outcome = result(await rpc(client, MANAGER, CONTACT, **args))
            assert outcome["structuredContent"]["status"] == "unknown"
            assert result(await rpc(client, MANAGER, CONTACT, **args))["isError"]

    asyncio.run(exercise())
    contact.assert_awaited_once()


def test_rotation_invalidates_an_approved_delete(server, clients):
    async def exercise():
        async with transport(server) as client:
            preview = result(await rpc(client, MANAGER, DELETE, status="new"))[
                "structuredContent"
            ]
            args = {
                "status": "new",
                "confirmation_token": preview["confirmation_token"],
            }
            assert result(await rpc(client, MANAGER, DELETE, **args))["isError"]
            await decide(server.access.approvals)
            clients.write_text(json.dumps([grant("manager", OTHER, ADMIN)]))
            assert (await rpc(client, MANAGER, DELETE, **args)).status_code == 401
            assert result(await rpc(client, OTHER, DELETE, **args))["isError"]
            assert server.runtime.db.total == 1

    asyncio.run(exercise())


@pytest.mark.parametrize("scope", ["read", "browser", "contact", "admin", "write"])
def test_no_implicit_privilege_escalation(server, clients, scope):
    scopes = [s for s in ADMIN if s != scope]
    clients.write_text(json.dumps([grant("manager", MANAGER, scopes)]))

    async def exercise():
        async with transport(server) as client:
            tools = await names(client, MANAGER)
            if scope in ("read", "browser", "contact"):
                assert CONTACT not in tools
            if scope in ("read", "write", "admin"):
                assert DELETE not in tools
                assert result(await rpc(client, MANAGER, DELETE, status="new"))[
                    "isError"
                ]
            if scope in ("read", "write", "browser"):
                assert "boss_search_candidates" not in tools

    asyncio.run(exercise())


def test_expired_approval_cannot_execute(server, monkeypatch):
    approvals = server.access.approvals

    async def exercise():
        async with transport(server) as client:
            preview = result(await rpc(client, MANAGER, DELETE, status="new"))[
                "structuredContent"
            ]
            args = {
                "status": "new",
                "confirmation_token": preview["confirmation_token"],
            }
            assert result(await rpc(client, MANAGER, DELETE, **args))["isError"]
            await decide(approvals)
            deadline = approvals.pending["manager"].deadline
            monkeypatch.setattr(approval, "monotonic", lambda: deadline)
            assert result(await rpc(client, MANAGER, DELETE, **args))["isError"]
            assert server.runtime.db.total == 1

    asyncio.run(exercise())


@pytest.mark.skipif(os.name != "posix", reason="Linux container entry point")
def test_remote_entrypoint_requires_tls_and_uses_stateless_mcp(clients, monkeypatch):
    from deploy.docker import serve

    root = clients.parent
    monkeypatch.setattr(serve, "ACCESS", root)
    monkeypatch.setattr(serve, "DATA", root)
    monkeypatch.setattr(approval, "SOCKET", root / "private/operator.sock")
    with pytest.raises(ValueError, match="hostname"):
        serve.tls_options("*.invalid")
    with pytest.raises(ValueError, match="cert.pem"):
        serve.tls_options("example.invalid")
    (root / "cert.pem").touch()
    (root / "key.pem").touch()
    listener = SimpleNamespace(close=Mock(), wait_closed=AsyncMock())
    monkeypatch.setattr(asyncio, "start_unix_server", AsyncMock(return_value=listener))

    async def inspect(server, **options):
        assert isinstance(server.auth, ClientVerifier)
        assert options["stateless_http"] and options["allowed_hosts"] == [
            "example.invalid"
        ]
        assert options["uvicorn_config"]["ssl_keyfile"] == str(root / "key.pem")
        assert not options["uvicorn_config"]["proxy_headers"]

    monkeypatch.setattr(FastMCP, "run_async", inspect)
    asyncio.run(
        serve.serve("127.0.0.1", cloud_browser=False, remote_host="example.invalid")
    )
    listener.close.assert_called_once()


@pytest.mark.skipif(os.name != "posix", reason="Linux container entry point")
@pytest.mark.parametrize("bad_certificate", [False, True])
def test_healthcheck_validates_tls_locally_without_bearer(monkeypatch, bad_certificate):
    from deploy.docker import serve

    connection = Mock()
    connection.getresponse.return_value.status = 204
    context = Mock(verify_flags=0)
    if bad_certificate:
        context.wrap_socket.side_effect = serve.ssl.SSLCertVerificationError()
    raw = Mock()

    dial = Mock(return_value=nullcontext(raw))
    monkeypatch.setattr(serve.socket, "create_connection", dial)
    monkeypatch.setattr(
        serve.http.client, "HTTPConnection", Mock(return_value=connection)
    )
    monkeypatch.setattr(serve.ssl, "create_default_context", Mock(return_value=context))
    assert serve.healthcheck("example.invalid") == int(bad_certificate)
    dial.assert_called_once_with(("127.0.0.1", 8090), timeout=3)
    context.wrap_socket.assert_called_once_with(raw, server_hostname="example.invalid")
    if bad_certificate:
        connection.request.assert_not_called()
    else:
        connection.request.assert_called_once_with("GET", "/healthz")
    connection.close.assert_called_once()


def test_approval_cli_rejects_redirection(monkeypatch):
    monkeypatch.setattr(approval.sys, "argv", ["approval", "0" * 24])
    monkeypatch.setattr(approval.sys, "stdin", SimpleNamespace(isatty=lambda: False))
    with pytest.raises(SystemExit, match="交互终端"):
        approval.main()
