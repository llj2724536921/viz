"""Project-wide architecture and API reference views."""
import json
import re
import sqlite3
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

import flow
import inventory

try:
    import tomllib
except ModuleNotFoundError:
    tomllib = None


_API_PREFIXES = {"api", "rest", "openapi"}
_ENTITY_PATH = re.compile(r"(?:^|/)(?:entities?|models?|schemas?)(?:/|$)", re.I)
_ENTITY_NAME = re.compile(r"(?:Entity|Model|Record|Table|Document|Schema)$", re.I)
_SECRET_KEY = re.compile(r"(?:secret|password|passwd|token|credential|private[_-]?key|api[_-]?key)", re.I)
_CONFIG_SUFFIXES = {".cfg", ".conf", ".env", ".ini", ".json", ".properties",
                    ".toml", ".xml", ".yaml", ".yml"}
_ENV_READS = (
    (re.compile(r"""os\.getenv\(\s*['"]([A-Za-z_][A-Za-z0-9_]*)['"]\s*(?:,\s*['"]([^'"]*)['"])?"""),
     "os.getenv"),
    (re.compile(r"""os\.environ\.get\(\s*['"]([A-Za-z_][A-Za-z0-9_]*)['"]\s*(?:,\s*['"]([^'"]*)['"])?"""),
     "os.environ.get"),
    (re.compile(r"""\bSystem\.getenv\(\s*['"]([A-Za-z_][A-Za-z0-9_]*)['"]\s*\)"""),
     "System.getenv"),
    (re.compile(r"""\bprocess\.env\.([A-Za-z_][A-Za-z0-9_]*)"""), "process.env"),
    (re.compile(r"""\$\{\s*([A-Za-z_][A-Za-z0-9_]*)(?::([^}]*))?\s*\}"""), "environment placeholder"),
)
_MIDDLEWARE_CLASS = re.compile(
    r"\bclass\s+([A-Za-z_$][\w$]*)[^{\n]*(?:implements|extends)[^{\n]*"
    r"(?:HandlerInterceptor|OncePerRequestFilter|\bFilter\b|WebMvcConfigurer|"
    r"HandlerMethodArgumentResolver)",
    re.I,
)
_MIDDLEWARE_PATTERNS = (
    (re.compile(r"\b(?:addInterceptor|addInterceptors)\s*\([^)]*?\b([A-Z]\w*)\s*\("), "spring-interceptor"),
    (re.compile(r"\b(?:addFilter|addFilterBefore|addFilterAfter)\s*\([^)]*?\b([A-Z]\w*)\s*\("), "spring-filter"),
    (re.compile(r"\b(?:add_middleware|add_middleware_class)\s*\(\s*([A-Za-z_]\w*)"), "python-middleware"),
    (re.compile(r"\b(?:before_request|after_request|middleware)\b(?:\s*\()?", re.I), "python-hook"),
    (re.compile(r"\b(?:app|server|router)\.use\s*\(\s*(?:new\s+)?([A-Za-z_$][\w$]*)"), "express-middleware"),
    (re.compile(r"\b(?:app|server|router)\.use\s*\(\s*['\"][^'\"]+['\"]\s*,\s*(?:new\s+)?([A-Za-z_$][\w$]*)"), "express-middleware"),
)


def _path_group(path):
    parts = [part for part in str(path or "").strip("/").split("/") if part]
    while parts and (
        parts[0].lower() in _API_PREFIXES
        or parts[0].lower().startswith("v") and parts[0][1:].isdigit()
    ):
        parts.pop(0)
    return parts[0] if parts else "root"


def _route_nodes(db_path, routes):
    ids = list(dict.fromkeys(
        route.get("handler_node_id") for route in routes
        if route.get("handler_node_id")
    ))
    if not ids:
        return {}
    placeholders = ",".join("?" * len(ids))
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            f"SELECT id,name,file_path,start_line FROM nodes WHERE id IN ({placeholders})",
            ids,
        )
        return {row["id"]: dict(row) for row in rows}
    finally:
        con.close()


def _file_group(file_path):
    normalized = str(file_path or "").replace("\\", "/").strip("/")
    return normalized.split("/", 1)[0] if "/" in normalized else "(root)"


def _architecture_layer(file_path):
    normalized = str(file_path or "").replace("\\", "/").strip("/")
    parts = normalized.split("/")
    if len(parts) < 2:
        return "(root)"
    return "/".join(parts[:-1])


def _mermaid_id(value):
    return "n_" + "".join(char if char.isalnum() else "_" for char in str(value))


def _line_of_key(text, key):
    escaped = re.escape(str(key).split(".")[-1])
    match = re.search(rf"""(?m)^\s*(?:["']?{escaped}["']?)\s*(?:[:=])""", text)
    if match:
        return text.count("\n", 0, match.start()) + 1
    return 1


def _flatten_config(value, prefix=""):
    entries = []
    if isinstance(value, dict):
        for key, child in value.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            entries.extend(_flatten_config(child, path))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            entries.extend(_flatten_config(child, f"{prefix}[{index}]"))
    else:
        entries.append((prefix, value))
    return entries


