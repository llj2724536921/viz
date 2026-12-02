"""Project-wide architecture and API reference views."""
import ast
import difflib
import json
import re
import sqlite3
import subprocess
import xml.etree.ElementTree as ET
from collections import Counter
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
_SPRING_MIDDLEWARE_CLASS = re.compile(
    r"\bclass\s+([A-Za-z_$][\w$]*)[^{\n]*(?:implements|extends)[^{\n]*"
    r"(?:HandlerInterceptor|OncePerRequestFilter|\bFilter\b|WebMvcConfigurer|"
    r"HandlerMethodArgumentResolver)",
    re.I,
)
_PY_MIDDLEWARE_CLASS = re.compile(
    r"\bclass\s+([A-Za-z_]\w*Middleware\w*)\s*(?:\([^)]*\))?\s*:", re.I,
)
_MIDDLEWARE_REGISTRATIONS = (
    (re.compile(r"@\s*[A-Za-z_]\w*\.middleware\(\s*['\"](request|response|http)['\"]"),
     "decorator-middleware"),
    (re.compile(r"@\s*[A-Za-z_]\w*\.(before_request|after_request|teardown_request|"
                r"before_app_request|after_app_request)\b"), "flask-hook"),
    (re.compile(r"\.register_middleware\(\s*([^,\)]+)"), "sanic-register"),
    (re.compile(r"\b([A-Z]\w*Middleware)\s*\(\s*(?:app|application|server)\b"),
     "middleware-constructor"),
    (re.compile(r"\badd_middleware(?:_class)?\s*\(\s*([A-Za-z_]\w*)"), "fastapi-middleware"),
    (re.compile(r"\b(?:app|server|router)\.use\s*\(\s*(?:['\"][^'\"]+['\"]\s*,\s*)?"
                r"(?:new\s+)?([A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)?)"), "express-middleware"),
    (re.compile(r"\b(?:addInterceptor|addInterceptors)\s*\([^;\n]*?\b([A-Z]\w*)\s*\("),
     "spring-interceptor"),
    (re.compile(r"\b(?:addFilter|addFilterBefore|addFilterAfter)\s*\([^;\n]*?\b([A-Z]\w*)\s*\("),
     "spring-filter"),
)
_SPRING_ASPECT = re.compile(r"@\s*Aspect\b")
_SPRING_ADVICE_CLASS = re.compile(r"@\s*(?:ControllerAdvice|RestControllerAdvice)\b")
_SPRING_ADVICE_METHOD = re.compile(
    r"@\s*(Around|Before|After|AfterReturning|AfterThrowing)\b"
)
_DEF_PATTERN = re.compile(r"\b(?:async\s+)?def\s+([A-Za-z_]\w*)")
_JAVA_METHOD_PATTERN = re.compile(
    r"\b(?:public|private|protected)?\s*(?:[\w<>\[\],.?]+\s+)+([A-Za-z_]\w*)\s*\("
)
_CLASS_DECL = re.compile(r"\bclass\s+([A-Za-z_]\w*)")
_MIDDLEWARE_CATEGORY_RULES = (
    ("CORS", re.compile(r"\bcors\b|跨域", re.I)),
    ("异常处理", re.compile(
        r"exception|error|advice|errorhandler|catch|异常|错误", re.I)),
    ("鉴权", re.compile(
        r"auth|permission|security|token|jwt|login|user|guard|csrf|"
        r"鉴权|权限|认证|登录", re.I)),
    ("日志/追踪", re.compile(
        r"log|trace|audit|morgan|request.?id|日志|追踪|审计", re.I)),
    ("参数校验", re.compile(
        r"validate|validation|schema|parse|parser|body|json|param|"
        r"校验|解析", re.I)),
    ("限流", re.compile(r"rate|limit|throttle|限流|限速", re.I)),
    ("计时/指标", re.compile(
        r"timer|timing|metric|latency|performance|prometheus|"
        r"计时|耗时|指标", re.I)),
    ("压缩", re.compile(r"compress|gzip|brotli|压缩", re.I)),
    ("会话", re.compile(r"session|cookie|会话", re.I)),
    ("事务", re.compile(r"transaction|事务", re.I)),
)
_MIDDLEWARE_CATEGORY_DESC = {
    "鉴权": "在请求进入 handler 前校验身份、权限或 Token；失败通常直接返回 401/403。",
    "日志/追踪": "记录请求方法、路径、耗时、响应码或链路 ID，用于追踪与排障。",
    "参数校验": "在 handler 前统一解析、校验请求参数或请求体。",
    "计时/指标": "统计请求耗时并上报指标，用于性能观测与告警。",
    "异常处理": "捕获 handler 抛出的异常，并统一转换为错误响应。",
    "CORS": "统一设置跨域响应头，并处理浏览器的预检请求。",
    "压缩": "对响应体进行 gzip/brotli 压缩，降低传输体积。",
    "限流": "按 IP、用户或接口限制请求频率，防止过载。",
    "会话": "读取或写入会话与 Cookie，维护请求上下文。",
    "事务": "为请求包裹数据库事务，统一提交或回滚。",
    "其他": "在请求进入 handler 前或返回后统一执行的横切逻辑。",
}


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


# 架构组件按「有意义的模块边界」聚合，而不是每个最深目录一个盒子。
_MODULE_ROOTS = {
    "app", "src", "backend", "frontend", "web", "client",
    "packages", "services", "libs", "server", "api",
}


def _component_key(file_path):
    normalized = str(file_path or "").replace("\\", "/").strip("/")
    parts = [part for part in normalized.split("/") if part]
    dirs = parts[:-1] if len(parts) > 1 else []
    if not dirs:
        return "(root)"
    root = dirs[0]
    # frontend/src/pages/... -> frontend/src/pages；app/modules/agent/... -> app/modules/agent
    if len(dirs) >= 3 and (
        (root in {"frontend", "web", "client"} and dirs[1] in {"src", "app", "pages", "components"})
        or (root in {"app", "backend", "server", "services"} and dirs[1] in {"modules", "services"})
    ):
        return "/".join(dirs[:3])
    if root in _MODULE_ROOTS and len(dirs) >= 2:
        return "/".join(dirs[:2])
    return dirs[0]


def _layer_component(layer_name):
    if not layer_name or layer_name == "(root)":
        return "(root)"
    return _component_key(str(layer_name) + "/_")


def _component_container(role):
    text = str(role or "")
    if any(key in text for key in ("接口", "API", "路由", "入口", "控制器")):
        return "entry"
    if any(key in text for key in ("数据访问", "仓储", "DAO", "模型", "实体", "迁移", "数据库", "存储")):
        return "data"
    if any(key in text for key in ("基础设施", "工具", "配置", "测试", "脚本")):
        return "support"
    return "application"


