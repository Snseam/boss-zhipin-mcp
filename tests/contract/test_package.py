import asyncio
import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from fastmcp import Client

import install
from boss_zhipin_mcp import paths
from boss_zhipin_mcp.server import RecruiterServer
from boss_zhipin_mcp.storage.candidates import CandidateDB
from tests.support import ROOT, script


def test_default_data_dir_ignores_working_directory(tmp_path, monkeypatch):
    monkeypatch.delenv("BOSS_DATA_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    assert paths.data_dir() == ROOT
    monkeypatch.setattr(paths, "SOURCE_ROOT", None)
    assert paths.data_dir() == Path.home() / ".boss-zhipin-mcp"


def test_custom_directory_is_shared_only_by_formal_commands(project, monkeypatch):
    data = project.parent / "另一个 目录"
    monkeypatch.setenv("BOSS_DATA_DIR", str(data))
    (project / "candidates_db.json").write_bytes(b"broken")
    (project / "search_profile.yaml").write_bytes(b"invalid: [")
    report = json.loads(script(project, "server.py", "--check").stderr)
    assert report["candidates_in_db"] == 0 and not data.exists()
    db = CandidateDB(str(data / "candidates_db.json"))
    db.bulk_add([{"expectId": "A"}])
    assert (
        json.loads(script(project, "server.py", "--check").stderr)["candidates_in_db"]
        == 1
    )
    script(project, "checkpoint.py", "codex", "--save", db.cursor())
    assert (data / ".boss-checkpoints/codex").read_text() == db.cursor()
    assert not (project / ".boss-checkpoints").exists()
    assert (project / "candidates_db.json").read_bytes() == b"broken"
    assert (project / "search_profile.yaml").read_bytes() == b"invalid: ["
    config = tomllib.loads(install.configuration("codex", sys.executable, False))
    assert config["mcp_servers"]["boss-recruiter"]["env"]["BOSS_DATA_DIR"] == str(data)
    assert "BOSS_DATA_DIR" not in install.configuration("codex", sys.executable, True)


@pytest.mark.parametrize("directory", ["", "relative", "../other"])
def test_invalid_override_does_not_fall_back_to_real_data(
    project, monkeypatch, directory
):
    monkeypatch.setenv("BOSS_DATA_DIR", directory)
    report = json.loads(script(project, "server.py", "--check", code=1).stderr)
    assert report["checks"]["database"]["status"] == "error"
    script(project, "checkpoint.py", "codex", code=1)
    assert not (project / "candidates_db.json").exists()


def test_readonly_demo_does_not_import_formal_modules(tmp_path):
    program = """
import runpy, sys
sys.argv = [sys.argv[1]]
runpy.run_path(sys.argv[0], run_name='__main__')
"""
    blocked = (
        "playwright",
        "pyzbar",
        "anthropic",
        "boss_zhipin_mcp.config",
        "boss_zhipin_mcp.browser",
        "boss_zhipin_mcp.runtime",
    )
    script_text = f"""
import sys
class Block:
    @staticmethod
    def find_spec(fullname, path=None, target=None):
        if fullname in {blocked!r}:
            raise AssertionError(fullname)
sys.meta_path.insert(0, Block)
""" + program
    result = subprocess.run(
        [sys.executable, "-IB", "-X", "utf8", "-c", script_text, str(ROOT / "demo.py")],
        env={**os.environ, "BOSS_DATA_DIR": "relative"},
        cwd=tmp_path,
        capture_output=True,
        timeout=30,
        check=True,
        encoding="utf-8",
    )
    assert "演示甲" in result.stdout and not list(tmp_path.iterdir())


def test_mcp_hints_distinguish_contact_and_local_reads(app):
    async def inspect():
        async with Client(app.mcp) as client:
            tools = {
                tool.name: tool.model_dump(by_alias=True)
                for tool in await client.list_tools()
            }
            assert len(tools) == 17
            for name, spec in tools.items():
                hints = spec["annotations"]
                assert "self" not in spec["inputSchema"]["properties"]
                if name in {
                    "boss_pipeline_status",
                    "boss_query_db",
                    "boss_export_report",
                    "boss_evaluate_candidate",
                }:
                    assert hints["readOnlyHint"] and not hints["openWorldHint"]
                else:
                    assert not hints["readOnlyHint"]
            for name in ("boss_send_greeting", "boss_greet_by_index"):
                hints = tools[name]["annotations"]
                assert hints["openWorldHint"] and not hints["idempotentHint"]
            assert tools["boss_clear_dedup"]["annotations"]["destructiveHint"]

    asyncio.run(inspect())


def test_server_instances_do_not_share_storage_or_locks(tmp_path):
    first = RecruiterServer(tmp_path / "one")
    second = RecruiterServer(tmp_path / "two")
    first.runtime.db.bulk_add([{"expectId": "only-first"}])
    assert first.runtime.page_lock is not second.runtime.page_lock
    assert first.runtime.db.total == 1 and second.runtime.db.total == 0
    assert not (tmp_path / "two").exists()