def _parse_config_entries(path, text):
    suffix = path.suffix.lower()
    if suffix == ".json":
        try:
            return _flatten_config(json.loads(text))
        except (json.JSONDecodeError, RecursionError):
            return []
    if suffix == ".toml" and tomllib:
        try:
            return _flatten_config(tomllib.loads(text))
        except (ValueError, RecursionError):
            return []
    if suffix == ".xml":
        try:
            root = ET.fromstring(text)
        except ET.ParseError:
            return []
        entries = []
        def walk(element, prefix=""):
            name = element.tag.rsplit("}", 1)[-1]
            current = f"{prefix}.{name}" if prefix else name
            for key, value in element.attrib.items():
                entries.append((f"{current}.@{key}", value))
            if element.text and element.text.strip() and not list(element):
                entries.append((current, element.text.strip()))
            for child in list(element):
                walk(child, current)
        walk(root)
        return entries

    section = ""
    parents = []
    entries = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", ";", "//")):
            continue
        if suffix == ".ini":
            section_match = re.fullmatch(r"\[([^\]]+)\]", stripped)
            if section_match:
                section = section_match.group(1).strip()
                continue
        if suffix in {".yaml", ".yml"}:
            match = re.match(r"^(\s*)([^#][^:]*?)\s*:\s*(.*?)\s*(?:#.*)?$", line)
            if not match:
                continue
            indent, raw_key, value = match.groups()
            key = raw_key.strip().strip("'\"")
            depth = len(indent.expandtabs(2)) // 2
            while parents and parents[-1][0] >= depth:
                parents.pop()
            full_key = ".".join([*(item[1] for item in parents), key])
            value = value.strip().strip("'\"")
            if value:
                entries.append((full_key, value))
            else:
                parents.append((depth, key))
            continue
        match = re.match(r"^\s*([^:=\s]+)\s*[:=]\s*(.*?)\s*$", line)
        if match:
            key, value = match.groups()
            key = key.strip().strip("'\"")
            value = re.split(r"\s+#", value, maxsplit=1)[0].strip().strip("'\"")
            full_key = f"{section}.{key}" if suffix == ".ini" and section else key
            entries.append((full_key, value))
    return entries


def _config_value_type(key, value):
    value = str(value).strip()
    if _SECRET_KEY.search(key):
        return "secret"
    if re.search(r"(?:timeout|duration|interval|ttl|delay)", key, re.I) or re.fullmatch(
        r"\d+(?:ms|s|m|h|d)", value, re.I
    ):
        return "duration"
    if value.lower() in {"true", "false", "yes", "no", "on", "off"}:
        return "bool"
    if re.fullmatch(r"[-+]?\d+(?:\.\d+)?", value):
        return "number"
    return "string"


def config_switches(project, max_files=600):
    root = Path(project["root"])
    configs = [
        path for path in inventory._walk_configs(root, max_files=max_files)
        if path.suffix.lower() in _CONFIG_SUFFIXES or path.name.lower().startswith(".env")
    ]
    switches_by_key = {}
    for path in configs:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rel = str(path.relative_to(root)).replace("\\", "/")
        for key, value in _parse_config_entries(path, text):
            key = str(key).strip()
            if not key:
                continue
            kind = _config_value_type(key, value)
            safe_value = "<redacted>" if kind == "secret" else str(value)
            row = switches_by_key.setdefault(key, {
                "key": key, "value": safe_value, "type": kind, "files": [],
            })
            if all(item["file"] != rel for item in row["files"]):
                row["files"].append({"file": rel, "line": _line_of_key(text, key)})

    reads = {}
    source_suffixes = {".cfg", ".conf", ".env", ".ini", ".java", ".js", ".json",
                       ".properties", ".py", ".sql", ".ts", ".tsx", ".toml",
                       ".xml", ".yaml", ".yml"}
    for path in inventory._walk_configs(root, max_files=max_files):
        if path.suffix.lower() not in source_suffixes:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rel = str(path.relative_to(root)).replace("\\", "/")
        for pattern, source in _ENV_READS:
            for match in pattern.finditer(text):
                key = match.group(1)
                default = match.group(2) if match.lastindex and match.lastindex > 1 else None
                if default is not None and _SECRET_KEY.search(key):
                    default = "<redacted>"
                row = reads.setdefault(key, {
                    "key": key, "source": source, "default": default, "files": [],
                })
                if all(item["file"] != rel for item in row["files"]):
                    row["files"].append({"file": rel, "line": text.count("\n", 0, match.start()) + 1})

    switches = sorted(switches_by_key.values(), key=lambda item: item["key"].casefold())
    for item in switches:
        item["file_count"] = len(item["files"])
    env_reads = sorted(reads.values(), key=lambda item: item["key"].casefold())
    bools = sum(item["type"] == "bool" for item in switches)
    secrets = sum(item["type"] == "secret" for item in switches)
    return {
        "switches": switches, "env_reads": env_reads,
        "stats": {"config_files": len(configs), "switches": len(switches),
                  "bools": bools, "secrets": secrets, "env_keys": len(env_reads)},
    }


def _is_commented(line, suffix):
    stripped = line.lstrip()
    if suffix in {".py", ".yml", ".yaml", ".toml", ".ini", ".cfg", ".conf"}:
        return stripped.startswith("#")
    if suffix in {".java", ".js", ".ts", ".tsx", ".xml"}:
        return stripped.startswith(("//", "/*", "*", "<!--"))
    return False


