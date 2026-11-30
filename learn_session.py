# -*- coding: utf-8 -*-
"""Practice session planning, scoring, and repeated wrong-answer reviews."""
import hashlib
import json
import random
import sqlite3
import threading
import time

import learn_bank
import learn_units
import store

REP_TARGET = 3
INTERVAL_DAYS = (1, 3, 7)
WRONG_RATIO = 0.3
_ANSWER_LOCK = threading.RLock()


def _tables(con):
    return {row[0] for row in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    )}


def _json(value, fallback):
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value) if value else fallback
    except (TypeError, json.JSONDecodeError):
        return fallback


def _ensure_tables(con):
    store.migrate_table_name(con, "learn_answers", "quiz_attempts2")
    answer_columns = {row[1] for row in con.execute("PRAGMA table_info(quiz_attempts2)")}
    if "attempt_id" in answer_columns and "id" not in answer_columns:
        con.execute("ALTER TABLE quiz_attempts2 RENAME COLUMN attempt_id TO id")
        answer_columns.discard("attempt_id")
        answer_columns.add("id")
    if "occurrence" in answer_columns and "seq" not in answer_columns:
        con.execute("ALTER TABLE quiz_attempts2 RENAME COLUMN occurrence TO seq")
    con.executescript("""
        CREATE TABLE IF NOT EXISTS learn_sessions(
          id TEXT PRIMARY KEY, project_id TEXT, state TEXT, mode TEXT,
          seed INTEGER, plan TEXT, n INTEGER, created_at INTEGER, updated_at INTEGER,
          finished_at INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_learn_sessions_project ON learn_sessions(project_id,state);
        CREATE TABLE IF NOT EXISTS quiz_attempts2(
          id TEXT PRIMARY KEY, project_id TEXT, session_id TEXT, question_id TEXT,
          unit_id TEXT, qtype TEXT, seq INTEGER, picked INTEGER, expected INTEGER,
          correct INTEGER, latency_ms INTEGER, mode TEXT, at INTEGER, response TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_quiz_attempts2_session
          ON quiz_attempts2(project_id,session_id,at);
        CREATE TABLE IF NOT EXISTS wrong_book(
          project_id TEXT, question_id TEXT, unit_id TEXT, concept_id TEXT,
          wrong_count INTEGER DEFAULT 0, passed INTEGER DEFAULT 0,
          rep_target INTEGER DEFAULT 3, box INTEGER DEFAULT 1,
          next_due INTEGER DEFAULT 0, status TEXT DEFAULT 'active',
          first_wrong_at INTEGER, last_at INTEGER,
          in_session_reinserted INTEGER DEFAULT 0,
          PRIMARY KEY(project_id,question_id)
        );
    """)
    store.ensure_columns(con, "quiz_attempts2", (
        ("unit_id", "TEXT"), ("qtype", "TEXT"), ("seq", "INTEGER"),
        ("expected", "INTEGER"), ("mode", "TEXT"), ("response", "TEXT"),
    ))
    session_columns = {row[1] for row in con.execute("PRAGMA table_info(learn_sessions)")}
    if "finished_at" not in session_columns:
        con.execute("ALTER TABLE learn_sessions ADD COLUMN finished_at INTEGER")
    wrong_columns = {row[1] for row in con.execute("PRAGMA table_info(wrong_book)")}
    for column, kind in (("unit_id", "TEXT"), ("concept_id", "TEXT"),
                         ("first_wrong_at", "INTEGER")):
        if column not in wrong_columns:
            con.execute(f"ALTER TABLE wrong_book ADD COLUMN {column} {kind}")


def _all_questions(pid, unit_ids=None, qtypes=None, include_boiler=False):
    result = []
    offset = 0
    while True:
        page = learn_bank.list_questions(pid, limit=1000, offset=offset)
        result.extend(page["items"])
        offset += len(page["items"])
        if offset >= page["total"] or not page["items"]:
            break
    if unit_ids:
        allowed = set(unit_ids)
        result = [item for item in result if item["unit_id"] in allowed]
    if qtypes:
        allowed = set(qtypes)
        invalid = allowed - set(learn_bank.QTYPES)
        if invalid:
            raise ValueError(f"不支持的题型：{', '.join(sorted(invalid))}")
        result = [item for item in result if item["qtype"] in allowed]
    if not include_boiler and store.sidecar_path(pid).exists():
        con = store.open_sidecar(pid, read_only=True)
        try:
            if "learn_units" in _tables(con):
                boiler_ids = {row[0] for row in con.execute(
                    "SELECT id FROM learn_units WHERE project_id=? AND boiler=1", (pid,)
                )}
                result = [item for item in result if item["unit_id"] not in boiler_ids]
        finally:
            con.close()
    return result


