# -*- coding: utf-8 -*-
"""Local adapters for AI coding session files."""
import json
import os
import re
import sqlite3
from datetime import datetime
from pathlib import Path

AGENT_ROOTS = {
    "claude": Path.home() / ".claude" / "projects",
    "codex": Path.home() / ".codex" / "sessions",
    "cursor": Path.home() / ".cursor" / "ai-tracking" / "ai-code-tracking.db",
}
_MAX_FILE_BYTES = 32 * 1024 * 1024


def _norm(path):
    return os.path.normcase(os.path.normpath(str(path))).replace("\\", "/")


def _same_project(root, cwd):
    if not cwd:
        return False
    try:
        return _norm(Path(root).resolve()) == _norm(Path(cwd).expanduser().resolve())
    except (OSError, RuntimeError):
        return _norm(root) == _norm(cwd)


def rel_path(root, path):
    if not isinstance(path, str) or not path.strip():
        return None
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        candidate = Path(root) / candidate
    try:
        relative = candidate.resolve().relative_to(Path(root).resolve())
    except (OSError, RuntimeError, ValueError):
        return None
    return relative.as_posix()


def _sha(text):
    import hashlib
    return hashlib.sha256(str(text).encode("utf-8", errors="replace")).hexdigest()


def _ts(value):
    if isinstance(value, (int, float)):
        return int(value / 1000) if value > 10_000_000_000 else int(value)
    if isinstance(value, str):
        try:
            timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return int(timestamp.timestamp())
        except ValueError:
            try:
                return int(float(value))
            except ValueError:
                return None
    return None


def _read_jsonl(path, limit=None):
    path = Path(path)
    try:
        if path.stat().st_size > _MAX_FILE_BYTES:
            raise RuntimeError(f"会话文件超过 {_MAX_FILE_BYTES} 字节上限：{path}")
        with path.open("r", encoding="utf-8", errors="replace") as stream:
            for index, line in enumerate(stream):
                if limit is not None and index >= limit:
                    break
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(item, dict):
                    yield item
    except OSError as error:
        raise RuntimeError(f"读取会话文件失败 {path}: {error}") from error


def _peek_cwd(path):
    for row in _read_jsonl(path, 40):
        cwd = row.get("cwd")
        if not cwd:
            payload = row.get("payload")
            cwd = payload.get("cwd") if isinstance(payload, dict) else None
        if cwd:
            return cwd
    return None


def _claude_edit_blocks(message):
    content = message.get("content")
    if isinstance(content, str):
        return []
    if not isinstance(content, list):
        return []
    output = []
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "tool_use":
            continue
        name, args = block.get("name"), block.get("input") or {}
        if not isinstance(args, dict):
            continue
        paths = args.get("file_path") or args.get("path")
        if name == "MultiEdit" and isinstance(args.get("edits"), list):
            for edit in args["edits"]:
                if isinstance(edit, dict):
                    output.append((name, paths, edit))
        elif name in {"Edit", "Write", "NotebookEdit"}:
            output.append((name, paths, args))
    return output


def parse_claude(path, root):
    path = Path(path)
    session_id = path.stem
    turns, edits = [], []
    session = {"id": session_id, "agent": "claude", "path": str(path),
               "cwd": None, "branch": None, "model": None, "started_at": None,
               "parent_session_id": None, "is_subagent": False}
    path_parts = [part.casefold() for part in path.parts]
    if "subagents" in path_parts:
        index = path_parts.index("subagents")
        session["is_subagent"] = True
        if index:
            session["parent_session_id"] = path.parts[index - 1]
    for row in _read_jsonl(path):
        session["cwd"] = session["cwd"] or row.get("cwd")
        session["branch"] = session["branch"] or row.get("gitBranch")
        session["id"] = session_id
        message = row.get("message") if isinstance(row.get("message"), dict) else row
        role = message.get("role") or row.get("type")
        timestamp = _ts(row.get("timestamp") or message.get("timestamp"))
        session["started_at"] = session["started_at"] or timestamp
        if role in {"user", "assistant"}:
            text = message.get("content", "")
            tool_names = []
            if isinstance(text, list):
                tool_names = [
                    block.get("name") for block in text
                    if isinstance(block, dict) and block.get("type") == "tool_use"
                    and block.get("name")
                ]
                text = "\n".join(
                    block.get("text", "") for block in text
                    if isinstance(block, dict) and block.get("type") == "text"
                )
            elif not isinstance(text, str):
                text = ""
            if text.strip() or tool_names:
                turn_id = f"{session_id}:turn:{len(turns)}"
                turns.append({"id": turn_id, "role": role, "text": text[:12000],
                              "tools": tool_names, "ts": timestamp})
            else:
                turn_id = turns[-1]["id"] if turns else None
        else:
            turn_id = turns[-1]["id"] if turns else None
        model = message.get("model")
        if model and not session["model"]:
            session["model"] = model
        for tool, raw_path, args in _claude_edit_blocks(message):
            relative = rel_path(root, raw_path)
            if not relative:
                continue
            old = args.get("old_string", args.get("old"))
            new = args.get("new_string", args.get("new", args.get("content")))
            edits.append({
                "id": str(row.get("uuid") or row.get("id") or f"{session_id}:{len(edits)}"),
                "session_id": session_id, "turn_id": turn_id,
                "agent": "claude", "ts": timestamp,
                "file_path": relative, "kind": tool.lower(),
                "old": old if isinstance(old, str) else None,
                "new": new if isinstance(new, str) else None,
                "old_hash": _sha(old) if isinstance(old, str) else None,
                "new_hash": _sha(new) if isinstance(new, str) else None,
            })
    if session["cwd"] and not _same_project(root, session["cwd"]):
        return None
    return {"session": session, "turns": turns, "edits": edits}


