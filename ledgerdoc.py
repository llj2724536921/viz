# -*- coding: utf-8 -*-
"""Six-section Markdown change reports generated from local ledger evidence."""
import re
import time

import brief
import changeledger
import quiz
import storyline


_SECTIONS = (
    "summary", "changes", "attribution", "impact", "verification", "evidence",
)
_SECTION_TITLES = {
    "summary": "变更摘要", "changes": "改了什么", "attribution": "变更归属",
    "impact": "影响面", "verification": "验证", "evidence": "证据索引",
}


def _cell(value, limit=160):
    text = str(value if value is not None else "未执行")
    text = text.replace("|", r"\|").replace("\r", " ").replace("\n", " ")
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _ts(value):
    if not value:
        return "未记录"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(value))


def build(pid, project, set_id, sections=None, include_brief=None, include_quiz=False,
          tier="3m", title=None):
    selected = set(sections or _SECTIONS)
    invalid = selected - set(_SECTIONS)
    if invalid:
        raise ValueError(f"不支持的章节：{', '.join(sorted(invalid))}")
    stats = changeledger.stats(pid, set_id)
    set_meta = next((item for item in stats["sets"] if item["id"] == set_id), None)
    if not set_meta:
        return None
    changes = changeledger.list_changes(pid, set_id=set_id, limit=1000)["items"]
    story = storyline.build_change(pid, project, set_id, tier=tier)
    card = brief.render_change(pid, story, tier=tier) if include_brief else None
    subject = title or set_meta.get("subject") or "项目变更"
    lines = [f"# {subject}", "", f"- 变更集：`{set_id}`",
             f"- 类型：{set_meta.get('kind')}", f"- 生成时间：{_ts(int(time.time()))}", ""]
    for key in _SECTIONS:
        if key not in selected:
            continue
        lines.extend([f"## {_SECTION_TITLES[key]}", ""])
        if key == "summary":
            lines.append(
                f"涉及 {stats['files']} 个文件、{stats['units']} 个变更单元；"
                f"{stats['behavior']} 个被判定为行为变化，高风险 {stats['high_risk']} 个。"
            )
        elif key == "changes":
            if changes:
                lines.extend([
                    "| 文件 | 符号 | 类型 | 行为变化 | 风险 | 说明 |",
                    "|---|---|---|---:|---:|---|",
                ])
                for item in changes:
                    lines.append(
                        f"| `{_cell(item['file_path'])}` | `{_cell(item['qualified'])}` "
                        f"| {_cell(item['change_type'])} | {bool(item['behavior_changed'])} "
                        f"| {item['risk']} | {_cell(item['delta'])} |"
                    )
            else:
                lines.append("未记录变更单元。")
        elif key == "attribution":
            lines.append("未执行会话归因；AI/人工归属尚不可判定。")
        elif key == "impact":
            lines.extend(f"- `{path}`" for path in sorted({item["file_path"] for item in changes}))
            if not changes:
                lines.append("未发现关联文件。")
            lines.append("- 调用者、路由与下游影响统计尚未接入。")
        elif key == "verification":
            lines.append("未执行受影响测试或项目测试运行。")
        elif key == "evidence":
            if story:
                lines.extend(
                    f"- [{item['id']}] {_cell(item['title'])}：{_cell(item['content'])}"
                    for item in story["evidence"]
                )
            else:
                lines.append("没有可用证据。")
        lines.append("")
    if card:
        lines.extend(["## 答辩卡", "", card["markdown"], ""])
    if include_quiz:
        questions = quiz.build_quiz(pid, set_id, count=7, seed=0)["questions"]
        lines.extend(["## 自测", ""])
        for index, question in enumerate(questions, 1):
            lines.append(f"{index}. {question['stem']}")
            lines.extend(
                f"   - {chr(65 + option)}. {_cell(value)}"
                for option, value in enumerate(question["options"])
            )
            lines.append(f"   - 参考答案：{chr(65 + question['answer'])}")
        lines.append("")
    lines.extend(["## 分析边界", "",
                  "- Python 使用标准库 AST 指纹；其他支持语言使用低精度启发式解析。",
                  "- 未包含源码原文；归因、调用影响与测试执行未完成。"])
    markdown = "\n".join(lines)
    return {
        "set_id": set_id, "subject": subject, "markdown": markdown,
        "sections": [key for key in _SECTIONS if key in selected],
        "meta": {"files": stats["files"], "units": stats["units"],
                 "behavior": stats["behavior"], "generated_at": int(time.time())},
    }


def filename(set_id, subject=None):
    label = re.sub(r"[^\w.-]+", "-", subject or "change-report", flags=re.UNICODE).strip("-.")
    identifier = re.sub(r"[^\w.-]+", "-", set_id, flags=re.UNICODE).strip("-.")
    return f"{label or 'change-report'}-{identifier[:48] or 'change'}.md"
