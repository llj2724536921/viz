# -*- coding: utf-8 -*-
"""中文/英文检索：侧车 SQLite LIKE 索引 + 评分排序。

中文关键词无法用 SQLite FTS5(unicode61 不切分 CJK)，因此索引时把
符号名 + 限定名 + docstring + 源文件注释 拼成一块可检索文本，
查询用 LIKE '%词%'（已实测 %住院% 可命中），再按命中位置评分排序。
"""
import re
import sqlite3
import time
from pathlib import Path

import inventory
import store

RE_CJK = re.compile(r"[一-鿿]")
RE_COMMENT_PY = re.compile(r"^\s*#(?P<text>.*)$")
RE_COMMENT_TS = re.compile(r"^\s*(?://(?P<line>.*)|/\*(?P<block>.*?)\*/\s*$|\*(?P<cont>.*))$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS symbols(
  id TEXT PRIMARY KEY,
  kind TEXT, name TEXT, qualified TEXT,
  file_path TEXT, language TEXT,
  start_line INTEGER, end_line INTEGER,
  docstring TEXT, signature TEXT
);
CREATE TABLE IF NOT EXISTS search_blob(
  symbol_id TEXT PRIMARY KEY, blob TEXT
);
CREATE TABLE IF NOT EXISTS comments(
  symbol_id TEXT, line INTEGER, text TEXT
);
CREATE TABLE IF NOT EXISTS summaries(
  node_id TEXT PRIMARY KEY, summary TEXT, created_at INTEGER
);
CREATE TABLE IF NOT EXISTS build_meta(
  key TEXT PRIMARY KEY, value TEXT
);
CREATE INDEX IF NOT EXISTS idx_symbols_file ON symbols(file_path, start_line);
CREATE INDEX IF NOT EXISTS idx_comments_symbol ON comments(symbol_id);
"""

KIND_WEIGHT = {
    "route": 4.0, "class": 3.0, "interface": 3.0,
    "function": 3.0, "method": 3.0,
    "constant": 2.0, "variable": 1.5, "property": 1.5, "type_alias": 1.5,
    "import": 0.1, "file": 0.2,
}


# ---------------------------------------------------------------- index build

def _iter_python_comments(lines):
    """产出 (行号, 注释文本)，0 基行号。"""
    for i, line in enumerate(lines):
        m = RE_COMMENT_PY.match(line)
        if m:
            txt = m.group("text").strip()
            if txt:
                yield i, txt


RE_TRIPLE = re.compile(r'("""|\'\'\')')

def _iter_python_docstrings(lines):
    """产出 (行号, 文本行) —— Python 三引号字符串(docstring/长字符串)内的行。

    按行归属映射到最内层符号后，函数/类的 docstring 即成为其检索文本。
    """
    i = 0
    while i < len(lines):
        line = lines[i]
        s = line.lstrip()
        if s.startswith("#"):          # 注释里的三引号不算
            i += 1
            continue
        m = RE_TRIPLE.search(line)
        if not m:
            i += 1
            continue
        q = m.group(1)
        after = line[m.end():]
        if q in after:                 # 单行 """xxx"""
            txt = after.split(q, 1)[0].strip()
            if txt and RE_CJK.search(txt):
                yield i, txt
            i += 1
            continue
        txt0 = after.strip().strip("\"'")
        if txt0 and RE_CJK.search(txt0):
            yield i, txt0
        i += 1
        while i < len(lines):          # 多行块
            l2 = lines[i]
            if q in l2:
                part = l2.split(q, 1)[0].strip()
                if part and RE_CJK.search(part):
                    yield i, part
                i += 1
                break
            if RE_CJK.search(l2):
                yield i, l2.strip()
            i += 1


