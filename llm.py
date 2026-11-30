# -*- coding: utf-8 -*-
"""DeepSeek 中文结构化摘要：懒加载生成 + 侧车 SQLite 缓存。

key 复用 ~/.claude/settings.json 的 envdeepseek.ANTHROPIC_AUTH_TOKEN。
优先级：config.json > 环境变量 > settings.json。
"""
import json
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import inventory
import store

DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-chat"
SUMMARY_KINDS = (
    "route", "class", "interface", "function", "method",
    "type_alias", "struct", "enum",
)
_BATCH = {}
_BATCH_LOCK = threading.Lock()

PROMPT_TMPL = """你是资深代码审查员。请基于以下从代码库提取的函数/方法信息，用中文给出结构化解读。

【基本信息】
名称：{name}（类型：{kind}）
文件：{file_path} 行 {start_line}-{end_line}
签名：{signature}

【docstring】：
{docstring}

【输入参数】：
{inputs}

【输出】：
{outputs}

【内部逻辑（源码，可能被截断）】：
{source}

【依赖】：
- 内部变量：{vars}
- 调用的函数：{callees}
- 引用的全局/常量：{globals_refs}

【副作用】：
{side_effects}

请按以下格式输出（只输出这个结构，不要多余说明）：
【作用】一句话说明这个函数/方法实现了什么。
【输入】简要说明每个参数的含义。
【输出】返回什么，什么类型。
【内部逻辑】分点概述实现步骤。
【依赖】列出它依赖的内部变量和全局变量。
【副作用】说明它对数据库/文件/网络/全局状态等的改动；没有则写"无"。"""


def _load_config() -> dict:
    cfg = {
        "base_url": DEFAULT_BASE_URL,
        "model": DEFAULT_MODEL,
        "api_key": None,
    }
    # 1) config.json
    cfg_path = store.VIZ_DIR / "config.json"
    if cfg_path.exists():
        try:
            overrides = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg.update({k: v for k, v in overrides.items() if v})
        except (json.JSONDecodeError, OSError):
            pass
    # 2) 环境变量
    import os
    env_map = {
        "api_key": "CODEGRAPH_VIZ_API_KEY",
        "base_url": "CODEGRAPH_VIZ_BASE_URL",
        "model": "CODEGRAPH_VIZ_MODEL",
    }
    for k, env in env_map.items():
        v = os.environ.get(env)
        if v:
            cfg[k] = v
    # 3) settings.json envdeepseek
    if not cfg["api_key"]:
        try:
            st = json.loads((Path.home() / ".claude" / "settings.json").read_text(encoding="utf-8"))
            envds = st.get("envdeepseek") or {}
            if envds.get("ANTHROPIC_AUTH_TOKEN"):
                cfg["api_key"] = envds["ANTHROPIC_AUTH_TOKEN"]
            if not cfg["base_url"] and envds.get("ANTHROPIC_BASE_URL"):
                cfg["base_url"] = envds["ANTHROPIC_BASE_URL"].replace("/chat/completions", "").rstrip("/")
        except (json.JSONDecodeError, OSError):
            pass
    return cfg


def status() -> dict:
    cfg = _load_config()
    return {
        "configured": bool(cfg["api_key"]),
        "model": cfg["model"],
        "base_url": cfg["base_url"],
        "key_source": "config.json/env" if cfg["api_key"] else "未配置",
    }


def _chat(messages, max_tokens=900, temperature=0.3, timeout=90):
    cfg = _load_config()
    if not cfg["api_key"]:
        raise RuntimeError("未配置 DeepSeek API Key（~/.claude/settings.json envdeepseek）")
    url = cfg["base_url"].rstrip("/") + "/chat/completions"
    body = json.dumps({
        "model": cfg["model"],
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }).encode("utf-8")
    req = urllib.request.Request(
        url, data=body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {cfg['api_key']}"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        resp = json.loads(r.read().decode("utf-8"))
    return resp["choices"][0]["message"]["content"].strip()


def chat(messages, max_tokens=8000, temperature=0.3, timeout=240):
    """Send a multi-turn chat request and return the assistant text."""
    return _chat(messages, max_tokens=max_tokens, temperature=temperature, timeout=timeout)


def _extract_json(text):
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I)
    decoder = json.JSONDecoder()
    for index, char in enumerate(text):
        if char in "{[":
            try:
                value, _ = decoder.raw_decode(text[index:])
                return value
            except json.JSONDecodeError:
                continue
    raise ValueError("模型响应中没有有效 JSON")


