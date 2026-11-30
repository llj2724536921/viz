# -*- coding: utf-8 -*-
"""Bounded upstream impact analysis for symbols and routes."""
import json
import re
import sqlite3

import flow

GENERIC_NAMES = {
    "get", "set", "save", "query", "insert", "update", "delete", "create",
    "read", "write", "list", "find", "load", "run", "handle", "process",
}
NOISE_PARTS = {
    "node_modules", "vendor", "third_party", "generated", "dist", "build",
    "__pycache__", "site-packages",
}
ENTITY_RE = re.compile(r"(entity|model|record|table|dto|schema|document)", re.I)
WRITE_RE = re.compile(
    r"(^|[_\W])(save|insert|update|delete|create|remove|merge|persist|execute)([_\W]|$)",
    re.I,
)


def _columns(con, table):
    return {row["name"] for row in con.execute(f"PRAGMA table_info({table})")}


def _conf_ok(target_name, meta, target_file=None):
    del target_file
    name = str(target_name or "").lower()
    if name not in GENERIC_NAMES:
        return True
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except json.JSONDecodeError:
            return False
    if not isinstance(meta, dict):
        return False
    try:
        return float(meta.get("confidence", 0)) >= 0.85
    except (TypeError, ValueError):
        return False


def _node(con, nid):
    columns = _columns(con, "nodes")
    fields = [name for name in (
        "id", "kind", "name", "qualified_name", "file_path",
        "start_line", "end_line", "language",
    ) if name in columns]
    row = con.execute(
        f"SELECT {','.join(fields)} FROM nodes WHERE id=?", (nid,)
    ).fetchone()
    return dict(row) if row else None


def _callers(con, ids, limit=200):
    return _related_calls(con, ids, "in", limit)


def _callees(con, ids, limit=200):
    return _related_calls(con, ids, "out", limit)


def _related_calls(con, ids, direction, limit):
    ids = list(dict.fromkeys(item for item in ids if item))
    if not ids:
        return []
    edge_cols = _columns(con, "edges")
    node_cols = _columns(con, "nodes")
    metadata = "e.metadata" if "metadata" in edge_cols else "NULL AS metadata"
    qualified = "n.qualified_name" if "qualified_name" in node_cols else "'' AS qualified_name"
    if direction == "in":
        join_col, select_col = "e.target", "e.source"
    else:
        join_col, select_col = "e.source", "e.target"
    placeholders = ",".join("?" * len(ids))
    rows = con.execute(
        f"SELECT DISTINCT n.id,n.kind,n.name,{qualified},n.file_path,"
        f"n.start_line,n.end_line,n.language,{metadata} "
        f"FROM edges e JOIN nodes n ON n.id={select_col} "
        f"WHERE {join_col} IN ({placeholders}) AND e.kind='calls' "
        f"ORDER BY n.file_path,n.start_line LIMIT ?",
        (*ids, max(limit * 4, limit)),
    )
    result = []
    for row in rows:
        item = dict(row)
        if not _conf_ok(item["name"], item.pop("metadata", None), item.get("file_path")):
            continue
        if _is_noise_path(item.get("file_path")):
            continue
        result.append(item)
        if len(result) >= limit:
            break
    return result


def _routes_for(pid, project, ids):
    ids = set(ids)
    if not ids:
        return []
    routes = flow.list_routes(pid)
    return [route for route in routes if route.get("handler_node_id") in ids]


def _is_data_entity(con, eid, name, file_path):
    node = _node(con, eid)
    if not node:
        return False
    path = str(file_path or node.get("file_path") or "").replace("\\", "/").lower()
    return (
        node.get("kind") in {"class", "interface", "struct", "enum"}
        and (bool(ENTITY_RE.search(str(name or node.get("name") or "")))
             or any(part in path.split("/") for part in ("entity", "entities", "models", "model", "schema")))
    )


def _same_table_writers(con, ids, limit=60):
    ids = list(dict.fromkeys(item for item in ids if item))
    if not ids:
        return []
    edge_cols = _columns(con, "edges")
    node_cols = _columns(con, "nodes")
    if not {"source", "target", "kind"} <= edge_cols:
        return []
    qualified = "n.qualified_name" if "qualified_name" in node_cols else "'' AS qualified_name"
    entity_nodes, seed_nodes = {}, set(ids)
    for nid in ids:
        node = _node(con, nid)
        if node and _is_data_entity(con, nid, node.get("name"), node.get("file_path")):
            entity_nodes[nid] = node
            continue
        links = con.execute(
            "SELECT source,target FROM edges WHERE (source=? OR target=?) "
            "AND kind IN ('references','instantiates','writes','writes_to')",
            (nid, nid),
        )
        for link in links:
            entity_id = link["target"] if link["source"] == nid else link["source"]
            entity = _node(con, entity_id)
            if entity and _is_data_entity(
                con, entity_id, entity.get("name"), entity.get("file_path")
            ):
                entity_nodes[entity_id] = entity
    if not entity_nodes:
        return []
    result, seen = [], set(seed_nodes)
    for entity_id, entity in entity_nodes.items():
        rows = con.execute(
            f"SELECT DISTINCT n.id,n.kind,n.name,{qualified},n.file_path,"
            "n.start_line,n.end_line,n.language FROM edges e "
            "JOIN nodes n ON n.id=CASE WHEN e.source=? THEN e.target ELSE e.source END "
            "WHERE (e.source=? OR e.target=?) AND e.kind IN "
            "('references','instantiates','calls','writes','writes_to') "
            "AND n.kind IN ('function','method') ORDER BY n.file_path,n.start_line LIMIT ?",
            (entity_id, entity_id, entity_id, max(limit * 4, limit)),
        )
        for row in rows:
            writer = dict(row)
            if writer["id"] in seen or _is_noise_path(writer.get("file_path")):
                continue
            if not WRITE_RE.search(writer.get("name") or ""):
                continue
            writer["entity_id"] = entity_id
            writer["entity_name"] = entity.get("name") or ""
            result.append(writer)
            seen.add(writer["id"])
            if len(result) >= limit:
                return result
    return result


