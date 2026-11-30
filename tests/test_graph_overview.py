import sqlite3
import tempfile
import unittest
from pathlib import Path

import graph


class GraphOverviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.temp.name) / "graph.db")
        con = sqlite3.connect(self.db)
        try:
            con.execute(
                "CREATE TABLE nodes(id TEXT PRIMARY KEY,kind TEXT,name TEXT,"
                "file_path TEXT,start_line INTEGER,end_line INTEGER,language TEXT,"
                "qualified_name TEXT)"
            )
            con.execute(
                "CREATE TABLE edges(id INTEGER PRIMARY KEY,source TEXT,target TEXT,"
                "kind TEXT,metadata TEXT)"
            )
            con.executemany(
                "INSERT INTO nodes VALUES(?,?,?,?,?,?,?,?)",
                [
                    ("a", "class", "Alpha", "src/a.py", 1, 9, "python", "Alpha"),
                    ("b", "function", "beta", "src/b.py", 1, 5, "python", "beta"),
                    ("c", "class", "Gamma", "src/c.py", 1, 9, "python", "Gamma"),
                    ("r", "route", "GET /items", "src/api.py", 1, 2, "python", "GET /items"),
                    ("n", "function", "x", "node_modules/x.js", 1, 2, "javascript", "x"),
                ],
            )
            con.executemany(
                "INSERT INTO edges(id,source,target,kind) VALUES(?,?,?,?)",
                [
                    (1, "a", "b", "calls"),
                    (2, "a", "c", "extends"),
                    (3, "n", "a", "calls"),
                ],
            )
            con.commit()
        finally:
            con.close()

    def tearDown(self):
        self.temp.cleanup()

    def test_overview_excludes_noise_and_respects_kinds(self):
        result = graph.overview(
            self.db, max_nodes=20,
            kinds=["route", "class", "interface", "function"],
        )
        ids = {node["id"] for node in result["nodes"]}
        self.assertEqual(ids, {"a", "b", "c", "r"})
        self.assertNotIn("n", ids)
        kinds = {node["kind"] for node in result["nodes"]}
        self.assertEqual(kinds, {"class", "function", "route"})

        only_classes = graph.overview(self.db, max_nodes=20, kinds=["class"])
        self.assertEqual({node["id"] for node in only_classes["nodes"]}, {"a", "c"})
        self.assertEqual({edge["kind"] for edge in only_classes["edges"]}, {"extends"})

    def test_overview_query_filter(self):
        result = graph.overview(self.db, q="Alpha")
        self.assertEqual([node["id"] for node in result["nodes"]], ["a"])

    def test_degree_map_ignores_noise_endpoints(self):
        con = graph._connect(self.db)
        try:
            degree, noise = graph._degree_map(con)
        finally:
            con.close()
        self.assertIn("n", noise)
        self.assertEqual(degree.get("a"), 2)  # a->b + a->c；n->a 被排除
        self.assertEqual(degree.get("b"), 1)
        self.assertNotIn("n", degree)


if __name__ == "__main__":
    unittest.main()
