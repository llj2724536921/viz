# -*- coding: utf-8 -*-
"""Local persistence and lookup for AI coding session evidence."""
import json
import re
import time
from pathlib import Path

import agents
import changeledger
import semdiff
import store


def ensure_tables(pid):
    con = store.open_sidecar(pid)
    try:
        con.executescript("""
            CREATE TABLE IF NOT EXISTS ai_sessions(
              id TEXT PRIMARY KEY, project_id TEXT, agent TEXT, session_file TEXT,
              root TEXT, branch TEXT, cwd TEXT, model TEXT, first_prompt TEXT,
              started_at INTEGER, ended_at INTEGER, turn_count INTEGER, edit_count INTEGER,
              size INTEGER, mtime REAL, parent_session_id TEXT, is_subagent INTEGER
            );
            CREATE INDEX IF NOT EXISTS idx_ai_sessions_project
              ON ai_sessions(project_id,started_at);
            CREATE TABLE IF NOT EXISTS ai_turns(
              id TEXT PRIMARY KEY, session_id TEXT, project_id TEXT, seq INTEGER,
              role TEXT, kind TEXT, text TEXT, tools TEXT, ts INTEGER
            );
            CREATE INDEX IF NOT EXISTS idx_ai_turns_session
              ON ai_turns(project_id,session_id,seq);
            CREATE TABLE IF NOT EXISTS ai_edits(
              id TEXT PRIMARY KEY, session_id TEXT, project_id TEXT, turn_id TEXT,
              agent TEXT, tool TEXT, file_path TEXT, rel_path TEXT, old_string TEXT,
              new_string TEXT, old_hash TEXT, new_hash TEXT, ts INTEGER, kind TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_ai_edits_project_file
              ON ai_edits(project_id,rel_path,ts);
            CREATE TABLE IF NOT EXISTS session_files(
              path TEXT PRIMARY KEY, project_id TEXT, agent TEXT, mtime REAL, size INTEGER,
              parsed_at INTEGER, edits INTEGER, turns INTEGER, error TEXT
            );
            CREATE TABLE IF NOT EXISTS unit_attribution(
              unit_id TEXT PRIMARY KEY, project_id TEXT, change_set_id TEXT,
              verdict TEXT, confidence REAL, agent TEXT, session_id TEXT, edit_id TEXT,
              reason TEXT, evidence TEXT, computed_at INTEGER
            );
        """)
        con.commit()
    finally:
        con.close()


def _session_key(parsed):
    return f"{parsed['session'].get('agent', 'unknown')}:{parsed['session'].get('id', '')}"


def _file_metadata(path):
    try:
        info = Path(path).stat()
    except OSError:
        return None, None
    return info.st_mtime, info.st_size


def _save_session(pid, project, parsed):
    ensure_tables(pid)
    session = parsed["session"]
    session_id = _session_key(parsed)
    path = str(session.get("path") or "")
    mtime, size = _file_metadata(path) if path else (None, None)
    turns, edits = parsed.get("turns") or [], parsed.get("edits") or []
    now = int(time.time())
    con = store.open_sidecar(pid)
    try:
        with con:
            con.execute(
                "INSERT OR REPLACE INTO ai_sessions "
                "(id,project_id,agent,session_file,root,branch,cwd,model,first_prompt,"
                "started_at,ended_at,turn_count,edit_count,size,mtime,parent_session_id,"
                "is_subagent) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (session_id, pid, session.get("agent"), path, project["root"],
                 session.get("branch"), session.get("cwd"), session.get("model"),
                 next((item["text"][:1000] for item in turns if item.get("role") == "user"), ""),
                 session.get("started_at"), max(
                     (item.get("ts") or 0 for item in turns + edits), default=None
                 ), len(turns), len(edits), size, mtime, session.get("parent_session_id"),
                 int(bool(session.get("is_subagent")))),
            )
            con.execute("DELETE FROM ai_turns WHERE project_id=? AND session_id=?",
                        (pid, session_id))
            con.execute("DELETE FROM ai_edits WHERE project_id=? AND session_id=?",
                        (pid, session_id))
            turn_id_map = {}
            for index, turn in enumerate(turns):
                turn_id = f"{session_id}:turn:{index}"
                if turn.get("id"):
                    turn_id_map[turn["id"]] = turn_id
                con.execute(
                    "INSERT INTO ai_turns VALUES(?,?,?,?,?,?,?,?,?)",
                    (turn_id, session_id, pid, index, turn.get("role", ""),
                     turn.get("kind"), str(turn.get("text") or "")[:12000],
                     json.dumps(turn.get("tools") or [], ensure_ascii=False),
                     turn.get("ts")),
                )
            for index, edit in enumerate(edits):
                edit_id = f"{session_id}:{edit.get('id') or f'edit:{index}'}"
                con.execute(
                    "INSERT OR REPLACE INTO ai_edits VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (edit_id, session_id, pid, turn_id_map.get(edit.get("turn_id")),
                     edit.get("agent"),
                     edit.get("kind"), edit.get("file_path"), edit.get("file_path"),
                     edit.get("old"), edit.get("new"), edit.get("old_hash"),
                     edit.get("new_hash"), edit.get("ts"), edit.get("kind")),
                )
            if path and mtime is not None:
                con.execute(
                    "INSERT OR REPLACE INTO session_files "
                    "(path,project_id,agent,mtime,size,parsed_at,edits,turns,error) "
                    "VALUES(?,?,?,?,?,?,?,?,NULL)",
                    (path, pid, session.get("agent"), mtime, size, now, len(edits), len(turns)),
                )
    finally:
        con.close()
    return {"session_id": session_id, "turns": len(turns), "edits": len(edits)}


