# -*- coding: utf-8 -*-
"""Concept learning paths, deterministic quizzes, and SM-2 review scheduling."""
import hashlib
import json
import random
import time

import concepts
import store

QUIZ_TYPES = ("define", "prerequisite", "anchor", "level")


def _load_concepts(pid, category=None):
    rows = concepts.list_concepts(pid, category=category, sort="name", order="asc",
                                 limit=1000)["items"]
    return rows


def learning_path(pid: str, category=None, limit=300, mode="unit"):
    if mode == "concept":
        return _learning_path_concepts(pid, category, limit)
    if mode != "unit":
        raise ValueError("mode 必须是 unit 或 concept")
    if store.sidecar_path(pid).exists():
        con = store.open_sidecar(pid, read_only=True)
        try:
            has_units = _has_table(con, "learn_units")
        finally:
            con.close()
        if has_units:
            result = learning_path_units(pid, limit)
            if result["mode"] == "concept":
                result["warning"] = "暂无学习单元，当前展示概念级路径"
            return result
    result = _learning_path_concepts(pid, category, limit)
    result["warning"] = "学习单元数据尚未构建，当前展示概念级路径"
    return result


def _load_unit_graph(pid):
    con = store.open_sidecar(pid, read_only=True)
    try:
        units = [dict(row) for row in con.execute(
            "SELECT * FROM learn_units WHERE project_id=? ORDER BY title,id", (pid,)
        )]
        edges = [dict(row) for row in con.execute("SELECT src,dst,kind FROM learn_edges")]
        return units, edges
    finally:
        con.close()


def _progress_maps(pid):
    if not store.sidecar_path(pid).exists():
        return {}
    con = store.open_sidecar(pid, read_only=True)
    try:
        if not _has_table(con, "review_state"):
            return {}
        return {row["concept_id"]: dict(row) for row in con.execute(
            "SELECT concept_id,reps,lapses,status,due_at,last_grade FROM review_state WHERE project_id=?",
            (pid,),
        )}
    finally:
        con.close()


def _has_table(con, name):
    return con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _depths(units, edges):
    ids = {str(item.get("id")) for item in units}
    requirements = {node_id: set() for node_id in ids}
    for edge in edges:
        source, target = str(edge.get("src") or ""), str(edge.get("dst") or "")
        if source in ids and target in ids:
            requirements[target].add(source)
    depths, pending = {}, set(ids)
    cycles = set()
    while pending:
        ready = sorted(node_id for node_id in pending if requirements[node_id] <= depths.keys())
        if not ready:
            next_depth = max(depths.values(), default=-1) + 1
            cycles.update(pending)
            for node_id in sorted(pending):
                depths[node_id] = next_depth
            break
        for node_id in ready:
            depths[node_id] = max((depths[item] for item in requirements[node_id]), default=-1) + 1
            pending.remove(node_id)
    return depths, cycles


def learning_path_units(pid: str, limit=300):
    units, edges = _load_unit_graph(pid)
    if not units:
        return _learning_path_concepts(pid, None, limit)
    depths, cycles = _depths(units, edges)
    progress = _progress_maps(pid)
    prerequisites = {}
    for edge in edges:
        prerequisites.setdefault(str(edge["dst"]), set()).add(str(edge["src"]))
    stages = {}
    for unit in units:
        unit_id = str(unit["id"])
        state = progress.get(str(unit.get("ref_id") or unit_id), {})
        status = "mastered" if state.get("status") == "mastered" else (
            "learned" if state.get("status") in {"learning", "review"} else "todo"
        )
        item = {
            "id": unit_id, "title": unit.get("title") or unit_id,
            "kind": unit.get("kind") or "", "module": unit.get("module") or "",
            "file_path": unit.get("file_path") or "",
            "level": unit.get("level") or "", "role": unit.get("role") or "",
            "status": status, "step": depths.get(unit_id, 0),
            "requires_count": len(prerequisites.get(unit_id, ())),
            "line": unit.get("start_line") or 0,
        }
        stages.setdefault(depths.get(unit_id, 0), []).append(item)
    limit = min(2000, max(1, int(limit)))
    output = []
    for depth, items in sorted(stages.items()):
        selected = items[:limit]
        has_cycle = any(item["id"] in cycles for item in selected)
        output.append({"stage": len(output) + 1, "depth": depth,
                       "items": selected, "count": len(selected),
                       "cycle": has_cycle,
                       "title": "待理清（存在循环先修）" if has_cycle else f"阶段 {len(output) + 1}"})
    flat = [item for stage in output for item in stage["items"]]
    next_item = next((item for item in flat if item["status"] == "todo"),
                     next((item for item in flat if item["status"] == "learned"), None))
    return {
        "mode": "unit", "stages": output,
        "next": {"id": next_item["id"], "action": "practice" if next_item["status"] == "learned" else "read"}
        if next_item else None,
        "stats": {"units": len(flat), "stages": len(output),
                  "todo": sum(item["status"] == "todo" for item in flat),
                  "learned": sum(item["status"] == "learned" for item in flat),
                  "mastered": sum(item["status"] == "mastered" for item in flat)},
    }