def _iter_ts_comments(lines):
    in_block = False
    for i, line in enumerate(lines):
        s = line.strip()
        if in_block:
            if "*/" in s:
                in_block = False
                s = s.split("*/", 1)[1]
            else:
                txt = s.lstrip("*").strip()
                if txt:
                    yield i, txt
                continue
        while s:
            # 顺序处理块注释与行注释
            ib = s.find("/*")
            il = s.find("//")
            if ib == -1 and il == -1:
                break
            if il != -1 and (ib == -1 or il < ib):
                txt = s[il + 2:].strip()
                if txt:
                    yield i, txt
                break
            # 块注释开始
            before = s[:ib].strip()
            if before and before.endswith("*"):
                txt = before.lstrip("*").strip()
                if txt:
                    yield i, txt
            s = s[ib + 2:]
            if "*/" in s:
                txt = s.split("*/", 1)[0].strip().lstrip("*").strip()
                if txt:
                    yield i, txt
                s = s.split("*/", 1)[1]
            else:
                in_block = True
                txt = s.strip().lstrip("*").strip()
                if txt:
                    yield i, txt
                break


def _source_lines(root, file_path):
    fp = Path(file_path)
    p = fp if fp.is_absolute() else root / fp
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return text.splitlines()


def build_index(root: str, db_path: str, pid: str, on_progress=None):
    """从 codegraph.db 读符号 + 扫描源文件中文注释，重建侧车索引。"""
    def log(msg):
        if on_progress:
            on_progress(msg)

    db_mtime = None
    try:
        db_mtime = str(int(Path(db_path).stat().st_mtime))
    except OSError:
        pass

    root_p = store.Path(root)

    # 1) 读全部符号
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        symbols = con.execute(
            "SELECT id, kind, name, qualified_name, file_path, language,"
            "       start_line, end_line, docstring, signature FROM nodes"
        ).fetchall()
        edge_count = con.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
    finally:
        con.close()
    node_count = len(symbols)
    log(f"读取 {node_count} 个节点")

    # 2) 按文件分组
    by_file = {}
    for r in symbols:
        by_file.setdefault(r["file_path"], []).append(r)

    # 3) 扫描文件注释 -> 挂到最内层符号
    comments = []  # (symbol_id, line, text)
    total_files = len(by_file)
    for fi, (fpath, syms) in enumerate(by_file.items()):
        if fi % 50 == 0:
            log(f"扫描注释 {fi}/{total_files}")
        lang = syms[0]["language"] or ""
        lines = _source_lines(root_p, fpath)
        if not lines:
            continue
        # 最内层符号优先占行：span 越小越深（file 节点 span 最大，最后才捡剩余行）
        syms_sorted = sorted(syms, key=lambda s: (s["end_line"] - s["start_line"], s["start_line"]))
        line_map = {}  # 行号 -> 最内层符号
        for s in syms_sorted:
            for ln in range(s["start_line"] - 1, min(s["end_line"], len(lines))):
                line_map.setdefault(ln, s)
        if lang in ("python",):
            it = _iter_python_comments(lines)
        else:
            it = _iter_ts_comments(lines)
        for i, txt in it:
            if not RE_CJK.search(txt):
                continue
            s = line_map.get(i)
            if s:
                comments.append((s["id"], i + 1, txt))
        # Python 三引号 docstring/长字符串文本同样纳入检索
        if lang == "python":
            for i, txt in _iter_python_docstrings(lines):
                s = line_map.get(i)
                if s:
                    comments.append((s["id"], i + 1, f"docstring: {txt}"))

    log(f"提取中文注释 {len(comments)} 条")

    # 4) 写入侧车
    sc = store.open_sidecar(pid)
    try:
        sc.executescript(SCHEMA)
        summary_by_id = {
            str(row[0]): row[1] or "" for row in
            sc.execute("SELECT node_id, summary FROM summaries")
        }
        sc.execute("BEGIN")
        for t in ("symbols", "search_blob", "comments"):
            sc.execute(f"DELETE FROM {t}")
        sc.executemany(
            "INSERT OR REPLACE INTO symbols(id,kind,name,qualified,file_path,language,"
            " start_line,end_line,docstring,signature) VALUES(?,?,?,?,?,?,?,?,?,?)",
            [(r["id"], r["kind"], r["name"], r["qualified_name"], r["file_path"],
              r["language"], r["start_line"], r["end_line"], r["docstring"], r["signature"])
             for r in symbols],
        )
        # 汇总每个符号的注释文本
        per_sym = {}
        for sid, ln, txt in comments:
            per_sym.setdefault(sid, []).append(f"L{ln}:{txt}")
        blob_rows = []
        for r in symbols:
            texts = per_sym.get(r["id"], [])
            blob = "\n".join(filter(None, [
                r["qualified_name"], r["name"], r["docstring"] or "",
                r["file_path"], summary_by_id.get(str(r["id"]), ""),
                " ".join(texts),
            ]))
            blob_rows.append((r["id"], blob))
        sc.executemany("INSERT OR REPLACE INTO search_blob(symbol_id, blob) VALUES(?,?)", blob_rows)
        sc.executemany(
            "INSERT OR IGNORE INTO comments(symbol_id, line, text) VALUES(?,?,?)",
            [(sid, ln, txt) for sid, ln, txt in comments],
        )
        sc.execute(
            "INSERT OR REPLACE INTO build_meta(key,value) VALUES(?,?)",
            ("built_at", str(time.time())),
        )
        sc.execute(
            "INSERT OR REPLACE INTO build_meta(key,value) VALUES(?,?)",
            ("db_mtime", db_mtime or ""),
        )
        sc.execute(
            "INSERT OR REPLACE INTO build_meta(key,value) VALUES(?,?)",
            ("node_count", str(node_count)),
        )
        sc.execute(
            "INSERT OR REPLACE INTO build_meta(key,value) VALUES(?,?)",
            ("edge_count", str(edge_count)),
        )
        sc.execute(
            "INSERT OR REPLACE INTO build_meta(key,value) VALUES(?,?)",
            ("root", root),
        )
        sc.execute(
            "INSERT OR REPLACE INTO build_meta(key,value) VALUES(?,?)",
            ("db", str(db_path)),
        )
        sc.execute("COMMIT")
    finally:
        sc.close()
    log("索引完成")


