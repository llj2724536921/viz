# -*- coding: utf-8 -*-
"""Code-entity learning cards built from local graph and summary indexes."""
import hashlib
import json
import re
import time
from pathlib import Path

import store

UNIT_KINDS = {
    "class", "interface", "function", "method", "type_alias", "struct", "enum", "route",
}
RETELL_THRESHOLD = 60.0
_SUMMARY_HEADERS = {
    "作用": "role", "输入": "inputs", "输出": "outputs",
    "内部逻辑": "logic", "依赖": "dependencies", "副作用": "side_effects",
}
_BRANCH = re.compile(
    r"\b(if|else\s+if|else|switch|case|catch|except|when|for|while|foreach)\b"
    r"[^\n;{]*",
    re.I,
)
_STOP_TERMS = {"系统", "项目", "当前", "可以", "如果", "然后", "以及", "进行", "通过", "实现", "这个"}


def _tables(con, db_name="main"):
    return {row[0] for row in con.execute(
        f"SELECT name FROM {db_name}.sqlite_master WHERE type='table'"
    )}


def _table_rows(con, table, db_name="main"):
    if table not in _tables(con, db_name):
        return []
    try:
        return [dict(row) for row in con.execute(f"SELECT * FROM {db_name}.{table}")]
    except Exception:
        return []


def _json(value, fallback):
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value) if value else fallback
    except (TypeError, json.JSONDecodeError):
        return fallback


def parse_summary(text):
    text = str(text or "").strip()
    result = {key: "" for key in _SUMMARY_HEADERS.values()}
    if not text:
        return result
    header = re.compile(r"【(" + "|".join(map(re.escape, _SUMMARY_HEADERS)) + r")】")
    matches = list(header.finditer(text))
    if not matches:
        result["role"] = text[:1200]
        result["logic"] = text
        return result
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        result[_SUMMARY_HEADERS[match.group(1)]] = text[match.end():end].strip(" \n:：")
    return result


def split_steps(text, limit=10):
    text = str(text or "").strip()
    if not text:
        return []
    numbered = re.split(r"(?m)^\s*(?:\d+[.)、]|[-*])\s+", "\n" + text)
    if len(numbered) > 2:
        return [item.strip() for item in numbered[1:limit + 1] if item.strip()]
    parts = re.split(r"(?<=[。；;])\s*", text)
    return [item.strip(" 。；;") for item in parts[:limit] if item.strip(" 。；;")]


def _hash(*parts):
    raw = "|".join(str(part or "") for part in parts)
    return hashlib.sha1(raw.encode("utf-8", errors="replace")).hexdigest()[:16]


def _relative_file(root, value):
    if not value:
        return ""
    path = Path(str(value))
    if path.is_absolute():
        try:
            path = path.resolve().relative_to(Path(root).resolve())
        except (ValueError, OSError):
            return ""
    normalized = path.as_posix()
    return normalized if not normalized.startswith("../") else ""


def _source(root, file_path, start, end):
    path = Path(root) / file_path
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    low = max(1, int(start or 1))
    high = min(len(lines), int(end or low))
    if high < low:
        high = low
    return "\n".join(lines[low - 1:high])[:12000]


def _line_for_step(step, source, start_line):
    identifiers = set(re.findall(r"[A-Za-z_$][\w$]{2,}", step))
    candidates = []
    for offset, line in enumerate(source.splitlines()):
        score = sum(1 for identifier in identifiers if identifier in line)
        if score:
            candidates.append((score, offset))
    if not candidates:
        return 0
    score, offset = max(candidates, key=lambda item: (item[0], -item[1]))
    return int(start_line or 1) + offset if score else 0


def _params(signature):
    signature = str(signature or "")
    match = re.search(r"\((.*)\)", signature, re.S)
    if not match:
        return []
    content = match.group(1)
    values, current, depth = [], [], 0
    for char in content:
        if char in "<([{":
            depth += 1
        elif char in ">)]}":
            depth = max(0, depth - 1)
        if char == "," and depth == 0:
            values.append("".join(current).strip())
            current = []
        else:
            current.append(char)
    if current:
        values.append("".join(current).strip())
    result = []
    for value in values:
        value = re.sub(r"@\w+(?:\([^)]*\))?", "", value)
        value = re.sub(r"\b(final|const|var|val|self|this)\b", "", value).strip()
        value = value.split("=", 1)[0].strip()
        name_match = re.search(r"([A-Za-z_$][\w$]*)\s*$", value)
        if name_match:
            name = name_match.group(1)
            typ = value[:name_match.start()].strip().rstrip(":").strip()
            result.append({"name": name, "type": typ or "unknown"})
    return result[:40]


