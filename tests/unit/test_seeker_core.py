"""Unit tests for JobDB, seeker scoring, Phase 2 chat triage, and seeker reports."""

from __future__ import annotations

import pytest

from boss_zhipin_mcp.services import chat_triage, seeker_report, seeker_scoring
from boss_zhipin_mcp.storage.backend import DatabaseChanged
from boss_zhipin_mcp.storage.jobs import InvalidPreview, JobDB
from boss_zhipin_mcp.storage.sync import CursorExpired


def test_job_db_refresh_credentials_preserves_protected_status_and_cursor(tmp_path):
    db = JobDB(tmp_path / "jobs_db.json")
    c0 = db.cursor()
    new_rows, refreshed = db.add_jobs(
        [
            {
                "encryptJobId": "j1",
                "securityId": "sec-old",
                "lid": "lid-1",
                "jobName": "AI工程师",
                "brandName": "星海科技",
                "salaryDesc": "30-45K",
                "salaryMinK": 30,
                "salaryMaxK": 45,
                "cityName": "上海",
                "activeTimeDesc": "本周活跃",
            }
        ],
        source="search",
        source_keyword="AI",
    )
    assert len(new_rows) == 1 and refreshed == 0
    db.update("j1", status="greeted", notes="manual")

    # Re-discovering the same job refreshes session tokens/liveness without downgrading status.
    again_new, again_refreshed = db.add_jobs(
        [
            {
                "encryptJobId": "j1",
                "securityId": "sec-new",
                "lid": "lid-2",
                "activeTimeDesc": "刚刚活跃",
                "jobName": "AI工程师",
            }
        ],
        source="recommend",
    )
    assert not again_new and again_refreshed == 1
    row = db.get("j1")
    assert row["status"] == "greeted" and row["notes"] == "manual"
    assert row["securityId"] == "sec-new" and row["activeTimeDesc"] == "刚刚活跃"

    changes, next_cur, has_more = db.changes_since(c0, 10)
    assert not has_more and next_cur == db.cursor()
    assert len(changes) == 1 and changes[0][0] == "added"


def test_job_db_record_view_and_cleanup_preview_lifecycle(tmp_path):
    path = tmp_path / "jobs_db.json"
    db = JobDB(path)
    db.bulk_add(
        [
            {"encryptJobId": "j1", "jobName": "A"},
            {"encryptJobId": "j2", "jobName": "B"},
            {"encryptJobId": "j3", "jobName": "C"},
        ]
    )
    db.update("j2", status="interviewing")
    db.record_view("j1", {"jobDescription": "完整JD", "welfareList": ["双休"]})
    assert db.get("j1")["status"] == "inspected"
    # Expired detail must not overwrite interviewing/offer.
    db.record_view("j2", {"expired": True})
    assert db.get("j2")["status"] == "interviewing"
    db.record_view("j3", {"expired": True})
    assert db.get("j3")["status"] == "expired"

    old_cursor = db.cursor()
    preview = db.cleanup(
        encrypt_job_ids=None,
        status="expired",
        before_date=None,
        confirmation_token=None,
    )
    assert preview["status"] == "preview" and preview["matched"] == 1
    with pytest.raises(InvalidPreview):
        db.cleanup(
            encrypt_job_ids=None,
            status="inspected",
            before_date=None,
            confirmation_token=preview["confirmation_token"],
        )
    done = db.cleanup(
        encrypt_job_ids=None,
        status="expired",
        before_date=None,
        confirmation_token=preview["confirmation_token"],
    )
    assert done["cleared"] == 1 and done["remaining"] == 2 and not db.has("j3")
    with pytest.raises(CursorExpired):
        db.validate_cursor(old_cursor)

    # External overwrite triggers optimistic revision conflict.
    path.write_text('{"version":2,"jobs":{},"chats":{}}', encoding="utf-8")
    with pytest.raises(DatabaseChanged):
        db.update("j1", notes="conflict")


