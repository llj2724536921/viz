# -*- coding: utf-8 -*-
"""Aggregate cached graph annotations into project concepts."""
import json
import re
import time

import llm
import store

CONCEPT_COLUMNS = (
    "id", "project_id", "name", "norm_name", "aliases", "category", "level",
    "one_liner", "why", "how_in_project", "pitfall", "prerequisites", "related",
    "ref_count", "flow_count", "node_count", "first_seen", "last_seen",
)


def normalize_name(name: str):
    value = str(name or "").strip().lower()
    value = re.split(r"\s*/\s*", value, maxsplit=1)[0]
    value = re.sub(r"[（(].*?[）)]", "", value)
    return re.sub(r"[\s\W_]+", "", value, flags=re.UNICODE)


def _uniq(items):
    seen, result = set(), []
    for item in items:
        if not isinstance(item, str):
            continue
        item = item.strip()
        key = normalize_name(item)
        if key and key not in seen:
            seen.add(key)
            result.append(item)
    return result


def _pick_best(current, candidate):
    if current is None:
        return dict(candidate)
    merged = dict(current)
    for key in ("one_liner", "why", "how_in_project", "pitfall"):
        if len(str(candidate.get(key) or "")) > len(str(merged.get(key) or "")):
            merged[key] = candidate.get(key) or ""
    for key in ("category", "level"):
        if not merged.get(key) and candidate.get(key):
            merged[key] = candidate[key]
    for key in ("aliases", "prerequisites", "related"):
        merged[key] = _uniq((merged.get(key) or []) + (candidate.get(key) or []))
    merged["refs"] = (merged.get("refs") or []) + (candidate.get("refs") or [])
    merged["flow_ids"] = _uniq((merged.get("flow_ids") or []) + (candidate.get("flow_ids") or []))
    merged["first_seen"] = min(merged.get("first_seen") or candidate["first_seen"],
                               candidate["first_seen"])
    merged["last_seen"] = max(merged.get("last_seen") or candidate["last_seen"],
                              candidate["last_seen"])
    return merged


def _ensure_tables(con):
    con.executescript("""
        CREATE TABLE IF NOT EXISTS concepts(
          id TEXT PRIMARY KEY, project_id TEXT, name TEXT, norm_name TEXT,
          aliases TEXT, category TEXT, level TEXT, one_liner TEXT, why TEXT,
          how_in_project TEXT, pitfall TEXT, prerequisites TEXT, related TEXT,
          ref_count INTEGER DEFAULT 0, flow_count INTEGER DEFAULT 0,
          node_count INTEGER DEFAULT 0, first_seen INTEGER, last_seen INTEGER
        );
        CREATE TABLE IF NOT EXISTS concept_refs(
          concept_id TEXT, root_node_id TEXT, view_kind TEXT, depth INTEGER,
          node_id TEXT, node_name TEXT, file_path TEXT, line INTEGER, note TEXT,
          PRIMARY KEY(concept_id,root_node_id,node_id,note)
        );
        CREATE INDEX IF NOT EXISTS idx_concept_refs_node ON concept_refs(node_id);
        CREATE TABLE IF NOT EXISTS build_meta(key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS annotations(
          cache_key TEXT PRIMARY KEY, project_id TEXT, node_id TEXT, view_kind TEXT,
          depth INTEGER, payload TEXT, created_at INTEGER
        );
    """)


def _iter_annotations(con, pid):
    return con.execute(
        "SELECT node_id,view_kind,depth,payload,created_at FROM annotations "
        "WHERE project_id=? ORDER BY created_at,node_id",
        (pid,),
    ).fetchall()


def _resolve_refs(payload):
    refs = []
    for item in payload.get("knowledge", []) if isinstance(payload, dict) else []:
        if not isinstance(item, dict):
            continue
        refs.extend(ref for ref in item.get("code_refs", []) if isinstance(ref, dict))
    return refs