def _component_kind(name, role):
    text = f"{name or ''} {role or ''}".lower()
    role_text = str(role or "")
    if "controller" in text or "/api" in text or "接口" in role_text:
        return "API"
    if "service" in text or "domain" in text or "业务" in role_text:
        return "DOMAIN"
    if "dao" in text or "repository" in text or "数据访问" in role_text:
        return "DAO"
    if "model" in text or "schema" in text or "entity" in text or "模型" in role_text:
        return "ENTITY"
    if "test" in text or "测试" in role_text:
        return "TEST"
    if "doc" in text:
        return "DOC"
    if "config" in text or "setting" in text or "配置" in role_text:
        return "CONFIG"
    if "core" in text or "util" in text or "infra" in text or "基础设施" in role_text:
        return "INFRA"
    if "script" in text or "脚本" in role_text:
        return "SCRIPT"
    return "MODULE"


def _module_tokens(value):
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", str(value or ""))
    return [
        token.lower() for token in
        re.split(r"[^0-9A-Za-z一-鿿]+", text) if token
    ]


def _token_hit(tokens, term):
    term = str(term or "").lower()
    if not term:
        return False
    return any(token == term or token.startswith(term) for token in tokens)


# 架构图按「技术能力 / 业务边界」聚合，而不是把目录层级直接当组件。
_SEMANTIC_MODULES = (
    {"key": "embedding", "name": "Embedding 向量化", "role": "文本向量化 / 语义表示",
     "kind": "DOMAIN", "container": "application", "tech": True,
     "terms": ("embedding", "embed", "vectorize", "vectorization", "bge",
               "sentence", "transformer", "encoder", "嵌入", "向量化")},
    {"key": "vector", "name": "向量存储", "role": "向量库 / 相似度检索",
     "kind": "DAO", "container": "data", "tech": True,
     "terms": ("faiss", "chroma", "milvus", "qdrant", "weaviate", "pinecone",
               "pgvector", "annoy", "vectorstore", "vector", "向量库", "向量检索")},
    {"key": "rag", "name": "RAG 检索", "role": "检索增强 / 召回 / 重排",
     "kind": "DOMAIN", "container": "application", "tech": True,
     "terms": ("rag", "retriev", "rerank", "recall", "semantic", "检索", "召回", "重排")},
    {"key": "knowledge", "name": "知识库", "role": "文档入库 / 切分 / 知识管理",
     "kind": "DOMAIN", "container": "application", "tech": True,
     "terms": ("knowledge", "document", "ingest", "chunk", "splitter", "loader",
               "parser", "知识库", "文档")},
    {"key": "llm", "name": "LLM 接入", "role": "大模型调用 / 生成",
     "kind": "INFRA", "container": "support", "tech": True,
     "terms": ("llm", "openai", "deepseek", "anthropic", "ollama", "gpt",
               "completion", "model_client", "大模型")},
    {"key": "agent", "name": "Agent 编排", "role": "Agent / 工具调用 / 工作流",
     "kind": "DOMAIN", "container": "application", "tech": True,
     "terms": ("agent", "langchain", "langgraph", "langflow", "planner",
               "executor", "workflow", "智能体", "编排")},
    {"key": "prompt", "name": "Prompt 管理", "role": "提示词模板 / 上下文组织",
     "kind": "CONFIG", "container": "support", "tech": True,
     "terms": ("prompt", "提示词")},
    {"key": "analysis", "name": "分析统计", "role": "数据分析 / 指标 / 报告",
     "kind": "DOMAIN", "container": "application", "tech": True,
     "terms": ("analysis", "analytics", "statistics", "metric", "report",
               "分析", "统计")},
    {"key": "auth", "name": "认证权限", "role": "登录 / Token / 权限",
     "kind": "INFRA", "container": "support", "tech": True,
     "terms": ("auth", "login", "permission", "security", "jwt", "oauth",
               "认证", "鉴权", "权限")},
    {"key": "api", "name": "API 接口层", "role": "接口 / 路由 / 控制器",
     "kind": "API", "container": "entry", "tech": False,
     "terms": ("api", "routes", "route", "controllers", "controller",
               "endpoint", "view", "handler", "接口", "路由")},
    {"key": "dao", "name": "数据访问", "role": "Repository / DAO / 持久化",
     "kind": "DAO", "container": "data", "tech": False,
     "terms": ("dao", "repository", "repo", "mapper", "dal", "persistence",
               "database", "db", "数据访问")},
    {"key": "model", "name": "数据模型", "role": "实体 / Schema / 数据表",
     "kind": "ENTITY", "container": "data", "tech": False,
     "terms": ("models", "model", "entities", "entity", "schemas", "schema",
               "dto", "数据结构")},
    {"key": "migration", "name": "数据库迁移", "role": "结构演进 / 迁移脚本",
     "kind": "DAO", "container": "data", "tech": False,
     "terms": ("migrations", "migration", "alembic", "flyway", "liquibase", "迁移")},
    {"key": "service", "name": "业务服务", "role": "Service / UseCase / 领域逻辑",
     "kind": "DOMAIN", "container": "application", "tech": False,
     "terms": ("service", "services", "usecase", "usecases", "domain", "业务")},
    {"key": "infra", "name": "基础设施", "role": "工具 / 配置 / 核心抽象",
     "kind": "INFRA", "container": "support", "tech": False,
     "terms": ("core", "utils", "util", "common", "infra", "infrastructure",
               "config", "settings", "bootstrap", "基础", "配置")},
    {"key": "test", "name": "测试", "role": "测试代码 / 夹具",
     "kind": "TEST", "container": "support", "tech": False,
     "terms": ("test", "tests", "spec", "fixture", "mock", "测试")},
    {"key": "docs", "name": "文档", "role": "说明 / 设计文档",
     "kind": "DOC", "container": "support", "tech": False,
     "terms": ("doc", "docs", "documentation", "readme", "文档")},
    {"key": "scripts", "name": "脚本", "role": "运维 / 批处理脚本",
     "kind": "SCRIPT", "container": "support", "tech": False,
     "terms": ("script", "scripts", "tool", "tools", "bin", "脚本")},
)


def _semantic_rule_result(rule):
    tier = "shared" if rule["key"] in {"test", "docs", "scripts", "infra"} else "backend"
    return {
        "name": rule["name"], "role": rule["role"], "kind": rule["kind"],
        "container": rule["container"], "semantic_key": rule["key"],
        "tier": tier,
    }


