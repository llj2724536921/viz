# -*- coding: utf-8 -*-
"""Deterministic change-ledger quizzes with replaceable answer records."""
import hashlib
import json
import random
import time

import changeledger
import store

TYPES = ("change_type", "before_after", "attribution", "behavior", "risk", "evidence", "unknown")


def ensure_tables(pid):
    con = store.open_sidecar(pid)
    try:
        con.execute("""
            CREATE TABLE IF NOT EXISTS quiz_attempts(
              quiz_id TEXT PRIMARY KEY, project_id TEXT, set_id TEXT,
              question_id TEXT, picked INTEGER, correct INTEGER, at INTEGER
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS ledger_quiz_questions(
              question_id TEXT PRIMARY KEY, project_id TEXT, set_id TEXT,
              payload TEXT, created_at INTEGER
            )
        """)
        con.commit()
    finally:
        con.close()


def _question(pid, set_id, item, kind, ordinal, seed):
    question_id = hashlib.sha1(
        f"{pid}|{set_id}|{item['id']}|{kind}|{ordinal}|{seed}".encode("utf-8")
    ).hexdigest()[:18]
    choices = []
    if kind == "change_type":
        answer = item["change_type"]
        prompt = f"{item['qualified']} 的变更类型是什么？"
        choices = [answer, "logic", "sig", "modify"]
    elif kind == "before_after":
        answer = item["delta"]
        prompt = f"{item['qualified']} 的语义差异是什么？"
        choices = [answer, "没有可识别的变化", "只发生文件移动", "仅格式发生变化"]
    elif kind == "attribution":
        answer = "unknown（尚未计算归属）"
        prompt = f"{item['qualified']} 的 AI/人工归属状态是什么？"
        choices = [answer, "ai（高置信）", "human（中置信）", "mixed（中置信）"]
    elif kind == "behavior":
        answer = "是" if item["behavior_changed"] else "否"
        prompt = f"{item['qualified']} 是否被标记为行为变化？"
        choices = [answer, "否" if answer == "是" else "是", "证据不足", "尚未扫描"]
    elif kind == "risk":
        answer = str(item["risk"])
        prompt = f"{item['qualified']} 的规则风险分是多少？"
        choices = list(dict.fromkeys([answer, "0", "1", "2", "3"]))
    elif kind == "evidence":
        answer = item["file_path"]
        prompt = f"{item['qualified']} 的变更证据位于哪个文件？"
        other_files = [row["file_path"] for row in changeledger.list_changes(
            item["project_id"], set_id=set_id, limit=1000
        )["items"] if row["file_path"] != answer]
        choices = [answer, *(other_files[:3]), "无文件锚点"]
    else:
        answer = "无法据当前指纹确认"
        prompt = f"仅凭静态语义指纹，能否确定 {item['qualified']} 的业务意图？"
        choices = [answer, "能，且无需测试验证", "已确认由 AI 编写", "一定没有副作用"]
    choices = list(dict.fromkeys(choices))
    for fallback in ("无法从当前证据确定", "无相关信息", "未执行验证"):
        if len(choices) >= 4:
            break
        if fallback not in choices:
            choices.append(fallback)
    if answer not in choices:
        choices.insert(0, answer)
    rng = random.Random(f"{seed}|{question_id}")
    rng.shuffle(choices)
    return {
        "id": question_id, "kind": kind, "change_id": item["id"],
        "stem": prompt, "options": choices, "answer": choices.index(answer),
        "explain": f"本地变更单元记录：{item['delta']}；证据文件 {item['file_path']}。",
    }


def build_quiz(pid, set_id, count=8, types=None, seed=None):
    count = min(60, max(1, int(count)))
    changes = changeledger.list_changes(pid, set_id=set_id, limit=1000)["items"]
    if not changes:
        raise ValueError("变更集不存在或没有可测变更")
    if isinstance(types, str):
        types = [item.strip() for item in types.split(",") if item.strip()]
    types = tuple(types or TYPES)
    invalid = set(types) - set(TYPES)
    if invalid:
        raise ValueError(f"不支持的题型：{', '.join(sorted(invalid))}")
    seed = int(seed) if seed is not None else random.SystemRandom().randrange(0, 2**31)
    rng = random.Random(seed)
    pool = list(changes)
    rng.shuffle(pool)
    selected_types = [types[index % len(types)] for index in range(count)]
    rng.shuffle(selected_types)
    questions = [
        _question(pid, set_id, pool[index % len(pool)], kind, index, seed)
        for index, kind in enumerate(selected_types)
    ]
    ensure_tables(pid)
    con = store.open_sidecar(pid)
    try:
        with con:
            for question in questions:
                con.execute(
                    "INSERT OR REPLACE INTO ledger_quiz_questions "
                    "(question_id,project_id,set_id,payload,created_at) VALUES(?,?,?,?,?)",
                    (question["id"], pid, set_id,
                     json.dumps(question, ensure_ascii=False), int(time.time())),
                )
    finally:
        con.close()
    return {"set_id": set_id, "seed": seed, "count": len(questions), "questions": questions}


def grade(pid, set_id, question_id, picked):
    if isinstance(picked, bool) or not isinstance(picked, int) or picked < 0:
        raise ValueError("picked 必须是非负整数")
    ensure_tables(pid)
    con = store.open_sidecar(pid)
    try:
        question = con.execute(
            "SELECT payload FROM ledger_quiz_questions "
            "WHERE project_id=? AND set_id=? AND question_id=?",
            (pid, set_id, question_id),
        ).fetchone()
        if not question:
            raise ValueError("题目不存在或不属于该变更集")
        payload = json.loads(question["payload"])
        if picked >= len(payload["options"]):
            raise ValueError("picked 超出选项范围")
        correct = picked == payload["answer"]
        with con:
            con.execute(
                "INSERT OR REPLACE INTO quiz_attempts "
                "(quiz_id,project_id,set_id,question_id,picked,correct,at) VALUES(?,?,?,?,?,?,?)",
                (question_id, pid, set_id, question_id, picked, int(correct), int(time.time())),
            )
        progress = _progress(con, pid, set_id)
        return {
            "correct": correct, "expected": payload["answer"],
            "explain": payload["explain"], "progress": progress,
        }
    finally:
        con.close()


def _progress(con, pid, set_id):
    row = con.execute(
        "SELECT COUNT(*),SUM(correct) FROM quiz_attempts WHERE project_id=? AND set_id=?",
        (pid, set_id),
    ).fetchone()
    return {"answered": row[0] or 0, "correct": row[1] or 0,
            "accuracy": round(100 * (row[1] or 0) / max(1, row[0] or 0), 1)}


def progress(pid, set_id):
    ensure_tables(pid)
    con = store.open_sidecar(pid, read_only=True)
    try:
        return _progress(con, pid, set_id)
    finally:
        con.close()
