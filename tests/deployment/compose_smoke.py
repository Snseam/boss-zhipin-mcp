"""Opt-in integration tests: uv run --locked pytest tests/deployment/compose_smoke.py"""

import asyncio
import http.client
import os
import secrets
import subprocess

import pytest
from fastmcp import Client

from tests.support import ROOT


@pytest.fixture(scope="module")
def compose():
    project = "mcp-test-" + secrets.token_hex(8)
    command = ["docker", "compose", "-p", project, "-f", str(ROOT / "compose.yaml")]

    def run(*args):
        return subprocess.run(
            [*command, *args],
            env={
                **os.environ,
                "BOSS_DOCKER_DATA": "data",
                "COMPOSE_DISABLE_ENV_FILE": "1",
            },
            text=True,
            stdout=subprocess.PIPE,
            timeout=600,
            check=True,
        ).stdout.strip()

    try:
        run("up", "--build", "-d", "--wait", "--wait-timeout", "60")
        assert run("port", "mcp", "8090") == "127.0.0.1:8090"
        yield run
    finally:
        run("down", "--volumes", "--rmi", "local")


def probe(**headers):
    conn = http.client.HTTPConnection("127.0.0.1", 8090, timeout=5)
    try:
        conn.request("GET", "/healthz", headers=headers)
        response = conn.getresponse()
        return response.status, response.read()
    finally:
        conn.close()


def test_loopback_health_and_isolation(compose):
    assert compose("exec", "-T", "mcp", "id", "-u") == "10001"
    assert probe() == (204, b"")
    assert probe(Host="elsewhere.invalid")[0] == 421
    assert probe(Origin="https://elsewhere.invalid")[0] == 403


def rejected_start(compose, *mount):
    image = compose("images", "-q", "mcp")
    result = subprocess.run(
        ["docker", "run", "--rm", *mount, image],
        capture_output=True,
        timeout=20,
        text=True,
    )
    assert result.returncode == 1, result.stderr
    return result.stderr


@pytest.mark.parametrize("mount", [[], ["--tmpfs", "/data:mode=1777"]])
def test_reject_ephemeral_storage(compose, mount):
    assert "Missing persistent mount" in rejected_start(compose, *mount)


def test_reject_shared_volume(compose):
    container = compose("ps", "-q", "mcp")
    assert "volume is busy" in rejected_start(compose, "--volumes-from", container)


@pytest.mark.parametrize(
    "filename, content, message",
    [
        ("seen_candidates.json", '{"ids":["legacy"]}', "migrate legacy"),
        ("candidates_db.json.tmp", "pending", "Pending database write"),
        ("candidates_db.json", "not JSON", "database:"),
    ],
)
def test_reject_unsafe_data_without_mutation(
    compose, tmp_path, filename, content, message
):
    tmp_path.chmod(0o777)
    existing = tmp_path / filename
    existing.write_text(content, encoding="utf-8")
    assert message in rejected_start(compose, "-v", f"{tmp_path}:/data")
    assert list(tmp_path.iterdir()) == [existing]
    assert existing.read_text(encoding="utf-8") == content


async def query_fixture():
    async with Client("http://127.0.0.1:8090/mcp", timeout=10) as client:
        assert {tool.name for tool in await client.list_tools()} == {
            "boss_pipeline_status",
            "boss_query_db",
            "boss_evaluate_candidate",
            "boss_export_report",
        }
        blocked = await client.call_tool(
            "boss_update_candidate",
            {"expect_id": "fixture", "status": "rejected"},
            raise_on_error=False,
        )
        assert blocked.is_error
        result = await client.call_tool("boss_query_db", {"expect_id": "fixture"})
        assert result.data[0]["expectId"] == "fixture"
        assert result.data[0]["status"] == "new"
        return (await client.call_tool("boss_pipeline_status", {})).data["cursor"]


def test_recreate_preserves_records_and_cursor(compose):
    compose(
        "exec",
        "-T",
        "mcp",
        "python",
        "-I",
        "-c",
        "from boss_zhipin_mcp.storage.candidates import CandidateDB; "
        "CandidateDB('/data/candidates_db.json').bulk_add([{'expectId': 'fixture'}])",
    )
    before = asyncio.run(query_fixture())
    compose("up", "-d", "--force-recreate", "--wait", "--wait-timeout", "60")
    assert asyncio.run(query_fixture()) == before
