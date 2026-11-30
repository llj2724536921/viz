# -*- coding: utf-8 -*-
"""Deterministic symbol-level semantic fingerprints for local source files."""
import ast
import difflib
import hashlib
import json
import re
from pathlib import PurePosixPath

PY_EXT = {".py"}
BRACE_EXT = {
    ".c", ".cc", ".cpp", ".cs", ".go", ".h", ".hpp", ".java", ".js",
    ".jsx", ".kt", ".php", ".rs", ".scala", ".swift", ".ts", ".tsx",
}
CTRL_NODES = (
    ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.With, ast.AsyncWith,
    ast.Raise, ast.Return, ast.Break, ast.Continue, ast.Assert, ast.Yield,
    ast.YieldFrom, ast.Await, ast.Lambda,
)
DEPTH_NODES = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.With, ast.AsyncWith)
if hasattr(ast, "Match"):
    CTRL_NODES += (ast.Match,)
    DEPTH_NODES += (ast.Match,)

_CLASS_RE = re.compile(r"\b(?:class|interface|struct|enum|trait|record)\s+([A-Za-z_$][\w$]*)[^{;]*\{")
_METHOD_RE = re.compile(
    r"(?:(?:public|private|protected|static|final|abstract|async|export|default|"
    r"virtual|override|inline|extern|synchronized|native|const|constexpr|"
    r"@[A-Za-z_$][\w$]*(?:\([^)]*\))?)\s+)*"
    r"[\w$<>.,\[\]?*&:]+\s+([A-Za-z_$][\w$]*)\s*\("
)
_TOKEN_RE = re.compile(r"[A-Za-z_$][\w$]*|\d+(?:\.\d+)?|==|!=|<=|>=|=>|->|&&|\|\||\+\+|--|::|\S")
_NOT_METHOD = {
    "if", "for", "while", "switch", "catch", "return", "throw", "new",
    "sizeof", "typeof", "synchronized", "assert", "do", "try", "with",
}
_CTRL_WORDS = {"if", "for", "while", "switch", "catch", "throw", "return", "try"}


def stable_key(file_path, kind, qualified):
    return f"{file_path}|{kind}|{qualified}"


def lang_of(file_path):
    suffix = PurePosixPath(str(file_path).replace("\\", "/")).suffix.lower()
    if suffix in PY_EXT:
        return "python"
    if suffix in BRACE_EXT:
        return "brace"
    return "other"


def _hash(value):
    if not isinstance(value, str):
        value = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _sig_of_fn(node):
    decorators = ",".join(ast.unparse(item) for item in node.decorator_list)
    returns = ast.unparse(node.returns) if node.returns else ""
    return f"{'async ' if isinstance(node, ast.AsyncFunctionDef) else ''}{ast.unparse(node.args)}->{returns}|{decorators}"


def _sig_of_class(node):
    bases = ",".join(ast.unparse(item) for item in node.bases)
    keywords = ",".join(ast.unparse(item) for item in node.keywords)
    decorators = ",".join(ast.unparse(item) for item in node.decorator_list)
    return f"({bases})|{keywords}|{decorators}"


def _walk_without_nested(node):
    stack = list(ast.iter_child_nodes(node))
    while stack:
        item = stack.pop()
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        yield item
        stack.extend(ast.iter_child_nodes(item))


def _calls_of(node, own_name):
    calls = set()
    for item in _walk_without_nested(node):
        if isinstance(item, ast.Call):
            name = ast.unparse(item.func)
            if name.split(".")[-1] != own_name:
                calls.add(name)
    return sorted(calls)


def _ctrl_of(node):
    counts = {}
    for item in _walk_without_nested(node):
        if isinstance(item, CTRL_NODES):
            name = type(item).__name__
            counts[name] = counts.get(name, 0) + 1
    return counts


def _max_depth(node):
    maximum = 0

    def visit(item, depth):
        nonlocal maximum
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            return
        if isinstance(item, DEPTH_NODES):
            depth += 1
        maximum = max(maximum, depth)
        for child in ast.iter_child_nodes(item):
            visit(child, depth)

    for child in ast.iter_child_nodes(node):
        visit(child, 0)
    return maximum