def _wrong_pool(con, pid, now):
    if "wrong_book" not in _tables(con):
        return []
    return [dict(row) for row in con.execute(
        "SELECT question_id,wrong_count,passed,rep_target,box,next_due,status "
        "FROM wrong_book WHERE project_id=? AND status='active' AND next_due<=? "
        "ORDER BY box,wrong_count DESC,last_at ASC",
        (pid, now),
    )]


def _session_base(pid, seed, n, mode):
    return "ls" + hashlib.sha1(f"{pid}|{seed}|{n}|{mode}".encode()).hexdigest()[:16]


def _plan_entry(question, occurrence=1, origin="new", round_no=1):
    return {"qid": question["id"], "occurrence": occurrence, "origin": origin,
            "round": round_no}


def _shuffle_options(question, session_id, occurrence):
    options = list(question.get("options") or [])
    answer = int(question.get("answer") or 0)
    indexed = list(enumerate(options))
    random.Random(f"{session_id}|{question['id']}|{occurrence}").shuffle(indexed)
    if occurrence > 1:
        previous = list(enumerate(options))
        random.Random(f"{session_id}|{question['id']}|{occurrence - 1}").shuffle(previous)
        if [item[0] for item in indexed] == [item[0] for item in previous] and len(indexed) > 1:
            indexed = indexed[1:] + indexed[:1]
    new_options = [option for _, option in indexed]
    expected = next(index for index, (old_index, _) in enumerate(indexed) if old_index == answer)
    analysis = _json(question.get("option_analysis"), [])
    reordered_analysis = []
    for new_index, (old_index, _) in enumerate(indexed):
        entry = next((item for item in analysis if item.get("idx") == old_index), {})
        reordered_analysis.append({**entry, "idx": new_index})
    return new_options, expected, reordered_analysis


def _public_plan(con, pid, session_id, plan):
    output = []
    for seq, entry in enumerate(plan, 1):
        row = con.execute(
            "SELECT * FROM quiz_bank WHERE project_id=? AND id=?",
            (pid, entry["qid"]),
        ).fetchone()
        if not row:
            continue
        question = learn_bank._decode(row)
        options, expected, analysis = _shuffle_options(
            question, session_id, int(entry.get("occurrence") or 1)
        )
        output.append({
            "qid": question["id"], "occurrence": entry.get("occurrence", 1),
            "origin": entry.get("origin", "new"), "round": entry.get("round", 1),
            "stem": question["stem"], "options": options,
            "qtype": question["qtype"], "unit_id": question["unit_id"],
            "unit_title": question["unit_title"], "difficulty": question["difficulty"],
            "evidence": question["evidence"], "seq": seq,
        })
    return output


def _progress(con, pid, session_id, total):
    rows = con.execute(
        "SELECT COUNT(*),SUM(correct),SUM(CASE WHEN correct=0 THEN 1 ELSE 0 END) "
        "FROM quiz_attempts2 WHERE project_id=? AND session_id=?",
        (pid, session_id),
    ).fetchone()
    return {"answered": rows[0] or 0, "correct": rows[1] or 0,
            "wrong": rows[2] or 0, "total": total}


