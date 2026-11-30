# -*- coding: utf-8 -*-
"""N 跳子图提取 + 架构概览。复用旧 viz.py 的 BFS 思路。"""
import sqlite3

import inventory

NOISE_EDGES = {"contains", "imports"}
# 概览视图保留的边种类
KEEP_EDGES = {"calls", "references", "extends", "instantiates", "decorates"}

MIN_NODE_FIELDS = ("id", "kind", "name", "file_path", "start_line", "end_line", "language")

OVERVIEW_KINDS = ("route", "class", "interface")
KIND_WEIGHT = {
    "route": 4.0, "class": 3.0, "interface": 3.0, "struct": 2.5,
    "function": 2.0, "method": 2.0, "type_alias": 1.5,
}


def _connect(db_path):
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def _nodes_dict(con, ids):
    ids = list(ids)
    if not ids:
        return {}
    out = {}
    placeholders = ",".join("?" * len(ids))
    for r in con.execute(
        f"SELECT id, kind, name, file_path, start_line, end_line, language "
        f"FROM nodes WHERE id IN ({placeholders})", ids
    ):
        out[r["id"]] = dict(r)
    return out


def _edges_around(con, nids):
    """与这些节点相连、且非噪声的边。"""
    if not nids:
        return []
    ph = ",".join("?" * len(nids))
    rows = con.execute(
        f"SELECT id, source, target, kind FROM edges "
        f"WHERE (source IN ({ph}) OR target IN ({ph})) AND kind NOT IN ('contains','imports')",
        nids + nids,
    ).fetchall()
    return [dict(r) for r in rows]


def subgraph(db_path: str, seeds, depth: int = 1, max_nodes: int = 300):
    """seeds: 起始节点 id 列表。返回 {nodes, edges, truncated, stats}。"""
    con = _connect(db_path)
    try:
        include = set(s for s in seeds if s)
        frontier = set(include)
        truncated = False
        for _ in range(max(0, int(depth))):
            if not frontier:
                break
            edges = _edges_around(con, list(frontier))
            nxt = set()
            for e in edges:
                for end in (e["source"], e["target"]):
                    if end not in include:
                        nxt.add(end)
            if len(include) + len(nxt) > max_nodes:
                truncated = True
                # 按重要度截断：优先保留引用/调用多的节点
                degree = {}
                for e in edges:
                    for end in (e["source"], e["target"]):
                        degree[end] = degree.get(end, 0) + 1
                keep = sorted(nxt, key=lambda x: -degree.get(x, 0))[: max_nodes - len(include)]
                include |= set(keep)
                break
            include |= nxt
            frontier = nxt
        # 收敛：最后再拉一轮邻居中已被 include 的节点的边
        edges = _edges_around(con, list(include))
        nodes = _nodes_dict(con, include)
        edge_out = [e for e in edges if e["source"] in include and e["target"] in include]
        # 节点补充统计（度）供前端着色大小
        for e in edge_out:
            if e["source"] in nodes:
                nodes[e["source"]]["degree"] = nodes[e["source"]].get("degree", 0) + 1
            if e["target"] in nodes:
                nodes[e["target"]]["degree"] = nodes[e["target"]].get("degree", 0) + 1
        return {
            "nodes": list(nodes.values()),
            "edges": edge_out,
            "truncated": truncated,
            "stats": {"nodes": len(nodes), "edges": len(edge_out)},
        }
    finally:
        con.close()


def _degree_map(con):
    """只统计 KEEP_EDGES，且两端都不是噪声节点的度。"""
    rows = con.execute("SELECT id, file_path, name FROM nodes").fetchall()
    noise = set()
    for row in rows:
        file_path = row["file_path"] or ""
        if inventory.is_noise_path(file_path) or inventory.is_noise_symbol(row["name"], file_path):
            noise.add(row["id"])
    degree = {}
    placeholders = ",".join("?" * len(KEEP_EDGES))
    for edge in con.execute(
        f"SELECT source, target FROM edges WHERE kind IN ({placeholders})",
        tuple(KEEP_EDGES),
    ):
        if edge["source"] in noise or edge["target"] in noise:
            continue
        degree[edge["source"]] = degree.get(edge["source"], 0) + 1
        degree[edge["target"]] = degree.get(edge["target"], 0) + 1
    return degree, noise


def _pick_balanced(cands_by_kind, degree, max_nodes, kinds=None):
    """按类型配额 + 归一化度数 × 类型权重选点，不足再全局补足。"""
    active = [kind for kind in (kinds or cands_by_kind)
              if cands_by_kind.get(kind)]
    if not active:
        return []
    quota = max(10, max_nodes // len(active))
    chosen, leftovers = [], []
    for kind in active:
        ranked = cands_by_kind[kind]
        peak = max((degree.get(item["id"], 0) for item in ranked), default=0) or 1
        ranked = sorted(
            ranked,
            key=lambda item: (
                -(degree.get(item["id"], 0) / peak) * KIND_WEIGHT.get(kind, 1.0),
                item.get("name") or "",
                item.get("id") or "",
            ),
        )
        chosen.extend(ranked[:quota])
        leftovers.extend(ranked[quota:])
    if len(chosen) < max_nodes and leftovers:
        leftovers.sort(key=lambda item: (-degree.get(item["id"], 0),
                                         item.get("name") or "", item.get("id") or ""))
        chosen.extend(leftovers[:max_nodes - len(chosen)])
    return chosen[:max_nodes]


def overview(db_path: str, max_nodes: int = 250, kinds=None, q=None):
    """架构概览：按类型均衡选点，并排除噪声节点。"""
    max_nodes = max(0, int(max_nodes))
    wanted = [kind for kind in (kinds or OVERVIEW_KINDS) if kind]
    con = _connect(db_path)
    try:
        placeholders = ",".join("?" * len(wanted))
        rows = con.execute(
            "SELECT id, kind, name, file_path, start_line, end_line, language "
            f"FROM nodes WHERE kind IN ({placeholders})",
            tuple(wanted),
        ).fetchall()
        query = (q or "").strip().casefold()
        cands_by_kind = {}
        for row in rows:
            item = dict(row)
            file_path = item.get("file_path") or ""
            if inventory.is_noise_path(file_path):
                continue
            if inventory.is_noise_symbol(item.get("name"), file_path):
                continue
            if query:
                haystack = " ".join(str(item.get(key) or "") for key in
                                    ("name", "file_path", "language")).casefold()
                if query not in haystack:
                    continue
            cands_by_kind.setdefault(item["kind"], []).append(item)
        if not cands_by_kind:
            return {"nodes": [], "edges": [], "truncated": False,
                    "stats": {"nodes": 0, "edges": 0, "truncated": False}}
        degree, noise = _degree_map(con)
        chosen = _pick_balanced(cands_by_kind, degree, max_nodes, wanted)
        chosen_ids = {item["id"] for item in chosen}
        placeholders = ",".join("?" * len(KEEP_EDGES))
        edges = []
        seen = set()
        for edge in con.execute(
            f"SELECT id, source, target, kind FROM edges WHERE kind IN ({placeholders})",
            tuple(KEEP_EDGES),
        ):
            if edge["source"] in chosen_ids and edge["target"] in chosen_ids:
                key = (edge["source"], edge["target"], edge["kind"])
                if key in seen:
                    continue
                seen.add(key)
                edges.append(dict(edge))
        truncated = any(len(items) > max_nodes for items in cands_by_kind.values())
        return {
            "nodes": chosen,
            "edges": edges,
            "truncated": truncated,
            "stats": {"nodes": len(chosen), "edges": len(edges), "truncated": truncated},
        }
    finally:
        con.close()