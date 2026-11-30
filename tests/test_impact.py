import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import impact


class ImpactTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db = self.root / "graph.db"
        con = sqlite3.connect(self.db)
        try:
            con.execute(
                "CREATE TABLE nodes(id TEXT,kind TEXT,name TEXT,qualified_name TEXT,"
                "file_path TEXT,start_line INTEGER,end_line INTEGER,language TEXT)"
            )
            con.execute(
                "CREATE TABLE edges(id INTEGER,source TEXT,target TEXT,kind TEXT,metadata TEXT)"
            )
            con.executemany("INSERT INTO nodes VALUES(?,?,?,?,?,?,?,?)", [
                ("seed", "function", "calculate", "service.calculate", "src/service.py", 10, 20, "python"),
                ("direct", "function", "handle_request", "api.handle_request", "src/api/routes.py", 1, 8, "python"),
                ("indirect", "function", "dispatch", "app.dispatch", "src/app.py", 1, 6, "python"),
                ("hub", "function", "logger", "logging.logger", "src/logging/core.py", 1, 4, "python"),
                ("callee", "method", "persist_result", "repo.persist_result", "src/repository/data.py", 1, 5, "python"),
                ("entity", "class", "UserEntity", "models.UserEntity", "src/models/entity.py", 1, 12, "python"),
                ("writer", "function", "update_user", "repo.update_user", "src/repository/users.py", 1, 8, "python"),
                ("writer-2", "method", "save_user", "repo.save_user", "src/repository/users.py", 10, 18, "python"),
                ("noise", "function", "generated", "vendor.generated", "vendor/generated.py", 1, 3, "python"),
            ])
            con.executemany("INSERT INTO edges VALUES(?,?,?,?,?)", [
                (1, "direct", "seed", "calls", json.dumps({"confidence": 0.99})),
                (2, "indirect", "direct", "calls", json.dumps({"confidence": 0.99})),
                (3, "hub", "seed", "calls", json.dumps({"confidence": 0.99})),
                (4, "seed", "callee", "calls", json.dumps({"confidence": 0.99})),
                (5, "writer", "entity", "references", None),
                (6, "writer-2", "entity", "references", None),
            ])
            con.commit()
        finally:
            con.close()
        self.project = {"id": "p", "root": str(self.root), "db": str(self.db)}

    def tearDown(self):
        self.temp.cleanup()

    def test_confidence_filter_only_drops_weak_generic_calls(self):
        self.assertTrue(impact._conf_ok("calculate", None))
        self.assertFalse(impact._conf_ok("get", None))
        self.assertFalse(impact._conf_ok("get", {"confidence": 0.84}))
        self.assertTrue(impact._conf_ok("get", {"confidence": 0.85}))

    def test_impact_collects_upstream_layers_routes_callees_and_files(self):
        route = {"id": "route:GET:/", "method": "GET", "path": "/",
                 "handler_node_id": "direct", "file_path": "src/api/routes.py"}
        with patch("impact.flow.list_routes", return_value=[route]):
            result = impact.impact(str(self.db), "p", self.project, ["seed"], depth=3)
        self.assertEqual([node["id"] for node in result["seeds"]], ["seed"])
        self.assertEqual([node["id"] for node in result["direct"]], ["direct"])
        self.assertEqual([node["id"] for node in result["indirect"]], ["indirect"])
        self.assertEqual([node["id"] for node in result["hub"]], ["hub"])
        self.assertEqual(result["routes"], [route])
        self.assertEqual([node["id"] for node in result["callees"]], ["callee"])
        self.assertEqual(result["risk"]["level"], "medium")
        self.assertIn({"path": "src/api/routes.py", "role": "route", "module_role": "接口"},
                      result["files"])

    def test_noise_and_missing_seed_ids_are_reported(self):
        result = impact.impact(str(self.db), "p", self.project, ["noise", "missing"])
        self.assertEqual(result["seeds"], [])
        self.assertEqual(
            [item["reason"] for item in result["rejected"]],
            ["噪声或生成目录", "节点不存在"],
        )

    def test_same_entity_writer_lookup_is_bounded_and_classified(self):
        con = sqlite3.connect(self.db)
        con.row_factory = sqlite3.Row
        try:
            writers = impact._same_table_writers(con, ["entity"])
        finally:
            con.close()
        self.assertEqual([node["id"] for node in writers], ["writer", "writer-2"])
        self.assertEqual(writers[0]["entity_name"], "UserEntity")

    def test_same_entity_lookup_from_seed_symbol_finds_other_writers(self):
        con = sqlite3.connect(self.db)
        con.row_factory = sqlite3.Row
        try:
            writers = impact._same_table_writers(con, ["writer"])
        finally:
            con.close()
        self.assertEqual([node["id"] for node in writers], ["writer-2"])


if __name__ == "__main__":
    unittest.main()