def start_session(pid, n=10, mode="mixed", seed=None, qtypes=None, unit_ids=None,
                  question_ids=None, include_boiler=False):
    n = min(60, max(1, int(n)))
    if mode not in {"mixed", "new", "wrong"}:
        raise ValueError("mode 必须是 mixed、new 或 wrong")
    if (seed is None and qtypes is None and unit_ids is None and question_ids is None
            and not include_boiler and store.sidecar_path(pid).exists()):
        con = store.open_sidecar(pid)
        try:
            _ensure_tables(con)
            active = con.execute(
                "SELECT id,plan FROM learn_sessions WHERE project_id=? AND state='active' "
                "AND mode=? AND n=? ORDER BY updated_at DESC LIMIT 1", (pid, mode, n),
            ).fetchone()
            if active:
                plan = _json(active["plan"], [])
                session_id = active["id"]
                public = _public_plan(con, pid, session_id, plan)
                wrong_n = sum(entry.get("origin") == "wrong" for entry in plan)
                return {
                    "session_id": session_id, "state": "active", "plan": public,
                    "stats": {"new": len(plan) - wrong_n, "wrong": wrong_n},
                    "resumed": True,
                }
        finally:
            con.close()
    seed = int(seed) if seed is not None else random.SystemRandom().randrange(0, 2**31)
    if isinstance(qtypes, str):
        qtypes = [item.strip() for item in qtypes.split(",") if item.strip()]
    if isinstance(unit_ids, str):
        unit_ids = [item.strip() for item in unit_ids.split(",") if item.strip()]
    if isinstance(question_ids, str):
        question_ids = [item.strip() for item in question_ids.split(",") if item.strip()]
    questions = _all_questions(pid, unit_ids, qtypes, include_boiler)
    if question_ids:
        allowed = set(question_ids)
        questions = [item for item in questions if item["id"] in allowed]
    if not questions:
        raise ValueError("没有符合条件的题目；请先构建学习卡和题库")
    rng = random.Random(seed)
    rng.shuffle(questions)
    base = _session_base(pid, seed, n, mode)
    con = store.open_sidecar(pid)
    try:
        _ensure_tables(con)
        existing = con.execute(
            "SELECT id,state,plan,n FROM learn_sessions WHERE id=? AND project_id=?",
            (base, pid),
        ).fetchone()
        if existing and existing["state"] == "active":
            plan = _json(existing["plan"], [])
            public = _public_plan(con, pid, base, plan)
            wrong_n = sum(entry.get("origin") == "wrong" for entry in plan)
            return {
                "session_id": base, "state": "active", "plan": public,
                "stats": {"new": len(plan) - wrong_n, "wrong": wrong_n},
                "resumed": True,
            }
        session_id = base
        suffix = 1
        while con.execute(
            "SELECT 1 FROM learn_sessions WHERE project_id=? AND id=?",
            (pid, session_id),
        ).fetchone():
            session_id = f"{base}-{suffix}"
            suffix += 1
        now = int(time.time())
        wrong_rows = _wrong_pool(con, pid, now) if mode in {"mixed", "wrong"} else []
        wrong_ids = {row["question_id"] for row in wrong_rows}
        question_by_id = {item["id"]: item for item in questions}
        new_pool = [] if mode == "wrong" else [
            item for item in questions if item["id"] not in wrong_ids
        ]
        wrong_target = 0 if mode == "new" else min(n, round(n * WRONG_RATIO)) if mode == "mixed" else n
        plan = []
        wrong_selected = [row for row in wrong_rows if row["question_id"] in question_by_id][:wrong_target]
        for row in wrong_selected:
            plan.append(_plan_entry(question_by_id[row["question_id"]], origin="wrong"))
        for question in new_pool:
            if len(plan) >= n:
                break
            plan.append(_plan_entry(question))
        if len(plan) < n and mode != "wrong":
            for question in questions:
                if len(plan) >= n:
                    break
                if any(entry["qid"] == question["id"] for entry in plan):
                    continue
                origin = "wrong" if question["id"] in wrong_ids else "new"
                plan.append(_plan_entry(question, origin=origin))
        if not plan:
            raise ValueError("当前没有到期错题可复习")
        rng.shuffle(plan)
        with con:
            con.execute(
                "INSERT INTO learn_sessions(id,project_id,state,mode,seed,plan,n,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (session_id, pid, "active", mode, seed,
                 json.dumps(plan, ensure_ascii=False), len(plan), now, now),
            )
            con.execute(
                "UPDATE wrong_book SET in_session_reinserted=0 WHERE project_id=? AND status='active'",
                (pid,),
            )
        public = _public_plan(con, pid, session_id, plan)
        wrong_n = sum(entry.get("origin") == "wrong" for entry in plan)
        return {"session_id": session_id, "state": "active", "plan": public,
                "stats": {"new": len(plan) - wrong_n, "wrong": wrong_n},
                "resumed": False}
    finally:
        con.close()


