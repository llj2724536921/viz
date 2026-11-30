# -*- coding: utf-8 -*-
"""Route discovery and bounded call-graph views."""
import ast
import json
import os
import re
import sqlite3
import urllib.parse
from pathlib import Path

import graph
import store

HTTP_METHODS = ("get", "post", "put", "delete", "patch", "head", "options")
GENERIC_NAMES = {
    "get", "set", "save", "query", "insert", "update", "delete", "create",
    "read", "write", "list", "find", "load", "run", "handle", "process",
}
MIN_CALL_CONF = float(os.environ.get("CODEGRAPH_VIZ_MIN_CONF", "0.85"))
FILTER_ENABLED = os.environ.get("CODEGRAPH_VIZ_NO_FILTER") != "1"


def _connect(db_path):
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def _iter_py_files(db_path):
    con = _connect(db_path)
    try:
        rows = con.execute(
            "SELECT DISTINCT file_path FROM nodes WHERE file_path IS NOT NULL AND file_path != ''"
        )
        return sorted({row["file_path"] for row in rows if str(row["file_path"]).lower().endswith(".py")})
    finally:
        con.close()


def _routes_from_graph(db_path):
    con = _connect(db_path)
    try:
        edge_columns = _db_columns(con, "edges")
        routes = []
        for row in con.execute(
            "SELECT id, name, file_path, start_line FROM nodes WHERE kind='route'"
        ):
            match = re.match(r"^\s*([A-Za-z]+)\s+(.+?)\s*$", row["name"] or "")
            if not match:
                continue
            method, path = match.groups()
            routes.append({
                "id": row["id"], "method": method.upper(), "path": path,
                "prefix": "", "file_path": row["file_path"] or "",
                "line": row["start_line"] or 0, "handler_name": "",
                "handler_node_id": "", "view_class": "", "resolved_via": "codegraph",
            })
            if {"source", "target", "kind"} <= edge_columns:
                handler = con.execute(
                    "SELECT n.id,n.name FROM edges e JOIN nodes n ON n.id=e.target "
                    "WHERE e.source=? AND e.kind IN ('calls','references') "
                    "AND n.kind IN ('method','function') ORDER BY n.start_line LIMIT 1",
                    (row["id"],),
                ).fetchone()
                if handler:
                    routes[-1]["handler_node_id"] = handler["id"]
                    routes[-1]["handler_name"] = handler["name"]
        return routes
    finally:
        con.close()


def _read_lines(root, rel):
    root_path = Path(root).expanduser().resolve()
    path = (root_path / rel).resolve()
    try:
        path.relative_to(root_path)
    except ValueError:
        return []
    try:
        return path.read_text(encoding="utf-8").splitlines()
    except UnicodeDecodeError:
        return path.read_text(encoding="gbk").splitlines()
    except OSError:
        return []


def _node_at(con, file_path, line):
    row = con.execute(
        "SELECT id, kind, name, file_path, start_line, end_line, language, signature "
        "FROM nodes WHERE file_path=? AND start_line<=? AND end_line>=? "
        "AND kind IN ('function','method') "
        "ORDER BY (end_line-start_line) ASC LIMIT 1",
        (file_path, line, line),
    ).fetchone()
    return dict(row) if row else None


def _def_line_after(lines, start_idx, limit=6):
    for i in range(start_idx, min(len(lines), start_idx + limit)):
        if re.match(r"\s*(async\s+)?def\s+\w+", lines[i]):
            return i + 1
    return 0


def _methods_from(args):
    try:
        value = ast.literal_eval(args)
    except (ValueError, SyntaxError):
        return []
    return value if isinstance(value, (list, tuple, set)) else []


def _norm_methods(raw):
    values = raw or ["GET"]
    return sorted({str(value).upper() for value in values if str(value).upper() in {
        "GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS",
    }})


def _join(*parts):
    values = [str(part) for part in parts if part and str(part).strip("/")]
    trailing = bool(values and values[-1].endswith("/"))
    clean = [part.strip("/") for part in values]
    path = "/" + "/".join(clean) if clean else "/"
    return path + "/" if trailing and path != "/" else path


def _valid_prefix(val):
    return isinstance(val, str) and val.startswith("/") and not any(ch in val for ch in "\r\n?#")


def _scan_config_files(root, max_depth=4, max_files=400):
    root_path = Path(root)
    files = []
    for path in root_path.rglob("*.py"):
        rel = path.relative_to(root_path)
        if len(rel.parts) > max_depth + 1 or any(
            part.startswith(".") or part in {"venv", "node_modules", "__pycache__", "build", "dist"}
            for part in rel.parts
        ):
            continue
        files.append(rel.as_posix())
        if len(files) >= max_files:
            break
    return files


def _detect_api_prefix(root, files):
    pattern = re.compile(r"(?im)^\s*[A-Z0-9_]*API_PREFIX[A-Z0-9_]*\s*=\s*['\"]([^'\"]+)['\"]")
    for rel in files:
        for line in _read_lines(root, rel):
            match = pattern.search(line)
            if match:
                value = "/" + match.group(1).strip("/")
                if _valid_prefix(value):
                    return value
    return ""


def _iter_from_imports(lines):
    imports = []
    pattern = re.compile(r"^\s*from\s+([\w.]+)\s+import\s+(.+)$")
    for line_no, line in enumerate(lines, 1):
        match = pattern.match(line)
        if match:
            imports.append({"module": match.group(1), "names": match.group(2).strip(), "line": line_no})
    return imports


def _import_map(root, file_path, view_class):
    del root, file_path, view_class
    return {}


def _resolve_view_class(con, root, file_path, view_class):
    del root, file_path
    row = con.execute(
        "SELECT id, kind, name, file_path, start_line, end_line, language, signature "
        "FROM nodes WHERE name=? AND kind IN ('class','interface') ORDER BY start_line LIMIT 1",
        (view_class,),
    ).fetchone()
    return dict(row) if row else None


def _class_method_nodes(con, class_row):
    return [dict(row) for row in con.execute(
        "SELECT id, kind, name, file_path, start_line, end_line, language, signature "
        "FROM nodes WHERE file_path=? AND kind='method' AND start_line>=? AND end_line<=? "
        "ORDER BY start_line",
        (class_row["file_path"], class_row["start_line"], class_row["end_line"]),
    )]


def _method_node(con, class_row, method):
    return next((row for row in _class_method_nodes(con, class_row) if row["name"] == method), None)


def _resolve_handler_nodes(root, db_path, routes):
    con = _connect(db_path)
    try:
        for route in routes:
            if route.get("handler_node_id") or not route.get("handler_name"):
                continue
            row = con.execute(
                "SELECT id FROM nodes WHERE file_path=? AND name=? "
                "AND kind IN ('function','method') ORDER BY ABS(start_line-?) LIMIT 1",
                (route["file_path"], route["handler_name"], route["line"]),
            ).fetchone()
            if row:
                route["handler_node_id"] = row["id"]
        return routes
    finally:
        con.close()


def _mk_route(file_path, line, methods, path, name, prefix, handler_name, view_class):
    full_path = _join(prefix, path)
    return [{
        "id": f"route:{method}:{full_path}", "method": method, "path": full_path,
        "prefix": prefix or "", "file_path": file_path, "line": line,
        "handler_name": handler_name or name, "handler_node_id": "",
        "view_class": view_class or "", "resolved_via": "source",
    } for method in _norm_methods(methods)]