def _classify(kind, name, file_path):
    normalized = str(name or "")
    path = str(file_path or "").lower()
    noise = (
        len(normalized) <= 2 or normalized.startswith("__") or
        normalized in {"toString", "hashCode", "equals", "main", "__init__"} or
        any(part in path for part in ("/generated/", "/vendor/", "/node_modules/", "/dist/"))
    )
    boiler = bool(re.match(r"^(get|set|is|has|can)[A-Z]", normalized))
    return int(noise), int(boiler)


def _branch_rows(source, start_line):
    result = []
    for offset, line in enumerate(source.splitlines()):
        match = _BRANCH.search(line)
        if match:
            result.append({
                "kind": match.group(1).lower(), "text": line.strip()[:400],
                "line": int(start_line or 1) + offset,
            })
        if len(result) >= 8:
            break
    return result


def _effect_rows(source, start_line):
    patterns = (
        ("database", re.compile(r"\b(insert|update|delete|save|persist|execute)\w*\s*\(", re.I)),
        ("network", re.compile(r"\b(fetch|request|send|post|get|put|publish)\w*\s*\(", re.I)),
        ("logging", re.compile(r"\b(log|logger|print|println)\w*\s*\(", re.I)),
        ("file", re.compile(r"\b(write|open|unlink|remove|mkdir)\w*\s*\(", re.I)),
        ("state", re.compile(r"\.(set|add|put|append|remove|clear)\s*\(", re.I)),
    )
    result = []
    for offset, line in enumerate(source.splitlines()):
        for category, pattern in patterns:
            if pattern.search(line):
                result.append({"category": category, "text": line.strip()[:400],
                               "line": int(start_line or 1) + offset})
                break
        if len(result) >= 12:
            break
    return result


def _unit_from_symbol(pid, root, symbol, node, summary, callers, callees, concepts):
    file_path = _relative_file(root, symbol.get("file_path") or node.get("file_path"))
    if not file_path or not (Path(root) / file_path).is_file():
        return None
    start = int(symbol.get("start_line") or node.get("start_line") or 0)
    end = int(symbol.get("end_line") or node.get("end_line") or start)
    source = _source(root, file_path, start, end)
    if not source:
        return None
    name = str(symbol.get("name") or node.get("name") or "")
    kind = str(symbol.get("kind") or node.get("kind") or "")
    signature = str(symbol.get("signature") or node.get("signature") or "")
    parsed = parse_summary(summary)
    steps = split_steps(parsed["logic"])
    role = parsed["role"]
    inputs = _params(signature)
    for item in _params(parsed["inputs"]):
        if item["name"] not in {entry["name"] for entry in inputs}:
            inputs.append(item)
    output_type = node.get("return_type") or symbol.get("return_type") or ""
    outputs = {"type": str(output_type), "summary": parsed["outputs"],
               "return_points": []}
    for offset, line in enumerate(source.splitlines()):
        if re.search(r"\breturn\b", line):
            outputs["return_points"].append({
                "expr": line.strip()[:300], "line": start + offset,
            })
            if len(outputs["return_points"]) >= 8:
                break
    branches = _branch_rows(source, start)
    effects = _effect_rows(source, start)
    layer = "A1" if role or steps else "A0"
    span = max(0, end - start)
    level = "深入" if kind in {"class", "interface"} or len(branches) >= 4 or span >= 80 else (
        "进阶" if branches or len(steps) >= 3 or span >= 25 else "入门"
    )
    noise, boiler = _classify(kind, name, file_path)
    title = str(symbol.get("qualified") or node.get("qualified_name") or name)
    module = str(Path(file_path).parent.as_posix())
    content_hash = _hash(file_path, name, signature, source)
    ref_id = str(symbol.get("id") or node.get("id") or "")
    unit_id = "lu" + _hash(pid, kind, ref_id, content_hash)
    evidence = {
        "file_path": file_path, "start_line": start, "end_line": end,
        "snippet": source[:4000], "content_hash": content_hash,
    }
    return {
        "id": unit_id, "project_id": pid, "ref_id": ref_id, "kind": kind,
        "layer": layer, "title": title, "role": role, "module": module,
        "file_path": file_path, "start_line": start, "end_line": end,
        "level": level, "noise": noise, "boiler": boiler,
        "steps": [{"no": index + 1, "text": step,
                   "line": _line_for_step(step, source, start)}
                  for index, step in enumerate(steps)],
        "side_effects": effects, "inputs": inputs, "outputs": outputs,
        "branches": branches,
        "deps": {"callers": callers[:12], "callees": callees[:12]},
        "concept_ids": concepts[:50], "evidence": evidence,
        "why_design": "", "alternatives": [], "pitfalls": [],
        "edge_cases": [
            item for item in branches
            if str(item.get("kind") or "").lower() in
            {"except", "catch", "case", "else", "elif", "finally", "when"}
        ][:20],
        "built_by": "static", "content_hash": content_hash,
    }


