import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import flow
import store


class FlowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.project_root = self.root / "project"
        self.project_root.mkdir()
        (self.project_root / "routes.py").write_text(
            'from flask import Blueprint\n'
            'api = Blueprint("api", __name__, url_prefix="/v1")\n'
            '@api.route("/items", methods=["GET", "POST"])\n'
            'def items():\n'
            '    return []\n'
            '@api.get("/users/<user_id>")\n'
            'def user(user_id):\n'
            '    return user_id\n',
            encoding="utf-8",
        )
        self.db_path = self.project_root / "graph.db"
        con = sqlite3.connect(self.db_path)
        try:
            con.execute(
                "CREATE TABLE nodes(id TEXT, kind TEXT, name TEXT, file_path TEXT, "
                "start_line INTEGER, end_line INTEGER, language TEXT, signature TEXT)"
            )
            con.executemany("INSERT INTO nodes VALUES(?,?,?,?,?,?,?,?)", [
                ("items-id", "function", "items", "routes.py", 4, 5, "python", "items()"),
                ("user-id", "function", "user", "routes.py", 7, 8, "python", "user(user_id)"),
            ])
            con.execute("CREATE TABLE edges(id INTEGER PRIMARY KEY, source TEXT, target TEXT, kind TEXT, metadata TEXT)")
            con.commit()
        finally:
            con.close()
        self.project = {"id": "test", "root": str(self.project_root), "db": str(self.db_path)}
        self.sidecar_dir = self.root / "sidecar"
        self.sidecar_dir.mkdir()
        self.data_dir_patch = patch.object(store, "DATA_DIR", self.sidecar_dir)
        self.registry_patch = patch.object(store, "REGISTRY_PATH", self.sidecar_dir / "projects.json")
        self.data_dir_patch.start()
        self.registry_patch.start()

    def tearDown(self):
        self.registry_patch.stop()
        self.data_dir_patch.stop()
        self.temp.cleanup()

    def test_recognize_routes_reads_blueprint_prefix_and_methods(self):
        routes = flow.recognize_routes(self.project["root"], self.project["db"])
        by_method_path = {(route["method"], route["path"]): route for route in routes}
        self.assertEqual(by_method_path[("GET", "/v1/items")]["handler_node_id"], "items-id")
        self.assertEqual(by_method_path[("POST", "/v1/items")]["handler_node_id"], "items-id")
        self.assertEqual(by_method_path[("GET", "/v1/users/<user_id>")]["handler_node_id"], "user-id")

    def test_recognize_routes_supports_fastapi_django_and_add_url_rule(self):
        (self.project_root / "fast.py").write_text(
            'from fastapi import APIRouter\n'
            'router = APIRouter(prefix="/api")\n'
            'app.include_router(router, prefix="/v2")\n'
            '@router.post("/items")\n'
            'def create_item():\n'
            '    return {}\n',
            encoding="utf-8",
        )
        (self.project_root / "django_urls.py").write_text(
            'from django.urls import path\n'
            'urlpatterns = [path("health/", health)]\n',
            encoding="utf-8",
        )
        con = sqlite3.connect(self.db_path)
        try:
            con.executemany("INSERT INTO nodes VALUES(?,?,?,?,?,?,?,?)", [
                ("fast-item", "function", "create_item", "fast.py", 5, 6, "python", "create_item()"),
                ("health", "function", "health", "django_urls.py", 3, 4, "python", "health()"),
                ("legacy", "function", "legacy", "routes.py", 10, 11, "python", "legacy()"),
            ])
            con.commit()
        finally:
            con.close()
        with (self.project_root / "routes.py").open("a", encoding="utf-8") as source:
            source.write('\napp.add_url_rule("/legacy", view_func=legacy, methods=["POST"])\n')
        routes = flow.recognize_routes(self.project["root"], self.project["db"])
        by_method_path = {(route["method"], route["path"]): route for route in routes}
        self.assertEqual(by_method_path[("POST", "/v2/api/items")]["handler_node_id"], "fast-item")
        self.assertEqual(by_method_path[("GET", "/health/")]["handler_node_id"], "health")
        self.assertEqual(by_method_path[("POST", "/legacy")]["handler_node_id"], "legacy")

    def test_rebuild_persists_routes_to_sidecar(self):
        result = flow.rebuild_routes("test", self.project)
        self.assertEqual(result["count"], 3)
        persisted = flow.list_routes("test")
        self.assertEqual(len(persisted), 3)
        self.assertEqual({route["handler_node_id"] for route in persisted}, {"items-id", "user-id"})

    def test_project_mindmap_is_structure_tree_with_symbol_relations(self):
        con = sqlite3.connect(self.db_path)
        try:
            con.execute("INSERT INTO edges(source,target,kind) VALUES('items-id','user-id','calls')")
            con.commit()
        finally:
            con.close()
        result = flow.build_project_mindmap(self.project, max_nodes=50, module_depth=3)
        self.assertTrue(result["nodes"])
        self.assertEqual(result["stats"]["routes"], 0)
        edge_kinds = {edge["kind"] for edge in result["edges"]}
        self.assertIn("contains", edge_kinds)
        self.assertIn("calls", edge_kinds)
        self.assertNotIn("route_of", edge_kinds)
        kinds = {node["kind"] for node in result["nodes"]}
        self.assertIn("project", kinds)
        self.assertIn("module", kinds)
        self.assertIn("file", kinds)
        self.assertIn("function", kinds)
        self.assertFalse(any(node["kind"] == "route" for node in result["nodes"]))

    def test_project_flow_groups_routes_under_modules_and_handlers(self):
        flow.rebuild_routes("test", self.project)
        result = flow.build_project_flow(self.project, route_depth=0, include_callees=False)
        nodes = {node["id"]: node for node in result["nodes"]}
        self.assertIn("project:test", nodes)
        self.assertIn("module:test:(root)", nodes)
        self.assertGreaterEqual(result["stats"]["routes"], 3)
        self.assertTrue(any(edge["kind"] == "route_of" for edge in result["edges"]))
        self.assertTrue(any(edge["kind"] == "contains" for edge in result["edges"]))
        self.assertFalse(result["truncated"])

    def test_route_for_node_finds_nearest_handler_ancestor(self):
        flow.rebuild_routes("test", self.project)
        con = sqlite3.connect(self.db_path)
        try:
            con.execute("INSERT INTO nodes VALUES(?,?,?,?,?,?,?,?)",
                        ("helper-id", "function", "helper", "routes.py", 9, 9, "python", "helper()"))
            con.execute("INSERT INTO edges(source,target,kind) VALUES(?,?,?)",
                        ("user-id", "helper-id", "calls"))
            con.commit()
        finally:
            con.close()
        result = flow.route_for_node("test", self.project, "helper-id")
        self.assertEqual(result["route"]["path"], "/v1/users/<user_id>")
        self.assertEqual(result["distance"], 1)

    def test_build_flow_includes_callers_and_filters_weak_generic_edges(self):
        con = sqlite3.connect(self.db_path)
        try:
            con.executemany("INSERT INTO nodes VALUES(?,?,?,?,?,?,?,?)", [
                ("caller-id", "function", "caller", "routes.py", 10, 10, "python", "caller()"),
                ("worker-id", "function", "worker", "routes.py", 11, 11, "python", "worker()"),
                ("get-id", "method", "get", "routes.py", 12, 12, "python", "get()"),
            ])
            con.executemany(
                "INSERT INTO edges(source,target,kind,metadata) VALUES(?,?,?,?)",
                [
                    ("caller-id", "items-id", "calls", '{"confidence":0.99}'),
                    ("items-id", "worker-id", "calls", '{"confidence":0.99}'),
                    ("items-id", "get-id", "calls", '{"confidence":0.3}'),
                    ("items-id", "orphan-id", "calls", '{"confidence":0.99}'),
                ],
            )
            con.commit()
        finally:
            con.close()
        flow.rebuild_routes("test", self.project)
        result = flow.build_flow(
            self.project, node_id="items-id", route_id="route:GET:/v1/items", depth=1
        )
        by_id = {node["id"]: node for node in result["nodes"]}
        self.assertIn("caller-id", by_id)
        self.assertIn("worker-id", by_id)
        self.assertNotIn("get-id", by_id)
        self.assertNotIn("orphan-id", by_id)
        self.assertTrue(all(edge["source"] in by_id and edge["target"] in by_id for edge in result["edges"]))
        self.assertEqual(by_id["caller-id"]["side"], "caller")
        self.assertEqual(by_id["worker-id"]["side"], "callee")

    def test_java_signature_and_type_parsing_handles_nested_generics(self):
        returned, args = flow._split_method_signature(
            "public CommonResult<List<UserDto>> getUsers("
            '@RequestParam(value="page", required=false) int page, Map<String, List<Long>> ids)'
        )
        self.assertEqual(returned, "CommonResult<List<UserDto>>")
        self.assertEqual(len(flow._split_top_level(args)), 2)
        self.assertEqual(flow._raw_type_kind("List<Map<String,UserDto>>"), ("array", "Map<String,UserDto>"))
        self.assertEqual(flow._raw_type_kind("Map<String,Long>"), ("object", "Long"))
        self.assertEqual(flow._raw_type_kind("boolean"), ("boolean", ""))

    def test_java_dto_request_and_response_expands_fields_and_defaults(self):
        db_path = self.project_root / "java.db"
        con = sqlite3.connect(db_path)
        try:
            con.execute(
                "CREATE TABLE nodes(id TEXT,kind TEXT,name TEXT,file_path TEXT,start_line INTEGER,"
                "end_line INTEGER,language TEXT,signature TEXT,return_type TEXT,docstring TEXT)"
            )
            con.execute("CREATE TABLE edges(id INTEGER PRIMARY KEY,source TEXT,target TEXT,kind TEXT,metadata TEXT)")
            con.executemany("INSERT INTO nodes VALUES(?,?,?,?,?,?,?,?,?,?)", [
                ("dto", "class", "UserDto", "src/UserDto.java", 1, 8, "java", "class UserDto", "", ""),
                ("f-id", "field", "id", "src/UserDto.java", 2, 2, "java", "@NotNull private Long id", "", ""),
                ("f-name", "field", "name", "src/UserDto.java", 3, 3, "java", "private String name", "", ""),
                ("controller", "method", "getUser", "src/UserController.java", 2, 5, "java",
                 'public CommonResult<UserDto> getUser(@PathVariable("id") Long userId, '
                 '@RequestParam(value="page", required=false, defaultValue="2") int page, '
                 '@RequestBody UserDto body)', "CommonResult<UserDto>", "Get user"),
            ])
            con.executemany("INSERT INTO edges(source,target,kind) VALUES(?,?,?)", [
                ("dto", "f-id", "contains"), ("dto", "f-name", "contains"),
            ])
            con.commit()
        finally:
            con.close()

        java_project = {"id": "java", "root": str(self.project_root), "db": str(db_path)}
        (self.project_root / "src").mkdir(exist_ok=True)
        (self.project_root / "src" / "UserController.java").write_text(
            "class UserController {\n"
            "  public CommonResult<UserDto> getUser() {\n"
            "    if (userId == null) throw new IllegalArgumentException();\n"
            "    return result;\n"
            "  }\n"
            "}\n",
            encoding="utf-8",
        )
        route = {
            "id": "route:GET:/users/{id}", "method": "GET", "path": "/users/{id}",
            "handler_name": "getUser", "handler_node_id": "controller",
            "file_path": "src/UserController.java", "line": 2,
        }
        spec = flow.route_spec("java", java_project, route)
        self.assertEqual(spec["source"], "static-java")
        self.assertEqual(spec["request"]["path_params"][0]["api_name"], "id")
        self.assertFalse(spec["request"]["query"][0]["required"])
        self.assertEqual(spec["request"]["query"][0]["default"], "2")
        self.assertEqual({field["name"] for field in spec["request"]["body"]["fields"]}, {"id", "name"})
        self.assertTrue(next(field for field in spec["request"]["body"]["fields"] if field["name"] == "id")["required"])
        self.assertEqual(spec["response"]["wrapper"], "CommonResult")
        self.assertEqual({field["name"] for field in spec["response"]["fields"]}, {"id", "name"})
        self.assertTrue(spec["validations"])
        self.assertIn("curl", spec["samples"][0])
        con = sqlite3.connect(db_path)
        con.row_factory = sqlite3.Row
        try:
            array_request = flow._java_request(
                con, "void save(@RequestBody List<UserDto> users)", "POST", "/users"
            )
            array_response = flow._java_response(con, "List<UserDto>", "src/UserDto.java")
        finally:
            con.close()
        self.assertEqual(
            {field["name"] for field in array_request["body"]["fields"][0]["items"]["fields"]},
            {"id", "name"},
        )
        self.assertEqual(
            {field["name"] for field in array_response["fields"][0]["fields"]},
            {"id", "name"},
        )

    def test_java_request_parses_headers_cookies_path_and_multipart_parts(self):
        con = sqlite3.connect(self.db_path)
        con.row_factory = sqlite3.Row
        try:
            request = flow._java_request(
                con,
                "void upload(@RequestPart(\"file\") MultipartFile file, "
                "@RequestHeader(\"X-Token\") String token, "
                "@CookieValue(\"sid\") String session, "
                "@PathVariable(\"id\") Long userId)",
                "POST", "/users/{id}",
            )
        finally:
            con.close()
        self.assertEqual(request["content_type"], "multipart/form-data")
        self.assertEqual(request["form"][0]["kind"], "file")
        self.assertEqual(request["form"][0]["example"], "<file>")
        self.assertEqual(
            {(item["api_name"], item["in"]) for item in request["headers"]},
            {("X-Token", "header"), ("sid", "cookie")},
        )
        self.assertEqual(request["path_params"][0]["api_name"], "id")
        sample = flow._build_samples({
            "method": "POST", "path": "/users/{id}", "request": request,
        })[0]
        self.assertIn("-F 'file=@file'", sample["curl"])
        self.assertNotIn("-d ", sample["curl"])
        self.assertNotIn("Content-Type: multipart/form-data", sample["curl"])

    def test_java_record_nodes_are_expandable_dtos(self):
        con = sqlite3.connect(self.db_path)
        try:
            con.execute(
                "INSERT INTO nodes VALUES(?,?,?,?,?,?,?,?)",
                ("record-user", "record", "UserRecord", "src/UserRecord.java",
                 1, 4, "java", "record UserRecord"),
            )
            con.execute(
                "INSERT INTO nodes VALUES(?,?,?,?,?,?,?,?)",
                ("record-field", "field", "email", "src/UserRecord.java",
                 2, 2, "java", "private String email"),
            )
            con.execute(
                "INSERT INTO edges(source,target,kind) VALUES(?,?,?)",
                ("record-user", "record-field", "contains"),
            )
            con.commit()
        finally:
            con.close()
        con = sqlite3.connect(self.db_path)
        con.row_factory = sqlite3.Row
        try:
            fields = flow._dto_params(con, "UserRecord", "body", "src/UserController.java")
        finally:
            con.close()
        self.assertEqual(fields[0]["name"], "email")
        self.assertEqual(fields[0]["type"], "String")

    def test_python_route_spec_extracts_query_form_and_body(self):
        source = (
            "def search():\n"
            "    page = request.args.get('page', 1)\n"
            "    name = request.form.get('name')\n"
            "    if not name:\n"
            "        raise ValueError('name required')\n"
            "    payload = request.get_json()\n"
            "    return jsonify({'page': page})\n"
        )
        node = {"id": "search", "name": "search", "file_path": "routes.py",
                "start_line": 1, "end_line": 7, "signature": "search()",
                "docstring": "Search items"}
        spec = flow._python_route_spec("test", self.project, {
            "method": "POST", "path": "/items/<item_id>", "handler_name": "search",
            "file_path": "routes.py", "line": 1,
        }, node, source)
        self.assertEqual(spec["request"]["query"][0]["default"], 1)
        self.assertTrue(spec["request"]["form"][0]["required"])
        self.assertIsNotNone(spec["request"]["body"])
        self.assertEqual(spec["request"]["path_params"][0]["example"], "1")
        self.assertTrue(spec["validations"])
        self.assertEqual(spec["response"]["success"]["example"], {"page": "example"})
        self.assertEqual(spec["response_fields"][0]["name"], "page")

    def test_route_spec_surfaces_unsupported_language_and_unknown_response(self):
        source = self.project_root / "index.ts"
        source.write_text("export function getStatus(): string { return 'ok'; }\n", encoding="utf-8")
        con = sqlite3.connect(self.db_path)
        try:
            con.execute(
                "INSERT INTO nodes VALUES(?,?,?,?,?,?,?,?)",
                ("ts-status", "function", "getStatus", "index.ts", 1, 1, "typescript", "getStatus(): string"),
            )
            con.commit()
        finally:
            con.close()
        spec = flow.route_spec("test", self.project, {
            "id": "route:GET:/status", "method": "GET", "path": "/status",
            "handler_name": "getStatus", "handler_node_id": "ts-status",
            "file_path": "index.ts", "line": 1,
        })
        self.assertEqual(spec["source"], "static-unsupported")
        self.assertTrue(spec["warnings"])
        python_spec = flow._python_route_spec(
            "test", self.project, {"method": "GET", "path": "/"},
            {"name": "ping", "file_path": "ping.py", "start_line": 1},
            "def ping():\n    pass",
        )
        self.assertEqual(python_spec["response"]["type"], "unknown")
        self.assertTrue(python_spec["warnings"])


if __name__ == "__main__":
    unittest.main()