def middlewares(project, max_files=800):
    root = Path(project["root"])
    source_suffixes = {".java", ".js", ".ts", ".tsx", ".py"}
    grouped = {}

    def add(name, kind, file_path, line_no, snippet, invoked, role):
        name = str(name or "").strip()
        if not name:
            return
        group = grouped.setdefault(name, {
            "name": name, "label": name, "kind": kind, "commented": True, "hits": [],
        })
        if role == "registration":
            group["kind"] = kind
        hit = {"file": file_path, "line": line_no, "snippet": snippet[:180],
               "invoked": bool(invoked), "role": role}
        if hit not in group["hits"]:
            group["hits"].append(hit)
        if invoked:
            group["commented"] = False

    for path in inventory._walk_configs(root, max_files=max_files):
        suffix = path.suffix.lower()
        if suffix not in source_suffixes:
            continue
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        rel = str(path.relative_to(root)).replace("\\", "/")
        for index, line in enumerate(lines):
            invoked = not _is_commented(line, suffix)
            class_match = _MIDDLEWARE_CLASS.search(line) if invoked else None
            if class_match:
                add(class_match.group(1), "implementation", rel, index + 1,
                    line.strip(), True, "implementation")
            for pattern, kind in _MIDDLEWARE_PATTERNS:
                match = pattern.search(line)
                if not match:
                    continue
                name = match.group(1) if match.lastindex else ""
                if kind == "python-hook":
                    name = ""
                    for following in lines[index + 1:index + 5]:
                        function = re.search(r"\b(?:async\s+)?def\s+([A-Za-z_]\w*)", following)
                        if function:
                            name = function.group(1)
                            break
                if not name:
                    name = kind
                add(name, kind, rel, index + 1, line.strip(), invoked, "registration")

    groups = sorted(grouped.values(), key=lambda item: item["name"].casefold())
    for group in groups:
        group["hits"].sort(key=lambda item: (item["file"], item["line"], item["role"]))
    return {
        "groups": groups,
        "stats": {"names": len(groups),
                  "active": sum(not item["commented"] for item in groups),
                  "commented": sum(item["commented"] for item in groups)},
    }


def _git(root, args, timeout=15):
    return subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout, check=False,
    )


def _git_context(project):
    root = Path(project["root"]).expanduser().resolve()
    result = _git(root, ["rev-parse", "--is-inside-work-tree"])
    return root, result.returncode == 0 and result.stdout.strip() == "true"


def git_archaeology(project, max_commits=800):
    max_commits = min(2000, max(1, int(max_commits)))
    root, is_repo = _git_context(project)
    empty = {
        "is_repo": is_repo, "total_commits": 0, "branch": "", "trend": [],
        "first_commit": None, "last_commit": None, "contributors": [],
        "months": [], "hot_files": [], "recent": [],
        "stats": {"top_contributor_share": 0.0},
    }
    if not is_repo:
        return empty
    total_result = _git(root, ["rev-list", "--all", "--count"])
    if total_result.returncode:
        return empty
    total = int(total_result.stdout.strip() or 0)
    branch_result = _git(root, ["branch", "--show-current"])
    branch = branch_result.stdout.strip() if branch_result.returncode == 0 else ""
    log_args = ["log", "--all", f"-n{max_commits}",
                "--format=%H%x1f%aI%x1f%an%x1f%s"]
    logs = _git(root, log_args)
    records = []
    for line in logs.stdout.splitlines():
        parts = line.split("\x1f", 3)
        if len(parts) == 4:
            records.append({"sha": parts[0], "date": parts[1],
                            "author": parts[2], "subject": parts[3]})
    contributor_counts = {}
    for row in _git(root, ["shortlog", "-sne", "--all"]).stdout.splitlines():
        match = re.match(r"\s*(\d+)\s+(.+)", row)
        if match:
            contributor_counts[match.group(2).strip()] = int(match.group(1))
    contributor_total = sum(contributor_counts.values())
    contributors = [
        {"name": name, "commits": count}
        for name, count in sorted(contributor_counts.items(), key=lambda item: (-item[1], item[0].casefold()))
    ]
    month_counts = {}
    for row in records:
        month = row["date"][:7]
        month_counts[month] = month_counts.get(month, 0) + 1
    file_counts, file_owners = {}, {}
    file_log = _git(root, ["log", "--all", f"-n{max_commits}",
                           "--format=@@%an", "--name-only"])
    owner = ""
    for line in file_log.stdout.splitlines():
        if line.startswith("@@"):
            owner = line[2:].strip()
        elif line.strip():
            path = line.strip().replace("\\", "/")
            file_counts[path] = file_counts.get(path, 0) + 1
            file_owners.setdefault(path, owner)
    hot_files = [
        {"file": path, "changes": count, "last_month": 0, "owner": file_owners[path]}
        for path, count in sorted(file_counts.items(), key=lambda item: (-item[1], item[0]))[:20]
    ]
    since_result = _git(root, ["log", "--all", "--since=30.days",
                               "--format=", "--name-only"])
    for item in hot_files:
        item["last_month"] = sum(
            1 for line in since_result.stdout.splitlines()
            if line.strip().replace("\\", "/") == item["file"]
        )
    first = _git(root, ["log", "--all", "--reverse", "-1",
                        "--format=%H%x1f%aI%x1f%an%x1f%s"])
    first_parts = first.stdout.strip().split("\x1f", 3)
    first_commit = ({"sha": first_parts[0], "date": first_parts[1],
                     "author": first_parts[2], "subject": first_parts[3]}
                    if len(first_parts) == 4 else None)
    return {
        "is_repo": True, "total_commits": total, "branch": branch or "detached",
        "trend": [{"month": month, "commits": count}
                  for month, count in sorted(month_counts.items())],
        "first_commit": first_commit, "last_commit": records[0] if records else None,
        "contributors": contributors, "months": [
            {"month": month, "commits": count}
            for month, count in sorted(month_counts.items())
        ],
        "hot_files": hot_files, "recent": records[:20],
        "stats": {"top_contributor_share":
                  (contributors[0]["commits"] / contributor_total) if contributor_total else 0.0},
    }