def _retell_count(value):
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return len(parsed) if isinstance(parsed, list) else int(parsed)
        except (TypeError, ValueError, json.JSONDecodeError):
            try:
                return int(value)
            except ValueError:
                return 0
    return 0


def _migrate_retell_columns(con):
    """老库 covered/missed 为 TEXT(JSON 列表) → INTEGER(命中数量)。"""
    info = {row[1]: (row[2] or "").upper()
            for row in con.execute("PRAGMA table_info(retell_attempts)")}
    if not info or (info.get("covered") != "TEXT" and info.get("missed") != "TEXT"):
        return
    cursor = con.execute(
        "SELECT id,project_id,unit_id,text_hash,text_len,score,passed,covered,missed,at "
        "FROM retell_attempts"
    )
    names = [item[0] for item in cursor.description]
    rows = [dict(zip(names, row)) for row in cursor.fetchall()]
    con.execute("ALTER TABLE retell_attempts RENAME TO retell_attempts_legacy")
    con.execute("DROP INDEX IF EXISTS idx_retell_attempts_project")
    con.execute(
        "CREATE TABLE retell_attempts("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT, unit_id TEXT, "
        "text_hash TEXT, text_len INTEGER, score REAL, passed INTEGER, "
        "covered INTEGER, missed INTEGER, at INTEGER)"
    )
    con.executemany(
        "INSERT INTO retell_attempts(id,project_id,unit_id,text_hash,text_len,score,"
        "passed,covered,missed,at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        [(row["id"], row["project_id"], row["unit_id"], row["text_hash"],
          row["text_len"], row["score"], row["passed"],
          _retell_count(row["covered"]), _retell_count(row["missed"]), row["at"])
         for row in rows],
    )
    con.execute("DROP TABLE retell_attempts_legacy")


def _ensure_tables(con):
    store.migrate_table_name(con, "learn_retell", "retell_attempts")
    _migrate_retell_columns(con)
    con.executescript("""
        CREATE TABLE IF NOT EXISTS learn_units(
          id TEXT PRIMARY KEY, project_id TEXT NOT NULL, ref_id TEXT, kind TEXT,
          layer TEXT, title TEXT, role TEXT, module TEXT, file_path TEXT,
          start_line INTEGER, end_line INTEGER, level TEXT,
          noise INTEGER DEFAULT 0, boiler INTEGER DEFAULT 0,
          steps TEXT, side_effects TEXT, inputs TEXT, outputs TEXT, branches TEXT,
          deps TEXT, concept_ids TEXT, evidence TEXT, why_design TEXT,
          alternatives TEXT, pitfalls TEXT, edge_cases TEXT, built_by TEXT,
          content_hash TEXT, built_at INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_learn_units_project ON learn_units(project_id, noise, boiler);
        CREATE INDEX IF NOT EXISTS idx_learn_units_ref ON learn_units(project_id, ref_id);
        CREATE TABLE IF NOT EXISTS build_meta(
          key TEXT PRIMARY KEY, value TEXT
        );
        CREATE TABLE IF NOT EXISTS learn_edges(
          project_id TEXT, src TEXT, dst TEXT, kind TEXT, line INTEGER,
          PRIMARY KEY(project_id,src,dst,kind)
        );
        CREATE TABLE IF NOT EXISTS retell_attempts(
          id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT, unit_id TEXT,
          text_hash TEXT, text_len INTEGER, score REAL, passed INTEGER,
          covered INTEGER, missed INTEGER, at INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_retell_attempts_project
          ON retell_attempts(project_id,unit_id,at);
    """)
    existing = {row[1] for row in con.execute("PRAGMA table_info(learn_units)")}
    for column, kind in (("edge_cases", "TEXT"), ("built_by", "TEXT")):
        if column not in existing:
            con.execute(f"ALTER TABLE learn_units ADD COLUMN {column} {kind}")
    edge_columns = {row[1] for row in con.execute("PRAGMA table_info(learn_edges)")}
    if "line" not in edge_columns:
        con.execute("ALTER TABLE learn_edges ADD COLUMN line INTEGER")


