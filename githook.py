# -*- coding: utf-8 -*-
"""Install and remove marked, non-blocking Git hooks without replacing user code."""
import os
import re
import shlex
import subprocess
from pathlib import Path

import autosync

HOOKS = ("post-checkout", "post-merge", "post-commit")
MARK_BEGIN = "# >>> codegraph-viz auto sync >>>"
MARK_END = "# <<< codegraph-viz auto sync <<<"


def _git(root, *args, timeout=10):
    try:
        result = subprocess.run(
            ["git", *args], cwd=root, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return -1, "", str(error)
    return result.returncode, result.stdout.strip(), result.stderr.strip()


def is_repo(root):
    code, output, _ = _git(root, "rev-parse", "--is-inside-work-tree")
    return code == 0 and output == "true"


def hooks_dir(root):
    code, output, error = _git(root, "rev-parse", "--git-path", "hooks")
    if code:
        raise ValueError(f"不是 Git 工作区：{error}")
    path = Path(output)
    return path if path.is_absolute() else (Path(root) / path).resolve()


def _block(root, pid, event):
    queue_dir = autosync.ensure_dir().as_posix()
    quoted_queue = shlex.quote(queue_dir)
    quoted_pid = shlex.quote(pid)
    lines = [
        MARK_BEGIN,
        f"if command -v codegraph >/dev/null 2>&1; then (codegraph sync >/dev/null 2>&1 &); fi",
        f"CGV_QUEUE={quoted_queue}",
        f"CGV_PID={quoted_pid}",
        f"CGV_EVENT={shlex.quote(event)}",
        'CGV_SHA="$(git rev-parse HEAD 2>/dev/null | tr -cd \'0-9A-Za-z\' | cut -c1-40)"',
        'CGV_ROOT="$(git rev-parse --show-toplevel 2>/dev/null)"',
        "export CGV_QUEUE CGV_PID CGV_EVENT CGV_SHA CGV_ROOT",
        "python -c " + shlex.quote(
            "import json,os,pathlib,time; "
            "d=pathlib.Path(os.environ['CGV_QUEUE']); d.mkdir(parents=True,exist_ok=True); "
            "e=os.environ['CGV_EVENT']; s=os.environ['CGV_SHA']; "
            "t=int(time.time()); p=os.environ['CGV_PID']; "
            "v={'pid':p,'event':e,'sha':s,'root':os.environ['CGV_ROOT'],"
            "'created_at':t,'tries':0}; "
            "(d/(p+'-'+e+'-'+str(t)+'-'+s[:8]+'.json')).write_text("
            "json.dumps(v,ensure_ascii=False),encoding='utf-8')"
        ) + " >/dev/null 2>&1 || true",
        MARK_END,
    ]
    return "\n".join(lines)


def _write_text(path, content):
    with path.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(content)


def _strip(content):
    pattern = re.compile(
        r"(?ms)^\s*" + re.escape(MARK_BEGIN) + r"\n.*?^\s*"
        + re.escape(MARK_END) + r"\s*\n?"
    )
    return pattern.sub("", content).rstrip()


def status(root):
    if not is_repo(root):
        return {"is_repo": False, "hooks_dir": None, "installed": [], "missing": list(HOOKS)}
    directory = hooks_dir(root)
    installed = []
    missing = []
    for event in HOOKS:
        path = directory / event
        if path.is_file() and MARK_BEGIN in path.read_text(encoding="utf-8", errors="replace"):
            installed.append(event)
        else:
            missing.append(event)
    return {"is_repo": True, "hooks_dir": str(directory),
            "installed": installed, "missing": missing}


def install(root, pid):
    current = status(root)
    if not current["is_repo"]:
        raise ValueError("项目目录不是 Git 工作区")
    directory = Path(current["hooks_dir"])
    directory.mkdir(parents=True, exist_ok=True)
    for event in HOOKS:
        path = directory / event
        content = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
        content = _strip(content)
        if not content:
            content = "#!/bin/sh"
        elif not content.startswith("#!"):
            content = "#!/bin/sh\n" + content
        content = content + "\n\n" + _block(root, pid, event) + "\n"
        _write_text(path, content)
        try:
            path.chmod(path.stat().st_mode | 0o111)
        except OSError as error:
            raise RuntimeError(f"设置 Git hook 执行权限失败：{path}: {error}") from error
    return status(root)


def uninstall(root):
    current = status(root)
    if not current["is_repo"]:
        raise ValueError("项目目录不是 Git 工作区")
    directory = Path(current["hooks_dir"])
    for event in current["installed"]:
        path = directory / event
        content = path.read_text(encoding="utf-8", errors="replace")
        remaining = _strip(content)
        if not remaining or remaining == "#!/bin/sh":
            path.unlink()
        else:
            _write_text(path, remaining + "\n")
    return status(root)


def branches(root):
    if not is_repo(root):
        return {"is_repo": False, "branches": [], "error": "不是 Git 工作区"}
    _, current, _ = _git(root, "branch", "--show-current")
    _, sha, _ = _git(root, "rev-parse", "HEAD")
    code, output, error = _git(
        root, "for-each-ref", "--format=%(refname:short)%09%(objectname:short)",
        "refs/heads", "refs/remotes",
    )
    rows = []
    if code == 0:
        for line in output.splitlines():
            fields = line.split("\t", 1)
            if not fields or fields[0].endswith("/HEAD"):
                continue
            name = fields[0]
            rows.append({"name": name, "current": name == current,
                         "remote": name.startswith("origin/"),
                         "sha": fields[1] if len(fields) > 1 else ""})
    rows.sort(key=lambda item: (not item["current"], item["name"]))
    _, dirty, _ = _git(root, "status", "--porcelain")
    dirty_files = [line[3:] for line in dirty.splitlines() if len(line) > 3]
    return {
        "is_repo": True, "current": current, "detached": not bool(current),
        "sha": sha, "branches": rows, "dirty": bool(dirty_files),
        "dirty_count": len(dirty_files), "error": error if code else None,
    }


def checkout(root, name, allow_dirty=False):
    info = branches(root)
    if not info["is_repo"]:
        return {"ok": False, "error": "不是 Git 工作区"}
    if not isinstance(name, str) or not name.strip() or name.startswith("-"):
        return {"ok": False, "error": "分支名无效"}
    if info["dirty"] and not allow_dirty:
        return {"ok": False, "error": "工作区有未提交更改；显式 allow_dirty=true 后才能切换",
                "dirty_count": info["dirty_count"]}
    code, output, error = _git(root, "checkout", name.strip(), timeout=180)
    if code:
        return {"ok": False, "error": "Git 分支切换失败", "raw_error": error}
    updated = branches(root)
    return {"ok": True, "current": updated["current"], "sha": updated["sha"],
            "changed_files": [], "status": "indexing"}
