import heapq
from datetime import date


def _top_shortlisted(rows, top_n):
    if top_n < len(rows) // 2:
        ranked = heapq.nlargest(
            top_n,
            enumerate(rows),
            key=lambda item: (item[1].get("score", 0), -item[0]),
        )
        return [row for _, row in ranked]
    rows.sort(key=lambda x: x.get("score", 0), reverse=True)
    return rows[:top_n]


def render_report(db, job, top_n, include_detail):
    db.refresh()
    shortlisted = db.query(status="shortlisted", limit=None)
    top = _top_shortlisted(shortlisted, top_n)

    if not top:
        return "累计入围名单为空：本地没有 shortlisted 状态的候选人。"

    today = date.today().isoformat()

    lines = []
    title = job.get("title") or "未指定岗位"
    city = job.get("city") or ""
    lines.append("# 候选人累计入围名单\n")
    lines.append(
        f"> 导出日期：{today}。含历史及人工入围，不限当前岗位，不代表本轮评分结果。"
    )
    lines.append(f"> 当前配置（仅供参考）：{city} {title} | {job.get('salary', '')}")
    lines.append(
        f"> 当前累计入围 {len(shortlisted)} 人，按已保存评分展示 Top {len(top)}。"
    )
    lines.append("")

    # Top N table
    lines.append(f"## Top {len(top)} 候选人\n")
    lines.append(
        "| # | 姓名 | 分数 | 年龄 | 经验 | 学历 | 公司 | 薪资 | 状态 | 院校 | BOSS链接 | 核心优势 |"
    )
    lines.append(
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"
    )
    for i, c in enumerate(top):
        url = c.get("share_url", "")
        link = f"[链接]({url})" if url else "待获取"
        ft = c.get("fullText", "")[:120].replace("\n", " ").replace("|", "/")
        lines.append(
            f"| {i+1} | **{c.get('name', '?')}** | {c.get('score', '?')} "
            f"| {c.get('age', '?')} | {c.get('experience', '?')} | {c.get('education', '?')} "
            f"| {c.get('company', '?')} | {c.get('salary', '?')} | {c.get('jobStatus', '?')} "
            f"| {c.get('school', '?')} | {link} | {ft} |"
        )
    lines.append("")

    # Follow-up table
    lines.append("## 跟进状态\n")
    lines.append("| 姓名 | 分数 | BOSS链接 | 沟通 | 简历 | 一面 | 二面 | 备注 |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
    for c in top:
        url = c.get("share_url", "")
        link = f"[链接]({url})" if url else "待获取"
        lines.append(
            f"| {c.get('name', '?')} | {c.get('score', '?')} "
            f"| {link} | - | - | - | - | |"
        )
    lines.append("")

    # Detail cards
    if include_detail:
        lines.append("---\n")
        lines.append("## 候选人详情\n")
        for i, c in enumerate(top):
            url = c.get("share_url", "")
            lines.append(
                f"### {i+1}. {c.get('name', '?')}（{c.get('company', '?')}）{c.get('score', '?')}分\n"
            )
            if url:
                lines.append(f"> BOSS 链接：{url}\n")
            lines.append(
                f"**{c.get('age', '?')} | {c.get('experience', '?')} | {c.get('education', '?')} "
                f"| {c.get('jobStatus', '?')} | {c.get('salary', '?')} | {c.get('school', '?')}**\n"
            )
            ft = c.get("fullText", "")
            # Extract the description part (skip name/tags lines)
            desc_lines = [
                line.strip() for line in ft.split("\n") if len(line.strip()) > 20
            ]
            desc = " ".join(desc_lines[1:4]) if len(desc_lines) > 1 else ft[:300]
            lines.append(f"{desc[:400]}\n")
            lines.append("---\n")

    return "\n".join(lines)
