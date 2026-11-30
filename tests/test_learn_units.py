import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import learn_units


class RetellAttemptsTableTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data_patch = patch("store.DATA_DIR", Path(self.temp.name))
        self.data_patch.start()
        con = sqlite3.connect(learn_units.store.sidecar_path("view-test"))
        try:
            learn_units._ensure_tables(con)
            con.commit()
        finally:
            con.close()

    def tearDown(self):
        self.data_patch.stop()
        self.temp.cleanup()

    def test_retell_attempts_is_physical_table(self):
        con = sqlite3.connect(learn_units.store.sidecar_path("view-test"))
        try:
            tables = {row[0] for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )}
            views = {row[0] for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type='view'"
            )}
        finally:
            con.close()
        self.assertIn("retell_attempts", tables)
        self.assertNotIn("learn_retell", tables)
        self.assertNotIn("retell_attempts", views)

    def test_text_retell_columns_are_migrated_to_counts(self):
        con = sqlite3.connect(learn_units.store.sidecar_path("type-test"))
        try:
            con.execute(
                "CREATE TABLE retell_attempts(id INTEGER PRIMARY KEY AUTOINCREMENT,"
                "project_id TEXT,unit_id TEXT,text_hash TEXT,text_len INTEGER,score REAL,"
                "passed INTEGER,covered TEXT,missed TEXT,at INTEGER)"
            )
            con.execute(
                "INSERT INTO retell_attempts(project_id,unit_id,text_hash,text_len,score,"
                "passed,covered,missed,at) VALUES('type-test','u1','h',10,80.0,1,"
                "'[\"a\",\"b\"]','[\"c\"]',5)"
            )
            con.commit()
        finally:
            con.close()
        con = sqlite3.connect(learn_units.store.sidecar_path("type-test"))
        try:
            learn_units._ensure_tables(con)
            con.commit()
        finally:
            con.close()
        con = sqlite3.connect(learn_units.store.sidecar_path("type-test"))
        try:
            row = con.execute(
                "SELECT covered,missed FROM retell_attempts"
            ).fetchone()
            types = {item[1]: (item[2] or '').upper() for item in
                     con.execute("PRAGMA table_info(retell_attempts)")}
        finally:
            con.close()
        self.assertEqual(row, (2, 1))
        self.assertEqual(types["covered"], "INTEGER")
        self.assertEqual(types["missed"], "INTEGER")

    def test_old_learn_retell_table_is_migrated_with_rows(self):
        con = sqlite3.connect(learn_units.store.sidecar_path("migrate-test"))
        try:
            con.execute(
                "CREATE TABLE learn_retell(id INTEGER PRIMARY KEY AUTOINCREMENT,"
                "project_id TEXT,unit_id TEXT,text_hash TEXT,text_len INTEGER,score REAL,"
                "passed INTEGER,covered TEXT,missed TEXT,at INTEGER)"
            )
            con.execute(
                "INSERT INTO learn_retell(project_id,unit_id,text_hash,text_len,score,"
                "passed,covered,missed,at) VALUES('migrate-test','u1','h',10,80.0,1,'[]','[]',5)"
            )
            con.commit()
        finally:
            con.close()
        con = sqlite3.connect(learn_units.store.sidecar_path("migrate-test"))
        try:
            learn_units._ensure_tables(con)
            con.commit()
        finally:
            con.close()
        con = sqlite3.connect(learn_units.store.sidecar_path("migrate-test"))
        try:
            row = con.execute(
                "SELECT unit_id,score,passed,at FROM retell_attempts"
            ).fetchone()
            tables = {item[0] for item in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )}
        finally:
            con.close()
        self.assertEqual(row, ("u1", 80.0, 1, 5))
        self.assertIn("retell_attempts", tables)
        self.assertNotIn("learn_retell", tables)


class LearnUnitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.data_patch = patch("store.DATA_DIR", self.root / "sidecar")
        self.data_patch.start()
        self.pid = "unit-test"
        self.project_root = self.root / "project"
        self.project_root.mkdir()
        (self.project_root / "app.py").write_text(
            "def load_user(user_id):\n"
            "    if user_id:\n"
            "        return fetch_user(user_id)\n"
            "    return None\n\n"
            "def fetch_user(user_id):\n"
            "    logger.info(user_id)\n"
            "    return {'id': user_id}\n",
            encoding="utf-8",
        )
        self.db_path = self.project_root / ".codegraph" / "codegraph.db"
        self.db_path.parent.mkdir()
        graph = sqlite3.connect(self.db_path)
        try:
            graph.execute(
                "CREATE TABLE nodes(id TEXT,kind TEXT,name TEXT,qualified_name TEXT,"
                "file_path TEXT,start_line INTEGER,end_line INTEGER,language TEXT,"
                "signature TEXT,return_type TEXT)"
            )
            graph.executemany("INSERT INTO nodes VALUES(?,?,?,?,?,?,?,?,?,?)", [
                ("n1", "function", "load_user", "load_user", "app.py", 1, 4,
                 "python", "def load_user(user_id)", "User"),
                ("n2", "function", "fetch_user", "fetch_user", "app.py", 6, 8,
                 "python", "def fetch_user(user_id)", "User"),
            ])
            graph.execute(
                "CREATE TABLE edges(id INTEGER PRIMARY KEY,source TEXT,target TEXT,kind TEXT)"
            )
            graph.execute("INSERT INTO edges(source,target,kind) VALUES('n1','n2','calls')")
            graph.commit()
        finally:
            graph.close()
        (self.root / "sidecar").mkdir()
        sidecar = sqlite3.connect(self.root / "sidecar" / f"{self.pid}.idx.sqlite")
        try:
            sidecar.execute(
                "CREATE TABLE symbols(id TEXT,kind TEXT,name TEXT,qualified TEXT,file_path TEXT,"
                "language TEXT,start_line INTEGER,end_line INTEGER,signature TEXT)"
            )
            sidecar.executemany("INSERT INTO symbols VALUES(?,?,?,?,?,?,?,?,?)", [
                ("n1", "function", "load_user", "load_user", "app.py", "python", 1, 4,
                 "def load_user(user_id)"),
                ("n2", "function", "fetch_user", "fetch_user", "app.py", "python", 6, 8,
                 "def fetch_user(user_id)"),
            ])
            sidecar.execute(
                "CREATE TABLE summaries(node_id TEXT,summary TEXT,created_at INTEGER)"
            )
            sidecar.execute(
                "INSERT INTO summaries VALUES(?,?,?)",
                ("n1", "【作用】加载用户\n【内部逻辑】1. 检查 user_id。 2. 查询用户并返回结果。",
                 100),
            )
            sidecar.commit()
        finally:
            sidecar.close()

    def tearDown(self):
        self.data_patch.stop()
        self.temp.cleanup()

    def test_build_list_detail_coverage_and_retell_privacy(self):
        stats = learn_units.build(self.pid, {
            "root": str(self.project_root), "db": str(self.db_path),
        })
        self.assertEqual(stats["units"], 2)
        units = learn_units.list_units(self.pid)
        self.assertEqual(units["total"], 2)
        by_title = {item["title"]: item for item in units["items"]}
        load_user = by_title["load_user"]
        self.assertEqual(load_user["layer"], "A1")
        self.assertTrue(load_user["branches"])
        self.assertEqual(load_user["deps"]["callees"][0]["title"], "fetch_user")
        detail = learn_units.unit_detail(self.pid, load_user["id"])
        self.assertEqual(detail["callees"][0]["title"], "fetch_user")
        result = learn_units.retell_score(detail, "加载用户，检查 user_id，查询用户并返回结果")
        self.assertGreaterEqual(result["score"], 60)
        record = learn_units.retell_record(self.pid, load_user["id"],
                                           "加载用户，检查 user_id，查询用户并返回结果", result)
        stored = sqlite3.connect(self.root / "sidecar" / f"{self.pid}.idx.sqlite")
        try:
            row = stored.execute("SELECT text_hash,text_len FROM retell_attempts").fetchone()
        finally:
            stored.close()
        self.assertEqual(row[1], len("加载用户，检查 user_id，查询用户并返回结果"))
        self.assertNotIn("加载用户", repr(row))
        self.assertEqual(record["unit_id"], load_user["id"])
        coverage = learn_units.coverage(self.pid)
        self.assertEqual(coverage["total"], 2)
        self.assertIn("by_kind", coverage)
        self.assertEqual(learn_units.retell_stats(self.pid)["attempts"], 1)

    def test_build_is_repeatable_and_missing_source_is_skipped(self):
        first = learn_units.build(self.pid, {"root": str(self.project_root), "db": str(self.db_path)})
        (self.project_root / "app.py").unlink()
        second = learn_units.build(self.pid, {"root": str(self.project_root), "db": str(self.db_path)})
        self.assertEqual(first["units"], 2)
        self.assertEqual(second["units"], 0)
        self.assertEqual(learn_units.list_units(self.pid)["items"], [])


if __name__ == "__main__":
    unittest.main()
