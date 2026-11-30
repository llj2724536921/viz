# -*- coding: utf-8 -*-
"""Validated, bounded local queue for Git post-event automation."""
import json
import re
import time
from pathlib import Path

import store

HOOK_EVENTS = ("post-commit", "post-merge", "post-checkout")
MAX_AGE = 14 * 86400
MAX_TRIES = 3
MAX_PENDING = 40
_PID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
_NAME_RE = re.compile(
    r"^(?P<pid>[A-Za-z0-9_.-]+)-(?P<event>post-commit|post-merge|post-checkout)-"
    r"(?P<ts>\d+)-(?P<sha>[0-9A-Za-z]{0,40})\.json$"
)


def ensure_dir():
    path = store.DATA_DIR / "hooks"
    path.mkdir(parents=True, exist_ok=True)
    return path


def enqueue(pid, event, sha="", root="", now=None):
    if not _PID_RE.fullmatch(str(pid)):
        raise ValueError("pid 格式无效")
    if event not in HOOK_EVENTS:
        raise ValueError("不支持的 Git hook 事件")
    if not re.fullmatch(r"[0-9A-Za-z]{0,40}", str(sha)):
        raise ValueError("sha 格式无效")
    timestamp = int(time.time() if now is None else now)
    payload = {
        "pid": pid, "event": event, "sha": sha, "root": str(root),
        "created_at": timestamp, "tries": 0,
    }
    path = ensure_dir() / f"{pid}-{event}-{timestamp}-{sha[:8]}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return {"path": str(path), "event": event, "sha": sha}


def _read(path):
    match = _NAME_RE.fullmatch(path.name)
    if not match:
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("pid") != match.group("pid") or payload.get("event") != match.group("event"):
        return None
    if not isinstance(payload.get("created_at"), int) or not isinstance(payload.get("tries", 0), int):
        return None
    if not isinstance(payload.get("sha", ""), str):
        return None
    return payload


def list_pending(pid=None, now=None):
    root = ensure_dir()
    timestamp = int(time.time() if now is None else now)
    pending = []
    for path in root.iterdir():
        if not path.is_file():
            continue
        payload = _read(path)
        if payload is None or timestamp - payload["created_at"] > MAX_AGE:
            path.unlink(missing_ok=True)
            continue
        if pid is not None and payload["pid"] != pid:
            continue
        payload["_path"] = str(path)
        pending.append(payload)
    pending.sort(key=lambda item: (item["created_at"], item["event"], item["sha"]))
    return pending


def status(pid=None):
    pending = list_pending(pid)
    counts = {}
    for item in pending:
        counts[item["event"]] = counts.get(item["event"], 0) + 1
    return {"pending": len(pending), "by_event": counts, "items": pending[:MAX_PENDING]}


def consume(pid, handler, limit=MAX_PENDING):
    pending = list_pending(pid)[:min(MAX_PENDING, max(1, int(limit)))]
    seen, results = set(), []
    for item in pending:
        identity = (item["event"], item["sha"])
        path = Path(item["_path"])
        if identity in seen:
            path.unlink(missing_ok=True)
            continue
        seen.add(identity)
        payload = {key: value for key, value in item.items() if not key.startswith("_")}
        try:
            result = handler(payload)
        except (OSError, RuntimeError, ValueError) as error:
            tries = item["tries"] + 1
            if tries >= MAX_TRIES:
                path.unlink(missing_ok=True)
                results.append({"event": item["event"], "sha": item["sha"],
                                "status": "dropped", "error": str(error)})
            else:
                payload["tries"] = tries
                path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                results.append({"event": item["event"], "sha": item["sha"],
                                "status": "retry", "tries": tries, "error": str(error)})
            continue
        path.unlink(missing_ok=True)
        results.append({"event": item["event"], "sha": item["sha"],
                        "status": "consumed", "result": result})
    return {"consumed": sum(item["status"] == "consumed" for item in results),
            "results": results}


def clear(pid=None):
    pending = list_pending(pid)
    for item in pending:
        Path(item["_path"]).unlink(missing_ok=True)
    return {"removed": len(pending)}