def test_job_db_sync_chats_links_job_and_clears_stale_draft(tmp_path):
    db = JobDB(tmp_path / "jobs_db.json")
    db.bulk_add(
        [
            {"encryptJobId": "j1", "jobName": "AI", "brandName": "星海"},
            {"encryptJobId": "j2", "jobName": "后端", "brandName": "云帆"},
        ]
    )
    db.update("j1", status="greeted")
    db.update("j2", status="interviewing")
    res = db.sync_chats(
        [
            {
                "chatId": "c1",
                "encryptJobId": "j1",
                "bossName": "林女士",
                "brandName": "星海",
                "lastMessage": "方便聊聊吗？",
                "lastMessageFrom": "hr",
                "unreadCount": 1,
                "category": "greeting",
                "requiresHuman": False,
                "humanReasons": [],
            },
            {
                "chatId": "c2",
                "encryptJobId": "j2",
                "bossName": "陈经理",
                "brandName": "云帆",
                "lastMessage": "约明天视频面试",
                "lastMessageFrom": "hr",
                "unreadCount": 1,
                "category": "interview_invite",
                "requiresHuman": True,
                "humanReasons": ["涉及预约或确认面试/笔试"],
            },
        ]
    )
    assert res["added"] == 2 and res["jobs_linked"] == 2
    assert db.get("j1")["status"] == "replied"
    # Must never downgrade interviewing -> replied.
    assert db.get("j2")["status"] == "interviewing"

    db.save_chat_draft("c1", "旧草稿")
    assert db.get_chat("c1")["draftReply"] == "旧草稿"
    # Newer HR message clears stale draft reply.
    db.sync_chats(
        [
            {
                "chatId": "c1",
                "encryptJobId": "j1",
                "bossName": "林女士",
                "brandName": "星海",
                "lastMessage": "请问期望薪资多少？",
                "lastMessageFrom": "hr",
                "unreadCount": 1,
                "category": "salary_negotiation",
                "requiresHuman": True,
                "humanReasons": ["涉及期望薪资或报价谈判"],
            }
        ]
    )
    assert db.get_chat("c1")["draftReply"] == ""
    assert db.stats()["human_takeover_chats"] == 2


@pytest.mark.parametrize(
    "text,expected",
    [
        ("25-40K·15薪", (25, 40, 15)),
        ("30-50k • 14薪", (30, 50, 14)),
        ("1.5-2.5万", (15, 25, 12)),
        ("2-3万", (20, 30, 12)),
        ("3000-5000元/月", (3, 5, 12)),
        ("300-400元/天", (7, 9, 12)),
        ("200-300元/时", (35, 52, 12)),
        ("3000-5000", (0, 0, 12)),
        ("面议", (0, 0, 12)),
    ],
)
def test_parse_salary_range(text, expected):
    assert seeker_scoring.parse_salary_range(text) == expected


def test_outsource_detection_avoids_english_word_false_positives():
    normal = {
        "jobName": "AI Model & Node.js Product Engineer",
        "brandName": "星海科技",
        "jobDescription": "Write clean Python code and modular methods.",
        "activeTimeDesc": "刚刚活跃",
        "salaryDesc": "30-40K",
    }
    assert "outsource_suspected" not in seeker_scoring.detect_risk_flags(normal, {})
    od_job = {**normal, "jobName": "华为OD 后端开发"}
    assert "outsource_suspected" in seeker_scoring.detect_risk_flags(od_job, {})
    bare_od = {**normal, "jobDescription": "岗位为 OD 编制"}
    assert "outsource_suspected" in seeker_scoring.detect_risk_flags(bare_od, {})