def rebuild(pid: str, on_progress=None):
    con = store.open_sidecar(pid)
    try:
        _ensure_tables(con)
        annotations = _iter_annotations(con, pid)
        aggregates = {}
        src_max = 0
        graph_context = {"nodes": llm._load_knowledge_nodes(pid)}
        for index, row in enumerate(annotations):
            if on_progress and index % 50 == 0:
                on_progress(f"聚合知识注解 {index}/{len(annotations)}")
            try:
                payload = json.loads(row["payload"])
            except (TypeError, json.JSONDecodeError):
                continue
            payload = llm.normalize_knowledge(payload, graph=graph_context, pid=pid)
            created_at = int(row["created_at"] or 0)
            src_max = max(src_max, created_at)
            for item in payload.get("knowledge", []):
                name = str(item.get("name") or "").strip()
                norm_name = normalize_name(name)
                if not norm_name:
                    continue
                refs = []
                for ref in item.get("code_refs") or []:
                    refs.append({
                        "root_node_id": row["node_id"],
                        "view_kind": row["view_kind"] or "flow",
                        "depth": int(row["depth"] or 0),
                        "node_id": ref.get("node_id") or "",
                        "node_name": ref.get("node") or "",
                        "file_path": ref.get("file_path") or "",
                        "line": int(ref.get("line") or 0),
                        "note": ref.get("note") or "",
                    })
                candidate = {
                    "name": name, "norm_name": norm_name,
                    "aliases": _uniq(item.get("aliases") or []),
                    "category": item.get("category") or "",
                    "level": item.get("level") or "",
                    "one_liner": item.get("one_liner") or "",
                    "why": item.get("why") or "",
                    "how_in_project": item.get("how_in_project") or "",
                    "pitfall": item.get("pitfall") or "",
                    "prerequisites": _uniq(item.get("prerequisites") or []),
                    "related": _uniq(item.get("related") or []),
                    "refs": refs,
                    "flow_ids": [row["node_id"]] if row["node_id"] else [],
                    "created_at": created_at,
                    "first_seen": created_at,
                    "last_seen": created_at,
                }
                aggregates[norm_name] = _pick_best(aggregates.get(norm_name), candidate)

        con.execute("DELETE FROM concept_refs")
        con.execute("DELETE FROM concepts WHERE project_id=?", (pid,))
        now = int(time.time())
        for concept_id, item in aggregates.items():
            refs = item["refs"]
            distinct_nodes = {ref["node_id"] for ref in refs if ref["node_id"]}
            con.execute(
                "INSERT INTO concepts VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    concept_id, pid, item["name"], concept_id,
                    json.dumps(item["aliases"], ensure_ascii=False), item["category"],
                    item["level"], item["one_liner"], item["why"],
                    item["how_in_project"], item["pitfall"],
                    json.dumps(item["prerequisites"], ensure_ascii=False),
                    json.dumps(item["related"], ensure_ascii=False), len(refs),
                    len(item["flow_ids"]), len(distinct_nodes),
                    item["first_seen"] or now, item["last_seen"] or now,
                ),
            )
            for ref in refs:
                con.execute(
                    "INSERT OR IGNORE INTO concept_refs VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        concept_id, ref["root_node_id"], ref["view_kind"], ref["depth"],
                        ref["node_id"], ref["node_name"], ref["file_path"],
                        ref["line"], ref["note"],
                    ),
                )
        con.execute(
            "INSERT OR REPLACE INTO build_meta(key,value) VALUES('concepts_built_at',?)",
            (str(now),),
        )
        con.execute(
            "INSERT OR REPLACE INTO build_meta(key,value) VALUES('concepts_src_max',?)",
            (str(src_max),),
        )
        con.execute(
            "INSERT OR REPLACE INTO build_meta(key,value) VALUES('concepts_count',?)",
            (str(len(aggregates)),),
        )
        con.commit()
        return {"concepts": len(aggregates), "annotations": len(annotations), "built_at": now}
    finally:
        con.close()


def _row_to_concept(row):
    item = dict(row)
    for key in ("aliases", "prerequisites", "related"):
        try:
            item[key] = json.loads(item[key] or "[]")
        except (TypeError, json.JSONDecodeError):
            item[key] = []
    return item


def is_built(pid: str):
    if not store.sidecar_path(pid).exists():
        return False
    con = store.open_sidecar(pid, read_only=True)
    try:
        row = con.execute(
            "SELECT value FROM build_meta WHERE key='concepts_built_at'"
        ).fetchone()
        return row is not None
    except Exception:
        return False
    finally:
        con.close()


def is_stale(pid: str):
    if not store.sidecar_path(pid).exists():
        return True
    con = store.open_sidecar(pid, read_only=True)
    try:
        latest = con.execute("SELECT MAX(created_at) FROM annotations WHERE project_id=?", (pid,)).fetchone()
        built = con.execute(
            "SELECT value FROM build_meta WHERE key='concepts_src_max'"
        ).fetchone()
        return not built or int(latest[0] or 0) > int(built[0] or 0)
    except Exception:
        return True
    finally:
        con.close()