def get_session(pid, session_id):
    con = store.open_sidecar(pid, read_only=True)
    try:
        if "learn_sessions" not in _tables(con):
            return None
        row = con.execute(
            "SELECT * FROM learn_sessions WHERE project_id=? AND id=?",
            (pid, session_id),
        ).fetchone()
        if not row:
            return None
        plan = _json(row["plan"], [])
        public = _public_plan(con, pid, session_id, plan)
        answered = {
            f'{item["question_id"]}|{item["seq"]}'
            for item in con.execute(
                "SELECT question_id,seq FROM quiz_attempts2 "
                "WHERE project_id=? AND session_id=?", (pid, session_id),
            )
        }
        return {
            "session_id": session_id, "state": row["state"], "plan": public,
            "progress": _progress(con, pid, session_id, len(plan)),
            "answered": sorted(answered),
        }
    finally:
        con.close()


def session_get(pid, session_id):
    return get_session(pid, session_id)


def ensure_tables(pid):
    con = store.open_sidecar(pid)
    try:
        _ensure_tables(con)
        con.commit()
    finally:
        con.close()


def finish(pid, session_id):
    """显式结束会话：state=finished，并返回作答汇总。"""
    if not isinstance(session_id, str) or not session_id:
        raise ValueError("session_id 无效")
    con = store.open_sidecar(pid)
    try:
        _ensure_tables(con)
        row = con.execute(
            "SELECT state,plan,finished_at FROM learn_sessions WHERE project_id=? AND id=?",
            (pid, session_id),
        ).fetchone()
        if not row:
            raise ValueError("练习会话不存在")
        plan = _json(row["plan"], [])
        now = int(time.time())
        finished_at = row["finished_at"]
        if row["state"] != "finished":
            finished_at = now
            with con:
                con.execute(
                    "UPDATE learn_sessions SET state='finished',finished_at=?,updated_at=? "
                    "WHERE project_id=? AND id=?",
                    (now, now, pid, session_id),
                )
        progress = _progress(con, pid, session_id, len(plan))
        return {
            "session_id": session_id, "state": "finished",
            "finished_at": finished_at or now, "total": progress["total"],
            "answered": progress["answered"], "correct": progress["correct"],
            "wrong": progress["wrong"],
        }
    finally:
        con.close()


def is_built(pid):
    if not store.sidecar_path(pid).exists():
        return False
    con = store.open_sidecar(pid, read_only=True)
    try:
        if "learn_sessions" not in _tables(con):
            return False
        return con.execute(
            "SELECT COUNT(*) FROM learn_sessions WHERE project_id=?", (pid,)
        ).fetchone()[0] > 0
    finally:
        con.close()


def is_stale(pid):
    if not is_built(pid):
        return True
    con = store.open_sidecar(pid, read_only=True)
    try:
        if "build_meta" not in _tables(con):
            return False
        bank = con.execute(
            "SELECT value FROM build_meta WHERE key='quiz_bank_built_at'"
        ).fetchone()
        sessions = con.execute(
            "SELECT MAX(created_at) FROM learn_sessions WHERE project_id=?", (pid,)
        ).fetchone()
        try:
            return bool(bank and sessions and sessions[0]
                        and float(sessions[0]) > float(bank[0]))
        except (TypeError, ValueError):
            return False
    finally:
        con.close()


def _question_link(con, pid, question_id):
    """错题本回填单元/概念归属；缺表或解析失败时返回 None。"""
    try:
        row = con.execute(
            "SELECT unit_id FROM quiz_bank WHERE project_id=? AND id=?",
            (pid, question_id),
        ).fetchone()
    except sqlite3.Error:
        return None, None
    if not row:
        return None, None
    unit_id = row["unit_id"] if isinstance(row, sqlite3.Row) else row[0]
    concept_id = None
    try:
        unit = con.execute(
            "SELECT concept_ids FROM learn_units WHERE project_id=? AND id=?",
            (pid, unit_id),
        ).fetchone()
        if unit:
            values = _json(unit[0], [])
            if values:
                concept_id = values[0]
    except sqlite3.Error:
        pass
    return unit_id, concept_id


