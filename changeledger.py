# -*- coding: utf-8 -*-
"""Working-tree change sets backed by local Git and semantic fingerprints."""
import hashlib
import json
import re
import sqlite3
import subprocess
import time
from collections import Counter
from pathlib import Path

import semdiff
import store

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_MAX_FILE_BYTES = 2_000_000
_KEEP_SETS = 20


def ensure_tables(pid):
    con = store.open_sidecar(pid)
    try:
        con.executescript("""
            CREATE TABLE IF NOT EXISTS change_sets(
              id TEXT PRIMARY KEY, project_id TEXT, kind TEXT, sha TEXT,
              parent_sha TEXT, branch TEXT, author TEXT, committed_at INTEGER,
              subject TEXT, base TEXT, target TEXT, file_count INTEGER,
              unit_count INTEGER, behavior_count INTEGER, ingested_at INTEGER,
              root TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_change_sets_project
              ON change_sets(project_id,ingested_at);
            CREATE TABLE IF NOT EXISTS change_units(
              id TEXT PRIMARY KEY, change_set_id TEXT, project_id TEXT,
              file_path TEXT, node_id TEXT, stable_key TEXT, name TEXT, kind TEXT,
              qualified TEXT, change_type TEXT, behavior_changed INTEGER,
              behavior_flags TEXT, delta TEXT, old_start INTEGER, old_end INTEGER,
              new_start INTEGER, new_end INTEGER, hunk_lines TEXT, old_fp TEXT,
              new_fp TEXT, precision TEXT, risk INTEGER, risk_reasons TEXT,
              callers INTEGER, routes INTEGER, evidence TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_change_units_set
              ON change_units(project_id,change_set_id,file_path);
        """)
        con.commit()
    finally:
        con.close()


def parse_diff(diff_text):
    files, current, hunks = [], None, []
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            if current:
                current["hunks"] = hunks
                files.append(current)
            parts = line[len("diff --git "):].split(" b/", 1)
            path = parts[1] if len(parts) == 2 else ""
            current, hunks = {"file_path": _unquote_path(path), "hunks": []}, []
        elif current and line.startswith("@@"):
            match = _HUNK_RE.match(line)
            if match:
                old_start, old_count, new_start, new_count = match.groups()
                hunks.append({
                    "old_start": int(old_start), "old_count": int(old_count or 1),
                    "new_start": int(new_start), "new_count": int(new_count or 1),
                    "header": line,
                })
    if current:
        current["hunks"] = hunks
        files.append(current)
    return files


def _unquote_path(path):
    if path.startswith('"') and path.endswith('"'):
        try:
            return json.loads(path)
        except json.JSONDecodeError:
            return path[1:-1]
    return path