def _is_hub(node):
    name = str(node.get("name") or "").lower()
    path = str(node.get("file_path") or "").replace("\\", "/").lower()
    return (
        name in {"logger", "logging", "metrics", "tracer", "telemetry"}
        or any(part in path.split("/") for part in ("logging", "metrics", "telemetry"))
    )


def _is_noise_path(file_path):
    parts = str(file_path or "").replace("\\", "/").lower().split("/")
    return any(part in NOISE_PARTS for part in parts)


def _role_of(file_path):
    path = str(file_path or "").replace("\\", "/").lower()
    parts = path.split("/")
    if any(part in {"test", "tests", "__tests__"} or part.startswith("test_") for part in parts):
        return "test"
    if any(part in {"controller", "controllers", "api", "routes", "views"} for part in parts):
        return "接口"
    if any(part in {"service", "services", "usecase", "usecases"} for part in parts):
        return "业务逻辑"
    if any(part in {"dao", "repository", "repositories", "mapper", "model", "models", "entity"} for part in parts):
        return "数据访问"
    if any(part in {"config", "configs", "settings"} for part in parts):
        return "配置"
    return "通用模块"


def _risk(seeds, direct_nodes, routes, callees):
    score = min(100, len(seeds) * 12 + len(direct_nodes) * 5 + len(routes) * 15 + len(callees) * 2)
    reasons = []
    if routes:
        reasons.append(f"影响 {len(routes)} 条 API 路由")
    if direct_nodes:
        reasons.append(f"有 {len(direct_nodes)} 个直接上游调用点")
    if len(callees) >= 10:
        reasons.append(f"下游关联范围较大（{len(callees)} 个符号）")
    if score >= 65:
        level = "high"
    elif score >= 30:
        level = "medium"
    else:
        level = "low"
    return {"level": level, "score": score, "reasons": reasons}


def impact(db_path, pid, project, node_ids, depth=3, max_nodes=300):
    if isinstance(node_ids, str):
        node_ids = [node_ids]
    depth = min(6, max(0, int(depth)))
    max_nodes = min(1000, max(1, int(max_nodes)))
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        seeds, rejected = [], []
        for node_id in dict.fromkeys(node_ids or []):
            node = _node(con, node_id)
            if not node:
                rejected.append({"id": node_id, "reason": "节点不存在"})
            elif _is_noise_path(node.get("file_path")):
                rejected.append({"id": node_id, "reason": "噪声或生成目录"})
            else:
                seeds.append(node)
        if not seeds:
            return {
                "seeds": [], "direct": [], "indirect": [], "hub": [], "routes": [],
                "callees": [], "same_table": [], "files": [],
                "risk": _risk([], [], [], []), "rejected": rejected,
            }

        seed_ids = {node["id"] for node in seeds}
        distances = {}
        frontier, visited = set(seed_ids), set(seed_ids)
        hubs = []
        for level in range(1, depth + 1):
            callers = _callers(con, list(frontier), limit=max_nodes)
            next_ids = set()
            for node in callers:
                if node["id"] in visited:
                    continue
                visited.add(node["id"])
                node["distance"] = level
                if _is_hub(node):
                    hubs.append(node)
                else:
                    distances[node["id"]] = node
                    next_ids.add(node["id"])
                if len(visited) >= max_nodes:
                    break
            frontier = next_ids
            if not frontier or len(visited) >= max_nodes:
                break

        direct = [node for node in distances.values() if node["distance"] == 1]
        indirect = [node for node in distances.values() if node["distance"] > 1]
        relevant_ids = seed_ids | {node["id"] for node in direct}
        routes = _routes_for(pid, project, relevant_ids)
        callees = [
            node for node in _callees(con, list(relevant_ids), limit=40)
            if node["id"] not in relevant_ids
        ]
        same_table = _same_table_writers(con, list(seed_ids), limit=60)

        file_roles = {}
        def add_file(node, role):
            path = node.get("file_path")
            priority = {"caller": 0, "entity": 1, "seed": 2, "route": 3}
            if path and (
                path not in file_roles or priority[role] > priority[file_roles[path]]
            ):
                file_roles[path] = role
        for node in seeds:
            add_file(node, "seed")
        for node in direct + indirect + hubs:
            add_file(node, "caller")
        for node in same_table:
            add_file(node, "entity")
        for route in routes:
            add_file(route, "route")
        files = [
            {"path": path, "role": role, "module_role": _role_of(path)}
            for path, role in sorted(file_roles.items())
        ]
        return {
            "seeds": seeds, "direct": direct, "indirect": indirect, "hub": hubs,
            "routes": routes, "callees": callees, "same_table": same_table,
            "files": files, "risk": _risk(seeds, direct, routes, callees),
            "rejected": rejected,
        }
    finally:
        con.close()


def impact_routes(pid, project, route_id):
    route = flow.find_route(pid, project, route_id)
    if not route:
        return {"error": "路由不存在"}
    handler = route.get("handler_node_id")
    if not handler:
        return {"error": "路由没有可分析的处理函数"}
    return impact(project["db"], pid, project, [handler])