def ingest(pid, project, on_progress=None, force=False, max_files=400, agents_list=None):
    ensure_tables(pid)
    if isinstance(agents_list, str):
        names = [name.strip() for name in agents_list.split(",") if name.strip()]
    elif agents_list is None:
        names = list(agents.AGENT_ROOTS)
    elif isinstance(agents_list, (list, tuple)):
        names = list(agents_list)
    else:
        raise ValueError("agents 必须是 agent 名称列表")
    unknown = [name for name in names if name not in agents.AGENT_ROOTS]
    if unknown:
        raise ValueError(f"不支持的 agent：{', '.join(map(str, unknown))}")
    discovered = []
    for agent_name in names:
        for path in agents.discover_file(agent_name, project["root"]):
            mtime, size = _file_metadata(path)
            discovered.append((mtime or 0, agent_name, path, mtime, size))
    discovered.sort(key=lambda item: item[0], reverse=True)
    discovered = discovered[:min(2000, max(1, int(max_files)))]
    saved = skipped = errors = 0
    for _, agent_name, path, mtime, size in discovered:
        path = str(path)
        if not force and mtime is not None:
            con = store.open_sidecar(pid, read_only=True)
            try:
                previous = con.execute(
                    "SELECT mtime,size FROM session_files WHERE project_id=? AND path=?",
                    (pid, path),
                ).fetchone()
            finally:
                con.close()
            if previous and previous["mtime"] == mtime and previous["size"] == size:
                skipped += 1
                continue
        try:
            if on_progress:
                on_progress(f"解析 {agent_name} 会话：{Path(path).name}")
            parsed = agents.parse_file(agent_name, path, project["root"])
            if parsed is None:
                skipped += 1
                continue
            _save_session(pid, project, parsed)
            saved += 1
        except (OSError, ValueError, RuntimeError) as error:
            errors += 1
            if on_progress:
                on_progress(f"会话入库失败 {path}: {error}")
    return {"sessions": saved, "skipped": skipped, "errors": errors,
            "summary": sessions_summary(pid)}


def sessions_summary(pid):
    ensure_tables(pid)
    con = store.open_sidecar(pid, read_only=True)
    try:
        row = con.execute(
            "SELECT COUNT(*),COALESCE(SUM(edit_count),0) "
            "FROM ai_sessions WHERE project_id=?",
            (pid,),
        ).fetchone()
        edit_summary = con.execute(
            "SELECT COUNT(DISTINCT rel_path),MIN(ts),MAX(ts) "
            "FROM ai_edits WHERE project_id=?", (pid,),
        ).fetchone()
        models = [item["model"] for item in con.execute(
            "SELECT DISTINCT model FROM ai_sessions "
            "WHERE project_id=? AND model IS NOT NULL ORDER BY model", (pid,),
        )]
        return {"sessions": row[0], "edits": row[1], "files": edit_summary[0],
                "first": edit_summary[1], "last": edit_summary[2], "models": models}
    finally:
        con.close()