def list_concepts(pid: str, q=None, category=None, level=None, sort="ref_count",
                  order="desc", limit=500, offset=0):
    if not is_built(pid) or is_stale(pid):
        rebuild(pid)
    sort_cols = {"name", "category", "level", "ref_count", "flow_count", "node_count", "first_seen", "last_seen"}
    sort = sort if sort in sort_cols else "ref_count"
    order = "ASC" if str(order).lower() == "asc" else "DESC"
    limit, offset = min(1000, max(1, int(limit))), max(0, int(offset))
    where, params = ["project_id=?"], [pid]
    if q:
        where.append("(name LIKE ? OR aliases LIKE ? OR one_liner LIKE ?)")
        params.extend([f"%{q}%"] * 3)
    if category:
        where.append("category=?")
        params.append(category)
    if level:
        where.append("level=?")
        params.append(level)
    con = store.open_sidecar(pid, read_only=True)
    try:
        clause = " AND ".join(where)
        total = con.execute(f"SELECT COUNT(*) FROM concepts WHERE {clause}", params).fetchone()[0]
        rows = con.execute(
            f"SELECT * FROM concepts WHERE {clause} ORDER BY {sort} {order},name LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()
        return {"total": total, "items": [_row_to_concept(row) for row in rows],
                "stats": stats(pid)}
    finally:
        con.close()


def concept_detail(pid: str, concept_id: str):
    if not is_built(pid) or is_stale(pid):
        rebuild(pid)
    con = store.open_sidecar(pid, read_only=True)
    try:
        row = con.execute(
            "SELECT * FROM concepts WHERE project_id=? AND id=?", (pid, concept_id)
        ).fetchone()
        if not row:
            return None
        result = _row_to_concept(row)
        result["refs"] = [dict(ref) for ref in con.execute(
            "SELECT * FROM concept_refs WHERE concept_id=? ORDER BY file_path,line LIMIT 500",
            (concept_id,),
        )]
        result["flows"] = _flow_labels(con, {ref["root_node_id"] for ref in result["refs"]})
        return result
    finally:
        con.close()


def _flow_labels(con, root_ids):
    labels = {}
    if not root_ids:
        return labels
    try:
        for row in con.execute("SELECT id,handler_node_id,path,method FROM routes"):
            label = f"{row['method']} {row['path']}"
            labels[row["id"]] = label
            if row["handler_node_id"]:
                labels[row["handler_node_id"]] = label
    except Exception:
        pass
    return {root_id: labels.get(root_id, root_id) for root_id in root_ids}


def related_graph(pid: str, limit=200):
    data = list_concepts(pid, limit=1000)
    nodes = data["items"][:max(1, min(1000, int(limit)))]
    ids = {item["id"] for item in nodes}
    edges, seen = [], set()
    for item in nodes:
        for target in item["prerequisites"]:
            target_id = normalize_name(target)
            key = (target_id, item["id"], "prerequisite")
            if target_id in ids and key not in seen:
                edges.append({"source": target_id, "target": item["id"], "kind": "prerequisite"})
                seen.add(key)
        for target in item["related"]:
            target_id = normalize_name(target)
            key = tuple(sorted((item["id"], target_id))) + ("related",)
            if target_id in ids and target_id != item["id"] and key not in seen:
                edges.append({"source": item["id"], "target": target_id, "kind": "related"})
                seen.add(key)
    categories = {}
    for item in nodes:
        category = item["category"] or "未分类"
        categories[category] = categories.get(category, 0) + 1
    return {"nodes": nodes, "edges": edges,
            "categories": [{"name": name, "count": count} for name, count in sorted(categories.items())],
            "stats": {"concepts": len(nodes), "refs": sum(item["ref_count"] for item in nodes),
                      "anchored_refs": _anchored_ref_count(pid, [item["id"] for item in nodes]),
                      "cross_flow": sum(1 for item in nodes if item["flow_count"] > 1),
                      "categories": [{"name": name, "count": count}
                                     for name, count in sorted(categories.items())],
                      "built_at": _build_timestamp(pid)}}


def _build_timestamp(pid):
    if not store.sidecar_path(pid).exists():
        return 0
    con = store.open_sidecar(pid, read_only=True)
    try:
        row = con.execute("SELECT value FROM build_meta WHERE key='concepts_built_at'").fetchone()
        return int(row[0]) if row else 0
    except Exception:
        return 0
    finally:
        con.close()


def stats(pid: str):
    if not store.sidecar_path(pid).exists():
        return {"concepts": 0, "refs": 0, "anchored_refs": 0, "categories": [], "built_at": 0}
    con = store.open_sidecar(pid, read_only=True)
    try:
        row = con.execute(
            "SELECT COUNT(*) concepts,COALESCE(SUM(ref_count),0) refs "
            "FROM concepts WHERE project_id=?", (pid,),
        ).fetchone()
        categories = [
            {"name": item["name"] or "未分类", "count": item["count"]}
            for item in con.execute(
                "SELECT category name,COUNT(*) count FROM concepts "
                "WHERE project_id=? GROUP BY category ORDER BY category", (pid,),
            )
        ]
        return {**dict(row), "anchored_refs": _anchored_ref_count(pid),
                "categories": categories,
                "built_at": _build_timestamp(pid)}
    except Exception:
        return {"concepts": 0, "refs": 0, "anchored_refs": 0, "categories": [], "built_at": 0}
    finally:
        con.close()


def _anchored_ref_count(pid, concept_ids=None):
    if not store.sidecar_path(pid).exists():
        return 0
    con = store.open_sidecar(pid, read_only=True)
    try:
        query = "SELECT COUNT(*) FROM concept_refs WHERE node_id != ''"
        params = ()
        if concept_ids is not None:
            if not concept_ids:
                return 0
            query += " AND concept_id IN (" + ",".join("?" * len(concept_ids)) + ")"
            params = tuple(concept_ids)
        return con.execute(query, params).fetchone()[0]
    except Exception:
        return 0
    finally:
        con.close()