def _learning_path_concepts(pid, category=None, limit=300):
    items = _load_concepts(pid, category)
    depths, cycles = _depths(
        items,
        [{"src": concepts.normalize_name(name), "dst": item["id"]}
         for item in items for name in item.get("prerequisites", [])],
    )
    progress = _progress_maps(pid)
    stages = {}
    for item in items:
        state = progress.get(item["id"], {})
        status = "mastered" if state.get("status") == "mastered" else (
            "learned" if state.get("status") in {"learning", "review"} else "todo"
        )
        row = {
            "id": item["id"], "name": item["name"], "level": item["level"],
            "category": item["category"], "one_liner": item["one_liner"],
            "status": status, "ref_count": item["ref_count"],
            "flow_count": item["flow_count"],
            "requires": [concepts.normalize_name(name) for name in item["prerequisites"]],
            "step": depths.get(item["id"], 0),
        }
        stages.setdefault(depths.get(item["id"], 0), []).append(row)
    limit = min(2000, max(1, int(limit)))
    output = []
    for depth, rows in sorted(stages.items()):
        selected = rows[:limit]
        has_cycle = any(item["id"] in cycles for item in selected)
        output.append({"stage": len(output) + 1, "depth": depth,
                       "items": selected, "count": len(selected),
                       "cycle": has_cycle,
                       "title": "待理清（存在循环先修）" if has_cycle else f"阶段 {len(output) + 1}"})
    flat = [item for stage in output for item in stage["items"]]
    next_item = next((item for item in flat if item["status"] == "todo"),
                     next((item for item in flat if item["status"] == "learned"), None))
    return {
        "mode": "concept", "stages": output,
        "next": {"id": next_item["id"], "action": "practice" if next_item["status"] == "learned" else "read"}
        if next_item else None,
        "stats": {"concepts": len(flat), "stages": len(output),
                  "todo": sum(item["status"] == "todo" for item in flat),
                  "learned": sum(item["status"] == "learned" for item in flat),
                  "mastered": sum(item["status"] == "mastered" for item in flat)},
    }


def _refs_by_concept(pid, ids):
    if not ids or not store.sidecar_path(pid).exists():
        return {}
    con = store.open_sidecar(pid, read_only=True)
    try:
        placeholders = ",".join("?" * len(ids))
        grouped = {}
        for row in con.execute(
            "SELECT concept_id,node_id,node_name,file_path,line,note FROM concept_refs "
            f"WHERE concept_id IN ({placeholders}) ORDER BY file_path,line", ids
        ):
            grouped.setdefault(row["concept_id"], []).append(dict(row))
        return grouped
    finally:
        con.close()


def _qid(*parts):
    return hashlib.sha256("\x1f".join(map(str, parts)).encode("utf-8")).hexdigest()[:20]


def _shuffle(rng, items):
    result = list(items)
    rng.shuffle(result)
    return result


def _make_options(rng, correct, pool, n=4):
    correct = str(correct or "")
    options = []
    seen = {concepts.normalize_name(correct)}
    for item in _shuffle(rng, pool):
        value = str(item or "").strip()
        key = concepts.normalize_name(value)
        if value and key and key not in seen:
            options.append(value)
            seen.add(key)
        if len(options) >= n - 1:
            break
    options.append(correct)
    options = _shuffle(rng, options)
    return options, options.index(correct)


