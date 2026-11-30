# -*- coding: utf-8 -*-
"""节点深度解析：作用(docstring)、输入(参数)、输出(返回)、内部逻辑(源码)、
依赖变量(引用边+局部赋值)、副作用(启发式扫描)。

纯静态解析，不引入任何第三方库（AST 级别解析留给可选 AI 摘要）。
"""
import re
import sqlite3
from pathlib import Path

RE_DEF_PY = re.compile(r"def\s+([A-Za-z_]\w*)\s*\((.*?)\)\s*(?:->\s*([^:]+))?\s*:", re.S)
RE_DEF_TS = re.compile(r"(?:function\s+|(?:export\s+)?(?:async\s+)?(?:function\s+)?([A-Za-z_$][\w$]*)\s*\()")
RE_RETURN_PY = re.compile(r"^\s*(?:return\s+(?P<v>.*)|yield\s+(?P<y>.*))$")
RE_ASSIGN = re.compile(r"^\s*(?P<name>[A-Za-z_]\w*)\s*(?::[^=]+)?=\s*(?P<val>.*)$")
RE_GLOBAL_DECL = re.compile(r"^\s*global\s+(.+)$")

# 副作用启发式：token -> 分类
SIDE_EFFECT_TOKENS = [
    # 数据库 / 存储
    (r"\b(execute|executemany|commit|rollback|cursor|connect)\s*\(", "数据库"),
    (r"\b(db|session|conn|engine|cursor|client|repo|dao)\s*\.\s*(add|flush|delete|commit|rollback|execute|executemany|update|insert|save|remove)\s*\(", "数据库写(ORM)"),
    (r"\b(minio|Minio)\s*\.", "MinIO 存储"),
    (r"\b(put_object|get_object|remove_object|stat_object|fput_object)\s*\(", "MinIO 存储"),
    (r"\b(redis|aioredis)\s*\.", "Redis"),
    (r"\.(save|delete|upload|download|remove|write_text|write_bytes)\s*\(", "存储/文件"),
    (r"\bopen\s*\(", "文件 I/O"),
    (r"\b(Path|os\.path)\b.*(\.write|\.mkdir|\.unlink|\.rename)", "文件系统"),
    # 网络
    (r"\b(requests|httpx|urllib|aiohttp|httpx)\.\s*(get|post|put|patch|delete|request)\s*\(", "外部 HTTP 请求"),
    (r"subprocess\.(run|Popen|call|check_output)\s*\(", "子进程"),
    (r"\bos\.(system|popen|remove|rename|makedirs|rmdir)\s*\(", "OS 操作"),
    # 日志 / 输出
    (r"\b(logger|logging|log)\b.*\.(info|warning|error|debug|exception)\s*\(", "日志"),
    (r"\bprint\s*\(", "标准输出"),
    # 全局变量写入
    (r"global\s+\w+", "全局变量"),
    # 邮件/通知
    (r"\b(smtplib|send_email|send_mail|send_message)\b", "邮件/通知"),
]
SIDE_EFFECT_TOKENS_TS = [
    (r"\b(fetch|axios\.|got\.|superagent\.)\s*\(?", "外部 HTTP 请求"),
    (r"\bconsole\.(log|warn|error|debug)\s*\(", "控制台输出"),
    (r"\bfs\.(writeFile|appendFile|unlink|rm|mkdir|rename|copyFile)\s*\(", "文件系统"),
    (r"\bchild_process\.(exec|spawn|fork)\s*\(", "子进程"),
    (r"\bprocess\.env", "环境变量读取"),
    (r"\.(save|delete|remove|upload|download)\s*\(", "存储/文件"),
]


def _lang_of(row, ext):
    lang = row.get("language") or ""
    if lang:
        return lang
    return {"py": "python", "ts": "typescript", "tsx": "tsx", "js": "javascript",
            "jsx": "javascript"}.get(ext, "python")


