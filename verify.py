# -*- coding: utf-8 -*-
"""Bounded local test discovery and explicitly opt-in test execution."""
import ast
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import changeledger
import inventory
import store

DEFAULT_TIMEOUT = 900
MAX_OUTPUT = 20000
MAX_TESTS = 40
_SKIP_DIRS = {
    ".git", ".hg", ".svn", ".venv", "venv", "node_modules", "__pycache__",
    "dist", "build", "target", ".tox", ".mypy_cache", ".pytest_cache",
}
_NOT_RUNNABLE = {"conftest.py", "pytest.ini", "tox.ini", "setup.cfg", "__init__.py"}
_TEST_RE = re.compile(r"(^|[/\\])test[^/\\]*\.py$|[/\\]test_[^/\\]+\.py$", re.I)


def ensure_tables(pid):
    con = store.open_sidecar(pid)
    try:
        con.execute("""
            CREATE TABLE IF NOT EXISTS verify_runs(
              id TEXT PRIMARY KEY, project_id TEXT, scope TEXT, scope_id TEXT,
              files TEXT, affected_tests TEXT, traversed INTEGER, ran INTEGER,
              command TEXT, exit_code INTEGER, passed INTEGER, failed INTEGER,
              errors INTEGER, skipped INTEGER, duration REAL, stdout TEXT,
              stderr TEXT, coverage TEXT, status TEXT, note TEXT, created_at INTEGER
            )
        """)
        con.commit()
    finally:
        con.close()


def _looks_like_real_test(path):
    path = Path(path)
    if path.name.lower() in _NOT_RUNNABLE or path.suffix.lower() != ".py":
        return False
    try:
        source = path.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(source)
    except (OSError, SyntaxError):
        return False
    has_test = any(
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        and (node.name.startswith("test") or any(
            isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
            and child.name.startswith("test")
            for child in getattr(node, "body", [])
        ))
        for node in ast.walk(tree)
    )
    return has_test and bool(re.search(
        r"\b(assert|pytest\.|unittest\.|self\.assert|raises|mock\.patch)\b", source
    ))


def discover_tests(project, limit=MAX_TESTS):
    root = Path(project["root"]).resolve()
    found = []
    for current, dirs, files in os.walk(root):
        dirs[:] = [item for item in dirs if item not in _SKIP_DIRS and not item.startswith(".")]
        for name in sorted(files):
            candidate = Path(current) / name
            relative = candidate.relative_to(root).as_posix()
            if not _TEST_RE.search("/" + relative) or not _looks_like_real_test(candidate):
                continue
            found.append(relative)
            if len(found) >= min(MAX_TESTS, max(1, int(limit))):
                return found
    return found


def files_of_set(pid, set_id):
    return sorted({
        item["file_path"]
        for item in changeledger.list_changes(pid, set_id=set_id, limit=1000)["items"]
    })


def units_of_set(pid, set_id):
    return changeledger.list_changes(pid, set_id=set_id, limit=1000)["items"]


def symbol_coverage(project, units):
    """被改符号是否被测试触达：符号自身文件 + calls 边上的调用者文件。"""
    units = [item for item in (units or []) if item.get("node_id")]
    if not units:
        return {}
    db = project.get("db") or str(store.codegraph_db(project["root"]))
    if not Path(db).exists():
        return {}
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        nodes = {row["id"]: dict(row) for row in con.execute(
            "SELECT id,name,file_path FROM nodes"
        )}
        result = {}
        for unit in units:
            node_id = unit["node_id"]
            file_path = unit.get("file_path") or (nodes.get(node_id) or {}).get("file_path") or ""
            covered = bool(file_path) and inventory.is_test_file(file_path)[0]
            test_files = {file_path} if covered else set()
            try:
                callers = [row["source"] for row in con.execute(
                    "SELECT source FROM edges WHERE target=? AND kind='calls'",
                    (node_id,),
                )]
            except sqlite3.Error:
                callers = []
            for caller_id in callers:
                caller = nodes.get(caller_id) or {}
                caller_file = caller.get("file_path") or ""
                caller_name = caller.get("name") or ""
                if inventory.is_test_file(caller_file)[0] or caller_name.startswith("test_"):
                    covered = True
                    if caller_file:
                        test_files.add(caller_file)
            result[node_id] = {
                "covered": covered, "tests": sorted(test_files),
                "callers": len(callers),
            }
        return result
    finally:
        con.close()


def _related_tests(files, tests):
    if not files:
        return list(tests)
    tokens = set()
    for file_path in files:
        stem = Path(file_path).stem.lower()
        tokens.add(stem.replace("_", ""))
        tokens.update(part for part in re.split(r"[_\-.]+", stem) if len(part) >= 3)
    related = []
    for test in tests:
        normalized = test.lower().replace("_", "")
        if any(token in normalized for token in tokens):
            related.append(test)
    return related