def _body_hash(body):
    return _hash(ast.dump(ast.Module(body=body, type_ignores=[]), include_attributes=False))


def _fp_from_nodes(node, file_path, kind, qualified, body=None):
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        signature = _sig_of_fn(node)
        sig_hash = _hash(signature)
        body = node.body
        own_name = node.name
    elif isinstance(node, ast.ClassDef):
        sig_hash = _hash(_sig_of_class(node))
        body = body if body is not None else [
            item for item in node.body
            if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        ]
        own_name = node.name
    else:
        body = body or []
        sig_hash = _hash("")
        own_name = ""
    calls = _calls_of(ast.Module(body=body, type_ignores=[]), own_name)
    controls = _ctrl_of(ast.Module(body=body, type_ignores=[]))
    return {
        "key": stable_key(file_path, kind, qualified),
        "file_path": file_path, "kind": kind, "qualified": qualified,
        "start_line": getattr(node, "lineno", 1),
        "end_line": getattr(node, "end_lineno", getattr(node, "lineno", 1)),
        "sig_hash": sig_hash, "body_hash": _body_hash(body),
        "call_hash": _hash(calls), "calls": calls,
        "ctrl_hash": _hash(controls), "controls": controls,
        "depth": _max_depth(ast.Module(body=body, type_ignores=[])),
        "precision": "high",
    }


def _py_symbols(source, file_path):
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, TypeError):
        return [{
            "key": stable_key(file_path, "file", PurePosixPath(file_path).stem),
            "file_path": file_path, "kind": "file",
            "qualified": PurePosixPath(file_path).stem,
            "start_line": 1, "end_line": max(1, source.count("\n") + 1),
            "sig_hash": _hash(""), "body_hash": _hash(source),
            "call_hash": _hash([]), "calls": [], "ctrl_hash": _hash({}),
            "controls": {}, "depth": 0, "precision": "low",
        }]

    output = []

    def walk(body, parent=""):
        for node in body:
            if isinstance(node, ast.ClassDef):
                qualified = f"{parent}::{node.name}" if parent else node.name
                output.append(_fp_from_nodes(node, file_path, "class", qualified))
                walk(node.body, qualified)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qualified = f"{parent}::{node.name}" if parent else node.name
                kind = "method" if parent else "function"
                output.append(_fp_from_nodes(node, file_path, kind, qualified))
                walk(node.body, qualified)

    walk(tree.body)
    return output


def _strip_comments_strings(source):
    output = []
    i, size = 0, len(source)
    while i < size:
        if source.startswith("//", i):
            while i < size and source[i] != "\n":
                output.append(" ")
                i += 1
            continue
        if source.startswith("/*", i):
            output.extend("  ")
            i += 2
            while i < size and not source.startswith("*/", i):
                output.append("\n" if source[i] == "\n" else " ")
                i += 1
            if i < size:
                output.extend("  ")
                i += 2
            continue
        if source[i] in {"'", '"', "`"}:
            quote = source[i]
            output.extend('""')
            i += 1
            while i < size:
                if source[i] == "\\":
                    output.append("\n" if source[i] == "\n" else " ")
                    if i + 1 < size:
                        output.append("\n" if source[i + 1] == "\n" else " ")
                        i += 2
                    else:
                        i += 1
                    continue
                if source[i] == quote:
                    i += 1
                    break
                output.append("\n" if source[i] == "\n" else " ")
                i += 1
            continue
        output.append(source[i])
        i += 1
    return "".join(output)