def _frontend_component(dir_tokens, file_tokens):
    tokens = set(dir_tokens) | set(file_tokens)
    if tokens & {"page", "pages", "view", "views"}:
        return {"name": "前端页面", "role": "页面 / 路由视图", "kind": "MODULE",
                "container": "entry", "semantic_key": "frontend-pages", "tier": "frontend"}
    if tokens & {"component", "components", "ui", "widget", "widgets"}:
        return {"name": "前端组件", "role": "UI 组件 / 交互", "kind": "MODULE",
                "container": "application", "semantic_key": "frontend-components",
                "tier": "frontend"}
    if tokens & {"router", "routing", "routes"}:
        return {"name": "前端路由", "role": "路由与导航", "kind": "MODULE",
                "container": "application", "semantic_key": "frontend-router",
                "tier": "frontend"}
    if tokens & {"store", "stores", "state", "redux", "pinia", "zustand"}:
        return {"name": "前端状态", "role": "状态管理 / 数据流", "kind": "MODULE",
                "container": "application", "semantic_key": "frontend-state",
                "tier": "frontend"}
    if tokens & {"api", "http", "request", "fetch", "services"}:
        return {"name": "前端 API", "role": "接口客户端 / 请求封装", "kind": "API",
                "container": "application", "semantic_key": "frontend-api",
                "tier": "frontend"}
    if tokens & {"style", "styles", "css", "assets", "static", "public"}:
        return {"name": "前端资源", "role": "样式 / 静态资源", "kind": "MODULE",
                "container": "support", "semantic_key": "frontend-assets",
                "tier": "frontend"}
    if tokens & {"type", "types", "typings"}:
        return {"name": "前端类型", "role": "类型定义 / 数据契约", "kind": "MODULE",
                "container": "application", "semantic_key": "frontend-types",
                "tier": "frontend"}
    return {"name": "前端应用", "role": "前端代码", "kind": "MODULE",
            "container": "application", "semantic_key": "frontend-app",
            "tier": "frontend"}


def _fallback_component(layer_name):
    layer = str(layer_name or "").replace("\\", "/").strip("/")
    key = _component_key(layer + "/_")
    parts = [part for part in key.split("/") if part]
    if not parts or key == "(root)":
        return {"name": "根目录", "role": "项目入口 / 根目录", "kind": "MODULE",
                "container": "application", "semantic_key": "root", "tier": "shared"}
    root = parts[0]
    if len(parts) >= 3 and root in {"app", "backend", "server", "services"} \
            and parts[1] in {"modules", "services"}:
        name = parts[2]
        return {"name": name, "role": "业务模块", "kind": "DOMAIN",
                "container": "application", "semantic_key": f"domain:{name}",
                "tier": "backend"}
    fallback = {
        "app": ("应用根目录", "应用入口 / 根目录", "application"),
        "src": ("源码根目录", "源码 / 应用代码", "application"),
        "backend": ("后端根目录", "后端服务入口", "entry"),
        "server": ("服务根目录", "服务入口", "entry"),
        "lib": ("共享库", "公共代码 / 基础能力", "support"),
        "libs": ("共享库", "公共代码 / 基础能力", "support"),
        "packages": ("共享库", "公共代码 / 基础能力", "support"),
        "modules": ("业务模块", "按业务拆分的模块集合", "application"),
    }
    if root in fallback:
        name, role, container = fallback[root]
        return {"name": name, "role": role, "kind": "MODULE",
                "container": container, "semantic_key": f"path:{key}",
                "tier": "shared" if container == "support" else "backend"}
    name = parts[-1]
    role, _ = inventory.module_role(layer)
    return {"name": name, "role": role or "业务模块",
            "kind": _component_kind(name, role),
            "container": _component_container(role),
            "semantic_key": f"path:{key}", "tier": "backend"}


def _semantic_component(file_path, names, layer_name):
    normalized = str(file_path or "").replace("\\", "/").strip("/")
    parts = [part for part in normalized.split("/") if part]
    dir_parts = parts[:-1]
    stem = parts[-1].rsplit(".", 1)[0] if parts else ""
    dir_tokens = set(_module_tokens(" ".join(dir_parts)))
    file_tokens = set(_module_tokens(stem))
    symbol_tokens = set()
    for name in names:
        symbol_tokens.update(_module_tokens(name))
    # 测试 / 文档优先，避免被业务或技术关键词吸走。
    if dir_tokens & {"test", "tests", "spec", "specs", "__tests__"} \
            or stem.lower().startswith(("test_", "spec_")) \
            or stem.lower().endswith(("_test", "_spec")):
        return _semantic_rule_result(next(
            rule for rule in _SEMANTIC_MODULES if rule["key"] == "test"
        ))
    if dir_tokens & {"doc", "docs", "documentation"}:
        return _semantic_rule_result(next(
            rule for rule in _SEMANTIC_MODULES if rule["key"] == "docs"
        ))
    # 前端按页面 / 组件 / 路由 / 状态拆分，不进入后端技术模块。
    extension = parts[-1].rsplit(".", 1)[-1].lower() if parts and "." in parts[-1] else ""
    frontend_exts = {"tsx", "jsx", "vue", "svelte", "css", "scss", "less", "html"}
    frontend_dirs = {
        "page", "pages", "view", "views", "component", "components", "ui",
        "store", "stores", "router", "routes", "type", "types", "typings",
        "style", "styles", "assets", "static", "public", "features",
    }
    if dir_parts and (
        dir_parts[0].lower() in {"frontend", "web", "client"}
        or (extension in frontend_exts and dir_tokens & frontend_dirs)
    ):
        return _frontend_component(dir_tokens, file_tokens)
    # 技术能力词命中文件或目录时优先于普通分层。
    best_rule, best_score = None, 0.0
    for rule in _SEMANTIC_MODULES:
        score = 0.0
        for term in rule.get("terms", ()):
            if _token_hit(dir_tokens, term):
                score += 6
            if _token_hit(file_tokens, term):
                score += 6 if rule.get("tech") else 2.5
            if _token_hit(symbol_tokens, term):
                score += 1.5
        if score > best_score:
            best_rule, best_score = rule, score
    if best_rule and best_score >= 5:
        return _semantic_rule_result(best_rule)
    return _fallback_component(layer_name)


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


def _next_symbol_name(lines, index, pattern):
    for following in lines[index + 1:index + 8]:
        match = pattern.search(following)
        if match:
            return match.group(1)
    return ""


def _middleware_category(name, snippet, kind=""):
    text = f"{name or ''} {snippet or ''} {kind or ''}"
    for label, pattern in _MIDDLEWARE_CATEGORY_RULES:
        if pattern.search(text):
            return label
    return "其他"


def _middleware_phase(kind, snippet, scope=""):
    text = str(snippet or "").lower()
    if "before_request" in text or "before_app_request" in text:
        return "请求前"
    if "after_request" in text or "after_app_request" in text or "teardown" in text:
        return "响应后"
    if scope == "request":
        return "请求前"
    if scope == "response":
        return "响应后"
    if "around" in text or kind.startswith("spring-aspect"):
        return "环绕"
    return "双向"


