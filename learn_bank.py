# -*- coding: utf-8 -*-
"""Evidence-backed quiz generation for code-entity learning cards."""
import hashlib
import json
import random
import re
import time

import learn_units
import store

QTYPES = (
    "role", "flow_order", "data_flow", "branch", "side_effect", "call_chain",
    "root_cause", "tradeoff", "counterfactual", "code_cloze", "misconception", "anchor",
)
MAX_PER_UNIT = 4
TEMPLATE_VER = 1
_LEVEL_BASE = {"入门": 1.0, "进阶": 2.0, "深入": 3.0}
_COND_BRANCH_KINDS = {
    "if", "elif", "else if", "switch", "case", "when", "while", "for", "foreach",
}
_COMMENT_PREFIX = ("#", "//", "/*", "*", "--", "<!--")
DORMANT_REASONS = {
    "root_cause": "需要学习单元包含 why_design 设计原因，目前静态摘要未提供此字段。",
    "tradeoff": "需要学习单元包含 alternatives 方案权衡，目前静态摘要未提供此字段。",
    "misconception": "需要学习单元包含 pitfalls 易错点，目前静态摘要未提供此字段。",
}


def _is_cond_branch(branch):
    """只保留真实条件行，排除 `} else {`、`} catch (...) {` 这类壳。"""
    if not isinstance(branch, dict):
        return False
    kind = str(branch.get("kind") or "").strip().lower()
    raw = str(branch.get("text") or "").strip()
    if kind not in _COND_BRANCH_KINDS or not raw or raw.startswith("}"):
        return False
    body = raw.lstrip("} \t")
    if not body or body.startswith("{"):
        return False
    if body.startswith(("if ", "elif ", "else if ", "for ", "while ",
                        "switch ", "case ", "when ", "catch ", "except ")):
        return True
    return "(" in body


def _code_line_ok(line):
    """成为 code_cloze 答案的行必须像真实代码，而不是注解/import/空括号。"""
    value = str(line or "").strip()
    if len(value) < 12:
        return False
    if value.startswith(_COMMENT_PREFIX):
        return False
    if value.startswith("@"):
        return False
    if re.match(r"^(import|from|package)\b", value):
        return False
    if value in {"{", "}", "};", "});", ")", ") {", "});"}:
        return False
    return bool(re.search(r"[A-Za-z_$][\w$]*", value)) or "=" in value or "(" in value


def _usable_code_lines(snippet, limit=60):
    lines = []
    for line in str(snippet or "").splitlines():
        value = line.strip()
        if _code_line_ok(value):
            lines.append(value)
            if len(lines) >= limit:
                break
    return lines


