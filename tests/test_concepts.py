import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import concepts
import llm


class ConceptTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temp.name)
        self.project_id = "concept-test"
        self.data_patch = patch("store.DATA_DIR", self.data_dir)
        self.data_patch.start()
        self.db = self.data_dir / f"{self.project_id}.idx.sqlite"
        con = sqlite3.connect(self.db)
        try:
            con.execute(
                "CREATE TABLE annotations(cache_key TEXT PRIMARY KEY,project_id TEXT,node_id TEXT,"
                "view_kind TEXT,depth INTEGER,payload TEXT,created_at INTEGER)"
            )
            payloads = [
                {
                    "knowledge": [{
                        "name": "流式输出（Streaming）", "category": "基础", "level": "L1",
                        "one_liner": "流式输出", "why": "逐步返回",
                        "how_in_project": "调用生成器", "pitfall": "注意关闭",
                        "aliases": ["Streaming API"], "prerequisites": ["HTTP"],
                        "related": ["异步"], "code_refs": [{
                            "node": "stream", "node_id": "node-1", "file_path": "api.py",
                            "line": 10, "note": "输出响应",
                        }],
                    }],
                },
                {
                    "knowledge": [{
                        "name": "流式输出 / stream", "one_liner": "更详细的一句话",
                        "code_refs": [{
                            "node": "stream", "node_id": "node-2", "file_path": "service.py",
                            "line": 20, "note": "产生数据",
                        }],
                    }],
                },
            ]
            con.executemany(
                "INSERT INTO annotations VALUES(?,?,?,?,?,?,?)",
                [
                    ("key-1", self.project_id, "flow-1", "flow", 2,
                     json.dumps(payloads[0], ensure_ascii=False), 100),
                    ("key-2", self.project_id, "flow-2", "flow", 3,
                     json.dumps(payloads[1], ensure_ascii=False), 200),
                ],
            )
            con.commit()
        finally:
            con.close()

    def tearDown(self):
        self.data_patch.stop()
        self.temp.cleanup()

    def test_normalize_name_removes_parenthetical_and_english_alias(self):
        self.assertEqual(concepts.normalize_name(" 流式输出（Streaming） "), "流式输出")
        self.assertEqual(concepts.normalize_name("流式输出 / Streaming"), "流式输出")

    def test_rebuild_aggregates_fields_and_persists_reference_anchors(self):
        with patch("concepts.llm.normalize_knowledge", side_effect=lambda payload, **kwargs: payload):
            result = concepts.rebuild(self.project_id)
        self.assertEqual(result["concepts"], 1)
        item = concepts.concept_detail(self.project_id, "流式输出")
        self.assertEqual(item["name"], "流式输出（Streaming）")
        self.assertEqual(item["one_liner"], "更详细的一句话")
        self.assertEqual(item["aliases"], ["Streaming API"])
        self.assertEqual(item["flow_count"], 2)
        self.assertEqual(len(item["refs"]), 2)
        self.assertEqual(item["first_seen"], 100)
        self.assertEqual(item["last_seen"], 200)

    def test_list_filters_and_related_graph(self):
        with patch("concepts.llm.normalize_knowledge", side_effect=lambda payload, **kwargs: payload):
            concepts.rebuild(self.project_id)
        page = concepts.list_concepts(self.project_id, q="流式", category="基础")
        self.assertEqual(page["total"], 1)
        self.assertEqual(page["items"][0]["id"], "流式输出")
        graph = concepts.related_graph(self.project_id)
        self.assertEqual(graph["stats"]["concepts"], 1)
        self.assertEqual(graph["edges"], [])

    def test_is_stale_tracks_annotation_source_timestamp(self):
        with patch("concepts.llm.normalize_knowledge", side_effect=lambda payload, **kwargs: payload):
            concepts.rebuild(self.project_id)
        self.assertFalse(concepts.is_stale(self.project_id))
        con = sqlite3.connect(self.db)
        try:
            con.execute("UPDATE annotations SET created_at=300 WHERE cache_key='key-2'")
            con.commit()
        finally:
            con.close()
        self.assertTrue(concepts.is_stale(self.project_id))


class KnowledgeNormalizationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temp.name)
        self.data_patch = patch("store.DATA_DIR", self.data_dir)
        self.data_patch.start()
        self.pid = "annotation-test"

    def tearDown(self):
        self.data_patch.stop()
        self.temp.cleanup()

    def test_normalize_knowledge_anchors_only_known_graph_nodes(self):
        payload = {"knowledge": [{
            "name": "依赖注入", "code_refs": [
                {"node": "Container.resolve", "note": "真实符号"},
                {"node": "Unknown.fake", "file_path": "legacy.py", "line": 8},
            ],
        }]}
        graph = {"nodes": [{
            "id": "node-1", "name": "resolve", "qualified_name": "Container.resolve",
            "file_path": "src/container.py", "start_line": 20, "end_line": 35,
        }]}
        result = llm.normalize_knowledge(payload, graph=graph)
        refs = result["knowledge"][0]["code_refs"]
        self.assertEqual(refs[0]["node_id"], "node-1")
        self.assertTrue(refs[0]["anchored"])
        self.assertFalse(refs[1]["anchored"])
        self.assertEqual(refs[1]["file_path"], "legacy.py")
        self.assertEqual(result["anchor_stats"], {
            "knowledge": 1, "with_anchor": 1, "refs": 2, "refs_anchored": 1,
        })

    def test_extract_json_accepts_fenced_json_and_rejects_invalid(self):
        self.assertEqual(llm._extract_json('```json\n{"ok":true}\n```'), {"ok": True})
        with self.assertRaises(ValueError):
            llm._extract_json("not json")

    def test_annotate_graph_persists_result_and_reuses_cache(self):
        graph = {
            "root": {"id": "root-1", "name": "handle"},
            "nodes": [
                {"id": "root-1", "name": "handle", "kind": "function",
                 "file_path": "api.py", "start_line": 1, "end_line": 5},
                {"id": "dep-1", "name": "lookup", "kind": "method",
                 "file_path": "store.py", "start_line": 8, "end_line": 10},
            ],
        }
        response = json.dumps({
            "steps": {"handle": "处理请求", "unknown": "忽略"},
            "branches": [],
            "knowledge": [{
                "name": "缓存", "code_refs": [{"node": "lookup", "note": "读取数据"}],
            }],
        }, ensure_ascii=False)
        with patch("llm._chat", return_value=response) as model:
            result = llm.annotate_graph(self.pid, graph, "flow", 2)
            cached = llm.annotate_graph(self.pid, graph, "flow", 2)
        self.assertFalse(result["cached"])
        self.assertTrue(cached["cached"])
        self.assertEqual(model.call_count, 1)
        self.assertEqual(result["steps"], {"handle": "处理请求"})
        self.assertEqual(result["knowledge"][0]["code_refs"][0]["node_id"], "dep-1")
        restored = llm.knowledge_for(self.pid, "root-1", "flow", 2)
        self.assertTrue(restored["cached"])
        self.assertEqual(restored["anchor_stats"]["refs_anchored"], 1)

    def test_normalize_knowledge_adds_real_source_snippet_for_anchored_ref(self):
        source = self.data_dir / "src"
        source.mkdir()
        (source / "module.py").write_text(
            "first\nsecond\nthird\nfourth\n", encoding="utf-8"
        )
        project = {"root": str(self.data_dir)}
        with patch("llm.store.get_project", return_value=project):
            result = llm.normalize_knowledge({
                "knowledge": [{
                    "name": "source", "code_refs": [{"node": "process", "line": 2}],
                }],
            }, graph={"nodes": [{
                "id": "node-1", "name": "process", "file_path": "src/module.py",
                "start_line": 1, "end_line": 3,
            }]}, pid=self.pid)
        reference = result["knowledge"][0]["code_refs"][0]
        self.assertEqual(reference["line"], 2)
        self.assertEqual(reference["snippet"], "second\nthird\nfourth")


if __name__ == "__main__":
    unittest.main()
