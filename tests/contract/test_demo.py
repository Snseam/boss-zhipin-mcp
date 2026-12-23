import asyncio
import json
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import install
from tests.support import ROOT, script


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
    package = project / "src/boss_zhipin_mcp"
    for filename in (
        "config.py",
        "browser/session.py",
        "browser/search.py",
        "server.py",
    ):
        (package / filename).write_text(
            "raise AssertionError('formal module imported')"
        )
    for filename in (
        "candidates_db.json",
        "seen_candidates.json",
        "search_profile.yaml",
    ):
        (project / filename).write_text("[broken private")
    before = {f.name: f.read_bytes() for f in project.iterdir() if f.is_file()}
    output = script(project, "demo.py")
    assert "演示甲" in output.stdout and "private" not in output.stdout + output.stderr
    text = install.configuration("claude-code", Path(sys.executable), True)
    entry = json.loads(text)["mcpServers"]["boss-recruiter-demo"]
    cursor = asyncio.run(check_demo(entry))
    assert cursor != asyncio.run(check_demo(entry))
    assert before == {f.name: f.read_bytes() for f in project.iterdir() if f.is_file()}
    assert not (project / ".boss-checkpoints").exists()