def _difficulty(level, n_branches):
    base = _LEVEL_BASE.get(str(level or "").strip(), 2.0)
    return round(min(3.5, base + 0.25 * (int(n_branches or 0) // 2)), 2)


def _json(value, fallback):
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value) if value else fallback
    except (TypeError, json.JSONDecodeError):
        return fallback


def _key(*parts):
    return hashlib.sha256("|".join(map(str, parts)).encode("utf-8")).hexdigest()[:20]


def _evidence(unit, line=None, snippet=None):
    source = unit.get("evidence") or {}
    start = int(line or source.get("start_line") or unit.get("start_line") or 0)
    if not unit.get("file_path") or start <= 0:
        return None
    return {
        "file_path": unit["file_path"], "line": start,
        "end_line": int(source.get("end_line") or unit.get("end_line") or start),
        "snippet": str(snippet if snippet is not None else source.get("snippet") or "")[:1200],
    }


def _record(text, unit, line=None, snippet=None):
    evidence = _evidence(unit, line, snippet)
    if not evidence or not str(text or "").strip():
        return None
    return {"text": str(text).strip()[:500], "unit_id": unit["id"],
            "title": unit.get("title") or "", "evidence": evidence}


def _unit_field(unit, key):
    if key not in {"steps", "side_effects", "inputs", "outputs", "branches", "deps",
                   "concept_ids", "evidence", "alternatives", "pitfalls"}:
        return unit.get(key)
    value = unit.get(key)
    return _json(value, [] if key in {"steps", "side_effects", "branches", "inputs",
                                      "alternatives", "pitfalls"} else {})


def _candidate_records(units, field):
    result = []
    for unit in units:
        if unit.get("noise"):
            continue
        values = _unit_field(unit, field)
        if field == "role":
            values = [values] if values else []
        elif field == "outputs":
            summary = values.get("summary") if isinstance(values, dict) else ""
            returns = values.get("return_points", []) if isinstance(values, dict) else []
            values = [summary] if summary else [item.get("expr") for item in returns]
        elif field == "steps":
            values = [item.get("text") for item in values if isinstance(item, dict)]
        elif field == "branches":
            values = [item.get("text") for item in values
                      if isinstance(item, dict) and _is_cond_branch(item)]
        elif field == "side_effects":
            values = [item.get("category") for item in values if isinstance(item, dict)]
        elif field == "alternatives":
            values = [item.get("text") for item in values if isinstance(item, dict)]
        elif field == "pitfalls":
            values = [item.get("text") if isinstance(item, dict) else item for item in values]
        elif field == "why_design":
            values = [values] if values else []
        elif field == "deps":
            deps = values if isinstance(values, dict) else {}
            values = [item.get("title") for item in deps.get("callees", []) if isinstance(item, dict)]
            if not values:
                values = [item.get("title") for item in deps.get("callers", []) if isinstance(item, dict)]
        elif field == "anchor":
            values = [f'{unit.get("file_path")}:{unit.get("start_line")}']
        elif field == "snippets":
            source = (unit.get("evidence") or {}).get("snippet", "")
            values = _usable_code_lines(source)
        for value in values:
            if isinstance(value, str) and value.strip():
                line = None
                snippet = None
                if field in {"steps", "branches", "side_effects"}:
                    original = _unit_field(unit, field)
                    for item in original:
                        if isinstance(item, dict) and item.get("text") == value:
                            line = item.get("line")
                            snippet = item.get("text")
                            break
                record = _record(value, unit, line=line, snippet=snippet)
                if record:
                    result.append(record)
    return result


def _analysis(idx, verdict, why, evidence, belongs_to):
    return {"idx": idx, "verdict": verdict, "why": why, "evidence": evidence,
            "belongs_to": belongs_to}


def _question(unit, qtype, stem, correct, distractors, rationale, line=None,
              misconception="", seed=0, max_options=4):
    correct_record = _record(correct, unit, line=line, snippet=correct)
    if not correct_record:
        return None
    correct_text = str(correct_record["text"]).strip()
    # 题干包含答案原文（长度 ≥4）会让题目泄漏答案。
    if len(correct_text) >= 4 and correct_text.casefold() in str(stem).casefold():
        return None
    correct_key = correct_text.casefold()
    picked, seen = [], {correct_key}
    for record in distractors:
        if not record or not record.get("title"):
            continue
        evidence = record.get("evidence") or {}
        if not evidence.get("file_path") or int(evidence.get("line") or 0) <= 0:
            continue
        key = record["text"].strip().casefold()
        if key in seen:
            continue
        seen.add(key)
        picked.append(record)
        if len(picked) >= max_options - 1:
            break
    options = [{"text": correct_record["text"], "unit": unit,
                "evidence": correct_record["evidence"], "correct": True}]
    for record in picked:
        options.append({
            "text": record["text"], "unit": record["unit_id"],
            "belongs_to": record["title"], "evidence": record["evidence"],
            "correct": False,
        })
    if len(options) < 2:
        return None
    rng = random.Random(seed)
    rng.shuffle(options)
    answer = next(index for index, option in enumerate(options) if option["correct"])
    option_analysis = []
    for index, option in enumerate(options):
        if option["correct"]:
            option_analysis.append(_analysis(
                index, "correct", rationale, option["evidence"], unit["title"]
            ))
        else:
            option_analysis.append(_analysis(
                index, "distractor", f'该内容来自「{option["belongs_to"]}」，并非当前单元的证据。',
                option["evidence"], option["belongs_to"],
            ))
    question_id = "lq" + _key(unit["id"], qtype, correct_record["text"], TEMPLATE_VER)
    branches = _unit_field(unit, "branches")
    return {
        "id": question_id, "project_id": unit["project_id"], "unit_id": unit["id"],
        "unit_title": unit["title"],
        "concept_id": (unit.get("concept_ids") or [None])[0],
        "qtype": qtype, "stem": stem,
        "options": [option["text"] for option in options], "answer": answer,
        "option_analysis": option_analysis, "rationale": rationale,
        "misconception": misconception,
        "evidence": correct_record["evidence"],
        "difficulty": _difficulty(unit.get("level"), len(branches or [])),
        "p_value": None, "n_attempts": 0, "template_ver": TEMPLATE_VER,
        "content_hash": _key(unit["id"], qtype, correct_record["text"], stem),
    }


def _build_for_unit(unit, all_units, candidate_pools, offset=0):
    questions = []
    def others(field):
        return [item for item in candidate_pools.get(field, [])
                if item["unit_id"] != unit["id"]]
    def emit(qtype, correct, stem, pool, rationale, line=None, misconception=""):
        seed = int(_key(unit["id"], qtype)[:12], 16)
        question = _question(
            unit, qtype, stem, correct, pool, rationale, line=line,
            misconception=misconception, seed=seed,
        )
        if question:
            questions.append(question)

    role = unit.get("role") or ""
    if role:
        emit("role", role, f'「{unit["title"]}」的作用是什么？', others("role"),
             "依据该单元摘要中的作用说明。")
    steps = _unit_field(unit, "steps")
    if len(steps) >= 3:
        values = [str(step.get("text") or "").strip() for step in steps[:3]]
        if all(values) and len({value.casefold() for value in values}) == 3:
            correct = " → ".join(f"{i + 1}. {value}" for i, value in enumerate(values))
            distractors = []
            for left, right in ((0, 1), (1, 2)):
                swapped = list(values)
                swapped[left], swapped[right] = swapped[right], swapped[left]
                distractors.append(_record(
                    " → ".join(f"{i + 1}. {value}" for i, value in enumerate(swapped)),
                    unit, line=steps[0].get("line"),
                ))
            emit("flow_order", correct, f'「{unit["title"]}」前三个步骤的顺序是什么？',
                 distractors, "按摘要列出的实际执行顺序。", line=steps[0].get("line"))
    inputs = _unit_field(unit, "inputs")
    outputs = _unit_field(unit, "outputs")
    output = outputs.get("summary") or next(
        (item.get("expr") for item in outputs.get("return_points", []) if item.get("expr")), ""
    )
    if inputs and output:
        names = "、".join(item.get("name", "") for item in inputs[:3] if item.get("name"))
        emit("data_flow", output, f'「{unit["title"]}」接收 {names or "输入参数"} 后产出什么？',
             others("outputs"), "依据输出摘要或源码中的 return 表达式。")
    branches = _unit_field(unit, "branches")
    valid_branches = [item for item in branches
                      if item.get("line") and item.get("text") and _is_cond_branch(item)]
    if valid_branches:
        branch = valid_branches[0]
        emit("branch", branch["text"], f'「{unit["title"]}」在第 {branch["line"]} 行的分支条件是什么？',
             [item for item in others("branches")
              if item["evidence"]["line"] > 0],
             "依据源码中的真实分支语句。", line=branch["line"])
    effects = _unit_field(unit, "side_effects")
    if effects and effects[0].get("category") and effects[0].get("line"):
        effect = effects[0]
        emit("side_effect", effect["category"],
             f'「{unit["title"]}」在第 {effect["line"]} 行产生哪类副作用？',
             others("side_effects"), "副作用类别由对应源码行的静态模式识别。",
             line=effect["line"])
    deps = _unit_field(unit, "deps")
    links = deps.get("callees") or deps.get("callers") or []
    links = [item for item in links if item.get("title")]
    if links:
        link = links[0]
        direction = "直接调用" if deps.get("callees") else "直接调用当前单元"
        stem = (f'「{unit["title"]}」{direction}的单元是哪一个？'
                if deps.get("callees") else f'哪个单元直接调用「{unit["title"]}」？')
        emit("call_chain", link["title"], stem, others("deps"),
             "依据索引中的真实调用边。")
    why = unit.get("why_design") or ""
    if why:
        emit("root_cause", why, f'为什么要这样设计「{unit["title"]}」？',
             others("why_design"), "依据学习卡记录的设计原因。")
    alternatives = _unit_field(unit, "alternatives")
    if alternatives:
        chosen = next((item for item in alternatives if item.get("chosen")), alternatives[0])
        text = chosen.get("text") if isinstance(chosen, dict) else str(chosen)
        if text:
            emit("tradeoff", text, f'「{unit["title"]}」最终采用的方案是什么？',
                 others("alternatives"), "依据学习卡记录的方案选择。")
    if steps:
        step = next((item for item in steps if item.get("line")), steps[0])
        line = int(step.get("line") or 0)
        if line:
            emit("counterfactual", step.get("text") or "",
                 f'「{unit["title"]}」在第 {line} 行实际执行的步骤是什么？',
                 others("steps"), "依据该行对应的摘要步骤证据。", line=line)
    snippet = str((unit.get("evidence") or {}).get("snippet") or "")
    code_lines = _usable_code_lines(snippet)
    if code_lines:
        emit("code_cloze", code_lines[0],
             f'「{unit["title"]}」的源码中包含哪一行？',
             others("snippets"), "答案与源码证据中的实际代码行一致.",
             line=unit.get("start_line"))
    pitfalls = _unit_field(unit, "pitfalls")
    if pitfalls:
        pitfall = pitfalls[0].get("text") if isinstance(pitfalls[0], dict) else str(pitfalls[0])
        if pitfall:
            emit("misconception", pitfall, f'关于「{unit["title"]}」，哪一项是已记录的真实风险？',
                 others("pitfalls"), "依据学习卡记录的易错点。",
                 misconception=pitfall)
    anchor = _record(f'{unit.get("file_path")}:{unit.get("start_line")}', unit)
    if anchor:
        emit("anchor", anchor["text"], f'「{unit["title"]}」对应的源码位置是什么？',
             others("anchor"), "位置来自该学习卡的源码证据。",
             line=unit.get("start_line"))
    if questions:
        offset %= len(questions)
        questions = questions[offset:] + questions[:offset]
    return questions[:MAX_PER_UNIT]


def _ensure_tables(con):
    store.migrate_table_name(con, "learn_bank", "quiz_bank")
    con.executescript("""
        CREATE TABLE IF NOT EXISTS quiz_bank(
          id TEXT PRIMARY KEY, project_id TEXT NOT NULL, unit_id TEXT NOT NULL,
          unit_title TEXT, concept_id TEXT, qtype TEXT, template_ver INTEGER,
          stem TEXT, options TEXT, answer INTEGER, option_analysis TEXT,
          rationale TEXT, misconception TEXT, evidence TEXT, difficulty REAL,
          p_value REAL, n_attempts INTEGER DEFAULT 0, content_hash TEXT,
          created_at INTEGER, built_at INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_quiz_bank_project_type ON quiz_bank(project_id,qtype);
        CREATE INDEX IF NOT EXISTS idx_quiz_bank_unit ON quiz_bank(project_id,unit_id);
        CREATE TABLE IF NOT EXISTS build_meta(key TEXT PRIMARY KEY, value TEXT);
    """)
    store.ensure_columns(con, "quiz_bank", (
        ("unit_title", "TEXT"), ("concept_id", "TEXT"), ("content_hash", "TEXT"),
        ("created_at", "INTEGER"), ("built_at", "INTEGER"),
    ))
    con.execute(
        "UPDATE quiz_bank SET created_at=COALESCE(created_at,built_at,"
        "CAST(strftime('%s','now') AS INTEGER)) WHERE created_at IS NULL"
    )


def ensure_tables(pid):
    con = store.open_sidecar(pid)
    try:
        _ensure_tables(con)
        con.commit()
    finally:
        con.close()


def _decode(row):
    item = dict(row)
    for key, default in (("options", []), ("option_analysis", []), ("evidence", {})):
        item[key] = _json(item.get(key), default)
    return item


def _all_units(pid):
    units = learn_units.list_units(pid, noise=True, boiler=True, limit=1000, offset=0)["items"]
    total = learn_units.list_units(pid, noise=True, boiler=True, limit=1)["total"]
    for offset in range(1000, total, 1000):
        units.extend(learn_units.list_units(
            pid, noise=True, boiler=True, limit=1000, offset=offset,
        )["items"])
    return units


def build(pid, force=False, unit_ids=None, kinds=None, qtypes=None, limit=None,
          include_boiler=False, on_progress=None):
    del force
    all_units = _all_units(pid)
    pools = {field: _candidate_records(all_units, field) for field in (
        "role", "outputs", "steps", "branches", "side_effects", "deps",
        "why_design", "alternatives", "pitfalls", "anchor", "snippets",
    )}
    wanted_ids = {str(item) for item in unit_ids} if unit_ids else None
    wanted_kinds = {str(item) for item in kinds} if kinds else None
    wanted_types = {str(item) for item in qtypes} if qtypes else None
    if wanted_types:
        invalid = wanted_types - set(QTYPES)
        if invalid:
            raise ValueError(f"不支持的题型：{', '.join(sorted(invalid))}")
    selected = [
        unit for unit in all_units
        if (include_boiler or not unit.get("boiler"))
        and (not wanted_ids or unit["id"] in wanted_ids)
        and (not wanted_kinds or unit.get("kind") in wanted_kinds)
    ]
    if limit:
        selected = selected[:max(0, int(limit))]
    questions, skipped = [], 0
    for index, unit in enumerate(selected):
        generated = _build_for_unit(unit, all_units, pools, offset=index * MAX_PER_UNIT)
        if wanted_types:
            generated = [item for item in generated if item["qtype"] in wanted_types]
        if not generated:
            skipped += 1
        questions.extend(generated)
        if on_progress and index % 100 == 0:
            on_progress(f"生成学习题 {index}/{len(selected)}")
    now = int(time.time())
    opts = {
        "unit_ids": sorted(wanted_ids) if wanted_ids else None,
        "kinds": sorted(wanted_kinds) if wanted_kinds else None,
        "qtypes": sorted(wanted_types) if wanted_types else None,
        "limit": limit, "include_boiler": bool(include_boiler),
    }
    con = store.open_sidecar(pid)
    try:
        _ensure_tables(con)
        snapshot = {
            row["id"]: (row["p_value"], row["n_attempts"])
            for row in con.execute(
                "SELECT id,p_value,n_attempts FROM quiz_bank WHERE project_id=?", (pid,)
            )
        }
        for question in questions:
            old = snapshot.get(question["id"])
            if old:
                question["p_value"], question["n_attempts"] = old
        with con:
            con.execute("DELETE FROM quiz_bank WHERE project_id=?", (pid,))
            con.executemany(
                "INSERT INTO quiz_bank(id,project_id,unit_id,unit_title,concept_id,qtype,"
                "template_ver,stem,options,answer,option_analysis,rationale,misconception,"
                "evidence,difficulty,p_value,n_attempts,content_hash,created_at,built_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [(
                    q["id"], pid, q["unit_id"], q["unit_title"], q.get("concept_id"),
                    q["qtype"], q["template_ver"], q["stem"],
                    json.dumps(q["options"], ensure_ascii=False), q["answer"],
                    json.dumps(q["option_analysis"], ensure_ascii=False), q["rationale"],
                    q["misconception"], json.dumps(q["evidence"], ensure_ascii=False),
                    q["difficulty"], q["p_value"], q["n_attempts"],
                    q.get("content_hash"), now, now,
                ) for q in questions],
            )
        by_type = {}
        for question in questions:
            by_type[question["qtype"]] = by_type.get(question["qtype"], 0) + 1
        dormant = {
            qtype: {"reason": reason, "units": len(selected)}
            for qtype, reason in DORMANT_REASONS.items()
            if not by_type.get(qtype)
        }
        stats = {
            "total": len(questions), "units": len(selected), "by_type": by_type,
            "skipped": skipped,
            "no_evidence": sum(not (unit.get("evidence") or {}).get("file_path")
                               for unit in selected),
            "dormant": dormant, "built_at": now,
        }
        meta = {
            "quiz_bank_built_at": str(now),
            "learn_bank_opts": json.dumps(opts, ensure_ascii=False, sort_keys=True),
            "quiz_bank_stats": json.dumps(stats, ensure_ascii=False, sort_keys=True),
            "learn_bank_src": json.dumps({
                "units": len(all_units), "selected": len(selected),
                "questions": len(questions), "template_ver": TEMPLATE_VER,
            }, ensure_ascii=False, sort_keys=True),
        }
        with con:
            con.executemany(
                "INSERT OR REPLACE INTO build_meta(key,value) VALUES(?,?)",
                list(meta.items()),
            )
        return stats
    finally:
        con.close()