def recognize_routes(root: str, db_path: str):
    root_path = Path(root).expanduser().resolve()
    candidates = []
    con = _connect(db_path)
    try:
        for file_path in _iter_py_files(db_path):
            lines = _read_lines(root_path, file_path)
            if not lines:
                continue
            source = "\n".join(lines)
            try:
                module = ast.parse(source)
            except SyntaxError:
                continue
            prefixes = {}
            for stmt in module.body:
                targets = getattr(stmt, "targets", [])
                value = getattr(stmt, "value", None)
                if not isinstance(value, ast.Call) or not isinstance(value.func, ast.Name):
                    continue
                if value.func.id not in {"Blueprint", "APIRouter"}:
                    continue
                prefix = next((kw.value.value for kw in value.keywords
                               if kw.arg in {"url_prefix", "prefix"} and isinstance(kw.value, ast.Constant)
                               and isinstance(kw.value.value, str)), "")
                for target in targets:
                    if isinstance(target, ast.Name):
                        prefixes[target.id] = prefix
            for stmt in ast.walk(module):
                if not isinstance(stmt, ast.Call) or not isinstance(stmt.func, ast.Attribute):
                    continue
                if stmt.func.attr != "include_router" or not stmt.args or not isinstance(stmt.args[0], ast.Name):
                    continue
                prefix = next((kw.value.value for kw in stmt.keywords
                               if kw.arg == "prefix" and isinstance(kw.value, ast.Constant)
                               and isinstance(kw.value.value, str)), "")
                router_name = stmt.args[0].id
                prefixes[router_name] = _join(prefix, prefixes.get(router_name, ""))

            for node in ast.walk(module):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                for decorator in node.decorator_list:
                    if not isinstance(decorator, ast.Call) or not isinstance(decorator.func, ast.Attribute):
                        continue
                    method_name = decorator.func.attr.lower()
                    if method_name not in HTTP_METHODS + ("route",):
                        continue
                    path = next((arg.value for arg in decorator.args
                                 if isinstance(arg, ast.Constant) and isinstance(arg.value, str)), None)
                    if path is None:
                        continue
                    methods = ["GET"] if method_name == "get" else [method_name.upper()]
                    if method_name == "route":
                        method_kw = next((kw.value for kw in decorator.keywords if kw.arg == "methods"), None)
                        try:
                            methods = _norm_methods(ast.literal_eval(method_kw) if method_kw else ["GET"])
                        except (ValueError, SyntaxError):
                            methods = ["GET"]
                    owner = decorator.func.value.id if isinstance(decorator.func.value, ast.Name) else ""
                    prefix = prefixes.get(owner, "")
                    start_line = min([decorator.lineno] + [item.lineno for item in node.decorator_list])
                    candidates.extend(_mk_route(
                        file_path, start_line, methods, path, node.name, prefix, node.name, ""
                    ))
                    for route in candidates[-len(_norm_methods(methods)):]:
                        row = con.execute(
                            "SELECT id FROM nodes WHERE file_path=? AND name=? "
                            "AND kind IN ('function','method') ORDER BY ABS(start_line-?) LIMIT 1",
                            (file_path, node.name, node.lineno),
                        ).fetchone()
                        if row:
                            route["handler_node_id"] = row["id"]
            for call in ast.walk(module):
                if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
                    continue
                if call.func.attr != "add_url_rule" or not call.args:
                    continue
                path_value = call.args[0]
                if not isinstance(path_value, ast.Constant) or not isinstance(path_value.value, str):
                    continue
                kwargs = {kw.arg: kw.value for kw in call.keywords if kw.arg}
                view = kwargs.get("view_func")
                handler_name = view.id if isinstance(view, ast.Name) else ""
                methods = ["GET"]
                if "methods" in kwargs:
                    try:
                        methods = _norm_methods(ast.literal_eval(kwargs["methods"]))
                    except (ValueError, SyntaxError):
                        pass
                prefix = ""
                if isinstance(call.func.value, ast.Name):
                    prefix = prefixes.get(call.func.value.id, "")
                found = _mk_route(
                    file_path, call.lineno, methods, path_value.value,
                    handler_name, prefix, handler_name, "",
                )
                for route in found:
                    row = con.execute(
                        "SELECT id FROM nodes WHERE file_path=? AND name=? "
                        "AND kind IN ('function','method') ORDER BY ABS(start_line-?) LIMIT 1",
                        (file_path, handler_name, call.lineno),
                    ).fetchone()
                    if row:
                        route["handler_node_id"] = row["id"]
                candidates.extend(found)
            for call in ast.walk(module):
                if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name):
                    continue
                if call.func.id not in {"path", "re_path"} or len(call.args) < 2:
                    continue
                path_value, view = call.args[0], call.args[1]
                if not isinstance(path_value, ast.Constant) or not isinstance(path_value.value, str):
                    continue
                handler_name = view.id if isinstance(view, ast.Name) else (
                    view.attr if isinstance(view, ast.Attribute) else ""
                )
                if not handler_name:
                    continue
                row = con.execute(
                    "SELECT id,name,file_path,start_line FROM nodes WHERE name=? "
                    "AND kind IN ('function','method') ORDER BY ABS(start_line-?) LIMIT 1",
                    (handler_name, call.lineno),
                ).fetchone()
                if not row:
                    continue
                candidates.extend(_mk_route(
                    row["file_path"] or file_path, call.lineno, ["GET"], path_value.value,
                    handler_name, "", handler_name, "",
                ))
                candidates[-1]["handler_node_id"] = row["id"]
        global_prefix = _detect_api_prefix(root_path, _scan_config_files(root_path))
        if global_prefix:
            for route in candidates:
                if not route["prefix"]:
                    route["path"] = _join(global_prefix, route["path"])
                    route["id"] = f"route:{route['method']}:{route['path']}"
                    route["prefix"] = global_prefix
    finally:
        con.close()

    # Source definitions win over graph-derived routes with the same method/path.
    unique = {}
    for route in candidates + _routes_from_graph(db_path):
        unique.setdefault((route["method"], route["path"]), route)
    return sorted(unique.values(), key=lambda route: (route["path"], route["method"]))


def ensure_tables(pid):
    con = store.open_sidecar(pid)
    try:
        con.execute(
            "CREATE TABLE IF NOT EXISTS routes("
            "id TEXT PRIMARY KEY, method TEXT, path TEXT, handler_node_id TEXT, "
            "prefix TEXT, file_path TEXT, line INTEGER, view_class TEXT)"
        )
        con.execute("PRAGMA busy_timeout=8000")
        con.commit()
    finally:
        con.close()


def rebuild_routes(pid, project, on_progress=None):
    routes = _resolve_handler_nodes(project["root"], project["db"],
                                    recognize_routes(project["root"], project["db"]))
    ensure_tables(pid)
    con = store.open_sidecar(pid)
    try:
        con.execute("DELETE FROM routes")
        con.executemany(
            "INSERT OR REPLACE INTO routes(id,method,path,handler_node_id,prefix,file_path,line,view_class) "
            "VALUES(:id,:method,:path,:handler_node_id,:prefix,:file_path,:line,:view_class)",
            routes,
        )
        con.commit()
    finally:
        con.close()
    if on_progress:
        on_progress(f"路由识别完成：{len(routes)} 条")
    return {"routes": routes, "count": len(routes)}


def _load_route_rows(pid):
    ensure_tables(pid)
    con = store.open_sidecar(pid, read_only=True)
    try:
        return [dict(row) for row in con.execute("SELECT * FROM routes ORDER BY path,method")]
    finally:
        con.close()


def _stale_routes(pid, routes):
    project = store.get_project(pid)
    if not project or not routes:
        return []
    handler_ids = {route["handler_node_id"] for route in routes if route.get("handler_node_id")}
    if not handler_ids:
        return []
    con = _connect(project["db"])
    try:
        placeholders = ",".join("?" * len(handler_ids))
        existing = {row["id"] for row in con.execute(
            f"SELECT id FROM nodes WHERE id IN ({placeholders})", list(handler_ids)
        )}
    finally:
        con.close()
    return [route for route in routes if route.get("handler_node_id") and route["handler_node_id"] not in existing]


def list_routes(pid, with_desc=True):
    del with_desc
    routes = _load_route_rows(pid)
    stale = _stale_routes(pid, routes)
    if stale:
        project = store.get_project(pid)
        if project:
            rebuild_routes(pid, project)
            routes = _load_route_rows(pid)
    return routes


def _conf_of(meta):
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except json.JSONDecodeError:
            return 0.0
    if not isinstance(meta, dict):
        return 0.0
    try:
        return float(meta.get("confidence", 0.0))
    except (TypeError, ValueError):
        return 0.0