def _update_wrong(con, pid, question_id, correct, now):
    unit_id, concept_id = _question_link(con, pid, question_id)
    row = con.execute(
        "SELECT * FROM wrong_book WHERE project_id=? AND question_id=?",
        (pid, question_id),
    ).fetchone()
    if not correct:
        if row:
            wrong_count = row["wrong_count"] + 1
            con.execute(
                "UPDATE wrong_book SET wrong_count=?,passed=0,box=1,next_due=?,"
                "status='active',last_at=?,unit_id=COALESCE(unit_id,?),"
                "concept_id=COALESCE(concept_id,?),first_wrong_at=COALESCE(first_wrong_at,?) "
                "WHERE project_id=? AND question_id=?",
                (wrong_count, now, now, unit_id, concept_id, now, pid, question_id),
            )
        else:
            con.execute(
                "INSERT INTO wrong_book(project_id,question_id,unit_id,concept_id,wrong_count,"
                "passed,rep_target,box,next_due,status,first_wrong_at,last_at,"
                "in_session_reinserted) VALUES(?,?,?,?,1,0,?,1,?,'active',?,?,0)",
                (pid, question_id, unit_id, concept_id, REP_TARGET, now, now, now),
            )
    elif row and row["status"] == "active":
        passed = row["passed"] + 1
        box = min(len(INTERVAL_DAYS), row["box"] + 1)
        graduated = passed >= row["rep_target"]
        next_due = now + (7 if graduated else INTERVAL_DAYS[box - 1]) * 86400
        con.execute(
            "UPDATE wrong_book SET passed=?,box=?,next_due=?,status=?,last_at=? "
            "WHERE project_id=? AND question_id=?",
            (passed, box, next_due, "graduated" if graduated else "active",
             now, pid, question_id),
        )
    updated = con.execute(
        "SELECT wrong_count,passed,rep_target,box,next_due,status FROM wrong_book "
        "WHERE project_id=? AND question_id=?", (pid, question_id),
    ).fetchone()
    if not updated:
        return {"status": "none", "passed": 0, "rep_target": REP_TARGET,
                "wrong_count": 0, "next_due": 0, "box": 0}
    return dict(updated)


def _maybe_reinsert(con, pid, session_id, plan, index, entry, correct, now):
    if correct or int(entry.get("round") or 1) >= REP_TARGET or len(plan) - index - 1 < 3:
        return None
    row = con.execute(
        "SELECT in_session_reinserted FROM wrong_book WHERE project_id=? AND question_id=?",
        (pid, entry["qid"]),
    ).fetchone()
    if not row or row[0]:
        return None
    occurrence = int(entry.get("occurrence") or 1) + 1
    reinsert = {**entry, "occurrence": occurrence, "origin": "wrong",
                "round": int(entry.get("round") or 1) + 1}
    rng = random.Random(f"{session_id}|{entry['qid']}|{now}")
    minimum = index + 2
    maximum = len(plan) - 1
    insert_at = rng.randint(minimum, maximum)
    plan.insert(insert_at, reinsert)
    con.execute(
        "UPDATE wrong_book SET in_session_reinserted=1 WHERE project_id=? AND question_id=?",
        (pid, entry["qid"]),
    )
    return insert_at