# ---------------------------------------------------------------- query

def _score(term, row):
    """返回 (score, field, text_snip)。权重与手册 §4.2 一致。"""
    name = row["name"] or ""
    qualified = row["qualified"] or ""
    doc = row["docstring"] or ""
    fpath = row["file_path"] or ""
    cmt = row["comments"] or ""
    summary = row.get("summary") or ""
    blob = row.get("blob") or ""
    best = None
    if qualified == term:
        best = (8.0, "qualified")
    elif name == term:
        best = (7.0, "name")
    elif name and term in name:
        best = (5.0, "name")
    elif term in qualified:
        best = (4.0, "qualified")
    elif summary and term in summary:
        best = (3.4, "summary")
    elif doc and term in doc:
        best = (3.0, "docstring")
    elif cmt and term in cmt:
        best = (2.0, "comment")
    elif blob and term in blob:
        best = (1.5, "blob")
    elif term in fpath:
        best = (1.0, "file")
    if not best:
        return None
    score, field = best
    snip = {"name": name, "qualified": qualified, "docstring": doc,
            "comment": cmt, "summary": summary, "blob": blob,
            "file": fpath}.get(field, "")
    return score, field, snip


def _search_rows(con):
    tables = {row[0] for row in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    )}
    extra, joins = [], []
    if "summaries" in tables:
        extra.append("COALESCE(sm.summary,'') AS summary")
        joins.append("LEFT JOIN summaries sm ON sm.node_id=s.id")
    else:
        extra.append("'' AS summary")
    if "search_blob" in tables:
        extra.append("COALESCE(b.blob,'') AS blob")
        joins.append("LEFT JOIN search_blob b ON b.symbol_id=s.id")
    else:
        extra.append("'' AS blob")
    return con.execute(
        "SELECT s.*, "
        " COALESCE((SELECT group_concat(text, ' | ') FROM comments c WHERE c.symbol_id=s.id),'') AS comments, "
        + ", ".join(extra) + " FROM symbols s " + " ".join(joins)
    ).fetchall()


