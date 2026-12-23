import argparse
import asyncio
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fastmcp import Client, FastMCP

from candidate_db import CandidateDB
from diagnostics import SERVER_VERSION
from local_reads import register_local_reads


def demo_server(folder):
    db = CandidateDB(str(Path(folder) / "demo.json"))
    db.bulk_add(
        [
            {"expectId": "demo-01", "name": "演示甲", "title": "产品经理"},
            {"expectId": "demo-02", "name": "演示乙", "title": "数据分析师"},
        ]
    )
    baseline = db.cursor()
    db.update("demo-01", status="shortlisted")
    db.bulk_add([{"expectId": "demo-03", "name": "演示丙", "title": "产品经理"}])
    server = FastMCP(
        "boss-recruiter-demo",
        version=SERVER_VERSION,
        instructions="仅有虚构数据，进程结束即清除。",
    )
    register_local_reads(server, lambda: db, demo_baseline=baseline)
    return server


async def walkthrough(server):
    async with Client(server) as client:
        status = (await client.call_tool("boss_pipeline_status", {})).data
        rows = (await client.call_tool("boss_query_db", {"status": "new"})).data
        delta = await client.call_tool(
            "boss_query_db", {"since": status["demo_baseline"]}
        )
        print(f"演示 · 全部为虚构数据，共 {status['total']} 人。")
        print("待查看：" + "、".join(row["name"] for row in rows))
        for row in delta.data[1:]:
            action = "新增" if row["change"] == "added" else "更新"
            print(f"{action} · {row['name']}（{row['title']}）→ {row['status']}")
        print("在演示客户端试试「只查本地进度，再列出演示基准以来的变化」。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="演示本地进度与增量查询")
    parser.add_argument("--stdio", action="store_true", help="启动只读演示 MCP 服务")
    args = parser.parse_args()
    with TemporaryDirectory(prefix="boss-demo-") as directory:
        demo = demo_server(directory)
        if args.stdio:
            demo.run(transport="stdio")
        else:
            asyncio.run(walkthrough(demo))
