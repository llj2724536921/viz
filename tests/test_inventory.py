import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

import inventory


class InventoryTests(unittest.TestCase):
    def test_noise_detection_and_sql_column_guard(self):
        self.assertTrue(inventory.is_noise_path(r"src\node_modules\vendor.js"))
        self.assertFalse(inventory.is_noise_path("src/business.py"))
        self.assertTrue(inventory.is_noise_symbol("x"))
        self.assertFalse(inventory.is_noise_symbol("calculate_total"))
        self.assertEqual(inventory.noise_sql().count("?"), len(inventory.noise_sql_args()))
        self.assertEqual(inventory.generated_sql().count("?"), len(inventory.generated_sql_args()))
        with self.assertRaises(ValueError):
            inventory.noise_sql("file_path); DROP TABLE nodes;--")

    def test_import_classification(self):
        self.assertEqual(inventory.classify_import("os"), "stdlib")
        self.assertEqual(inventory.classify_import(".models"), "relative")
        self.assertEqual(inventory.classify_import("myapp.service", project_names={"myapp"}), "internal")
        self.assertEqual(inventory.classify_import("requests"), "third_party")
        self.assertEqual(inventory.classify_import("header.h"), "other")

    def test_manifest_parsers(self):
        requirements = inventory._parse_requirements("Flask>=3.0\n# ignored\n-e .\n")
        self.assertEqual(requirements[0]["name"], "flask")
        self.assertEqual(requirements[0]["version"], "3.0")
        package = inventory._parse_package_json(json.dumps({
            "dependencies": {"react": "^18.0.0"},
            "devDependencies": {"jest": "^29.0.0"},
        }))
        self.assertEqual({item["name"] for item in package}, {"react", "jest"})

    def test_manifests_scans_supported_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "requirements.txt").write_text("requests==2.31.0\n", encoding="utf-8")
            result = inventory.manifests(root)
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["items"][0]["name"], "requests")

    def test_test_file_requires_real_test_symbol(self):
        self.assertEqual(inventory.is_test_file("tests/helpers.py", ["helper"], ["function"])[0], False)
        self.assertEqual(inventory.is_test_file("tests/test_api.py", ["test_get"], ["function"])[0], True)
        self.assertEqual(inventory.is_test_file("conftest.py", ["test_fixture"], ["function"])[0], False)

    def test_directory_tree_aggregates_files_and_kinds(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "graph.db"
            with closing(sqlite3.connect(db)) as con:
                con.execute("CREATE TABLE nodes(file_path TEXT, kind TEXT)")
                con.executemany("INSERT INTO nodes VALUES(?,?)", [
                    ("src/api/routes.py", "route"),
                    ("src/api/routes.py", "function"),
                    ("src/models/user.py", "class"),
                    ("node_modules/vendor.js", "function"),
                ])
                con.commit()
            result = inventory.dir_tree(db)
        api = next(item for item in result["items"] if item["path"] == "src/api")
        self.assertEqual(api["files"], 1)
        self.assertEqual(api["symbols"], 2)
        self.assertEqual(api["role"], "接口")
        self.assertEqual(api["file_types"], [{"ext": ".py", "files": 1}])
        self.assertFalse(any("node_modules" in item["path"] for item in result["items"]))
        self.assertFalse(any(item["path"].endswith(".py") for item in result["items"]))

    def test_test_map_propagates_each_test_through_two_hops(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "graph.db"
            with closing(sqlite3.connect(db)) as con:
                con.execute("CREATE TABLE nodes(id TEXT, kind TEXT, name TEXT, file_path TEXT)")
                con.execute("CREATE TABLE edges(id INTEGER PRIMARY KEY, source TEXT, target TEXT, kind TEXT)")
                con.executemany("INSERT INTO nodes VALUES(?,?,?,?)", [
                    ("test", "function", "test_api", "tests/test_api.py"),
                    ("service", "function", "service", "src/service.py"),
                    ("repo", "function", "load_record", "src/repository.py"),
                    ("other", "function", "uncovered", "src/other.py"),
                    ("caller", "function", "caller", "src/caller.py"),
                ])
                con.executemany("INSERT INTO edges(source,target,kind) VALUES(?,?,?)", [
                    ("test", "service", "calls"),
                    ("service", "repo", "calls"),
                    ("test", "other", "references"),
                    ("caller", "other", "calls"),
                ])
                con.commit()
            result = inventory.test_map(db, max_depth=2)
        self.assertIn("service", result["covered"])
        self.assertIn("repo", result["covered"])
        self.assertEqual(result["covered"]["repo"]["test"], 2)
        self.assertTrue(any(item["id"] == "other" for item in result["uncovered"]))

    def test_external_system_scan_skips_generated_dependency_folders(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "settings.py").write_text("REDIS_URL = 'redis://localhost'\n", encoding="utf-8")
            (root / "node_modules").mkdir()
            (root / "node_modules" / "vendor.js").write_text("kafka", encoding="utf-8")
            result = inventory.external_systems(root)
        self.assertEqual(result[0]["category"], "cache")
        self.assertEqual(result[0]["hits"][0]["name"], "redis")

    def test_hotspots_filters_generic_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "graph.db"
            with closing(sqlite3.connect(db)) as con:
                con.execute("CREATE TABLE nodes(id TEXT, kind TEXT, name TEXT, qualified_name TEXT, file_path TEXT, start_line INTEGER)")
                con.execute("CREATE TABLE edges(id INTEGER PRIMARY KEY, source TEXT, target TEXT, kind TEXT)")
                con.executemany("INSERT INTO nodes VALUES(?,?,?,?,?,?)", [
                    ("a", "function", "specific", "specific", "src/a.py", 1),
                    ("b", "function", "get", "get", "src/b.py", 2),
                    ("c", "function", "caller1", "caller1", "src/c.py", 3),
                    ("d", "function", "caller2", "caller2", "src/d.py", 4),
                ])
                con.executemany("INSERT INTO edges(source,target,kind) VALUES(?,?,?)", [
                    ("c", "a", "calls"), ("d", "a", "calls"), ("c", "b", "calls"),
                ])
                con.commit()
            result = inventory.hotspots(db)
        self.assertEqual([item["name"] for item in result], ["specific"])
        self.assertEqual(result[0]["callers"], 2)


if __name__ == "__main__":
    unittest.main()
