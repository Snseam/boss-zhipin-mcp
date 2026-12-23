import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import install
from candidate_db import CandidateDB

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def project(tmp_path, monkeypatch):
    folder = tmp_path / "演示 安装"
    folder.mkdir()
    for source in [*ROOT.glob("*.py"), ROOT / "requirements.txt"]:
        shutil.copy(source, folder)
    monkeypatch.setattr(install, "ROOT", folder)
    monkeypatch.setenv("BOSS_CDP_URL", "https://example.invalid")
    return folder


def script(project, name, *args, code=0):
    result = subprocess.run(
        [sys.executable, "-IB", "-X", "utf8", str(project / name), *args],
        cwd=project.parent,
        check=False,
        capture_output=True,
        encoding="utf-8",
        timeout=30,
    )
    assert result.returncode == code, result.stderr
    return result


@pytest.mark.parametrize("client", install.CLIENTS)
@pytest.mark.parametrize("demo", [True, False])
def test_client_snippet(project, client, demo):
    name = "boss-recruiter-demo" if demo else "boss-recruiter"
    python = install.python_path(project / ".venv")
    text = install.configuration(client, python, demo)
    if client == "codex":
        entry = tomllib.loads(text)["mcp_servers"][name]
    else:
        root = "servers" if client == "vscode-local" else "mcpServers"
        entry = json.loads(text)[root][name]
    assert entry["command"] == str(python)
    assert entry["env"]["NO_PROXY"] == "localhost,127.0.0.1"
    args = (
        [str(project / "demo.py"), "--stdio"] if demo else [str(project / "server.py")]
    )
    assert entry["args"] == args
    if client == "workbuddy":
        assert entry["timeout"] == 300000
    if client.startswith("vscode"):
        assert entry["type"] == "stdio"


def test_incomplete_venv_not_overwritten(project):
    env = project / ".venv"
    env.mkdir()
    marker = env / "keep"
    marker.write_text("keep")
    result = script(project, "install.py", "--demo", code=1)
    assert "虚拟环境" in result.stderr and not result.stdout
    assert list(env.iterdir()) == [marker]


def test_install_no_uv(project, monkeypatch):
    monkeypatch.setattr(install.shutil, "which", lambda _: None)
    calls = []
    original = install.run

    def fake_pip(cmd, **kwargs):
        calls.append(cmd)
        if "pip" not in cmd:
            return original(cmd, **kwargs)
        return None

    monkeypatch.setattr(install, "run", fake_pip)
    python = install.prepare()
    assert python.is_file()
    assert "venv" in calls[0]
    assert calls[-1][:5] == [str(python), "-I", "-m", "pip", "install"]


def test_installer_checks_before_emitting(project, monkeypatch, capsys):
    monkeypatch.setattr(install, "prepare", lambda: Path(sys.executable))
    monkeypatch.setattr(sys, "argv", ["install.py", "--client", "codex"])
    settings = project / ".mcp.json"
    settings.write_bytes(b"existing")
    assert install.main() == 0
    output = capsys.readouterr()
    assert "boss-recruiter" in tomllib.loads(output.out)["mcp_servers"]
    (project / "candidates_db.json").write_text("[broken")
    assert install.main() == 1
    assert not capsys.readouterr().out
    assert settings.read_bytes() == b"existing"


async def check_demo(entry):
    params = StdioServerParameters(**entry)
    async with stdio_client(params) as streams, ClientSession(*streams) as client:
        info = (await client.initialize()).server_info
        assert info.name == "boss-recruiter-demo"
        assert f"v{info.version} " in (ROOT / "README.md").read_text(encoding="utf-8")
        tools = (await client.list_tools()).tools
        assert {tool.name for tool in tools} == {
            "boss_pipeline_status",
            "boss_query_db",
        }
        assert all(
            tool.model_dump(by_alias=True)["annotations"]["readOnlyHint"]
            for tool in tools
        )
        status = await client.call_tool("boss_pipeline_status", {})
        stats = json.loads(status.content[0].text)
        assert stats["demo"] and stats["total"] == 3
        result = await client.call_tool(
            "boss_query_db", {"since": stats["demo_baseline"]}
        )
        head, first, second = json.loads(result.content[0].text)
        assert head["count"] == 2 and head["next_cursor"] == stats["cursor"]
        assert (first["change"], second["change"]) == ("updated", "added")
        denied = await client.call_tool("boss_clear_dedup", {"status": "new"})
        assert denied.model_dump(by_alias=True)["isError"]
        return stats["cursor"]


