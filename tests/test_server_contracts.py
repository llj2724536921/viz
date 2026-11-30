import json
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import server
import store


class ServerContractTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.data_patch = patch("store.DATA_DIR", self.root / "sidecar")
        self.data_patch.start()
        self.db = self.root / "graph.db"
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
            con.execute("CREATE TABLE files(path TEXT)")
            con.executemany(
                "INSERT INTO nodes VALUES(?,?,?,?,?,?,?,?)",
                [
                    ("a", "class", "Alpha", "src/a.py", 1, 9, "python", "Alpha"),
                    ("b", "function", "beta", "src/b.py", 1, 5, "python", "beta"),
                    ("n", "function", "x", "node_modules/x.js", 1, 2, "javascript", "x"),
                ],
            )
            con.execute("INSERT INTO files VALUES('src/a.py')")
            con.commit()
        finally:
            con.close()
        self.project = {"id": "demo", "root": str(self.root), "db": str(self.db)}
        self.lookup = patch("server.store.get_project", return_value=self.project)
        self.lookup.start()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.httpd.server_port}"

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)
        self.lookup.stop()
        self.data_patch.stop()
        self.temp.cleanup()

    def _request(self, path):
        with urllib.request.urlopen(self.base + path) as response:
            return json.loads(response.read().decode("utf-8"))

    def test_stats_include_noise_nodes_and_freshness(self):
        con = store.open_sidecar("demo")
        try:
            con.execute("CREATE TABLE build_meta(key TEXT PRIMARY KEY, value TEXT)")
            mtime = int(self.db.stat().st_mtime)
            con.executemany(
                "INSERT INTO build_meta VALUES(?,?)",
                [("db_mtime", str(mtime - 30)), ("built_at", "100.0")],
            )
            con.commit()
        finally:
            con.close()

        result = self._request("/api/projects/demo/stats")
        stats = result["stats"]
        self.assertEqual(stats["noise_nodes"], 1)
        self.assertTrue(stats["freshness"]["known"])
        self.assertTrue(stats["freshness"]["stale"])
        self.assertGreaterEqual(stats["freshness"]["drift_seconds"], 30)

    def test_overview_accepts_kinds_query_and_max_nodes(self):
        with patch("server.store.has_codegraph", return_value=True):
            result = self._request(
                "/api/projects/demo/overview?kinds=class&q=Alpha&max_nodes=5"
            )
        self.assertTrue(result["ok"])
        self.assertEqual([node["id"] for node in result["graph"]["nodes"]], ["a"])
        self.assertEqual(result["graph"]["stats"]["nodes"], 1)

    def test_route_info_returns_spec_alias_and_enriches(self):
        route = {"id": "route:GET:/items", "method": "GET", "path": "/items"}
        spec = {"method": "GET", "path": "/items", "request": {"query": []}}
        enriched = {**spec, "summary": "AI 补充"}
        with patch("server.flow.find_route", return_value=route), \
             patch("server.flow.route_spec", return_value=spec), \
             patch("server.llm.enrich_route_spec", return_value=enriched,
                   create=True) as enrich:
            result = self._request(
                f"/api/projects/demo/route-info?route={urllib.parse.quote(route['id'])}&enrich=1"
            )
        self.assertEqual(result["route"], enriched)
        self.assertEqual(result["spec"], enriched)
        self.assertTrue(result["enriched"])
        enrich.assert_called_once()

    def test_route_info_without_enrich_keeps_static_spec(self):
        route = {"id": "route:GET:/items", "method": "GET", "path": "/items"}
        spec = {"method": "GET", "path": "/items"}
        with patch("server.flow.find_route", return_value=route), \
             patch("server.flow.route_spec", return_value=spec):
            result = self._request(
                f"/api/projects/demo/route-info?route={urllib.parse.quote(route['id'])}"
            )
        self.assertEqual(result["route"], spec)
        self.assertEqual(result["spec"], spec)
        self.assertFalse(result["enriched"])


if __name__ == "__main__":
    unittest.main()