def _edge_ok(target_name, meta):
    return not FILTER_ENABLED or str(target_name).lower() not in GENERIC_NAMES or _conf_of(meta) >= MIN_CALL_CONF


def is_noise_node(node):
    path = str(node.get("file_path") or "").replace("\\", "/").lower()
    return any(part in path.split("/") for part in (
        "node_modules", "vendor", "third_party", "generated", "dist", "build",
    ))


def find_route(pid, project, route_id):
    del project
    return next((route for route in list_routes(pid) if route["id"] == route_id), None)


def _calls_join(con, ids, side, filter_generic=True):
    if side not in {"in", "out"}:
        raise ValueError("side must be 'in' or 'out'")
    if not ids:
        return []
    col = "target" if side == "in" else "source"
    ph = ",".join("?" * len(ids))
    rows = con.execute(
        f"SELECT e.id,e.source,e.target,e.kind,e.metadata,n.name AS target_name "
        f"FROM edges e LEFT JOIN nodes n ON n.id=e.target "
        f"WHERE e.{col} IN ({ph}) AND e.kind='calls'",
        list(ids),
    )
    return [
        dict(row) for row in rows
        if not filter_generic or row["kind"] != "calls"
        or _edge_ok(row["target_name"] or "", row["metadata"])
    ]


def _filter_edges(rows):
    seen = set()
    result = []
    for row in rows:
        key = (row["source"], row["target"], row["kind"])
        if key not in seen:
            seen.add(key)
            result.append(row)
    return result


def _nodes_info(con, ids):
    if not ids:
        return {}
    ph = ",".join("?" * len(ids))
    return {row["id"]: dict(row) for row in con.execute(
        f"SELECT id,kind,name,file_path,start_line,end_line,language FROM nodes WHERE id IN ({ph})",
        list(ids),
    )}


def _calls_edges(con, ids):
    return _filter_edges(_calls_join(con, ids, "in") + _calls_join(con, ids, "out"))


def _degree(edges):
    degree = {}
    for edge in edges:
        degree[edge["source"]] = degree.get(edge["source"], 0) + 1
        degree[edge["target"]] = degree.get(edge["target"], 0) + 1
    return degree


def _scan_decisions(root, node):
    lines = _read_lines(root, node.get("file_path", ""))
    start, end = int(node.get("start_line") or 1), int(node.get("end_line") or len(lines))
    decisions = []
    for line_no, text in enumerate(lines[max(0, start - 1):end], start):
        if re.match(r"^\s*(if|elif|else|except|case)\b", text):
            decisions.append({"line": line_no, "label": f"判断{len(decisions) + 1}", "text": text.strip()[:180]})
            if len(decisions) >= 40:
                break
    return decisions


def _bounded_bfs(con, seeds, direction, depth, max_nodes, include=None, layers=None,
                 layer0=0, parents=None, layer_sign=1):
    include = include if include is not None else set()
    layers = layers if layers is not None else {}
    parents = parents if parents is not None else {}
    frontier = set(seeds)
    for seed in frontier:
        include.add(seed)
        layers.setdefault(seed, layer0)
    for _ in range(max(0, int(depth))):
        edges = _calls_join(con, list(frontier), "out" if direction == "out" else "in")
        nxt = set()
        for edge in edges:
            other = edge["target"] if direction == "out" else edge["source"]
            parent = edge["source"] if direction == "out" else edge["target"]
            if other not in seeds:
                parents.setdefault(other, parent)
            if other not in include and len(include) + len(nxt) < max_nodes:
                nxt.add(other)
                layers[other] = layers.get(parent, layer0) + layer_sign
        include.update(nxt)
        frontier = nxt
        if not frontier:
            break
    return include, layers, parents


def _trace_path(focus, seed, parents):
    path, current, seen = [], focus, set()
    while current and current not in seen:
        seen.add(current)
        path.append(current)
        if current == seed:
            break
        current = parents.get(current)
    return list(reversed(path))


def build_flow(project, node_id=None, route_id=None, depth=3, max_nodes=160):
    route = find_route(project["id"], project, route_id) if route_id else None
    if node_id and not route:
        relation = route_for_node(project["id"], project, node_id)
        route = relation.get("route")
    root_id = route.get("handler_node_id") if route else node_id
    focus = node_id or root_id
    if not root_id or not focus:
        return {"error": "未找到流程图根节点"}
    con = _connect(project["db"])
    try:
        limit = min(400, max(1, int(max_nodes)))
        include, layers, parents = {root_id, focus}, {root_id: 0, focus: 0}, {}
        if root_id != focus:
            _bounded_bfs(con, [root_id], "out", min(6, max(1, depth)),
                         limit, include={root_id}, layers={root_id: 0}, parents=parents)
        path = _trace_path(focus, root_id, parents)
        include.update(path)
        for index, item in enumerate(path):
            layers[item] = index
        _bounded_bfs(con, [focus], "out", min(6, max(0, depth)),
                     limit, include=include, layers=layers, parents=parents)
        _bounded_bfs(con, [focus], "in", min(6, max(0, depth)),
                     limit, include=include, layers=layers, parents=parents, layer_sign=-1)
        edges = _filter_edges(_calls_edges(con, list(include)))
        nodes_by_id = _nodes_info(con, include)
        edges = [
            edge for edge in edges
            if edge["source"] in nodes_by_id and edge["target"] in nodes_by_id
        ]
        if focus not in nodes_by_id:
            return {"error": "节点不存在"}
        for item_id, item in nodes_by_id.items():
            item["layers"] = layers.get(item_id, 0)
            item["side"] = (
                "root" if item_id == root_id else "focus" if item_id == focus
                else "path" if item_id in path else "caller" if item["layers"] < 0 else "callee"
            )
        root = nodes_by_id.get(root_id)
        focus_node = nodes_by_id.get(focus)
    finally:
        con.close()
    alternatives = []
    if route and node_id:
        relation = route_for_node(project["id"], project, node_id)
        alternatives = [item for item in relation.get("candidates", []) if item["id"] != route["id"]]
    return {
        "root": root, "route": route, "focus": focus, "anchored_to_route": bool(route),
        "alt_routes": alternatives, "nodes": list(nodes_by_id.values()), "edges": edges,
        "decisions": _scan_decisions(project["root"], focus_node) if focus_node else [],
        "steps": [nodes_by_id[item] for item in path if item in nodes_by_id],
        "truncated": len(include) >= limit,
        "stats": {"nodes": len(nodes_by_id), "edges": len(edges)},
    }


def _common_prefix_len(a, b):
    count = 0
    for left, right in zip(str(a).split("/"), str(b).split("/")):
        if left != right:
            break
        count += 1
    return count


def route_for_node(pid, project, node_id, max_depth=6, max_ancestors=4000):
    del max_ancestors
    routes = list_routes(pid)
    direct = [route for route in routes if route.get("handler_node_id") == node_id]
    if direct:
        return {"route": direct[0], "distance": 0, "candidates": direct}
    con = _connect(project["db"])
    try:
        frontier, seen = {node_id}, {node_id}
        for distance in range(1, max(0, min(6, max_depth)) + 1):
            edges = _calls_join(con, list(frontier), "in", filter_generic=False)
            parents = {edge["source"] for edge in edges} - seen
            matches = [route for route in routes if route.get("handler_node_id") in parents]
            if matches:
                matches.sort(key=lambda route: (route["path"], route["method"]))
                return {"route": matches[0], "distance": distance, "candidates": matches}
            seen.update(parents)
            frontier = parents
            if not frontier:
                break
        return {"route": None, "distance": None, "candidates": []}
    finally:
        con.close()