def build_quiz(pid: str, count=10, types=None, category=None, seed=None, only=None):
    items = _load_concepts(pid, category)
    if only:
        if isinstance(only, str):
            only = [item for item in only.split(",") if item]
        allowed = {str(item) for item in only}
        items = [item for item in items if item["id"] in allowed or item["name"] in allowed]
    if not items:
        return {"count": 0, "questions": [], **({"seed": seed} if seed is not None else {})}
    seed = int(seed) if seed is not None else random.SystemRandom().randrange(0, 2**31)
    rng = random.Random(seed)
    requested = [item.strip() for item in types.split(",")] if isinstance(types, str) else list(types or QUIZ_TYPES)
    requested = [item for item in requested if item]
    invalid_types = [item for item in requested if item not in QUIZ_TYPES]
    if invalid_types:
        raise ValueError(f"不支持的题型：{', '.join(invalid_types)}")
    requested = requested or list(QUIZ_TYPES)
    refs = _refs_by_concept(pid, [item["id"] for item in items])
    all_names = [item["name"] for item in items]
    all_levels = [item["level"] for item in items if item["level"]]
    anchors = [ref.get("node_name") or ref.get("file_path") for rows in refs.values() for ref in rows]
    questions = []
    candidates = _shuffle(rng, items)
    for index in range(min(60, max(0, int(count)))):
        item = candidates[index % len(candidates)]
        kind = requested[index % len(requested)]
        if kind == "define":
            correct = item["one_liner"] or "未记录概念说明"
            pool = [other["one_liner"] for other in items]
            stem = f"“{item['name']}”在项目中的核心含义是什么？"
            explain = item["why"] or item["how_in_project"]
        elif kind == "prerequisite":
            correct = item["prerequisites"][0] if item["prerequisites"] else "无前置概念"
            pool = all_names
            stem = f"学习“{item['name']}”前应先掌握什么？"
            explain = "、".join(item["prerequisites"]) or "该概念没有记录先修要求。"
        elif kind == "anchor":
            refs_for_item = refs.get(item["id"], [])
            if not refs_for_item:
                continue
            anchor = refs_for_item[0]
            correct = anchor.get("node_name") or anchor.get("file_path") or "未标注源码锚点"
            pool = anchors
            stem = f"哪个代码符号是“{item['name']}”的源码锚点？"
            explain = f"{anchor.get('file_path','')}:{anchor.get('line',0)}"
        else:
            correct, pool = item["level"] or "未分级", all_levels
            stem = f"“{item['name']}”的学习层级标记是什么？"
            explain = item["one_liner"]
        options, answer = _make_options(rng, correct, pool)
        questions.append({
            "id": _qid(seed, index, item["id"], kind), "kind": kind,
            "concept_id": item["id"], "concept_name": item["name"],
            "level": item["level"], "stem": stem, "options": options,
            "answer": answer, "explain": explain,
        })
    return {"count": len(questions), "questions": questions, "seed": seed}


def ensure_review_tables(pid):
    con = store.open_sidecar(pid)
    try:
        con.executescript("""
            CREATE TABLE IF NOT EXISTS review_state(
              concept_id TEXT PRIMARY KEY, project_id TEXT, ease REAL DEFAULT 2.5,
              interval_days REAL DEFAULT 0, reps INTEGER DEFAULT 0, lapses INTEGER DEFAULT 0,
              due_at INTEGER, last_at INTEGER, last_grade INTEGER, status TEXT DEFAULT 'new'
            );
            CREATE TABLE IF NOT EXISTS review_log(
              id INTEGER PRIMARY KEY AUTOINCREMENT, concept_id TEXT, grade INTEGER,
              at INTEGER, prev_interval REAL, next_interval REAL
            );
            CREATE INDEX IF NOT EXISTS idx_review_project_due ON review_state(project_id,due_at);
        """)
        con.commit()
    finally:
        con.close()


def _concept_exists(pid, concept_id):
    return concepts.concept_detail(pid, concept_id) is not None


def _sm2(ease, interval, reps, lapses, grade):
    ease = float(ease or 2.5)
    interval = float(interval or 0)
    reps, lapses = int(reps or 0), int(lapses or 0)
    if grade < 3:
        return max(1.3, ease - 0.2), 0.0, 0, lapses + 1
    reps += 1
    interval = 1.0 if reps == 1 else 6.0 if reps == 2 else interval * ease
    if grade == 5:
        ease += 0.1
    elif grade == 3:
        ease = max(1.3, ease - 0.15)
    return ease, interval, reps, lapses


def _status_of(reps, interval):
    if reps <= 0:
        return "new"
    if reps >= 3 and interval >= 21:
        return "mastered"
    return "learning" if interval < 6 else "review"