def git_file_history(project, rel_path, max_commits=30, explain=False, force=False):
    del force
    max_commits = min(100, max(1, int(max_commits)))
    root, is_repo = _git_context(project)
    path = (root / str(rel_path)).expanduser().resolve()
    try:
        relative = path.relative_to(root).as_posix()
    except ValueError as error:
        raise ValueError("file 必须位于项目根目录内") from error
    if not is_repo:
        return {"file": relative, "total_commits": 0, "commits": [],
                "stats": {"authors": 0, "added": 0, "removed": 0},
                "ai": {"items": [], "cached": False,
                       **({"error": "当前目录不是 Git 仓库"} if explain else {})},
                "is_repo": False}
    log_result = _git(root, [
        "log", "--follow", "-M", f"-n{max_commits}",
        "--format=@@%H%x1f%aI%x1f%an%x1f%s", "--numstat", "--", relative,
    ])
    commits = []
    current_path = relative
    for line in log_result.stdout.splitlines():
        if line.startswith("@@"):
            parts = line[2:].split("\x1f", 3)
            if len(parts) == 4:
                commits.append({
                    "sha": parts[0], "date": parts[1], "author": parts[2],
                    "subject": parts[3], "added": 0, "removed": 0,
                    "hunk_count": 0, "patch_excerpt": "", "_path": current_path,
                    "_rename": None,
                })
            continue
        columns = line.split("\t", 2)
        if len(columns) != 3 or not commits:
            continue
        item = commits[-1]
        item["added"] += int(columns[0]) if columns[0].isdigit() else 0
        item["removed"] += int(columns[1]) if columns[1].isdigit() else 0
        rename = re.search(r"\{(.+?) => (.+?)\}", columns[2])
        if rename:
            prefix, suffix = columns[2][:rename.start()], columns[2][rename.end():]
            old_path = prefix + rename.group(1) + suffix
            new_path = prefix + rename.group(2) + suffix
            item["_path"] = new_path
            item["_rename"] = {"from": old_path, "to": new_path}
            current_path = old_path
        elif " => " in columns[2]:
            old_path, new_path = columns[2].split(" => ", 1)
            item["_path"] = new_path
            item["_rename"] = {"from": old_path, "to": new_path}
            current_path = old_path
        else:
            item["_path"] = columns[2]
    authors, total_added, total_removed = set(), 0, 0
    for index, item in enumerate(commits):
        authors.add(item["author"])
        total_added += item["added"]
        total_removed += item["removed"]
        if index < 3:
            if item["_rename"]:
                item["patch_excerpt"] = (
                    f'Renamed from {item["_rename"]["from"]} to {item["_rename"]["to"]}'
                )
            else:
                patch = _git(root, ["show", "--format=", "--no-ext-diff",
                                    "--unified=2", item["sha"], "--", item["_path"]])
                item["patch_excerpt"] = patch.stdout[:2400]
                item["hunk_count"] = sum(line.startswith("@@") for line in patch.stdout.splitlines())
        del item["_path"]
        del item["_rename"]
    ai = {"items": [], "cached": False}
    if explain:
        ai["error"] = "AI 逐条解读未启用；为避免将本地代码或补丁发送到外部服务，本接口仅提供静态 Git 事实。"
    return {
        "file": relative, "total_commits": len(commits), "commits": commits,
        "stats": {"authors": len(authors), "added": total_added, "removed": total_removed},
        "ai": ai, "is_repo": True,
    }


def faq(pid, project):
    data = inventory.project_inventory(pid, project)
    items = []
    routes = [item for item in data["entries"] if item.get("kind") == "route"]
    if routes:
        items.append({
            "q": "项目有哪些 HTTP/API 入口？",
            "a": f'索引发现 {len(routes)} 条路由。可在「API 接口表」查看处理函数与源码位置。',
            "refs": [{"file": item.get("file_path") or "", "line": item.get("line") or 0}
                     for item in routes[:8]],
        })
    tests = data["tests"]
    if tests.get("stats", {}).get("tests"):
        stats = tests["stats"]
        items.append({
            "q": "测试覆盖情况如何？",
            "a": (f'发现 {stats["tests"]} 个测试符号，覆盖 {stats["covered"]} 个被调用节点；'
                  f'{stats["uncovered"]} 个有调用关系的节点未被测试路径覆盖。'),
            "refs": [{"file": item.get("file_path") or "", "line": 0}
                     for item in tests.get("tests", [])[:8]],
        })
    dependencies = data["deps"]
    if dependencies.get("items"):
        counts = dependencies.get("by_category", {})
        summary = "、".join(f"{key} {count}" for key, count in sorted(counts.items()))
        items.append({
            "q": "项目依赖了哪些主要组件？",
            "a": f'共识别 {dependencies["count"]} 个直接依赖（{summary}）。详见依赖清单。',
            "refs": [{"file": item.get("manifest") or "", "line": 0}
                     for item in dependencies["items"][:8]],
        })
    externals = data["external"]
    if externals:
        names = sorted({hit["name"] for group in externals for hit in group.get("hits", [])})
        items.append({
            "q": "项目连接了哪些外部系统？",
            "a": "静态配置扫描发现：" + "、".join(names) + "。此结果表示配置文本命中，不代表运行时连接状态。",
            "refs": [{"file": hit.get("file_path") or "", "line": hit.get("line") or 0}
                     for group in externals for hit in group.get("hits", [])[:2]][:10],
        })
    tree = data["tree"].get("items", [])
    if tree:
        largest = sorted(tree, key=lambda item: (-item["symbols"], item["path"]))[:5]
        items.append({
            "q": "代码主要分布在哪些目录？",
            "a": "按符号数排序的目录：" + "、".join(
                f'{item["path"]}（{item["symbols"]}）' for item in largest
            ) + "。目录职责为静态启发式分类。",
            "refs": [{"file": item["path"], "line": 0} for item in largest],
        })
    return {"items": items}