def answer(pid, session_id, question_id, occurrence=1, picked=-1, latency_ms=None):
    if not isinstance(session_id, str) or not session_id:
        raise ValueError("session_id 无效")
    if not isinstance(question_id, str) or not question_id:
        raise ValueError("question_id 无效")
    if isinstance(occurrence, bool) or not isinstance(occurrence, int) or occurrence < 1:
        raise ValueError("occurrence 必须是正整数")
    if isinstance(picked, bool) or not isinstance(picked, int):
        raise ValueError("picked 必须是整数")
    with _ANSWER_LOCK:
        con = store.open_sidecar(pid)
        try:
            _ensure_tables(con)
            session = con.execute(
                "SELECT state,plan,mode FROM learn_sessions WHERE project_id=? AND id=?",
                (pid, session_id),
            ).fetchone()
            if not session:
                raise ValueError("练习会话不存在")
            plan = _json(session["plan"], [])
            entry = next((item for item in plan
                          if item["qid"] == question_id
                          and int(item.get("occurrence") or 1) == occurrence), None)
            if not entry:
                raise ValueError("题目不属于该会话或重现次数无效")
            attempt_id = hashlib.sha1(
                f"{session_id}|{question_id}|{occurrence}".encode()
            ).hexdigest()
            prior = con.execute(
                "SELECT correct,expected,response FROM quiz_attempts2 WHERE id=?", (attempt_id,)
            ).fetchone()
            if session["state"] != "active" and not prior:
                raise ValueError("练习会话已结束")
            question_row = con.execute(
                "SELECT * FROM quiz_bank WHERE project_id=? AND id=?", (pid, question_id)
            ).fetchone()
            if not question_row:
                raise ValueError("题目不存在")
            question = learn_bank._decode(question_row)
            options, expected, analysis = _shuffle_options(question, session_id, occurrence)
            if prior:
                cached = _json(prior["response"], None)
                if cached:
                    return cached
                return {
                    "correct": bool(prior["correct"]), "expected": prior["expected"],
                    "analysis": analysis, "wrong_book": {},
                    "progress": _progress(con, pid, session_id, len(plan)),
                }
            if picked < -1 or picked >= len(options):
                raise ValueError("picked 超出选项范围")
            correct = picked == expected
            now = int(time.time())
            wrong_state = _update_wrong(con, pid, question_id, correct, now)
            insert_at = _maybe_reinsert(con, pid, session_id, plan, plan.index(entry), entry,
                                         correct, now)
            with con:
                con.execute(
                    "INSERT INTO quiz_attempts2(id,project_id,session_id,question_id,"
                    "unit_id,qtype,seq,picked,expected,correct,latency_ms,mode,at,response) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,NULL)",
                    (attempt_id, pid, session_id, question_id, question.get("unit_id"),
                     question.get("qtype"), occurrence, picked, expected, int(correct),
                     max(0, int(latency_ms or 0)), session["mode"], now),
                )
                attempts = con.execute(
                    "SELECT COUNT(*),AVG(correct) FROM quiz_attempts2 WHERE project_id=? AND question_id=?",
                    (pid, question_id),
                ).fetchone()
                con.execute(
                    "UPDATE quiz_bank SET n_attempts=?,p_value=? WHERE project_id=? AND id=?",
                    (attempts[0], attempts[1], pid, question_id),
                )
                con.execute(
                    "UPDATE learn_sessions SET plan=?,updated_at=? WHERE project_id=? AND id=?",
                    (json.dumps(plan, ensure_ascii=False), now, pid, session_id),
                )
                if _progress(con, pid, session_id, len(plan))["answered"] >= len(plan):
                    con.execute(
                        "UPDATE learn_sessions SET state='finished',finished_at=?,updated_at=? "
                        "WHERE project_id=? AND id=?",
                        (now, now, pid, session_id),
                    )
            response = {
                "correct": correct, "expected": expected, "analysis": analysis,
                "wrong_book": wrong_state,
                "progress": _progress(con, pid, session_id, len(plan)),
            }
            if insert_at is not None:
                response["insert"] = {
                    "at": insert_at,
                    "question": _public_plan(con, pid, session_id, [plan[insert_at]])[0],
                }
            con.execute(
                "UPDATE quiz_attempts2 SET response=? WHERE id=?",
                (json.dumps(response, ensure_ascii=False), attempt_id),
            )
            con.commit()
            return response
        finally:
            con.close()