def review_grade(pid: str, concept_id: str, grade: int):
    if not isinstance(concept_id, str) or not concept_id.strip():
        raise ValueError("concept 必须是非空字符串")
    if isinstance(grade, bool) or not isinstance(grade, int) or grade not in {1, 3, 4, 5}:
        raise ValueError("grade 必须是 1、3、4 或 5")
    concept_id = concept_id.strip()
    if not _concept_exists(pid, concept_id):
        raise ValueError("概念不存在")
    ensure_review_tables(pid)
    now = int(time.time())
    con = store.open_sidecar(pid)
    try:
        row = con.execute(
            "SELECT ease,interval_days,reps,lapses FROM review_state "
            "WHERE project_id=? AND concept_id=?", (pid, concept_id),
        ).fetchone()
        old = dict(row) if row else {"ease": 2.5, "interval_days": 0, "reps": 0, "lapses": 0}
        ease, interval, reps, lapses = _sm2(
            old["ease"], old["interval_days"], old["reps"], old["lapses"], grade
        )
        status = _status_of(reps, interval)
        due_at = now + int(interval * 86400)
        con.execute(
            "INSERT OR REPLACE INTO review_state "
            "(concept_id,project_id,ease,interval_days,reps,lapses,due_at,last_at,last_grade,status) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (concept_id, pid, ease, interval, reps, lapses, due_at, now, grade, status),
        )
        con.execute(
            "INSERT INTO review_log(concept_id,grade,at,prev_interval,next_interval) VALUES(?,?,?,?,?)",
            (concept_id, grade, now, old["interval_days"], interval),
        )
        con.commit()
        return {"concept_id": concept_id, "ease": ease, "interval_days": interval,
                "reps": reps, "lapses": lapses, "due_at": due_at, "last_at": now,
                "last_grade": grade, "status": status}
    finally:
        con.close()


def review_queue(pid: str, limit=100, include_new=True, category=None):
    ensure_review_tables(pid)
    concepts_list = _load_concepts(pid, category)
    by_id = {item["id"]: item for item in concepts_list}
    now = int(time.time())
    con = store.open_sidecar(pid, read_only=True)
    try:
        states = {row["concept_id"]: dict(row) for row in con.execute(
            "SELECT * FROM review_state WHERE project_id=?", (pid,)
        )}
    finally:
        con.close()
    due, upcoming = [], []
    for concept_id, item in by_id.items():
        state = states.get(concept_id)
        if not state:
            if include_new:
                due.append({**item, "status": "new", "reps": 0, "lapses": 0,
                            "interval_days": 0, "due_at": 0})
            continue
        entry = {**item, **state}
        if int(state["due_at"] or 0) <= now:
            due.append(entry)
        else:
            upcoming.append(entry)
    due.sort(key=lambda item: (item.get("due_at") or 0, -(item.get("lapses") or 0),
                               item.get("level") or ""))
    upcoming.sort(key=lambda item: item.get("due_at") or 0)
    limit = min(1000, max(1, int(limit)))
    return {"due": due[:limit], "upcoming": upcoming[:limit],
            "stats": _review_stats(pid, due + upcoming, states)}


def _review_stats(pid, items, states=None):
    states = states if states is not None else _progress_maps(pid)
    scoped_ids = {item["id"] for item in items}
    scoped_states = [state for concept_id, state in states.items() if concept_id in scoped_ids]
    return {
        "total": len(items),
        "due_now": sum(1 for item in items if item.get("status") == "new"
                       or int(item.get("due_at") or 0) <= int(time.time())),
        "new": sum(1 for item in items if item.get("status") == "new"),
        "learning": sum(1 for item in scoped_states if item.get("status") == "learning"),
        "review": sum(1 for item in scoped_states if item.get("status") == "review"),
        "mastered": sum(1 for item in scoped_states if item.get("status") == "mastered"),
    }


def review_history(pid: str, limit=50):
    if not store.sidecar_path(pid).exists():
        return []
    con = store.open_sidecar(pid, read_only=True)
    try:
        if not _has_table(con, "review_log"):
            return []
        limit = min(500, max(1, int(limit)))
        return [dict(row) for row in con.execute(
            "SELECT concept_id,grade,at,prev_interval,next_interval FROM review_log "
            "ORDER BY at DESC,id DESC LIMIT ?", (limit,),
        )]
    finally:
        con.close()
