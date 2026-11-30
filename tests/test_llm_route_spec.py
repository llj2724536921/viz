import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import llm


class RouteSpecEnrichTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data_patch = patch("store.DATA_DIR", Path(self.temp.name))
        self.data_patch.start()
        self.route = {"id": "route:GET:/items", "method": "GET", "path": "/items",
                      "handler_name": "list_items", "file_path": "api.py", "line": 10}
        self.source = {
            "method": "GET", "path": "/items", "summary": "",
            "request": {"headers": [], "path_params": [], "query": [], "form": [], "body": []},
            "response": {"success": "", "errors": [], "format": ""},
            "response_fields": [],
        }

    def tearDown(self):
        self.data_patch.stop()
        self.temp.cleanup()

    def test_merge_fills_empty_fields_and_caches(self):
        generated = {
            "summary": "列出条目",
            "request": {"query": [{"name": "page", "type": "integer", "example": "1"}]},
            "response": {"success": "200 OK", "errors": ["400"]},
            "response_fields": [{"name": "items", "type": "array"}],
        }
        with patch("llm.status", return_value={"configured": True}), \
             patch("llm._chat", return_value=json.dumps(generated,
                                                        ensure_ascii=False)) as chat:
            first = llm.enrich_route_spec("demo", self.route, self.source)
            self.assertEqual(first["summary"], "列出条目")
            self.assertEqual(first["request"]["query"][0]["name"], "page")
            self.assertEqual(first["response"]["success"], "200 OK")
            self.assertTrue(first["enriched"])
            second = llm.enrich_route_spec("demo", self.route, self.source)
        self.assertEqual(second, first)
        chat.assert_called_once()  # 第二次命中 annotations 缓存

    def test_returns_source_when_not_configured_or_model_fails(self):
        with patch("llm.status", return_value={"configured": False}):
            self.assertIs(llm.enrich_route_spec("demo", self.route, self.source), self.source)
        with patch("llm.status", return_value={"configured": True}), \
             patch("llm._chat", side_effect=RuntimeError("boom")):
            self.assertIs(llm.enrich_route_spec("demo", self.route, self.source), self.source)


if __name__ == "__main__":
    unittest.main()