def _source(root, file_path, start, end):
    p = Path(root) / file_path
    try:
        raw = p.read_bytes()
    except OSError:
        return [], ""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("gbk", errors="replace")
    lines = text.splitlines()
    body = lines[max(0, start - 1): end]
    return body, "\n".join(body)


def _expand_thin_anchor(root, file_path, start, end, min_lines=8, max_lines=160):
    p = Path(file_path)
    if not p.is_absolute():
        p = Path(root) / p
    try:
        raw = p.read_bytes()
    except OSError:
        return []
    try:
        lines = raw.decode("utf-8").splitlines()
    except UnicodeDecodeError:
        lines = raw.decode("gbk", errors="replace").splitlines()

    start = max(1, int(start or 1))
    end = max(start, int(end or start))
    max_lines = max(1, int(max_lines))
    if end - start + 1 >= min_lines:
        return lines[start - 1:min(end, len(lines))]
    if start > len(lines):
        return []

    first = start - 1
    last = min(len(lines), first + max_lines)
    ext = Path(file_path).suffix.lower()
    if ext == ".py":
        def_line = next(
            (i for i in range(first, min(last, first + 8))
             if re.match(r"^\s*(?:async\s+)?(?:def|class)\b", lines[i])),
            first,
        )
        indent = len(lines[def_line]) - len(lines[def_line].lstrip())
        last = min(len(lines), def_line + max_lines)
        for i in range(def_line + 1, last):
            line = lines[i]
            if line.strip() and len(line) - len(line.lstrip()) <= indent:
                last = i
                break
        return lines[first:last]

    depth = 0
    opened = False
    quote = None
    escaped = False
    in_block_comment = False
    last = min(len(lines), first + max_lines)
    for i in range(first, last):
        line = lines[i]
        j = 0
        while j < len(line):
            ch = line[j]
            nxt = line[j + 1] if j + 1 < len(line) else ""
            if in_block_comment:
                if ch == "*" and nxt == "/":
                    in_block_comment = False
                    j += 2
                    continue
                j += 1
                continue
            if quote:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == quote:
                    quote = None
                j += 1
                continue
            if ch == "/" and nxt == "/":
                break
            if ch == "/" and nxt == "*":
                in_block_comment = True
                j += 2
                continue
            if ch in ("'", '"', "`"):
                quote = ch
            elif ch == "{":
                depth += 1
                opened = True
            elif ch == "}" and opened:
                depth -= 1
            j += 1
        if opened and depth <= 0:
            return lines[first:i + 1]
    return lines[first:last]


RE_TRIPLE = re.compile(r'("""|\'\'\')')


def _recover_docstring(body, lang):
    """codegraph 不存 Python docstring 时，从源码首条字符串语句恢复。"""
    if lang != "python":
        return ""
    started = False
    for ln in body:
        s = ln.strip()
        if not started:
            if not s or s.startswith("#"):
                continue
            if re.match(r"^(@|def\b|class\b|import\b|from\b|async\s|global\b)", s):
                continue
            if s.endswith(":"):  # 首行若是 def/class 头（极端情况）
                continue
            started = True
        m = RE_TRIPLE.search(ln)
        if not m:
            return ""  # 首语句不是三引号 docstring
        q = m.group(1)
        after = ln[m.end():]
        if q in after:
            return after.split(q, 1)[0].strip()
        parts = [after.rstrip("\r")]
        i = body.index(ln) + 1
        while i < len(body):
            l2 = body[i]
            if q in l2:
                parts.append(l2.split(q, 1)[0].rstrip("\r"))
                break
            parts.append(l2.rstrip("\r"))
            i += 1
        return "\n".join(parts).strip()
    return ""


def _split_params(param_str):
    """按顶层逗号切分参数（忽略括号/泛型内部的逗号）。"""
    params, depth, cur, out = [], 0, "", []
    for ch in param_str:
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == "," and depth == 0:
            out.append(cur)
            cur = ""
        else:
            cur += ch
    if cur.strip():
        out.append(cur)
    return [p.strip() for p in out if p.strip()]