def wrongbook(pid, status="active", limit=100, offset=0):
    limit, offset = min(1000, max(1, int(limit))), max(0, int(offset))
    con = store.open_sidecar(pid, read_only=True)
    try:
        if "wrong_book" not in _tables(con):
            return {"summary": {"active": 0, "graduated": 0, "stale": 0, "avg_wrong": 0.0},
                    "items": [], "total": 0}
        where, params = ["w.project_id=?"], [pid]
        if status in {"active", "graduated", "stale"}:
            where.append("w.status=?")
            params.append(status)
        clause = " AND ".join(where)
        total = con.execute(
            f"SELECT COUNT(*) FROM wrong_book w WHERE {clause}", params
        ).fetchone()[0]
        tables = _tables(con)
        has_bank = "quiz_bank" in tables
        has_units = has_bank and "learn_units" in tables
        joins = ""
        if has_bank:
            joins += " LEFT JOIN quiz_bank q ON q.project_id=w.project_id AND q.id=w.question_id"
        if has_units:
            joins += " LEFT JOIN learn_units u ON u.project_id=w.project_id AND u.id=q.unit_id"
        rows = [dict(row) for row in con.execute(
            f"SELECT w.*,{('q.stem,q.options,q.answer,q.option_analysis,q.evidence,q.unit_id,q.qtype,' if has_bank else '')}"
            f"{('u.title AS unit_title,' if has_units else '')}"
            f"w.last_at FROM wrong_book w{joins} WHERE {clause} "
            "ORDER BY CASE w.status WHEN 'active' THEN 0 WHEN 'graduated' THEN 1 ELSE 2 END,"
            "w.wrong_count DESC,w.box LIMIT ? OFFSET ?",
            (*params, limit, offset),
        )]
        for row in rows:
            for key, fallback in (("options", []), ("option_analysis", []), ("evidence", {})):
                if key in row:
                    row[key] = _json(row[key], fallback)
        counts = {row["status"]: row["n"] for row in con.execute(
            "SELECT status,COUNT(*) n FROM wrong_book WHERE project_id=? GROUP BY status",
            (pid,),
        )}
        average = con.execute(
            "SELECT AVG(wrong_count) FROM wrong_book WHERE project_id=?", (pid,)
        ).fetchone()[0]
        return {
            "summary": {"active": counts.get("active", 0), "graduated": counts.get("graduated", 0),
                        "stale": counts.get("stale", 0), "avg_wrong": round(average or 0, 1)},
            "items": rows, "total": total,
        }
    finally:
        con.close()


def reset_wrongbook(pid, question_id=None, all_=False):
    if not all_ and not question_id:
        raise ValueError("必须指定 question_id 或 all=true")
    con = store.open_sidecar(pid)
    try:
        _ensure_tables(con)
        with con:
            if all_:
                cursor = con.execute("DELETE FROM wrong_book WHERE project_id=?", (pid,))
                removed = cursor.rowcount
                reset = "all"
            else:
                cursor = con.execute(
                    "DELETE FROM wrong_book WHERE project_id=? AND question_id=?",
                    (pid, question_id),
                )
                removed = cursor.rowcount
                reset = question_id
        return {"question_id" if not all_ else "all": reset, "removed": removed}
    finally:
        con.close()


def practice_stats(pid):
    if not store.sidecar_path(pid).exists():
        return {"sessions": 0, "answered": 0, "correct": 0, "accuracy": 0.0,
                "units": 0, "by_qtype": [], "recent": []}
    con = store.open_sidecar(pid, read_only=True)
    try:
        if "learn_sessions" not in _tables(con):
            return {"sessions": 0, "answered": 0, "correct": 0, "accuracy": 0.0,
                    "units": 0, "by_qtype": [], "recent": []}
        total = con.execute(
            "SELECT COUNT(*),SUM(correct),COUNT(DISTINCT question_id) "
            "FROM quiz_attempts2 WHERE project_id=?", (pid,),
        ).fetchone()
        sessions = con.execute(
            "SELECT COUNT(*) FROM learn_sessions WHERE project_id=?", (pid,)
        ).fetchone()[0]
        units = con.execute(
            "SELECT COUNT(DISTINCT q.unit_id) FROM quiz_attempts2 a "
            "JOIN quiz_bank q ON q.project_id=a.project_id AND q.id=a.question_id "
            "WHERE a.project_id=?", (pid,),
        ).fetchone()[0]
        by_qtype = [dict(row) for row in con.execute(
            "SELECT q.qtype,COUNT(*) attempts,SUM(a.correct) correct,"
            "ROUND(100.0*AVG(a.correct),1) accuracy FROM quiz_attempts2 a "
            "JOIN quiz_bank q ON q.project_id=a.project_id AND q.id=a.question_id "
            "WHERE a.project_id=? GROUP BY q.qtype ORDER BY attempts DESC", (pid,),
        )]
        recent = [dict(row) for row in con.execute(
            "SELECT session_id,COUNT(*) answered,SUM(correct) correct,MAX(at) at "
            "FROM quiz_attempts2 WHERE project_id=? GROUP BY session_id ORDER BY at DESC LIMIT 20",
            (pid,),
        )]
        return {
            "sessions": sessions, "answered": total[0] or 0, "correct": total[1] or 0,
            "accuracy": round(100 * (total[1] or 0) / (total[0] or 1), 1),
            "units": units or 0, "by_qtype": by_qtype, "recent": recent,
        }
    finally:
        con.close()
