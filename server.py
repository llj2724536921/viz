# -*- coding: utf-8 -*-
"""知识图谱可视化中心 · 后台服务
Python 3.14 标准库实现（零第三方依赖），127.0.0.1:8765。
启动：python server.py  或 双击 run_viz.bat
"""
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import store
import search
import graph
import detail
import llm
import inventory
import chat
import flow
import concepts
import impact
import learning
import learn_units
import learn_bank
import learn_session
import changeledger
import agents
import sessionlog
import storyline
import brief
import quiz as ledger_quiz
import ledgerdoc
import verify as ledger_verify
import autosync
import githook
import topics

HOST = "127.0.0.1"
PORT = 8765
VIZ_DIR = Path(__file__).resolve().parent
BOOT_TIME = time.time()
_SRV_MTIME = Path(__file__).stat().st_mtime
CAPABILITIES = (
    "ledger-ingest", "ledger-changes", "ledger-change", "ledger-node",
    "ledger-agents", "ledger-attribute", "ledger-timeline", "ledger-session",
    "ledger-sessions", "ledger-evidence", "ledger-stats", "ledger-storyline",
    "ledger-brief", "ledger-quiz", "ledger-quiz-grade", "ledger-quiz-progress",
    "ledger-export", "ledger-verify", "ledger-queue", "ledger-consume",
    "git-hook", "git-branches", "learn-session", "learn-session-get",
    "learn-answer", "learn-wrongbook", "learn-wrongbook-reset",
    "learn-practice-stats", "chat-memory", "chat-memory-clear",
)
API_ACTION_RE = re.compile(
    r"^/api/projects/([^/]+)/("
    r"sync|reindex|build-search|summary-all|summary-status|summary-stop|summary-covered|"
    r"stats|overview|search|search-graph|graph|nodes|source|inventory|"
    r"hotspots|routes|routes-rebuild|route-info|flow|mindmap|project-flow|"
    r"project-mindmap|node-route|chat|chat-clear|chat-memory|chat-memory-clear|flow-annotate|knowledge|"
    r"knowledge-map|concepts|concept|impact|learning-path|quiz|review|review-grade|"
    r"review-history|learn-units|learn-build|learn-unit|learn-coverage|learn-retell|"
    r"learn-retell-stats|learn-bank|learn-bank-build|learn-bank-health|learn-bank-q|"
    r"learn-session|learn-session-get|learn-answer|learn-wrongbook|"
    r"learn-wrongbook-reset|learn-practice-stats|ledger-ingest|ledger-changes|"
    r"ledger-change|ledger-node|ledger-agents|ledger-attribute|ledger-timeline|"
    r"ledger-session|ledger-sessions|ledger-evidence|ledger-stats|ledger-storyline|"
    r"ledger-brief|ledger-quiz|ledger-quiz-grade|ledger-quiz-progress|ledger-export|"
    r"ledger-verify|ledger-queue|ledger-consume|git-hook|git-branches|git-checkout|"
    r"api-table|architecture|er|config-switches|middlewares|faq|manual|"
    r"git-archaeology|git-file-history|git-commit|git-file-diff)$"
)

# ---------------------------------------------------------------- 后台任务

_job_locks = {}
_job_locks_guard = threading.Lock()
_PROGRESS = {}
_PROGRESS_LOCK = threading.Lock()
_SUMMARY_JOBS = {}
_SUMMARY_LOCK = threading.Lock()


def _job_lock(pid):
    with _job_locks_guard:
        if pid not in _job_locks:
            _job_locks[pid] = threading.Lock()
        return _job_locks[pid]


def _log(pid, msg):
    with _PROGRESS_LOCK:
        _PROGRESS.setdefault(pid, []).append({"t": time.strftime("%H:%M:%S"), "msg": msg})
        if len(_PROGRESS[pid]) > 200:
            _PROGRESS[pid].pop(0)
    print(f"[{pid}] {msg}", flush=True)


def _get_progress(pid):
    with _PROGRESS_LOCK:
        return list(_PROGRESS.get(pid, []))


def _summary_status(pid):
    with _SUMMARY_LOCK:
        job = _SUMMARY_JOBS.get(pid)
        if not job:
            return {
                "running": False, "stop": False, "phase": "idle",
                "total": 0, "done": 0, "failed": 0, "skipped": 0,
                "errors": [], "coverage": {"done": 0, "total": 0},
            }
        status = {
            key: job[key] for key in
            ("running", "stop", "phase", "total", "done", "failed", "skipped", "errors")
        }
        status["errors"] = list(job["errors"])
        status["coverage"] = {
            "done": job["done"] + job["skipped"], "total": job["total"],
        }
        if job.get("error"):
            status["error"] = job["error"]
        return status


def _update_summary_job(pid, **updates):
    with _SUMMARY_LOCK:
        job = _SUMMARY_JOBS.get(pid)
        if job:
            job.update(updates)


def _run_summary_job(pid, project, force, stop_event):
    def bridge(state):
        with _SUMMARY_LOCK:
            job = _SUMMARY_JOBS.get(pid)
            if not job:
                return
            for key in ("running", "phase", "total", "done", "failed", "skipped", "stop"):
                if key in state:
                    job[key] = state[key]
            if state.get("errors"):
                job["errors"] = list(state["errors"])[:30]
            if state.get("error"):
                job["error"] = state["error"]

    try:
        if not Path(project["db"]).exists():
            raise RuntimeError(f"缺少 codegraph 索引：{project['db']}")
        result = llm.summarize_all(
            project, force=force, workers=4, on_progress=bridge,
        )
        try:
            _build_search_index(project, _log_p(pid))
        except Exception as error:
            _log(pid, f"批量解读后重建检索索引失败：{error}")
        bridge(result)
        _update_summary_job(pid, running=False, phase="complete")
    except Exception as error:
        _update_summary_job(
            pid, running=False, phase="failed",
            error=f"{type(error).__name__}: {error}",
        )


def _start_summary_job(pid, project, force=False):
    with _SUMMARY_LOCK:
        existing = _SUMMARY_JOBS.get(pid)
        if existing and existing["running"]:
            return False
        stop_event = threading.Event()
        _SUMMARY_JOBS[pid] = {
            "running": True, "stop": False, "phase": "starting",
            "total": 0, "done": 0, "failed": 0, "skipped": 0,
            "errors": [], "error": None, "stop_event": stop_event,
        }
    worker = threading.Thread(
        target=_run_summary_job, args=(pid, project, force, stop_event), daemon=True,
    )
    try:
        worker.start()
    except Exception as error:
        _update_summary_job(
            pid, running=False, phase="failed",
            error=f"无法启动批量解读：{type(error).__name__}: {error}",
        )
        raise RuntimeError(f"无法启动批量解读：{error}") from error
    return True


def _stop_summary_job(pid):
    with _SUMMARY_LOCK:
        job = _SUMMARY_JOBS.get(pid)
        if not job or not job["running"]:
            return False
        job["stop"] = True
        job["stop_event"].set()
        llm.stop_batch(pid)
        return True