def _last_top_parens(text):
    depth = 0
    start = None
    last = None
    quote = None
    escaped = False
    for i, ch in enumerate(text):
        if quote:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            continue
        if ch in ("'", '"', "`"):
            quote = ch
        elif ch == "(":
            if depth == 0:
                start = i
            depth += 1
        elif ch == ")" and depth:
            depth -= 1
            if depth == 0 and start is not None:
                last = (start, i + 1)
                start = None
    if last:
        return text[last[0]:last[1]]
    return ""


def _parse_params_ts(sig_or_first_line, body, name_hint):
    """从 TS/JS 签名或函数定义行解析参数与返回类型。"""
    text = sig_or_first_line
    params_text = _last_top_parens(text)
    if not params_text:
        for line in body[:8]:
            params_text = _last_top_parens(line)
            if params_text:
                text = line
                break
    params = []
    ret = None
    if params_text:
        params = _split_params(params_text[1:-1])
    rm = re.search(r"\)\s*:\s*([^\s{=;]+)", text)
    if rm:
        ret = rm.group(1)
    elif name_hint:
        method = re.search(rf"\b{re.escape(name_hint)}\s*\(", text)
        if method:
            prefix = re.sub(r"@\w+(?:\([^()]*\))?", " ", text[:method.start()])
            prefix = re.sub(r"\b(?:public|private|protected|static|final|abstract|async|default)\b", " ", prefix)
            ret = prefix.strip().split()
            ret = ret[-1] if ret else None
    return params, ret


def _param_info(params, lang):
    """参数 -> [(name, type, default)]"""
    out = []
    for p in params:
        p = p.strip().lstrip("*").strip()
        if p in ("self", "cls"):
            continue
        if not p:
            continue
        default = None
        if "=" in p:
            p, default = [x.strip() for x in p.split("=", 1)]
        typ = None
        if lang in ("typescript", "tsx", "javascript") and ":" in p:
            p, typ = [x.strip() for x in p.split(":", 1)]
        elif lang == "python" and ":" in p:
            p, typ = [x.strip() for x in p.split(":", 1)]
        elif lang == "java":
            p = re.sub(r"@\w+(?:\([^()]*\))?", " ", p)
            p = re.sub(r"\bfinal\b", " ", p).strip()
            parts = p.rsplit(None, 1)
            if len(parts) == 2:
                typ, p = parts
            p = p.lstrip("*")
        out.append({"name": p, "type": typ or "", "default": default or ""})
    return out


GUARD_HINTS = re.compile(
    r"\b(?:is\s+None|isNotNone|isNull|isEmpty|not\s+\w+|"
    r"len\s*\([^)]*\)\s*(?:==|<=|<)|"
    r"(?:==|!=|<=|>=|<|>)\s*(?:None|null|undefined|0|''|\"\")|"
    r"\bin\s*\(\s*(?:None|null|undefined))\b",
    re.I,
)


def _extract_validations(body, sig, lang, start_line):
    validations = []
    seen = set()
    annotation = re.compile(
        r"@(Valid|Validated|NotNull|NotEmpty|NotBlank|Size|Pattern|Min|Max|Positive|Negative)\b",
        re.I,
    )
    numbered_lines = []
    if sig:
        numbered_lines.append((max(1, start_line), sig))
    numbered_lines.extend((max(1, start_line) + i, line) for i, line in enumerate(body))
    for line_no, line in numbered_lines:
        text = line.strip()
        if not text:
            continue
        kind = None
        if annotation.search(text):
            kind = "annotation"
        elif re.search(r"\b(?:raise|throw)\s+(?:new\s+)?[\w.]*?(?:Error|Exception)\b", text):
            kind = "exception"
        elif re.match(r"^\s*assert\b", text):
            kind = "assert"
        elif re.match(r"^\s*if\b", text) and GUARD_HINTS.search(text):
            kind = "guard"
        if kind:
            key = (kind, text)
            if key not in seen:
                validations.append({"line": line_no, "kind": kind, "text": text[:240]})
                seen.add(key)
        if len(validations) >= 30:
            break
    return validations


