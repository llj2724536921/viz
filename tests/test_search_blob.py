import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import search
import store


class SearchBlobTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.data = self.root / "data"
        self.data.mkdir()
        self.data_patch = patch("store.DATA_DIR", self.data)
        self.data_patch.start()
        self.lookup = patch("store.get_project", return_value={
            "id": "demo", "root": str(self.root), "db": str(self.root / "codegraph.db"),
        })
        self.lookup.start()
        (self.root / "src").mkdir()
        (self.root / "node_modules").mkdir()
        (self.root / "src" / "app.py").write_text(
            "def handler():\n    # 中文检索词\n    return 1\n", encoding="utf-8"
        )
        (self.root / "src" / "plain.py").write_text(
            "def plain():\n    return 2\n", encoding="utf-8"
        )
        (self.root / "node_modules" / "noise.js").write_text(
            "// 中文检索词\nfunction x(){}\n", encoding="utf-8"
        )
        self.db = str(self.root / "codegraph.db")
        con = sqlite3.connect(self.db)
        try:
            con.execute(
                "CREATE TABLE nodes(id TEXT PRIMARY KEY,kind TEXT,name TEXT,"
                "qualified_name TEXT,file_path TEXT,language TEXT,start_line INTEGER,"
                "end_line INTEGER,docstring TEXT,signature TEXT)"
            )
            con.execute("CREATE TABLE edges(id INTEGER PRIMARY KEY)")
            con.executemany(
                "INSERT INTO nodes VALUES(?,?,?,?,?,?,?,?,?,?)",
                [
                    ("node-1", "function", "handler", "handler", "src/app.py",
                     "python", 1, 3, "", "def handler()"),
                    ("node-2", "function", "plain", "plain", "src/plain.py",
                     "python", 1, 2, "", "def plain()"),
                    ("node-3", "function", "x", "x", "node_modules/noise.js",
                     "javascript", 1, 2, "", "function x()"),
                ],
            )
            con.commit()
        finally:
            con.close()

    def tearDown(self):
        self.lookup.stop()
        self.data_patch.stop()
        self.temp.cleanup()

    def _build(self):
        search.build_index(str(self.root), self.db, "demo")

    def test_blob_contains_summary_and_comments_for_all_symbols(self):
        self._build()
        con = store.open_sidecar("demo")
        try:
            con.execute(
                "INSERT INTO summaries VALUES('node-1','中文摘要词：处理订单',123)"
            )
            con.commit()
        finally:
            con.close()
        # 重新索引把已有摘要并入 blob
        self._build()
        con = store.open_sidecar("demo", read_only=True)
        try:
            blobs = dict(con.execute("SELECT symbol_id, blob FROM search_blob"))
        finally:
            con.close()
        self.assertIn("中文摘要词", blobs["node-1"])
        self.assertIn("中文检索词", blobs["node-1"])
        self.assertIn("plain", blobs["node-2"])  # 没有注释的符号也有 blob

    def test_search_uses_summary_blob_and_filters_noise(self):
        self._build()
        con = store.open_sidecar("demo")
        try:
            con.execute(
                "INSERT INTO summaries VALUES('node-1','中文摘要词：处理订单',123)"
            )
            con.commit()
        finally:
            con.close()

        hits = search.search("demo", "中文摘要词")
        self.assertEqual([hit["id"] for hit in hits], ["node-1"])
        self.assertEqual(hits[0]["matched"][0]["field"], "summary")

        hits = search.search("demo", "中文检索词")
        self.assertEqual([hit["id"] for hit in hits], ["node-1"])

    def test_search_in_graph_filters_context_and_attaches_route(self):
        self._build()
        route = {"id": "route:GET:/items", "method": "GET", "path": "/items"}
        with patch("flow.routes_for_nodes",
                   return_value={"node-1": {"route": route}}):
            result = search.search_in_graph(
                "demo", "中文检索词", scope="current", include_ids=["node-1"],
            )
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["results"][0]["id"], "node-1")
        self.assertTrue(result["results"][0]["in_current"])
        self.assertEqual(result["results"][0]["route_path"], "/items")
        self.assertEqual(result["results"][0]["hit_field"], "comment")

        with self.assertRaisesRegex(ValueError, "ids 或 roots"):
            search.search_in_graph("demo", "x", scope="current")

    def test_search_in_graph_roots_do_not_fall_back_to_project_scope(self):
        self._build()
        with patch("graph.subgraph", return_value={"nodes": []}), \
             patch("flow.routes_for_nodes", return_value={}):
            result = search.search_in_graph(
                "demo", "中文检索词", scope="current", roots=["missing-node"],
            )
        self.assertEqual(result["results"], [])

    def test_covered_returns_summarized_nodes(self):
        self._build()
        con = store.open_sidecar("demo")
        try:
            con.execute(
                "INSERT INTO summaries VALUES('node-1','处理订单',123)"
            )
            con.commit()
        finally:
            con.close()
        covered = search.covered("demo")
        self.assertEqual([item["id"] for item in covered], ["node-1"])
        self.assertEqual(covered[0]["summary"], "处理订单")


if __name__ == "__main__":
    unittest.main()
