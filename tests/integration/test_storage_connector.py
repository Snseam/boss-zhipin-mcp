import asyncio
import hashlib
import json
import time
from unittest.mock import Mock

import httpx2
import pytest

from boss_zhipin_mcp.remote.auth import ClientVerifier
from boss_zhipin_mcp.server import RecruiterServer
from boss_zhipin_mcp.storage import connector
from boss_zhipin_mcp.storage.backend import FileStore
from boss_zhipin_mcp.storage.candidates import CandidateDB
from boss_zhipin_mcp.storage.connector import ROUTE, ConnectorStore, apply_job

KEY = "connector-fixture-" * 3
STORE = "a" * 32
DIGEST = hashlib.sha256(KEY.encode()).hexdigest()


def test_connector_mcp_roundtrip_without_socket(tmp_path, monkeypatch):
    monkeypatch.setenv("BOSS_STORAGE_BACKEND", "connector")
    monkeypatch.setenv("BOSS_STORE_ID", STORE)
    monkeypatch.setenv("BOSS_CONNECTOR_SHA256", DIGEST)
    policy = tmp_path / "test-policy.json"
    reader = "reader-fixture-" * 4
    policy.write_text(
        json.dumps(
            [
                {
                    "client_id": "fixture",
                    "sha256": hashlib.sha256(reader.encode()).hexdigest(),
                    "scopes": ["read", "write"],
                    "expires_at": 4000000000,
                }
            ]
        )
    )
    server = RecruiterServer(tmp_path / "cloud", remote_auth=ClientVerifier(policy))
    device = FileStore(tmp_path / "local" / "candidates_db.json")
    CandidateDB(device).bulk_add([{"expectId": "fixture"}])
    app = server.mcp.http_app(stateless_http=True, json_response=True)

    async def exercise():
        async with (
            app.router.lifespan_context(app),
            httpx2.AsyncClient(
                base_url="https://example.invalid",
                transport=httpx2.ASGITransport(app=app),
                trust_env=False,
            ) as client,
        ):

            async def exchange(**message):
                response = await client.post(
                    ROUTE,
                    headers={"x-boss-connector": KEY},
                    json={"store": STORE, **message},
                )
                assert (
                    response.status_code == 200
                    and response.headers["cache-control"] == "no-store"
                )
                return response.json()

            async def rpc(name, **args):
                response = await client.post(
                    "/mcp",
                    headers={
                        "authorization": f"Bearer {reader}",
                        "accept": "application/json, text/event-stream",
                        "mcp-protocol-version": "2025-11-25",
                    },
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": name, "arguments": args},
                    },
                )
                return response.json()["result"]

            assert (
                await client.post(ROUTE, headers={"x-boss-connector": reader}, json={})
            ).status_code == 401
            assert (
                await client.post(
                    ROUTE, headers={"x-boss-connector": KEY}, json={"store": "wrong"}
                )
            ).status_code == 400
            assert (await rpc("boss_pipeline_status"))["isError"]
            assert await exchange() == {}

            async def run_job(request):
                task = asyncio.create_task(request)
                async with asyncio.timeout(3):
                    while not task.done():
                        job = await exchange()
                        if job:
                            assert await exchange() == {}
                            assert await exchange(id="wrong", status="ok") == {}
                            await exchange(**apply_job(device, STORE, job))
                        await asyncio.sleep(0.001)
                return await task

            status = await run_job(rpc("boss_pipeline_status"))
            assert status["structuredContent"]["total"] == 1
            updated = await run_job(
                rpc("boss_update_candidate", expect_id="fixture", status="viewed")
            )
            assert updated["structuredContent"]["status"] == "success"
            server.runtime.db.store.last_seen = None
            assert (await rpc("boss_pipeline_status"))["isError"]

    asyncio.run(exercise())
    assert CandidateDB(device).get("fixture")["status"] == "viewed"
    assert not (tmp_path / "cloud").exists()


def test_replayed_conflicting_or_expired_job_cannot_overwrite(tmp_path):
    store = FileStore(tmp_path / "data.json")
    job = {
        "id": "fixture",
        "op": "write",
        "store": STORE,
        "expires": time.time() + 10,
        "expected": None,
        "data": connector.encode(b'{"version":2,"candidates":{}}'),
    }
    assert apply_job(store, STORE, job)["status"] == "ok"
    db = CandidateDB(store)
    db.bulk_add([{"expectId": "one"}])
    assert apply_job(store, STORE, job)["status"] == "conflict"
    assert apply_job(store, STORE, {**job, "expires": 0})["status"] == "error"
    assert apply_job(store, "other", job)["status"] == "error"
    assert apply_job(store, STORE, {**job, "op": "shell"})["status"] == "error"
    assert CandidateDB(store).total == 1


def test_missing_reply_and_invalid_receipt_fail_closed(monkeypatch):
    store = ConnectorStore(STORE, DIGEST)
    store.exchange({"store": STORE})
    future = Mock()
    future.result.side_effect = TimeoutError()
    monkeypatch.setattr(connector, "Future", lambda: future)
    with pytest.raises(OSError, match="未知"):
        store.write(b"test", None)
    assert store.exchange({"store": STORE}) == {}
    future.result.side_effect = None
    future.result.return_value = {"status": "ok", "revision": "wrong"}
    with pytest.raises(OSError, match="不一致"):
        store.write(b"test", None)


def test_pairing_does_not_overwrite_marker_or_read_other_directory(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("BOSS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("BOSS_STORE_ID", STORE)
    monkeypatch.setattr(connector.sys, "argv", ["connector", "pair"])
    connector.main()
    connector.check_pair(tmp_path, STORE)
    with pytest.raises(SystemExit):
        connector.main()
    with pytest.raises(ValueError):
        connector.check_pair(tmp_path, "other")


@pytest.mark.parametrize(
    "address",
    [
        "http://example.invalid",
        "https://user@example.invalid",
        "https://example.invalid/?token=bad",
    ],
)
def test_no_insecure_endpoint(tmp_path, monkeypatch, address):
    monkeypatch.setenv("BOSS_CONNECTOR_URL", address)
    with pytest.raises(ValueError):
        connector.connect(tmp_path, STORE)