def build(pid, project=None, force=False, kinds=None, on_progress=None):
    del force
    project = project or store.get_project(pid)
    if not project:
        raise ValueError("项目不存在")
    root = Path(project["root"]).expanduser().resolve()
    db_path = Path(project.get("db") or store.codegraph_db(root))
    if not db_path.is_file():
        raise FileNotFoundError(f"缺少 codegraph 索引：{db_path}")
    filter_kinds = set(kinds or UNIT_KINDS)
    con = store.open_sidecar(pid)
    try:
        _ensure_tables(con)
        if "codegraph" not in {row[1] for row in con.execute("PRAGMA database_list")}:
            con.execute("ATTACH DATABASE ? AS codegraph", (str(db_path),))
        side_tables = _tables(con)
        graph_tables = _tables(con, "codegraph")
        symbols = _table_rows(con, "symbols") if "symbols" in side_tables else []
        summary_rows = _table_rows(con, "summaries") if "summaries" in side_tables else []
        summaries = {str(row.get("node_id")): str(row.get("summary") or "")
                     for row in summary_rows}
        graph_nodes = _table_rows(con, "nodes", "codegraph") if "nodes" in graph_tables else []
        node_by_id = {str(row.get("id")): row for row in graph_nodes}
        if not symbols:
            symbols = [
                {"id": node.get("id"), "kind": node.get("kind"), "name": node.get("name"),
                 "qualified": node.get("qualified_name"), "file_path": node.get("file_path"),
                 "language": node.get("language"), "start_line": node.get("start_line"),
                 "end_line": node.get("end_line"), "signature": node.get("signature")}
                for node in graph_nodes
            ]
        edges = _table_rows(con, "edges", "codegraph") if "edges" in graph_tables else []
        edge_kinds = {"calls", "contains", "extends", "implements"}
        node_to_unit, units = {}, []
        concept_by_node = {}
        if "concept_refs" in side_tables:
            for row in _table_rows(con, "concept_refs"):
                concept_by_node.setdefault(str(row.get("node_id")), set()).add(
                    str(row.get("concept_id"))
                )
        total = len(symbols)
        for index, symbol in enumerate(symbols):
            kind = str(symbol.get("kind") or "")
            if kind not in filter_kinds:
                continue
            ref_id = str(symbol.get("id") or "")
            node = node_by_id.get(ref_id, {})
            file_path = _relative_file(root, symbol.get("file_path") or node.get("file_path"))
            if not file_path:
                continue
            callers, callees = [], []
            for edge in edges:
                if edge.get("kind") not in edge_kinds:
                    continue
                if str(edge.get("source")) == ref_id:
                    target = node_by_id.get(str(edge.get("target")), {})
                    if target:
                        callees.append({"id": str(target.get("id")), "title": target.get("qualified_name") or target.get("name"), "kind": edge["kind"]})
                elif str(edge.get("target")) == ref_id:
                    source = node_by_id.get(str(edge.get("source")), {})
                    if source:
                        callers.append({"id": str(source.get("id")), "title": source.get("qualified_name") or source.get("name"), "kind": edge["kind"]})
            unit = _unit_from_symbol(
                pid, root, symbol, node, summaries.get(ref_id, ""),
                callers, callees, sorted(concept_by_node.get(ref_id, ())),
            )
            if unit:
                node_to_unit[ref_id] = unit["id"]
                units.append(unit)
            if on_progress and index % 250 == 0:
                on_progress(f"构建学习卡 {index}/{total}")

        route_units = []
        if "routes" in side_tables and "route" in filter_kinds:
            for route in _table_rows(con, "routes"):
                handler_id = str(route.get("handler_node_id") or "")
                handler_unit = next((unit for unit in units if unit["ref_id"] == handler_id), None)
                handler_node = node_by_id.get(handler_id, {})
                fp = _relative_file(root, handler_node.get("file_path") or route.get("file_path"))
                if not fp or not (root / fp).is_file():
                    continue
                start = int(handler_node.get("start_line") or route.get("line") or 1)
                end = int(handler_node.get("end_line") or start)
                snippet = _source(root, fp, start, end)
                route_id = str(route.get("id") or "")
                rid = "lu" + _hash(pid, "route", route_id, route.get("method"), route.get("path"))
                route_units.append({
                    "id": rid, "project_id": pid, "ref_id": route_id, "kind": "route",
                    "layer": "A1" if handler_unit and handler_unit["role"] else "A0",
                    "title": f'{str(route.get("method") or "GET").upper()} {route.get("path") or ""}',
                    "role": handler_unit["role"] if handler_unit else "",
                    "module": str(Path(fp).parent.as_posix()), "file_path": fp,
                    "start_line": start, "end_line": end,
                    "level": handler_unit["level"] if handler_unit else "入门",
                    "noise": 0, "boiler": 0,
                    "steps": handler_unit["steps"] if handler_unit else [],
                    "side_effects": handler_unit["side_effects"] if handler_unit else [],
                    "inputs": handler_unit["inputs"] if handler_unit else [],
                    "outputs": handler_unit["outputs"] if handler_unit else {"type": "", "summary": "", "return_points": []},
                    "branches": handler_unit["branches"] if handler_unit else [],
                    "deps": handler_unit["deps"] if handler_unit else {"callers": [], "callees": []},
                    "concept_ids": handler_unit["concept_ids"] if handler_unit else [],
                    "evidence": {"file_path": fp, "start_line": start, "end_line": end,
                                 "snippet": snippet[:4000], "content_hash": _hash(snippet)},
                    "why_design": "", "alternatives": [], "pitfalls": [],
                    "edge_cases": handler_unit.get("edge_cases", []) if handler_unit else [],
                    "built_by": "static", "content_hash": _hash(fp, route_id, snippet),
                })
                if handler_unit:
                    route_units[-1]["deps"]["handler_id"] = handler_unit["id"]
        units.extend(route_units)

        now = int(time.time())
        edge_rows = set()
        for edge in edges:
            src = node_to_unit.get(str(edge.get("source")))
            dst = node_to_unit.get(str(edge.get("target")))
            if src and dst and edge.get("kind") in edge_kinds:
                edge_rows.add((pid, src, dst, str(edge["kind"])))
        for unit in route_units:
            handler = unit["deps"].get("handler_id")
            if handler:
                edge_rows.add((pid, unit["id"], handler, "route_of"))
            for concept_id in unit["concept_ids"]:
                edge_rows.add((pid, unit["id"], concept_id, "concept_of"))
        for unit in units:
            for concept_id in unit["concept_ids"]:
                edge_rows.add((pid, unit["id"], concept_id, "concept_of"))

        with con:
            con.execute("DELETE FROM learn_units WHERE project_id=?", (pid,))
            con.execute("DELETE FROM learn_edges WHERE project_id=?", (pid,))
            columns = (
                "id,project_id,ref_id,kind,layer,title,role,module,file_path,start_line,end_line,"
                "level,noise,boiler,steps,side_effects,inputs,outputs,branches,deps,concept_ids,"
                "evidence,why_design,alternatives,pitfalls,edge_cases,built_by,content_hash,built_at"
            )
            con.executemany(
                f"INSERT INTO learn_units({columns}) VALUES({','.join('?' for _ in range(29))})",
                [(
                    unit["id"], pid, unit["ref_id"], unit["kind"], unit["layer"],
                    unit["title"], unit["role"], unit["module"], unit["file_path"],
                    unit["start_line"], unit["end_line"], unit["level"], unit["noise"],
                    unit["boiler"], json.dumps(unit["steps"], ensure_ascii=False),
                    json.dumps(unit["side_effects"], ensure_ascii=False),
                    json.dumps(unit["inputs"], ensure_ascii=False),
                    json.dumps(unit["outputs"], ensure_ascii=False),
                    json.dumps(unit["branches"], ensure_ascii=False),
                    json.dumps(unit["deps"], ensure_ascii=False),
                    json.dumps(unit["concept_ids"], ensure_ascii=False),
                    json.dumps(unit["evidence"], ensure_ascii=False), unit["why_design"],
                    json.dumps(unit["alternatives"], ensure_ascii=False),
                    json.dumps(unit["pitfalls"], ensure_ascii=False),
                    json.dumps(unit.get("edge_cases", []), ensure_ascii=False),
                    unit.get("built_by", "static"), unit["content_hash"], now,
                ) for unit in units],
            )
            con.executemany(
                "INSERT OR IGNORE INTO learn_edges(project_id,src,dst,kind) VALUES(?,?,?,?)",
                sorted(edge_rows),
            )
            con.execute(
                "INSERT OR REPLACE INTO build_meta(key,value) VALUES(?,?)",
                (f"learn_units_built_at:{pid}", str(now)),
            )
            con.execute(
                "INSERT OR REPLACE INTO build_meta(key,value) VALUES(?,?)",
                (f"learn_units_count:{pid}", str(len(units))),
            )
        return {
            "units": len(units), "symbols": len(symbols),
            "routes": len(route_units),
            "layer_a0": sum(unit["layer"] == "A0" for unit in units),
            "layer_a1": sum(unit["layer"] == "A1" for unit in units),
            "noise": sum(unit["noise"] for unit in units),
            "boiler": sum(unit["boiler"] for unit in units), "built_at": now,
        }
    finally:
        con.close()


