import asyncio
import json
import re
import sys

import pytest
from fastmcp import Client
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from boss_zhipin_mcp.storage.candidates import CandidateDB
from tests.support import ROOT, reopen


async def stdio_cleanup(folder, previous=None):
    options = StdioServerParameters(
        command=sys.executable,
        args=["-IB", str(ROOT / "server.py")],
        cwd=str(folder),
        env={"BOSS_DATA_DIR": str(folder)},
    )
    async with stdio_client(options) as streams, ClientSession(*streams) as client:
        info = (await client.initialize()).server_info
        assert info.name == "boss-recruiter"
        assert f"v{info.version} " in (ROOT / "README.md").read_text(encoding="utf-8")
        tools = {
            t.name: t.model_dump(by_alias=True)
            for t in (await client.list_tools()).tools
        }
        assert (
            "confirmation_token"
            in tools["boss_clear_dedup"]["inputSchema"]["properties"]
        )

        async def cleanup(**args):
            response = await client.call_tool("boss_clear_dedup", args)
            assert not response.model_dump(by_alias=True)["isError"]
            return json.loads(response.content[0].text)

        assert (await cleanup())["status"] == "error"
        if previous:
            stale = await cleanup(status="new", confirmation_token=previous)
            assert stale["status"] == "error"
        preview = await cleanup(status="new")
        assert preview["matched"] == 1 and preview["cleared"] == 0
        token = preview["confirmation_token"]
        if previous:
            confirmed = await cleanup(status="new", confirmation_token=token)
            assert confirmed["cleared"] == 1 and confirmed["remaining"] == 2
        return token


def test_stdio_restart_invalidates_preview(app, tmp_path):
    path = app.runtime.root / "candidates_db.json"
    before = path.read_bytes()
    token = asyncio.run(stdio_cleanup(tmp_path))
    assert path.read_bytes() == before
    asyncio.run(stdio_cleanup(tmp_path, token))
    assert not reopen(app).has("c")


@pytest.mark.parametrize(
    "name, args",
    [
        ("boss_query_db", {"limit": 0}),
        ("boss_query_db", {"limit": -1}),
        ("boss_query_db", {"offset": -1}),
        ("boss_query_db", {"expect_id": " "}),
        ("boss_query_db", {"date_from": "2025-02-29"}),
        ("boss_query_db", {"detail": "all"}),
        ("boss_filter_and_score", {"top_n": -1}),
        ("boss_export_report", {"top_n": 0}),
        ("boss_search_candidates", {"keyword": " ", "count": 10}),
        ("boss_search_candidates", {"keyword": "demo", "count": -1}),
        ("boss_multi_search", {"keywords": ["demo", " "]}),
        ("boss_multi_search", {"keywords": []}),
        ("boss_multi_search", {"count_per_keyword": 0}),
        ("boss_update_candidate", {"expect_id": "a", "score": 101}),
        ("boss_update_candidate", {"expect_id": "a", "status": "invalid"}),
    ],
)
def test_invalid_inputs_return_tool_error_before_side_effects(app, name, args):
    async def check():
        async with Client(app.mcp) as client:
            result = await client.call_tool(name, args, raise_on_error=False)
            assert result.is_error

    before = (app.runtime.root / "candidates_db.json").read_bytes()
    asyncio.run(check())
    assert (app.runtime.root / "candidates_db.json").read_bytes() == before
    app.runtime.actions.search.search_candidates.assert_not_called()