def _matching_brace(source, start):
    depth = 0
    for index in range(start, len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return index + 1
    return len(source)


def _matching_delimiter(source, start, opening, closing):
    depth = 0
    for index in range(start, len(source)):
        if source[index] == opening:
            depth += 1
        elif source[index] == closing:
            depth -= 1
            if depth == 0:
                return index
    return -1


def _brace_symbols(source, file_path):
    clean = _strip_comments_strings(source)
    classes = []
    for match in _CLASS_RE.finditer(clean):
        opening = clean.find("{", match.start(), match.end())
        end = _matching_brace(clean, opening)
        classes.append({"name": match.group(1), "start": match.start(),
                        "open": opening, "end": end})
    output = []
    occupied = set()
    for match in _METHOD_RE.finditer(clean):
        name = match.group(1)
        if name in _NOT_METHOD:
            continue
        open_paren = clean.find("(", match.start(), match.end())
        declaration_prefix = match.group(0).rsplit(name, 1)[0]
        if any(word in _CTRL_WORDS for word in _TOKEN_RE.findall(declaration_prefix)):
            continue
        close_paren = _matching_delimiter(clean, open_paren, "(", ")")
        if close_paren < 0:
            continue
        body_open = clean.find("{", close_paren + 1)
        semicolon = clean.find(";", close_paren + 1)
        if semicolon >= 0 and semicolon < body_open:
            continue
        if close_paren < 0 or body_open < 0:
            continue
        body_end = _matching_brace(clean, body_open)
        if body_end <= body_open or match.start() in occupied:
            continue
        parent = next((item for item in reversed(classes)
                       if item["start"] < match.start() < item["end"]), None)
        qualified = f"{parent['name']}::{name}" if parent else name
        kind = "method" if parent else "function"
        span = clean[match.start():body_end]
        tokens = _TOKEN_RE.findall(span)
        signature = _TOKEN_RE.findall(clean[match.start():close_paren + 1])
        calls = sorted({
            tokens[index] for index in range(len(tokens) - 1)
            if re.fullmatch(r"[A-Za-z_$][\w$]*", tokens[index])
            and tokens[index + 1] == "("
            and tokens[index] not in _NOT_METHOD
            and tokens[index] != name
        })
        controls = {word: tokens.count(word) for word in sorted(_CTRL_WORDS) if word in tokens}
        depth = maximum = 0
        for token in tokens:
            if token == "{":
                depth += 1
                maximum = max(maximum, depth)
            elif token == "}":
                depth = max(0, depth - 1)
        output.append({
            "key": stable_key(file_path, kind, qualified),
            "file_path": file_path, "kind": kind, "qualified": qualified,
            "start_line": clean.count("\n", 0, match.start()) + 1,
            "end_line": clean.count("\n", 0, body_end) + 1,
            "sig_hash": _hash(signature), "body_hash": _hash(tokens),
            "call_hash": _hash(calls), "calls": calls,
            "ctrl_hash": _hash(controls), "controls": controls,
            "depth": maximum, "precision": "low",
        })
        occupied.add(match.start())
    return output or [{
        "key": stable_key(file_path, "file", PurePosixPath(file_path).stem),
        "file_path": file_path, "kind": "file",
        "qualified": PurePosixPath(file_path).stem,
        "start_line": 1, "end_line": max(1, source.count("\n") + 1),
        "sig_hash": _hash(""), "body_hash": _hash(_TOKEN_RE.findall(clean)),
        "call_hash": _hash([]), "calls": [], "ctrl_hash": _hash({}),
        "controls": {}, "depth": 0, "precision": "low",
    }]


def symbols_of(source, file_path):
    language = lang_of(file_path)
    if language == "python":
        return _py_symbols(source, file_path)
    if language == "brace":
        return _brace_symbols(source, file_path)
    return [{
        "key": stable_key(file_path, "file", PurePosixPath(file_path).stem),
        "file_path": file_path, "kind": "file",
        "qualified": PurePosixPath(file_path).stem,
        "start_line": 1, "end_line": max(1, source.count("\n") + 1),
        "sig_hash": _hash(""), "body_hash": _hash(_TOKEN_RE.findall(source)),
        "call_hash": _hash([]), "calls": [], "ctrl_hash": _hash({}),
        "controls": {}, "depth": 0, "precision": "low",
    }]


def classify(old, new):
    if old is None:
        return "add", ["added"]
    if new is None:
        return "del", ["deleted"]
    sig = old["sig_hash"] != new["sig_hash"]
    body = old["body_hash"] != new["body_hash"]
    calls = old["call_hash"] != new["call_hash"]
    ctrl = old["ctrl_hash"] != new["ctrl_hash"]
    if not (sig or body or calls or ctrl):
        return "unchanged", []
    changed = [name for name, value in (("sig", sig), ("logic", body),
                                         ("callgraph", calls), ("branch", ctrl)) if value]
    if sig and (body or calls or ctrl):
        return "mixed", changed
    if calls and ctrl:
        return "mixed", changed
    if sig:
        return "sig", changed
    if calls:
        return "callgraph", changed
    if ctrl:
        return "branch", changed
    return "logic", changed


def _delta_text(old, new, change_type):
    if change_type == "add":
        return f"新增 {new['kind']} {new['qualified']}"
    if change_type == "del":
        return f"删除 {old['kind']} {old['qualified']}"
    if change_type == "rename":
        return f"重命名 {old['qualified']} → {new['qualified']}"
    details = []
    if old["sig_hash"] != new["sig_hash"]:
        details.append("函数签名发生变化")
    removed, added = sorted(set(old.get("calls", [])) - set(new.get("calls", []))), \
        sorted(set(new.get("calls", [])) - set(old.get("calls", [])))
    if added:
        details.append(f"新增调用 {', '.join(added)}")
    if removed:
        details.append(f"去掉调用 {', '.join(removed)}")
    for name in sorted(set(old.get("controls", {})) | set(new.get("controls", {}))):
        before, after = old.get("controls", {}).get(name, 0), new.get("controls", {}).get(name, 0)
        if before != after:
            details.append(f"{name} 数量 {before}→{after}")
    if old.get("depth") != new.get("depth"):
        details.append(f"最大嵌套 {old.get('depth')}→{new.get('depth')}")
    return "；".join(details) if details else "函数体逻辑发生变化"


def diff_symbols(old_symbols, new_symbols):
    old_by_key = {item["key"]: item for item in old_symbols}
    new_by_key = {item["key"]: item for item in new_symbols}
    pairs = []
    remaining_old, remaining_new = set(old_by_key), set(new_by_key)
    for key in sorted(remaining_old & remaining_new):
        old, new = old_by_key[key], new_by_key[key]
        change_type, flags = classify(old, new)
        pairs.append({"change_type": change_type, "flags": flags, "old": old, "new": new,
                      "description": _delta_text(old, new, change_type)})
        remaining_old.remove(key)
        remaining_new.remove(key)
    old_hashes, new_hashes = {}, {}
    for key in remaining_old:
        item = old_by_key[key]
        if item["kind"] not in {"class", "file"}:
            old_hashes.setdefault(item["body_hash"], []).append(key)
    for key in remaining_new:
        item = new_by_key[key]
        if item["kind"] not in {"class", "file"}:
            new_hashes.setdefault(item["body_hash"], []).append(key)
    for body_hash in sorted(old_hashes.keys() & new_hashes.keys()):
        if len(old_hashes[body_hash]) == len(new_hashes[body_hash]) == 1:
            old_key, new_key = old_hashes[body_hash][0], new_hashes[body_hash][0]
            old, new = old_by_key[old_key], new_by_key[new_key]
            pairs.append({"change_type": "rename", "flags": ["renamed"], "old": old, "new": new,
                          "description": _delta_text(old, new, "rename")})
            remaining_old.remove(old_key)
            remaining_new.remove(new_key)
    for key in sorted(remaining_old):
        old = old_by_key[key]
        pairs.append({"change_type": "del", "flags": ["deleted"], "old": old, "new": None,
                      "description": _delta_text(old, None, "del")})
    for key in sorted(remaining_new):
        new = new_by_key[key]
        pairs.append({"change_type": "add", "flags": ["added"], "old": None, "new": new,
                      "description": _delta_text(None, new, "add")})
    return pairs


def diff_text(file_path, old_source, new_source):
    return "".join(difflib.unified_diff(
        old_source.splitlines(keepends=True), new_source.splitlines(keepends=True),
        fromfile=f"a/{file_path}", tofile=f"b/{file_path}",
    ))


def _fp_brief(fingerprint):
    if not fingerprint:
        return None
    return {key: fingerprint.get(key) for key in (
        "key", "file_path", "kind", "qualified", "start_line", "end_line", "precision",
        "sig_hash", "body_hash", "call_hash", "ctrl_hash", "depth",
    )}