def smart_excerpt(body, limit=5000):
    limit = max(0, int(limit))
    text = "\n".join(body) if not isinstance(body, str) else body
    if len(text) <= limit:
        return text
    head_size = max(1, int(limit * 0.65))
    tail_size = max(1, limit - head_size)
    marker = "\n…(中间内容已省略)…\n"
    if limit <= len(marker):
        return text[:limit]
    available = max(0, limit - len(marker))
    head_size = min(head_size, int(available * 0.65))
    tail_size = available - head_size
    return text[:head_size] + marker + text[-tail_size:]


def analyze_node(root: str, db_path: str, node_id: str):
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        row = con.execute("SELECT * FROM nodes WHERE id=?", (node_id,)).fetchone()
        if not row:
            return None
        row = dict(row)
    finally:
        con.close()

    ext = (row["file_path"] or "").rsplit(".", 1)[-1].lower()
    lang = _lang_of(row, ext)
    start_line = row["start_line"] or 1
    end_line = row["end_line"] or start_line
    if end_line - start_line < 2:
        body = _expand_thin_anchor(root, row["file_path"], start_line, end_line)
    else:
        body, _ = _source(root, row["file_path"], start_line, end_line)
    body_text = "\n".join(body)
    sig = row["signature"] or (body[0].strip() if body else "")

    # ---- 输入（参数）
    params, ret_type = [], None
    if lang == "python":
        m = RE_DEF_PY.match(sig)
        if m:
            params = _split_params(m.group(2))
            ret_type = (m.group(3) or "").strip() or None
        else:
            # codegraph signature 常为 "(params) -> Ret" 形式（无 def 头）
            m2 = re.match(r"\(\s*(.*?)\s*\)\s*(?:->\s*([^:]+))?\s*$", sig, re.S)
            if m2:
                params = _split_params(m2.group(1))
                ret_type = (m2.group(2) or "").strip() or None
            else:
                # 兜底：从源码前几行找 def
                for ln in body[:8]:
                    m3 = RE_DEF_PY.match(ln.strip())
                    if m3:
                        params = _split_params(m3.group(2))
                        ret_type = (m3.group(3) or "").strip() or None
                        break
    else:
        params, ret_type = _parse_params_ts(sig, body, row["name"])
    param_list = _param_info(params, lang)

    # ---- 输出（return 语句 / 返回类型）
    returns = []
    if lang == "python":
        for i, ln in enumerate(body):
            m = RE_RETURN_PY.match(ln)
            if m:
                v = (m.group("v") or m.group("y") or "").strip()
                if v:
                    returns.append({"line": row["start_line"] + i, "expr": v[:160]})
    else:
        for i, ln in enumerate(body):
            if re.match(r"^\s*return\b", ln):
                v = ln.split("return", 1)[1].strip().rstrip(";").strip()
                if v:
                    returns.append({"line": row["start_line"] + i, "expr": v[:160]})
    if not returns and row["return_type"]:
        returns = [{"line": row["start_line"], "expr": f"(返回类型) {row['return_type']}"}]
    output = {
        "return_type": ret_type or row["return_type"] or "",
        "return_statements": returns[:6],
        "return_count": len(returns),
    }

    # ---- 内部逻辑：局部变量 / 赋值
    params_names = {p["name"] for p in param_list}
    locals_assigned = []
    for i, ln in enumerate(body):
        # 跳过以逗号结尾的赋值（多为调用参数/字典构造的续行）
        if ln.rstrip().endswith(","):
            continue
        m = RE_ASSIGN.match(ln)
        if not m:
            continue
        name = m.group("name")
        stripped = ln.strip()
        if stripped.startswith(("if ", "for ", "while ", "import ", "from ", "return ", "yield ",
                                "elif ", "except ", "with ", "def ", "class ", "global ", "match ",
                                "case ")):
            continue
        if name in params_names:
            continue
        if name not in locals_assigned:
            locals_assigned.append({"name": name, "line": row["start_line"] + i,
                                    "expr": m.group("val").strip()[:120]})
    global_decls = []
    for i, ln in enumerate(body):
        m = RE_GLOBAL_DECL.match(ln)
        if m:
            global_decls.extend(g.strip() for g in m.group(1).split(","))

    # ---- 依赖（边）
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        callees = [dict(r) for r in con.execute(
            "SELECT t.id, t.name, t.kind, t.file_path, t.start_line "
            "FROM edges e JOIN nodes t ON e.target=t.id WHERE e.source=? AND e.kind='calls' "
            "ORDER BY t.file_path, t.start_line LIMIT 24", (node_id,))]
        callers = [dict(r) for r in con.execute(
            "SELECT s.id, s.name, s.kind, s.file_path, s.start_line "
            "FROM edges e JOIN nodes s ON e.source=s.id WHERE e.target=? AND e.kind='calls' "
            "ORDER BY s.file_path, s.start_line LIMIT 24", (node_id,))]
        extends = [dict(r) for r in con.execute(
            "SELECT t.id, t.name, t.kind FROM edges e JOIN nodes t ON e.target=t.id "
            "WHERE e.source=? AND e.kind='extends'", (node_id,))]
        refs = [dict(r) for r in con.execute(
            "SELECT t.id, t.name, t.kind FROM edges e JOIN nodes t ON e.target=t.id "
            "WHERE e.source=? AND e.kind='references' ORDER BY t.kind LIMIT 40", (node_id,))]
    finally:
        con.close()
    deps = {
        "imports": [r for r in refs if r["kind"] == "import"][:15],
        "globals": [r for r in refs if r["kind"] in ("variable", "constant")][:15],
        "classes": [r for r in refs if r["kind"] == "class"][:15],
        "other": [r for r in refs if r["kind"] not in ("import", "variable", "constant", "class")][:15],
    }
    # 外部变量写检查：被引用的模块级变量/常量是否在函数体内被赋值
    writes_globals = [d["name"] for d in deps["globals"] if d["name"] in locals_assigned_set(locals_assigned)]

    # ---- 副作用
    tokens = SIDE_EFFECT_TOKENS_TS if lang in ("typescript", "tsx", "javascript") else SIDE_EFFECT_TOKENS
    side_effects = []
    seen = set()
    for i, ln in enumerate(body):
        for pat, cat in tokens:
            if re.search(pat, ln):
                key = (cat, row["start_line"] + i)
                if key in seen:
                    continue
                seen.add(key)
                side_effects.append({
                    "line": row["start_line"] + i,
                    "category": cat,
                    "snippet": ln.strip()[:140],
                })
    side_effects.extend({"line": row["start_line"] + i, "category": "全局变量写入",
                         "snippet": g} for i, g in enumerate(global_decls))

    # codegraph 很少抽取 Python docstring；缺失时从源码首条字符串语句恢复
    doc = row["docstring"] or ""
    if not doc:
        doc = _recover_docstring(body, lang)

    return {
        "id": node_id,
        "kind": row["kind"],
        "name": row["name"],
        "qualified": row["qualified_name"],
        "file_path": row["file_path"],
        "language": lang,
        "start_line": row["start_line"],
        "end_line": row["end_line"],
        "is_async": bool(row["is_async"]),
        "is_static": bool(row["is_static"]),
        "decorators": row["decorators"],
        "docstring": doc,
        "signature": sig[:400],
        "inputs": param_list,
        "output": output,
        "internal_vars": locals_assigned[:20],
        "callees": callees,
        "callers": callers,
        "extends": extends,
        "dependencies": deps,
        "writes_globals": writes_globals,
        "side_effects": side_effects,
        "validations": _extract_validations(body, sig, lang, start_line),
        "source": body[:200],
        "source_code": smart_excerpt(body, limit=5000),
        "source_full": body_text,
    }