def search(pid: str, query: str, limit: int = 50, node_ids=None):
    terms = [t for t in re.split(r"\s+", query.strip()) if t]
    if not terms:
        return []
    if not store.sidecar_path(pid).exists():
        return []
    con = store.open_sidecar(pid, read_only=True)
    try:
        rows = _search_rows(con)
    finally:
        con.close()
    results = []
    for r in rows:
        r = dict(r)
        if node_ids is not None and r["id"] not in node_ids:
            continue
        if inventory.is_noise_path(r["file_path"]):
            continue
        total = 0.0
        matched = []
        ok = True
        for term in terms:
            sc = _score(term, r)
            if sc is None:
                ok = False
                break
            s, field, snip = sc
            total += s
            matched.append({"term": term, "field": field, "snip": snip[:120]})
        if not ok:
            continue
        kind = r["kind"] or ""
        total *= KIND_WEIGHT.get(kind, 1.0)
        results.append({
            "id": r["id"],
            "kind": kind,
            "name": r["name"],
            "qualified": r["qualified"],
            "file_path": r["file_path"],
            "language": r["language"],
            "start_line": r["start_line"],
            "end_line": r["end_line"],
            "docstring": (r["docstring"] or "")[:240],
            "signature": (r["signature"] or "")[:240],
            "score": round(total, 2),
            "matched": matched,
        })
    results.sort(key=lambda x: -x["score"])
    return results[:limit]


def search_in_graph(pid: str, query: str, scope="project", limit=40,
                    include_ids=None, roots=None, depth=3):
    """图内检索：项目/当前图/关联子图范围 + 路由归属。"""
    import flow
    import graph

    project = store.get_project(pid)
    if not project:
        raise ValueError("项目不存在")
    scope = {"all": "project", "graph": "current", "visible": "current"}.get(
        scope, scope
    )
    if scope not in {"project", "current", "related"}:
        raise ValueError("scope 必须是 project/all、current/graph/visible 或 related")
    try:
        limit = min(200, max(1, int(limit)))
        depth = min(6, max(0, int(depth)))
    except (TypeError, ValueError):
        raise ValueError("limit/depth 必须是整数")
    include_ids = set(str(item) for item in (include_ids or []) if item)
    roots = [str(item) for item in (roots or []) if item]
    if scope == "current" and not include_ids and not roots:
        raise ValueError("scope=current 时必须提供 ids 或 roots")
    if scope == "related" and not roots:
        raise ValueError("scope=related 时必须提供 roots")

    current_ids = set(include_ids)
    if roots:
        neighborhood = graph.subgraph(
            project["db"], roots, depth=depth, max_nodes=5000,
        )
        current_ids.update(node["id"] for node in neighborhood.get("nodes", []))
    has_context = bool(include_ids or roots)
    filter_ids = current_ids if has_context else None
    matches = search(pid, query, limit=limit, node_ids=filter_ids) if query else []
    route_matches = flow.routes_for_nodes(
        pid, project, [item["id"] for item in matches],
    )
    results = []
    for item in matches:
        matched = item.get("matched") or []
        hit = matched[0] if matched else {}
        result = {
            "id": item["id"], "name": item["name"], "kind": item["kind"],
            "file_path": item["file_path"], "start_line": item["start_line"],
            "snippet": hit.get("snip") or item.get("docstring") or "",
            "hit_field": hit.get("field") or "",
            "hit_label": hit.get("term") or query,
        }
        if has_context:
            result["in_current"] = item["id"] in current_ids
        route_info = route_matches.get(item["id"], {})
        route = route_info.get("route")
        if route:
            result.update({
                "route_id": route.get("id"),
                "route_method": route.get("method"),
                "route_path": route.get("path"),
            })
        results.append(result)
    return {"query": query, "scope": scope, "count": len(results), "results": results}


def covered(pid: str, limit: int = 200):
    """已生成 AI 解读的节点，按 kind 优先级排序（供快速浏览）。"""
    if not store.sidecar_path(pid).exists():
        return []
    con = store.open_sidecar(pid, read_only=True)
    try:
        tables = {row[0] for row in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        if "summaries" not in tables:
            return []
        limit = max(1, min(1000, int(limit)))
        rows = con.execute(
            "SELECT s.id,s.kind,s.name,s.qualified,s.file_path,s.start_line,s.end_line,"
            "sm.summary FROM symbols s JOIN summaries sm ON sm.node_id=s.id "
            "ORDER BY CASE s.kind WHEN 'route' THEN 0 WHEN 'class' THEN 1 "
            "WHEN 'interface' THEN 2 WHEN 'function' THEN 3 WHEN 'method' THEN 4 "
            "WHEN 'type_alias' THEN 5 ELSE 6 END, s.name LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        con.close()