def list_questions(pid, unit_id=None, qtype=None, difficulty=None, limit=100, offset=0):
    limit, offset = min(1000, max(1, int(limit))), max(0, int(offset))
    if not store.sidecar_path(pid).exists():
        return {"total": 0, "items": [], "limit": limit, "offset": offset}
    con = store.open_sidecar(pid, read_only=True)
    try:
        if "quiz_bank" not in learn_units._tables(con):
            return {"total": 0, "items": [], "limit": limit, "offset": offset}
        where, params = ["project_id=?"], [pid]
        if unit_id:
            where.append("unit_id=?")
            params.append(unit_id)
        if qtype:
            where.append("qtype=?")
            params.append(qtype)
        if difficulty is not None:
            where.append("difficulty=?")
            params.append(float(difficulty))
        clause = " AND ".join(where)
        total = con.execute(f"SELECT COUNT(*) FROM quiz_bank WHERE {clause}", params).fetchone()[0]
        rows = con.execute(
            f"SELECT * FROM quiz_bank WHERE {clause} ORDER BY unit_title,qtype,id LIMIT ? OFFSET ?",
            (*params, limit, offset),
        )
        return {"total": total, "items": [_decode(row) for row in rows],
                "limit": limit, "offset": offset}
    finally:
        con.close()