def _codex_patch_edits(patch_text, root, sid, ts):
    output, current_path, added = [], None, False
    old_lines, new_lines = [], []

    def flush():
        if not current_path:
            return
        relative = rel_path(root, current_path)
        if not relative and added:
            raw = Path(current_path)
            if not raw.is_absolute():
                raw = Path(root) / raw
            try:
                relative = raw.resolve().relative_to(Path(root).resolve()).as_posix()
            except (OSError, RuntimeError, ValueError):
                relative = None
        if relative:
            old, new = "\n".join(old_lines), "\n".join(new_lines)
            output.append({
                "id": f"{sid}:{len(output)}", "session_id": sid, "agent": "codex",
                "ts": ts, "file_path": relative,
                "kind": "add" if added else "patch",
                "old": old or None, "new": new or None,
                "old_hash": _sha(old) if old else None,
                "new_hash": _sha(new) if new else None,
            })

    for line in str(patch_text or "").splitlines():
        if line.startswith("*** Update File: ") or line.startswith("*** Add File: "):
            flush()
            current_path = line.split(": ", 1)[1].strip()
            added = line.startswith("*** Add File:")
            old_lines, new_lines = [], []
        elif line.startswith("*** Delete File: "):
            flush()
            current_path = line.split(": ", 1)[1].strip()
            added, old_lines, new_lines = False, [], []
        elif line.startswith("*** ") or line.startswith("@@"):
            continue
        elif current_path and line.startswith("+") and not line.startswith("+++"):
            new_lines.append(line[1:])
        elif current_path and line.startswith("-") and not line.startswith("---"):
            old_lines.append(line[1:])
        elif current_path and line.startswith(" "):
            old_lines.append(line[1:])
            new_lines.append(line[1:])
    flush()
    return output


def _codex_edits_from_call(name, args, root, sid, ts):
    if isinstance(args, str):
        if name in {"apply_patch", "applyPatch"} or args.lstrip().startswith("*** Begin Patch"):
            return _codex_patch_edits(args, root, sid, ts)
        try:
            args = json.loads(args)
        except json.JSONDecodeError:
            return []
    if not isinstance(args, dict):
        return []
    patch = args.get("patch") or args.get("patch_text") or args.get("input")
    command = args.get("cmd") or args.get("command")
    if not patch and isinstance(command, str) and "*** Begin Patch" in command:
        start = command.index("*** Begin Patch")
        end = command.find("*** End Patch", start)
        patch = command[start:] if end < 0 else command[start:end + len("*** End Patch")]
    if name in {"apply_patch", "applyPatch"} or isinstance(patch, str):
        return _codex_patch_edits(patch or "", root, sid, ts)
    path = args.get("file_path") or args.get("path")
    relative = rel_path(root, path)
    if not relative:
        return []
    old, new = args.get("old_string"), args.get("new_string", args.get("content"))
    return [{
        "id": f"{sid}:{int(ts or 0)}:{relative}", "session_id": sid,
        "agent": "codex", "ts": ts, "file_path": relative,
        "kind": name, "old": old if isinstance(old, str) else None,
        "new": new if isinstance(new, str) else None,
        "old_hash": _sha(old) if isinstance(old, str) else None,
        "new_hash": _sha(new) if isinstance(new, str) else None,
    }]