def _summary_covered(pid, project, limit):
    if not store.sidecar_path(pid).exists():
        return []
    sidecar_path = store.sidecar_path(pid)
    sidecar_con = store.open_sidecar(pid, read_only=True)
    try:
        table = sidecar_con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='summaries'"
        ).fetchone()
        if not table:
            return []
        graph_con = sqlite3.connect(f"file:{project['db']}?mode=ro", uri=True)
        graph_con.row_factory = sqlite3.Row
        try:
            graph_con.execute(
                "ATTACH DATABASE ? AS sidecar",
                (f"file:{sidecar_path}?mode=ro",),
            )
            rows = graph_con.execute(
                "SELECT n.id, n.name, n.kind, n.file_path, s.summary "
                "FROM sidecar.summaries s JOIN main.nodes n ON n.id=s.node_id "
                "ORDER BY s.created_at DESC, n.file_path, n.start_line LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            graph_con.close()
    finally:
        sidecar_con.close()


def _codegraph_cmd(project, *args, timeout=3600):
    bin = shutil.which("codegraph")
    if not bin:
        raise RuntimeError("未找到 codegraph 命令（PATH 中不可用）")
    cmd = ["cmd", "/c", bin, *args]
    r = subprocess.run(cmd, cwd=project["root"], capture_output=True,
                       text=True, encoding="utf-8", errors="replace", timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(f"codegraph {' '.join(args)} 失败(exit={r.returncode}): "
                           f"{r.stderr[-600:] or r.stdout[-600:]}")
    return r.stdout


def _build_search_index(project, on_progress):
    if not Path(project["db"]).exists():
        raise RuntimeError(f"缺少 {project['db']}")
    search.build_index(project["root"], project["db"], project["id"], on_progress=on_progress)


def _node_snapshot(db_path):
    """读取 codegraph 节点快照 {id: {file_path, kind, name, qualified_name}}。"""
    path = Path(db_path)
    if not path.exists():
        return {}
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            rows = con.execute(
                "SELECT id, file_path, kind, name, qualified_name FROM nodes"
            ).fetchall()
            return {str(row["id"]): dict(row) for row in rows}
        finally:
            con.close()
    except sqlite3.Error:
        return {}


def pid_of(project):
    return project.get("id") if isinstance(project, dict) else None


def _codegraph_nodes(db_path):
    return _node_snapshot(db_path)


def _sidecar_symbols(pid):
    """读取侧车旧 symbols 快照（迁移 AI 缓存时的兜底 old_nodes）。"""
    if not store.sidecar_path(pid).exists():
        return {}
    try:
        con = store.open_sidecar(pid, read_only=True)
        try:
            tables = {row[0] for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )}
            if "symbols" not in tables:
                return {}
            rows = con.execute(
                "SELECT id,file_path,kind,name,qualified FROM symbols"
            ).fetchall()
            return {str(row["id"]): dict(row) for row in rows}
        finally:
            con.close()
    except sqlite3.Error:
        return {}


def _migrate_sidecar(pid, old_nodes=None):
    """重新索引后按稳定键迁移 AI 解读与注解。"""
    project = store.get_project(pid)
    if not project:
        return {"migrated": 0, "dropped": 0, "kept": 0}
    if old_nodes is None:
        old_nodes = _sidecar_symbols(pid)
    db_path = project.get("db") or str(store.codegraph_db(project["root"]))
    result = store.migrate_sidecar_caches(pid, old_nodes, _node_snapshot(db_path))
    if result.get("migrated") or result.get("dropped"):
        _log(pid, "AI 缓存迁移：迁移 %s，保留 %s，丢弃 %s" % (
            result.get("migrated", 0), result.get("kept", 0), result.get("dropped", 0)
        ))
    return result


def _rebuild_routes_stage(pid):
    project = store.get_project(pid)
    if not project:
        return None
    return flow.rebuild_routes(pid, project, _log_p(pid))


def _spawn_summary_all(pid, force=False):
    project = store.get_project(pid)
    if not project:
        return False
    return _start_summary_job(pid, project, force=force)


def _run_job(pid, steps):
    """steps: [(阶段名, callable(project) -> None)]，串行执行，互斥。"""
    project = store.get_project(pid)
    if not project:
        return
    lock = _job_lock(pid)
    if not lock.acquire(blocking=False):
        _log(pid, "已有任务在运行，忽略本次请求")
        return
    try:
        for stage, fn in steps:
            store.update_project(pid, status="indexing" if stage != "search-index" else "building",
                                 stage=stage, error=None)
            _log(pid, f"开始：{stage}")
            try:
                fn(project)
                _log(pid, f"完成：{stage}")
            except Exception as e:
                _log(pid, f"失败：{stage} -> {e}")
                store.update_project(pid, status="error", error=str(e))
                return
        try:
            stats = _compute_stats(pid)
        except Exception as e:
            stats = None
        store.update_project(pid, status="ready", stage=None, error=None,
                             indexed_at=time.time(), stats=stats)
        _log(pid, f"就绪（nodes={stats['nodes'] if stats else '?'}）")
    finally:
        lock.release()


def _spawn(pid, steps):
    t = threading.Thread(target=_run_job, args=(pid, steps), daemon=True)
    t.start()


def _ensure_project(project):
    """确认 codegraph.db 存在且可用，否则抛错。"""
    if not store.has_codegraph(project["root"]):
        raise RuntimeError("该项目还没有 codegraph 索引，请先调用 初始化")


# ---------------------------------------------------------------- stats

def _compute_stats(pid):
    project = store.get_project(pid)
    db = Path(project["db"])
    stats = {"db_exists": db.exists(), "db_size": 0, "nodes": 0, "edges": 0,
             "noise_nodes": 0, "node_kinds": {}, "edge_kinds": {}, "languages": {},
             "files": 0, "built_at": None, "indexed_at": project.get("indexed_at"),
             "freshness": store.index_freshness(pid)}
    if db.exists():
        stats["db_size"] = db.stat().st_size
        import sqlite3
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            for kind, n in con.execute("SELECT kind, COUNT(*) FROM nodes GROUP BY kind"):
                stats["node_kinds"][kind] = n
            for kind, n in con.execute("SELECT kind, COUNT(*) FROM edges GROUP BY kind"):
                stats["edge_kinds"][kind] = n
            for lang, n in con.execute("SELECT language, COUNT(*) FROM nodes GROUP BY language"):
                stats["languages"][lang] = n
            stats["nodes"] = sum(stats["node_kinds"].values())
            stats["edges"] = sum(stats["edge_kinds"].values())
            try:
                stats["files"] = con.execute("SELECT COUNT(*) FROM files").fetchone()[0]
            except Exception:
                stats["files"] = con.execute("SELECT COUNT(DISTINCT file_path) FROM nodes").fetchone()[0]
            try:
                stats["noise_nodes"] = con.execute(
                    "SELECT COUNT(*) FROM nodes WHERE NOT (" + inventory.noise_sql("file_path") + ")",
                    inventory.noise_sql_args(),
                ).fetchone()[0]
            except Exception:
                stats["noise_nodes"] = 0
            con.close()
        except Exception as e:
            stats["error"] = str(e)
    info = store.sidecar_build_info(pid)
    if info:
        stats["built_at"] = info.get("built_at")
    return stats


# ---------------------------------------------------------------- 全部节点浏览

def _list_nodes(db_path: str, kind=None, lang=None, q=None, offset=0, limit=200):
    """直读 codegraph.db 列出节点（「全部节点」浏览，不依赖检索侧车）。"""
    import sqlite3
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        where, args = [], []
        if kind:
            where.append("kind = ?"); args.append(kind)
        if lang:
            where.append("language = ?"); args.append(lang)
        if q:
            like = f"%{q}%"
            where.append("(name LIKE ? OR qualified_name LIKE ? OR file_path LIKE ?)")
            args += [like, like, like]
        wsql = (" WHERE " + " AND ".join(where)) if where else ""
        total = con.execute(f"SELECT COUNT(*) FROM nodes{wsql}", args).fetchone()[0]
        rows = con.execute(
            f"SELECT id, kind, name, qualified_name, file_path, language, start_line, end_line, "
            f"substr(COALESCE(docstring,''),1,160) AS doc FROM nodes{wsql} "
            f"ORDER BY CASE kind WHEN 'route' THEN 0 WHEN 'class' THEN 1 "
            f"WHEN 'function' THEN 2 WHEN 'method' THEN 3 WHEN 'interface' THEN 4 "
            f"WHEN 'constant' THEN 5 WHEN 'type_alias' THEN 6 WHEN 'property' THEN 7 "
            f"WHEN 'variable' THEN 8 WHEN 'file' THEN 9 ELSE 10 END, file_path, start_line "
            f"LIMIT ? OFFSET ?",
            args + [limit, offset],
        ).fetchall()
        return total, [dict(r) for r in rows]
    finally:
        con.close()


# ---------------------------------------------------------------- HTTP

def _json(resp, code=200):
    body = json.dumps(resp, ensure_ascii=False).encode("utf-8")
    return code, {"Content-Type": "application/json; charset=utf-8",
                  "Access-Control-Allow-Origin": "*"}, body


def _err(message, code=400):
    return _json({"ok": False, "error": message}, code)


def _read_json(self):
    try:
        n = int(self.headers.get("Content-Length") or 0)
    except ValueError:
        n = 0
    if n <= 0:
        return {}
    raw = self.rfile.read(n)
    try:
        return json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {}


def _send(self, result):
    code, headers, body = result
    self.send_response(code)
    for k, v in headers.items():
        self.send_header(k, v)
    self.send_header("Content-Length", str(len(body)))
    self.end_headers()
    self.wfile.write(body)


class Handler(BaseHTTPRequestHandler):
    server_version = "CodeGraphViz/1.0"

    def log_message(self, fmt, *args):  # 精简日志
        print(f"[http] {self.command} {self.path}", flush=True)

    def _route(self):
        try:
            self._handle()
        except BrokenPipeError:
            pass
        except Exception as e:
            import traceback
            traceback.print_exc()
            try:
                _send(self, _err(f"{type(e).__name__}: {e}", 500))
            except Exception:
                pass

    do_GET = _route
    do_POST = _route
    do_DELETE = _route
    do_PUT = _route
    do_OPTIONS = _route

    def _handle(self):
        path = urllib.parse.urlparse(self.path).path
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        method = self.command

        # ---- 静态资源
        if method == "GET" and not path.startswith("/api/"):
            self._serve_static(path)
            return
        if method == "OPTIONS":
            _send(self, _json({}, 200))
            return

        # ---- API
        if path == "/api/meta" and method == "GET":
            _send(self, _json({
                "ok": True, "boot_time": BOOT_TIME, "pid": os.getpid(),
                "server_mtime": _SRV_MTIME, "capabilities": list(CAPABILITIES),
                "python": sys.version,
            }))
            return
        if path == "/api/projects" and method == "GET":
            _send(self, _json(_api_projects()))
            return
        if path == "/api/projects" and method == "POST":
            data = _read_json(self)
            _send(self, _api_project_create(data))
            return
        if path == "/api/llm/test" and method == "POST":
            _send(self, _json({"ok": True, "result": llm.test_connection()}))
            return

        m = re.match(r"^/api/projects/([^/]+)$", path)
        if m:
            pid = urllib.parse.unquote(m.group(1))
            if method == "DELETE":
                store.remove_project(pid)
                _send(self, _json({"ok": True}))
            elif method == "GET":
                p = store.get_project(pid)
                if not p:
                    _send(self, _err("项目不存在", 404))
                else:
                    p = dict(p)
                    if p.get("stats") is None and p.get("status") == "ready":
                        try:
                            p["stats"] = _compute_stats(pid)
                        except Exception:
                            pass
                    p["sidecar_exists"] = store.sidecar_path(pid).exists()
                    p["progress"] = _get_progress(pid)
                    _send(self, _json({"ok": True, "project": p}))
            else:
                _send(self, _err("method not allowed", 405))
            return

        m = API_ACTION_RE.match(path)
        if m:
            pid = urllib.parse.unquote(m.group(1))
            action = m.group(2)
            project = store.get_project(pid)
            if not project:
                _send(self, _err("项目不存在", 404))
                return
            if action == "git-hook":
                if method == "GET":
                    result = githook.status(project["root"])
                    result["queue"] = autosync.status(pid)
                    _send(self, _json({"ok": True, **result}))
                    return
                if method != "POST":
                    _send(self, _err("method not allowed", 405))
                    return
                data = _read_json(self)
                if not isinstance(data, dict):
                    _send(self, _err("请求体必须是 JSON 对象", 400))
                    return
                operation = data.get("do")
                try:
                    result = (githook.install(project["root"], pid) if operation == "install"
                              else githook.uninstall(project["root"]) if operation == "uninstall"
                              else None)
                    if result is None:
                        _send(self, _err("do 必须是 install 或 uninstall"))
                        return
                except ValueError as error:
                    _send(self, _err(str(error)))
                    return
                result["queue"] = autosync.status(pid)
                _send(self, _json({"ok": True, **result}))
            elif action == "git-branches":
                if method != "GET":
                    _send(self, _err("method not allowed", 405))
                    return
                _send(self, _json({"ok": True, **githook.branches(project["root"])}))
            elif action == "git-checkout":
                if method != "POST":
                    _send(self, _err("method not allowed", 405))
                    return
                data = _read_json(self)
                if not isinstance(data, dict):
                    _send(self, _err("请求体必须是 JSON 对象", 400))
                    return
                if _job_lock(pid).locked():
                    _send(self, _err("项目后台任务正在运行", 409))
                    return
                result = githook.checkout(
                    project["root"], data.get("branch"),
                    allow_dirty=bool(data.get("allow_dirty", False)),
                )
                if not result.get("ok"):
                    _send(self, _err(result.get("error", "Git 分支切换失败")))
                    return
                db_path = project.get("db") or str(store.codegraph_db(project["root"]))
                old_nodes = {}

                def checkout_sync(p, db=db_path):
                    nonlocal old_nodes
                    old_nodes = _node_snapshot(db)
                    _codegraph_cmd(p, "sync")

                _spawn(pid, [
                    ("sync", checkout_sync),
                    ("migrate", lambda p: _migrate_sidecar(pid, old_nodes)),
                    ("search-index", lambda p: _build_search_index(p, _log_p(pid))),
                    ("routes", lambda p: flow.rebuild_routes(pid, p, _log_p(pid))),
                ])
                _send(self, _json({"ok": True, **result}))
            elif action == "summary-all":
                if method != "POST":
                    _send(self, _err("method not allowed", 405))
                    return
                if not store.has_codegraph(project["root"]):
                    _send(self, _err("缺少 codegraph 索引", 400))
                    return
                data = _read_json(self)
                if not isinstance(data, dict):
                    _send(self, _err("请求体必须是 JSON 对象", 400))
                    return
                force = data.get("force", False)
                if not isinstance(force, bool):
                    _send(self, _err("force 必须是布尔值"))
                    return
                try:
                    started = _spawn_summary_all(pid, force=force)
                except RuntimeError as error:
                    _send(self, _err(str(error), 500))
                    return
                if not started:
                    _send(self, _err("批量解读已在运行", 409))
                    return
                _send(self, _json({"ok": True, "status": "summarizing"}))
            elif action == "summary-status":
                if method != "GET":
                    _send(self, _err("method not allowed", 405))
                    return
                _send(self, _json({"ok": True, "status": _summary_status(pid)}))
            elif action == "summary-stop":
                if method not in {"GET", "POST"}:
                    _send(self, _err("method not allowed", 405))
                    return
                _send(self, _json({
                    "ok": True, "stopped": _stop_summary_job(pid),
                }))
            elif action == "summary-covered":
                if method != "GET":
                    _send(self, _err("method not allowed", 405))
                    return
                if not store.has_codegraph(project["root"]):
                    _send(self, _err("缺少 codegraph 索引", 400))
                    return
                try:
                    limit = min(1000, max(1, int((qs.get("limit") or ["200"])[0])))
                except ValueError:
                    _send(self, _err("limit 必须是整数"))
                    return
                items = _summary_covered(pid, project, limit)
                _send(self, _json({"ok": True, "count": len(items), "items": items}))
            elif action == "ledger-queue":
                if method != "GET":
                    _send(self, _err("method not allowed", 405))
                    return
                _send(self, _json({"ok": True, "queue": autosync.status(pid)}))
            elif action == "ledger-consume":
                if method != "POST":
                    _send(self, _err("method not allowed", 405))
                    return
                data = _read_json(self)
                if not isinstance(data, dict):
                    _send(self, _err("请求体必须是 JSON 对象", 400))
                    return

                def process_hook(event):
                    if event["event"] == "post-commit" and event.get("sha"):
                        result = changeledger.ingest(
                            pid, project, scope="commit", ref=event["sha"]
                        )
                        sessionlog.ingest(pid, project, max_files=400)
                        result["attribution"] = sessionlog.attribute_change(
                            pid, project, result["set_id"]
                        )
                        result["attributed"] = result["attribution"]["ai"] \
                            + result["attribution"]["human"] + result["attribution"]["mixed"]
                        return result
                    return {"sync": _codegraph_cmd(project, "sync")}

                try:
                    limit = min(autosync.MAX_PENDING, max(1, int(data.get("limit", 20))))
                    result = autosync.consume(pid, process_hook, limit=limit)
                except (TypeError, ValueError) as error:
                    _send(self, _err(str(error)))
                    return
                _send(self, _json({"ok": True, **result}))
            elif action == "ledger-ingest":
                if method != "POST":
                    _send(self, _err("method not allowed", 405))
                    return
                data = _read_json(self)
                if not isinstance(data, dict):
                    _send(self, _err("请求体必须是 JSON 对象", 400))
                    return
                try:
                    result = changeledger.ingest(
                        pid, project, scope=data.get("scope", "working"), ref=data.get("ref")
                    )
                    sessionlog.ingest(pid, project, max_files=400)
                    result["attribution"] = sessionlog.attribute_change(
                        pid, project, result["set_id"], on_progress=_log_p(pid)
                    )
                    result["attributed"] = result["attribution"]["ai"] \
                        + result["attribution"]["human"] + result["attribution"]["mixed"]
                except ValueError as error:
                    _send(self, _err(str(error), 400))
                    return
                except RuntimeError as error:
                    _send(self, _err(str(error), 500))
                    return
                _send(self, _json({"ok": True, "result": result, **result}))
            elif action == "ledger-changes":
                if method != "GET":
                    _send(self, _err("method not allowed", 405))
                    return
                try:
                    limit = min(1000, max(1, int((qs.get("limit") or ["100"])[0])))
                    offset = max(0, int((qs.get("offset") or ["0"])[0]))
                except ValueError:
                    _send(self, _err("limit/offset 必须是整数"))
                    return
                result = changeledger.list_changes(
                    pid, set_id=(qs.get("set_id") or [None])[0],
                    file_path=(qs.get("file") or [None])[0],
                    change_type=(qs.get("type") or [None])[0],
                    limit=limit, offset=offset,
                )
                set_result = changeledger.list_sets(pid, limit=limit, offset=offset)
                response = {
                    **result, **set_result,
                    "unit_total": result["total"],
                }
                _send(self, _json({"ok": True, **response}))
            elif action == "ledger-change":
                if method != "GET":
                    _send(self, _err("method not allowed", 405))
                    return
                change_id = (qs.get("id") or [""])[0]
                if not change_id:
                    _send(self, _err("缺少参数：id"))
                    return
                result = changeledger.change_set_detail(pid, change_id)
                if result:
                    attributions = sessionlog.attribution_for_set(pid, change_id)
                    unit_count = sum(len(file_item["units"]) for file_item in result["files"])
                    attribution_stats = {
                        "ai": 0, "mixed": 0, "human": 0, "unknown": 0,
                    }
                    for file_item in result["files"]:
                        for unit in file_item["units"]:
                            unit["attribution"] = attributions.get(unit["id"])
                            if unit["attribution"]:
                                verdict = unit["attribution"]["verdict"]
                                if verdict in attribution_stats:
                                    attribution_stats[verdict] += 1
                            else:
                                attribution_stats["unknown"] += 1
                    if sum(attribution_stats.values()) < unit_count:
                        attribution_stats["unknown"] += (
                            unit_count - sum(attribution_stats.values())
                        )
                    result["attribution_stats"] = attribution_stats
                    _send(self, _json({"ok": True, "change": result}))
                    return
                result = changeledger.get_change(pid, change_id)
                if not result:
                    _send(self, _err("变更单元不存在", 404))
                    return
                attributions = sessionlog.attribution_for_set(
                    pid, result["change_set_id"]
                )
                result["attribution"] = attributions.get(result["id"])
                _send(self, _json({"ok": True, "change": result}))
            elif action == "ledger-node":
                if method != "GET":
                    _send(self, _err("method not allowed", 405))
                    return
                node_id = (qs.get("node") or [""])[0] or None
                stable_key = (qs.get("key") or [""])[0] or None
                if not node_id and not stable_key:
                    _send(self, _err("缺少参数：node 或 key"))
                    return
                try:
                    limit = min(500, max(1, int((qs.get("limit") or ["100"])[0])))
                    result = changeledger.node_history(
                        pid, project, node_id=node_id, stable_key=stable_key, limit=limit,
                    )
                except ValueError as error:
                    _send(self, _err(str(error)))
                    return
                if result is None:
                    _send(self, _err("符号历史不存在", 404))
                    return
                _send(self, _json({"ok": True, **result}))
            elif action == "ledger-agents":
                if method == "GET":
                    try:
                        limit = min(1000, max(1, int((qs.get("limit") or ["200"])[0])))
                    except ValueError:
                        _send(self, _err("limit 必须是整数"))
                        return
                    session_id = (qs.get("session_id") or [""])[0]
                    detail_result = (sessionlog.session_detail(pid, session_id, limit)
                                     if session_id else None)
                    _send(self, _json({
                        "ok": True, "available": agents.available(),
                        "summary": sessionlog.sessions_summary(pid),
                        "timeline": sessionlog.timeline(pid, limit),
                        "session": detail_result,
                    }))
                    return
                if method != "POST":
                    _send(self, _err("method not allowed", 405))
                    return
                data = _read_json(self)
                if not isinstance(data, dict):
                    _send(self, _err("请求体必须是 JSON 对象", 400))
                    return
                try:
                    result = sessionlog.ingest(
                        pid, project, on_progress=_log_p(pid),
                        force=bool(data.get("force")),
                        max_files=int(data.get("limit", 400)),
                        agents_list=data.get("agents"),
                    )
                except (TypeError, ValueError, RuntimeError) as error:
                    _send(self, _err(str(error)))
                    return
                _send(self, _json({"ok": True, **result}))
            elif action == "ledger-attribute":
                if method != "POST":
                    _send(self, _err("method not allowed", 405))
                    return
                data = _read_json(self)
                if not isinstance(data, dict):
                    _send(self, _err("请求体必须是 JSON 对象", 400))
                    return
                try:
                    summary = sessionlog.ingest(
                        pid, project, on_progress=_log_p(pid),
                        force=bool(data.get("force")),
                        max_files=int(data.get("limit", 400)),
                        agents_list=data.get("agents"),
                    ) if data.get("sync", True) else {
                        "summary": sessionlog.sessions_summary(pid),
                    }
                    results = sessionlog.attribute_all(
                        pid, project, on_progress=_log_p(pid),
                        limit=int(data.get("limit", 50)),
                    )
                except (TypeError, ValueError, RuntimeError) as error:
                    _send(self, _err(str(error)))
                    return
                totals = {"units": 0, "ai": 0, "human": 0, "mixed": 0, "unknown": 0}
                for item in results:
                    for key in totals:
                        totals[key] += item.get(key, 0)
                _send(self, _json({"ok": True, "result": {
                    "sessions": summary["summary"]["sessions"],
                    "files": summary["summary"]["files"],
                    "edits": summary["summary"]["edits"],
                    "attributed": sessionlog.attribution_summary(pid),
                    "attribution": totals if results else None,
                }}))
            elif action == "ledger-timeline":
                if method != "GET":
                    _send(self, _err("method not allowed", 405))
                    return
                try:
                    limit = min(1000, max(1, int((qs.get("limit") or ["200"])[0])))
                except ValueError:
                    _send(self, _err("limit 必须是整数"))
                    return
                items = sessionlog.timeline_events(pid, limit)
                _send(self, _json({"ok": True, "count": len(items), "items": items,
                                   "sessions": sessionlog.sessions_summary(pid)}))
            elif action == "ledger-session":
                if method != "GET":
                    _send(self, _err("method not allowed", 405))
                    return
                session_id = (qs.get("id") or qs.get("session_id") or [""])[0]
                if not session_id:
                    _send(self, _err("缺少参数：id"))
                    return
                try:
                    result = sessionlog.session_detail(
                        pid, session_id, int((qs.get("limit") or ["200"])[0])
                    )
                except ValueError as error:
                    _send(self, _err(str(error)))
                    return
                if result is None:
                    _send(self, _err("会话不存在", 404))
                    return
                _send(self, _json({"ok": True, **result}))
            elif action == "ledger-sessions":
                if method != "GET":
                    _send(self, _err("method not allowed", 405))
                    return
                _send(self, _json({
                    "ok": True, "summary": sessionlog.sessions_summary(pid),
                }))
            elif action == "ledger-evidence":
                if method != "GET":
                    _send(self, _err("method not allowed", 405))
                    return
                evidence_id = (qs.get("id") or [""])[0]
                if not evidence_id:
                    _send(self, _err("缺少参数：id"))
                    return
                found = None
                for change_set in changeledger.stats(pid)["sets"]:
                    story = storyline.build_change(pid, project, change_set["id"])
                    if story:
                        found = next((item for item in story["evidence"]
                                      if item["id"] == evidence_id), None)
                    if found:
                        break
                if found is None:
                    _send(self, _err("证据不存在", 404))
                    return
                detail_result = _evidence_detail(project, found)
                _send(self, _json({"ok": True, "evidence": found, "detail": detail_result}))
            elif action == "ledger-stats":
                if method != "GET":
                    _send(self, _err("method not allowed", 405))
                    return
                result = changeledger.stats(pid, (qs.get("set_id") or [None])[0])
                _send(self, _json({
                    "ok": True, **result,
                    "stats": {
                        "sets": result["set_count"], "units": result["units"],
                        "behavior_units": result["behavior_units"],
                        "last_ingested": result["last_ingested"],
                    },
                }))
            elif action in {"ledger-storyline", "ledger-brief"}:
                if method != "GET":
                    _send(self, _err("method not allowed", 405))
                    return
                set_id = (qs.get("change") or [""])[0]
                if not set_id:
                    _send(self, _err("缺少参数：change"))
                    return
                tier = (qs.get("tier") or ["3m"])[0]
                try:
                    story = storyline.build_change(pid, project, set_id, tier=tier)
                    if not story:
                        _send(self, _err("变更集不存在", 404))
                        return
                    if action == "ledger-storyline":
                        _send(self, _json({"ok": True, "storyline": story}))
                        return
                    result = brief.render_change(
                        pid, story, tier=tier,
                        force=(qs.get("force") or ["0"])[0].lower() in {"1", "true", "yes"},
                    )
                    if (qs.get("polish") or ["0"])[0].lower() in {"1", "true", "yes"}:
                        result["polish_skipped"] = (
                            "仅本地模板叙事已启用；未调用外部模型或发送项目数据。"
                        )
                except ValueError as error:
                    _send(self, _err(str(error)))
                    return
                _send(self, _json({
                    "ok": True, "brief": result,
                    "generated_by": result.get("generated_by", "template"),
                }))
            elif action == "ledger-quiz":
                set_id = (qs.get("set") or [""])[0]
                if not set_id:
                    _send(self, _err("缺少参数：set"))
                    return
                try:
                    result = ledger_quiz.build_quiz(
                        pid, set_id, count=int((qs.get("count") or ["8"])[0]),
                        types=(qs.get("type") or [None])[0],
                        seed=(qs.get("seed") or [None])[0],
                    )
                except (TypeError, ValueError) as error:
                    _send(self, _err(str(error)))
                    return
                for question in result["questions"]:
                    question.pop("answer", None)
                    question.pop("explain", None)
                _send(self, _json({"ok": True, **result}))
            elif action == "ledger-quiz-grade":
                if method != "POST":
                    _send(self, _err("method not allowed", 405))
                    return
                data = _read_json(self)
                if not isinstance(data, dict):
                    _send(self, _err("请求体必须是 JSON 对象", 400))
                    return
                try:
                    result = ledger_quiz.grade(
                        pid, data.get("set_id"), data.get("question_id"), data.get("picked")
                    )
                except ValueError as error:
                    _send(self, _err(str(error)))
                    return
                _send(self, _json({"ok": True, **result}))
            elif action == "ledger-quiz-progress":
                set_id = (qs.get("set") or [""])[0]
                if not set_id:
                    _send(self, _err("缺少参数：set"))
                    return
                _send(self, _json({
                    "ok": True, "progress": ledger_quiz.progress(pid, set_id),
                }))
            elif action == "ledger-export":
                if method != "GET":
                    _send(self, _err("method not allowed", 405))
                    return
                set_id = (qs.get("id") or [""])[0]
                if not set_id:
                    _send(self, _err("缺少参数：id"))
                    return
                sections = (qs.get("sections") or [None])[0]
                try:
                    result = ledgerdoc.build(
                        pid, project, set_id,
                        sections=sections.split(",") if sections else None,
                        include_brief=(qs.get("brief") or ["0"])[0].lower()
                        in {"1", "true", "yes"},
                        include_quiz=(qs.get("quiz") or ["0"])[0].lower()
                        in {"1", "true", "yes"},
                        tier=(qs.get("tier") or ["3m"])[0],
                    )
                except ValueError as error:
                    _send(self, _err(str(error)))
                    return
                if not result:
                    _send(self, _err("变更集不存在", 404))
                    return
                _send(self, _json({
                    "ok": True, "markdown": result["markdown"],
                    "filename": ledgerdoc.filename(set_id, result["subject"]),
                    "meta": {key: value for key, value in result.items() if key != "markdown"},
                }))
            elif action == "ledger-verify":
                if method == "GET":
                    scope = (qs.get("scope") or ["change"])[0]
                    scope_id = (qs.get("scope_id") or [""])[0]
                    result = ledger_verify.last_run(pid, scope, scope_id)
                    if not result:
                        _send(self, _err("尚无验证记录", 404))
                        return
                    _send(self, _json({"ok": True, "result": result}))
                    return
                if method != "POST":
                    _send(self, _err("method not allowed", 405))
                    return
                data = _read_json(self)
                if not isinstance(data, dict):
                    _send(self, _err("请求体必须是 JSON 对象", 400))
                    return
                try:
                    result = ledger_verify.verify(
                        pid, project, scope=data.get("scope", "change"),
                        scope_id=data.get("scope_id"), files=data.get("files"),
                        run=bool(data.get("run", False)),
                        timeout=data.get("timeout", ledger_verify.DEFAULT_TIMEOUT),
                        depth=data.get("depth", 5),
                    )
                except (TypeError, ValueError) as error:
                    _send(self, _err(str(error)))
                    return
                except RuntimeError as error:
                    _send(self, _err(str(error), 500))
                    return
                _send(self, _json({"ok": True, "result": result}))
            elif action == "git-archaeology":
                if method != "GET":
                    _send(self, _err("method not allowed", 405))
                    return
                try:
                    max_commits = min(2000, max(1, int((qs.get("max_commits") or ["800"])[0])))
                except ValueError:
                    _send(self, _err("max_commits 必须是整数"))
                    return
                _send(self, _json({"ok": True,
                                   "archaeology": topics.git_archaeology(project, max_commits)}))
            elif action == "git-file-history":
                if method != "GET":
                    _send(self, _err("method not allowed", 405))
                    return
                file_path = (qs.get("file") or [""])[0]
                if not file_path:
                    _send(self, _err("缺少参数：file"))
                    return
                try:
                    max_commits = min(100, max(1, int((qs.get("max_commits") or ["30"])[0])))
                except ValueError:
                    _send(self, _err("max_commits 必须是整数"))
                    return
                try:
                    result = topics.git_file_history(
                        project, file_path, max_commits=max_commits,
                        explain=(qs.get("explain") or ["0"])[0].lower() in {"1", "true", "yes"},
                        force=(qs.get("force") or ["0"])[0].lower() in {"1", "true", "yes"},
                    )
                except ValueError as error:
                    _send(self, _err(str(error)))
                    return
                _send(self, _json({"ok": True, "history": result}))
            elif action == "git-commit":
                if method != "GET":
                    _send(self, _err("method not allowed", 405))
                    return
                sha = (qs.get("sha") or [""])[0]
                if not sha:
                    _send(self, _err("缺少参数：sha"))
                    return
                try:
                    result = topics.git_commit(project, sha)
                except ValueError as error:
                    _send(self, _err(str(error)))
                    return
                _send(self, _json({"ok": True, "commit": result}))
            elif action == "git-file-diff":
                if method != "GET":
                    _send(self, _err("method not allowed", 405))
                    return
                sha = (qs.get("sha") or [""])[0]
                file_path = (qs.get("file") or [""])[0]
                if not sha or not file_path:
                    _send(self, _err("缺少参数：sha / file"))
                    return
                old_path = (qs.get("old_path") or [""])[0] or None
                try:
                    result = topics.git_file_diff(
                        project, sha, file_path, old_path=old_path,
                    )
                except ValueError as error:
                    _send(self, _err(str(error)))
                    return
                _send(self, _json({"ok": True, "diff": result}))
            elif action == "chat":
                if method != "POST":
                    _send(self, _err("method not allowed", 405))
                    return
                data = _read_json(self)
                if not isinstance(data, dict):
                    _send(self, _err("请求体必须是 JSON 对象", 400))
                    return
                try:
                    result = chat.answer(
                        pid, project, data.get("question"),
                        session_id=data.get("session_id"),
                        node_id=data.get("node_id"),
                        references=data.get("references"),
                    )
                except ValueError as e:
                    _send(self, _err(str(e), 400))
                    return
                _send(self, _json({"ok": True, **result}))
            elif action == "chat-clear":
                if method != "POST":
                    _send(self, _err("method not allowed", 405))
                    return
                chat.clear_sessions(pid)
                chat.clear_memory(pid)
                _send(self, _json({"ok": True}))
            elif action == "chat-memory":
                if method != "GET":
                    _send(self, _err("method not allowed", 405))
                    return
                try:
                    limit = min(50, max(1, int((qs.get("limit") or ["8"])[0])))
                except ValueError:
                    limit = 8
                _send(self, _json({"ok": True, **chat.memory_stats(pid),
                                   "recent": chat.recent_memories(pid, limit)}))
            elif action == "chat-memory-clear":
                if method != "POST":
                    _send(self, _err("method not allowed", 405))
                    return
                chat.clear_memory(pid)
                _send(self, _json({"ok": True}))
            elif action == "flow-annotate":
                if method != "POST":
                    _send(self, _err("method not allowed", 405))
                    return
                data = _read_json(self)
                if not isinstance(data, dict):
                    _send(self, _err("请求体必须是 JSON 对象", 400))
                    return
                node_id = data.get("node")
                route_id = data.get("route")
                view_kind = data.get("view_kind") or "flow"
                if not node_id and not route_id:
                    _send(self, _err("缺少参数：node 或 route"))
                    return
                if view_kind not in {"flow", "mindmap"}:
                    _send(self, _err("view_kind 必须是 flow 或 mindmap"))
                    return
                if not store.has_codegraph(project["root"]):
                    _send(self, _err("缺少 codegraph 索引", 400))
                    return
                try:
                    depth = min(6, max(0, int(data.get("depth", 3))))
                except (TypeError, ValueError):
                    _send(self, _err("depth 必须是整数"))
                    return
                skeleton = flow.build_flow(project, node_id=node_id, route_id=route_id,
                                           depth=depth) if view_kind == "flow" else flow.build_mindmap(
                                               project, node_id=node_id, route_id=route_id, depth=depth)
                if skeleton.get("error"):
                    _send(self, _err(skeleton["error"], 404))
                    return
                result = llm.annotate_graph(pid, skeleton, view_kind, depth,
                                            force=bool(data.get("force")))
                response = {"ok": True, "result": result}
                if result.get("error"):
                    response["warning"] = result["error"]
                _send(self, _json(response))
            elif action == "knowledge":
                node_id = (qs.get("node") or [""])[0]
                if not node_id:
                    _send(self, _err("缺少参数：node"))
                    return
                view_kind = (qs.get("view_kind") or [None])[0]
                depth_value = (qs.get("depth") or [None])[0]
                try:
                    depth = int(depth_value) if depth_value is not None else None
                except ValueError:
                    _send(self, _err("depth 必须是整数"))
                    return
                _send(self, _json({
                    "ok": True, **llm.knowledge_for(pid, node_id, view_kind, depth)
                }))
            elif action == "knowledge-map":
                if (qs.get("rebuild") or ["0"])[0] == "1":
                    concepts.rebuild(pid)
                try:
                    limit = min(1000, max(1, int((qs.get("limit") or ["200"])[0])))
                except ValueError:
                    _send(self, _err("limit 必须是整数"))
                    return
                graph_data = concepts.related_graph(pid, limit=limit)
                _send(self, _json({"ok": True, "graph": graph_data}))
            elif action == "concepts":
                try:
                    limit = min(1000, max(1, int((qs.get("limit") or ["500"])[0])))
                    offset = max(0, int((qs.get("offset") or ["0"])[0]))
                except ValueError:
                    _send(self, _err("limit/offset 必须是整数"))
                    return
                result = concepts.list_concepts(
                    pid, q=(qs.get("q") or [None])[0],
                    category=(qs.get("category") or [None])[0],
                    level=(qs.get("level") or [None])[0],
                    sort=(qs.get("sort") or ["ref_count"])[0],
                    order=(qs.get("order") or ["desc"])[0],
                    limit=limit, offset=offset,
                )
                _send(self, _json({"ok": True, **result}))
            elif action == "concept":
                concept_id = (qs.get("id") or [""])[0]
                if not concept_id:
                    _send(self, _err("缺少参数：id"))
                    return
                item = concepts.concept_detail(pid, concept_id)
                if not item:
                    _send(self, _err("概念不存在", 404))
                    return
                _send(self, _json({"ok": True, "concept": item}))
            elif action == "learning-path":
                try:
                    limit = min(2000, max(1, int((qs.get("limit") or ["300"])[0])))
                    result = learning.learning_path(
                        pid, category=(qs.get("category") or [None])[0],
                        limit=limit, mode=(qs.get("mode") or ["unit"])[0],
                    )
                except ValueError as error:
                    _send(self, _err(str(error)))
                    return
                _send(self, _json({"ok": True, **result}))
            elif action == "quiz":
                if method not in {"GET", "POST"}:
                    _send(self, _err("method not allowed", 405))
                    return
                data = _read_json(self) if method == "POST" else {}
                if not isinstance(data, dict):
                    _send(self, _err("请求体必须是 JSON 对象", 400))
                    return
                try:
                    count = min(60, max(0, int(data.get(
                        "count", (qs.get("count") or ["10"])[0]
                    ))))
                    seed_value = data.get("seed", (qs.get("seed") or [None])[0])
                    result = learning.build_quiz(
                        pid, count=count, types=data.get("types", (qs.get("types") or [None])[0]),
                        category=data.get("category", (qs.get("category") or [None])[0]),
                        seed=seed_value,
                        only=data.get("only", (qs.get("only") or [None])[0]),
                    )
                except (TypeError, ValueError) as error:
                    _send(self, _err(str(error) or "quiz 参数无效"))
                    return
                _send(self, _json({"ok": True, **result}))
            elif action == "review":
                try:
                    limit = min(1000, max(1, int((qs.get("limit") or ["100"])[0])))
                except ValueError:
                    _send(self, _err("limit 必须是整数"))
                    return
                include_new = (qs.get("include_new") or ["1"])[0].lower() not in {"0", "false", "no"}
                result = learning.review_queue(
                    pid, limit=limit, include_new=include_new,
                    category=(qs.get("category") or [None])[0],
                )
                _send(self, _json({"ok": True, **result}))
            elif action == "review-grade":
                if method != "POST":
                    _send(self, _err("method not allowed", 405))
                    return
                data = _read_json(self)
                if not isinstance(data, dict):
                    _send(self, _err("请求体必须是 JSON 对象", 400))
                    return
                grade_value = data.get("grade")
                if isinstance(grade_value, bool) or not isinstance(grade_value, (int, str)):
                    _send(self, _err("grade 必须是 1、3、4 或 5"))
                    return
                try:
                    state = learning.review_grade(
                        pid, data.get("concept") or "", int(grade_value)
                    )
                except (TypeError, ValueError) as error:
                    _send(self, _err(str(error)))
                    return
                _send(self, _json({"ok": True, "state": state}))
            elif action == "review-history":
                try:
                    limit = min(500, max(1, int((qs.get("limit") or ["50"])[0])))
                except ValueError:
                    _send(self, _err("limit 必须是整数"))
                    return
                _send(self, _json({"ok": True, "history": learning.review_history(pid, limit)}))
            elif action == "learn-units":
                try:
                    limit = min(1000, max(1, int((qs.get("limit") or ["100"])[0])))
                    offset = max(0, int((qs.get("offset") or ["0"])[0]))
                except ValueError:
                    _send(self, _err("limit/offset 必须是整数"))
                    return
                result = learn_units.list_units(
                    pid, q=(qs.get("q") or [None])[0],
                    kind=(qs.get("kind") or [None])[0],
                    module=(qs.get("module") or [None])[0],
                    level=(qs.get("level") or [None])[0],
                    noise=(qs.get("noise") or ["0"])[0].lower() in {"1", "true", "yes"},
                    boiler=(qs.get("boiler") or ["0"])[0].lower() in {"1", "true", "yes"},
                    limit=limit, offset=offset,
                )
                _send(self, _json({"ok": True, **result}))
            elif action == "learn-build":
                if method != "POST":
                    _send(self, _err("method not allowed", 405))
                    return
                data = _read_json(self)
                if not isinstance(data, dict):
                    _send(self, _err("请求体必须是 JSON 对象", 400))
                    return
                try:
                    result = learn_units.build(
                        pid, project, force=bool(data.get("force")),
                        kinds=data.get("kinds"),
                    )
                except (ValueError, OSError) as error:
                    _send(self, _err(str(error), 400))
                    return
                _send(self, _json({"ok": True, "stats": result}))
            elif action == "learn-unit":
                unit_id = (qs.get("id") or [""])[0]
                if not unit_id:
                    _send(self, _err("缺少参数：id"))
                    return
                unit = learn_units.unit_detail(pid, unit_id)
                if not unit:
                    _send(self, _err("学习单元不存在", 404))
                    return
                _send(self, _json({"ok": True, "unit": unit}))
            elif action == "learn-coverage":
                _send(self, _json({"ok": True, "coverage": learn_units.coverage(pid)}))
            elif action == "learn-retell":
                if method != "POST":
                    _send(self, _err("method not allowed", 405))
                    return
                data = _read_json(self)
                if not isinstance(data, dict):
                    _send(self, _err("请求体必须是 JSON 对象", 400))
                    return
                unit_id, text = data.get("unit_id"), data.get("text")
                if not isinstance(unit_id, str) or not unit_id.strip():
                    _send(self, _err("unit_id 必须是非空字符串"))
                    return
                if not isinstance(text, str) or not text.strip():
                    _send(self, _err("text 必须是非空字符串"))
                    return
                unit = learn_units.unit_detail(pid, unit_id)
                if not unit:
                    _send(self, _err("学习单元不存在", 404))
                    return
                result = learn_units.retell_score(unit, text)
                record = learn_units.retell_record(pid, unit_id, text, result)
                _send(self, _json({"ok": True, "unit_id": unit_id, "result": result,
                                   "record": record}))
            elif action == "learn-retell-stats":
                unit_id = (qs.get("unit_id") or [None])[0]
                _send(self, _json({"ok": True, **learn_units.retell_stats(pid, unit_id)}))
            elif action == "learn-bank":
                try:
                    limit = min(1000, max(1, int((qs.get("limit") or ["100"])[0])))
                    offset = max(0, int((qs.get("offset") or ["0"])[0]))
                except ValueError:
                    _send(self, _err("limit/offset 必须是整数"))
                    return
                result = learn_bank.list_questions(
                    pid, unit_id=(qs.get("unit_id") or [None])[0],
                    qtype=(qs.get("qtype") or [None])[0],
                    difficulty=(qs.get("difficulty") or [None])[0],
                    limit=limit, offset=offset,
                )
                _send(self, _json({"ok": True, **result}))
            elif action == "learn-bank-build":
                if method != "POST":
                    _send(self, _err("method not allowed", 405))
                    return
                data = _read_json(self)
                if not isinstance(data, dict):
                    _send(self, _err("请求体必须是 JSON 对象", 400))
                    return
                try:
                    result = learn_bank.build(
                        pid, force=bool(data.get("force", False)),
                        unit_ids=data.get("unit_ids"), kinds=data.get("kinds"),
                        qtypes=data.get("qtypes"), limit=data.get("limit"),
                        include_boiler=bool(data.get("include_boiler", False)),
                        on_progress=_log_p(pid),
                    )
                except (TypeError, ValueError) as error:
                    _send(self, _err(str(error), 400))
                    return
                _send(self, _json({"ok": True, "stats": result}))
            elif action == "learn-bank-health":
                _send(self, _json({"ok": True, "health": learn_bank.health(pid)}))
            elif action == "learn-bank-q":
                question_id = (qs.get("id") or [""])[0]
                if not question_id:
                    _send(self, _err("缺少参数：id"))
                    return
                result = learn_bank.question(pid, question_id)
                if not result:
                    _send(self, _err("题目不存在", 404))
                    return
                _send(self, _json({"ok": True, "question": result}))
            elif action == "learn-session":
                if method != "POST":
                    _send(self, _err("method not allowed", 405))
                    return
                data = _read_json(self)
                if not isinstance(data, dict):
                    _send(self, _err("请求体必须是 JSON 对象", 400))
                    return
                try:
                    result = learn_session.start_session(
                        pid, n=data.get("n", 10), mode=data.get("mode", "mixed"),
                        seed=data.get("seed"), qtypes=data.get("qtypes"),
                        unit_ids=data.get("unit_ids"), question_ids=data.get("question_ids"),
                        include_boiler=bool(data.get("include_boiler", False)),
                    )
                except (TypeError, ValueError) as error:
                    _send(self, _err(str(error)))
                    return
                _send(self, _json({"ok": True, **result}))
            elif action == "learn-session-get":
                session_id = (qs.get("session_id") or [""])[0]
                if not session_id:
                    _send(self, _err("缺少参数：session_id"))
                    return
                result = learn_session.get_session(pid, session_id)
                if not result:
                    _send(self, _err("练习会话不存在", 404))
                    return
                _send(self, _json({"ok": True, **result}))
            elif action == "learn-answer":
                if method != "POST":
                    _send(self, _err("method not allowed", 405))
                    return
                data = _read_json(self)
                if not isinstance(data, dict):
                    _send(self, _err("请求体必须是 JSON 对象", 400))
                    return
                try:
                    result = learn_session.answer(
                        pid, data.get("session_id"), data.get("question_id"),
                        occurrence=data.get("occurrence", 1),
                        picked=data.get("picked", -1), latency_ms=data.get("latency_ms"),
                    )
                except (TypeError, ValueError) as error:
                    _send(self, _err(str(error)))
                    return
                _send(self, _json({"ok": True, **result}))
            elif action == "learn-wrongbook":
                try:
                    limit = min(1000, max(1, int((qs.get("limit") or ["100"])[0])))
                    offset = max(0, int((qs.get("offset") or ["0"])[0]))
                except ValueError:
                    _send(self, _err("limit/offset 必须是整数"))
                    return
                result = learn_session.wrongbook(
                    pid, status=(qs.get("status") or ["active"])[0],
                    limit=limit, offset=offset,
                )
                _send(self, _json({"ok": True, **result}))
            elif action == "learn-wrongbook-reset":
                if method != "POST":
                    _send(self, _err("method not allowed", 405))
                    return
                data = _read_json(self)
                if not isinstance(data, dict):
                    _send(self, _err("请求体必须是 JSON 对象", 400))
                    return
                try:
                    result = learn_session.reset_wrongbook(
                        pid, question_id=data.get("question_id"),
                        all_=bool(data.get("all", False)),
                    )
                except ValueError as error:
                    _send(self, _err(str(error)))
                    return
                _send(self, _json({"ok": True, "reset": result}))
            elif action == "learn-practice-stats":
                _send(self, _json({"ok": True, "stats": learn_session.practice_stats(pid)}))
            elif action == "api-table":
                if not store.has_codegraph(project["root"]):
                    _send(self, _err("缺少 codegraph 索引", 400))
                    return
                try:
                    limit = min(1000, max(1, int((qs.get("limit") or ["600"])[0])))
                except ValueError:
                    _send(self, _err("limit 必须是整数"))
                    return
                with_params = (qs.get("with_params") or ["0"])[0].lower() in {"1", "true", "yes"}
                result = topics.api_table(pid, project, limit=limit, with_params=with_params)
                _send(self, _json({"ok": True, "table": result}))
            elif action == "architecture":
                if not store.has_codegraph(project["root"]):
                    _send(self, _err("缺少 codegraph 索引", 400))
                    return
                try:
                    limit = min(2000, max(1, int((qs.get("limit") or ["1200"])[0])))
                except ValueError:
                    _send(self, _err("limit 必须是整数"))
                    return
                result = topics.architecture(project, limit=limit)
                _send(self, _json({"ok": True, "architecture": result}))
            elif action == "er":
                if not store.has_codegraph(project["root"]):
                    _send(self, _err("缺少 codegraph 索引", 400))
                    return
                try:
                    limit = min(600, max(1, int((qs.get("limit") or ["300"])[0])))
                except ValueError:
                    _send(self, _err("limit 必须是整数"))
                    return
                result = topics.er_diagram(project, limit=limit)
                _send(self, _json({"ok": True, "er": result}))
            elif action == "config-switches":
                if not store.has_codegraph(project["root"]):
                    _send(self, _err("缺少 codegraph 索引", 400))
                    return
                result = topics.config_switches(project)
                _send(self, _json({"ok": True, "config": result}))
            elif action == "middlewares":
                if not store.has_codegraph(project["root"]):
                    _send(self, _err("缺少 codegraph 索引", 400))
                    return
                result = topics.middlewares(project)
                _send(self, _json({"ok": True, "middleware": result}))
            elif action == "faq":
                if not store.has_codegraph(project["root"]):
                    _send(self, _err("缺少 codegraph 索引", 400))
                    return
                _send(self, _json({"ok": True, "faq": topics.faq(pid, project)}))
            elif action == "manual":
                if not store.has_codegraph(project["root"]):
                    _send(self, _err("缺少 codegraph 索引", 400))
                    return
                sections = (qs.get("sections") or [None])[0]
                detail_level = (qs.get("detail") or ["full"])[0]
                try:
                    result = topics.manual(pid, project, sections=sections, detail=detail_level)
                except ValueError as error:
                    _send(self, _err(str(error)))
                    return
                _send(self, _json({"ok": True, "manual": result}))
            elif action == "sync":
                db_path = project.get("db") or str(store.codegraph_db(project["root"]))
                first_stage = "sync" if store.has_codegraph(project["root"]) else "init"
                old_nodes = {}

                def sync_step(p, stage=first_stage, db=db_path):
                    nonlocal old_nodes
                    old_nodes = _node_snapshot(db)
                    _codegraph_cmd(p, stage)

                _spawn(pid, [(first_stage, sync_step),
                             ("migrate", lambda p: _migrate_sidecar(pid, old_nodes)),
                             ("search-index", lambda p: _build_search_index(p, _log_p(pid))),
                             ("routes", lambda p: flow.rebuild_routes(pid, p, _log_p(pid)))])
                _send(self, _json({"ok": True, "status": "indexing"}))
            elif action == "reindex":
                db_path = project.get("db") or str(store.codegraph_db(project["root"]))
                old_nodes = {}

                def index_step(p, db=db_path):
                    nonlocal old_nodes
                    old_nodes = _node_snapshot(db)
                    _codegraph_cmd(p, "index")

                _spawn(pid, [("index", index_step),
                             ("migrate", lambda p: _migrate_sidecar(pid, old_nodes)),
                             ("search-index", lambda p: _build_search_index(p, _log_p(pid))),
                             ("routes", lambda p: flow.rebuild_routes(pid, p, _log_p(pid)))])
                _send(self, _json({"ok": True, "status": "indexing"}))
            elif action == "build-search":
                _spawn(pid, [("search-index", lambda p: _build_search_index(p, _log_p(pid)))])
                _send(self, _json({"ok": True, "status": "building"}))
            elif action == "stats":
                _send(self, _json({"ok": True, "stats": _compute_stats(pid)}))
            elif action == "overview":
                if not store.has_codegraph(project["root"]):
                    _send(self, _err("缺少 codegraph 索引", 400))
                    return
                try:
                    max_nodes = min(1500, max(1, int((qs.get("max_nodes") or ["250"])[0])))
                except ValueError:
                    _send(self, _err("max_nodes 必须是整数"))
                    return
                kinds = [item.strip() for item in (qs.get("kinds") or [""])[0].split(",")
                         if item.strip()]
                q = (qs.get("q") or [""])[0].strip()
                g = graph.overview(project["db"], max_nodes=max_nodes,
                                   kinds=kinds or None, q=q or None)
                _send(self, _json({"ok": True, "graph": g}))
            elif action == "search":
                q = (qs.get("q") or [""])[0]
                limit = int((qs.get("limit") or ["50"])[0])
                if not q.strip():
                    _send(self, _json({"ok": True, "results": []}))
                    return
                if not store.sidecar_path(pid).exists():
                    _send(self, _err("检索索引尚未构建，请先点「同步」或「重新索引」", 400))
                    return
                results = search.search(pid, q, limit=limit)
                _send(self, _json({"ok": True, "query": q, "count": len(results), "results": results}))
            elif action == "search-graph":
                if method != "GET":
                    _send(self, _err("method not allowed", 405))
                    return
                q = (qs.get("q") or [""])[0].strip()
                scope = (qs.get("scope") or ["project"])[0]
                scope_mode = {
                    "all": "project", "graph": "current", "visible": "current",
                }.get(scope, scope)
                if scope_mode not in {"project", "current", "related"}:
                    _send(self, _err(
                        "scope 必须是 project/all、current/graph/visible 或 related"
                    ))
                    return
                try:
                    limit = min(200, max(1, int((qs.get("limit") or ["50"])[0])))
                    depth = min(6, max(0, int((qs.get("depth") or ["3"])[0])))
                except ValueError:
                    _send(self, _err("limit/depth 必须是整数"))
                    return
                ids = list(dict.fromkeys(
                    item.strip() for item in (qs.get("ids") or [""])[0].split(",")
                    if item.strip()
                ))
                roots = list(dict.fromkeys(
                    item.strip() for item in (qs.get("roots") or [""])[0].split(",")
                    if item.strip()
                ))
                if len(ids) > 500 or len(roots) > 50:
                    _send(self, _err("ids 最多 500 项，roots 最多 50 项"))
                    return
                if scope_mode == "current" and not ids and not roots:
                    _send(self, _err("scope=current 时必须提供 ids 或 roots"))
                    return
                if scope_mode == "related" and not roots:
                    _send(self, _err("scope=related 时必须提供 roots"))
                    return
                if not store.has_codegraph(project["root"]):
                    _send(self, _err("缺少 codegraph 索引", 400))
                    return
                if not store.sidecar_path(pid).exists():
                    _send(self, _err("检索索引尚未构建，请先点「同步」或「重新索引」", 400))
                    return
                try:
                    found = search.search_in_graph(
                        pid, q, scope=scope_mode, limit=limit,
                        include_ids=ids, roots=roots, depth=depth,
                    )
                except ValueError as error:
                    _send(self, _err(str(error), 400))
                    return
                found["scope"] = scope
                _send(self, _json({"ok": True, **found}))
            elif action == "graph":
                if not store.has_codegraph(project["root"]):
                    _send(self, _err("缺少 codegraph 索引", 400))
                    return
                seed_ids = []
                node = (qs.get("node") or [""])[0]
                query = (qs.get("query") or [""])[0]
                depth = int((qs.get("depth") or ["1"])[0])
                max_nodes = min(int((qs.get("max_nodes") or ["300"])[0]), 800)
                if node:
                    seed_ids = [urllib.parse.unquote(node)]
                elif query:
                    if store.sidecar_path(pid).exists():
                        res = search.search(pid, query, limit=8)
                        seed_ids = [r["id"] for r in res]
                    else:
                        # 无检索侧车：退化为按名称/文件匹配全部节点取种子
                        _, items = _list_nodes(project["db"], q=query, limit=8)
                        seed_ids = [r["id"] for r in items]
                    if not seed_ids:
                        _send(self, _json({"ok": True, "graph": {"nodes": [], "edges": [], "truncated": False,
                                                                  "stats": {"nodes": 0, "edges": 0}}, "seeds": []}))
                        return
                else:
                    _send(self, _err("缺少参数：node 或 query", 400))
                    return
                g = graph.subgraph(project["db"], seed_ids, depth=depth, max_nodes=max_nodes)
                _send(self, _json({"ok": True, "graph": g, "seeds": seed_ids}))
            elif action == "nodes":
                if not store.has_codegraph(project["root"]):
                    _send(self, _err("缺少 codegraph 索引", 400))
                    return
                kind = (qs.get("kind") or [""])[0] or None
                lang = (qs.get("lang") or [""])[0] or None
                q = (qs.get("q") or [""])[0] or None
                offset = int((qs.get("offset") or ["0"])[0])
                limit = min(int((qs.get("limit") or ["200"])[0]), 500)
                total, items = _list_nodes(project["db"], kind=kind, lang=lang, q=q,
                                           offset=offset, limit=limit)
                _send(self, _json({"ok": True, "total": total, "offset": offset,
                                   "limit": limit, "items": items}))
            elif action == "source":
                file_path = (qs.get("file") or [""])[0]
                node_id = (qs.get("node") or [""])[0] or None
                try:
                    line = int((qs.get("line") or ["0"])[0])
                    context = min(80, max(0, int((qs.get("context") or ["12"])[0])))
                except ValueError:
                    _send(self, _err("line/context 必须是整数"))
                    return
                if not file_path and not node_id:
                    _send(self, _err("缺少参数：file 或 node"))
                    return
                try:
                    source = detail.read_source(project["root"], project["db"], file_path,
                                                line=line, context=context, node_id=node_id)
                except ValueError as e:
                    _send(self, _err(str(e), 400))
                    return
                except FileNotFoundError as e:
                    _send(self, _err(str(e), 404))
                    return
                _send(self, _json({"ok": True, "source": source}))
            elif action == "inventory":
                if not store.has_codegraph(project["root"]):
                    _send(self, _err("缺少 codegraph 索引", 400))
                    return
                part = (qs.get("part") or [""])[0]
                if part == "overview":
                    part = ""
                parts = {"tree", "deps", "external", "tests", "entries", "imports"}
                if part and part not in parts:
                    _send(self, _err(f"未知盘点分区：{part}"))
                    return
                if not part:
                    result = inventory.project_inventory(pid, project)
                elif part == "tree":
                    result = inventory.dir_tree(project["db"])
                elif part == "deps":
                    result = inventory.manifests(project["root"])
                elif part == "external":
                    result = inventory.external_systems(project["root"])
                elif part == "tests":
                    result = inventory.test_map(project["db"])
                elif part == "entries":
                    result = inventory.entries(pid, project)
                else:
                    dependencies = inventory.manifests(project["root"])
                    result = inventory.import_breakdown(
                        project["db"], project["root"], [item["name"] for item in dependencies["items"]]
                    )
                _send(self, _json({
                    "ok": True, "part": part or "all", "data": result, "inventory": result,
                }))
            elif action == "hotspots":
                if not store.has_codegraph(project["root"]):
                    _send(self, _err("缺少 codegraph 索引", 400))
                    return
                try:
                    limit = min(200, max(0, int((qs.get("limit") or ["30"])[0])))
                except ValueError:
                    _send(self, _err("limit 必须是整数"))
                    return
                kind = (qs.get("kind") or [""])[0] or None
                _send(self, _json({"ok": True, "items": inventory.hotspots(project["db"], limit, kind)}))
            elif action == "impact":
                route_id = (qs.get("route") or [""])[0]
                node_ids = []
                node_id = (qs.get("node") or [""])[0]
                node_ids.extend(item for item in (qs.get("nodes") or [""])[0].split(",") if item)
                if node_id:
                    node_ids.insert(0, node_id)
                try:
                    depth = min(6, max(0, int((qs.get("depth") or ["3"])[0])))
                    max_nodes = min(1000, max(1, int((qs.get("max_nodes") or ["300"])[0])))
                except ValueError:
                    _send(self, _err("depth/max_nodes 必须是整数"))
                    return
                if not store.has_codegraph(project["root"]):
                    _send(self, _err("缺少 codegraph 索引", 400))
                    return
                if route_id:
                    result = impact.impact_routes(pid, project, route_id)
                elif node_ids:
                    result = impact.impact(project["db"], pid, project, node_ids,
                                           depth=depth, max_nodes=max_nodes)
                else:
                    _send(self, _err("缺少参数：node、nodes 或 route"))
                    return
                if result.get("error"):
                    _send(self, _err(result["error"], 404))
                    return
                _send(self, _json({"ok": True, "result": result}))
            elif action in {"routes", "routes-rebuild"}:
                if not store.has_codegraph(project["root"]):
                    _send(self, _err("缺少 codegraph 索引", 400))
                    return
                routes = flow.rebuild_routes(pid, project)["routes"] if action == "routes-rebuild" else flow.list_routes(pid)
                if action == "routes" and not routes:
                    routes = flow.rebuild_routes(pid, project)["routes"]
                _send(self, _json({"ok": True, "count": len(routes), "routes": routes}))
            elif action == "route-info":
                route_id = (qs.get("route") or [""])[0]
                if not route_id:
                    _send(self, _err("缺少参数：route"))
                    return
                route = flow.find_route(pid, project, route_id)
                if not route:
                    _send(self, _err("路由不存在", 404))
                    return
                spec = flow.route_spec(pid, project, route)
                enriched = False
                if (qs.get("enrich") or ["0"])[0] in {"1", "true", "yes"}:
                    enrich = getattr(llm, "enrich_route_spec", None)
                    if callable(enrich):
                        try:
                            candidate = enrich(pid, route, spec)
                            if isinstance(candidate, dict) and candidate.get("request"):
                                spec, enriched = candidate, True
                        except Exception:
                            pass
                _send(self, _json({
                    "ok": True, "route": spec, "spec": spec, "enriched": enriched,
                }))
            elif action in {"flow", "mindmap"}:
                node_id = (qs.get("node") or [""])[0] or None
                route_id = (qs.get("route") or [""])[0] or None
                if not node_id and not route_id:
                    _send(self, _err("缺少参数：node 或 route"))
                    return
                try:
                    depth = int((qs.get("depth") or ["3"])[0])
                    max_nodes = int((qs.get("max_nodes") or ["160"])[0])
                except ValueError:
                    _send(self, _err("depth/max_nodes 必须是整数"))
                    return
                if action == "flow":
                    result = flow.build_flow(project, node_id=node_id, route_id=route_id,
                                             depth=min(6, max(0, depth)),
                                             max_nodes=min(400, max(1, max_nodes)))
                else:
                    result = flow.build_mindmap(
                        project, node_id=node_id, route_id=route_id,
                        depth=min(4, max(0, depth)), max_nodes=min(400, max(1, max_nodes)),
                        anchor_node=(qs.get("anchor") or [""])[0] == "node",
                    )
                if result.get("error"):
                    _send(self, _err(result["error"], 404))
                    return
                _send(self, _json({"ok": True, "graph": result}))
            elif action in {"project-flow", "project-mindmap"}:
                try:
                    max_nodes = min(1200, max(1, int((qs.get("max_nodes") or ["400"])[0])))
                    route_depth = min(3, max(0, int((qs.get("route_depth") or ["1"])[0])))
                except ValueError:
                    _send(self, _err("max_nodes/route_depth 必须是整数"))
                    return
                if action == "project-flow":
                    result = flow.build_project_flow(project, max_nodes=max_nodes,
                                                     route_depth=route_depth)
                else:
                    module_depth = min(8, max(1, int((qs.get("module_depth") or ["3"])[0])))
                    result = flow.build_project_mindmap(project, max_nodes=max_nodes,
                                                        route_depth=route_depth, module_depth=module_depth)
                _send(self, _json({"ok": True, "graph": result}))
            elif action == "node-route":
                node_id = (qs.get("node") or [""])[0]
                if not node_id:
                    _send(self, _err("缺少参数：node"))
                    return
                _send(self, _json({"ok": True, **flow.route_for_node(pid, project, node_id)}))
            return

        m = re.match(r"^/api/projects/([^/]+)/node/([^/]+?)(?:/summary)?$", path)
        if m:
            pid = urllib.parse.unquote(m.group(1))
            node_id = urllib.parse.unquote(m.group(2))
            project = store.get_project(pid)
            if not project:
                _send(self, _err("项目不存在", 404))
                return
            if not store.has_codegraph(project["root"]):
                _send(self, _err("缺少 codegraph 索引", 400))
                return
            if method == "GET":
                d = detail.node_detail_preserving_id(pid, project, node_id)
                if d is None:
                    _send(self, _err("节点不存在", 404))
                else:
                    try:
                        d["ai_summary"] = llm.cached_summary(
                            pid, d.get("ai_summary_node_id") or d.get("id")
                        )
                    except Exception:
                        d["ai_summary"] = None
                    _send(self, _json({"ok": True, "detail": d}))
            elif method == "POST" and path.endswith("/summary"):
                data = _read_json(self)
                force = bool(data.get("force"))
                d = detail.node_detail_for_ai(pid, project, node_id)
                if d is None:
                    _send(self, _err("节点不存在", 404))
                    return
                _send(self, _json({"ok": True, "result": llm.summarize(pid, d, force=force)}))
            else:
                _send(self, _err("method not allowed", 405))
            return

        _send(self, _json({
            "ok": False, "error": "not found", "path": path,
            "detail": "接口不存在或当前后端版本较旧；请重启服务以加载最新的后端路由。",
            "boot_time": BOOT_TIME, "pid": os.getpid(),
        }, 404))

    def _serve_static(self, path):
        if path in ("/", "/index.html"):
            file = VIZ_DIR / "index.html"
        else:
            # 防目录穿越
            rel = path.lstrip("/").replace("\\", "/")
            if rel.startswith("assets/"):
                file = VIZ_DIR / rel
            else:
                _send(self, _err("not found", 404))
                return
        if not file.exists():
            _send(self, _err("not found", 404))
            return
        body = file.read_bytes()
        ctype = {
            ".html": "text/html; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".json": "application/json; charset=utf-8",
            ".png": "image/png", ".jpg": "image/jpeg", ".svg": "image/svg+xml",
        }.get(file.suffix.lower(), "application/octet-stream")
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store" if file.suffix in (".html", ".json") else "max-age=3600")
        self.end_headers()
        self.wfile.write(body)


def _log_p(pid):
    return lambda msg: _log(pid, msg)


def _evidence_detail(project, ev):
    """按证据类型装配原始材料（源码/会话/提交/图）。"""
    pid = pid_of(project)
    detail_result = {"source": ev.get("content")}
    kind = ev.get("type")
    if kind == "session":
        content = ev.get("content") or {}
        session = sessionlog.session_detail(
            pid, content.get("session_id") or "", limit=200
        )
        edit = None
        if session:
            edit = next((item for item in session["edits"]
                         if item.get("id") == content.get("edit_id")), None)
        detail_result = {"session": session, "edit": edit}
    elif kind == "commit":
        detail_result = {"commit": ev.get("content")}
    elif kind == "graph":
        detail_result = {"graph": ev.get("content")}
    return detail_result


# ---------------------------------------------------------------- API impl

def _api_projects():
    projects = []
    for p in store.all_projects():
        p = dict(p)
        if p.get("stats") is None and p.get("status") == "ready":
            try:
                p["stats"] = _compute_stats(p["id"])
            except Exception:
                pass
        p["progress"] = _get_progress(p["id"])
        p["sidecar_exists"] = store.sidecar_path(p["id"]).exists()
        projects.append(p)
    return {"ok": True, "count": len(projects), "projects": projects}


def _api_project_create(data):
    root = (data.get("path") or "").strip().strip('"').strip()
    if not root:
        return _err("缺少 path 参数")
    root = str(Path(root).expanduser())
    if not Path(root).is_dir():
        return _err(f"目录不存在：{root}", 404)

    existing = None
    for p in store.all_projects():
        if p["root"] == str(Path(root).resolve()):
            existing = p
            break
    if existing:
        return _json({"ok": True, "project": existing, "duplicate": True})

    project = store.add_project(root)
    pid = project["id"]
    store.update_project(pid, status="pending", stage=None, error=None)
    _log(pid, f"添加项目：{root}")

    if store.has_codegraph(root):
        # 已有索引：直接建检索索引
        _spawn(pid, [("search-index", lambda p: _build_search_index(p, _log_p(pid)))])
    else:
        # 无索引：先 codegraph init（非交互、默认建索引），再建检索索引
        _spawn(pid, [("init", lambda p: _codegraph_cmd(p, "init", "-y")),
                     ("search-index", lambda p: _build_search_index(p, _log_p(pid)))])
    return _json({"ok": True, "project": store.get_project(pid)})


# ---------------------------------------------------------------- main

def _reconcile_stale():
    """服务重启后清理上次进程中断留下的中间状态。

    pending/indexing/building 若实际无任务在跑（重启即空），按 codegraph.db 是否可用
    决定状态：可用 -> ready（浏览全部节点不受影响）；不可用 -> 自动重跑 init。
    """
    for p in store.all_projects():
        if p["status"] not in ("pending", "indexing", "building"):
            continue
        pid = p["id"]
        if store.has_codegraph(p["root"]):
            try:
                stats = _compute_stats(pid)
            except Exception:
                stats = None
            store.update_project(pid, status="ready", stage=None, error=None, stats=stats)
            _log(pid, "服务重启：清理中断任务，标记为就绪")
        else:
            _log(pid, "服务重启：codegraph 索引未完成，自动重跑 init")
            _spawn(pid, [("init", lambda pr: _codegraph_cmd(pr, "init", "-y")),
                         ("search-index", lambda pr: _build_search_index(pr, _log_p(pid)))])


def main():
    print(f"CodeGraph 知识图谱可视化中心")
    print(f"  http://{HOST}:{PORT}")
    print(f"  目录: {VIZ_DIR}")
    print("  按 Ctrl+C 停止")
    _reconcile_stale()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()