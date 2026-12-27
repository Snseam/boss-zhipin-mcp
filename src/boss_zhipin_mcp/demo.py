import argparse
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from fastmcp import FastMCP

from . import __version__
from .storage.candidates import CandidateDB
from .tools.local_reads import register_local_reads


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
        version=__version__,
        instructions="只读演示，全部为虚构数据。先用 boss_pipeline_status 核对 demo=true，再用 demo_baseline 查变化。禁止读写正式检查点。",
    )
    register_local_reads(server, lambda: db, demo_baseline=baseline)
    return server


async def walkthrough(server):
    from fastmcp import Client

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


def main():
    parser = argparse.ArgumentParser(description="演示本地进度与增量查询")
    parser.add_argument(
        "--role",
        default="recruiter",
        choices=["recruiter", "seeker"],
        help="演示角色：recruiter 或 seeker",
    )
    parser.add_argument("--stdio", action="store_true", help="启动只读演示 MCP 服务")
    args = parser.parse_args()
    if args.role == "seeker":
        from .seeker_demo import seeker_demo_server
        from .seeker_demo import walkthrough as seeker_walkthrough

        with TemporaryDirectory(prefix="boss-seeker-demo-") as directory:
            demo = seeker_demo_server(directory)
            if args.stdio:
                demo.run(transport="stdio", show_banner=False)
            else:
                asyncio.run(seeker_walkthrough(demo))
        return
    with TemporaryDirectory(prefix="boss-demo-") as directory:
        demo = demo_server(directory)
        if args.stdio:
            demo.run(transport="stdio", show_banner=False)
        else:
            asyncio.run(walkthrough(demo))
