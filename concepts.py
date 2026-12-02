# -*- coding: utf-8 -*-
"""Aggregate cached graph annotations into project concepts."""
import json
import re
import sqlite3
import time

import graph
import inventory
import llm
import store

CONCEPT_COLUMNS = (
    "id", "project_id", "name", "norm_name", "aliases", "category", "level",
    "one_liner", "why", "how_in_project", "pitfall", "prerequisites", "related",
    "ref_count", "flow_count", "node_count", "first_seen", "last_seen",
)
STRUCTURAL_VERSION = "structural-v8"


def normalize_name(name: str):
    value = str(name or "").strip().lower()
    value = re.split(r"\s*/\s*", value, maxsplit=1)[0]
    value = re.sub(r"[（(].*?[）)]", "", value)
    return re.sub(r"[\s\W_]+", "", value, flags=re.UNICODE)


def _doc_first_line(docstring, name=""):
    for line in str(docstring or "").splitlines():
        text = re.sub(r"^[\s=\-*#/]+", "", line).strip()
        if not text or not re.search(r"[A-Za-z一-鿿]", text):
            continue
        if name and text.casefold().strip(":：") == str(name).casefold():
            continue  # docstring 只是类名/函数名，没有说明价值
        if len(text) < 12 and " " not in text and not re.search(r"[一-鿿]", text):
            continue
        return text
    return ""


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