def _middleware_framework(kind, file_path, snippet, name=""):
    text = f"{kind or ''} {name or ''} {snippet or ''}"
    if "flask" in text:
        return "Flask"
    if "sanic" in text:
        return "Sanic"
    if "django" in text:
        return "Django"
    if "express" in text:
        return "Express"
    if "spring" in text:
        return "Spring"
    if "fastapi" in text or "starlette" in text:
        return "FastAPI / Starlette"
    suffix = Path(str(file_path or "")).suffix.lower()
    if suffix == ".java":
        return "Spring"
    if suffix in {".js", ".ts", ".tsx"}:
        return "Express"
    if "OncePerRequestFilter" in text or "HandlerInterceptor" in text \
            or " implements Filter" in text:
        return "Spring"
    if "MiddlewareMixin" in text:
        return "Django"
    if "BaseHTTPMiddleware" in text:
        return "FastAPI / Starlette"
    if suffix == ".py":
        return "Python"
    return "其他"


def _django_middleware_entries(text):
    match = re.search(r"\bMIDDLEWARE\s*=\s*\[(.*?)\]", text, re.S)
    if not match:
        return []
    start_line = text.count("\n", 0, match.start(1)) + 1
    entries = []
    for offset, line in enumerate(match.group(1).splitlines()):
        for quoted in re.findall(r"['\"]([^'\"]+)['\"]", line):
            name = quoted.rsplit(".", 1)[-1].strip()
            if name and "Middleware" in name:
                entries.append({
                    "name": name, "line": start_line + offset,
                    "snippet": line.strip(),
                    "invoked": not line.lstrip().startswith("#"),
                })
    return entries


def _middleware_breakdown(groups, field):
    counts = {}
    for group in groups:
        key = group.get(field) or "其他"
        row = counts.setdefault(key, {
            "name": key, "count": 0, "active": 0, "commented": 0,
        })
        row["count"] += 1
        if group.get("active"):
            row["active"] += 1
        if group.get("commented"):
            row["commented"] += 1
    return sorted(counts.values(), key=lambda item: (-item["count"], item["name"]))