def _decode_unit(row):
    unit = dict(row)
    for key, default in (
        ("steps", []), ("side_effects", []), ("inputs", []), ("outputs", {}),
        ("branches", []), ("deps", {}), ("concept_ids", []), ("evidence", {}),
        ("alternatives", []), ("pitfalls", []), ("edge_cases", []),
    ):
        unit[key] = _json(unit.get(key), default)
    return unit


def list_units(pid, q=None, kind=None, module=None, level=None, noise=False, boiler=False,
               limit=100, offset=0):
    if not store.sidecar_path(pid).exists():
        return {"total": 0, "offset": max(0, int(offset)), "limit": min(1000, max(1, int(limit))), "items": []}
    limit, offset = min(1000, max(1, int(limit))), max(0, int(offset))
    con = store.open_sidecar(pid, read_only=True)
    try:
        if "learn_units" not in _tables(con):
            return {"total": 0, "offset": offset, "limit": limit, "items": []}
        where, params = ["project_id=?"], [pid]
        if not noise:
            where.append("noise=0")
        if not boiler:
            where.append("boiler=0")
        for column, value in (("kind", kind), ("module", module), ("level", level)):
            if value:
                where.append(f"{column}=?")
                params.append(value)
        if q:
            where.append("(title LIKE ? OR role LIKE ? OR file_path LIKE ?)")
            params.extend([f"%{q}%"] * 3)
        clause = " AND ".join(where)
        total = con.execute(f"SELECT COUNT(*) FROM learn_units WHERE {clause}", params).fetchone()[0]
        rows = con.execute(
            f"SELECT * FROM learn_units WHERE {clause} "
            "ORDER BY (role=''),(module LIKE '.%'),module,file_path,start_line LIMIT ? OFFSET ?",
            (*params, limit, offset),
        )
        return {"total": total, "offset": offset, "limit": limit,
                "items": [_decode_unit(row) for row in rows]}
    finally:
        con.close()