def question(pid, question_id):
    items = list_questions(pid, limit=1)
    if not items["total"]:
        return None
    con = store.open_sidecar(pid, read_only=True)
    try:
        row = con.execute(
            "SELECT * FROM quiz_bank WHERE project_id=? AND id=?", (pid, question_id)
        ).fetchone()
        return _decode(row) if row else None
    finally:
        con.close()


def question_detail(pid, question_id):
    return question(pid, question_id)


def unit_counts(pid):
    if not store.sidecar_path(pid).exists():
        return {}
    con = store.open_sidecar(pid, read_only=True)
    try:
        if "quiz_bank" not in learn_units._tables(con):
            return {}
        return {row[0]: row[1] for row in con.execute(
            "SELECT unit_id, COUNT(*) FROM quiz_bank WHERE project_id=? GROUP BY unit_id",
            (pid,),
        )}
    finally:
        con.close()


def _read_meta(con, key):
    try:
        row = con.execute("SELECT value FROM build_meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None
    except Exception:
        return None


def is_built(pid):
    if not store.sidecar_path(pid).exists():
        return False
    con = store.open_sidecar(pid, read_only=True)
    try:
        if "quiz_bank" not in learn_units._tables(con):
            return False
        return con.execute(
            "SELECT COUNT(*) FROM quiz_bank WHERE project_id=?", (pid,)
        ).fetchone()[0] > 0
    finally:
        con.close()


def is_stale(pid):
    if not is_built(pid):
        return True
    con = store.open_sidecar(pid, read_only=True)
    try:
        bank = _read_meta(con, "quiz_bank_built_at")
        units = (_read_meta(con, f"learn_units_built_at:{pid}")
                 or _read_meta(con, "learn_units_built_at"))
        if not bank:
            return True
        try:
            return bool(units) and float(units) > float(bank)
        except (TypeError, ValueError):
            return False
    finally:
        con.close()


def health(pid):
    result = list_questions(pid, limit=1000)
    questions = result["items"]
    by_type = {}
    units = {}
    for item in questions:
        by_type.setdefault(item["qtype"], []).append(item)
        units.setdefault(item["unit_id"], []).append(item)
    type_rows = [{
        "qtype": qtype, "count": len(rows),
        "avg_difficulty": round(sum(item["difficulty"] or 0 for item in rows) / len(rows), 2)
        if rows else 0.0,
        "dormant": not bool(rows), "reason": DORMANT_REASONS.get(qtype, ""),
    } for qtype in QTYPES for rows in [by_type.get(qtype, [])]]
    weak = sorted(
        ({"unit_id": uid, "unit_title": rows[0]["unit_title"], "questions": len(rows)}
         for uid, rows in units.items() if len(rows) < 2),
        key=lambda item: (item["questions"], item["unit_title"]),
    )
    attempted = [item for item in questions if item["n_attempts"]]
    too_easy = [
        item for item in attempted
        if item["n_attempts"] >= 20 and item["p_value"] is not None
        and item["p_value"] > 0.95
    ]
    ambiguous = [
        item for item in attempted
        if item["n_attempts"] >= 20 and item["p_value"] is not None
        and item["p_value"] < 0.2
    ]
    no_evidence = [item for item in questions if not item["evidence"].get("file_path")]
    covered_ids = set(units)
    uncovered = []
    if store.sidecar_path(pid).exists():
        con = store.open_sidecar(pid, read_only=True)
        try:
            if "learn_units" in learn_units._tables(con):
                uncovered = [
                    {"unit_id": row[0], "unit_title": row[1]}
                    for row in con.execute(
                        "SELECT id,title FROM learn_units WHERE project_id=? "
                        "AND noise=0 AND boiler=0 ORDER BY title LIMIT 200", (pid,)
                    )
                    if row[0] not in covered_ids
                ]
        finally:
            con.close()
    built_at = max((item.get("built_at") or 0 for item in questions), default=0) or None
    return {
        "bank": {
            "total": result["total"], "units": len(units),
            "anchored": len(questions) - len(no_evidence), "no_evidence": len(no_evidence),
            "avg_difficulty": round(sum(item["difficulty"] or 0 for item in questions) /
                                    len(questions), 2) if questions else 0.0,
            "built_at": built_at,
        },
        "by_type": type_rows, "weak_units": weak[:100],
        "too_easy": too_easy[:100], "ambiguous": ambiguous[:100],
        "uncovered_units": uncovered,
    }