def test_mcp_compact_payload(app, tmp_path):
    app.runtime.db = CandidateDB(str(tmp_path / "payload.json"))
    app.runtime.db.bulk_add(
        [
            {
                "expectId": f"mock-{i:03}",
                "name": f"测试{i}",
                "title": "测试工程师",
                "experience": "3年",
                "expectCity": "杭州",
                "education": "本科",
                "salary": "面议",
                "skills": ["测试", "文档"],
                "company": "示例企业",
                "fullText": "仅用于模拟简历材料。" * 60,
                "geekId": "mock",
                "lid": "mock",
                "jid": "mock",
            }
            for i in range(50)
        ],
        "测试",
    )

    async def check():
        async with Client(app.mcp) as client:
            tools = {
                t.name: t.model_dump(by_alias=True) for t in await client.list_tools()
            }
            for name in (
                "boss_query_db",
                "boss_search_candidates",
                "boss_multi_search",
                "boss_filter_and_score",
            ):
                mode = tools[name]["inputSchema"]["properties"]["detail"]
                assert mode["default"] == "compact" and set(mode["enum"]) == {
                    "compact",
                    "full",
                }
            assert tools["boss_query_db"]["annotations"]["readOnlyHint"]
            compact = await client.call_tool("boss_query_db", {})
            full = await client.call_tool("boss_query_db", {"detail": "full"})
            single = await client.call_tool(
                "boss_query_db", {"detail": "full", "expect_id": "mock-046"}
            )
            assert single.data == [full.data[46]]
            assert len(compact.data) == len(full.data) == 50
            assert "fullText" not in str(compact.data)
            small = "".join(item.text for item in compact.content).encode()
            large = "".join(item.text for item in full.content).encode()
            assert b"fullText" not in small and b"fullText" in large
            assert len(small) < len(large) / 10

    asyncio.run(check())


def test_mcp_delta_and_error_contract(app):
    async def check():
        async with Client(app.mcp) as client:
            initial = await client.call_tool("boss_pipeline_status", {})
            cursor = initial.data["cursor"]
            await client.call_tool(
                "boss_update_candidate", {"expect_id": "a", "notes": "secret"}
            )
            result = await client.call_tool("boss_query_db", {"since": cursor})
            assert (
                result.data[0]["count"] == 1 and result.data[1]["change"] == "updated"
            )
            assert "secret" not in str(result.data)
            invalid = await client.call_tool(
                "boss_query_db",
                {"since": cursor, "status": "new"},
                raise_on_error=False,
            )
            assert invalid.is_error and "INVALID_ARGUMENT" in invalid.content[0].text
            app.runtime.actions.search.search_candidates.return_value = [
                {"error": "login_required", "message": "请手动登录"}
            ]
            blocked = await client.call_tool(
                "boss_multi_search", {"keywords": ["demo"]}
            )
            head = blocked.data[0]
            assert (
                head["status"] == "blocked"
                and head["error_code"] == "LOGIN_REQUIRED"
                and head["_partial"]
            )
            assert head["requires_user_action"] and not head["retryable"]

    asyncio.run(check())


def test_readme_lists_registered_tools_once(app):
    async def discover():
        async with Client(app.mcp) as client:
            return [tool.name for tool in await client.list_tools()]

    readme = (ROOT / "docs/tools.md").read_text(encoding="utf-8")
    documented = re.findall(r"^\|\s*`(boss_[a-z_]+)`\s*\|", readme, re.MULTILINE)
    assert len(documented) == 17
    assert sorted(documented) == sorted(asyncio.run(discover()))


def test_mcp_skill_contract(app):
    async def check():
        async with Client(app.mcp) as client:
            tools = {tool.name for tool in await client.list_tools()}
            skill_dir = ROOT / ".claude/skills/boss-recruiter"
            sources = [skill_dir / "SKILL.md", *skill_dir.glob("references/*.txt")]
            skill = "\n".join(path.read_text(encoding="utf-8") for path in sources)
            names = set(re.findall(r"\bboss_[a-z_]+\b", skill))
            assert "boss_clear_dedup" in names and names <= tools
            args = {"status": "new"}
            preview = await client.call_tool("boss_clear_dedup", args)
            assert preview.data["matched"] == 1
            assert reopen(app).has("c")
            args["confirmation_token"] = preview.data["confirmation_token"]
            confirmed = await client.call_tool("boss_clear_dedup", args)
            assert confirmed.data["cleared"] == 1

    asyncio.run(check())
