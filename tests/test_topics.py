import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import topics


class TopicTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / "graph.db"
        con = sqlite3.connect(self.db_path)
        try:
            con.execute(
                "CREATE TABLE nodes(id TEXT,kind TEXT,name TEXT,qualified_name TEXT,"
                "file_path TEXT,start_line INTEGER)"
            )
            con.execute(
                "INSERT INTO nodes VALUES('handler-1','function','list_users',"
                "'list_users','src/users.py',18)"
            )
            con.execute(
                "CREATE TABLE edges(id INTEGER PRIMARY KEY,source TEXT,target TEXT,kind TEXT)"
            )
            con.commit()
        finally:
            con.close()
        self.project = {"db": str(self.db_path)}
        self.routes = [
            {"id": "r1", "method": "get", "path": "/api/v1/users/{id}",
             "handler_node_id": "handler-1", "file_path": "", "line": 0},
            {"id": "r2", "method": "POST", "path": "/health",
             "handler_name": "health_check", "handler_node_id": "",
             "file_path": "src/health.py", "line": 7, "view_class": ""},
        ]

    def tearDown(self):
        self.temp.cleanup()

    def test_config_switches_flattens_values_and_redacts_secrets(self):
        root = Path(self.temp.name) / "config-project"
        root.mkdir()
        (root / ".env").write_text(
            "DEBUG=true\nAPI_TOKEN=secret-value\n", encoding="utf-8"
        )
        (root / "application.yml").write_text(
            "service:\n  timeout: 30s\n  port: 8080\n", encoding="utf-8"
        )
        (root / "settings.py").write_text(
            "debug = os.getenv('DEBUG', 'false')\n"
            "token = os.environ.get('API_TOKEN', 'default-secret')\n", encoding="utf-8"
        )
        result = topics.config_switches({"root": str(root)})
        switches = {item["key"]: item for item in result["switches"]}
        self.assertEqual(switches["DEBUG"]["type"], "bool")
        self.assertEqual(switches["service.timeout"]["type"], "duration")
        self.assertEqual(switches["service.port"]["type"], "number")
        self.assertEqual(switches["API_TOKEN"]["type"], "secret")
        self.assertEqual(switches["API_TOKEN"]["value"], "<redacted>")
        self.assertNotIn("secret-value", repr(result))
        reads = {item["key"]: item for item in result["env_reads"]}
        self.assertEqual(reads["DEBUG"]["default"], "false")
        self.assertEqual(reads["API_TOKEN"]["source"], "os.environ.get")
        self.assertEqual(reads["API_TOKEN"]["default"], "<redacted>")
        self.assertEqual(result["stats"]["bools"], 1)
        self.assertEqual(result["stats"]["secrets"], 1)

    def test_faq_contains_evidence_references_from_available_inventory(self):
        result = topics.faq("demo", {
            "db": str(self.db_path), "root": str(self.db_path.parent),
        })
        self.assertTrue(result["items"])
        self.assertIn("目录", result["items"][0]["q"])
        self.assertIn("refs", result["items"][0])

    def test_manual_numbers_only_selected_chapters_and_supports_compact_mode(self):
        with patch("topics.flow.list_routes", return_value=[]):
            result = topics.manual(
                "demo", {"db": str(self.db_path), "root": str(self.db_path.parent),
                         "name": "Example"},
                sections="api,overview", detail="compact",
            )
        self.assertEqual([item["id"] for item in result["sections"]], ["api", "overview"])
        self.assertIn("## 1. API 接口", result["markdown"])
        self.assertIn("## 2. 项目概览", result["markdown"])
        self.assertNotIn("## 3.", result["markdown"])
        self.assertEqual(result["meta"]["section_count"], 2)
        self.assertEqual(result["filename"], "Example-项目说明书.md")

    def test_manual_rejects_unknown_detail_and_sections(self):
        project = {"db": str(self.db_path), "root": str(self.db_path.parent)}
        with self.assertRaisesRegex(ValueError, "detail"):
            topics.manual("demo", project, detail="verbose")
        with self.assertRaisesRegex(ValueError, "未知说明书章节"):
            topics.manual("demo", project, sections=["unlisted"])

    def test_manual_exports_er_section(self):
        project = {"db": str(self.db_path), "root": str(self.db_path.parent)}
        diagram = {"entities": [], "relationships": [], "mermaid": "erDiagram",
                   "stats": {"entities": 0, "relationships": 0, "fields": 0}}
        with patch("topics.inventory.project_inventory", return_value={}), \
             patch("topics.er_diagram", return_value=diagram):
            result = topics.manual("demo", project, sections="er", detail="compact")
        self.assertEqual(result["sections"][0]["id"], "er")
        self.assertIn("erDiagram", result["markdown"])

    def test_middlewares_finds_python_hooks_java_filters_and_express_registration(self):
        root = Path(self.temp.name) / "middleware-project"
        root.mkdir()
        (root / "app.py").write_text(
            "@app.before_request\n"
            "def load_user():\n"
            "    return None\n"
            "app.add_middleware(TraceMiddleware)\n", encoding="utf-8"
        )
        (root / "AuthFilter.java").write_text(
            "class AuthFilter extends OncePerRequestFilter {\n}\n", encoding="utf-8"
        )
        (root / "server.js").write_text(
            "app.use('/api', authGuard);\n"
            "// app.use(disabledGuard)\n", encoding="utf-8"
        )
        result = topics.middlewares({"root": str(root)})
        groups = {item["name"]: item for item in result["groups"]}
        self.assertIn("load_user", groups)
        self.assertIn("TraceMiddleware", groups)
        self.assertIn("AuthFilter", groups)
        self.assertIn("authGuard", groups)
        self.assertIn("disabledGuard", groups)
        self.assertFalse(groups["load_user"]["commented"])
        self.assertFalse(groups["AuthFilter"]["commented"])
        self.assertTrue(groups["disabledGuard"]["commented"])
        self.assertEqual(result["stats"]["names"], 5)

    def test_middlewares_detect_sanic_dynamic_tuple_registration(self):
        root = Path(self.temp.name) / "sanic-middleware"
        (root / "middlewares").mkdir(parents=True)
        (root / "app.py").write_text(
            "from middlewares import MIDDLEWARE_TUPLE\n"
            "def register_middleware(app):\n"
            "    for middle in MIDDLEWARE_TUPLE:\n"
            "        app.register_middleware(middle.before_request, attach_to='request')\n"
            "        # app.register_middleware(middle.before_response, attach_to='response')\n",
            encoding="utf-8",
        )
        (root / "middlewares" / "__init__.py").write_text(
            "MIDDLEWARE_TUPLE = (VerifyTokenMiddleware,)\n",
            encoding="utf-8",
        )
        (root / "middlewares" / "verify.py").write_text(
            "class VerifyTokenMiddleware(BaseMiddleware):\n"
            "    async def before_request(self, request):\n"
            "        return None\n",
            encoding="utf-8",
        )
        result = topics.middlewares({"root": str(root)})
        groups = {item["name"]: item for item in result["groups"]}
        self.assertIn("VerifyTokenMiddleware", groups)
        group = groups["VerifyTokenMiddleware"]
        self.assertEqual(group["framework"], "Sanic")
        self.assertEqual(group["category"], "鉴权")
        self.assertEqual(group["phase"], "请求前")
        self.assertTrue(group["active"])
        self.assertTrue(group["partially_commented"])
        self.assertEqual(group["registration_count"], 2)
        self.assertEqual(group["implementation_count"], 1)
        self.assertEqual(result["stats"]["active_registrations"], 1)
        self.assertGreaterEqual(result["stats"]["commented_registrations"], 1)
        self.assertTrue(result["overview"]["commented_hits"])
        self.assertTrue(result["overview"]["by_framework"])

    def test_api_table_resolves_handler_and_groups_versioned_paths(self):
        with patch("topics.flow.list_routes", return_value=self.routes):
            result = topics.api_table("demo", self.project)
        self.assertEqual(result["stats"], {"routes": 2, "groups": 2})
        first = result["items"][0]
        self.assertEqual(first["method"], "GET")
        self.assertEqual(first["handler"], "list_users")
        self.assertEqual(first["domain"], "users")
        self.assertEqual(first["file_path"], "src/users.py")
        self.assertEqual(first["line"], 18)
        self.assertIn("| GET | /api/v1/users/{id} | list_users | users |", result["markdown"])

    def test_api_table_includes_optional_request_parameters_and_honors_limit(self):
        with patch("topics.flow.list_routes", return_value=self.routes), \
             patch("topics.flow.route_spec", return_value={
                 "request": {"query": [{"name": "active"}], "body": None},
             }) as route_spec:
            result = topics.api_table("demo", self.project, limit=1, with_params=True)
        self.assertEqual(len(result["items"]), 1)
        self.assertEqual(result["items"][0]["params"]["query"][0]["name"], "active")
        route_spec.assert_called_once()

    def test_path_group_skips_gateway_and_version_prefixes(self):
        self.assertEqual(topics._path_group("/rest/openapi/v2/orders"), "orders")
        self.assertEqual(topics._path_group("/api/v3"), "root")

    def test_architecture_aggregates_technical_modules_instead_of_paths(self):
        con = sqlite3.connect(self.db_path)
        try:
            con.executemany(
                "INSERT INTO nodes VALUES(?,?,?,?,?,?)",
                [
                    ("embed-1", "class", "EmbeddingService", "EmbeddingService",
                     "app/modules/knowledge/embedding.py", 1),
                    ("rag-1", "class", "RagRetriever", "RagRetriever",
                     "app/modules/knowledge/retriever.py", 1),
                    ("vector-1", "class", "VectorStore", "VectorStore",
                     "app/modules/knowledge/vector_store.py", 1),
                    ("agent-1", "class", "AgentExecutor", "AgentExecutor",
                     "app/modules/agent/executor.py", 1),
                    ("prompt-1", "class", "PromptBuilder", "PromptBuilder",
                     "app/modules/prompt/builder.py", 1),
                    ("nurse-1", "class", "NursingStationService", "NursingStationService",
                     "app/modules/nursing_station/service.py", 1),
                    ("api-1", "function", "list_patients", "list_patients",
                     "app/api/routes.py", 1),
                    ("service-2", "class", "PatientService", "PatientService",
                     "app/services/patient_service.py", 1),
                    ("dao-2", "class", "PatientRepository", "PatientRepository",
                     "app/dao/patient_repo.py", 1),
                    ("model-2", "class", "Patient", "Patient",
                     "app/models/patient.py", 1),
                    ("test-1", "function", "test_rag_retrieval", "test_rag_retrieval",
                     "tests/test_rag.py", 1),
                    ("page-1", "function", "Home", "Home",
                     "frontend/src/pages/Home.tsx", 1),
                ],
            )
            con.executemany("INSERT INTO edges(source,target,kind) VALUES(?,?,?)", [
                ("rag-1", "embed-1", "calls"),
                ("service-2", "dao-2", "calls"),
            ])
            con.commit()
        finally:
            con.close()
        with patch("topics.inventory.external_systems", return_value=[]):
            result = topics.architecture({
                "db": str(self.db_path), "root": str(self.db_path.parent),
            })
        components = {item["name"]: item for item in result["components"]}
        for name in ("Embedding 向量化", "RAG 检索", "向量存储", "Agent 编排",
                     "Prompt 管理", "API 接口层", "业务服务", "数据访问",
                     "数据模型", "测试", "前端页面", "nursing_station"):
            self.assertIn(name, components)
        self.assertNotIn("app/modules/knowledge", components)
        self.assertEqual(components["RAG 检索"]["kind"], "DOMAIN")
        self.assertEqual(components["Embedding 向量化"]["container"], "application")
        self.assertEqual(components["前端页面"]["tier"], "frontend")
        self.assertEqual(components["API 接口层"]["tier"], "backend")
        self.assertEqual(components["业务服务"]["tier"], "backend")
        self.assertEqual(components["测试"]["tier"], "shared")
        self.assertEqual(components["nursing_station"]["tier"], "backend")
        flows = {(item["from"], item["to"]): item["weight"] for item in result["flows"]}
        self.assertEqual(flows[("RAG 检索", "Embedding 向量化")], 1)
        self.assertEqual(flows[("业务服务", "数据访问")], 1)

    def test_git_archaeology_and_file_history_report_local_git_facts(self):
        root = Path(self.temp.name) / "git-project"
        root.mkdir()
        subprocess.run(["git", "init", "-b", "main", str(root)], check=True,
                       capture_output=True, text=True)
        source = root / "src" / "app.py"
        source.parent.mkdir()
        for index, content in enumerate(("value = 1\n", "value = 2\n")):
            source.write_text(content, encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", "src/app.py"],
                           check=True, capture_output=True, text=True)
            subprocess.run([
                "git", "-C", str(root), "-c", "user.name=Test Author",
                "-c", "user.email=test@example.com", "commit", "-m", f"change {index}",
            ], check=True, capture_output=True, text=True)
        renamed = source.with_name("main.py")
        source.rename(renamed)
        subprocess.run(["git", "-C", str(root), "add", "-A"],
                       check=True, capture_output=True, text=True)
        subprocess.run([
            "git", "-C", str(root), "-c", "user.name=Test Author",
            "-c", "user.email=test@example.com", "commit", "-m", "rename file",
        ], check=True, capture_output=True, text=True)
        subprocess.run(["git", "-C", str(root), "tag", "v1.0"],
                       check=True, capture_output=True, text=True)

        project = {"root": str(root)}
        archaeology = topics.git_archaeology(project, max_commits=10)
        self.assertTrue(archaeology["is_repo"])
        self.assertEqual(archaeology["total_commits"], 3)
        self.assertEqual(archaeology["branch"], "main")
        self.assertEqual(archaeology["contributors"][0]["name"], "Test Author <test@example.com>")
        self.assertEqual(archaeology["hot_files"][0]["file"], "src/app.py")
        self.assertEqual(archaeology["hot_files"][0]["changes"], 2)
        self.assertEqual(archaeology["tag_count"], 1)
        self.assertEqual(archaeology["tags"][0]["name"], "v1.0")
        self.assertEqual(archaeology["tags"][0]["commits"], 3)
        self.assertIn("v1.0", archaeology["commits"][0]["tags"])

        head = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"],
                              check=True, capture_output=True, text=True).stdout.strip()
        commit = topics.git_commit(project, head)
        self.assertEqual(commit["files"][0]["path"], "src/main.py")
        self.assertEqual(commit["files"][0]["old_path"], "src/app.py")
        self.assertEqual(commit["files"][0]["status"], "renamed")
        diff = topics.git_file_diff(project, head, "src/main.py")
        self.assertEqual(diff["status"], "renamed")
        self.assertEqual(diff["old_path"], "src/app.py")
        self.assertTrue(diff["rows"])

        history = topics.git_file_history(project, "src/main.py", explain=True)
        self.assertEqual(history["total_commits"], 3)
        self.assertEqual(history["stats"], {"authors": 1, "added": 2, "removed": 1})
        self.assertIn("外部服务", history["ai"]["error"])
        self.assertTrue(any("value = 2" in commit["patch_excerpt"]
                            for commit in history["commits"]))
        with self.assertRaisesRegex(ValueError, "项目根目录内"):
            topics.git_file_history(project, "../outside.py")

    def test_git_archaeology_reports_non_repository_without_fake_history(self):
        result = topics.git_archaeology({"root": str(self.temp.name)})
        self.assertFalse(result["is_repo"])
        self.assertEqual(result["recent"], [])

    def test_architecture_groups_layers_and_counts_real_cross_directory_calls(self):
        con = sqlite3.connect(self.db_path)
        try:
            con.execute(
                "INSERT INTO nodes VALUES('service-1','class','UserService',"
                "'UserService','src/service/user.py',30)"
            )
            con.execute(
                "INSERT INTO nodes VALUES('repo-1','class','UserRepo',"
                "'UserRepo','src/repository/user.py',12)"
            )
            con.executemany("INSERT INTO edges(source,target,kind) VALUES(?,?,?)", [
                ("service-1", "repo-1", "calls"),
                ("service-1", "repo-1", "calls"),
                ("service-1", "repo-1", "imports"),
            ])
            con.commit()
        finally:
            con.close()

        with patch("topics.inventory.external_systems", return_value=[
            {"category": "database", "count": 1, "hits": [{"name": "sqlite"}]},
        ]):
            result = topics.architecture({
                "db": str(self.db_path), "root": str(self.db_path.parent),
            })
        layers = {item["name"]: item for item in result["layers"]}
        self.assertIn("src/service", layers)
        self.assertIn("src/repository", layers)
        self.assertEqual(len(result["flows"]), 1)
        self.assertEqual(result["flows"][0]["weight"], 2)
        self.assertEqual(result["datastores"][0]["systems"], ["sqlite"])
        self.assertIn("flowchart LR", result["mermaid"])
        self.assertEqual(result["stats"]["symbols"], 3)

    def test_er_diagram_extracts_fields_table_names_and_relationships(self):
        root = Path(self.temp.name) / "er-project"
        entity_dir = root / "src" / "entities"
        entity_dir.mkdir(parents=True)
        (entity_dir / "BaseEntity.java").write_text(
            "class BaseEntity {\n private Long id;\n}\n", encoding="utf-8"
        )
        (entity_dir / "UserEntity.java").write_text(
            '@Table(name = "app_user")\nclass UserEntity extends BaseEntity {\n'
            " private List<OrderEntity> orders;\n}\n", encoding="utf-8"
        )
        (entity_dir / "OrderEntity.java").write_text(
            "class OrderEntity {\n private UserEntity user;\n}\n", encoding="utf-8"
        )
        con = sqlite3.connect(self.db_path)
        try:
            con.execute("ALTER TABLE nodes ADD COLUMN end_line INTEGER")
            con.execute("ALTER TABLE nodes ADD COLUMN language TEXT")
            con.execute("ALTER TABLE nodes ADD COLUMN signature TEXT")
            con.executemany(
                "INSERT INTO nodes(id,kind,name,qualified_name,file_path,start_line,signature) "
                "VALUES(?,?,?,?,?,?,?)",
                [
                    ("base", "class", "BaseEntity", "BaseEntity",
                     "src/entities/BaseEntity.java", 1, ""),
                    ("user", "class", "UserEntity", "UserEntity",
                     "src/entities/UserEntity.java", 2, ""),
                    ("order", "class", "OrderEntity", "OrderEntity",
                     "src/entities/OrderEntity.java", 1, ""),
                    ("base-id", "field", "id", "", "src/entities/BaseEntity.java", 2,
                     "private Long id;"),
                    ("user-orders", "field", "orders", "", "src/entities/UserEntity.java", 3,
                     "private List<OrderEntity> orders;"),
                    ("order-user", "field", "user", "", "src/entities/OrderEntity.java", 2,
                     "private UserEntity user;"),
                ],
            )
            con.executemany("INSERT INTO edges(source,target,kind) VALUES(?,?,?)", [
                ("base", "base-id", "contains"),
                ("user", "user-orders", "contains"),
                ("order", "order-user", "contains"),
                ("user", "base", "extends"),
            ])
            con.commit()
        finally:
            con.close()

        result = topics.er_diagram({"root": str(root), "db": str(self.db_path)})
        entities = {item["name"]: item for item in result["entities"]}
        self.assertEqual(entities["UserEntity"]["table"], "app_user")
        self.assertTrue(next(field for field in entities["UserEntity"]["fields"]
                             if field["name"] == "id")["inherited"])
        self.assertTrue(any(edge["source_name"] == "UserEntity"
                            and edge["target_name"] == "OrderEntity"
                            and edge["cardinality"] == "one-to-many"
                            for edge in result["relationships"]))
        self.assertIn("erDiagram", result["mermaid"])
        self.assertEqual(result["stats"]["entities"], 3)


if __name__ == "__main__":
    unittest.main()
