import json
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import server
import flow
import search as search_module
import store


class MissingActionApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.data_patch = patch("store.DATA_DIR", self.root / "sidecar")
        self.data_patch.start()
        self.project = {
            "id": "demo", "root": str(self.root), "db": str(self.root / "graph.db"),
        }
        con = sqlite3.connect(self.project["db"])
        try:
            con.execute(
                "CREATE TABLE nodes("
                "id TEXT, kind TEXT, name TEXT, file_path TEXT, start_line INTEGER, "
                "end_line INTEGER, language TEXT)"
            )
            con.execute(
                "CREATE TABLE edges("
                "id TEXT, source TEXT, target TEXT, kind TEXT, metadata TEXT)"
            )
            con.execute(
                "INSERT INTO nodes VALUES"
                "('node-1','function','handler','src/api.py',10,20,'python'),"
                "('node-2','method','helper','src/api.py',22,30,'python')"
            )
            con.execute(
                "INSERT INTO edges VALUES"
                "('edge-1','node-1','node-2','calls','{}')"
            )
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
        self.data_patch.stop()
        server._SUMMARY_JOBS.pop("demo", None)
        self.temp.cleanup()

    def _request(self, method, path, body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(
            self.base + path, data=data,
            headers={"Content-Type": "application/json"}, method=method,
        )
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            with error:
                return error.code, json.loads(error.read().decode("utf-8"))

    def test_documented_missing_actions_are_routeable(self):
        for action in (
            "summary-all", "summary-status", "summary-stop", "summary-covered",
            "search-graph",
        ):
            with self.subTest(action=action):
                self.assertIsNotNone(
                    server.API_ACTION_RE.fullmatch(f"/api/projects/demo/{action}")
                )

    def test_summary_all_starts_background_work_and_rejects_duplicate(self):
        with patch("server.store.has_codegraph", return_value=True), \
             patch("server._start_summary_job", return_value=True) as start:
            status, response = self._request(
                "POST", "/api/projects/demo/summary-all", {"force": True}
            )
        self.assertEqual(status, 200)
        self.assertEqual(response["status"], "summarizing")
        start.assert_called_once_with("demo", self.project, force=True)
        with patch("server.store.has_codegraph", return_value=True), \
             patch("server._start_summary_job", return_value=False):
            status, response = self._request(
                "POST", "/api/projects/demo/summary-all", {}
            )
        self.assertEqual(status, 409)
        self.assertFalse(response["ok"])

    def test_summary_worker_tracks_completion_without_external_calls(self):
        with patch(
            "server.detail.node_detail_for_ai", return_value={"id": "node-1"}
        ), patch(
            "server.llm.summarize",
            return_value={"summary": "local test summary", "cached": False, "error": None},
        ) as summarize:
            self.assertTrue(server._start_summary_job("demo", self.project))
            deadline = time.time() + 3
            while server._summary_status("demo")["running"] and time.time() < deadline:
                time.sleep(0.01)
        status = server._summary_status("demo")
        self.assertFalse(status["running"])
        self.assertEqual(status["phase"], "complete")
        self.assertEqual(status["total"], 2)
        self.assertEqual(status["done"], 2)
        self.assertEqual(status["coverage"], {"done": 2, "total": 2})
        self.assertEqual(summarize.call_count, 2)

    def test_summary_status_stop_and_covered_contracts(self):
        event = threading.Event()
        server._SUMMARY_JOBS["demo"] = {
            "running": True, "stop": False, "phase": "summarizing", "total": 2,
            "done": 1, "failed": 0, "skipped": 0, "errors": [], "error": None,
            "stop_event": event,
        }
        status, response = self._request("GET", "/api/projects/demo/summary-status")
        self.assertEqual(status, 200)
        self.assertTrue(response["status"]["running"])
        self.assertEqual(response["status"]["coverage"], {"done": 1, "total": 2})
        status, response = self._request("POST", "/api/projects/demo/summary-stop", {})
        self.assertEqual(status, 200)
        self.assertTrue(response["stopped"])
        self.assertTrue(event.is_set())

        con = store.open_sidecar("demo")
        try:
            con.execute(
                "CREATE TABLE summaries(node_id TEXT PRIMARY KEY, summary TEXT, created_at INTEGER)"
            )
            con.execute(
                "INSERT INTO summaries VALUES('node-1','covered summary',123)"
            )
            con.commit()
        finally:
            con.close()
        with patch("server.store.has_codegraph", return_value=True):
            status, response = self._request(
                "GET", "/api/projects/demo/summary-covered?limit=1"
            )
        self.assertEqual(status, 200)
        self.assertEqual(response["count"], 1)
        self.assertEqual(response["items"][0]["id"], "node-1")
        self.assertEqual(response["items"][0]["summary"], "covered summary")

    def test_search_graph_filters_and_adds_route_attribution(self):
        store.open_sidecar("demo").close()
        payload = {
            "query": "handler", "scope": "current", "count": 1,
            "results": [{
                "id": "node-1", "name": "handler", "kind": "function",
                "file_path": "src/api.py", "start_line": 10,
                "snippet": "handler", "hit_field": "name", "hit_label": "handler",
                "in_current": True, "route_path": "/items",
            }],
        }
        with patch("server.store.has_codegraph", return_value=True), \
             patch("server.search.search_in_graph", return_value=payload) as search:
            status, response = self._request(
                "GET", "/api/projects/demo/search-graph?" + urllib.parse.urlencode({
                    "q": "handler", "scope": "current", "ids": "node-1",
                })
            )
        self.assertEqual(status, 200)
        self.assertEqual(response["scope"], "current")
        self.assertEqual(response["count"], 1)
        self.assertTrue(response["results"][0]["in_current"])
        self.assertEqual(response["results"][0]["route_path"], "/items")
        self.assertEqual(response["results"][0]["hit_field"], "name")
        kwargs = search.call_args.kwargs
        self.assertEqual(kwargs["scope"], "current")
        self.assertEqual(kwargs["include_ids"], ["node-1"])
        self.assertEqual(kwargs["roots"], [])
        self.assertEqual(kwargs["depth"], 3)

    def test_search_graph_rejects_invalid_scope_and_missing_context(self):
        status, response = self._request(
            "GET", "/api/projects/demo/search-graph?scope=unknown&q=x"
        )
        self.assertEqual(status, 400)
        self.assertIn("scope", response["error"])
        status, response = self._request(
            "GET", "/api/projects/demo/search-graph?scope=current&q=x"
        )
        self.assertEqual(status, 400)
        self.assertIn("必须提供", response["error"])

    def test_search_graph_with_unknown_root_does_not_fall_back_to_project_scope(self):
        con = store.open_sidecar("demo")
        try:
            con.executescript(search_module.SCHEMA)
            con.execute(
                "INSERT INTO symbols VALUES"
                "('node-1','function','handler','handler','src/api.py','python',10,20,'','')"
            )
            con.commit()
        finally:
            con.close()
        with patch("server.store.has_codegraph", return_value=True):
            status, response = self._request(
                "GET", "/api/projects/demo/search-graph?" + urllib.parse.urlencode({
                    "q": "handler", "scope": "current", "roots": "missing-node",
                })
            )
        self.assertEqual(status, 200)
        self.assertEqual(response["count"], 0)

    def test_search_index_can_restrict_matching_to_node_ids(self):
        con = store.open_sidecar("demo")
        try:
            con.executescript(search_module.SCHEMA)
            con.executemany(
                "INSERT INTO symbols VALUES(?,?,?,?,?,?,?,?,?,?)",
                [
                    ("node-1", "function", "handler", "handler", "a.py", "python", 1, 2, "", ""),
                    ("node-2", "function", "handler_helper", "handler_helper", "b.py", "python", 3, 4, "", ""),
                ],
            )
            con.commit()
        finally:
            con.close()
        results = search_module.search("demo", "handler", node_ids={"node-2"})
        self.assertEqual([result["id"] for result in results], ["node-2"])

    def test_batch_route_lookup_resolves_direct_and_ancestor_routes(self):
        route = {
            "id": "route:GET:/items", "handler_node_id": "node-1",
            "method": "GET", "path": "/items",
        }
        with patch("flow.list_routes", return_value=[route]):
            results = flow.routes_for_nodes(
                "demo", self.project, ["node-1", "node-2", "missing"],
            )
        self.assertEqual(results["node-1"]["distance"], 0)
        self.assertEqual(results["node-2"]["distance"], 1)
        self.assertEqual(results["node-2"]["route"]["id"], route["id"])
        self.assertIsNone(results["missing"]["route"])


if __name__ == "__main__":
    unittest.main()