def _knowledge_nodes(graph):
    if not isinstance(graph, dict):
        return []
    nodes = graph.get("nodes") or []
    root = graph.get("root")
    if isinstance(root, dict) and all(node.get("id") != root.get("id") for node in nodes):
        nodes = [root, *nodes]
    return [node for node in nodes if isinstance(node, dict)]


def _load_knowledge_nodes(pid):
    project = store.get_project(pid) if pid else None
    if not project or not project.get("db"):
        return []
    con = sqlite3.connect(f"file:{project['db']}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        columns = {row["name"] for row in con.execute("PRAGMA table_info(nodes)")}
        qualified = "qualified_name" if "qualified_name" in columns else "'' AS qualified_name"
        rows = con.execute(
            "SELECT id,kind,name," + qualified + ",file_path,start_line,end_line "
            "FROM nodes ORDER BY file_path,start_line"
        )
        return [dict(row) for row in rows]
    finally:
        con.close()


def _alias_keys(name):
    value = str(name or "").strip().lower()
    if not value:
        return []
    pieces = value.split(".")
    return list(dict.fromkeys([".".join(pieces[index:]) for index in range(len(pieces))]))


def _knowledge_index(graph, nodes):
    if isinstance(graph, dict) and graph.get("_knowledge_index"):
        return graph["_knowledge_index"]
    by_id, aliases = {}, {}
    for node in nodes:
        if node.get("id"):
            by_id[str(node["id"])] = node
        names = (
            node.get("name"), node.get("qualified_name"), node.get("qualified"),
            node.get("id"),
        )
        for name in names:
            for key in _alias_keys(name):
                bucket = aliases.setdefault(key, [])
                if all(existing.get("id") != node.get("id") for existing in bucket):
                    bucket.append(node)
    index = {"by_id": by_id, "aliases": aliases, "nodes": nodes}
    if isinstance(graph, dict):
        graph["_knowledge_index"] = index
    return index


def _pick_knowledge_node(candidates, ref):
    if not candidates:
        return None
    path = str(ref.get("file_path") or "").replace("\\", "/").lower()
    try:
        line = int(ref.get("line") or 0)
    except (TypeError, ValueError):
        line = 0
    def score(node):
        node_path = str(node.get("file_path") or "").replace("\\", "/").lower()
        start, end = int(node.get("start_line") or 0), int(node.get("end_line") or 0)
        path_score = 0 if path and node_path == path else 1
        line_score = 0 if line and start <= line <= end else (
            abs(start - line) if line and start else 10**9
        )
        return path_score, line_score, node_path, start
    return min(candidates, key=score)


def _read_ref_snippet(pid, node):
    project = store.get_project(pid) if pid else None
    if not project or not node.get("file_path"):
        return ""
    root = Path(project["root"]).expanduser().resolve()
    path = Path(node["file_path"])
    path = path.resolve() if path.is_absolute() else (root / path).resolve()
    try:
        path.relative_to(root)
    except ValueError:
        return ""
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        text = path.read_text(encoding="gbk", errors="replace")
    except OSError:
        return ""
    lines = text.splitlines()
    try:
        line = int(node.get("line") or node.get("start_line") or 1)
    except (TypeError, ValueError):
        line = int(node.get("start_line") or 1)
    start = max(0, line - 1)
    end = min(len(lines), start + 3)
    return "\n".join(lines[start:end])[:500]


def normalize_knowledge(payload, graph=None, pid=None):
    if isinstance(payload, list):
        payload = {"knowledge": payload}
    if not isinstance(payload, dict):
        payload = {}
    items = payload.get("knowledge")
    if not isinstance(items, list):
        items = []
    nodes = _knowledge_nodes(graph) if graph is not None else _load_knowledge_nodes(pid)
    index = _knowledge_index(graph, nodes)
    by_id, aliases = index["by_id"], index["aliases"]
    normalized, anchored_knowledge, ref_count, anchored_refs = [], 0, 0, 0
    source_cache = graph.setdefault("_knowledge_source_cache", {}) if isinstance(graph, dict) else {}
    for raw in items:
        if not isinstance(raw, dict):
            continue
        item = dict(raw)
        item["name"] = str(item.get("name") or item.get("concept") or "").strip()
        item["category"] = str(item.get("category") or "").strip()
        item["level"] = str(item.get("level") or "").strip()
        for key in ("one_liner", "why", "how_in_project", "pitfall"):
            item[key] = str(item.get(key) or "").strip()
        refs = item.get("code_refs")
        if not isinstance(refs, list):
            refs = []
        clean_refs = []
        has_anchor = False
        for raw_ref in refs:
            if isinstance(raw_ref, str):
                ref = {"node": raw_ref}
            elif isinstance(raw_ref, dict):
                ref = dict(raw_ref)
            else:
                continue
            ref["node"] = str(ref.get("node") or ref.get("node_name") or "").strip()
            candidate = by_id.get(str(ref.get("node_id") or "")) if ref.get("node_id") else None
            if not candidate:
                token = ref["node"] or ref.get("node_id") or ""
                keys = _alias_keys(token)
                candidates = next((aliases[key] for key in keys if key in aliases), [])
                candidate = _pick_knowledge_node(candidates, ref)
            if candidate:
                source_key = str(candidate.get("file_path") or "")
                if source_key not in source_cache:
                    source_cache[source_key] = {}
                start_line = int(candidate.get("start_line") or 0)
                end_line = int(candidate.get("end_line") or start_line)
                try:
                    requested_line = int(ref.get("line") or 0)
                except (TypeError, ValueError):
                    requested_line = 0
                line_number = requested_line if start_line <= requested_line <= end_line else start_line
                snippet = ref.get("snippet") or source_cache[source_key].get(line_number)
                if snippet is None:
                    snippet = _read_ref_snippet(pid, {
                        **candidate, "line": line_number,
                    }) if pid else ""
                    source_cache[source_key][line_number] = snippet
                ref.update({
                    "node_id": candidate.get("id"),
                    "node": candidate.get("qualified_name") or candidate.get("name") or ref["node"],
                    "file_path": candidate.get("file_path") or ref.get("file_path") or "",
                    "line": line_number,
                    "end_line": candidate.get("end_line") or ref.get("end_line") or 0,
                    "snippet": snippet,
                    "anchored": True,
                })
                has_anchor = True
                anchored_refs += 1
            else:
                ref.setdefault("file_path", "")
                ref.setdefault("line", 0)
                ref.setdefault("end_line", 0)
                ref["anchored"] = False
            ref_count += 1
            clean_refs.append(ref)
        item["code_refs"] = clean_refs
        item["prerequisites"] = item.get("prerequisites") if isinstance(item.get("prerequisites"), list) else []
        item["related"] = item.get("related") if isinstance(item.get("related"), list) else []
        item["anchored"] = has_anchor
        anchored_knowledge += int(has_anchor)
        normalized.append(item)
    return {
        **payload,
        "knowledge": normalized,
        "anchor_stats": {
            "knowledge": len(normalized), "with_anchor": anchored_knowledge,
            "refs": ref_count, "refs_anchored": anchored_refs,
        },
    }


def _ensure_annotation_table(con):
    con.execute(
        "CREATE TABLE IF NOT EXISTS annotations("
        "cache_key TEXT PRIMARY KEY, project_id TEXT, node_id TEXT, view_kind TEXT, "
        "depth INTEGER, payload TEXT, created_at INTEGER)"
    )
    con.execute(
        "CREATE INDEX IF NOT EXISTS idx_annotations_project_node "
        "ON annotations(project_id,node_id,view_kind,depth)"
    )


def annotate_graph(pid, graph, view_kind, depth, force=False):
    root = graph.get("root") or {}
    root_id = root.get("id") if isinstance(root, dict) else ""
    root_id = root_id or graph.get("focus") or ""
    if not root_id:
        return {"error": "流程图缺少根节点，无法生成知识注解"}
    cache_key = f"{pid}|{root_id}|{view_kind}|{int(depth)}"
    if not force:
        try:
            con = store.open_sidecar(pid, read_only=True)
            try:
                row = con.execute(
                    "SELECT payload FROM annotations WHERE cache_key=?", (cache_key,)
                ).fetchone()
            finally:
                con.close()
            if row:
                cached = json.loads(row["payload"])
                return {**cached, "cached": True}
        except sqlite3.Error:
            pass
        except json.JSONDecodeError:
            pass
    skeleton = []
    for node in graph.get("nodes", [])[:100]:
        skeleton.append(
            f"{node.get('name','')}({node.get('kind','')})@"
            f"{node.get('file_path','')}:{node.get('start_line',0)}"
        )
    prompt = (
        "你是代码知识图谱分析员。只根据给定静态图骨架生成有效 JSON，不要 Markdown。\n"
        "结构：{\"steps\":{\"图中节点名\":\"该节点在流程中的作用\"},"
        "\"branches\":[{\"condition\":\"条件\",\"yes\":\"去向\",\"no\":\"去向\"}],"
        "\"knowledge\":[{\"name\":\"概念\",\"category\":\"分类\",\"level\":\"基础|进阶\","
        "\"one_liner\":\"一句话\",\"why\":\"原理\",\"how_in_project\":\"项目中的实现\","
        "\"pitfall\":\"易错点\",\"prerequisites\":[],\"related\":[],"
        "\"code_refs\":[{\"node\":\"图中节点名\",\"note\":\"依据\"}]}]}\n"
        "knowledge 生成 2 到 5 项（图很小则按实际信息生成），code_refs.node 必须来自节点名。"
        "steps 的键必须来自图中节点名。不要臆造未出现的文件或函数。\n"
        f"视图={view_kind}，深度={depth}\n图节点：\n" + "\n".join(skeleton)
    )
    try:
        generated = _extract_json(_chat(
            [{"role": "user", "content": prompt}], max_tokens=5000, timeout=240
        ))
        result = normalize_knowledge(generated, graph=graph, pid=pid)
        valid_names = {str(node.get("name") or "") for node in _knowledge_nodes(graph)}
        steps = generated.get("steps") if isinstance(generated, dict) else {}
        result["steps"] = {
            key: value for key, value in (steps.items() if isinstance(steps, dict) else [])
            if key in valid_names and isinstance(value, str)
        }
        result["branches"] = generated.get("branches", []) if isinstance(generated, dict) else []
        con = store.open_sidecar(pid)
        try:
            _ensure_annotation_table(con)
            con.execute(
                "INSERT OR REPLACE INTO annotations"
                "(cache_key,project_id,node_id,view_kind,depth,payload,created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (cache_key, pid, root_id, view_kind, int(depth),
                 json.dumps(result, ensure_ascii=False), int(time.time())),
            )
            con.commit()
        finally:
            con.close()
        return {**result, "cached": False}
    except Exception as error:
        return {"error": f"{type(error).__name__}: {error}"}