def unit_detail(pid, unit_id):
    con = store.open_sidecar(pid, read_only=True)
    try:
        if "learn_units" not in _tables(con):
            return None
        row = con.execute(
            "SELECT * FROM learn_units WHERE project_id=? AND id=?", (pid, unit_id)
        ).fetchone()
        if not row:
            return None
        unit = _decode_unit(row)
        edges = [dict(edge) for edge in con.execute(
            "SELECT src,dst,kind FROM learn_edges WHERE project_id=? AND (src=? OR dst=?)",
            (pid, unit_id, unit_id),
        )]
        ids = {edge["src"] for edge in edges} | {edge["dst"] for edge in edges}
        units = {}
        if ids:
            placeholders = ",".join("?" * len(ids))
            units = {item["id"]: _decode_unit(item) for item in con.execute(
                f"SELECT * FROM learn_units WHERE project_id=? AND id IN ({placeholders})",
                (pid, *ids),
            )}
        unit["callers"] = [units[e["src"]] for e in edges if e["dst"] == unit_id and e["src"] in units]
        unit["callees"] = [units[e["dst"]] for e in edges if e["src"] == unit_id and e["dst"] in units]
        route_edge = next((edge for edge in edges if edge["kind"] == "route_of" and edge["src"] == unit_id), None)
        unit["handler"] = units.get(route_edge["dst"]) if route_edge else None
        unit["route_of"] = next((units[e["src"]] for e in edges
                                 if e["kind"] == "route_of" and e["dst"] == unit_id and e["src"] in units), None)
        concept_ids = unit["concept_ids"]
        if concept_ids and "concepts" in _tables(con):
            placeholders = ",".join("?" * len(concept_ids))
            unit["concepts"] = [dict(item) for item in con.execute(
                f"SELECT id,name,category,level,one_liner FROM concepts WHERE project_id=? AND id IN ({placeholders})",
                (pid, *concept_ids),
            )]
        else:
            unit["concepts"] = []
        unit["anchors"] = [unit["evidence"]]
        return unit
    finally:
        con.close()


def _terms(text, limit=24):
    text = str(text or "")
    found = re.findall(r"[A-Za-z_$][\w$]*|[\u4e00-\u9fff]{2,6}", text)
    result, seen = [], set()
    for value in found:
        key = value.casefold()
        if key in seen or value in _STOP_TERMS:
            continue
        seen.add(key)
        result.append(value)
        if len(result) >= limit:
            break
    return result


def retell_score(unit, text):
    text = str(text or "").strip()
    if not text:
        raise ValueError("复述内容不能为空")
    steps = unit.get("steps") or []
    covered_steps = []
    for index, step in enumerate(steps):
        value = str(step.get("text") or "")
        terms = _terms(value, 12)
        hit = bool(value and (value in text or any(term in text for term in terms if len(term) > 2)))
        covered_steps.append({
            "no": int(step.get("no") or index + 1), "covered": hit, "text": value,
            "hint": "" if hit else (terms[0] if terms else value[:30]),
        })
    required = _terms(" ".join([
        str(unit.get("role") or ""), str(unit.get("why_design") or ""),
        str((unit.get("outputs") or {}).get("summary") or ""),
        " ".join(str(item.get("text") or "") for item in unit.get("side_effects") or []),
    ]))
    covered_terms = [term for term in required if term in text]
    missed_terms = [term for term in required if term not in text]
    step_ratio = (sum(item["covered"] for item in covered_steps) / len(covered_steps)
                  if covered_steps else None)
    term_ratio = len(covered_terms) / len(required) if required else 0.0
    score = 100 * (0.7 * step_ratio + 0.3 * term_ratio) if step_ratio is not None else 100 * term_ratio
    effects = unit.get("side_effects") or []
    effect_hits = [item for item in effects
                   if str(item.get("category") or "") in text
                   or str(item.get("text") or "")[:20] in text]
    if effects and not effect_hits:
        score *= 0.85
    score = round(max(0.0, min(100.0, score)), 1)
    passed = score >= RETELL_THRESHOLD
    hints = [f"补充说明：{item['text']}" for item in covered_steps if not item["covered"]][:5]
    if missed_terms:
        hints.append("建议覆盖关键点：" + "、".join(missed_terms[:6]))
    if effects and not effect_hits:
        hints.append("请说明该代码的副作用或外部状态变化。")
    return {
        "score": score, "pass": passed, "threshold": RETELL_THRESHOLD,
        "steps": covered_steps, "covered_terms": covered_terms,
        "missed_terms": missed_terms,
        "effects": {"required": len(effects), "hit": len(effect_hits),
                    "label": "副作用已提及" if effect_hits else "副作用待补充"},
        "hints": hints, "summary": "已达到复述阈值" if passed else "还需补充关键步骤或要点",
    }


