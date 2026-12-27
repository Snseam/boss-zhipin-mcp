"""Isolated, read-only demo MCP server for the BOSS Zhipin job-seeker role."""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from fastmcp import FastMCP

from . import __version__
from .storage.jobs import JobDB
from .tools.seeker_reads import register_seeker_reads


def seeker_demo_server(folder):
    db = JobDB(str(Path(folder) / "seeker_demo.json"))
    db.bulk_add(
        [
            {
                "encryptJobId": "demo-job-01",
                "jobName": "AI Agent 工程师",
                "brandName": "示例星海科技",
                "salaryDesc": "30-45K·15薪",
                "salaryMinK": 30,
                "salaryMaxK": 45,
                "cityName": "上海",
                "activeTimeDesc": "刚刚活跃",
                "bossName": "林女士",
                "skills": ["Python", "LLM", "RAG", "MCP"],
                "welfareList": ["双休", "五险一金", "年终奖"],
                "jobDescription": "负责企业级 AI Agent 与 RAG 工程落地，双休五险一金。",
            },
            {
                "encryptJobId": "demo-job-02",
                "jobName": "Python 驻场外包开发",
                "brandName": "示例人力外派",
                "salaryDesc": "18-22K",
                "salaryMinK": 18,
                "salaryMaxK": 22,
                "cityName": "上海",
                "activeTimeDesc": "半年前活跃",
                "bossName": "赵先生",
                "skills": ["Python"],
                "risk_flags": ["outsource_suspected", "inactive_hr"],
            },
        ],
        source_keyword="AI Agent",
    )
    baseline = db.cursor()
    db.update("demo-job-01", status="shortlisted", match_score=91)
    db.bulk_add(
        [
            {
                "encryptJobId": "demo-job-03",
                "jobName": "大模型应用后端",
                "brandName": "示例云帆智能",
                "salaryDesc": "28-40K·14薪",
                "salaryMinK": 28,
                "salaryMaxK": 40,
                "cityName": "杭州",
                "activeTimeDesc": "今日活跃",
                "bossName": "陈经理",
                "skills": ["Python", "FastAPI", "LLM"],
                "welfareList": ["双休", "五险一金"],
            }
        ],
        source="recommend",
    )
    db.sync_chats(
        [
            {
                "chatId": "demo-chat-01",
                "encryptJobId": "demo-job-01",
                "bossName": "林女士",
                "brandName": "示例星海科技",
                "jobName": "AI Agent 工程师",
                "lastMessage": "您好，背景很匹配，方便约明天下午视频面试吗？顺便确认下期望薪资。",
                "lastMessageFrom": "hr",
                "lastMessageTime": "刚刚",
                "unreadCount": 1,
                "category": "interview_invite",
                "requiresHuman": True,
                "humanReasons": ["涉及预约或确认面试/笔试", "涉及期望薪资或报价谈判"],
            }
        ]
    )
    server = FastMCP(
        "boss-seeker-demo",
        version=__version__,
        instructions=(
            "求职端只读演示，全部为虚构岗位和会话。先用 boss_seeker_status 核对 demo=true，"
            "再用 demo_baseline 查增量变化，并用 boss_seeker_query_chats(requires_human=True) 查看人工接管示例。禁止读写正式检查点。"
        ),
    )
    register_seeker_reads(server, lambda: db, demo_baseline=baseline)
    return server


async def walkthrough(server):
    from fastmcp import Client

    async with Client(server) as client:
        status = (await client.call_tool("boss_seeker_status", {})).data
        jobs = (
            await client.call_tool("boss_seeker_query_jobs", {"status": "new"})
        ).data
        delta = (
            await client.call_tool(
                "boss_seeker_query_jobs", {"since": status["demo_baseline"]}
            )
        ).data
        chats = (
            await client.call_tool("boss_seeker_query_chats", {"requires_human": True})
        ).data
        print(f"求职演示 · 全部为虚构数据，共 {status['total']} 个岗位。")
        print("待查看：" + "、".join(row["jobName"] for row in jobs))
        for row in delta[1:]:
            action = "新增" if row["change"] == "added" else "更新"
            print(f"{action} · {row['jobName']}（{row['brandName']}）→ {row['status']}")
        print(f"待人工接管 HR 会话：{len(chats)} 条。")


def main():
    parser = argparse.ArgumentParser(
        description="演示求职端本地进度、增量与收件箱人工接管"
    )
    parser.add_argument(
        "--stdio", action="store_true", help="启动求职只读演示 MCP 服务"
    )
    args = parser.parse_args()
    with TemporaryDirectory(prefix="boss-seeker-demo-") as directory:
        demo = seeker_demo_server(directory)
        if args.stdio:
            demo.run(transport="stdio", show_banner=False)
        else:
            asyncio.run(walkthrough(demo))