_MANUAL_SECTIONS = (
    "overview", "tree", "deps", "external", "entries", "tests",
    "api", "config", "architecture", "er", "faq",
)
_MANUAL_TITLES = {
    "overview": "项目概览", "tree": "目录职责", "deps": "依赖清单",
    "external": "外部系统", "entries": "项目入口", "tests": "测试映射",
    "api": "API 接口", "config": "配置开关", "architecture": "架构关系",
    "er": "实体关系", "faq": "常见问题",
}


def _md_cell(value):
    return str(value if value is not None else "").replace("|", r"\|").replace("\n", " ").replace("\r", " ")


def _md_table(headers, rows, max_rows):
    lines = ["| " + " | ".join(headers) + " |",
             "| " + " | ".join("---" for _ in headers) + " |"]
    for row in rows[:max_rows]:
        lines.append("| " + " | ".join(_md_cell(value) for value in row) + " |")
    if len(rows) > max_rows:
        lines.append(f"\n> 仅显示前 {max_rows} 项，共 {len(rows)} 项。")
    return "\n".join(lines)


def _manual_section_data(pid, project, section, data, detail):
    max_rows = 100 if detail == "full" else 25
    if section == "overview":
        return (f'- 项目：{project.get("name") or Path(project["root"]).name}\n'
                f'- 根目录：`{project["root"]}`\n'
                f'- 索引数据库：`{Path(project["db"]).name}`\n'
                f'- 目录数：{data["tree"]["stats"]["directories"]}；'
                f'依赖数：{data["deps"]["count"]}；'
                f'路由数：{sum(item.get("kind") == "route" for item in data["entries"])}；'
                f'测试符号数：{data["tests"]["stats"]["tests"]}')
    if section == "tree":
        rows = [[item["path"], item["role"], item["files"], item["symbols"], item["dominant_kind"]]
                for item in data["tree"]["items"]]
        return _md_table(["目录", "职责", "文件", "符号", "主要类型"], rows, max_rows)
    if section == "deps":
        rows = [[item["name"], item.get("version"), item.get("category"), item.get("manifest")]
                for item in data["deps"]["items"]]
        return _md_table(["依赖", "版本", "类别", "清单"], rows, max_rows) if rows else "未发现受支持清单中的直接依赖。"
    if section == "external":
        rows = [[group["category"], hit["name"], hit["file_path"], hit["line"], hit["snippet"]]
                for group in data["external"] for hit in group.get("hits", [])]
        return _md_table(["类别", "系统", "文件", "行", "配置片段"], rows, max_rows) if rows else "未发现已知外部系统配置命中。"
    if section == "entries":
        rows = [[item.get("kind"), item.get("name"), item.get("file_path"), item.get("line"), item.get("reason")]
                for item in data["entries"]]
        return _md_table(["类型", "入口", "文件", "行", "依据"], rows, max_rows) if rows else "未发现入口。"
    if section == "tests":
        result = data["tests"]
        stats = result["stats"]
        rows = [[item["name"], item["file_path"]] for item in result.get("tests", [])]
        uncovered = [[item["name"], item["kind"], item["file_path"], item["callers"]]
                     for item in result.get("uncovered", [])]
        parts = [f'测试符号 {stats["tests"]}；覆盖节点 {stats["covered"]}；未覆盖节点 {stats["uncovered"]}。']
        if rows:
            parts.extend(["\n**测试文件与符号**\n", _md_table(["测试", "文件"], rows, max_rows)])
        if uncovered:
            parts.extend(["\n**未覆盖热点**\n", _md_table(["符号", "类型", "文件", "调用者"], uncovered, max_rows)])
        return "\n".join(parts)
    if section == "api":
        table = api_table(pid, project, limit=max_rows)
        return table["markdown"]
    if section == "config":
        config = config_switches(project)
        rows = [[item["key"], item["value"], item["type"],
                 ", ".join(entry["file"] for entry in item["files"])]
                for item in config["switches"]]
        return _md_table(["配置项", "值", "类型", "文件"], rows, max_rows) if rows else "未发现可解析配置项。"
    if section == "architecture":
        return architecture(project)["mermaid"]
    if section == "er":
        result = er_diagram(project, limit=max_rows)
        rows = [[entity["table"], entity["kind"], entity["file_path"], entity["line"],
                 ", ".join(field["name"] for field in entity["fields"])]
                for entity in result["entities"]]
        return (result["mermaid"] + "\n\n" +
                _md_table(["表", "类型", "源码", "行", "字段"], rows, max_rows))
    if section == "faq":
        items = faq(pid, project)["items"]
        return "\n\n".join(
            f'**Q: {item["q"]}**\n\n{item["a"]}\n\n'
            + ("依据：" + "、".join(
                f'`{ref["file"]}:{ref["line"]}`' for ref in item["refs"]
            ) if item["refs"] else "")
            for item in items
        ) or "目前没有足够的静态数据生成常见问题。"
    return ""