def retell_record(pid, unit_id, text, result):
    con = store.open_sidecar(pid)
    text_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    try:
        _ensure_tables(con)
        now = int(time.time())
        con.execute(
            "INSERT INTO retell_attempts(project_id,unit_id,text_hash,text_len,score,passed,covered,missed,at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (pid, unit_id, text_hash, len(text), result["score"], int(result["pass"]),
             len(result.get("covered_terms") or []),
             len(result.get("missed_terms") or []), now),
        )
        con.commit()
        return {"unit_id": unit_id, "score": result["score"], "passed": result["pass"], "at": now}
    finally:
        con.close()


def coverage(pid):
    if not store.sidecar_path(pid).exists():
        return {"total": 0, "non_noise": 0, "business": 0, "boiler": 0,
                "with_role": 0, "with_card": 0, "with_quiz": 0, "quiz_pct": 0.0,
                "quiz_pct_business": 0.0, "quiz_total": 0, "attempted_units": 0,
                "attempted_pct": 0.0, "retell_units": 0, "retell_tried_units": 0,
                "retell_pct": 0.0, "retell_pct_business": 0.0, "retell_attempts": 0,
                "retell_pass": 0, "retell_avg": 0.0, "retell_threshold": RETELL_THRESHOLD,
                "by_kind": {}, "by_module": [], "by_layer": {}, "missing": {},
                "gaps": [], "diagnosis": "尚未构建学习单元", "built_at": None}
    con = store.open_sidecar(pid, read_only=True)
    try:
        if "learn_units" not in _tables(con):
            return {"total": 0, "non_noise": 0, "business": 0, "boiler": 0,
                    "with_role": 0, "with_card": 0, "with_quiz": 0, "quiz_pct": 0.0,
                    "quiz_pct_business": 0.0, "quiz_total": 0, "attempted_units": 0,
                    "attempted_pct": 0.0, "retell_units": 0, "retell_tried_units": 0,
                    "retell_pct": 0.0, "retell_pct_business": 0.0, "retell_attempts": 0,
                    "retell_pass": 0, "retell_avg": 0.0, "retell_threshold": RETELL_THRESHOLD,
                    "by_kind": {}, "by_module": [], "by_layer": {}, "missing": {},
                    "gaps": [], "diagnosis": "尚未构建学习单元", "built_at": None}
        units = [_decode_unit(row) for row in con.execute(
            "SELECT * FROM learn_units WHERE project_id=?", (pid,)
        )]
        table_names = _tables(con)
        quiz_units = set()
        attempted_units = set()
        if "quiz_bank" in table_names:
            quiz_units = {row[0] for row in con.execute(
                "SELECT DISTINCT unit_id FROM quiz_bank WHERE project_id=?", (pid,)
            )}
        if "quiz_attempts2" in table_names:
            attempted_units = {row[0] for row in con.execute(
                "SELECT DISTINCT unit_id FROM quiz_attempts2 WHERE project_id=?", (pid,)
            )}
        retells = _table_rows(con, "retell_attempts")
        passed_units = {row["unit_id"] for row in retells
                        if row.get("project_id") == pid and row.get("passed")}
        tried_units = {row["unit_id"] for row in retells if row.get("project_id") == pid}
        retell_scores = [float(row["score"]) for row in retells
                         if row.get("project_id") == pid and row.get("score") is not None]
        non_noise_units = [unit for unit in units if not unit["noise"]]
        business_units = [unit for unit in non_noise_units if not unit["boiler"]]
        counts = {
            "total": len(units), "non_noise": len(non_noise_units),
            "business": len(business_units),
            "boiler": sum(bool(unit["boiler"]) for unit in non_noise_units),
            "with_role": sum(bool(unit["role"]) for unit in units),
            "with_card": sum(bool(unit["role"]) and bool(unit["evidence"]) for unit in units),
            "with_quiz": len(quiz_units), "quiz_total": 0,
            "attempted_units": len(attempted_units),
            "attempted_pct": round(100 * len(attempted_units) / len(non_noise_units), 1) if non_noise_units else 0.0,
            "attempted_pct_business": round(100 * len(attempted_units) / len(business_units), 1) if business_units else 0.0,
            "retell_units": len(passed_units), "retell_tried_units": len(tried_units),
            "retell_attempts": len(retells), "retell_pass": len(passed_units),
            "retell_avg": round(sum(retell_scores) / len(retell_scores), 1) if retell_scores else 0.0,
            "retell_threshold": RETELL_THRESHOLD,
        }
        counts["quiz_pct"] = round(100 * counts["with_quiz"] / counts["non_noise"], 1) if counts["non_noise"] else 0.0
        counts["quiz_pct_business"] = round(100 * counts["with_quiz"] / counts["business"], 1) if counts["business"] else 0.0
        counts["retell_pct"] = round(100 * counts["retell_units"] / counts["non_noise"], 1) if counts["non_noise"] else 0.0
        counts["retell_pct_business"] = round(100 * counts["retell_units"] / counts["business"], 1) if counts["business"] else 0.0
        by_kind, by_layer, by_module = {}, {}, {}
        for unit in units:
            by_kind[unit["kind"]] = by_kind.get(unit["kind"], 0) + 1
            by_layer[unit["layer"]] = by_layer.get(unit["layer"], 0) + 1
            by_module[unit["module"]] = by_module.get(unit["module"], 0) + 1
        gaps = []
        for unit in business_units:
            if not unit["role"] or not unit["evidence"]:
                gaps.append({"unit_id": unit["id"], "title": unit["title"], "kind": "card",
                             "why": "缺少角色说明或源码证据"})
            if unit["id"] not in quiz_units:
                gaps.append({"unit_id": unit["id"], "title": unit["title"], "kind": "quiz",
                             "why": "暂无可用题目"})
        meta = con.execute(
            "SELECT value FROM build_meta WHERE key=?", (f"learn_units_built_at:{pid}",)
        ).fetchone() if "build_meta" in table_names else None
        counts.update({
            "by_kind": by_kind,
            "by_module": [{"module": key, "units": value}
                          for key, value in sorted(by_module.items(), key=lambda item: (-item[1], item[0]))[:60]],
            "by_layer": by_layer,
            "missing": {
                "empty_summary": sum(not unit["role"] for unit in units),
                "no_summary": sum(not unit["steps"] and not unit["role"] for unit in units),
                "no_text": sum(not (unit["evidence"] or {}).get("snippet") for unit in units),
            },
            "gaps": gaps[:500],
            "diagnosis": ("题库覆盖不足" if counts["quiz_pct_business"] < 50
                          else "复述覆盖不足" if counts["retell_pct_business"] < 20
                          else "学习卡片已建立"),
            "built_at": int(meta[0]) if meta and str(meta[0]).isdigit() else None,
        })
        return counts
    finally:
        con.close()