def knowledge_for(pid, node_id, view_kind=None, depth=None):
    if not store.sidecar_path(pid).exists():
        return {"knowledge": [], "cached": False,
                "anchor_stats": {"knowledge": 0, "with_anchor": 0, "refs": 0, "refs_anchored": 0}}
    con = store.open_sidecar(pid, read_only=True)
    try:
        exists = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='annotations'"
        ).fetchone()
        if not exists:
            return {"knowledge": [], "cached": False,
                    "anchor_stats": {"knowledge": 0, "with_anchor": 0, "refs": 0, "refs_anchored": 0}}
        where, params = ["project_id=?", "node_id=?"], [pid, node_id]
        if view_kind:
            where.append("view_kind=?")
            params.append(view_kind)
        if depth is not None:
            where.append("depth=?")
            params.append(int(depth))
        row = con.execute(
            "SELECT payload FROM annotations WHERE " + " AND ".join(where)
            + " ORDER BY created_at DESC LIMIT 1", params,
        ).fetchone()
        if not row:
            return {"knowledge": [], "cached": False,
                    "anchor_stats": {"knowledge": 0, "with_anchor": 0, "refs": 0, "refs_anchored": 0}}
        result = json.loads(row["payload"])
        return {**result, "cached": True}
    finally:
        con.close()