def test_seeker_scoring_hard_filters_risks_and_status_protection(tmp_path):
    db = JobDB(tmp_path / "score.json")
    db.bulk_add(
        [
            {
                "encryptJobId": "good",
                "jobName": "AI Agent 工程师",
                "brandName": "星海科技",
                "salaryDesc": "30-45K·15薪",
                "brandStageName": "C轮",
                "brandScaleName": "500-999人",
                "activeTimeDesc": "刚刚活跃",
                "bossOnline": True,
                "skills": ["Python", "LLM", "RAG"],
                "welfareList": ["双休", "五险一金"],
                "jobDescription": "负责 LLM 与 RAG Agent 工程，双休五险一金。",
            },
            {
                "encryptJobId": "bad-company",
                "jobName": "AI 工程师",
                "brandName": "黑名单科技",
                "salaryDesc": "30-40K",
                "activeTimeDesc": "今日活跃",
            },
            {
                "encryptJobId": "bad-outsource",
                "jobName": "Python 驻场开发",
                "brandName": "普通公司",
                "salaryDesc": "30-40K",
                "activeTimeDesc": "今日活跃",
            },
            {
                "encryptJobId": "bad-salary",
                "jobName": "Python 工程师",
                "brandName": "低薪公司",
                "salaryDesc": "15-20K",
                "activeTimeDesc": "今日活跃",
            },
            {
                "encryptJobId": "bad-activity",
                "jobName": "Python 工程师",
                "brandName": "僵尸公司",
                "salaryDesc": "30-40K",
                "activeTimeDesc": "半年前活跃",
            },
            {
                "encryptJobId": "bad-welfare",
                "jobName": "Python 工程师",
                "brandName": "单休公司",
                "salaryDesc": "30-40K",
                "activeTimeDesc": "今日活跃",
                "welfareList": ["五险一金"],
                "jobDescription": "大小周，有五险一金。",
            },
            {
                "encryptJobId": "protected",
                "jobName": "AI 工程师",
                "brandName": "已沟通公司",
                "salaryDesc": "35-50K",
                "activeTimeDesc": "刚刚活跃",
            },
        ]
    )
    db.update("protected", status="greeted")
    profile = {
        "target": {"min_salary_k": 25},
        "filter": {
            "exclude_companies": ["黑名单科技"],
            "exclude_keywords": ["驻场"],
            "require_welfare": ["双休", "五险一金"],
            "active_levels": ["刚刚活跃", "今日活跃", "本周活跃"],
        },
        "scoring": {
            "must_skills": ["Python", "LLM", "RAG"],
            "bonus_skills": ["Agent"],
            "preferred_stages": ["C轮"],
            "preferred_scales": ["500-999人"],
        },
    }
    top, total, filtered, passed = seeker_scoring.score_jobs(
        db, profile, "熟悉 Python LLM RAG FastAPI", 10
    )
    assert total == 6 and passed == 1 and len(top) == 1
    assert filtered == {
        "company": 1,
        "keyword": 1,
        "salary": 1,
        "activity": 1,
        "welfare": 1,
    }
    assert top[0]["encryptJobId"] == "good" and top[0]["_score"] >= 85
    assert db.get("good")["status"] == "shortlisted"
    assert db.get("protected")["status"] == "greeted"
    assert "outsource_suspected" in db.get("bad-outsource")["risk_flags"]


@pytest.mark.parametrize(
    "hr_text,expected_cat,requires_human",
    [
        ("加个微信详细聊吧", "contact_exchange", True),
        ("方便约明天下午视频面试吗？", "interview_invite", True),
        ("请问您目前薪资和期望薪资是多少？", "salary_negotiation", True),
        ("麻烦发一份附件简历给我看下", "resume_request", True),
        ("岗位是外包驻场且单休，能接受吗？", "screening_question", True),
        ("您好，非常遗憾目前岗位已招满", "rejection", False),
        ("您好，方便了解一下您目前是在职还是离职吗？", "screening_question", False),
        ("您好，看到您的背景很匹配，有兴趣了解下吗？", "greeting", False),
    ],
)
def test_chat_triage_classification(hr_text, expected_cat, requires_human):
    res = chat_triage.classify_hr_message(hr_text)
    assert res["category"] == expected_cat
    assert res["requires_human"] is requires_human