def parse_codex(path, root):
    path = Path(path)
    session_id = path.stem
    session = {"id": session_id, "agent": "codex", "path": str(path),
               "cwd": None, "branch": None, "model": None, "started_at": None,
               "parent_session_id": None, "is_subagent": False}
    turns, edits = [], []
    current_turn_id = None
    for row in _read_jsonl(path):
        payload = row.get("payload") if isinstance(row.get("payload"), dict) else row
        session["cwd"] = session["cwd"] or payload.get("cwd")
        session["branch"] = session["branch"] or payload.get("git_branch")
        session["parent_session_id"] = (
            session["parent_session_id"] or payload.get("parent_session_id")
            or payload.get("parentSessionId")
        )
        session["is_subagent"] = bool(
            session["parent_session_id"] or payload.get("is_subagent")
        )
        timestamp = _ts(row.get("timestamp") or payload.get("timestamp"))
        session["started_at"] = session["started_at"] or timestamp
        event_type = payload.get("type") or row.get("type")
        if event_type in {"message", "response_item"}:
            role = payload.get("role")
            content = payload.get("content", "")
            if isinstance(content, list):
                content = "\n".join(
                    part.get("text", "") for part in content if isinstance(part, dict)
                )
            if role in {"user", "assistant"} and isinstance(content, str) and content.strip():
                current_turn_id = f"{session_id}:turn:{len(turns)}"
                turns.append({"id": current_turn_id, "role": role,
                              "text": content[:12000], "tools": [], "ts": timestamp})
        name = payload.get("name") or payload.get("tool_name") or event_type
        arguments = payload.get("arguments") or payload.get("input") or payload.get("args")
        if event_type in {"function_call", "tool_call"} and name:
            current_turn_id = f"{session_id}:turn:{len(turns)}"
            turns.append({"id": current_turn_id, "role": "assistant", "text": "",
                          "tools": [name], "ts": timestamp})
        if arguments is not None and isinstance(name, str):
            parsed_edits = _codex_edits_from_call(name, arguments, root, session_id, timestamp)
            for edit in parsed_edits:
                edit["turn_id"] = current_turn_id
            edits.extend(parsed_edits)
        patch_text = payload.get("patch")
        if isinstance(patch_text, str):
            parsed_edits = _codex_patch_edits(patch_text, root, session_id, timestamp)
            for edit in parsed_edits:
                edit["turn_id"] = current_turn_id
            edits.extend(parsed_edits)
    if session["cwd"] and not _same_project(root, session["cwd"]):
        return None
    return {"session": session, "turns": turns, "edits": edits}


def parse_cursor(db_path, root):
    db_path = Path(db_path)
    session = {"id": str(db_path), "agent": "cursor", "path": str(db_path),
               "cwd": str(root), "branch": None, "model": None, "started_at": None}
    turns, edits = [], []
    try:
        con = sqlite3.connect(f"file:{db_path.resolve().as_posix()}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        tables = {row["name"] for row in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        for table in sorted(tables):
            columns = {row["name"] for row in con.execute(f'PRAGMA table_info("{table}")')}
            if not {"file_path"}.intersection(columns):
                continue
            selected = [key for key in (
                "id", "session_id", "conversation_id", "file_path", "path",
                "timestamp", "created_at", "old_hash", "new_hash", "content",
                "old_string", "new_string", "old_content", "new_content",
            )
                        if key in columns]
            for row in con.execute(
                f'SELECT {",".join(selected)} FROM "{table}" LIMIT 50000'
            ):
                item = dict(row)
                relative = rel_path(root, item.get("file_path") or item.get("path"))
                if not relative:
                    continue
                edits.append({
                    "id": str(item.get("id") or f"cursor:{len(edits)}"),
                    "session_id": str(item.get("session_id") or item.get("conversation_id")
                                       or "cursor"),
                    "agent": "cursor", "ts": _ts(item.get("timestamp") or item.get("created_at")),
                    "file_path": relative, "kind": "attributed_hash",
                    "old": item.get("old_string") or item.get("old_content"),
                    "new": (item.get("new_string") or item.get("new_content")
                            or item.get("content")),
                    "old_hash": item.get("old_hash"), "new_hash": item.get("new_hash"),
                })
        con.close()
    except (OSError, sqlite3.Error) as error:
        raise RuntimeError(f"读取 Cursor 会话数据库失败：{error}") from error
    return {"session": session, "turns": turns, "edits": edits}


def available():
    return {
        agent: {"available": Path(path).is_file() if agent == "cursor" else Path(path).is_dir(),
                "root": str(path)}
        for agent, path in AGENT_ROOTS.items()
    }


def discover_file(agent, root):
    if agent not in AGENT_ROOTS:
        raise ValueError(f"不支持的 agent：{agent}")
    base = Path(AGENT_ROOTS[agent]).expanduser()
    if agent == "cursor":
        return [base] if base.is_file() else []
    if not base.is_dir():
        return []
    def modified(item):
        try:
            return item.stat().st_mtime
        except OSError:
            return 0

    files = sorted(base.rglob("*.jsonl"), key=modified, reverse=True)
    matched = []
    for path in files[:5000]:
        cwd = _peek_cwd(path)
        project_slug = re.sub(r"[^A-Za-z0-9]+", "-", str(Path(root).resolve())).strip("-")
        if (cwd and _same_project(root, cwd)) or (
                not cwd and project_slug.replace("-", "").lower()
                in path.parent.name.replace("-", "").lower()):
            matched.append(path)
    return matched


def parse_file(agent, path, root):
    parsers = {"claude": parse_claude, "codex": parse_codex, "cursor": parse_cursor}
    if agent not in parsers:
        raise ValueError(f"不支持的 agent：{agent}")
    return parsers[agent](path, root)


def collect(root, agents=None, on_progress=None):
    names = list(agents or AGENT_ROOTS)
    sessions = []
    for agent in names:
        for path in discover_file(agent, root):
            if on_progress:
                on_progress(f"解析 {agent} 会话：{path.name}")
            parsed = parse_file(agent, path, root)
            if parsed:
                sessions.append(parsed)
    sessions.sort(key=lambda item: item["session"].get("started_at") or 0)
    return sessions