def _fmt_param_list(params):
    if not params:
        return "（无参数）"
    lines = []
    for p in params:
        parts = [p.get("name", "?")]
        if p.get("type"):
            parts.insert(1, f": {p['type']}")
        if p.get("default"):
            parts.append(f"= {p['default']}")
        lines.append("- " + " ".join(parts))
    return "\n".join(lines)


def _fmt_output(out):
    lines = []
    if out.get("return_type"):
        lines.append(f"返回类型：{out['return_type']}")
    if out.get("return_statements"):
        for rs in out["return_statements"][:5]:
            lines.append(f"- L{rs['line']}: {rs['expr']}")
    return "\n".join(lines) or "（无显式返回）"


def summarize(pid: str, detail: dict, force=False) -> dict:
    """生成并缓存摘要。返回 {summary, cached, error}"""
    node_id = detail["id"]
    # 缓存
    if not force:
        cached = _cache_get(pid, node_id)
        if cached:
            return {"summary": cached, "cached": True, "error": None}
    prompt = PROMPT_TMPL.format(
        name=detail.get("name") or "",
        kind=detail.get("kind") or "",
        file_path=detail.get("file_path") or "",
        start_line=detail.get("start_line") or 0,
        end_line=detail.get("end_line") or 0,
        signature=detail.get("signature") or "",
        docstring=(detail.get("docstring") or "")[:600] or "（无）",
        inputs=_fmt_param_list(detail.get("inputs") or []),
        outputs=_fmt_output(detail.get("output") or {}),
        source=(detail.get("source_code") or "")[:2200] or "（源码不可用）",
        vars=", ".join(v["name"] for v in (detail.get("internal_vars") or [])[:15]) or "（无）",
        callees=", ".join(f"{c['name']}({c.get('kind','')})" for c in (detail.get("callees") or [])[:12]) or "（无）",
        globals_refs=", ".join(g["name"] for g in (detail.get("dependencies") or {}).get("globals", [])[:10]) or "（无）",
        side_effects="\n".join(
            f"- L{s['line']} [{s['category']}] {s['snippet']}" for s in (detail.get("side_effects") or [])[:10]
        ) or "（无）",
    )
    try:
        summary = _chat([{"role": "user", "content": prompt}])
    except urllib.error.HTTPError as e:
        return {"summary": None, "cached": False, "error": f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:200]}"}
    except Exception as e:
        return {"summary": None, "cached": False, "error": f"{type(e).__name__}: {e}"}
    _cache_set(pid, node_id, summary)
    return {"summary": summary, "cached": False, "error": None}