def test_demo_isolated_and_read_only(project):
    for filename in ("config.py", "browser.py", "scraper.py", "server.py"):
        (project / filename).write_text(
            "raise AssertionError('formal module imported')"
        )
    for filename in (
        "candidates_db.json",
        "seen_candidates.json",
        "search_profile.yaml",
    ):
        (project / filename).write_text("[broken private")
    before = {f.name: f.read_bytes() for f in project.iterdir()}
    output = script(project, "demo.py")
    assert "演示甲" in output.stdout and "private" not in output.stdout + output.stderr
    text = install.configuration("claude-code", Path(sys.executable), True)
    entry = json.loads(text)["mcpServers"]["boss-recruiter-demo"]
    cursor = asyncio.run(check_demo(entry))
    assert cursor != asyncio.run(check_demo(entry))
    assert before == {f.name: f.read_bytes() for f in project.iterdir() if f.is_file()}
    assert not (project / ".boss-checkpoints").exists()


def test_checkpoint_isolated_and_conditional(project):
    db = CandidateDB(str(project / "candidates_db.json"))
    start = db.cursor()
    cmd = "checkpoint.py"
    folder = project / ".boss-checkpoints"
    for name in ("claude-code", "codex"):
        assert json.loads(script(project, cmd, name).stdout) == {"cursor": None}
        script(project, cmd, name, "--save", start)
    db.bulk_add([{"expectId": "private-id", "name": "private"}])
    end = db.cursor()
    script(project, cmd, "codex", "--save", end, "--previous", start)
    script(project, cmd, "codex", "--save", end, "--previous", start, code=1)
    script(project, cmd, "codex", "--save", start, "--previous", end, code=1)
    assert json.loads(script(project, cmd, "codex").stdout)["cursor"] == end
    assert (folder / "codex").read_text() == end
    assert (folder / "claude-code").read_text() == start
    if os.name != "nt":
        assert not (folder / "codex").stat().st_mode & 0o077
    condition = {"status": "new", "expect_ids": None, "before_date": None}
    preview = db.cleanup(**condition, confirmation_token=None)
    db.cleanup(**condition, confirmation_token=preview["confirmation_token"])
    script(project, cmd, "codex", "--save", end, "--previous", end, code=1)
    script(project, cmd, "codex", "--save", db.cursor(), "--previous", end)
    assert (folder / "codex").read_text() == db.cursor()


def test_checkpoint_rejects_bad_input_and_lock(project):
    db = CandidateDB(str(project / "candidates_db.json"))
    for value in ("not-a-cursor", "f" * 32 + ":0", db.cursor()[:-1] + "9"):
        script(project, "checkpoint.py", "codex", "--save", value, code=1)
    folder = project / ".boss-checkpoints"
    assert not list(folder.iterdir())
    lock = folder / "codex.tmp"
    lock.write_text("other process")
    script(project, "checkpoint.py", "codex", "--save", db.cursor(), code=1)
    assert lock.read_text() == "other process"
    damaged = folder / "claude-code"
    damaged.write_bytes(b"\xffprivate")
    result = script(project, "checkpoint.py", "claude-code", code=1)
    assert not result.stdout and "private" not in result.stderr


@pytest.mark.parametrize("document", ["README.md", "docs/mcp-clients.md"])
def test_release_links(document):
    source = ROOT / document
    text = source.read_text(encoding="utf-8")
    for link in re.findall(r"\]\(([^)]+)\)", text):
        if link.startswith(("https://", "http://")):
            continue
        location, _, anchor = link.partition("#")
        target = source.parent / location if location else source
        assert target.is_file(), link
        if anchor:
            headings = re.findall(
                r"^#{1,6} (.+)$", target.read_text(encoding="utf-8"), re.MULTILINE
            )
            assert anchor in {
                title.lower().replace(" ", "-") for title in headings
            }, link


def test_skill_paths_and_modules():
    folder = ROOT / ".claude/skills/boss-recruiter"
    entry = folder / "SKILL.md"
    skill = entry.read_text(encoding="utf-8")
    assert yaml.safe_load(skill.split("---", 2)[1])["name"] == folder.name
    assert entry.stat().st_size < 2500
    alias = ROOT / ".agents/skills/boss-recruiter"
    assert (alias / "SKILL.md").samefile(entry)
    modules = re.findall(r"\((references/[^)]+)\)", skill)
    assert len(modules) == 4
    for module in modules:
        assert (folder / module).samefile(alias / module)
        assert (folder / module).stat().st_size > 0


def test_rc_checkpoint_can_resync_after_restore(project):
    path = project / "candidates_db.json"
    db = CandidateDB(str(path))
    db.bulk_add([{"expectId": "a"}])
    backup = path.read_bytes()
    before = db.cursor()
    db.bulk_add([{"expectId": "b"}])
    later = db.cursor()
    script(project, "checkpoint.py", "codex", "--save", later)
    script(
        project, "checkpoint.py", "codex", "--save", before, "--previous", later, code=1
    )
    path.write_bytes(backup)
    script(
        project,
        "checkpoint.py",
        "codex",
        "--save",
        before,
        "--previous",
        before,
        code=1,
    )
    script(project, "checkpoint.py", "codex", "--save", before, "--previous", later)
    assert (
        json.loads(script(project, "checkpoint.py", "codex").stdout)["cursor"] == before
    )
