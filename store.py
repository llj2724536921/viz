# -*- coding: utf-8 -*-
"""项目注册表：管理已接入可视化中心的项目列表与侧车索引文件。"""
import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path

VIZ_DIR = Path(__file__).resolve().parent
DATA_DIR = VIZ_DIR / "data"
REGISTRY_PATH = DATA_DIR / "projects.json"

_reg_lock = threading.Lock()


# ---------------------------------------------------------------- registry

def _default_registry():
    return {"version": 1, "projects": []}


def load_registry() -> dict:
    with _reg_lock:
        if not REGISTRY_PATH.exists():
            reg = _default_registry()
            save_registry(reg)
            return reg
        try:
            return json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            reg = _default_registry()
            save_registry(reg)
            return reg


def save_registry(reg: dict):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = REGISTRY_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(reg, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(REGISTRY_PATH)


def _slug(name: str) -> str:
    s = re.sub(r"[^A-Za-z0-9_.-]+", "-", name).strip("-.")
    return s or "project"


def _unique_id(root: str) -> str:
    base = _slug(Path(root).name)
    reg = load_registry()
    ids = {p["id"] for p in reg["projects"]}
    if base not in ids:
        return base
    h = re.sub(r"[^0-9a-f]", "", os.path.abspath(root).lower())
    return f"{base}-{h[:8]}" if f"{base}-{h[:8]}" not in ids else f"{base}-{h[:12]}"


def all_projects() -> list:
    return load_registry().get("projects", [])


def get_project(pid: str):
    for p in all_projects():
        if p["id"] == pid:
            return p
    return None


def update_project(pid: str, **fields):
    reg = load_registry()
    for p in reg["projects"]:
        if p["id"] == pid:
            p.update(fields)
            save_registry(reg)
            return p
    return None


def add_project(root: str) -> dict:
    """注册项目条目（幂等：同根目录已存在则直接返回）。"""
    root = str(Path(root).expanduser().resolve())
    reg = load_registry()
    for p in reg["projects"]:
        if p["root"] == root or Path(p["root"]) == Path(root):
            return p
    pid = _unique_id(root)
    entry = {
        "id": pid,
        "name": Path(root).name,
        "root": root,
        "db": str(Path(root) / ".codegraph" / "codegraph.db"),
        "status": "pending",      # pending | indexing | building | ready | error
        "stage": None,            # "init" | "sync" | "index" | "search-index"
        "error": None,
        "added_at": time.time(),
        "indexed_at": None,
        "stats": None,
    }
    reg["projects"].append(entry)
    save_registry(reg)
    return entry


def remove_project(pid: str) -> bool:
    reg = load_registry()
    before = len(reg["projects"])
    reg["projects"] = [p for p in reg["projects"] if p["id"] != pid]
    if len(reg["projects"]) == before:
        return False
    save_registry(reg)
    sidecar = sidecar_path(pid)
    if sidecar.exists():
        try:
            sidecar.unlink()
        except OSError:
            pass
    return True


# ---------------------------------------------------------------- paths / db

def codegraph_db(root: str) -> Path:
    return Path(root) / ".codegraph" / "codegraph.db"


def has_codegraph(root: str) -> bool:
    db = codegraph_db(root)
    if not db.exists():
        return False
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        n = con.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
        con.close()
        return n > 0
    except sqlite3.Error:
        return False


def sidecar_path(pid: str) -> Path:
    return DATA_DIR / f"{pid}.idx.sqlite"


def open_sidecar(pid: str, read_only=False) -> sqlite3.Connection:
    path = sidecar_path(pid)
    if read_only:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    else:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(path)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA busy_timeout=8000")
    con.row_factory = sqlite3.Row
    return con


def sidecar_build_info(pid: str):
    if not sidecar_path(pid).exists():
        return None
    try:
        con = open_sidecar(pid, read_only=True)
        row = con.execute(
            "SELECT key, value FROM build_meta WHERE key IN ('built_at','node_count','db_mtime','root','db')"
        ).fetchall()
        con.close()
        return {r["key"]: r["value"] for r in row}
    except sqlite3.Error:
        return None


def sqlite_objects(con):
    return {row[0]: row[1] for row in con.execute(
        "SELECT name, type FROM sqlite_master WHERE type IN ('table','view')"
    )}


def migrate_table_name(con, old: str, new: str):
    """把旧物理表迁移为手册表名；若新名是兼容视图则先删视图。"""
    objects = sqlite_objects(con)
    if objects.get(new) == "view":
        con.execute(f'DROP VIEW "{new}"')
        objects.pop(new, None)
    if objects.get(old) == "table" and objects.get(new) != "table":
        con.execute(f'ALTER TABLE "{old}" RENAME TO "{new}"')


def ensure_columns(con, table: str, columns):
    """按 (column, decl) 列表给老表补列。"""
    existing = {row[1] for row in con.execute(f'PRAGMA table_info("{table}")')}
    for name, decl in columns:
        if name not in existing:
            con.execute(f'ALTER TABLE "{table}" ADD COLUMN "{name}" {decl}')


def db_mtime(db_path: str):
    """主库 mtime（秒）；文件不存在返回 None。"""
    try:
        return int(Path(db_path).stat().st_mtime)
    except OSError:
        return None


def index_freshness(pid: str):
    """比较 codegraph.db 与侧车 build_meta.db_mtime，判断检索索引是否过期。"""
    project = get_project(pid)
    result = {
        "known": False, "stale": True, "db_mtime": None,
        "sidecar_db_mtime": None, "built_at": None, "drift_seconds": None,
    }
    if not project:
        return result
    db_path = project.get("db") or str(codegraph_db(project.get("root", "")))
    db_m = db_mtime(db_path)
    result["db_mtime"] = db_m
    info = sidecar_build_info(pid) or {}
    side_raw = info.get("db_mtime")
    side_m = None
    try:
        side_m = int(side_raw) if side_raw not in (None, "") else None
    except (TypeError, ValueError):
        side_m = None
    result["sidecar_db_mtime"] = side_m
    built_raw = info.get("built_at")
    try:
        result["built_at"] = float(built_raw) if built_raw not in (None, "") else None
    except (TypeError, ValueError):
        result["built_at"] = None
    if db_m is not None and side_m is not None:
        result["known"] = True
        result["drift_seconds"] = db_m - side_m
        result["stale"] = db_m > side_m
    elif db_m is None:
        result["known"] = side_m is not None
        result["stale"] = False
    return result


def _node_map(nodes):
    if isinstance(nodes, dict):
        return {str(key): (value if isinstance(value, dict) else {})
                for key, value in nodes.items()}
    result = {}
    for row in nodes or []:
        if isinstance(row, dict) and row.get("id"):
            result[str(row["id"])] = row
    return result


def _node_key(row):
    return (str(row.get("file_path") or ""),
            str(row.get("kind") or ""),
            str(row.get("name") or ""))


def migrate_sidecar_caches(pid: str, old_nodes: dict, new_nodes: dict):
    """按稳定键 (file_path, kind, name) 把 AI 解读/注解迁移到新 node id。

    codegraph 的 node id 含行号，重新索引后 id 会变。这里优先保留同 id
    （kept），其次按稳定键改挂到新 id（migrated），找不到或键重复则丢弃
    （dropped）。返回各类计数。
    """
    result = {"migrated": 0, "dropped": 0, "kept": 0}
    old_map = _node_map(old_nodes)
    new_map = _node_map(new_nodes)
    if not old_map or not new_map or not sidecar_path(pid).exists():
        return result

    by_key, duplicates = {}, set()
    for node_id, row in new_map.items():
        key = _node_key(row)
        if key in by_key:
            duplicates.add(key)
        else:
            by_key[key] = node_id

    def resolve(old_id):
        if old_id in new_map:
            return old_id, "kept"
        row = old_map.get(old_id)
        if not row:
            return None, "dropped"
        key = _node_key(row)
        if key in duplicates:
            return None, "dropped"
        node_id = by_key.get(key)
        return (node_id, "migrated") if node_id else (None, "dropped")

    con = open_sidecar(pid)
    try:
        tables = {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        summaries, annotations = {}, {}
        if "summaries" in tables:
            for row in con.execute(
                "SELECT node_id, summary, created_at FROM summaries"
            ).fetchall():
                node_id, status = resolve(str(row["node_id"]))
                result[status] += 1
                if node_id:
                    summaries[node_id] = (row["summary"], row["created_at"])
        if "annotations" in tables:
            for row in con.execute(
                "SELECT project_id, node_id, view_kind, depth, payload, created_at "
                "FROM annotations"
            ).fetchall():
                node_id, status = resolve(str(row["node_id"]))
                result[status] += 1
                if not node_id:
                    continue
                project_id = row["project_id"] or pid
                view_kind = row["view_kind"] or ""
                depth = int(row["depth"] or 0)
                cache_key = f"{project_id}|{node_id}|{view_kind}|{depth}"
                annotations[cache_key] = (
                    project_id, node_id, view_kind, depth,
                    row["payload"], row["created_at"],
                )
        if not summaries and not annotations:
            return result
        with con:
            if "summaries" in tables:
                con.execute("DELETE FROM summaries")
                con.executemany(
                    "INSERT OR REPLACE INTO summaries(node_id, summary, created_at) "
                    "VALUES(?,?,?)",
                    [(node_id, summary, created_at)
                     for node_id, (summary, created_at) in summaries.items()],
                )
            if "annotations" in tables:
                con.execute("DELETE FROM annotations")
                con.executemany(
                    "INSERT OR REPLACE INTO annotations(cache_key, project_id, node_id, "
                    "view_kind, depth, payload, created_at) VALUES(?,?,?,?,?,?,?)",
                    [(cache_key, *values)
                     for cache_key, values in annotations.items()],
                )
        return result
    finally:
        con.close()


def ensure_concept_tables(pid: str):
    """确保概念层表存在（concepts/concept_refs/annotations/build_meta）。"""
    import concepts
    con = open_sidecar(pid)
    try:
        concepts._ensure_tables(con)
        con.commit()
    finally:
        con.close()