def _cache_get(pid, node_id):
    try:
        con = store.open_sidecar(pid, read_only=True)
        row = con.execute("SELECT summary FROM summaries WHERE node_id=?", (node_id,)).fetchone()
        con.close()
        return row["summary"] if row else None
    except Exception:
        return None


def cached_summary(pid, node_id):
    return _cache_get(pid, node_id)


# ---------------------------------------------------------------- batch summaries

def _batch_snapshot(pid):
    with _BATCH_LOCK:
        batch = _BATCH.get(pid)
        if not batch:
            return {
                "running": False, "stop": False, "phase": "idle",
                "total": 0, "done": 0, "failed": 0, "skipped": 0,
                "errors": [], "coverage": {"done": 0, "total": 0},
            }
        snapshot = {
            key: batch[key] for key in
            ("running", "stop", "phase", "total", "done", "failed", "skipped")
        }
        snapshot["errors"] = list(batch["errors"])
        snapshot["coverage"] = {
            "done": batch["done"] + batch["skipped"], "total": batch["total"],
        }
        if batch.get("error"):
            snapshot["error"] = batch["error"]
        return snapshot


def set_phase(pid, running, phase=None):
    with _BATCH_LOCK:
        batch = _BATCH.get(pid)
        if batch:
            batch["running"] = bool(running)
            if phase:
                batch["phase"] = phase


def batch_status(pid, db_path=None):
    return _batch_snapshot(pid)


def stop_batch(pid):
    with _BATCH_LOCK:
        batch = _BATCH.get(pid)
        if not batch or not batch["running"]:
            return False
        batch["stop"] = True
        return True


def candidates(pid, db_path, kinds=SUMMARY_KINDS):
    """按 kind 优先级和噪声规则选取批量解读候选。"""
    path = Path(db_path)
    if not path.exists():
        return []
    kinds = tuple(kinds or SUMMARY_KINDS)
    placeholders = ",".join("?" * len(kinds))
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            f"SELECT id,name,kind,file_path,start_line FROM nodes "
            f"WHERE kind IN ({placeholders}) AND ({inventory.noise_sql('file_path')}) "
            "ORDER BY CASE kind WHEN 'route' THEN 0 WHEN 'class' THEN 1 "
            "WHEN 'interface' THEN 2 WHEN 'function' THEN 3 WHEN 'method' THEN 4 "
            "WHEN 'type_alias' THEN 5 ELSE 6 END, file_path, start_line, id",
            (*kinds, *inventory.noise_sql_args()),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        con.close()


