# -*- coding: utf-8 -*-
"""Evidence-constrained local brief rendering and cache."""
import hashlib
import json
import time

import storyline
import store

TIERS = {"30s": 3, "3m": 8, "15m": 20}
TIER_LABELS = {"30s": "30 秒", "3m": "3 分钟", "15m": "15 分钟"}
PROBES_BY_TYPE = {
    "sig": "调用方是否已适配签名变化？",
    "add": "新增符号的输入、输出与调用入口是什么？",
    "del": "删除该符号后，引用方是否一并清理？",
    "branch": "新增或调整的分支覆盖了哪些边界情况？",
    "callgraph": "新增或移除的调用会改变哪些执行路径？",
    "logic": "行为变化对应的输入条件和结果是什么？",
    "mixed": "签名、调用或控制流变化之间有哪些联动？",
    "rename": "重命名后的引用是否全部迁移？",
    "format": "该变更是否仅影响格式或注释？",
    "modify": "这段未映射变更具体影响哪个行为？",
    "binary": "二进制变更如何验证？",
}
GENERIC_PROBES = [
    "用什么测试或运行结果验证了这项改动？",
    "失败或回滚时，受影响的行为是什么？",
]


def ensure_tables(pid):
    con = store.open_sidecar(pid)
    try:
        con.execute("""
            CREATE TABLE IF NOT EXISTS briefs(
              id TEXT PRIMARY KEY, project_id TEXT, scope TEXT, scope_id TEXT,
              tier TEXT, evidence_hash TEXT, markdown TEXT, payload TEXT,
              confidence REAL, generated_by TEXT, created_at INTEGER
            )
        """)
        con.commit()
    finally:
        con.close()


def _assemble(story, tier):
    if tier not in TIERS:
        raise ValueError("tier 必须是 30s、3m、15m")
    sentences = story.get("sentences") or []
    selected = sentences[:TIERS[tier]]
    verified = [sentence for sentence in selected if sentence.get("verified")]
    probes = []
    for item in story.get("changes", [])[:TIERS[tier]]:
        probe = PROBES_BY_TYPE.get(item.get("change_type"))
        if probe and probe not in probes:
            probes.append(probe)
    probes.extend(item for item in GENERIC_PROBES if item not in probes)
    evidence_ids = {
        evidence["id"] for evidence in story.get("evidence", [])
    }
    fact_sentences = [{
        "text": sentence.get("text", ""),
        "ev_ids": sentence.get("evidence_ids", []),
        "verified": bool(sentence.get("verified")),
        "when": tier,
    } for sentence in selected]
    return {
        "scope": story.get("scope"), "scope_id": story.get("scope_id"),
        "tier": tier, "tier_label": TIER_LABELS[tier],
        "summary": story.get("summary", ""),
        "sentences": selected, "files": story.get("files", []),
        "evidence": story.get("evidence", []),
        "sections": [
            {"title": "事实叙事", "kind": "facts", "when": tier,
             "sentences": fact_sentences},
            {"title": "重点文件", "kind": "files", "when": tier,
             "sentences": [{"text": path, "ev_ids": [], "verified": False, "when": tier}
                           for path in story.get("files", [])]},
        ],
        "probes": probes[:5],
        "confidence": round(len(verified) / max(1, len(selected)), 3),
        "verified_ratio": round(len(verified) / max(1, len(selected)), 3),
        "limitations": story.get("limitations", []),
        "evidence_ids": sorted(evidence_ids),
        "generated_by": "template",
    }


def _to_markdown(brief):
    lines = [f"# 变更答辩卡（{brief['tier']}）", "", brief.get("summary", "")]
    lines.extend(["", "## 事实叙事"])
    for sentence in brief.get("sentences", []):
        refs = " ".join(f"[{item}]" for item in sentence.get("evidence_ids", []))
        lines.append(f"- {sentence['text']} {refs}".rstrip())
    lines.extend(["", "## 重点文件"])
    lines.extend(f"- `{path}`" for path in brief.get("files", []))
    lines.extend(["", "## 可能追问"])
    lines.extend(f"- {probe}" for probe in brief.get("probes", []))
    lines.extend(["", "## 边界说明"])
    lines.extend(f"- {item}" for item in brief.get("limitations", []))
    lines.append(f"- 有证据支撑的句子比例：{brief['verified_ratio']:.0%}")
    return "\n".join(lines)


def render_change(pid, story, tier="3m", force=False):
    if tier not in TIERS:
        raise ValueError("tier 必须是 30s、3m、15m")
    brief = _assemble(story, tier)
    canonical = json.dumps(brief, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    evidence_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    cache_id = f"{brief['scope']}:{brief['scope_id']}:{tier}"
    ensure_tables(pid)
    con = store.open_sidecar(pid)
    try:
        cached = con.execute(
            "SELECT evidence_hash,payload,markdown FROM briefs "
            "WHERE project_id=? AND id=?", (pid, cache_id),
        ).fetchone()
        if cached and cached["evidence_hash"] == evidence_hash and not force:
            payload = json.loads(cached["payload"])
            payload["_cached"] = True
            payload["_evidence_hash"] = evidence_hash
            payload["evidence_hash"] = evidence_hash
            payload["markdown"] = cached["markdown"]
            return payload
        brief["markdown"] = _to_markdown(brief)
        brief["_cached"] = False
        brief["_evidence_hash"] = evidence_hash
        brief["evidence_hash"] = evidence_hash
        now = int(time.time())
        payload = {key: value for key, value in brief.items()
                   if not key.startswith("_") and key != "markdown"}
        with con:
            con.execute(
                "INSERT OR REPLACE INTO briefs "
                "(id,project_id,scope,scope_id,tier,evidence_hash,markdown,payload,"
                "confidence,generated_by,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (cache_id, pid, brief["scope"], brief["scope_id"], tier, evidence_hash,
                 brief["markdown"], json.dumps(payload, ensure_ascii=False),
                 brief["confidence"], "template", now),
            )
        return brief
    finally:
        con.close()


def render_node(pid, story, tier="3m"):
    brief = _assemble(story, tier)
    brief["markdown"] = _to_markdown(brief)
    return brief


def is_stale(pid, scope, scope_id, tier, evidence_hash):
    ensure_tables(pid)
    con = store.open_sidecar(pid, read_only=True)
    try:
        row = con.execute(
            "SELECT evidence_hash FROM briefs WHERE project_id=? AND id=?",
            (pid, f"{scope}:{scope_id}:{tier}"),
        ).fetchone()
        return row is None or row["evidence_hash"] != evidence_hash
    finally:
        con.close()


def load_cached(pid, scope, scope_id, tier):
    ensure_tables(pid)
    con = store.open_sidecar(pid, read_only=True)
    try:
        row = con.execute(
            "SELECT evidence_hash,payload,markdown FROM briefs WHERE project_id=? AND id=?",
            (pid, f"{scope}:{scope_id}:{tier}"),
        ).fetchone()
        if not row:
            return None
        payload = json.loads(row["payload"])
        payload["_cached"] = True
        payload["_evidence_hash"] = row["evidence_hash"]
        payload["markdown"] = row["markdown"]
        return payload
    finally:
        con.close()


def polish(brief):
    return None
