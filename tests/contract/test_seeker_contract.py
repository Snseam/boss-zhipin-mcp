"""Contract tests for the boss-seeker MCP server, demo isolation, docs, and Skill."""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys

import yaml
from fastmcp import Client
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from boss_zhipin_mcp.seeker_server import SeekerServer
from tests.support import ROOT


def test_seeker_docs_list_all_registered_tools_once(tmp_path):
    server = SeekerServer(tmp_path)

    async def discover():
        async with Client(server.mcp) as client:
            return [tool.name for tool in await client.list_tools()]

    doc = (ROOT / "docs/seeker-tools.md").read_text(encoding="utf-8")
    documented = re.findall(r"^\|\s*`(boss_seeker_[a-z_]+)`\s*\|", doc, re.MULTILINE)
    registered = asyncio.run(discover())
    assert len(documented) == 19
    assert sorted(documented) == sorted(registered)


def test_seeker_skill_paths_modules_and_tool_names(tmp_path):
    folder = ROOT / ".claude/skills/boss-seeker"
    entry = folder / "SKILL.md"
    skill = entry.read_text(encoding="utf-8")
    assert yaml.safe_load(skill.split("---", 2)[1])["name"] == folder.name
    assert entry.stat().st_size < 2500
    alias = ROOT / ".agents/skills/boss-seeker"
    assert (alias / "SKILL.md").samefile(entry)
    modules = re.findall(r"\((references/[^)]+)\)", skill)
    assert len(modules) == 4
    for module in modules:
        assert (folder / module).samefile(alias / module)
        assert (folder / module).stat().st_size > 0

    server = SeekerServer(tmp_path)

    async def check():
        async with Client(server.mcp) as client:
            tools = {tool.name for tool in await client.list_tools()}
            sources = [entry, *folder.glob("references/*.txt")]
            text = "\n".join(path.read_text(encoding="utf-8") for path in sources)
            names = set(re.findall(r"\bboss_seeker_[a-z_]+\b", text))
            assert "boss_seeker_clear_jobs" in names
            assert "boss_seeker_reply_chat" in names
            assert names <= tools

    asyncio.run(check())


def test_seeker_tool_annotations_and_server_defers_drivers(tmp_path):
    server = SeekerServer(tmp_path)

    async def inspect():
        async with Client(server.mcp) as client:
            tools = {
                tool.name: tool.model_dump(by_alias=True)
                for tool in await client.list_tools()
            }
            assert len(tools) == 19
            for name, spec in tools.items():
                hints = spec["annotations"]
                assert "self" not in spec["inputSchema"]["properties"]
                if name in {
                    "boss_seeker_status",
                    "boss_seeker_query_jobs",
                    "boss_seeker_query_chats",
                    "boss_seeker_export_report",
                }:
                    assert hints["readOnlyHint"] and not hints["openWorldHint"]
                else:
                    assert not hints["readOnlyHint"]
            for name in ("boss_seeker_greet_job", "boss_seeker_reply_chat"):
                hints = tools[name]["annotations"]
                assert (
                    hints["openWorldHint"]
                    and not hints["idempotentHint"]
                    and hints["destructiveHint"]
                )
            assert tools["boss_seeker_clear_jobs"]["annotations"]["destructiveHint"]

    asyncio.run(inspect())

    code = (
        f"import sys; sys.path.insert(0, {str(ROOT / 'src')!r}); "
        "from boss_zhipin_mcp.seeker_server import SeekerServer; "
        "assert 'playwright' not in sys.modules; "
        "assert 'patchright' not in sys.modules; "
        "assert 'PIL' not in sys.modules"
    )
    subprocess.run([sys.executable, "-IB", "-c", code], check=True, timeout=30)


def test_seeker_demo_isolated_and_read_only(tmp_path):
    program = """
import runpy, sys
sys.argv = [sys.argv[1], '--role', 'seeker']
runpy.run_path(sys.argv[0], run_name='__main__')
"""
    blocked = (
        "playwright",
        "patchright",
        "pyzbar",
        "anthropic",
        "boss_zhipin_mcp.config",
        "boss_zhipin_mcp.browser",
        "boss_zhipin_mcp.runtime",
        "boss_zhipin_mcp.seeker_runtime",
        "boss_zhipin_mcp.seeker_server",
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
    assert "AI Agent 工程师" in result.stdout and "待人工接管" in result.stdout
    assert not list(tmp_path.iterdir())


def test_seeker_demo_stdio_contract(tmp_path):
    params = StdioServerParameters(
        command=sys.executable,
        args=["-IB", str(ROOT / "demo.py"), "--role", "seeker", "--stdio"],
        cwd=str(tmp_path),
    )

    async def exercise():
        async with stdio_client(params) as streams, ClientSession(*streams) as client:
            info = (await client.initialize()).server_info
            assert info.name == "boss-seeker-demo"
            tools = (await client.list_tools()).tools
            assert {t.name for t in tools} == {
                "boss_seeker_status",
                "boss_seeker_query_jobs",
                "boss_seeker_query_chats",
            }
            assert all(
                t.model_dump(by_alias=True)["annotations"]["readOnlyHint"]
                for t in tools
            )
            status = json.loads(
                (await client.call_tool("boss_seeker_status", {})).content[0].text
            )
            assert status["demo"] and status["total"] == 3
            assert status["human_takeover_chats"] == 1
            delta = json.loads(
                (
                    await client.call_tool(
                        "boss_seeker_query_jobs", {"since": status["demo_baseline"]}
                    )
                )
                .content[0]
                .text
            )
            assert (
                delta[0]["count"] == 2 and delta[0]["next_cursor"] == status["cursor"]
            )
            chats = json.loads(
                (
                    await client.call_tool(
                        "boss_seeker_query_chats", {"requires_human": True}
                    )
                )
                .content[0]
                .text
            )
            assert len(chats) == 1 and chats[0]["category"] == "interview_invite"

    asyncio.run(exercise())


def test_seeker_example_profile_is_valid():
    from boss_zhipin_mcp.diagnostics import valid_seeker_profile

    data = yaml.safe_load(
        (ROOT / "examples/seeker_profile.example.yaml").read_text(encoding="utf-8")
    )
    assert valid_seeker_profile(data)
