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


class SourceApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "sample.py").write_text("one\ntwo\nthree\n", encoding="utf-8")
        self.project = {"root": str(self.root), "db": str(self.root / "graph.db")}
        con = sqlite3.connect(self.project["db"])
        try:
            con.execute("CREATE TABLE nodes(file_path TEXT, kind TEXT)")
            con.execute("INSERT INTO nodes VALUES('src/api/routes.py','route')")
            con.commit()
        finally:
            con.close()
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
        self.temp.cleanup()

    def test_source_action_returns_window(self):
        query = urllib.parse.urlencode({"file": "sample.py", "line": 2, "context": 1})
        with urllib.request.urlopen(f"{self.base}/api/projects/demo/source?{query}") as response:
            result = json.loads(response.read().decode("utf-8"))
        self.assertTrue(result["ok"])
        self.assertEqual([line["text"] for line in result["source"]["lines"]], ["one", "two", "three"])

    def test_source_action_rejects_outside_path(self):
        outside = self.root.parent / "outside.py"
        query = urllib.parse.urlencode({"file": str(outside)})
        with self.assertRaises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(f"{self.base}/api/projects/demo/source?{query}")
        self.assertEqual(error.exception.code, 400)
        with error.exception:
            result = json.loads(error.exception.read().decode("utf-8"))
        self.assertIn("文件不在项目目录内", result["error"])

    def test_inventory_action_returns_requested_part(self):
        query = urllib.parse.urlencode({"part": "tree"})
        with patch("server.store.has_codegraph", return_value=True):
            with urllib.request.urlopen(f"{self.base}/api/projects/demo/inventory?{query}") as response:
                result = json.loads(response.read().decode("utf-8"))
        self.assertTrue(result["ok"])
        self.assertEqual(result["inventory"]["stats"]["files"], 1)
        api_dir = next(item for item in result["inventory"]["items"] if item["path"] == "src/api")
        self.assertEqual(api_dir["role"], "接口")

    def test_routes_action_returns_routes(self):
        routes = [{"id": "route:GET:/items", "method": "GET", "path": "/items"}]
        with patch("server.store.has_codegraph", return_value=True), \
             patch("server.flow.list_routes", return_value=routes):
            with urllib.request.urlopen(f"{self.base}/api/projects/demo/routes") as response:
                result = json.loads(response.read().decode("utf-8"))
        self.assertTrue(result["ok"])
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["routes"], routes)

    def test_route_info_requires_existing_route(self):
        route = {"id": "route:GET:/items", "method": "GET", "path": "/items"}
        spec = {"method": "GET", "path": "/items", "source": "static"}
        with patch("server.store.has_codegraph", return_value=True), \
             patch("server.flow.find_route", return_value=route), \
             patch("server.flow.route_spec", return_value=spec):
            with urllib.request.urlopen(
                f"{self.base}/api/projects/demo/route-info?route={urllib.parse.quote(route['id'])}"
            ) as response:
                result = json.loads(response.read().decode("utf-8"))
        self.assertTrue(result["ok"])
        self.assertEqual(result["route"], spec)


if __name__ == "__main__":
    unittest.main()