def routes_for_nodes(pid, project, node_ids, max_depth=6):
    """Resolve route ownership for multiple nodes with one bounded-depth graph walk."""
    ids = list(dict.fromkeys(node_id for node_id in node_ids if node_id))
    if not ids:
        return {}
    routes = list_routes(pid)
    by_handler = {}
    for route in routes:
        handler_id = route.get("handler_node_id")
        if handler_id:
            by_handler.setdefault(handler_id, []).append(route)

    results = {}
    unresolved = set(ids)
    if not routes:
        return {
            node_id: {"route": None, "distance": None, "candidates": []}
            for node_id in ids
        }
    frontier = {}
    visited = {node_id: {node_id} for node_id in ids}
    for node_id in ids:
        direct = by_handler.get(node_id, [])
        if direct:
            results[node_id] = {
                "route": direct[0], "distance": 0, "candidates": direct,
            }
            unresolved.discard(node_id)
        else:
            frontier[node_id] = {node_id}

    if unresolved:
        con = _connect(project["db"])
        try:
            for distance in range(1, max(0, min(6, max_depth)) + 1):
                if not frontier:
                    break
                parents = {}
                frontier_ids = list(frontier)
                for start in range(0, len(frontier_ids), 400):
                    for edge in _calls_join(
                        con, frontier_ids[start:start + 400], "in", filter_generic=False,
                    ):
                        child, parent = edge["target"], edge["source"]
                        for origin in frontier.get(child, ()):
                            if parent not in visited[origin]:
                                visited[origin].add(parent)
                                parents.setdefault(parent, set()).add(origin)
                matches = {}
                for parent, origins in parents.items():
                    candidates = by_handler.get(parent, [])
                    for origin in origins & unresolved:
                        matches.setdefault(origin, []).extend(candidates)
                for origin, candidates in matches.items():
                    unique = {route["id"]: route for route in candidates}
                    ordered = sorted(
                        unique.values(),
                        key=lambda route: (route.get("path", ""), route.get("method", "")),
                    )
                    if ordered:
                        results[origin] = {
                            "route": ordered[0], "distance": distance,
                            "candidates": ordered,
                        }
                        unresolved.discard(origin)
                frontier = {
                    parent: origins & unresolved
                    for parent, origins in parents.items()
                    if origins & unresolved
                }
        finally:
            con.close()
    for node_id in unresolved:
        results[node_id] = {"route": None, "distance": None, "candidates": []}
    return results


def _handler_fanout(con, handler_id):
    return len(_calls_join(con, [handler_id], "out"))


