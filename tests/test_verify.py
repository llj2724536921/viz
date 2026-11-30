import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import verify


class VerifyTests(unittest.TestCase):
    def test_discovers_only_real_tests_and_excludes_tool_config(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "tests").mkdir()
            (root / "tests" / "test_real.py").write_text(
                "import unittest\nclass TestX(unittest.TestCase):\n"
                "    def test_ok(self): self.assertEqual(1, 1)\n",
                encoding="utf-8",
            )
            (root / "tests" / "test_empty.py").write_text(
                "def test_not_real():\n    return True\n", encoding="utf-8"
            )
            (root / "tests" / "conftest.py").write_text(
                "def test_fake(): assert True\n", encoding="utf-8"
            )
            (root / "node_modules" / "tests").mkdir(parents=True)
            (root / "node_modules" / "tests" / "test_dep.py").write_text(
                "def test_dep(): assert True\n", encoding="utf-8"
            )
            self.assertEqual(verify.discover_tests({"root": str(root)}), ["tests/test_real.py"])

    def test_static_verification_persists_without_running_tests(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            sidecar = root / "sidecar"
            tests = root / "tests"
            tests.mkdir()
            (tests / "test_app.py").write_text(
                "def test_app():\n    assert True\n", encoding="utf-8"
            )
            project = {"root": str(root)}
            with patch("store.DATA_DIR", sidecar), \
                 patch("verify.changeledger.list_changes", return_value={
                     "items": [{"file_path": "app.py"}],
                 }), \
                 patch("verify.changeledger.stats", return_value={"sets": [{"id": "set-1"}]}), \
                 patch("verify.affected_files", return_value={
                     "tests": [], "traversed": 1, "note": "CLI unavailable",
                 }):
                result = verify.verify("p", project, scope_id="set-1", run=False)
                self.assertEqual(result["status"], "not_run")
                self.assertFalse(result["ran"])
                self.assertEqual(result["affected_tests"], ["tests/test_app.py"])
                self.assertIn("CLI unavailable", result["note"])
                loaded = verify.last_run("p", "change", "set-1")
                self.assertEqual(loaded["files"], ["app.py"])
                self.assertFalse(loaded["ran"])

    def test_symbol_coverage_uses_test_callers(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "tests").mkdir()
            (root / "tests" / "test_app.py").write_text(
                "def test_logic():\n    assert True\n", encoding="utf-8"
            )
            db = root / "graph.db"
            import sqlite3
            con = sqlite3.connect(db)
            try:
                con.execute("CREATE TABLE nodes(id TEXT,name TEXT,file_path TEXT)")
                con.execute(
                    "CREATE TABLE edges(id INTEGER PRIMARY KEY,source TEXT,target TEXT,kind TEXT)"
                )
                con.executemany("INSERT INTO nodes VALUES(?,?,?)", [
                    ("logic", "logic", "app.py"),
                    ("test", "test_logic", "tests/test_app.py"),
                ])
                con.execute("INSERT INTO edges VALUES(1,'test','logic','calls')")
                con.commit()
            finally:
                con.close()
            project = {"root": str(root), "db": str(db)}
            result = verify.symbol_coverage(project, [
                {"node_id": "logic", "file_path": "app.py"},
                {"node_id": "other", "file_path": "app.py"},
            ])
        self.assertTrue(result["logic"]["covered"])
        self.assertEqual(result["logic"]["tests"], ["tests/test_app.py"])
        self.assertFalse(result["other"]["covered"])

    def test_test_runner_rejects_escape_path(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with self.assertRaisesRegex(ValueError, "越出项目根目录"):
                verify._runner({"root": str(root)}, ["..\\outside.py"])

    def test_parse_counts_uses_runner_summary_not_arbitrary_numbers(self):
        self.assertEqual(
            verify._parse_counts("random 2.12 and line:224; 122 warnings\n3 passed, 1 failed, 2 skipped"),
            {"passed": 3, "failed": 1, "errors": 0, "skipped": 2},
        )


if __name__ == "__main__":
    unittest.main()