def detail_analyze(project, node_id):
    import detail
    return detail.node_detail_for_ai(project["id"], project, node_id)


def _one(project, node_id, force):
    pid = project["id"]
    try:
        node = detail_analyze(project, node_id)
        if not node:
            return {"id": node_id, "skipped": True}
        result = summarize(pid, node, force=force)
        if result.get("error") or not result.get("summary"):
            return {"id": node_id, "error": result.get("error") or "模型未返回摘要"}
        if result.get("cached"):
            return {"id": node_id, "skipped": True}
        return {"id": node_id, "done": True}
    except Exception as error:
        return {"id": node_id, "error": f"{type(error).__name__}: {error}"}


def summarize_all(project, force=False, workers=4, limit=None,
                  kinds=SUMMARY_KINDS, on_progress=None, on_done=None):
    """批量生成节点解读；ThreadPoolExecutor + 可停止批次状态。"""
    pid = project["id"]
    items = candidates(pid, project.get("db") or str(store.codegraph_db(project["root"])), kinds)
    if limit:
        items = items[:max(0, int(limit))]
    total = len(items)
    with _BATCH_LOCK:
        _BATCH[pid] = {
            "running": True, "stop": False, "phase": "starting",
            "total": total, "done": 0, "failed": 0, "skipped": 0, "errors": [],
        }

    def notify():
        snapshot = _batch_snapshot(pid)
        if on_progress:
            on_progress(snapshot)
        return snapshot

    notify()
    executor = ThreadPoolExecutor(max_workers=max(1, int(workers)))
    try:
        futures = {executor.submit(_one, project, item["id"], force): item for item in items}
        for future in as_completed(futures):
            if _batch_snapshot(pid).get("stop"):
                for pending in futures:
                    pending.cancel()
                with _BATCH_LOCK:
                    batch = _BATCH.get(pid)
                    if batch:
                        batch["phase"] = "stopping"
                break
            item = futures[future]
            try:
                result = future.result()
            except Exception as error:
                result = {"id": item["id"], "error": f"{type(error).__name__}: {error}"}
            with _BATCH_LOCK:
                batch = _BATCH.get(pid)
                if not batch:
                    continue
                if result.get("done"):
                    batch["done"] += 1
                elif result.get("skipped"):
                    batch["skipped"] += 1
                else:
                    batch["failed"] += 1
                    if len(batch["errors"]) < 30:
                        batch["errors"].append({
                            "id": result.get("id"), "name": item.get("name") or "",
                            "error": result.get("error") or "未知错误",
                        })
                batch["phase"] = f"解读：{item.get('name') or item.get('id')}"
            notify()
    finally:
        executor.shutdown(wait=True, cancel_futures=True)
        stopped = _batch_snapshot(pid).get("stop")
        with _BATCH_LOCK:
            batch = _BATCH.get(pid)
            if batch:
                batch["running"] = False
                batch["phase"] = "stopped" if stopped else "complete"
    snapshot = _batch_snapshot(pid)
    if on_done:
        on_done(snapshot)
    return snapshot


def _cache_set(pid, node_id, summary):
    try:
        con = store.open_sidecar(pid)
        con.execute("CREATE TABLE IF NOT EXISTS summaries(node_id TEXT PRIMARY KEY, summary TEXT, created_at INTEGER)")
        con.execute(
            "INSERT OR REPLACE INTO summaries(node_id, summary, created_at) VALUES(?,?,?)",
            (node_id, summary, int(time.time())),
        )
        con.commit()
        con.close()
    except Exception:
        pass


def test_connection() -> dict:
    try:
        text = _chat([{"role": "user", "content": "回复：连接成功"}], max_tokens=16, timeout=30)
        return {"ok": True, "reply": text}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


# ---------------------------------------------------------------- route spec AI

def _spec_cache_key(pid, route_id):
    return f"routespec|{pid}|{route_id}"


def _merge_param_list(base, extra):
    if not isinstance(base, list):
        base = []
    if not isinstance(extra, list):
        return base
    result = [dict(item) if isinstance(item, dict) else {"name": str(item)}
              for item in base]
    by_name = {}
    for item in result:
        key = item.get("name") or item.get("key")
        if key:
            by_name[str(key)] = item
    for item in extra:
        if not isinstance(item, dict):
            continue
        key = item.get("name") or item.get("key")
        if not key:
            continue
        key = str(key)
        if key in by_name:
            target = by_name[key]
            for field, value in item.items():
                if target.get(field) in (None, "", [], {}):
                    target[field] = value
        else:
            result.append(item)
            by_name[key] = item
    return result


