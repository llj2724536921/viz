# -*- coding: utf-8 -*-
"""Evidence-backed, deterministic narratives for local change sets."""
import hashlib
import json

import changeledger
import sessionlog
import store

_TIERS = {"30s": 3, "3m": 8, "15m": 20}


def _evidence_id(kind, content):
    encoded = json.dumps([kind, content], ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")).encode("utf-8")
    return "E" + hashlib.sha1(encoded).hexdigest()[:6]


class Evidence:
    def __init__(self):
        self._items = {}

    def add(self, kind, title, content, refs=None):
        evidence_id = _evidence_id(kind, content)
        item = {
            "id": evidence_id, "type": kind, "title": title, "label": title,
            "content": content, "refs": refs or [],
        }
        self._items[evidence_id] = item
        return evidence_id

    def as_dict(self, evidence_id):
        return self._items.get(evidence_id)

    def as_list(self):
        return [self._items[key] for key in sorted(self._items)]


def build_change(pid, project, set_id, tier="3m"):
    if tier not in _TIERS:
        raise ValueError("tier 必须是 30s、3m 或 15m")
    result = changeledger.list_changes(pid, set_id=set_id, limit=1000)
    if not result["total"]:
        known = any(item["id"] == set_id for item in changeledger.stats(pid)["sets"])
        if not known:
            return None
    changes = result["items"]
    stats = changeledger.stats(pid, set_id)
    attribution = sessionlog.attribution_for_set(pid, set_id)
    evidence = Evidence()
    sentences = []
    for item in changes:
        item["attribution"] = attribution.get(item["id"])
        evidence_id = evidence.add(
            "diff", f"{item['file_path']} · {item['qualified']}",
            {
                "change_type": item["change_type"], "delta": item["delta"],
                "file_path": item["file_path"], "old_start": item["old_start"],
                "old_end": item["old_end"], "new_start": item["new_start"],
                "new_end": item["new_end"], "hunks": item["hunk_lines"],
            },
            refs=[item["id"]],
        )
        attribution_item = item.get("attribution")
        if attribution_item:
            session_evidence_id = evidence.add(
                "session", f"{item['file_path']} · AI 会话归属",
                {key: attribution_item.get(key) for key in
                 ("verdict", "confidence", "agent", "session_id", "edit_id", "reason")},
                refs=[item["id"]],
            )
        else:
            session_evidence_id = None
        sentences.append({
            "text": f"{item['file_path']} 中的 {item['qualified']}：{item['delta']}。",
            "evidence_ids": [evidence_id] + ([session_evidence_id] if session_evidence_id else []),
            "verified": True,
            "change_id": item["id"], "risk": item["risk"],
            "behavior_changed": bool(item["behavior_changed"]),
            "attribution": attribution_item,
        })
    sentences.sort(
        key=lambda item: (item["behavior_changed"], item["risk"], item["change_id"]),
        reverse=True,
    )
    commits = []
    for change_set in stats["sets"]:
        commit_info = {
            "kind": change_set["kind"], "sha": change_set["sha"],
            "branch": change_set["branch"], "subject": change_set["subject"],
        }
        evidence_id = evidence.add(
            "commit", "变更集来源", commit_info, refs=[set_id]
        )
        commits.append(evidence_id)
    summary = (
        f"本变更集涉及 {stats['files']} 个文件、{stats['units']} 个变更单元；"
        f"其中 {stats['behavior']} 个被判定为行为变化，高风险单元 {stats['high_risk']} 个。"
    )
    summary_evidence = evidence.add(
        "graph", "变更集统计",
        {key: stats[key] for key in ("files", "units", "behavior", "high_risk")},
        refs=[set_id],
    )
    sentences = ([{
        "text": summary, "evidence_ids": [summary_evidence], "verified": True,
    }] + sentences)[:_TIERS[tier]]
    sections = [
        {"title": "变更摘要", "items": [summary]},
        {"title": "重点单元", "items": sentences[1:]},
        {"title": "归属与证据", "items": [
            item for item in changes if item.get("attribution")
        ]},
        {"title": "风险", "items": [
            item for item in changes if item.get("risk", 0) >= 2
        ]},
    ]
    return {
        "scope": "change", "scope_id": set_id, "tier": tier,
        "summary": summary,
        "sentences": sentences,
        "sections": sections,
        "files": sorted({item["file_path"] for item in changes}),
        "changes": changes[:_TIERS[tier]], "evidence": evidence.as_list(),
        "stats": stats, "limitations": [
            "AI/人工归因仅基于本地会话解析和编辑重放；无法覆盖或精确重放时会标记为 unknown。",
            "花括号语言为启发式解析，不能视为完整 AST 结论。",
        ],
    }


def build_node(pid, project, stable_key, tier="3m"):
    changes = changeledger.list_changes(pid, limit=1000)["items"]
    matched = [item for item in changes if item["stable_key"] == stable_key]
    if not matched:
        return None
    return {
        "scope": "node", "scope_id": stable_key, "tier": tier,
        "summary": f"{stable_key} 在当前已入库变更中出现 {len(matched)} 次。",
        "changes": matched[:_TIERS.get(tier, _TIERS["3m"])],
        "files": sorted({item["file_path"] for item in matched}),
        "evidence": [{
            "id": _evidence_id("diff", item["id"]), "type": "diff",
            "title": item["qualified"], "content": item["delta"],
            "refs": [item["id"]],
        } for item in matched],
    }
