import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import store


class StoreMigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.data = self.root / "data"
        self.data.mkdir()
        self.data_patch = patch("store.DATA_DIR", self.data)
        self.data_patch.start()
        self.project = {
            "id": "demo", "root": str(self.root), "db": str(self.root / "graph.db"),
        }
        self.lookup = patch("store.get_project", return_value=self.project)
        self.lookup.start()

    def tearDown(self):
        self.lookup.stop()
        self.data_patch.stop()
        self.temp.cleanup()

    def _sidecar(self):
        con = store.open_sidecar("demo")
        con.executescript("""
            CREATE TABLE IF NOT EXISTS summaries(
              node_id TEXT PRIMARY KEY, summary TEXT, created_at INTEGER
            );
            CREATE TABLE IF NOT EXISTS annotations(
              cache_key TEXT PRIMARY KEY, project_id TEXT, node_id TEXT,
              view_kind TEXT, depth INTEGER, payload TEXT, created_at INTEGER
            );
            CREATE TABLE IF NOT EXISTS build_meta(key TEXT PRIMARY KEY, value TEXT);
        """)
        return con

    def test_migrate_by_stable_key_and_drop_orphans(self):
        con = self._sidecar()
        con.executemany(
            "INSERT INTO summaries VALUES(?,?,?)",
            [("old-keep", "K", 1), ("old-move", "M", 2),
             ("old-gone", "G", 3), ("old-dup", "D", 4)],
        )
        con.execute(
            "INSERT INTO annotations VALUES(?,?,?,?,?,?,?)",
            ("demo|old-move|flow|2", "demo", "old-move", "flow", 2, '{"a":1}', 5),
        )
        con.commit()
        con.close()

        old_nodes = {
            "old-keep": {"file_path": "a.py", "kind": "function", "name": "keep"},
            "old-move": {"file_path": "a.py", "kind": "function", "name": "move"},
            "old-gone": {"file_path": "a.py", "kind": "function", "name": "gone"},
            "old-dup": {"file_path": "a.py", "kind": "function", "name": "dup"},
        }
        new_nodes = {
            "old-keep": {"file_path": "a.py", "kind": "function", "name": "keep"},
            "new-move": {"file_path": "a.py", "kind": "function", "name": "move"},
            "new-dup-a": {"file_path": "a.py", "kind": "function", "name": "dup"},
            "new-dup-b": {"file_path": "a.py", "kind": "function", "name": "dup"},
        }
        result = store.migrate_sidecar_caches("demo", old_nodes, new_nodes)
        self.assertEqual(result, {"migrated": 2, "dropped": 2, "kept": 1})

        con = store.open_sidecar("demo", read_only=True)
        try:
            summaries = dict(con.execute("SELECT node_id, summary FROM summaries"))
            self.assertEqual(summaries, {"old-keep": "K", "new-move": "M"})
            rows = con.execute(
                "SELECT cache_key, node_id FROM annotations"
            ).fetchall()
            self.assertEqual([tuple(row) for row in rows],
                             [("demo|new-move|flow|2", "new-move")])
        finally:
            con.close()

    def test_skip_when_snapshot_missing(self):
        con = self._sidecar()
        con.execute("INSERT INTO summaries VALUES('old', 'S', 1)")
        con.commit()
        con.close()
        result = store.migrate_sidecar_caches("demo", {}, {"new": {
            "file_path": "a.py", "kind": "function", "name": "f",
        }})
        self.assertEqual(result, {"migrated": 0, "dropped": 0, "kept": 0})
        con = store.open_sidecar("demo", read_only=True)
        try:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM summaries").fetchone()[0], 1)
        finally:
            con.close()

    def test_index_freshness_reports_drift(self):
        db = Path(self.project["db"])
        db.write_bytes(b"db")
        con = self._sidecar()
        mtime = int(db.stat().st_mtime)
        con.execute("INSERT INTO build_meta VALUES('db_mtime', ?)", (str(mtime - 10),))
        con.execute("INSERT INTO build_meta VALUES('built_at', '123.5')")
        con.commit()
        con.close()

        fresh = store.index_freshness("demo")
        self.assertTrue(fresh["known"])
        self.assertTrue(fresh["stale"])
        self.assertEqual(fresh["drift_seconds"], 10)
        self.assertEqual(fresh["built_at"], 123.5)

        con = store.open_sidecar("demo")
        con.execute("UPDATE build_meta SET value=? WHERE key='db_mtime'",
                    (str(int(db.stat().st_mtime)),))
        con.commit()
        con.close()
        self.assertFalse(store.index_freshness("demo")["stale"])

    def test_ensure_concept_tables_creates_schema(self):
        store.ensure_concept_tables("demo")
        con = store.open_sidecar("demo", read_only=True)
        try:
            tables = {row[0] for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )}
        finally:
            con.close()
        self.assertTrue({"concepts", "concept_refs", "annotations", "build_meta"} <= tables)


if __name__ == "__main__":
    unittest.main()