def _merge_section(base, extra):
    if not base:
        return extra
    if isinstance(base, list) and isinstance(extra, list):
        return _merge_param_list(base, extra)
    if isinstance(base, dict) and isinstance(extra, dict):
        merged = dict(base)
        for key, value in extra.items():
            if merged.get(key) in (None, "", [], {}):
                merged[key] = value
        return merged
    return base


def _merge_route_spec(source, generated):
    """静态规格为骨架，AI 只补空缺字段。"""
    try:
        merged = json.loads(json.dumps(source, ensure_ascii=False))
    except (TypeError, ValueError):
        merged = dict(source or {})
    if not isinstance(generated, dict):
        return merged
    if not merged.get("summary"):
        merged["summary"] = generated.get("summary") or merged.get("description") or ""
    if not merged.get("description"):
        merged["description"] = generated.get("summary") or ""
    request = merged.get("request")
    gen_request = generated.get("request")
    if not isinstance(request, dict):
        request = {}
    if isinstance(gen_request, dict):
        for section in ("headers", "path_params", "query", "form", "body"):
            if section in gen_request:
                request[section] = _merge_section(request.get(section), gen_request[section])
    merged["request"] = request
    response = merged.get("response")
    gen_response = generated.get("response")
    if not isinstance(response, dict):
        response = {}
    if isinstance(gen_response, dict):
        for key, value in gen_response.items():
            if response.get(key) in (None, "", [], {}):
                response[key] = value
        response["fields"] = _merge_param_list(
            response.get("fields"), gen_response.get("fields")
        )
    merged["response"] = response
    if "response_fields" in generated:
        merged["response_fields"] = _merge_param_list(
            merged.get("response_fields"), generated.get("response_fields")
        )
    merged["enriched"] = True
    return merged


def enrich_route_spec(pid, route, source, force=False):
    """用 LLM 补全静态路由规格的空字段；未配置或失败时原样返回。"""
    if not isinstance(source, dict) or not status().get("configured"):
        return source
    route_id = str(route.get("id") or route.get("path") or "")
    if not route_id:
        return source
    cache_key = _spec_cache_key(pid, route_id)
    if not force:
        try:
            con = store.open_sidecar(pid, read_only=True)
            try:
                row = con.execute(
                    "SELECT payload FROM annotations WHERE cache_key=?", (cache_key,)
                ).fetchone()
            finally:
                con.close()
            if row:
                cached = json.loads(row["payload"])
                if isinstance(cached, dict):
                    return cached
        except Exception:
            pass
    skeleton = json.dumps(source, ensure_ascii=False)[:16000]
    prompt = (
        "你是接口文档分析员。只根据给定静态规格补全空缺字段，不要臆造未出现的参数或字段。\n"
        "只输出 JSON，结构：{\"summary\":\"一句话\","
        "\"request\":{\"headers\":[],\"path_params\":[],\"query\":[],\"form\":[],\"body\":[]},"
        "\"response\":{\"success\":\"\",\"errors\":[],\"format\":\"\"},"
        "\"response_fields\":[]}\n"
        "列表项格式：{\"name\":\"\",\"type\":\"\",\"required\":true,"
        "\"default\":\"\",\"example\":\"\",\"desc\":\"\"}。\n"
        f"路由：{route.get('method','')} {route.get('path','')} "
        f"处理器={route.get('handler_name') or route.get('handler') or ''} "
        f"文件={route.get('file_path','')}:{route.get('line',0)}\n"
        f"静态规格：{skeleton}"
    )
    try:
        generated = _extract_json(_chat(
            [{"role": "user", "content": prompt}], max_tokens=5000, timeout=240
        ))
        merged = _merge_route_spec(source, generated)
        con = store.open_sidecar(pid)
        try:
            _ensure_annotation_table(con)
            con.execute(
                "INSERT OR REPLACE INTO annotations"
                "(cache_key,project_id,node_id,view_kind,depth,payload,created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (cache_key, pid, route_id, "routespec", 0,
                 json.dumps(merged, ensure_ascii=False), int(time.time())),
            )
            con.commit()
        finally:
            con.close()
        return merged
    except Exception:
        return source