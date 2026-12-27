"""Markdown and self-contained offline HTML report renderers for job seekers."""

from __future__ import annotations

import heapq
import html
import json
from datetime import date

from ..browser.urls import is_boss_url


def _score_val(row) -> int:
    val = row.get("match_score")
    return val if isinstance(val, (int, float)) else 0


def _top_jobs(rows, top_n):
    if top_n < len(rows) // 2:
        ranked = heapq.nlargest(
            top_n,
            enumerate(rows),
            key=lambda item: (_score_val(item[1]), -item[0]),
        )
        return [row for _, row in ranked]
    rows.sort(key=_score_val, reverse=True)
    return rows[:top_n]


def _safe_md_link(url: str) -> str:
    if not is_boss_url(url) or any(ch in url for ch in ("(", ")", "[", "]", "<", ">")):
        return "待补全"
    return f"[职位页]({url})"


def _cell(value, default="—"):
    text = str(value if value not in (None, "") else default)
    return text.replace("\n", " ").replace("|", "/")


def render_seeker_markdown(db, target: dict, top_n: int, include_detail: bool) -> str:
    db.refresh()
    shortlisted = db.query(status="shortlisted", limit=None)
    top = _top_jobs(shortlisted, top_n)
    if not top:
        return "累计拟投递清单为空：本地没有 shortlisted 状态的岗位。"

    today = date.today().isoformat()
    titles = " / ".join(target.get("titles") or ()) or "未指定目标岗位"
    cities = " / ".join(target.get("cities") or ()) or "不限城市"
    lines = [
        "# 求职拟投递清单\n",
        f"> 导出日期：{today}。含历史及人工入围岗位，按已保存匹配分展示 Top {len(top)}（累计 {len(shortlisted)} 个）。",
        f"> 目标配置：{cities} | {titles}\n",
        f"## Top {len(top)} 岗位\n",
        "| # | 岗位 | 公司 | 薪资 | 城市 | HR活跃 | 匹配分 | 风险标记 | 链接 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for i, job in enumerate(top, start=1):
        link = _safe_md_link(job.get("jobUrl", ""))
        risks = ", ".join(job.get("risk_flags") or ()) or "无"
        lines.append(
            f"| {i} | **{_cell(job.get('jobName'))}** | {_cell(job.get('brandName'))} "
            f"| {_cell(job.get('salaryDesc'))} | {_cell(job.get('cityName'))} "
            f"| {_cell(job.get('activeTimeDesc'))} | {_cell(job.get('match_score'))} "
            f"| {_cell(risks)} | {link} |"
        )
    if include_detail:
        lines.extend(["", "---", "", "## 岗位详情与招呼语草稿\n"])
        for i, job in enumerate(top, start=1):
            lines.extend(_render_detail_block(i, job))
    return "\n".join(lines)


def _render_detail_block(idx: int, job: dict) -> list[str]:
    welfare = "、".join(job.get("welfareList") or ()) or "待核实"
    skills = "、".join(job.get("skills") or ()) or "—"
    jd = (job.get("jobDescription") or "尚未抓取详情 JD").strip()[:500]
    draft = (job.get("draft_greeting") or "尚未起草").strip()
    return [
        f"### {idx}. {_cell(job.get('jobName'))} · {_cell(job.get('brandName'))}（{_cell(job.get('match_score'))}分）\n",
        f"- 薪资与地点：{_cell(job.get('salaryDesc'))} | {_cell(job.get('cityName'))} {_cell(job.get('areaDistrict'), '')}",
        f"- 公司与 HR：{_cell(job.get('brandStageName'))} / {_cell(job.get('brandScaleName'))} | {_cell(job.get('bossName'))}（{_cell(job.get('activeTimeDesc'))}）",
        f"- 技能与福利：{skills} | 福利：{welfare}",
        f"- 招呼语草稿（未发送）：{draft}",
        f"\n{jd}\n",
        "---\n",
    ]


def render_seeker_html(db, target: dict, top_n: int) -> str:
    """Render a self-contained, XSS-safe offline interactive HTML job board."""
    db.refresh()
    shortlisted = db.query(status="shortlisted", limit=None)
    top = _top_jobs(shortlisted, top_n)
    today = date.today().isoformat()
    titles = html.escape(" / ".join(target.get("titles") or ()) or "求职清单")
    payload = [
        {
            "id": str(j.get("encryptJobId", "")),
            "title": str(j.get("jobName", "")),
            "company": str(j.get("brandName", "")),
            "salary": str(j.get("salaryDesc", "")),
            "city": str(j.get("cityName", "")),
            "active": str(j.get("activeTimeDesc", "")),
            "score": j.get("match_score", 0),
            "status": str(j.get("status", "")),
            "risks": list(j.get("risk_flags") or ()),
            "welfare": list(j.get("welfareList") or ()),
            "url": str(j.get("jobUrl", "")),
            "jd": str(j.get("jobDescription", ""))[:1200],
            "draft": str(j.get("draft_greeting", "")),
        }
        for j in top
    ]
    safe_json = (
        json.dumps(payload, ensure_ascii=False)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>BOSS 求职看板 · {titles}</title>
<style>
body{{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;margin:0;padding:24px;background:#f6f7f9;color:#1f2328}}
.wrap{{max-width:1080px;margin:0 auto}}
.bar{{display:flex;gap:12px;flex-wrap:wrap;margin:16px 0}}
input,select{{padding:8px 10px;border:1px solid #d0d7de;border-radius:6px;background:#fff}}
.card{{background:#fff;border:1px solid #d8dee4;border-radius:10px;padding:16px;margin-bottom:12px}}
.row{{display:flex;justify-content:space-between;gap:12px;flex-wrap:wrap;align-items:center}}
.tag{{display:inline-block;padding:2px 8px;border-radius:999px;font-size:12px;margin-right:6px;background:#eef2ff;color:#3730a3}}
.risk{{background:#fee2e2;color:#991b1b}}
pre{{white-space:pre-wrap;background:#f8fafc;padding:10px;border-radius:6px;font-size:13px}}
button{{padding:6px 12px;border:1px solid #0969da;background:#0969da;color:#fff;border-radius:6px;cursor:pointer}}
</style>
</head>
<body>
<div class="wrap">
<h1>BOSS 求职拟投递看板</h1>
<p>导出日期：{html.escape(today)} · 目标：{titles} · 共 {len(payload)} 个入围岗位（离线只读，招呼语需人工确认后发送）</p>
<div class="bar">
<input id="q" placeholder="筛选岗位/公司/城市...">
<select id="riskFilter"><option value="all">全部风险状态</option><option value="clean">仅无风险标记</option><option value="risky">仅含风险标记</option></select>
</div>
<div id="list"></div>
</div>
<script>
const JOBS = {safe_json};
function esc(s){{return String(s||"").replace(/[&<>"']/g,c=>({{"&":"&amp;","<":"&lt;",">":"&gt;","\\"":"&quot;","'":"&#39;"}}[c]))}}
function copyText(t){{if(navigator.clipboard)navigator.clipboard.writeText(t);}}
function render(){{
  const q=document.getElementById("q").value.trim().toLowerCase();
  const rf=document.getElementById("riskFilter").value;
  const rows=JOBS.filter(j=>{{
    if(rf==="clean"&&j.risks.length)return false;
    if(rf==="risky"&&!j.risks.length)return false;
    return !q||(j.title+j.company+j.city+j.jd).toLowerCase().includes(q);
  }});
  const root=document.getElementById("list");
  root.innerHTML="";
  for(const j of rows){{
    const el=document.createElement("div");
    el.className="card";
    const risks=j.risks.map(r=>`<span class="tag risk">${{esc(r)}}</span>`).join("");
    const wels=j.welfare.map(w=>`<span class="tag">${{esc(w)}}</span>`).join("");
    const link=j.url.startsWith("https://www.zhipin.com/")?`<a href="${{esc(j.url)}}" target="_blank" rel="noopener noreferrer">打开职位页</a>`:"";
    el.innerHTML=`<div class="row"><strong>${{esc(j.title)}} · ${{esc(j.company)}}</strong><span>${{esc(j.salary)}} | ${{esc(j.city)}} | 匹配分 ${{esc(j.score)}}</span></div>
    <p>HR活跃：${{esc(j.active||"未知")}} ${{link}}</p><div>${{risks}}${{wels}}</div>
    <details><summary>查看 JD 与招呼语草稿</summary><pre>${{esc(j.jd||"尚未抓取完整 JD")}}</pre><pre>${{esc(j.draft||"尚未起草招呼语")}}</pre></details>`;
    if(j.draft){{
      const btn=document.createElement("button");
      btn.textContent="复制招呼语草稿";
      btn.onclick=()=>copyText(j.draft);
      el.appendChild(btn);
    }}
    root.appendChild(el);
  }}
}}
document.getElementById("q").oninput=render;
document.getElementById("riskFilter").onchange=render;
render();
</script>
</body>
</html>"""