def _structural_aggregates(pid):
    """没有 AI 知识注解时，用代码图谱事实生成结构版知识地图。

    每个概念尽量从真实代码事实生成：签名/docstring、调用者/被调用、
    所属模块角色、入口路由、风险提示和多个代码锚点。
    """
    project = store.get_project(pid)
    if not project or not store.has_codegraph(project["root"]):
        return {}
    overview = graph.overview(project["db"], max_nodes=160,
                              kinds=("route", "class", "interface"))
    base_nodes = overview.get("nodes") or []
    selected_ids = {node["id"] for node in base_nodes}
    if not selected_ids:
        return {}

    info, callers, callees, kin, children = {}, {}, {}, {}, {}
    out_adj = {}
    try:
        con = sqlite3.connect(f"file:{project['db']}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            columns = {row["name"] for row in con.execute("PRAGMA table_info(nodes)")}
            fields = ["id", "kind", "name", "file_path", "start_line", "end_line"]
            for optional in ("signature", "docstring", "qualified_name", "return_type"):
                if optional in columns:
                    fields.append(optional)
            def load_info(ids):
                values = list(ids)
                for offset in range(0, len(values), 400):
                    chunk = values[offset:offset + 400]
                    placeholders = ",".join("?" * len(chunk))
                    for row in con.execute(
                        f"SELECT {','.join(fields)} FROM nodes WHERE id IN ({placeholders})",
                        chunk,
                    ):
                        info[row["id"]] = dict(row)

            load_info(selected_ids)
            neighbors = set()
            for row in con.execute(
                "SELECT source,target,kind FROM edges WHERE kind IN "
                "('calls','extends','instantiates','references','contains')"
            ):
                source, target, kind = row["source"], row["target"], row["kind"]
                if kind in {"calls", "references", "instantiates"}:
                    out_adj.setdefault(source, []).append(target)
                if target in selected_ids and kind == "calls":
                    callers.setdefault(target, []).append(source)
                    neighbors.add(source)
                if source in selected_ids and kind == "calls":
                    callees.setdefault(source, []).append(target)
                    neighbors.add(target)
                if source in selected_ids and kind in {"extends", "instantiates", "references"}:
                    kin.setdefault(source, []).append(target)
                    neighbors.add(target)
                if source in selected_ids and kind == "contains":
                    children.setdefault(source, []).append(target)
                    neighbors.add(target)
            if neighbors:
                load_info(neighbors)
        finally:
            con.close()
    except Exception:
        info = {}

    route_labels, route_id_labels = {}, {}
    try:
        rcon = store.open_sidecar(pid, read_only=True)
        try:
            for row in rcon.execute(
                "SELECT id,handler_node_id,method,path FROM routes "
                "WHERE handler_node_id IS NOT NULL"
            ):
                label = f"{row['method']} {row['path']}"
                route_labels.setdefault(row["handler_node_id"], []).append(label)
                route_id_labels.setdefault(row["id"], []).append(label)
        finally:
            rcon.close()
    except Exception:
        pass

    # 从每条路由的处理函数出发，沿调用/引用边最多 3 跳，给被路由使用的类也标上所属流程。
    flow_nodes = {}
    for handler_id, labels in route_labels.items():
        visited, frontier = {handler_id}, [handler_id]
        for _ in range(3):
            nxt = []
            for current in frontier:
                for target in out_adj.get(current, []):
                    if target not in visited and len(visited) < 240:
                        visited.add(target)
                        nxt.append(target)
            frontier = nxt
            if not frontier:
                break
        for node_id in visited:
            flow_nodes.setdefault(node_id, set()).update(labels)

    category_map = {"class": "类", "interface": "接口", "route": "路由"}
    selected = {}
    aggregates = {}
    now = int(time.time())
    for node in base_nodes:
        node_id = node["id"]
        meta = info.get(node_id, node)
        display = str(meta.get("name") or node.get("name") or "").strip()
        norm = normalize_name(display)
        if not norm or norm in aggregates:
            continue
        kind = meta.get("kind") or node.get("kind") or ""
        file_path = meta.get("file_path") or node.get("file_path") or ""
        line = int(meta.get("start_line") or node.get("start_line") or 0)
        layer = file_path.replace("\\", "/").rsplit("/", 1)[0] if "/" in file_path else "(root)"
        role, _ = inventory.module_role(layer)
        category = role if role and role not in {"其他", "未分类", ""} else category_map.get(kind, "结构")

        caller_ids = list(dict.fromkeys(
            item for item in callers.get(node_id, []) if item in info
        ))
        callee_ids = list(dict.fromkeys(
            item for item in callees.get(node_id, []) if item in info
        ))
        kin_ids = list(dict.fromkeys(
            item for item in kin.get(node_id, []) if item in info
        ))
        child_ids = list(dict.fromkeys(
            item for item in children.get(node_id, []) if item in info
        ))
        caller_names = [str(info[item].get("name") or "") for item in caller_ids[:6]]
        callee_names = [str(info[item].get("name") or "") for item in callee_ids[:6]]
        labels = list(dict.fromkeys(
            route_id_labels.get(node_id, [])
            + route_labels.get(node_id, [])
            + sorted(flow_nodes.get(node_id, set()))
        ))
        signature = str(meta.get("signature") or "").strip()
        docstring = str(meta.get("docstring") or "").strip()
        doc_line = _doc_first_line(docstring, display)
        location = f"{file_path}:{line}"

        child_names = [str(info[item].get("name") or "") for item in child_ids[:6]]
        if doc_line and len(doc_line) >= 6:
            one_liner = doc_line[:180]
        elif kind in {"class", "interface"} and child_ids:
            one_liner = (f"{display} 是{category}中的{kind}，位于 {location}，"
                         f"包含 {len(child_ids)} 个成员。")
        else:
            one_liner = (f"{display} 是{category}中的{kind or '符号'}，位于 {location}，"
                         f"被 {len(caller_ids)} 处调用。")
        is_entry = kind == "route" or node_id in route_labels
        if labels:
            if is_entry:
                why = f"它是对外入口（{'、'.join(labels[:3])}），接口行为变更会直接影响调用方。"
            else:
                why = f"它被这些路由链路使用（{'、'.join(labels[:3])}），改动会影响对应接口的行为。"
        elif len(caller_ids) >= 20:
            why = f"它是高扇入节点（{len(caller_ids)} 个直接调用点），是模块内被反复复用的关键点。"
        elif len(callee_ids) >= 10:
            why = f"它汇合了 {len(callee_ids)} 个下游调用，理解它有助于看清这条链路的整体行为。"
        else:
            why = f"它属于{category}，是理解该模块职责的一条最小切入点。"
        how_parts = [f"定义于 {location}"]
        if signature:
            how_parts.append(f"签名 {signature[:160]}")
        if caller_names:
            how_parts.append("向上被 " + "、".join(caller_names[:5]) + " 调用")
        if kind in {"class", "interface"} and child_names:
            how_parts.append("包含成员 " + "、".join(child_names[:6]))
        elif callee_names:
            how_parts.append("向下调用 " + "、".join(callee_names[:5]))
        if labels:
            how_parts.append(("作为路由处理函数 " if is_entry else "被路由链路使用 ")
                             + "、".join(labels[:3]))
        how = "；".join(how_parts) + "。"

        reasons = []
        if len(caller_ids) >= 20:
            reasons.append(f"高扇入（{len(caller_ids)} 个调用点），修改前先看影响分析")
        if len(callee_ids) >= 15:
            reasons.append(f"高扇出（{len(callee_ids)} 个下游），注意异常与事务传播")
        if labels:
            reasons.append("对外入口，变更需同步参数校验、鉴权与接口文档" if is_entry
                           else "被路由链路使用，变更需回归相关接口")
        if kind in {"class", "interface"} and kin_ids:
            reasons.append("存在继承/实现/引用关系，改动需同步子类或依赖方")
        if any(token in file_path.lower() for token in ("model", "schema", "entity")):
            reasons.append("数据结构变更需考虑兼容与迁移")
        if not reasons and str(display).lower() in {
            "get", "set", "update", "delete", "create", "list", "run", "handle", "process",
        }:
            reasons.append("名称较泛，可能被多处复用，修改前确认所有调用点")
        if not reasons:
            if kind == "class":
                reasons.append("类内部状态/成员较多，修改构造参数与成员初始化时要同步所有实例化点")
            elif kind == "interface":
                reasons.append("接口/类型约束变更会影响实现方与调用方，先搜索所有实现")
            else:
                reasons.append("静态结构视图无法覆盖运行时语义，修改前结合源码与调用点确认")
        pitfall = "；".join(reasons[:3])

        weight = len(caller_ids) + len(callee_ids) + len(labels) * 3
        level = "入门" if weight <= 2 else ("进阶" if weight <= 15 else "深入")

        refs = [{
            "root_node_id": node_id, "view_kind": "structure", "depth": 0,
            "node_id": node_id, "node_name": display,
            "file_path": file_path, "line": line, "note": "定义",
        }]

        def add_ref(neighbor, note):
            item = info.get(neighbor)
            if not item:
                return
            refs.append({
                "root_node_id": node_id, "view_kind": "structure", "depth": 0,
                "node_id": neighbor, "node_name": str(item.get("name") or ""),
                "file_path": item.get("file_path") or "",
                "line": int(item.get("start_line") or 0), "note": note,
            })

        for neighbor in child_ids[:4]:
            add_ref(neighbor, "成员")
        for neighbor in kin_ids[:4]:
            add_ref(neighbor, "继承/依赖")
        for neighbor in caller_ids[:4]:
            add_ref(neighbor, "调用者")
        if kind not in {"class", "interface"}:
            for neighbor in callee_ids[:3]:
                add_ref(neighbor, "调用目标")

        selected[node_id] = display
        aggregates[norm] = {
            "name": display, "norm_name": norm, "aliases": [],
            "category": category, "level": level,
            "one_liner": one_liner, "why": why, "how_in_project": how,
            "pitfall": pitfall,
            "prerequisites": [], "related": [],
            "refs": refs, "flow_ids": labels, "created_at": 0,
            "first_seen": now, "last_seen": now,
            "_node_id": node_id,
            "_callers": caller_ids, "_callees": callee_ids, "_kin": kin_ids,
        }

    # 第二遍：把跨概念的调用/继承/引用关系映射成学习关系。
    for item in aggregates.values():
        related, prerequisites = [], []
        for neighbor in item.pop("_callers", []) + item.pop("_callees", []):
            name = selected.get(neighbor)
            if name and name != item["name"] and name not in related:
                related.append(name)
        for neighbor in item.pop("_kin", []):
            name = selected.get(neighbor)
            if not name or name == item["name"]:
                continue
            if name not in related:
                related.append(name)
            if name not in prerequisites:
                prerequisites.append(name)
        item.pop("_node_id", None)
        item["related"] = related[:20]
        item["prerequisites"] = prerequisites[:10]
    return aggregates


def rebuild(pid: str, on_progress=None):
    con = store.open_sidecar(pid)
    try:
        _ensure_tables(con)
        annotations = _iter_annotations(con, pid)
        aggregates = {}
        src_max = 0
        graph_context = {"nodes": llm._load_knowledge_nodes(pid)} if annotations else {"nodes": []}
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

        # 没有知识注解时回退到代码结构图，知识地图不再是空白页。
        mode = "annotations"
        if not aggregates:
            aggregates = _structural_aggregates(pid)
            mode = STRUCTURAL_VERSION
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
        con.execute(
            "INSERT OR REPLACE INTO build_meta(key,value) VALUES('concepts_mode',?)",
            (mode,),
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


def _build_mode(pid: str) -> str:
    if not store.sidecar_path(pid).exists():
        return ""
    con = store.open_sidecar(pid, read_only=True)
    try:
        row = con.execute(
            "SELECT value FROM build_meta WHERE key='concepts_mode'"
        ).fetchone()
        return str(row[0] or "") if row else ""
    except Exception:
        return ""
    finally:
        con.close()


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
        mode = con.execute(
            "SELECT value FROM build_meta WHERE key='concepts_mode'"
        ).fetchone()
        count = con.execute(
            "SELECT value FROM build_meta WHERE key='concepts_count'"
        ).fetchone()
        if mode is None and int((count[0] if count else 0) or 0) == 0:
            return True  # 旧版本的空构建：升级后重新生成结构版
        current_mode = str(mode[0] or "") if mode else ""
        if current_mode.startswith("structural") and current_mode != STRUCTURAL_VERSION:
            return True  # 结构版口径升级：重新生成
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
        structural = _build_mode(pid).startswith("structural")
        items = []
        for row in rows:
            item = _row_to_concept(row)
            item["structural"] = structural
            items.append(item)
        return {"total": total, "items": items, "stats": stats(pid)}
    finally:
        con.close()


def _route_labels_for_node(pid, node_id, depth=3):
    """从节点反向沿调用/引用边找所属路由，最多 depth 跳。"""
    if not node_id:
        return []
    project = store.get_project(pid)
    if not project or not store.has_codegraph(project["root"]):
        return []
    handler_labels, route_id_labels = {}, {}
    try:
        rcon = store.open_sidecar(pid, read_only=True)
        try:
            for row in rcon.execute(
                "SELECT id,handler_node_id,method,path FROM routes "
                "WHERE handler_node_id IS NOT NULL"
            ):
                label = f"{row['method']} {row['path']}"
                handler_labels.setdefault(row["handler_node_id"], set()).add(label)
                route_id_labels.setdefault(row["id"], set()).add(label)
        finally:
            rcon.close()
    except Exception:
        return []
    labels = set(route_id_labels.get(node_id, set()))
    labels.update(handler_labels.get(node_id, set()))
    frontier, visited = {node_id}, {node_id}
    try:
        con = sqlite3.connect(f"file:{project['db']}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            for _ in range(max(1, int(depth))):
                if not frontier or len(visited) > 300:
                    break
                ph = ",".join("?" * len(frontier))
                rows = con.execute(
                    f"SELECT source FROM edges WHERE target IN ({ph}) "
                    f"AND kind IN ('calls','references','instantiates')",
                    list(frontier),
                ).fetchall()
                nxt = {row["source"] for row in rows} - visited
                visited.update(nxt)
                frontier = nxt
                for current in nxt:
                    labels.update(handler_labels.get(current, set()))
        finally:
            con.close()
    except Exception:
        pass
    return sorted(labels)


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
        root_ids = {ref["root_node_id"] for ref in result["refs"] if ref.get("root_node_id")}
        labels = _flow_labels(con, root_ids)
        flow_total = 0
        for root_id in list(root_ids)[:8]:
            found = _route_labels_for_node(pid, root_id)
            if found:
                labels[root_id] = " / ".join(found[:5])
                flow_total = max(flow_total, len(found))
        result["structural"] = _build_mode(pid).startswith("structural")
        result["flows"] = labels
        dynamic_flows = len({value for key, value in labels.items()
                             if value and value != key})
        result["flow_count"] = flow_total or dynamic_flows or int(result.get("flow_count") or 0)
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