def retell_stats(pid, unit_id=None):
    if not store.sidecar_path(pid).exists():
        return {"attempts": 0, "units": 0, "passed": 0, "avg_score": 0.0,
                "pass_rate": 0.0, "items": [], "by_unit": []}
    con = store.open_sidecar(pid, read_only=True)
    try:
        if "retell_attempts" not in _tables(con):
            return {"attempts": 0, "units": 0, "passed": 0, "avg_score": 0.0,
                    "pass_rate": 0.0, "items": [], "by_unit": []}
        if unit_id:
            rows = [dict(row) for row in con.execute(
                "SELECT unit_id,text_hash,text_len,score,passed,covered,missed,at "
                "FROM retell_attempts WHERE project_id=? AND unit_id=? ORDER BY at DESC LIMIT 20",
                (pid, unit_id),
            )]
            return {"attempts": len(rows), "items": rows, "by_unit": []}
        rows = [dict(row) for row in con.execute(
            "SELECT unit_id,COUNT(*) n,MAX(score) best,MAX(at) last_at,"
            "SUM(CASE WHEN passed=1 THEN 1 ELSE 0 END) passed "
            "FROM retell_attempts WHERE project_id=? GROUP BY unit_id ORDER BY last_at DESC",
            (pid,),
        )]
        total = con.execute(
            "SELECT COUNT(*),COUNT(DISTINCT unit_id),SUM(passed),AVG(score) "
            "FROM retell_attempts WHERE project_id=?", (pid,),
        ).fetchone()
        attempts, units, passed, average = total
        return {
            "attempts": attempts or 0, "units": units or 0, "passed": passed or 0,
            "avg_score": round(float(average or 0), 1),
            "pass_rate": round(100 * (passed or 0) / (attempts or 1), 1),
            "items": [], "by_unit": rows[:1000],
        }
    finally:
        con.close()