def _ext_of(path):
    return Path(path).suffix.lower().lstrip(".")


def read_source(root: str, db_path: str, file_path: str, line: int = 0, context: int = 12, node_id: str = None):
    root_path = Path(root).expanduser().resolve()
    node_name = ""
    node_start = node_end = None
    language = ""
    if node_id:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            row = con.execute(
                "SELECT file_path, start_line, end_line, name, language FROM nodes WHERE id=?",
                (node_id,),
            ).fetchone()
        finally:
            con.close()
        if row:
            file_path = row["file_path"] or file_path
            node_start = row["start_line"]
            node_end = row["end_line"]
            node_name = row["name"] or ""
            language = row["language"] or ""

    candidate = Path(file_path)
    if not candidate.is_absolute():
        candidate = root_path / candidate
    resolved = candidate.resolve()
    if resolved != root_path and root_path not in resolved.parents:
        raise ValueError("文件不在项目目录内")
    try:
        raw = resolved.read_bytes()
    except OSError as e:
        raise FileNotFoundError(f"无法读取源码文件：{file_path}") from e
    try:
        all_lines = raw.decode("utf-8").splitlines()
    except UnicodeDecodeError:
        all_lines = raw.decode("gbk", errors="replace").splitlines()

    context = max(0, min(int(context), 80))
    if node_start:
        line = int(node_start)
        end = int(node_end or node_start)
        if end - line < 2:
            body = _expand_thin_anchor(root_path, resolved, line, end, min_lines=max(1, 2 * context),
                                       max_lines=max(1, 2 * context))
            start = line
            selected = body
        else:
            start = max(1, line - context)
            stop = min(len(all_lines), end + context)
            selected = all_lines[start - 1:stop]
    else:
        line = max(1, min(int(line or 1), max(1, len(all_lines))))
        start = max(1, line - context)
        stop = min(len(all_lines), line + context)
        selected = all_lines[start - 1:stop]
    if not language:
        language = {
            "py": "python", "ts": "typescript", "tsx": "tsx",
            "js": "javascript", "jsx": "javascript", "java": "java",
        }.get(_ext_of(resolved), "")
    return {
        "file_path": str(resolved.relative_to(root_path)),
        "start_line": start,
        "end_line": start + len(selected) - 1,
        "total_lines": len(all_lines),
        "language": language,
        "node_name": node_name,
        "lines": [{"n": start + i, "text": text} for i, text in enumerate(selected)],
    }