def manual(pid, project, sections=None, detail="full"):
    if detail not in {"full", "compact"}:
        raise ValueError("detail 必须是 full 或 compact")
    if isinstance(sections, str):
        sections = [item.strip() for item in sections.split(",") if item.strip()]
    selected = list(sections or _MANUAL_SECTIONS)
    unknown = [section for section in selected if section not in _MANUAL_SECTIONS]
    if unknown:
        raise ValueError("未知说明书章节：" + ", ".join(unknown))
    data = inventory.project_inventory(pid, project)
    built = []
    for section in selected:
        content = _manual_section_data(pid, project, section, data, detail)
        if content:
            built.append({"id": section, "title": _MANUAL_TITLES[section], "markdown": content})
    subject = project.get("name") or Path(project["root"]).name or "项目"
    lines = [f"# {subject} 项目说明书", "", "## 目录"]
    for index, section in enumerate(built, 1):
        lines.append(f"{index}. [{section['title']}](#{index}-{section['title']})")
    lines.extend(["", "---"])
    for index, section in enumerate(built, 1):
        lines.extend(["", f"## {index}. {section['title']}", "", section["markdown"], ""])
    return {
        "markdown": "\n".join(lines).strip() + "\n", "sections": built,
        "meta": {"subject": subject, "detail": detail, "section_count": len(built)},
        "filename": f"{subject}-项目说明书.md",
    }


def architecture(project, limit=1200):
    limit = min(2000, max(1, int(limit)))
    con = sqlite3.connect(f"file:{project['db']}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        nodes = [dict(row) for row in con.execute(
            "SELECT id,kind,name,qualified_name,file_path,start_line FROM nodes "
            "WHERE COALESCE(file_path,'') <> ''"
        )]
        degree = {node["id"]: 0 for node in nodes}
        calls = []
        for row in con.execute(
            "SELECT source,target FROM edges WHERE kind='calls'"
        ):
            source, target = row["source"], row["target"]
            if source in degree:
                degree[source] += 1
            calls.append((source, target))
    finally:
        con.close()

    by_id = {node["id"]: node for node in nodes}
    by_layer = {}
    for node in nodes:
        if inventory.is_noise_path(node.get("file_path") or ""):
            continue
        layer_name = _architecture_layer(node.get("file_path"))
        row = by_layer.setdefault(layer_name, {
            "name": layer_name, "roles": set(), "symbols": [], "count": 0,
            "_files": set(),
        })
        row["count"] += 1
        row["_files"].add(node["file_path"])
        role, _ = inventory.module_role(layer_name)
        row["roles"].add(role)
        row["symbols"].append({
            "id": node["id"], "name": node.get("qualified_name") or node.get("name") or "",
            "kind": node.get("kind") or "", "file_path": node.get("file_path") or "",
            "line": node.get("start_line") or 0, "calls": degree.get(node["id"], 0),
        })

    layers = []
    layer_by_file = {}
    for layer_name, layer in by_layer.items():
        for file_path in layer["_files"]:
            layer_by_file[file_path] = layer_name
        symbols = sorted(
            layer["symbols"], key=lambda item: (-item["calls"], item["file_path"], item["line"])
        )[:8]
        layers.append({
            "name": layer_name,
            "roles": "、".join(sorted(layer["roles"])),
            "symbols": symbols, "count": layer["count"],
        })
    layers.sort(key=lambda item: (-item["count"], item["name"].casefold()))
    layers = layers[:limit]
    included_layers = {item["name"] for item in layers}

    flow_weights = {}
    for source_id, target_id in calls:
        source, target = by_id.get(source_id), by_id.get(target_id)
        if not source or not target:
            continue
        source_layer = layer_by_file.get(source.get("file_path"))
        target_layer = layer_by_file.get(target.get("file_path"))
        if (source_layer and target_layer and source_layer != target_layer
                and source_layer in included_layers and target_layer in included_layers):
            key = (source_layer, target_layer)
            flow_weights[key] = flow_weights.get(key, 0) + 1
    flows = [
        {"from": source, "to": target, "weight": weight}
        for (source, target), weight in sorted(
            flow_weights.items(), key=lambda item: (-item[1], item[0])
        )
    ]
    external = inventory.external_systems(project["root"])
    components = [
        {"name": layer["name"], "role": layer["roles"], "symbols": layer["count"]}
        for layer in layers
    ]
    datastores = [
        {"category": item["category"], "systems": sorted({
            hit["name"] for hit in item.get("hits", [])
        }), "count": item.get("count", 0)}
        for item in external if item.get("category") in {"database", "cache", "object_storage"}
    ]
    mermaid = ["flowchart LR"]
    for layer in layers:
        label = f'{layer["name"]}\\n{layer["roles"]} ({layer["count"]})'
        mermaid.append(f'  {_mermaid_id(layer["name"])}["{label.replace(chr(34), chr(39))}"]')
    for edge in flows:
        mermaid.append(
            f'  {_mermaid_id(edge["from"])} -->|{edge["weight"]}| {_mermaid_id(edge["to"])}'
        )
    return {
        "layers": layers, "flows": flows, "external": external,
        "components": components, "datastores": datastores,
        "mermaid": "\n".join(mermaid),
        "stats": {"layers": len(layers), "flows": len(flows), "components": len(components),
                  "symbols": sum(layer["count"] for layer in layers)},
    }