def _comment_score(text, distance):
    return max(0, 100 - int(distance) * 10) + min(20, len(text or "") // 20)


def _split_top_level(text, sep=","):
    parts, start = [], 0
    angle = paren = bracket = brace = 0
    quote = None
    escaped = False
    for index, char in enumerate(text):
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
            continue
        if char in ("'", '"'):
            quote = char
        elif char == "<":
            angle += 1
        elif char == ">":
            angle = max(0, angle - 1)
        elif char == "(":
            paren += 1
        elif char == ")":
            paren = max(0, paren - 1)
        elif char == "[":
            bracket += 1
        elif char == "]":
            bracket = max(0, bracket - 1)
        elif char == "{":
            brace += 1
        elif char == "}":
            brace = max(0, brace - 1)
        elif char == sep and not (angle or paren or bracket or brace):
            parts.append(text[start:index].strip())
            start = index + 1
    tail = text[start:].strip()
    if tail:
        parts.append(tail)
    return parts


def _split_method_signature(sig):
    text = (sig or "").strip()
    angle = 0
    quote = None
    escaped = False
    opening = -1
    for index, char in enumerate(text):
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
            continue
        if char in ("'", '"'):
            quote = char
        elif char == "<":
            angle += 1
        elif char == ">":
            angle = max(0, angle - 1)
        elif char == "(" and angle == 0:
            opening = index
            break
    if opening < 0:
        return "", ""
    depth, closing, quote = 0, -1, None
    for index in range(opening, len(text)):
        char = text[index]
        if quote:
            if char == quote and (index == 0 or text[index - 1] != "\\"):
                quote = None
            continue
        if char in ("'", '"'):
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                closing = index
                break
    if closing < 0:
        return text[:opening].strip(), text[opening + 1:].strip()
    prefix = text[:opening].strip()
    # Node signatures may omit the method name and retain only return type + args.
    prefix = re.sub(r"\s+[A-Za-z_$][\w$]*\s*$", "", prefix) if re.search(
        r"\s+[A-Za-z_$][\w$]*\s*$", prefix
    ) else prefix
    prefix = re.sub(
        r"\b(public|private|protected|static|final|abstract|synchronized|native)\b",
        " ", prefix,
    )
    prefix = re.sub(r"\s+", " ", prefix).strip()
    return prefix, text[opening + 1:closing].strip()


def _generic_inner(type_name):
    match = re.search(r"<(.*)>", type_name or "")
    return match.group(1).strip() if match else ""


def _raw_type_kind(raw):
    text = (raw or "").strip()
    base = text.split("<", 1)[0].strip()
    inner = _generic_inner(raw or "")
    simple = base.rsplit(".", 1)[-1].lower().replace("[]", "")
    if base.endswith("[]") or text.endswith("...") or simple in {
        "list", "set", "collection", "iterable", "arraylist", "linkedlist",
    }:
        return "array", inner or text.removesuffix("[]").removesuffix("...")
    if simple in {"map", "hashmap", "linkedhashmap", "multimap"}:
        values = _split_top_level(inner)
        return "object", values[-1] if values else "Object"
    if simple in {"void", "none"}:
        return "void", ""
    if simple in {"boolean", "bool"}:
        return "boolean", ""
    if simple in {
        "int", "integer", "long", "short", "byte", "float", "double",
        "bigdecimal", "biginteger", "number",
    }:
        return "number", ""
    if simple in {
        "string", "char", "character", "uuid", "localdate", "localdatetime",
        "date", "timestamp", "instant", "multipartfile",
    }:
        return "string", ""
    return "object", inner


def _example_of(kind, name, inner=""):
    if kind == "number":
        return 1
    if kind == "boolean":
        return True
    if kind == "array":
        inner_kind, _ = _raw_type_kind(inner)
        return [_example_of(inner_kind, name)]
    if kind == "object":
        return {}
    if kind == "void":
        return None
    return "example" if not name or name.lower() in {"value", "name"} else str(name)


def _db_columns(con, table):
    try:
        return {row["name"] for row in con.execute(f"PRAGMA table_info({table})")}
    except sqlite3.Error:
        return set()


def _class_index(con, class_name, prefer_path=""):
    simple_name = str(class_name or "").rsplit(".", 1)[-1]
    columns = _db_columns(con, "nodes")
    optional = [column for column in ("qualified_name", "signature", "return_type") if column in columns]
    fields = ["id", "kind", "name", "file_path", "start_line", "end_line", "language"] + optional
    rows = [dict(row) for row in con.execute(
        f"SELECT {','.join(fields)} FROM nodes "
        "WHERE name=? AND kind IN ('class','interface','struct','record')",
        (simple_name,),
    )]
    if prefer_path:
        rows.sort(key=lambda row: (-_common_prefix_len(row.get("file_path", ""), prefer_path),
                                   row.get("file_path", "")))
    return rows


def _class_fields(con, class_name, prefer_path=""):
    classes = _class_index(con, class_name, prefer_path)
    if not classes:
        return []
    class_row = classes[0]
    node_columns = _db_columns(con, "nodes")
    edge_columns = _db_columns(con, "edges")
    select_fields = ["id", "kind", "name", "file_path", "start_line", "end_line"]
    for column in ("signature", "return_type", "type", "docstring", "visibility"):
        if column in node_columns:
            select_fields.append(column)
    if "source" not in edge_columns or "target" not in edge_columns:
        return []
    rows = con.execute(
        "SELECT n." + ",n.".join(select_fields) + " FROM edges e JOIN nodes n ON n.id=e.target "
        "WHERE e.source=? AND e.kind='contains' AND n.kind IN ('field','constant','property') "
        "UNION ALL "
        "SELECT n." + ",n.".join(select_fields) + " FROM edges e JOIN nodes n ON n.id=e.source "
        "WHERE e.target=? AND e.kind='contains' AND n.kind IN ('field','constant','property') "
        "ORDER BY start_line",
        (class_row["id"], class_row["id"]),
    ).fetchall()
    fields, seen = [], set()
    for raw in rows:
        row = dict(raw)
        name = row.get("name") or ""
        if name == "serialVersionUID" or name in seen:
            continue
        seen.add(name)
        declaration = " ".join(str(row.get(key) or "") for key in ("signature", "return_type", "type"))
        validation_source = declaration
        declaration = re.sub(r"@[\w.]+(?:\([^)]*\))?", " ", declaration)
        declaration = re.sub(
            r"\b(public|private|protected|static|final|volatile|transient|const)\b", " ", declaration
        )
        declaration = re.sub(r"\s+", " ", declaration).strip()
        type_match = re.search(
            r"([\w.$]+(?:\s*<[^;=]+>)?(?:\[\])?)\s+" + re.escape(name) + r"\b", declaration
        )
        typ = type_match.group(1).replace(" ", "") if type_match else (
            row.get("return_type") or declaration or "Object"
        )
        row["validations"] = [
            {"kind": match.group(1), "text": match.group(0)}
            for match in _JAVA_VALIDATION_ANN.finditer(validation_source)
        ]
        fields.append({**row, "type": typ})
    return fields


def _dto_params(con, class_name, where, prefer_path=""):
    result, stack = [], set()

    def expand(typ, field_name, location, depth, validations=None, line=0):
        simple = str(typ or "").rsplit(".", 1)[-1]
        kind, inner = _raw_type_kind(typ)
        param = {
            "name": field_name, "api_name": field_name, "type": typ, "kind": kind, "where": location,
            "required": any(item["kind"] in {"NotNull", "NotBlank", "NotEmpty"} for item in (validations or [])),
            "example": _example_of(kind, simple, inner),
        }
        if line:
            param["line"] = line
        if validations:
            param["validations"] = validations
        if kind == "array":
            item_kind, _ = _raw_type_kind(inner)
            param["items"] = {"type": inner, "kind": item_kind, "example": _example_of(item_kind, simple)}
            if item_kind == "object" and depth < 4:
                members = _class_fields(con, inner, prefer_path)
                if members:
                    param["items"]["fields"] = [
                        expand(field["type"], field["name"], location, depth + 1,
                               field.get("validations"), field.get("start_line", 0))
                        for field in members
                    ]
        if kind == "object" and depth < 4 and simple not in stack:
            members = _class_fields(con, simple, prefer_path)
            if members:
                stack.add(simple)
                param["fields"] = [
                    expand(field["type"], field["name"], location, depth + 1,
                           field.get("validations"), field.get("start_line", 0)) for field in members
                ]
                stack.remove(simple)
        return param

    for field in _class_fields(con, class_name, prefer_path):
        result.append(expand(
            field["type"], field["name"], where, 0,
            field.get("validations"), field.get("start_line", 0),
        ))
    return result


_JAVA_PARAM_ANN = re.compile(
    r"@(RequestBody|RequestParam|PathVariable|RequestHeader|RequestPart|ModelAttribute|CookieValue)\b"
)
_JAVA_FRAMEWORK_PARAM_TYPES = {
    "HttpServletRequest", "HttpServletResponse", "HttpSession", "Model",
    "BindingResult", "Principal", "ServletRequest", "ServletResponse",
}
_JAVA_WRAPPER_TYPES = {"ResponseEntity", "CommonResult", "Result", "ApiResponse", "Response"}
_JAVA_VALIDATION_ANN = re.compile(
    r"@(NotNull|NotBlank|NotEmpty|Size|Pattern|Min|Max|Positive|Negative|Valid)\b"
    r"(?:\(([^)]*)\))?"
)


def _java_param_parts(text):
    clean = re.sub(r"@\w+(?:\([^)]*\))?", " ", text)
    clean = re.sub(r"\b(final|volatile)\b", " ", clean).strip()
    match = re.match(r"(?P<type>[\w.$]+(?:\s*<.*>)?(?:\[\])?(?:\.\.\.)?)\s+(?P<name>[\w$]+)", clean)
    if not match:
        return "", "", []
    annotations = []
    for ann in _JAVA_PARAM_ANN.finditer(text):
        end = ann.end()
        value = ""
        if end < len(text) and text[end] == "(":
            depth = 1
            stop = end + 1
            quote = None
            while stop < len(text) and depth:
                char = text[stop]
                if quote:
                    if char == quote and text[stop - 1] != "\\":
                        quote = None
                elif char in ("'", '"'):
                    quote = char
                elif char == "(":
                    depth += 1
                elif char == ")":
                    depth -= 1
                stop += 1
            value = text[end + 1:stop - 1]
        annotations.append((ann.group(1), value))
    return match.group("type").replace(" ", ""), match.group("name"), annotations


def _annotation_options(value):
    options = {}
    pieces = _split_top_level(value)
    for index, piece in enumerate(pieces):
        if "=" in piece:
            key, raw = piece.split("=", 1)
            options[key.strip()] = raw.strip().strip("\"'")
        elif index == 0 and piece.strip():
            options["value"] = piece.strip().strip("\"'")
    return options


def _java_request(con, sig, method, prefer_path=""):
    _, args = _split_method_signature(sig)
    request = {"headers": [], "path_params": [], "query": [], "form": [],
               "body": None, "content_type": ""}
    body_params = []
    for raw in _split_top_level(args):
        typ, name, annotations = _java_param_parts(raw)
        if not typ or typ.rsplit(".", 1)[-1] in _JAVA_FRAMEWORK_PARAM_TYPES:
            continue
        simple_type = typ.rsplit(".", 1)[-1]
        kind, inner = _raw_type_kind(typ)
        annotation, value = annotations[0] if annotations else ("", "")
        opts = _annotation_options(value)
        api_name = opts.get("name") or opts.get("value") or name
        required = opts.get("required", "true").lower() != "false"
        default = opts.get("defaultValue", "")
        param = {
            "name": name, "api_name": api_name, "type": typ, "kind": kind,
            "required": required, "default": default,
            "example": _example_of(kind, name, inner),
        }
        if kind == "array":
            item_kind, _ = _raw_type_kind(inner)
            param["items"] = {"type": inner, "kind": item_kind, "example": _example_of(item_kind, name)}
            if item_kind == "object" and _class_fields(con, inner, prefer_path):
                param["items"]["fields"] = _dto_params(con, inner, "body", prefer_path)

        if annotation in {"PathVariable"}:
            param["required"] = True
            request["path_params"].append(param)
        elif annotation in {"RequestHeader", "CookieValue"}:
            param["in"] = "cookie" if annotation == "CookieValue" else "header"
            request["headers"].append(param)
        elif annotation == "RequestPart" or simple_type == "MultipartFile":
            param["kind"] = "file"
            param["example"] = "<file>"
            request["form"].append(param)
        elif annotation == "RequestBody" or (
            not annotation and method.upper() in {"POST", "PUT", "PATCH"} and kind == "object"
        ):
            if kind == "object" and _class_fields(con, inner or typ, prefer_path):
                body_params.extend(_dto_params(con, inner or typ, "body", prefer_path))
                request["body_dto"] = inner or typ
                request["body_required"] = required
            else:
                body_params.append({**param, "where": "body"})
                request["body_required"] = required
        elif annotation == "ModelAttribute" and kind == "object":
            request["query"].extend(_dto_params(con, inner or typ, "query", prefer_path))
        elif kind == "object" and _class_fields(con, inner or typ, prefer_path):
            request["query"].extend(_dto_params(con, inner or typ, "query", prefer_path))
        else:
            request["query"].append(param)
    if body_params:
        request["body"] = {"type": "object" if len(body_params) > 1 or request.get("body_dto") else body_params[0]["type"],
                           "fields": body_params, "example": {
                               item.get("api_name", item["name"]): item["example"] for item in body_params
                           }, "required": request.get("body_required", True)}
        request["content_type"] = "application/json"
    elif request["form"]:
        request["content_type"] = "multipart/form-data"
    for match in re.finditer(r"\{([^{}]+)\}", prefer_path):
        name = match.group(1)
        if not any(item["api_name"] == name for item in request["path_params"]):
            request["path_params"].append({
                "name": name, "api_name": name, "type": "String", "kind": "string",
                "required": True, "default": "", "example": "1" if name.lower().endswith("id") else "example",
            })
    return request


def _java_response(con, ret, prefer_path=""):
    type_name = (ret or "").strip()
    wrapper = ""
    data_type = type_name or "void"
    simple = re.sub(r"<.*>", "", type_name.rsplit(".", 1)[-1]).strip()
    inner = _generic_inner(type_name)
    if simple in _JAVA_WRAPPER_TYPES and inner:
        wrapper, data_type = simple, _split_top_level(inner)[0]
    kind, nested = _raw_type_kind(data_type)
    is_map = kind == "object" and data_type.rsplit(".", 1)[-1].lower() in {"map", "hashmap"}
    fields = []
    if kind == "object" and not is_map:
        fields = _dto_params(con, nested or data_type, "response", prefer_path)
        if fields and fields[0].get("name") == (nested or data_type):
            fields = fields[0].get("fields", [])
    elif kind == "array":
        item_kind, _ = _raw_type_kind(nested)
        item = {"name": "items", "type": nested, "kind": item_kind,
                "example": _example_of(item_kind, "items")}
        if item_kind == "object" and _class_fields(con, nested, prefer_path):
            item["fields"] = _dto_params(con, nested, "response", prefer_path)
        fields = [item]
    return {
        "type": kind, "wrapper": wrapper, "data_type": data_type, "is_map": is_map,
        "fields": fields, "format": "json" if kind != "void" else "empty",
        "success": {"status": 200, "example": _example_of(kind, "response", nested)},
        "errors": [],
    }


def _prefer_impl_method(con, row):
    if not row:
        return row
    span = int(row.get("end_line") or 0) - int(row.get("start_line") or 0)
    if span > 1:
        return row
    columns = _db_columns(con, "nodes")
    optional = [column for column in ("signature", "return_type", "qualified_name") if column in columns]
    select = ["id", "kind", "name", "file_path", "start_line", "end_line", "language"] + optional
    matches = [dict(item) for item in con.execute(
        f"SELECT {','.join(select)} FROM nodes WHERE name=? AND kind IN ('method','function')",
        (row.get("name"),),
    )]
    if not matches:
        return row
    matches.sort(key=lambda item: (
        0 if re.search(r"controller|resource", item.get("file_path", ""), re.I) else 1,
        -max(0, int(item.get("end_line") or 0) - int(item.get("start_line") or 0)),
    ))
    best = matches[0]
    return best if int(best.get("end_line") or 0) - int(best.get("start_line") or 0) > span else row


def _find_handler_method(con, route):
    handler_id = route.get("handler_node_id")
    if handler_id:
        columns = _db_columns(con, "nodes")
        optional = [column for column in ("signature", "return_type", "qualified_name", "docstring") if column in columns]
        row = con.execute(
            f"SELECT id,kind,name,file_path,start_line,end_line,language,{','.join(optional) or 'name'} "
            "FROM nodes WHERE id=?",
            (handler_id,),
        ).fetchone()
        if row:
            return _prefer_impl_method(con, dict(row))
    file_path, line = route.get("file_path", ""), int(route.get("line") or 0)
    if file_path and line:
        row = con.execute(
            "SELECT id,kind,name,file_path,start_line,end_line,language,signature "
            "FROM nodes WHERE file_path=? AND start_line<=? AND end_line>=? "
            "AND kind IN ('method','function') ORDER BY (end_line-start_line) LIMIT 1",
            (file_path, line, line),
        ).fetchone()
        if row:
            return _prefer_impl_method(con, dict(row))
    if handler_id:
        row = con.execute(
            "SELECT n.id,n.kind,n.name,n.file_path,n.start_line,n.end_line,n.language,n.signature "
            "FROM edges e JOIN nodes n ON n.id=e.target WHERE e.source=? AND n.kind IN ('method','function') "
            "ORDER BY n.start_line LIMIT 1",
            (handler_id,),
        ).fetchone()
        if row:
            return _prefer_impl_method(con, dict(row))
    return None


def _handler_method_node(project, route):
    con = _connect(project["db"])
    try:
        return _find_handler_method(con, route)
    finally:
        con.close()


def _read_handler_source(pid, project, route):
    del pid
    node = _handler_method_node(project, route)
    if not node:
        return "", None
    lines = _read_lines(project["root"], node.get("file_path", ""))
    start = max(1, int(node.get("start_line") or 1))
    end = min(len(lines), int(node.get("end_line") or start))
    return "\n".join(lines[start - 1:end]), node


def _guess_type(name, var_defaults, src):
    value = var_defaults.get(name)
    if value is not None:
        if isinstance(value, bool):
            return "boolean"
        if isinstance(value, (int, float)):
            return "number"
        if isinstance(value, (list, tuple, set)):
            return "array"
    match = re.search(rf"isinstance\(\s*{re.escape(name)}\s*,\s*([\w.]+)", src)
    if match:
        return _raw_type_kind(match.group(1))[0]
    return "string"


def _python_response(source):
    examples = []
    try:
        module = ast.parse(source)
    except SyntaxError:
        module = None
    if module:
        for node in ast.walk(module):
            if not isinstance(node, ast.Return) or node.value is None:
                continue
            value = node.value
            status = 200
            if isinstance(value, ast.Tuple) and value.elts:
                if len(value.elts) > 1:
                    try:
                        status = int(ast.literal_eval(value.elts[1]))
                    except (ValueError, TypeError):
                        pass
                value = value.elts[0]
            if isinstance(value, ast.Call) and getattr(value.func, "id", "") in {"jsonify", "dict"}:
                value = value.args[0] if value.args else value
            try:
                example = ast.literal_eval(value)
            except (ValueError, TypeError):
                example = None
            fields = []
            if isinstance(value, ast.Dict):
                for key, field_value in zip(value.keys, value.values):
                    try:
                        field_name = str(ast.literal_eval(key))
                    except (ValueError, TypeError):
                        continue
                    try:
                        field_example = ast.literal_eval(field_value)
                        field_kind = _guess_type(field_name, {field_name: field_example}, source)
                    except (ValueError, TypeError):
                        field_kind = "string"
                        field_example = "example"
                    fields.append({
                        "name": field_name, "api_name": field_name, "type": field_kind,
                        "kind": field_kind, "example": field_example,
                    })
                    if example is None:
                        example = {}
                    if isinstance(example, dict):
                        example[field_name] = field_example
            examples.append({"status": status, "example": example, "fields": fields})
    if examples:
        return examples[0]
    return {"status": 200, "example": {}, "fields": []}


def _java_route_spec(pid, project, route, node):
    del pid
    con = _connect(project["db"])
    try:
        node = _prefer_impl_method(con, node)
        signature = node.get("signature") or ""
        return_type, _ = _split_method_signature(signature)
        request = _java_request(con, signature, route.get("method", "GET"), route.get("path", ""))
        response = _java_response(con, return_type, node.get("file_path", ""))
    finally:
        con.close()
    source, _ = _read_handler_source(
        project["id"], project, {**route, "handler_node_id": node["id"]}
    )
    validations = []
    seen = set()
    start_line = int(node.get("start_line") or 1)
    for line_no, text in enumerate(source.splitlines(), start_line):
        annotation_matches = list(_JAVA_VALIDATION_ANN.finditer(text))
        if annotation_matches:
            for match in annotation_matches:
                item = {"line": line_no, "kind": match.group(1), "text": match.group(0)}
                key = (item["line"], item["text"])
                if key not in seen:
                    validations.append(item)
                    seen.add(key)
        if re.search(r"throw new \w+Exception|if\s*\(", text):
            item = {"line": line_no, "kind": "guard", "text": text.strip()[:240]}
            key = (item["line"], item["text"])
            if key not in seen:
                validations.append(item)
                seen.add(key)
    for match in _JAVA_VALIDATION_ANN.finditer(signature):
        item = {"line": start_line, "kind": match.group(1), "text": match.group(0)}
        key = (item["line"], item["text"])
        if key not in seen:
            validations.append(item)
            seen.add(key)
    def collect_param_validations(items):
        for param in items or []:
            for validation in param.get("validations", []):
                item = {
                    "line": param.get("line", start_line),
                    "kind": validation["kind"], "text": validation["text"],
                }
                key = (item["line"], item["text"])
                if key not in seen:
                    validations.append(item)
                    seen.add(key)
            collect_param_validations(param.get("fields"))
            collect_param_validations((param.get("items") or {}).get("fields"))

    for location in ("headers", "path_params", "query", "form"):
        collect_param_validations(request.get(location))
    collect_param_validations((request.get("body") or {}).get("fields"))
    return {
        "method": route.get("method", "GET"), "path": route.get("path", ""),
        "handler": node.get("name", route.get("handler_name", "")),
        "file_path": node.get("file_path", route.get("file_path", "")),
        "line": node.get("start_line", route.get("line", 0)), "signature": signature,
        "request": request, "response": response, "response_fields": response["fields"],
        "validations": validations, "source": "static-java",
        "description": node.get("docstring", ""), "samples": [],
        "warnings": (
            ["无法从源码静态展开返回 DTO 字段"]
            if response["type"] == "object" and not response["is_map"] and not response["fields"]
            else []
        ),
    }


def _python_route_spec(pid, project, route, node, source):
    del pid
    method = route.get("method", "GET").upper()
    params, defaults, variables = {}, {}, {}
    for match in re.finditer(
        r"request\.(args|form|values)\.get\(\s*['\"]([^'\"]+)['\"](?:\s*,\s*([^)\n]+))?",
        source,
    ):
        location, name, default_expr = match.groups()
        default = None
        if default_expr:
            try:
                default = ast.literal_eval(default_expr.strip())
            except (ValueError, SyntaxError):
                default = default_expr.strip()
        defaults[name] = default
        kind = _guess_type(name, defaults, source)
        variable_match = re.search(
            rf"\b([A-Za-z_]\w*)\s*=\s*request\.{location}\.get\(\s*['\"]{re.escape(name)}['\"]",
            source,
        )
        if variable_match:
            variables[name] = variable_match.group(1)
        params[name] = {
            "name": name, "api_name": name, "type": kind, "kind": kind,
            "where": "form" if location == "form" else "query",
            "required": False,
            "default": default, "example": _example_of(kind, name),
        }
    path_params = []
    for name in re.findall(r"<(?:[^:>]+:)?([A-Za-z_]\w*)>", route.get("path", "")):
        path_params.append({
            "name": name, "api_name": name, "type": "string", "kind": "string",
            "where": "path", "required": True, "default": "", "example": "1" if name.lower().endswith("id") else "example",
        })
    validations = []
    for line_no, text in enumerate(source.splitlines(), int(node.get("start_line") or 1)):
        if re.search(r"if\s+not\s+|isinstance\(|raise\s+\w+|assert\s+", text):
            validations.append({"line": line_no, "kind": "guard", "text": text.strip()[:240]})
    for name, item in params.items():
        if re.search(rf"if\s+not\s+request\.(?:args|form|values)\.get\(\s*['\"]{re.escape(name)}['\"]", source):
            item["required"] = True
        local_name = variables.get(name)
        if local_name and re.search(rf"if\s+not\s+{re.escape(local_name)}\b", source):
            item["required"] = True
    body = None
    if re.search(r"request\.(?:get_json|json)\b", source):
        body = {"type": "object", "fields": [], "example": {}}
    response_value = _python_response(source)
    response = {
        "type": "json" if body or "jsonify" in source else "unknown",
        "wrapper": "", "data_type": "json" if "jsonify" in source else "unknown",
        "is_map": False, "fields": [], "format": "json",
        "success": {"status": response_value["status"], "example": response_value["example"]},
        "errors": [],
    }
    response["fields"] = response_value["fields"]
    warnings = []
    if response["type"] == "unknown":
        warnings.append("未能从静态源码推断响应结构")
    if body and not body["fields"]:
        warnings.append("已识别 JSON 请求体，但未能静态推断其字段")
    return {
        "method": method, "path": route.get("path", ""),
        "handler": node.get("name", route.get("handler_name", "")),
        "file_path": node.get("file_path", route.get("file_path", "")),
        "line": node.get("start_line", route.get("line", 0)),
        "signature": node.get("signature", ""), "request": {
            "headers": [], "path_params": path_params,
            "query": [item for item in params.values() if item["where"] == "query"],
            "form": [item for item in params.values() if item["where"] == "form"],
            "body": body, "content_type": "application/json" if body else (
                "application/x-www-form-urlencoded" if any(item["where"] == "form" for item in params.values()) else ""
            ),
        },
        "response": response, "response_fields": response["fields"],
        "validations": validations, "source": "static-python",
        "description": node.get("docstring", ""), "samples": [],
        "warnings": warnings,
    }


def _build_route_samples(spec):
    return _build_samples(spec)


def build_mindmap(project, node_id=None, route_id=None, depth=2, max_nodes=200, anchor_node=False):
    if route_id and not anchor_node:
        route = find_route(project["id"], project, route_id)
        node_id = route.get("handler_node_id") if route else node_id
    if not node_id:
        return {"error": "未找到思维导图根节点"}
    con = _connect(project["db"])
    try:
        limit = min(400, max(1, int(max_nodes)))
        include, layers, parents = {node_id}, {node_id: 0}, {}
        _bounded_bfs(con, [node_id], "out", min(4, max(0, depth)),
                     limit, include=include, layers=layers, parents=parents)
        _bounded_bfs(con, [node_id], "in", min(4, max(0, depth)),
                     limit, include=include, layers=layers, parents=parents, layer_sign=-1)
        base_include = set(include)
        dep_edges = con.execute(
            "SELECT id,source,target,kind FROM edges WHERE kind IN ('references','instantiates','extends')"
        ).fetchall()
        dependencies = []
        truncated = False
        for row in dep_edges:
            if row["source"] in base_include or row["target"] in base_include:
                new_ids = {row["source"], row["target"]} - include
                if len(include) + len(new_ids) > limit:
                    truncated = True
                    continue
                dependencies.append(dict(row))
                include.update(new_ids)
                layers.setdefault(row["source"], 1)
                layers.setdefault(row["target"], 1)
        edges = _filter_edges(_calls_edges(con, list(include)) + dependencies)
        nodes = _nodes_info(con, include)
        edges = [edge for edge in edges if edge["source"] in nodes and edge["target"] in nodes]
        for item_id, item in nodes.items():
            item["layers"] = layers.get(item_id, 0)
            item["side"] = (
                "root" if item_id == node_id else "dep" if item["layers"] > 0
                else "caller" if item["layers"] < 0 else "callee"
            )
        return {"nodes": list(nodes.values()), "edges": edges,
                "truncated": truncated or len(include) >= limit,
                "stats": {"nodes": len(nodes), "edges": len(edges)}}
    finally:
        con.close()


def route_spec(pid, project, route):
    node = _handler_method_node(project, route)
    if not node:
        return {
            "method": route.get("method", "GET"), "path": route.get("path", ""),
            "handler": route.get("handler_name", ""), "file_path": route.get("file_path", ""),
            "line": route.get("line", 0), "signature": "", "request": {
                "headers": [], "path_params": [], "query": [], "form": [], "body": None,
                "content_type": "",
            },
            "response": {"type": "unknown", "wrapper": "", "data_type": "unknown",
                         "is_map": False, "fields": [], "format": "unknown",
                         "success": {"status": 200, "example": None}, "errors": []},
            "response_fields": [], "validations": [], "source": "static",
            "description": "", "samples": [],
            "warnings": ["未能将路由定位到源代码处理函数"],
        }
    source, node = _read_handler_source(pid, project, {**route, "handler_node_id": node["id"]})
    language = str(node.get("language") or "").lower()
    signature = node.get("signature") or ""
    if language in {"java", "kotlin"} or "@" in signature and "Request" in signature:
        result = _java_route_spec(pid, project, route, node)
    elif language in {"", "python", "py"} or Path(node.get("file_path") or "").suffix.lower() == ".py":
        result = _python_route_spec(pid, project, route, node, source)
    else:
        result = {
            "method": route.get("method", "GET"), "path": route.get("path", ""),
            "handler": node.get("name", route.get("handler_name", "")),
            "file_path": node.get("file_path", route.get("file_path", "")),
            "line": node.get("start_line", route.get("line", 0)),
            "signature": signature, "request": {
                "headers": [], "path_params": [], "query": [], "form": [],
                "body": None, "content_type": "",
            },
            "response": {"type": "unknown", "wrapper": "", "data_type": "unknown",
                         "is_map": False, "fields": [], "format": "unknown",
                         "success": {"status": 200, "example": None}, "errors": []},
            "response_fields": [], "validations": [], "source": "static-unsupported",
            "description": node.get("docstring", ""), "samples": [],
            "warnings": [f"暂不支持 {language or Path(node.get('file_path') or '').suffix} 的静态路由参数解析"],
        }
    if result["source"] != "static-unsupported":
        result["samples"] = _build_samples(result)
    return result


def _fill_path(path, params):
    values = {}
    for item in params:
        values[item.get("api_name") or item["name"]] = item.get("example", "1")
        values[item.get("name")] = item.get("example", "1")
    path = re.sub(
        r"\{([^{}]+)\}", lambda match: str(values.get(match.group(1), "1")), path
    )
    return re.sub(
        r"<(?:[^:>]+:)?([A-Za-z_]\w*)>",
        lambda match: str(values.get(match.group(1), "1")), path,
    )


def _build_samples(spec):
    request = spec.get("request") or {}
    method = (spec.get("method") or "GET").upper()
    url = _fill_path(spec.get("path", "/"), request.get("path_params", []))
    def value_for(item):
        default = item.get("default")
        return default if default not in (None, "") else item.get("example", "example")

    query = request.get("query") or []
    query_values = {
        item.get("api_name") or item["name"]: value_for(item)
        for item in query
    }
    if query_values:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(query_values)
    headers = {
        item.get("api_name") or item["name"]: value_for(item)
        for item in request.get("headers", [])
    }
    body = (request.get("body") or {}).get("example")
    if body is None and request.get("form"):
        body = {
            item.get("api_name") or item["name"]: value_for(item)
            for item in request["form"]
        }
    curl_parts = ["curl", "-X", method, f"'{url}'"]
    for key, value in headers.items():
        curl_parts.extend(["-H", f"'{key}: {value}'"])
    multipart = request.get("content_type") == "multipart/form-data"
    if request.get("content_type") and not multipart:
        curl_parts.extend(["-H", f"'Content-Type: {request['content_type']}'"])
    if multipart:
        for item in request.get("form", []):
            name = item.get("api_name") or item["name"]
            value = value_for(item)
            if item.get("kind") == "file":
                value = "@" + str(value).strip("<>") if str(value).startswith("<") else "@" + str(value)
            curl_parts.extend(["-F", f"'{name}={value}'"])
    elif body is not None:
        curl_parts.extend(["-d", f"'{json.dumps(body, ensure_ascii=False)}'"])
    return [{
        "method": method, "url": url, "path": _fill_path(spec.get("path", "/"), request.get("path_params", [])),
        "headers": headers, "body": body, "curl": " ".join(curl_parts),
    }]


def _example_for_type(typ, name):
    if typ in {"int", "integer", "number", "float"}:
        return 1
    if typ in {"bool", "boolean"}:
        return True
    if typ in {"array", "list"}:
        return []
    return name or "example"


def _node_descs(pid, ids):
    del pid
    return {node_id: "" for node_id in ids}


def _neighbors(con, ids, direction):
    return _calls_join(con, ids, direction)


def _module_key(file_path, depth=3):
    parts = [part for part in str(file_path or "").replace("\\", "/").split("/") if part]
    directories = parts[:-1] if len(parts) > 1 else []
    return "/".join(directories[:max(1, depth)]) if directories else "(root)"


def build_project_flow(project, max_nodes=400, route_depth=1, include_callees=True, **kwargs):
    routes = list_routes(project["id"])
    limit = min(1200, max(1, int(max_nodes)))
    module_depth = min(8, max(1, int(kwargs.get("module_depth", 3))))
    root_id = f"project:{project['id']}"
    nodes = [{"id": root_id, "kind": "project", "name": Path(project["root"]).name,
              "file_path": "", "group": True}]
    edges, route_nodes = [], []
    seen_nodes, seen_edges = {root_id}, set()
    expanded_handlers = set()
    modules = {}
    for route in routes:
        key = _module_key(route.get("file_path"), module_depth)
        modules.setdefault(key, []).append(route)

    def add_module(module_path):
        module_id = f"module:{project['id']}:{module_path}"
        if module_id not in seen_nodes:
            parent_path = "/".join(module_path.split("/")[:-1])
            parent_id = root_id if parent_path in {"", "(root)"} else add_module(parent_path)
            if not parent_id or len(nodes) >= limit:
                return None
            seen_nodes.add(module_id)
            nodes.append({
                "id": module_id, "kind": "module", "name": module_path,
                "file_path": module_path, "group": True,
            })
            edge_id = f"{parent_id}->{module_id}"
            edges.append({"id": edge_id, "source": parent_id, "target": module_id, "kind": "contains"})
        return module_id if module_id in seen_nodes else None

    for module_path, module_routes in sorted(modules.items()):
        module_id = add_module(module_path)
        if not module_id:
            break
        for route in module_routes:
            if len(nodes) >= limit:
                break
            route_node = {
                "id": route["id"], "kind": "route", "name": f'{route["method"]} {route["path"]}',
                "file_path": route["file_path"], "start_line": route["line"],
                "group": False, "route_id": route["id"],
            }
            if route_node["id"] not in seen_nodes:
                seen_nodes.add(route_node["id"])
                nodes.append(route_node)
                route_nodes.append(route_node)
                edges.append({"id": f"{module_id}->{route['id']}", "source": module_id,
                              "target": route["id"], "kind": "contains"})
            handler_id = route.get("handler_node_id")
            if not handler_id:
                continue
            if handler_id not in seen_nodes:
                if len(nodes) >= limit:
                    break
                seen_nodes.add(handler_id)
                nodes.append({
                    "id": handler_id, "kind": "function", "name": route.get("handler_name") or "handler",
                    "file_path": route["file_path"], "start_line": route["line"], "side": "root",
                })
            edges.append({"id": f'{route["id"]}->{handler_id}', "source": route["id"],
                          "target": handler_id, "kind": "route_of"})
            if include_callees and route_depth > 0 and handler_id not in expanded_handlers:
                expanded_handlers.add(handler_id)
                sub = graph.subgraph(
                    project["db"], [handler_id], depth=min(3, route_depth),
                    max_nodes=max(1, limit - len(nodes)),
                )
                for item in sub["nodes"]:
                    if item["id"] not in seen_nodes and len(nodes) < limit:
                        seen_nodes.add(item["id"])
                        item["side"] = "callee"
                        nodes.append(item)
                for edge in sub["edges"]:
                    key = (edge["source"], edge["target"], edge["kind"])
                    if key not in seen_edges:
                        seen_edges.add(key)
                        edges.append(edge)
    if not routes:
        con = _connect(project["db"])
        try:
            rows = con.execute(
                "SELECT DISTINCT file_path FROM nodes WHERE file_path IS NOT NULL AND file_path!=''"
            )
            module_paths = sorted({_module_key(row["file_path"], module_depth) for row in rows})
        finally:
            con.close()
        for module_path in module_paths:
            if len(nodes) >= limit:
                break
            add_module(module_path)
    return {
        "nodes": nodes, "edges": edges, "routes": route_nodes,
        "truncated": (len(route_nodes) < len(routes)) or len(nodes) >= limit,
        "stats": {"routes": len(route_nodes), "nodes": len(nodes), "edges": len(edges)},
        "route_depth": route_depth, "include_callees": include_callees,
    }


def build_project_mindmap(project, max_nodes=400, route_depth=0, module_depth=3):
    return build_project_flow(
        project, max_nodes=max_nodes, route_depth=route_depth,
        include_callees=False, module_depth=module_depth,
    )