def test_chat_reply_safety_gate_blocks_privacy_and_commitments():
    assert chat_triage.check_reply_safety("你好，方便介绍下团队业务吗？")["safe"]
    # English tech words starting with v/V must never false-positive as WeChat IDs.
    assert chat_triage.check_outgoing_safety(
        "您好，我有 VectorDB、Vision、Vercel 和 vLLM-serving 落地经验，方便聊聊吗？"
    )["safe"]
    phone = chat_triage.check_reply_safety("我手机 138-1234-5678")
    assert phone["blocked"] and phone["hard_block"]
    intl_phone = chat_triage.check_reply_safety("联系电话 +86 138-1234-5678")
    assert intl_phone["blocked"] and intl_phone["hard_block"]
    wechat = chat_triage.check_reply_safety("加我 vx: 123456789")
    assert wechat["blocked"] and wechat["hard_block"]
    wxid = chat_triage.check_reply_safety("我的 wxid_abc12345")
    assert wxid["blocked"] and wxid["hard_block"]
    salary = chat_triage.check_reply_safety("期望薪资 35k 左右")
    assert salary["blocked"]
    yuan_salary = chat_triage.check_reply_safety("目前 35000元/月")
    assert yuan_salary["blocked"]
    interview = chat_triage.check_reply_safety("可以明天下午2点面试")
    assert interview["blocked"]
    policy_out = chat_triage.check_reply_safety("我可以接受外包和单休")
    assert policy_out["blocked"]
    thread_gate = chat_triage.check_reply_safety(
        "好的没问题", thread_category="interview_invite"
    )
    assert thread_gate["blocked"]
    multi_bubble = chat_triage.check_reply_safety(
        "可以",
        thread_category="screening_question",
        last_hr_message="在吗？",
        recent_messages=["岗位是外包驻场单休能接受吗？", "在吗？"],
        requires_human=True,
        human_reasons=["涉及确认外包/驻场/单休/出差等关键条件"],
    )
    assert multi_bubble["blocked"]


def test_job_db_sticky_human_takeover_and_safe_metadata_merge(tmp_path):
    db = JobDB(tmp_path / "sticky.json")
    db.bulk_add([{"encryptJobId": "j1", "jobName": "AI", "welfareList": ["双休"]}])
    # Empty welfareList / zero salary in detail must not wipe existing values.
    db.record_view("j1", {"welfareList": [], "salaryMaxK": 0, "jobDescription": "JD"})
    assert db.get("j1")["welfareList"] == ["双休"]

    db.sync_chats(
        [
            {
                "chatId": " c1 ",
                "encryptJobId": "j1",
                "bossName": "林女士",
                "brandName": "星海科技",
                "lastMessage": "明天视频面试吗？",
                "lastMessageFrom": "hr",
                "category": "interview_invite",
                "requiresHuman": True,
                "humanReasons": ["涉及预约或确认面试/笔试"],
                "unreadCount": "bad",
            }
        ]
    )
    assert db.get_chat("c1")["requiresHuman"] is True
    # Benign follow-up or DOM fallback with empty brandName must keep requiresHuman & brandName.
    db.sync_chats(
        [
            {
                "chatId": "c1",
                "encryptJobId": "",
                "bossName": "林女士",
                "brandName": "",
                "lastMessage": "在吗？",
                "lastMessageFrom": "hr",
                "category": "greeting",
                "requiresHuman": False,
                "humanReasons": [],
            }
        ]
    )
    chat = db.get_chat("c1")
    assert chat["requiresHuman"] is True
    assert chat["brandName"] == "星海科技" and chat["encryptJobId"] == "j1"


def test_seeker_report_markdown_and_xss_safe_html(tmp_path):
    db = JobDB(tmp_path / "rep.json")
    db.bulk_add(
        [
            {
                "encryptJobId": "xss1",
                "jobName": "AI </script><img src=x onerror=alert(1)>",
                "brandName": "示例<公司>",
                "salaryDesc": "30-40K",
                "cityName": "上海",
                "jobUrl": "javascript:alert(1)",
                "jobDescription": "JD <!-- </script>",
            },
            {
                "encryptJobId": "none-score",
                "jobName": "无分岗位",
                "brandName": "星海",
                "salaryDesc": "30-40K",
                "cityName": "上海",
            },
        ]
    )
    db.update("xss1", status="shortlisted", match_score=90, draft_greeting="您好！")
    db.update("none-score", status="shortlisted")
    db._data["jobs"]["none-score"]["match_score"] = None
    md = seeker_report.render_seeker_markdown(
        db, {"titles": ["AI"], "cities": ["上海"]}, 10, True
    )
    assert "求职拟投递清单" in md and "您好！" in md and "javascript:" not in md
    doc = seeker_report.render_seeker_html(
        db, {"titles": ["<script>"], "cities": ["上海"]}, 10
    )
    assert "</script><img" not in doc and "<!--" not in doc and "&lt;script&gt;" in doc
    assert "复制招呼语草稿" in doc