def _to_snake(value):
    value = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(value or ""))
    value = re.sub(r"([A-Z])([A-Z][a-z])", r"\1_\2", value)
    return value.lower()


def _entity_table_name(root, node):
    name = node.get("name") or ""
    default = _to_snake(re.sub(r"(Entity|Model|Record|Table|Document|Schema)$", "", name,
                               flags=re.I)) or _to_snake(name)
    file_path = str(node.get("file_path") or "").replace("\\", "/")
    source_path = (Path(root) / file_path).resolve()
    root_path = Path(root).resolve()
    try:
        source_path.relative_to(root_path)
    except ValueError:
        return default
    try:
        with source_path.open("r", encoding="utf-8", errors="replace") as source:
            lines = source.readlines()
    except OSError:
        return default
    start = max(0, int(node.get("start_line") or 1) - 20)
    end = max(start, int(node.get("start_line") or 1) - 1)
    header = "".join(lines[start:end])
    match = re.search(
        r"""@(?:Table|TableName)\s*(?:\(\s*(?:name\s*=\s*)?)?["']([^"']+)["']""",
        header,
    )
    return match.group(1) if match else default


def er_diagram(project, limit=300):
    limit = min(600, max(1, int(limit)))
    con = sqlite3.connect(f"file:{project['db']}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        node_columns = {row["name"] for row in con.execute("PRAGMA table_info(nodes)")}
        optional = [column for column in ("qualified_name", "signature", "language")
                    if column in node_columns]
        selected = ["id", "kind", "name", "file_path", "start_line", "end_line"] + optional
        candidates = [dict(row) for row in con.execute(
            f"SELECT {','.join(selected)} FROM nodes "
            "WHERE kind IN ('class','interface','struct','enum') "
            "AND COALESCE(file_path,'') <> '' ORDER BY file_path,start_line"
        )]
        candidates = [
            node for node in candidates
            if not inventory.is_noise_path(node["file_path"])
            and (_ENTITY_PATH.search(node["file_path"].replace("\\", "/"))
                 or _ENTITY_NAME.search(node.get("name") or ""))
        ][:limit]
        ext_edges = [dict(row) for row in con.execute(
            "SELECT source,target,kind FROM edges WHERE kind IN ('extends','implements')"
        )]
        edge_columns = {row["name"] for row in con.execute("PRAGMA table_info(edges)")}
        reference_edges = ([dict(row) for row in con.execute(
            "SELECT source,target,kind FROM edges WHERE kind='references'"
        )] if {"source", "target", "kind"} <= edge_columns else [])
        all_nodes = {
            row["id"]: dict(row) for row in con.execute(
                "SELECT id,name,kind,file_path,start_line FROM nodes"
            )
        }
    finally:
        con.close()

    candidates_by_id = {node["id"]: node for node in candidates}
    by_name = {}
    for node in candidates:
        by_name.setdefault((node.get("name") or "").casefold(), []).append(node)
        by_name.setdefault((node.get("qualified_name") or "").casefold(), []).append(node)
    fields_by_id, entities = {}, []
    fields_con = sqlite3.connect(f"file:{project['db']}?mode=ro", uri=True)
    fields_con.row_factory = sqlite3.Row
    try:
        for node in candidates:
            fields = flow._class_fields(fields_con, node.get("name"), node.get("file_path"))
            inherited_from = []
            for edge in ext_edges:
                if edge["source"] != node["id"]:
                    continue
                base = all_nodes.get(edge["target"])
                if not base:
                    continue
                inherited_from.append(base.get("name") or "")
                existing = {field.get("name") for field in fields}
                fields.extend(
                    {**field, "inherited": True}
                    for field in flow._class_fields(
                        fields_con, base.get("name"), base.get("file_path")
                    )
                    if field.get("name") not in existing
                )
            fields_by_id[node["id"]] = fields
            columns = []
            for field in fields:
                declaration = " ".join(str(field.get(key) or "")
                                       for key in ("signature", "type", "return_type"))
                annotations = re.findall(r"@[\w.]+(?:\([^)]*\))?", declaration)
                primary = bool(re.search(r"@(?:Id|EmbeddedId)\b", declaration)
                               or (field.get("name") or "").casefold() == "id")
                columns.append({
                    "name": field.get("name") or "", "type": field.get("type") or "Object",
                    "line": field.get("start_line") or 0, "primary_key": primary,
                    "annotations": annotations, "inherited": bool(field.get("inherited")),
                })
            entities.append({
                "id": node["id"], "name": node.get("name") or "",
                "qualified_name": node.get("qualified_name") or node.get("name") or "",
                "kind": node.get("kind") or "", "table": _entity_table_name(project["root"], node),
                "file_path": node.get("file_path") or "", "line": node.get("start_line") or 0,
                "fields": columns, "inherited_from": inherited_from,
            })
    finally:
        fields_con.close()

    relationships, seen = [], set()
    for edge in ext_edges:
        source = candidates_by_id.get(edge["source"])
        target = candidates_by_id.get(edge["target"])
        if source and target and source["id"] != target["id"]:
            key = (source["id"], target["id"], edge["kind"])
            if key not in seen:
                seen.add(key)
                relationships.append({
                    "source": source["id"], "target": target["id"],
                    "source_name": source.get("name") or "", "target_name": target.get("name") or "",
                    "field": "", "kind": edge["kind"], "cardinality": "inherits",
                })
    for node in candidates:
        for field in fields_by_id.get(node["id"], []):
            field_type = str(field.get("type") or "")
            generic = re.search(r"<\s*([\w.$]+)", field_type)
            typ = generic.group(1) if generic else field_type
            simple = re.sub(r"(\[\]|[?*&])+$", "", typ).rsplit(".", 1)[-1].strip()
            targets = by_name.get(simple.casefold(), [])
            target = next((item for item in targets if item["id"] != node["id"]), None)
            if not target:
                continue
            collection = bool(re.search(r"\b(?:List|Set|Collection|Iterable|array)\b|\[\]",
                                        field_type, re.I))
            key = (node["id"], target["id"], field.get("name") or "")
            if key in seen:
                continue
            seen.add(key)
            relationships.append({
                "source": node["id"], "target": target["id"],
                "source_name": node.get("name") or "", "target_name": target.get("name") or "",
                "field": field.get("name") or "", "kind": "field-reference",
                "cardinality": "one-to-many" if collection else "many-to-one",
            })
    for edge in reference_edges:
        source = candidates_by_id.get(edge["source"])
        target = candidates_by_id.get(edge["target"])
        if source and target and source["id"] != target["id"]:
            key = (source["id"], target["id"], "references")
            if key not in seen:
                seen.add(key)
                relationships.append({
                    "source": source["id"], "target": target["id"],
                    "source_name": source.get("name") or "", "target_name": target.get("name") or "",
                    "field": "", "kind": "references", "cardinality": "unknown",
                })
    mermaid = ["erDiagram"]
    for entity in entities:
        mermaid.append(f'  {_mermaid_id(entity["table"])} {{')
        for field in entity["fields"]:
            column_type = re.sub(r"[<>?, ]+", "_", field["type"] or "Object")
            field_name = re.sub(r"[^\w]", "_", field["name"] or "field")
            pk = " PK" if field["primary_key"] else ""
            mermaid.append(f'    {column_type} {field_name}{pk}')
        if not entity["fields"]:
            mermaid.append(f'    string _no_fields "No parsed fields"')
        mermaid.append(f'  }}')
    for relationship in relationships:
        source_table = next((item["table"] for item in entities
                             if item["id"] == relationship["source"]), "")
        target_table = next((item["table"] for item in entities
                             if item["id"] == relationship["target"]), "")
        if not source_table or not target_table:
            continue
        if relationship["cardinality"] == "many-to-one":
            cardinality = "}o--||"
        elif relationship["cardinality"] == "one-to-many":
            cardinality = "||--o{"
        elif relationship["cardinality"] == "inherits":
            cardinality = "||--||"
        else:
            cardinality = "}o--o{"
        label = relationship["field"] or relationship["kind"]
        mermaid.append(
            f'  {_mermaid_id(source_table)} {cardinality} {_mermaid_id(target_table)} : '
            f'"{label.replace(chr(34), chr(39))}"'
        )
    return {
        "entities": entities, "relationships": relationships,
        "mermaid": "\n".join(mermaid),
        "stats": {"entities": len(entities), "relationships": len(relationships),
                  "fields": sum(len(item["fields"]) for item in entities)},
    }


def api_table(pid, project, limit=600, with_params=False):
    routes = flow.list_routes(pid)
    routes = routes[:min(1000, max(1, int(limit)))]
    nodes = _route_nodes(project["db"], routes)
    items = []
    for route in routes:
        node = nodes.get(route.get("handler_node_id"), {})
        item = {
            "method": str(route.get("method") or "GET").upper(),
            "path": route.get("path") or "",
            "handler": route.get("handler_name") or node.get("name") or
                       route.get("view_class") or "unresolved",
            "view_class": route.get("view_class") or "",
            "file_path": route.get("file_path") or node.get("file_path") or "",
            "line": route.get("line") or node.get("start_line") or 0,
            "domain": _path_group(route.get("path")),
        }
        if with_params:
            spec = flow.route_spec(pid, project, route)
            item["params"] = spec.get("request") or {}
        items.append(item)

    groups = {}
    for item in items:
        groups[item["domain"]] = groups.get(item["domain"], 0) + 1
    markdown = [
        "| Method | Path | Handler | Domain | Source |",
        "|---|---|---|---|---|",
    ]
    for item in items:
        source = f'{item["file_path"]}:{item["line"]}' if item["file_path"] else ""
        fields = (item["method"], item["path"], item["handler"], item["domain"], source)
        markdown.append("| " + " | ".join(
            str(value).replace("|", r"\|").replace("\r", " ").replace("\n", " ")
            for value in fields
        ) + " |")
    return {
        "items": items, "markdown": "\n".join(markdown),
        "stats": {"routes": len(items), "groups": len(groups)},
    }


# 手册签名索引使用 er()；保留 er_diagram() 作为具名实现。
er = er_diagram