def timeline(pid, limit=200):
    ensure_tables(pid)
    limit = min(1000, max(1, int(limit)))
    con = store.open_sidecar(pid, read_only=True)
    try:
        rows = con.execute(
            "SELECT e.id,e.session_id,e.agent,e.tool,e.rel_path,e.ts,e.kind,"
            "s.model,s.first_prompt FROM ai_edits e LEFT JOIN ai_sessions s "
            "ON s.project_id=e.project_id AND s.id=e.session_id "
            "WHERE e.project_id=? ORDER BY e.ts DESC,e.id LIMIT ?",
            (pid, limit),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        con.close()


def timeline_events(pid, limit=200):
    ensure_tables(pid)
    changeledger.ensure_tables(pid)
    limit = min(1000, max(1, int(limit)))
    con = store.open_sidecar(pid, read_only=True)
    try:
        sessions = con.execute(
            "SELECT id,agent,branch,model,first_prompt,started_at,ended_at,"
            "turn_count,edit_count FROM ai_sessions WHERE project_id=?",
            (pid,),
        ).fetchall()
        commits = con.execute(
            "SELECT id,kind,sha,branch,author,subject,committed_at,ingested_at,"
            "unit_count,behavior_count FROM change_sets WHERE project_id=?",
            (pid,),
        ).fetchall()
    finally:
        con.close()
    items = [{
        "type": "session", "id": item["id"], "ts": item["started_at"],
        "title": item["first_prompt"] or f"{item['agent']} 会话",
        "kind": item["agent"], "sha": None, "author": None,
        "behavior": 0, "units": item["edit_count"], "model": item["model"],
        "branch": item["branch"], "turns": item["turn_count"],
        "edits": item["edit_count"], "end": item["ended_at"],
    } for item in sessions]
    items.extend({
        "type": "commit", "id": item["id"], "ts": item["committed_at"] or item["ingested_at"],
        "title": item["subject"], "kind": item["kind"], "sha": item["sha"],
        "author": item["author"], "behavior": item["behavior_count"],
        "units": item["unit_count"], "model": None, "branch": item["branch"],
        "turns": 0, "edits": 0, "end": None,
    } for item in commits)
    items.sort(key=lambda item: (item.get("ts") or 0, item["type"], item["id"]), reverse=True)
    return items[:limit]


def attribution_summary(pid):
    ensure_tables(pid)
    con = store.open_sidecar(pid, read_only=True)
    try:
        rows = con.execute(
            "SELECT verdict,COUNT(*) AS n FROM unit_attribution "
            "WHERE project_id=? GROUP BY verdict", (pid,),
        ).fetchall()
        result = {key: 0 for key in ("ai", "human", "mixed", "unknown")}
        for row in rows:
            if row["verdict"] in result:
                result[row["verdict"]] = row["n"]
        return result
    finally:
        con.close()


def resolve_session_id(pid, session_id):
    ensure_tables(pid)
    con = store.open_sidecar(pid, read_only=True)
    try:
        row = con.execute(
            "SELECT id FROM ai_sessions WHERE project_id=? AND "
            "(id=? OR id LIKE ? OR parent_session_id=?) "
            "ORDER BY (id=?) DESC,is_subagent ASC,edit_count DESC LIMIT 1",
            (pid, session_id, f"%:{session_id}", session_id, session_id),
        ).fetchone()
        return row["id"] if row else None
    finally:
        con.close()


def session_detail(pid, session_id, limit=200):
    ensure_tables(pid)
    session_id = resolve_session_id(pid, session_id)
    if not session_id:
        return None
    limit = min(1000, max(1, int(limit)))
    con = store.open_sidecar(pid, read_only=True)
    try:
        session = con.execute(
            "SELECT * FROM ai_sessions WHERE project_id=? AND id=?", (pid, session_id)
        ).fetchone()
        turns = con.execute(
            "SELECT * FROM ai_turns WHERE project_id=? AND session_id=? "
            "ORDER BY seq LIMIT ?", (pid, session_id, limit),
        ).fetchall()
        edits = con.execute(
            "SELECT * FROM ai_edits WHERE project_id=? AND session_id=? "
            "ORDER BY ts,id LIMIT ?", (pid, session_id, limit),
        ).fetchall()
        return {"session": dict(session),
                "turns": [dict(row) for row in turns],
                "edits": [dict(row) for row in edits]}
    finally:
        con.close()


def attribution_for_set(pid, set_id):
    ensure_tables(pid)
    con = store.open_sidecar(pid, read_only=True)
    try:
        rows = con.execute(
            "SELECT * FROM unit_attribution WHERE project_id=? AND change_set_id=?",
            (pid, set_id),
        ).fetchall()
        output = {}
        for row in rows:
            item = dict(row)
            try:
                item["evidence"] = json.loads(item.get("evidence") or "{}")
            except json.JSONDecodeError:
                item["evidence"] = {}
            output[item["unit_id"]] = item
        return output
    finally:
        con.close()


def _find(haystack, needle):
    if not needle:
        return None
    position = haystack.find(needle)
    if position >= 0:
        return position, position + len(needle)
    parts = re.split(r"\s+", needle.strip())
    if not parts or not any(parts):
        return None
    pattern = r"\s+".join(re.escape(part) for part in parts)
    match = re.search(pattern, haystack)
    return (match.start(), match.end()) if match else None


def replay_edits(old_text, edits):
    text = old_text or ""
    for edit in sorted(edits, key=lambda item: (item.get("ts") or 0, item.get("id") or "")):
        kind = str(edit.get("kind") or "").lower()
        old, new = edit.get("old_string"), edit.get("new_string")
        if old is None:
            old = edit.get("old")
        if new is None:
            new = edit.get("new")
        if "write" in kind or kind == "add":
            if isinstance(new, str):
                text = new
            continue
        if not isinstance(old, str) or not isinstance(new, str):
            continue
        span = _find(text, old)
        if span:
            text = text[:span[0]] + new + text[span[1]:]
    return text


def _unit_text(source, unit, position):
    source = source or ""
    stable_key = unit.get("stable_key") or ""
    if "|" in stable_key:
        file_path, kind, qualified = stable_key.rsplit("|", 2)
        symbol = next((item for item in semdiff.symbols_of(source, file_path)
                       if item["kind"] == kind and item["qualified"] == qualified), None)
        if symbol:
            lines = source.splitlines(keepends=True)
            return "".join(lines[symbol["start_line"] - 1:symbol["end_line"]])
    start = unit.get(f"{position}_start")
    end = unit.get(f"{position}_end")
    if start is None:
        return source
    lines = source.splitlines(keepends=True)
    return "".join(lines[max(0, start - 1):max(start, end or start)])


def attribute_unit(pid, project, set_id, unit, old_text, new_text,
                   t0=None, t1=None, any_ai_file=False, session_covered=False,
                   replayed=None):
    old_text, new_text = old_text or "", new_text or ""
    evidence = {"file_path": unit.get("file_path"), "window": [t0, t1]}
    if replayed is None:
        con = store.open_sidecar(pid, read_only=True)
        try:
            where = ["project_id=?", "rel_path=?"]
            values = [pid, unit.get("file_path")]
            if t0 is not None:
                where.append("(ts IS NULL OR ts>=?)")
                values.append(t0)
            if t1 is not None:
                where.append("(ts IS NULL OR ts<=?)")
                values.append(t1)
            rows = con.execute(
                "SELECT * FROM ai_edits WHERE " + " AND ".join(where)
                + " ORDER BY COALESCE(ts,0),id", values,
            ).fetchall()
        finally:
            con.close()
        edits = [dict(row) for row in rows]
        evidence["edit_ids"] = [item["id"] for item in edits]
        hashed = [item for item in edits if item.get("kind") == "attributed_hash"]
        if hashed:
            item = hashed[-1]
            return {"verdict": "ai", "confidence": "low", "agent": item["agent"],
                    "session_id": item["session_id"], "edit_id": item["id"],
                    "reason": "仅有编辑哈希，无法定位到具体符号",
                    "evidence": evidence}
        replayed = replay_edits(old_text, edits)
        old_symbol = _unit_text(old_text, unit, "old")
        final_symbol = _unit_text(new_text, unit, "new")
        ai_symbol = _unit_text(replayed, unit, "new")
        evidence["replayed"] = ai_symbol != old_symbol
        if ai_symbol == final_symbol and old_symbol != final_symbol:
            verdict, confidence, reason = "ai", "high", "重放 AI 编辑后与提交内容一致"
        elif ai_symbol != old_symbol and ai_symbol != final_symbol:
            verdict, confidence, reason = "mixed", "medium", "AI 编辑后仍与最终内容不同"
        elif old_symbol != final_symbol:
            verdict, confidence, reason = (
                ("human", "medium", "会话窗口内该文件未发现可重放的 AI 编辑")
                if session_covered else
                ("unknown", "low", "未找到覆盖该变更窗口的 AI 会话")
            )
        elif edits:
            verdict, confidence, reason = "ai", "medium", "仅观察到格式或移动类编辑"
        else:
            verdict, confidence, reason = "unknown", "low", "没有可归因的编辑证据"
        selected = edits[-1] if edits and verdict in {"ai", "mixed"} else {}
        return {"verdict": verdict, "confidence": confidence,
                "agent": selected.get("agent"), "session_id": selected.get("session_id"),
                "edit_id": selected.get("id"), "reason": reason, "evidence": evidence}
    old_symbol = _unit_text(old_text, unit, "old")
    final_symbol = _unit_text(new_text, unit, "new")
    ai_symbol = _unit_text(replayed, unit, "new")
    if ai_symbol == final_symbol and old_symbol != final_symbol:
        verdict, confidence, reason = "ai", "high", "重放 AI 编辑后与提交内容一致"
    elif ai_symbol != old_symbol and ai_symbol != final_symbol:
        verdict, confidence, reason = "mixed", "medium", "AI 编辑后仍与最终内容不同"
    elif old_symbol != final_symbol:
        verdict, confidence, reason = (
            ("human", "medium", "会话窗口内该文件未发现可重放的 AI 编辑")
            if session_covered else
            ("unknown", "low", "未找到覆盖该变更窗口的 AI 会话")
        )
    else:
        verdict, confidence, reason = "unknown", "low", "没有可归因的编辑证据"
    return {"verdict": verdict, "confidence": confidence, "agent": None,
            "session_id": None, "edit_id": None, "reason": reason, "evidence": evidence}


def _set_window(root, change_set):
    base, target = change_set.get("base"), change_set.get("target")
    kind = change_set.get("kind")
    if kind == "working":
        start = None
        if base:
            _, start, _ = changeledger._commit_metadata(root, base)
        return start, int(time.time())
    start = end = None
    if base:
        _, start, _ = changeledger._commit_metadata(root, base)
    if target:
        _, end, _ = changeledger._commit_metadata(root, target)
    return start, end


def attribute_change(pid, project, set_id, units=None, on_progress=None):
    ensure_tables(pid)
    con = store.open_sidecar(pid, read_only=True)
    try:
        change_set = con.execute(
            "SELECT * FROM change_sets WHERE project_id=? AND id=?", (pid, set_id)
        ).fetchone()
    finally:
        con.close()
    if not change_set:
        return {"units": 0, "ai": 0, "human": 0, "mixed": 0, "unknown": 0}
    change_set = dict(change_set)
    start, end = _set_window(project["root"], change_set)
    selected = units or changeledger.list_changes(pid, set_id=set_id, limit=1000)["items"]
    con = store.open_sidecar(pid, read_only=True)
    try:
        active_sessions = con.execute(
            "SELECT COUNT(*) FROM ai_sessions WHERE project_id=? "
            "AND (started_at IS NULL OR (? IS NULL OR started_at<=?)) "
            "AND (ended_at IS NULL OR (? IS NULL OR ended_at>=?) OR started_at IS NULL)",
            (pid, end, end, start, start),
        ).fetchone()[0]
    finally:
        con.close()
    counts = {"units": 0, "ai": 0, "human": 0, "mixed": 0, "unknown": 0}
    now = int(time.time())
    for unit in selected:
        relative = unit["file_path"]
        old_text = changeledger._git_file(project["root"], change_set.get("base"), relative)
        if change_set["kind"] == "working":
            new_text = changeledger._safe_file(project["root"], relative) or ""
        else:
            new_text = changeledger._git_file(
                project["root"], change_set.get("target"), relative
            )
        result = attribute_unit(
            pid, project, set_id, unit, old_text, new_text,
            t0=start, t1=end, session_covered=active_sessions > 0,
        )
        con = store.open_sidecar(pid)
        try:
            with con:
                con.execute(
                    "INSERT OR REPLACE INTO unit_attribution "
                    "(unit_id,project_id,change_set_id,verdict,confidence,agent,session_id,"
                    "edit_id,reason,evidence,computed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (unit["id"], pid, set_id, result["verdict"], result["confidence"],
                     result.get("agent"), result.get("session_id"), result.get("edit_id"),
                     result["reason"], json.dumps(result["evidence"], ensure_ascii=False), now),
                )
        finally:
            con.close()
        counts["units"] += 1
        counts[result["verdict"]] += 1
        if on_progress and counts["units"] % 20 == 0:
            on_progress(f"已归因 {counts['units']} 个变更单元")
    return counts


def attribute_all(pid, project, on_progress=None, limit=50):
    ensure_tables(pid)
    con = store.open_sidecar(pid, read_only=True)
    try:
        sets = con.execute(
            "SELECT id FROM change_sets WHERE project_id=? "
            "ORDER BY ingested_at DESC LIMIT ?", (pid, min(500, max(1, int(limit)))),
        ).fetchall()
    finally:
        con.close()
    results = []
    for item in sets:
        results.append({"set_id": item["id"],
                        **attribute_change(pid, project, item["id"], on_progress=on_progress)})
    return results