def middlewares(project, max_files=4000):
    root = Path(project["root"])
    source_suffixes = {".java", ".js", ".ts", ".tsx", ".py"}
    grouped = {}
    sanic_register_hits = []
    middleware_tuple = []

    def add(name, kind, file_path, line_no, snippet, invoked, role, scope=""):
        name = str(name or "").strip() or kind
        framework = _middleware_framework(kind, file_path, snippet, name)
        category = _middleware_category(name, snippet, kind)
        phase = _middleware_phase(kind, snippet, scope)
        group = grouped.setdefault(name, {
            "name": name, "label": name, "kind": kind, "framework": framework,
            "category": category, "phase": phase,
            "description": _MIDDLEWARE_CATEGORY_DESC.get(category, _MIDDLEWARE_CATEGORY_DESC["其他"]),
            "commented": True, "active": False, "partially_commented": False,
            "registration_count": 0, "implementation_count": 0,
            "hits": [],
        })
        if role == "registration":
            group["kind"] = kind
            group["framework"] = framework
            group["category"] = category
            group["phase"] = phase
            group["description"] = _MIDDLEWARE_CATEGORY_DESC.get(
                category, _MIDDLEWARE_CATEGORY_DESC["其他"]
            )
        hit = {"file": file_path, "line": line_no, "snippet": snippet[:200],
               "invoked": bool(invoked), "role": role, "phase": phase}
        if hit not in group["hits"]:
            group["hits"].append(hit)

    for path in inventory._walk_configs(root, max_files=max_files):
        suffix = path.suffix.lower()
        if suffix not in source_suffixes:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        lines = text.splitlines()
        rel = str(path.relative_to(root)).replace("\\", "/")
        for index, line in enumerate(lines):
            invoked = not _is_commented(line, suffix)
            spring_class = _SPRING_MIDDLEWARE_CLASS.search(line)
            if spring_class:
                kind = ("spring-filter" if re.search(r"\bFilter\b", line, re.I)
                        else "spring-interceptor" if "Interceptor" in line
                        else "spring-component")
                add(spring_class.group(1), kind, rel, index + 1,
                    line.strip(), invoked, "implementation")
            if suffix == ".py":
                py_class = _PY_MIDDLEWARE_CLASS.search(line)
                if py_class and py_class.group(1) not in {"BaseMiddleware", "Middleware"}:
                    add(py_class.group(1), "python-middleware", rel, index + 1,
                        line.strip(), invoked, "implementation")
            if _SPRING_ASPECT.search(line):
                name = _next_symbol_name(lines, index, _CLASS_DECL)
                if name:
                    add(name, "spring-aspect", rel, index + 1,
                        line.strip(), invoked, "implementation")
            if _SPRING_ADVICE_CLASS.search(line):
                name = _next_symbol_name(lines, index, _CLASS_DECL)
                if name:
                    add(name, "spring-advice", rel, index + 1,
                        line.strip(), invoked, "implementation")
            advice = _SPRING_ADVICE_METHOD.search(line)
            if advice:
                name = _next_symbol_name(lines, index, _JAVA_METHOD_PATTERN)
                if name:
                    add(name, "spring-aspect", rel, index + 1,
                        f"{line.strip()} {advice.group(1)}", invoked, "implementation")
            for pattern, kind in _MIDDLEWARE_REGISTRATIONS:
                match = pattern.search(line)
                if not match:
                    continue
                name = match.group(1) if match.lastindex else ""
                scope = ""
                if kind == "decorator-middleware":
                    scope = str(name or "").lower()
                    name = _next_symbol_name(lines, index, _DEF_PATTERN)
                    kind = ("fastapi-middleware" if scope == "http"
                            else "sanic-middleware")
                elif kind == "flask-hook":
                    name = _next_symbol_name(lines, index, _DEF_PATTERN)
                elif kind == "sanic-register":
                    expr = str(name or "").strip()
                    scope_match = re.search(
                        r"attach_to\s*=\s*['\"](request|response)['\"]", line
                    )
                    scope = scope_match.group(1) if scope_match else ""
                    if re.search(r"\.(?:before|after)_(?:request|response)$", expr):
                        sanic_register_hits.append({
                            "file": rel, "line": index + 1, "snippet": line.strip(),
                            "invoked": invoked, "scope": scope,
                        })
                        continue
                    name = expr.rsplit(".", 1)[-1] or "Sanic 动态中间件"
                    kind = "sanic-middleware"
                add(name, kind, rel, index + 1, line.strip(), invoked,
                    "registration", scope)
        if suffix == ".py":
            tuple_match = re.search(
                r"\bMIDDLEWARE_TUPLE\s*(?::[^=\n]+)?=\s*[\(\[]([^\)\]]*)[\)\]]",
                text, re.S,
            )
            if tuple_match:
                tuple_line = text.count("\n", 0, tuple_match.start()) + 1
                for name in re.findall(r"\b([A-Z][A-Za-z0-9_]*)\b", tuple_match.group(1)):
                    middleware_tuple.append({
                        "name": name, "file": rel, "line": tuple_line,
                        "snippet": tuple_match.group(0).splitlines()[0].strip(),
                        "invoked": not _is_commented(
                            lines[tuple_line - 1] if tuple_line - 1 < len(lines) else "", suffix
                        ),
                    })
            for entry in _django_middleware_entries(text):
                add(entry["name"], "django-middleware", rel, entry["line"],
                    entry["snippet"], entry["invoked"], "registration")

    if middleware_tuple:
        for entry in middleware_tuple:
            add(entry["name"], "sanic-middleware", entry["file"], entry["line"],
                entry["snippet"], entry["invoked"], "declaration")
        for entry in middleware_tuple:
            for hit in sanic_register_hits:
                add(entry["name"], "sanic-middleware", hit["file"], hit["line"],
                    hit["snippet"], hit["invoked"], "registration", hit["scope"])
    elif sanic_register_hits:
        for hit in sanic_register_hits:
            add("Sanic 动态中间件", "sanic-middleware", hit["file"], hit["line"],
                hit["snippet"], hit["invoked"], "registration", hit["scope"])

    groups = sorted(grouped.values(), key=lambda item: (
        not item.get("active"), item["name"].casefold()
    ))
    commented_hits = []
    for group in groups:
        group["hits"].sort(key=lambda item: (
            item["file"], item["line"], item["role"]
        ))
        registrations = [hit for hit in group["hits"] if hit["role"] == "registration"]
        implementations = [hit for hit in group["hits"] if hit["role"] == "implementation"]
        active_registrations = sum(1 for hit in registrations if hit["invoked"])
        active_implementations = sum(1 for hit in implementations if hit["invoked"])
        group["registration_count"] = len(registrations)
        group["implementation_count"] = len(implementations)
        group["active_registration_count"] = active_registrations
        group["commented_registration_count"] = len(registrations) - active_registrations
        group["implemented_active"] = active_implementations > 0
        group["unregistered"] = bool(implementations) and not registrations
        if registrations:
            group["active"] = active_registrations > 0
            group["commented"] = active_registrations == 0
            group["partially_commented"] = 0 < active_registrations < len(registrations)
        else:
            group["active"] = active_implementations > 0
            group["commented"] = not group["active"]
            group["partially_commented"] = False
        phase_hits = [hit for hit in registrations if hit["invoked"]] or registrations
        phases = {hit.get("phase") for hit in phase_hits}
        if {"请求前", "响应后"}.issubset(phases):
            group["phase"] = "双向"
        elif phases:
            group["phase"] = sorted(phases)[0]
        for hit in group["hits"]:
            if not hit["invoked"]:
                commented_hits.append({
                    "name": group["name"], "file": hit["file"], "line": hit["line"],
                    "snippet": hit["snippet"], "framework": group["framework"],
                    "category": group["category"],
                })

    active_registrations = sum(g["active_registration_count"] for g in groups)
    total_registrations = sum(g["registration_count"] for g in groups)
    commented_registrations = total_registrations - active_registrations
    unregistered = sum(1 for group in groups if group["unregistered"])
    warnings = []
    if not groups:
        warnings.append("未识别到中间件注册或实现。")
    else:
        if commented_registrations:
            warnings.append(
                f"{commented_registrations} 处中间件注册语句被注释，"
                "代码存在但未生效；排查追踪日志缺失时先检查这些位置。"
            )
        if unregistered:
            warnings.append(
                f"{unregistered} 个中间件实现未找到注册点，可能未被框架加载。"
            )
        if not active_registrations:
            warnings.append("当前未发现已生效的中间件注册。")
    overview = {
        "by_framework": _middleware_breakdown(groups, "framework"),
        "by_category": _middleware_breakdown(groups, "category"),
        "by_phase": _middleware_breakdown(groups, "phase"),
        "commented_hits": commented_hits,
        "warnings": warnings,
    }
    return {
        "groups": groups,
        "stats": {
            "names": len(groups),
            "active": sum(1 for group in groups if group["active"]),
            "commented": sum(1 for group in groups if group["commented"]),
            "registrations": total_registrations,
            "active_registrations": active_registrations,
            "commented_registrations": commented_registrations,
            "implementations": sum(1 for group in groups if group["implementation_count"]),
            "unregistered": unregistered,
            "frameworks": len({group["framework"] for group in groups}),
            "categories": len({group["category"] for group in groups}),
        },
        "overview": overview,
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


def _decoration_tags(decorations):
    tags = []
    for match in re.finditer(r"tag:\s*([^,]+)", decorations or ""):
        name = match.group(1).strip()
        if name and name not in tags:
            tags.append(name)
    return tags


def _git_tags(root):
    """List tags with release boundaries and commits since the previous tag."""
    result = _git(root, [
        "for-each-ref", "refs/tags", "--sort=-creatordate",
        "--format=%(refname:short)\x1f%(objectname)\x1f%(*objectname)"
        "\x1f%(creatordate:iso-strict)\x1f%(*subject)\x1f%(subject)",
    ])
    if result.returncode:
        return []
    tags = []
    for line in result.stdout.splitlines():
        parts = line.split("\x1f", 5)
        if len(parts) < 5 or not parts[0].strip():
            continue
        name, obj, peeled, date, commit_subject = parts[:5]
        subject = (parts[5] if len(parts) > 5 else "").strip()
        tags.append({
            "name": name.strip(),
            "commit": (peeled or obj).strip(),
            "short": (peeled or obj).strip()[:10],
            "date": date.strip(),
            "subject": commit_subject.strip() or subject,
            "commits": 0,
        })
    previous = None
    for tag in reversed(tags):
        args = ["rev-list", "--count", tag["commit"]]
        if previous:
            args += ["--not", previous]
        count = _git(root, args)
        if count.returncode == 0:
            try:
                tag["commits"] = int(count.stdout.strip() or 0)
            except ValueError:
                tag["commits"] = 0
        previous = tag["commit"]
    return tags


def git_archaeology(project, max_commits=800):
    max_commits = min(2000, max(1, int(max_commits)))
    root, is_repo = _git_context(project)
    empty = {
        "is_repo": is_repo, "total_commits": 0, "branch": "", "trend": [],
        "first_commit": None, "last_commit": None, "contributors": [],
        "months": [], "hot_files": [], "recent": [], "commits": [],
        "tags": [], "tag_count": 0,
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
    tags = _git_tags(root)
    log_args = ["log", "--all", f"-n{max_commits}",
                "--format=%H%x1f%aI%x1f%an%x1f%s%x1f%D"]
    logs = _git(root, log_args)
    records = []
    for line in logs.stdout.splitlines():
        parts = line.split("\x1f", 4)
        if len(parts) >= 4:
            records.append({
                "sha": parts[0], "date": parts[1], "author": parts[2],
                "subject": parts[3],
                "tags": _decoration_tags(parts[4] if len(parts) > 4 else ""),
            })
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
        "commits": records[:300], "tags": tags, "tag_count": len(tags),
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
        item["path"] = item["_path"]
        if item["_rename"]:
            item["old_path"] = item["_rename"]["from"]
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


def _resolve_commit(root, sha):
    text = str(sha or "").strip()
    if not re.fullmatch(r"[0-9a-fA-F]{4,40}", text):
        raise ValueError("sha 不合法")
    result = _git(root, ["rev-parse", "--verify", f"{text}^{{commit}}"])
    if result.returncode:
        raise ValueError("找不到该提交")
    return result.stdout.strip()


def _commit_parent(root, sha):
    result = _git(root, ["rev-parse", "--verify", f"{sha}^"])
    return result.stdout.strip() if result.returncode == 0 else None


def _numstat_target(path):
    rename = re.search(r"\{(.+?) => (.+?)\}", path)
    if rename:
        prefix, suffix = path[:rename.start()], path[rename.end():]
        return prefix + rename.group(2) + suffix
    if " => " in path:
        return path.split(" => ", 1)[1]
    return path


def _commit_status(code):
    return {
        "A": "added", "M": "modified", "D": "deleted",
        "R": "renamed", "C": "copied", "T": "typechange",
    }.get((code or "M")[:1].upper(), "modified")


def _commit_files(root, sha, parent):
    if parent:
        statuses = _git(root, ["diff", "--name-status", "-M", "--no-ext-diff", parent, sha])
        numstats = _git(root, ["diff", "--numstat", "-M", "--no-ext-diff", parent, sha])
    else:
        statuses = _git(root, ["diff-tree", "--root", "--no-commit-id", "-r",
                               "--name-status", "-M", sha])
        numstats = _git(root, ["diff-tree", "--root", "--no-commit-id", "-r",
                               "--numstat", "-M", sha])
    stats = {}
    for line in numstats.stdout.splitlines():
        columns = line.split("\t")
        if len(columns) < 3:
            continue
        target = _numstat_target("\t".join(columns[2:]))
        binary = columns[0] == "-" or columns[1] == "-"
        stats[target] = {
            "added": 0 if binary else int(columns[0] or 0),
            "removed": 0 if binary else int(columns[1] or 0),
            "binary": binary,
        }
    files = []
    for line in statuses.stdout.splitlines():
        columns = line.split("\t")
        if len(columns) < 2:
            continue
        code = columns[0].strip()
        if code[:1].upper() in {"R", "C"} and len(columns) >= 3:
            old_path, path = columns[1], columns[2]
        else:
            old_path, path = None, columns[-1]
        row = {
            "path": path, "old_path": old_path,
            "status": _commit_status(code), "code": code[:1].upper() or "M",
        }
        row.update(stats.get(path, {"added": 0, "removed": 0, "binary": False}))
        files.append(row)
    return files


def git_commit(project, sha):
    """Describe one commit and every file it changed."""
    root, is_repo = _git_context(project)
    if not is_repo:
        raise ValueError("当前目录不是 Git 仓库")
    full = _resolve_commit(root, sha)
    meta = _git(root, ["show", "-s", "--format=%H%x1f%aI%x1f%an%x1f%s", full])
    parts = meta.stdout.strip().split("\x1f", 3)
    if len(parts) < 4:
        raise ValueError("无法读取提交信息")
    parent = _commit_parent(root, full)
    files = _commit_files(root, full, parent)
    tag_result = _git(root, ["tag", "--points-at", full])
    tags = [line.strip() for line in tag_result.stdout.splitlines() if line.strip()]
    return {
        "sha": parts[0], "short": parts[0][:10], "date": parts[1],
        "author": parts[2], "subject": parts[3], "parent": parent,
        "tags": tags, "files": files[:500],
        "stats": {
            "files": len(files),
            "added": sum(item["added"] for item in files),
            "removed": sum(item["removed"] for item in files),
        },
    }


def _repo_path(value):
    text = str(value or "").replace("\\", "/").strip()
    if not text:
        raise ValueError("缺少 file 参数")
    if text.startswith("/") or ".." in Path(text).parts:
        raise ValueError("file 必须是项目内相对路径")
    return text


def _git_blob(root, revision, path, max_chars=300000):
    result = _git(root, ["show", f"{revision}:{path}"], timeout=20)
    if result.returncode:
        return None
    text = result.stdout
    return {
        "text": text[:max_chars],
        "binary": "\x00" in text,
        "truncated": len(text) > max_chars,
    }


def _rename_source(root, parent, sha, path):
    result = _git(root, ["diff", "--name-status", "-M", "--no-ext-diff", parent, sha])
    for line in result.stdout.splitlines():
        columns = line.split("\t")
        if len(columns) >= 3 and columns[0][:1].upper() in {"R", "C"} and columns[2] == path:
            return columns[1]
    return None


def _diff_rows(old_text, new_text, line_limit=2500):
    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    truncated = len(old_lines) > line_limit or len(new_lines) > line_limit
    old_cmp, new_cmp = old_lines[:line_limit], new_lines[:line_limit]
    matcher = difflib.SequenceMatcher(None, old_cmp, new_cmp)
    rows = []
    for kind, i1, i2, j1, j2 in matcher.get_opcodes():
        if kind == "equal":
            for offset in range(i2 - i1):
                rows.append({"kind": "equal", "old_no": i1 + offset + 1,
                             "new_no": j1 + offset + 1,
                             "old": old_cmp[i1 + offset], "new": new_cmp[j1 + offset]})
        elif kind == "delete":
            for index in range(i1, i2):
                rows.append({"kind": "delete", "old_no": index + 1,
                             "new_no": None, "old": old_cmp[index], "new": ""})
        elif kind == "insert":
            for index in range(j1, j2):
                rows.append({"kind": "insert", "old_no": None,
                             "new_no": index + 1, "old": "", "new": new_cmp[index]})
        else:
            common = min(i2 - i1, j2 - j1)
            for offset in range(common):
                rows.append({"kind": "change", "old_no": i1 + offset + 1,
                             "new_no": j1 + offset + 1,
                             "old": old_cmp[i1 + offset], "new": new_cmp[j1 + offset]})
            for index in range(i1 + common, i2):
                rows.append({"kind": "delete", "old_no": index + 1,
                             "new_no": None, "old": old_cmp[index], "new": ""})
            for index in range(j1 + common, j2):
                rows.append({"kind": "insert", "old_no": None,
                             "new_no": index + 1, "old": "", "new": new_cmp[index]})
    return rows, truncated, len(old_lines), len(new_lines)


def git_file_diff(project, sha, rel_path, old_path=None):
    """Side-by-side line diff of one file between a commit and its parent."""
    root, is_repo = _git_context(project)
    if not is_repo:
        raise ValueError("当前目录不是 Git 仓库")
    full = _resolve_commit(root, sha)
    rel = _repo_path(rel_path)
    parent = _commit_parent(root, full)
    new_blob = _git_blob(root, full, rel)
    old_rel = _repo_path(old_path) if old_path else rel
    old_blob = _git_blob(root, parent, old_rel) if parent else None
    if old_blob is None and parent and not old_path:
        detected = _rename_source(root, parent, full, rel)
        if detected:
            old_rel = detected
            old_blob = _git_blob(root, parent, old_rel)
    if new_blob is None and old_blob is None:
        raise ValueError("该提交中找不到此文件")
    if old_blob is None:
        status = "added"
    elif new_blob is None:
        status = "deleted"
    elif old_rel != rel:
        status = "renamed"
    else:
        status = "modified"
    old_text = (old_blob or {}).get("text", "")
    new_text = (new_blob or {}).get("text", "")
    binary = bool((old_blob or {}).get("binary") or (new_blob or {}).get("binary"))
    rows, line_truncated = [], False
    old_count = len(old_text.splitlines())
    new_count = len(new_text.splitlines())
    if not binary:
        rows, line_truncated, old_count, new_count = _diff_rows(old_text, new_text)
    truncated = line_truncated or bool(
        (old_blob or {}).get("truncated") or (new_blob or {}).get("truncated")
    )
    added = sum(1 for row in rows if row["kind"] in {"insert", "change"})
    removed = sum(1 for row in rows if row["kind"] in {"delete", "change"})
    return {
        "sha": full, "short": full[:10], "parent": parent,
        "file": rel, "old_path": old_rel if old_rel != rel else None,
        "status": status, "binary": binary, "truncated": truncated,
        "rows": rows, "old_lines": old_count, "new_lines": new_count,
        "stats": {"added": added, "removed": removed},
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
    file_nodes = {}
    for node in nodes:
        file_path = node.get("file_path") or ""
        if inventory.is_noise_path(file_path):
            continue
        # 隐藏目录（.agents/.claude/.venv 等）不是系统架构的一部分。
        if any(part.startswith(".") for part in file_path.replace("\\", "/").split("/") if part):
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
        file_nodes.setdefault(file_path, []).append(node)

    layers = []
    for layer_name, layer in by_layer.items():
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

    # 架构图组件按技术能力 / 业务边界聚合；目录层级只作为明细层。
    file_component = {}
    component_rows = {}
    for file_path, node_list in file_nodes.items():
        layer_name = _architecture_layer(file_path)
        names = [
            node.get("qualified_name") or node.get("name") or ""
            for node in node_list
        ]
        semantic = _semantic_component(file_path, names, layer_name)
        component_name = semantic["name"]
        row = component_rows.setdefault(component_name, {
            "name": component_name, "role": semantic["role"],
            "kind": semantic["kind"], "container": semantic["container"],
            "tier": semantic.get("tier") or "backend",
            "semantic_key": semantic.get("semantic_key") or "",
            "symbols": 0, "files": set(), "layers": set(),
            "sample": "", "sample_line": 1, "sample_count": 0,
        })
        row["symbols"] += len(node_list)
        row["files"].add(file_path)
        row["layers"].add(layer_name)
        file_component[file_path] = component_name
        if len(node_list) > row["sample_count"]:
            sample_node = node_list[0]
            row["sample"] = file_path
            row["sample_line"] = sample_node.get("start_line") or 1
            row["sample_count"] = len(node_list)
    components = []
    for row in sorted(component_rows.values(),
                      key=lambda item: (-item["symbols"], item["name"].casefold())):
        components.append({
            "name": row["name"], "role": row["role"],
            "symbols": row["symbols"], "layers": len(row["layers"]),
            "files": len(row["files"]), "kind": row["kind"],
            "container": row["container"], "tier": row["tier"],
            "semantic_key": row["semantic_key"],
            "evidence": row["sample"], "evidence_line": row["sample_line"],
        })

    flow_weights = {}
    for source_id, target_id in calls:
        source, target = by_id.get(source_id), by_id.get(target_id)
        if not source or not target:
            continue
        source_component = file_component.get(source.get("file_path"))
        target_component = file_component.get(target.get("file_path"))
        if not source_component or not target_component:
            continue
        if source_component == target_component:
            continue
        key = (source_component, target_component)
        flow_weights[key] = flow_weights.get(key, 0) + 1
    flows = [
        {"from": source, "to": target, "weight": weight}
        for (source, target), weight in sorted(
            flow_weights.items(), key=lambda item: (-item[1], item[0])
        )
    ]
    external = inventory.external_systems(project["root"])
    datastores = [
        {"category": item["category"], "systems": sorted({
            hit["name"] for hit in item.get("hits", [])
        }), "count": item.get("count", 0)}
        for item in external if item.get("category") in {"database", "cache", "object_storage"}
    ]
    external_weights = {}
    for item in external:
        category = item.get("category") or ""
        for hit in item.get("hits", []):
            component_name = file_component.get(hit.get("file_path"))
            if not component_name:
                continue
            system = hit.get("name") or category
            key = (component_name, system, category)
            external_weights[key] = external_weights.get(key, 0) + 1
    external_edges = [
        {"from": source, "to": target, "category": category, "weight": weight}
        for (source, target, category), weight in sorted(
            external_weights.items(), key=lambda item: (-item[1], item[0])
        )
    ]
    # 配置命中通常位于仓库根目录，无法映射到具体代码组件；
    # 此时用“数据层组件 → 数据存储”的分层关系补出外部依赖边，并标注为推断。
    if not external_edges and datastores:
        data_components = [item for item in components if item.get("container") == "data"]
        for component in data_components:
            for store in datastores:
                for system in (store.get("systems") or [])[:2]:
                    external_edges.append({
                        "from": component["name"], "to": system,
                        "category": store.get("category") or "",
                        "weight": 1, "heuristic": True,
                    })
    mermaid = ["flowchart LR"]
    for component in components:
        label = f'{component["name"]}\\n{component["role"]} ({component["symbols"]})'
        mermaid.append(
            f'  {_mermaid_id(component["name"])}["{label.replace(chr(34), chr(39))}"]'
        )
    for edge in flows:
        mermaid.append(
            f'  {_mermaid_id(edge["from"])} -->|{edge["weight"]}| {_mermaid_id(edge["to"])}'
        )
    return {
        "layers": layers, "flows": flows, "external": external,
        "external_edges": external_edges,
        "components": components, "datastores": datastores,
        "mermaid": "\n".join(mermaid),
        "stats": {"layers": len(layers), "components": len(components),
                  "flows": len(flows), "external_edges": len(external_edges),
                  "symbols": sum(row["symbols"] for row in component_rows.values())},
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


def _py_unparse(node):
    try:
        return ast.unparse(node)
    except Exception:
        return ""


def _py_literal(node):
    try:
        return ast.literal_eval(node)
    except Exception:
        return None


def _py_call_name(node):
    if not isinstance(node, ast.Call):
        return ""
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def _py_type_name(node):
    if node is None:
        return "Object"
    text = _py_unparse(node)
    if isinstance(node, ast.Call):
        return _py_call_name(node) or text
    generic = re.search(r"<([\w.$]+)|\[([\w.$]+)", text)
    if generic:
        return generic.group(1) or generic.group(2) or text
    return text.rsplit(".", 1)[-1] or "Object"


def _py_model_metadata(root, file_path):
    """解析 SQLAlchemy / Django / Pydantic 模型的字段和关系。"""
    path = (Path(root) / str(file_path or ""))
    try:
        path = path.resolve()
        path.relative_to(Path(root).resolve())
        source = path.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return {}
    try:
        module = ast.parse(source)
    except SyntaxError:
        return {}
    result = {}
    for cls in [node for node in ast.walk(module) if isinstance(node, ast.ClassDef)]:
        table = ""
        fields, relationships = [], []
        for stmt in cls.body:
            if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 \
                    and isinstance(stmt.targets[0], ast.Name):
                name = stmt.targets[0].id
                if name == "__tablename__":
                    table = str(_py_literal(stmt.value) or "")
                    continue
                value = stmt.value
                if not isinstance(value, ast.Call):
                    continue
                func_name = _py_call_name(value)
                if func_name == "Column":
                    type_name = "Object"
                    foreign_key = ""
                    primary = name == "id"
                    nullable = True
                    comment = ""
                    for arg in value.args:
                        inner = _py_call_name(arg)
                        if inner == "ForeignKey" and arg.args:
                            foreign_key = str(_py_literal(arg.args[0]) or "")
                        elif not type_name or type_name == "Object":
                            type_name = _py_type_name(arg)
                    for keyword in value.keywords:
                        if keyword.arg == "ForeignKey" and keyword.value.args:
                            foreign_key = str(_py_literal(keyword.value.args[0]) or "")
                        elif keyword.arg == "primary_key":
                            primary = bool(_py_literal(keyword.value))
                        elif keyword.arg == "nullable":
                            nullable = bool(_py_literal(keyword.value))
                        elif keyword.arg == "comment":
                            comment = str(_py_literal(keyword.value) or "")
                    fields.append({
                        "name": name, "type": type_name, "start_line": stmt.lineno,
                        "signature": f"{type_name} {name}", "return_type": "",
                        "primary_key": primary, "required": not nullable,
                        "comment": comment,
                    })
                    if foreign_key:
                        relationships.append({
                            "target_name": "", "table": foreign_key.split(".")[0],
                            "field": name, "kind": "foreign-key",
                            "cardinality": "many-to-one",
                        })
                elif func_name in {"relationship", "backref"}:
                    target = ""
                    if value.args:
                        target = str(_py_literal(value.args[0]) or _py_unparse(value.args[0]))
                    for keyword in value.keywords:
                        if keyword.arg in {"argument", "back_populates"} and not target:
                            target = str(_py_literal(keyword.value) or "")
                    plural = name.endswith("s") or name.endswith("_list")
                    relationships.append({
                        "target_name": target, "table": "",
                        "field": name, "kind": "relationship",
                        "cardinality": "one-to-many" if plural else "many-to-one",
                    })
                elif func_name in {"ForeignKey", "OneToOneField", "ManyToManyField"}:
                    target = ""
                    if value.args:
                        literal = _py_literal(value.args[0])
                        target = str(literal if literal is not None
                                     else _py_unparse(value.args[0]))
                    fields.append({
                        "name": name, "type": func_name, "start_line": stmt.lineno,
                        "signature": f"{func_name} {name}", "return_type": "",
                        "primary_key": name == "id", "required": True, "comment": "",
                    })
                    relationships.append({
                        "target_name": target, "table": target.split(".")[0],
                        "field": name, "kind": "foreign-key",
                        "cardinality": "many-to-one" if func_name != "ManyToManyField" else "one-to-many",
                    })
            elif isinstance(stmt, ast.AnnAssign) \
                    and isinstance(stmt.target, ast.Name):
                name = stmt.target.id
                annotation = _py_unparse(stmt.annotation)
                if not annotation or name.startswith("_"):
                    continue
                required = stmt.value is None
                fields.append({
                    "name": name, "type": _py_type_name(stmt.annotation),
                    "start_line": stmt.lineno,
                    "signature": f"{name}: {annotation}", "return_type": "",
                    "primary_key": name == "id", "required": required, "comment": "",
                })
        result[cls.name] = {"table": table, "fields": fields,
                            "relationships": relationships}
    return result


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
    python_meta = {}
    python_relationships = {}
    for file_path in sorted({node["file_path"] for node in candidates
                             if str(node.get("file_path") or "").endswith(".py")}):
        metadata = _py_model_metadata(project["root"], file_path)
        for name, info in metadata.items():
            python_meta[(file_path, name)] = info
    fields_by_id, entities = {}, []
    fields_con = sqlite3.connect(f"file:{project['db']}?mode=ro", uri=True)
    fields_con.row_factory = sqlite3.Row
    try:
        for node in candidates:
            meta = python_meta.get((node["file_path"], node["name"]))
            if meta:
                fields = [dict(item) for item in meta["fields"]]
                table_name = meta["table"]
                python_relationships[node["id"]] = meta["relationships"]
            else:
                fields = flow._class_fields(fields_con, node.get("name"), node.get("file_path"))
                table_name = ""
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
                primary = bool(field.get("primary_key")
                               or re.search(r"@(?:Id|EmbeddedId)\b", declaration)
                               or (field.get("name") or "").casefold() == "id")
                columns.append({
                    "name": field.get("name") or "", "type": field.get("type") or "Object",
                    "line": field.get("start_line") or 0, "primary_key": primary,
                    "annotations": annotations, "inherited": bool(field.get("inherited")),
                })
            entities.append({
                "id": node["id"], "name": node.get("name") or "",
                "qualified_name": node.get("qualified_name") or node.get("name") or "",
                "kind": node.get("kind") or "",
                "table": table_name or _entity_table_name(project["root"], node),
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
    entity_by_name = {}
    entity_by_table = {}
    for entity in entities:
        entity_by_name.setdefault(str(entity.get("name") or "").casefold(), entity)
        entity_by_table.setdefault(str(entity.get("table") or "").casefold(), entity)
    relation_seen = set()
    relation_pairs = set()
    for node in candidates:
        for relation in python_relationships.get(node["id"], []):
            target = None
            target_name = str(relation.get("target_name") or "").rsplit(".", 1)[-1]
            if target_name:
                target = entity_by_name.get(target_name.casefold())
            if not target and relation.get("table"):
                target = entity_by_table.get(str(relation["table"]).casefold())
            if not target or target["id"] == node["id"]:
                continue
            pair = (node["id"], target["id"])
            if pair in relation_pairs:
                continue
            relation_pairs.add(pair)
            key = (node["id"], target["id"], relation.get("field") or "",
                   relation.get("kind") or "")
            if key in relation_seen:
                continue
            relation_seen.add(key)
            relationships.append({
                "source": node["id"], "target": target["id"],
                "source_name": node.get("name") or "",
                "target_name": target.get("name") or "",
                "field": relation.get("field") or "",
                "kind": relation.get("kind") or "relationship",
                "cardinality": relation.get("cardinality") or "unknown",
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