def resolve_route_detail(pid, project, node_id):
    root = project["root"]
    db_path = project["db"]
    original = analyze_node(root, db_path, node_id)
    if not original or original.get("kind") != "route":
        return original

    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT n.id FROM edges e JOIN nodes n ON n.id=e.target "
            "WHERE e.source=? AND e.kind IN ('calls','references') "
            "AND n.kind IN ('method','function') "
            "ORDER BY CASE e.kind WHEN 'calls' THEN 0 ELSE 1 END, n.start_line LIMIT 1",
            (node_id,),
        ).fetchone()
    finally:
        con.close()
    if not rows:
        return original
    return analyze_node(root, db_path, rows[0]) or original


def node_detail_for_ai(pid, project, node_id):
    return resolve_route_detail(pid, project, node_id)


def node_detail_preserving_id(pid, project, node_id):
    original = analyze_node(project["root"], project["db"], node_id)
    if not original:
        return None
    resolved = resolve_route_detail(pid, project, node_id)
    if not resolved or resolved.get("id") == original.get("id"):
        return original
    result = dict(resolved)
    result.update({
        "id": original["id"],
        "name": original["name"],
        "kind": original["kind"],
        "resolved_node_id": resolved["id"],
        "ai_summary_node_id": resolved["id"],
    })
    return result


def locals_assigned_set(locals_assigned):
    return {x["name"] for x in locals_assigned}