def affected_files(project, files, depth=5):
    binary = shutil.which("codegraph")
    if not binary:
        return {
            "tests": [], "traversed": 0,
            "note": "未找到 codegraph CLI；仅基于测试文件名和静态文本关联。",
        }
    root = project["root"]
    accepted = []
    for offset in range(0, len(files), 60):
        batch = files[offset:offset + 60]
        try:
            result = subprocess.run(
                [binary, "affected", "-j", "--stdin", "-p", ".", "-d",
                 str(min(12, max(0, int(depth))))],
                cwd=root, input="\n".join(batch) + "\n", text=True,
                capture_output=True, encoding="utf-8", errors="replace", timeout=120,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            return {"tests": [], "traversed": len(batch),
                    "note": f"codegraph affected 执行失败：{error}"}
        if result.returncode:
            return {"tests": [], "traversed": len(batch),
                    "note": f"codegraph affected 返回错误：{result.stderr[-1000:]}"}
        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError:
            return {"tests": [], "traversed": len(batch),
                    "note": "codegraph affected 输出不是有效 JSON"}
        candidates = payload if isinstance(payload, list) else (
            payload.get("files", payload.get("affected", []))
            if isinstance(payload, dict) else []
        )
        for item in candidates:
            value = item if isinstance(item, str) else item.get("file_path", item.get("path", ""))
            path = Path(root, value).resolve()
            try:
                relative = path.relative_to(Path(root).resolve()).as_posix()
            except ValueError:
                continue
            if path.is_file() and _TEST_RE.search("/" + relative) and relative not in accepted:
                accepted.append(relative)
    return {"tests": accepted, "traversed": len(files), "note": ""}


def _parse_counts(text):
    summary = re.search(
        r"(\d+) passed(?:,\s*(\d+) failed)?(?:,\s*(\d+) error)?"
        r"(?:,\s*(\d+) skipped)?",
        text, re.I,
    )
    if summary:
        return {
            "passed": int(summary.group(1)), "failed": int(summary.group(2) or 0),
            "errors": int(summary.group(3) or 0), "skipped": int(summary.group(4) or 0),
        }
    ran = re.search(r"Ran\s+(\d+)\s+tests?(?:\s+in\s+[\d.]+\s*s)?", text)
    if ran:
        failures = re.search(r"failures=(\d+)", text)
        errors = re.search(r"errors=(\d+)", text)
        skipped = re.search(r"skipped=(\d+)", text)
        failed_count = int(failures.group(1)) if failures else 0
        error_count = int(errors.group(1)) if errors else 0
        skipped_count = int(skipped.group(1)) if skipped else 0
        return {
            "passed": max(0, int(ran.group(1)) - failed_count - error_count - skipped_count),
            "failed": failed_count, "errors": error_count, "skipped": skipped_count,
        }
    return {"passed": 0, "failed": 0, "errors": 0, "skipped": 0}


def _truncate(text, limit=MAX_OUTPUT):
    if len(text) <= limit:
        return text
    head = int(limit * 0.35)
    return text[:head] + "\n… output truncated …\n" + text[-(limit - head):]


def _runner(project, tests):
    root = Path(project["root"]).resolve()
    safe = []
    for test in tests:
        path = (root / test).resolve()
        try:
            path.relative_to(root)
        except ValueError:
            raise ValueError(f"测试路径越出项目根目录：{test}")
        if not path.is_file() or not _looks_like_real_test(path):
            raise ValueError(f"不是可运行的项目测试文件：{test}")
        safe.append(path.relative_to(root).as_posix())
    if not safe:
        raise ValueError("没有可运行的测试文件")
    if all(Path(item).suffix.lower() == ".py" for item in safe):
        if importlib_util_find_spec("pytest"):
            return [sys.executable, "-m", "pytest", "-q", *safe]
        modules = [item[:-3].replace("/", ".") for item in safe]
        return [sys.executable, "-m", "unittest", *modules]
    if all(Path(item).suffix.lower() in {".js", ".jsx", ".ts", ".tsx"} for item in safe):
        if not (root / "package.json").is_file() or not shutil.which("npx"):
            raise ValueError("JS 测试需要项目 package.json 和本机 npx")
        return ["npx", "--no-install", "jest", "--runInBand", *safe]
    raise ValueError("所选测试混合了不兼容的运行器类型")


def importlib_util_find_spec(name):
    try:
        import importlib.util
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def run_tests(project, tests, timeout=DEFAULT_TIMEOUT):
    command = _runner(project, tests)
    started = time.monotonic()
    try:
        result = subprocess.run(
            command, cwd=project["root"], capture_output=True, text=True,
            encoding="utf-8", errors="replace",
            timeout=min(DEFAULT_TIMEOUT, max(1, int(timeout))),
        )
        exit_code = result.returncode
        stdout, stderr = result.stdout, result.stderr
        timed_out = False
    except subprocess.TimeoutExpired as error:
        exit_code, timed_out = -1, True
        stdout = error.stdout.decode("utf-8", "replace") if isinstance(error.stdout, bytes) else error.stdout or ""
        stderr = error.stderr.decode("utf-8", "replace") if isinstance(error.stderr, bytes) else error.stderr or ""
        stderr += f"\n测试超时（上限 {timeout} 秒）。"
    except OSError as error:
        raise RuntimeError(f"无法启动测试运行器：{error}") from error
    duration = round(time.monotonic() - started, 3)
    counts = _parse_counts(stdout + "\n" + stderr)
    return {
        "ran": True, "command": command, "exit_code": exit_code,
        **counts, "duration": duration,
        "stdout": _truncate(stdout), "stderr": _truncate(stderr),
        "status": "timeout" if timed_out else ("passed" if exit_code == 0 else "failed"),
    }


def _save(pid, result):
    ensure_tables(pid)
    con = store.open_sidecar(pid)
    try:
        with con:
            con.execute(
                "INSERT OR REPLACE INTO verify_runs "
                "(id,project_id,scope,scope_id,files,affected_tests,traversed,ran,command,"
                "exit_code,passed,failed,errors,skipped,duration,stdout,stderr,coverage,status,"
                "note,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    result["id"], pid, result["scope"], result["scope_id"],
                    json.dumps(result["files"]), json.dumps(result["affected_tests"]),
                    result["traversed"], int(result["ran"]), json.dumps(result["command"]),
                    result["exit_code"], result["passed"], result["failed"], result["errors"],
                    result["skipped"], result["duration"], result["stdout"], result["stderr"],
                    json.dumps(result["coverage"]), result["status"], result["note"],
                    result["created_at"],
                ),
            )
    finally:
        con.close()