def _git(root, *args, timeout=30, check=True):
    try:
        result = subprocess.run(
            ["git", *args], cwd=root, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        if check:
            raise RuntimeError(f"Git 命令失败：{error}") from error
        return ""
    if check and result.returncode:
        raise RuntimeError(result.stderr.strip() or f"git {' '.join(args)} 失败")
    return result.stdout


def _head_info(root):
    head = _git(root, "rev-parse", "HEAD", check=False).strip()
    branch = _git(root, "branch", "--show-current", check=False).strip()
    if not branch:
        branch = "detached"
    return head or None, branch


def _changed_paths(root, head):
    paths = []
    if head:
        paths.extend(filter(None, _git(
            root, "diff", "--no-renames", "--name-only", "-z", head, "--"
        ).split("\0")))
    else:
        paths.extend(filter(None, _git(root, "ls-files", "-z").split("\0")))
    paths.extend(filter(None, _git(
        root, "ls-files", "--others", "--exclude-standard", "-z", check=False
    ).split("\0")))
    return list(dict.fromkeys(paths))


def _safe_file(root, relative):
    candidate = (Path(root) / relative).resolve()
    try:
        candidate.relative_to(Path(root).resolve())
    except ValueError:
        return None
    if not candidate.is_file() or candidate.stat().st_size > _MAX_FILE_BYTES:
        return None
    try:
        content = candidate.read_bytes()
    except OSError:
        return None
    if b"\0" in content:
        return None
    return content.decode("utf-8", errors="replace")


def _git_file(root, head, relative):
    if not head:
        return ""
    try:
        result = subprocess.run(
            ["git", "show", f"{head}:{relative}"], cwd=root,
            capture_output=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError(f"读取 Git 文件失败：{relative}: {error}") from error
    if result.returncode or b"\0" in result.stdout:
        return ""
    return result.stdout.decode("utf-8", errors="replace")


def _hunks(old_source, new_source, relative):
    text = semdiff.diff_text(relative, old_source, new_source)
    parsed = []
    for hunk in parse_diff(f"diff --git a/{relative} b/{relative}\n{text}"):
        parsed.extend(hunk["hunks"])
    return parsed


def _overlaps(symbol, start, count):
    low = start
    high = start + max(0, count - 1)
    if count == 0:
        high = low
    return symbol["start_line"] <= high and symbol["end_line"] >= low


def _unit_id(set_id, key, change_type):
    return hashlib.sha1(f"{set_id}|{key}|{change_type}".encode("utf-8")).hexdigest()


def _ingest_file(set_id, project_id, relative, old_source, new_source, source_kind):
    old_symbols = semdiff.symbols_of(old_source, relative) if old_source else []
    new_symbols = semdiff.symbols_of(new_source, relative) if new_source else []
    changes = semdiff.diff_symbols(old_symbols, new_symbols)
    hunks = _hunks(old_source, new_source, relative)
    rows = []
    assignments = {}
    for change in changes:
        old, new = change["old"], change["new"]
        for index, hunk in enumerate(hunks):
            old_hit = old and _overlaps(old, hunk["old_start"], hunk["old_count"])
            new_hit = new and _overlaps(new, hunk["new_start"], hunk["new_count"])
            if old_hit or new_hit:
                symbol = new or old
                span = symbol["end_line"] - symbol["start_line"]
                previous = assignments.get(index)
                if previous is None or span < previous[0]:
                    assignments[index] = (span, change)
    by_change = {}
    for index, (_, change) in assignments.items():
        by_change.setdefault(id(change), [change, []])[1].append((index, hunks[index]))
    for change, assigned_hunks in by_change.values():
        old, new = change["old"], change["new"]
        hits = [hunk for _, hunk in assigned_hunks]
        if not hits:
            continue
        change_type = change["change_type"]
        if change_type == "unchanged":
            change_type = "format"
        symbol = new or old
        behavior = change_type != "format"
        risk = 2 if change_type in {"add", "del", "sig", "branch", "mixed"} else (
            1 if behavior else 0
        )
        key = symbol["key"]
        rows.append({
            "id": _unit_id(set_id, key, change_type), "change_set_id": set_id,
            "project_id": project_id, "file_path": relative, "node_id": None,
            "stable_key": key, "name": symbol["qualified"], "kind": symbol["kind"],
            "qualified": symbol["qualified"], "change_type": change_type,
            "behavior_changed": int(behavior), "behavior_flags": change["flags"],
            "delta": change["description"],
            "old_start": old.get("start_line") if old else None,
            "old_end": old.get("end_line") if old else None,
            "new_start": new.get("start_line") if new else None,
            "new_end": new.get("end_line") if new else None,
            "hunk_lines": hits, "old_fp": semdiff._fp_brief(old),
            "new_fp": semdiff._fp_brief(new),
            "precision": symbol["precision"], "risk": risk,
            "risk_reasons": [change_type] if risk else [],
            "callers": 0, "routes": 0,
            "evidence": {"source": source_kind, "hunks": hits},
        })
    for index, hunk in enumerate(hunks):
        if index in assignments:
            continue
        source = (new_symbols or old_symbols)
        symbol = next((item for item in source if item["kind"] == "file"), None)
        if not symbol:
            symbol = {
                "key": semdiff.stable_key(relative, "file", Path(relative).stem),
                "file_path": relative, "kind": "file", "qualified": Path(relative).stem,
                "start_line": 1, "end_line": max(1, (new_source or old_source).count("\n") + 1),
                "precision": "low",
            }
        rows.append({
            "id": _unit_id(set_id, symbol["key"], "modify"),
            "change_set_id": set_id, "project_id": project_id, "file_path": relative,
            "node_id": None, "stable_key": symbol["key"], "name": symbol["qualified"],
            "kind": symbol["kind"], "qualified": symbol["qualified"],
            "change_type": "modify", "behavior_changed": 1,
            "behavior_flags": ["uncovered_hunk"], "delta": "文件级变更，未能映射到具体符号",
            "old_start": hunk["old_start"],
            "old_end": hunk["old_start"] + max(0, hunk["old_count"] - 1),
            "new_start": hunk["new_start"],
            "new_end": hunk["new_start"] + max(0, hunk["new_count"] - 1),
            "hunk_lines": [hunk], "old_fp": None, "new_fp": None,
            "precision": "low", "risk": 1, "risk_reasons": ["uncovered_hunk"],
            "callers": 0, "routes": 0, "evidence": {"source": source_kind, "hunks": [hunk]},
        })
    return rows


def _resolve_commit(root, ref):
    if not isinstance(ref, str) or not ref.strip():
        raise ValueError("commit/range scope 必须提供 ref")
    resolved = _git(root, "rev-parse", "--verify", "--end-of-options",
                    f"{ref.strip()}^{{commit}}", check=False).strip()
    if not resolved:
        raise ValueError(f"Git 提交不存在：{ref}")
    return resolved


def _commit_parent(root, sha):
    fields = _git(root, "rev-list", "--parents", "-n", "1", sha).split()
    return fields[1] if len(fields) > 1 else None


def _commit_metadata(root, sha):
    fields = _git(root, "show", "-s", "--format=%an%x00%ct%x00%s", sha).split("\0")
    try:
        author, committed_at, subject = fields[0], int(fields[1]), fields[2].strip()
    except (IndexError, ValueError):
        return "", None, f"提交 {sha[:12]}"
    return author, committed_at, subject


def _paths_between(root, base, target):
    if base:
        output = _git(root, "diff", "--no-renames", "--name-only", "-z", base, target, "--")
    else:
        output = _git(root, "ls-tree", "-r", "--name-only", "-z", target)
    return list(filter(None, output.split("\0")))


def _enrich_units(project, rows):
    """给变更单元补调用者/路由数量与风险因子，并绑定 codegraph 节点。"""
    if not rows:
        return
    route_counts = Counter()
    try:
        con = store.open_sidecar(project["id"], read_only=True)
        try:
            for row in con.execute(
                "SELECT handler_node_id FROM routes WHERE handler_node_id IS NOT NULL"
            ):
                route_counts[row["handler_node_id"]] += 1
        finally:
            con.close()
    except Exception:
        pass
    try:
        con = sqlite3.connect(f"file:{project['db']}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            columns = {row["name"] for row in con.execute("PRAGMA table_info(nodes)")}
            name_col = "qualified_name" if "qualified_name" in columns else "name"
            for row in rows:
                node = con.execute(
                    f"SELECT id FROM nodes WHERE file_path=? AND kind=? AND "
                    f"COALESCE({name_col},name)=? LIMIT 1",
                    (row["file_path"], row["kind"], row["qualified"]),
                ).fetchone()
                if not node:
                    node = con.execute(
                        "SELECT id FROM nodes WHERE file_path=? AND name=? LIMIT 1",
                        (row["file_path"], row["name"]),
                    ).fetchone()
                if not node:
                    continue
                node_id = node["id"]
                row["node_id"] = node_id
                row["callers"] = int(con.execute(
                    "SELECT COUNT(*) FROM edges WHERE target=? AND kind='calls'",
                    (node_id,),
                ).fetchone()[0] or 0)
                row["routes"] = route_counts.get(node_id, 0)
                reasons = list(row.get("risk_reasons") or [])
                if row.get("behavior_changed"):
                    reasons.append("behavior")
                if row["callers"] >= 20:
                    reasons.append("high_fanout")
                if row["routes"]:
                    reasons.append("route_entry")
                if row.get("precision") == "low":
                    reasons.append("low_precision")
                row["risk_reasons"] = list(dict.fromkeys(reasons))
                score = int(row.get("risk") or 0)
                if row["callers"] >= 20:
                    score += 1
                if row["routes"]:
                    score += 1
                row["risk"] = min(3, score)
        finally:
            con.close()
    except Exception:
        pass


def ingest(pid, project, scope="working", ref=None):
    if scope not in {"working", "commit", "range"}:
        raise ValueError("scope 必须是 working、commit 或 range")
    root = project["root"]
    head, branch = _head_info(root)
    base = target = head
    author, committed_at, subject = "", None, "工作区变更"
    if scope == "working":
        set_id = f"working:{head or 'unborn'}"
        paths = _changed_paths(root, head)
    elif scope == "commit":
        target = _resolve_commit(root, ref)
        base = _commit_parent(root, target)
        author, committed_at, subject = _commit_metadata(root, target)
        set_id = f"commit:{target}"
        paths = _paths_between(root, base, target)
    else:
        parts = ref.split("..") if isinstance(ref, str) else []
        if len(parts) != 2 or not all(item.strip() for item in parts):
            raise ValueError("range scope 的 ref 格式必须为 base..target")
        base, target = (_resolve_commit(root, item.strip()) for item in parts)
        set_id = f"range:{base}..{target}"
        paths = _paths_between(root, base, target)
        subject = f"{base[:12]}..{target[:12]}"
    all_rows, files = [], []
    for relative in paths:
        old_source = _git_file(root, base, relative) if base else ""
        if scope == "working":
            new_source = _safe_file(root, relative)
            if new_source is None:
                if not old_source:
                    continue
                new_source = ""
        else:
            new_source = _git_file(root, target, relative)
        if "\0" in old_source or "\0" in new_source:
            continue
        rows = _ingest_file(set_id, pid, relative, old_source, new_source, scope)
        if rows:
            files.append(relative)
            all_rows.extend(rows)
    _enrich_units(project, all_rows)
    # 同一符号可能因多个 hunk 生成相同 base id；补后缀保证单元唯一。
    seen_ids = {}
    for row in all_rows:
        base_id = row["id"]
        if base_id in seen_ids:
            seen_ids[base_id] += 1
            row["id"] = hashlib.sha1(
                f"{base_id}|dup{seen_ids[base_id]}".encode("utf-8")
            ).hexdigest()
        else:
            seen_ids[base_id] = 0
    now = int(time.time())
    ensure_tables(pid)
    con = store.open_sidecar(pid)
    try:
        with con:
            con.execute(
                "INSERT OR REPLACE INTO change_sets "
                "(id,project_id,kind,sha,parent_sha,branch,author,committed_at,subject,base,target,"
                "file_count,unit_count,behavior_count,ingested_at,root) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (set_id, pid, scope, target, base, branch, author, committed_at, subject,
                 base, target, len(files), len(all_rows),
                 sum(row["behavior_changed"] for row in all_rows), now, str(root)),
            )
            con.execute("DELETE FROM change_units WHERE project_id=? AND change_set_id=?",
                        (pid, set_id))
            for row in all_rows:
                con.execute(
                    "INSERT INTO change_units VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        row["id"], row["change_set_id"], row["project_id"], row["file_path"],
                        row["node_id"], row["stable_key"], row["name"], row["kind"],
                        row["qualified"], row["change_type"], row["behavior_changed"],
                        json.dumps(row["behavior_flags"], ensure_ascii=False), row["delta"],
                        row["old_start"], row["old_end"], row["new_start"], row["new_end"],
                        json.dumps(row["hunk_lines"], ensure_ascii=False),
                        json.dumps(row["old_fp"], ensure_ascii=False),
                        json.dumps(row["new_fp"], ensure_ascii=False), row["precision"],
                        row["risk"], json.dumps(row["risk_reasons"], ensure_ascii=False),
                        row["callers"], row["routes"],
                        json.dumps(row["evidence"], ensure_ascii=False),
                    ),
                )
            old_sets = con.execute(
                "SELECT id,kind FROM change_sets WHERE project_id=? ORDER BY ingested_at DESC",
                (pid,),
            ).fetchall()
            keep = 0
            for item in old_sets:
                if item["kind"] == "working":
                    continue
                keep += 1
                if keep > _KEEP_SETS:
                    con.execute("DELETE FROM change_units WHERE change_set_id=?", (item["id"],))
                    con.execute("DELETE FROM change_sets WHERE id=?", (item["id"],))
    finally:
        con.close()
    result = stats(pid, set_id)
    result.update({
        "kind": scope, "sha": target, "file_count": len(files),
        "unit_count": len(all_rows),
        "behavior_count": sum(row["behavior_changed"] for row in all_rows),
    })
    return result


def _decode_unit(row):
    item = dict(row)
    for key, fallback in (
        ("behavior_flags", []), ("hunk_lines", []), ("old_fp", None),
        ("new_fp", None), ("risk_reasons", []), ("evidence", {}),
    ):
        try:
            item[key] = json.loads(item[key]) if item[key] else fallback
        except (TypeError, json.JSONDecodeError):
            item[key] = fallback
    return item


def list_changes(pid, set_id=None, file_path=None, change_type=None, limit=100, offset=0):
    limit, offset = min(1000, max(1, int(limit))), max(0, int(offset))
    ensure_tables(pid)
    con = store.open_sidecar(pid, read_only=True)
    try:
        where, values = ["project_id=?"], [pid]
        if set_id:
            where.append("change_set_id=?")
            values.append(set_id)
        if file_path:
            where.append("file_path=?")
            values.append(file_path)
        if change_type:
            where.append("change_type=?")
            values.append(change_type)
        clause = " AND ".join(where)
        total = con.execute(f"SELECT COUNT(*) FROM change_units WHERE {clause}", values).fetchone()[0]
        rows = con.execute(
            f"SELECT * FROM change_units WHERE {clause} "
            "ORDER BY risk DESC,file_path,old_start LIMIT ? OFFSET ?",
            (*values, limit, offset),
        ).fetchall()
        return {"total": total, "limit": limit, "offset": offset,
                "items": [_decode_unit(row) for row in rows]}
    finally:
        con.close()


def get_change(pid, change_id):
    ensure_tables(pid)
    con = store.open_sidecar(pid, read_only=True)
    try:
        row = con.execute(
            "SELECT * FROM change_units WHERE project_id=? AND id=?", (pid, change_id)
        ).fetchone()
        return _decode_unit(row) if row else None
    finally:
        con.close()


def node_history(pid, project, node_id=None, stable_key=None, limit=100):
    """Return ledger entries for one stable symbol, optionally resolved by graph node id."""
    limit = min(500, max(1, int(limit)))
    resolved_node_id = node_id
    key = stable_key.strip() if isinstance(stable_key, str) else ""
    file_path = qualified = name = kind = None

    if node_id and not key:
        db_path = project.get("db")
        if db_path and Path(db_path).is_file():
            import sqlite3
            uri_path = Path(db_path).resolve().as_posix()
            con = sqlite3.connect(f"file:{uri_path}?mode=ro", uri=True)
            con.row_factory = sqlite3.Row
            try:
                columns = {row["name"] for row in con.execute("PRAGMA table_info(nodes)")}
                wanted = [column for column in
                          ("id", "file_path", "qualified_name", "name", "kind")
                          if column in columns]
                if "id" in wanted:
                    row = con.execute(
                        f"SELECT {','.join(wanted)} FROM nodes WHERE id=? LIMIT 1",
                        (node_id,),
                    ).fetchone()
                    if row:
                        graph_node = dict(row)
                        file_path = graph_node.get("file_path")
                        qualified = graph_node.get("qualified_name")
                        name = graph_node.get("name")
                        kind = graph_node.get("kind")
                        if file_path and kind and qualified:
                            key = semdiff.stable_key(file_path, kind, qualified)
            finally:
                con.close()

    if not key and file_path:
        ensure_tables(pid)
        con = store.open_sidecar(pid, read_only=True)
        try:
            rows = con.execute(
                "SELECT stable_key,qualified,name,kind FROM change_units "
                "WHERE project_id=? AND file_path=? ORDER BY rowid DESC",
                (pid, file_path),
            ).fetchall()
            for row in rows:
                if ((qualified and row["qualified"] == qualified)
                        or (name and row["name"] == name)):
                    key = row["stable_key"]
                    break
        finally:
            con.close()

    if not key:
        return None

    ensure_tables(pid)
    con = store.open_sidecar(pid, read_only=True)
    try:
        rows = con.execute(
            "SELECT u.id,u.change_set_id,u.stable_key,u.change_type,u.delta,u.new_start,"
            "u.risk,s.kind AS set_kind,s.sha,s.subject,s.author,s.committed_at "
            "FROM change_units u JOIN change_sets s "
            "ON s.project_id=u.project_id AND s.id=u.change_set_id "
            "WHERE u.project_id=? AND u.stable_key=? "
            "ORDER BY COALESCE(s.committed_at,s.ingested_at) DESC,u.file_path LIMIT ?",
            (pid, key, limit),
        ).fetchall()
        items = [dict(row) for row in rows]
        return {
            "node_id": resolved_node_id,
            "stable_key": key,
            "items": items,
            "change_types": list(dict.fromkeys(item["change_type"] for item in items)),
        }
    finally:
        con.close()


def list_sets(pid, limit=100, offset=0):
    limit, offset = min(1000, max(1, int(limit))), max(0, int(offset))
    ensure_tables(pid)
    con = store.open_sidecar(pid, read_only=True)
    try:
        total = con.execute(
            "SELECT COUNT(*) FROM change_sets WHERE project_id=?", (pid,)
        ).fetchone()[0]
        rows = con.execute(
            "SELECT id,kind,sha,subject,author,committed_at,file_count,unit_count,"
            "behavior_count,ingested_at,branch FROM change_sets WHERE project_id=? "
            "ORDER BY ingested_at DESC LIMIT ? OFFSET ?", (pid, limit, offset),
        ).fetchall()
        sets = []
        for row in rows:
            item = dict(row)
            types = con.execute(
                "SELECT change_type,COUNT(*) AS n FROM change_units "
                "WHERE project_id=? AND change_set_id=? GROUP BY change_type",
                (pid, item["id"]),
            ).fetchall()
            item["types"] = {entry["change_type"]: entry["n"] for entry in types}
            sets.append(item)
        aggregate = con.execute(
            "SELECT COALESCE(SUM(unit_count),0),COALESCE(SUM(behavior_count),0),"
            "MAX(ingested_at) FROM change_sets WHERE project_id=?", (pid,),
        ).fetchone()
        return {
            "sets": sets, "total": total,
            "stats": {"sets": total, "units": aggregate[0],
                      "behavior_units": aggregate[1], "last_ingested": aggregate[2]},
            "limit": limit, "offset": offset,
        }
    finally:
        con.close()


def change_set_detail(pid, set_id):
    ensure_tables(pid)
    con = store.open_sidecar(pid, read_only=True)
    try:
        row = con.execute(
            "SELECT id,kind,sha,parent_sha,branch,author,committed_at,subject,"
            "file_count,unit_count,behavior_count FROM change_sets "
            "WHERE project_id=? AND id=?", (pid, set_id),
        ).fetchone()
        if not row:
            return None
        meta = dict(row)
        units = con.execute(
            "SELECT * FROM change_units WHERE project_id=? AND change_set_id=? "
            "ORDER BY risk DESC,file_path,old_start", (pid, set_id),
        ).fetchall()
        grouped = {}
        high_risk = 0
        for row in units:
            unit = _decode_unit(row)
            grouped.setdefault(unit["file_path"], []).append(unit)
            high_risk += unit["risk"] >= 2
        files = [{"file_path": path, "units": items} for path, items in grouped.items()]
        return {
            **meta,
            "stats": {"units": meta["unit_count"], "behavior_units": meta["behavior_count"],
                      "high_risk": high_risk},
            "files": files,
        }
    finally:
        con.close()


def stats(pid, set_id=None):
    ensure_tables(pid)
    con = store.open_sidecar(pid, read_only=True)
    try:
        where, values = ["project_id=?"], [pid]
        if set_id:
            where.append("change_set_id=?")
            values.append(set_id)
        clause = " AND ".join(where)
        row = con.execute(
            f"SELECT COUNT(*),COUNT(DISTINCT file_path),SUM(behavior_changed),"
            f"SUM(CASE WHEN risk>=2 THEN 1 ELSE 0 END) FROM change_units WHERE {clause}",
            values,
        ).fetchone()
        sets = con.execute(
            "SELECT id,kind,sha,branch,subject,file_count,unit_count,behavior_count,ingested_at "
            "FROM change_sets WHERE project_id=? " + ("AND id=? " if set_id else "")
            + "ORDER BY ingested_at DESC LIMIT 20",
            (pid, set_id) if set_id else (pid,),
        ).fetchall()
        summary = con.execute(
            "SELECT COUNT(*),COALESCE(SUM(unit_count),0),"
            "COALESCE(SUM(behavior_count),0),MAX(ingested_at) "
            "FROM change_sets WHERE project_id=?", (pid,),
        ).fetchone()
        return {
            "set_id": set_id, "units": row[0] or 0, "files": row[1] or 0,
            "behavior": row[2] or 0, "high_risk": row[3] or 0,
            "set_count": summary[0], "behavior_units": summary[2],
            "last_ingested": summary[3],
            "sets": [dict(item) for item in sets],
        }
    finally:
        con.close()