def verify(pid, project, scope="change", scope_id=None, files=None, run=False,
           timeout=DEFAULT_TIMEOUT, depth=5):
    if scope not in {"change", "files"}:
        raise ValueError("scope 必须是 change 或 files")
    if scope == "change":
        if not scope_id:
            raise ValueError("change scope 必须提供 scope_id")
        changed_files = files_of_set(pid, scope_id)
        if not changed_files and not changeledger.stats(pid, scope_id)["sets"]:
            raise ValueError("变更集不存在")
    else:
        if not isinstance(files, list) or not files:
            raise ValueError("files scope 必须提供非空 files 列表")
        changed_files = list(dict.fromkeys(str(item) for item in files))
    changed_files = changed_files[:1000]
    tests = discover_tests(project)
    affected = affected_files(project, changed_files, depth=depth)
    selected = affected["tests"] or _related_tests(changed_files, tests)
    run_result = {
        "ran": False, "command": [], "exit_code": None, "passed": 0,
        "failed": 0, "errors": 0, "skipped": 0, "duration": 0.0,
        "stdout": "", "stderr": "", "status": "not_run",
    }
    note = affected["note"]
    if not selected:
        note = (note + " " if note else "") + "未发现与变更文件关联的可运行测试。"
    if run and selected:
        run_result = run_tests(project, selected, timeout=timeout)
    coverage = {
        "changed_files": len(changed_files), "discovered_tests": len(tests),
        "selected_tests": len(selected),
        "static": "codegraph" if affected["tests"] else "filename_fallback",
    }
    symbols = units_of_set(pid, scope_id) if scope == "change" else []
    result = {
        "id": f"{scope}:{scope_id or 'files'}", "scope": scope, "scope_id": scope_id or "",
        "files": changed_files, "affected_tests": selected,
        "traversed": affected["traversed"], "coverage": coverage,
        "symbol_coverage": symbol_coverage(project, symbols), "note": note,
        "created_at": int(time.time()),
        **run_result,
    }
    _save(pid, result)
    return result


def last_run(pid, scope="change", scope_id=""):
    ensure_tables(pid)
    con = store.open_sidecar(pid, read_only=True)
    try:
        row = con.execute(
            "SELECT * FROM verify_runs WHERE project_id=? AND id=?",
            (pid, f"{scope}:{scope_id or 'files'}"),
        ).fetchone()
        if not row:
            return None
        result = dict(row)
        for key in ("files", "affected_tests", "command", "coverage"):
            result[key] = json.loads(result[key]) if result[key] else []
        result["ran"] = bool(result["ran"])
        return result
    finally:
        con.close()
