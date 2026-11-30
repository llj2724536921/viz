import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import detail


class DetailTests(unittest.TestCase):
    def test_last_top_parens_skips_annotation_arguments(self):
        signature = 'public Result get(@RequestParam("id") String id, @Valid Payload body)'
        self.assertEqual(
            detail._last_top_parens(signature),
            '(@RequestParam("id") String id, @Valid Payload body)',
        )

    def test_java_parameter_annotations_are_not_parsed_as_names(self):
        self.assertEqual(
            detail._param_info(['@RequestParam("id") final String id', "@Valid Payload body"], "java"),
            [
                {"name": "id", "type": "String", "default": ""},
                {"name": "body", "type": "Payload", "default": ""},
            ],
        )

    def test_expand_thin_python_anchor_includes_function_body(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "sample.py"
            source.write_text("def load():\n    value = 1\n    return value\n\n\ndef next_item():\n    return 2\n", encoding="utf-8")
            lines = detail._expand_thin_anchor(tmp, "sample.py", 1, 1)
        self.assertEqual(lines, ["def load():", "    value = 1", "    return value", "", ""])

    def test_expand_thin_brace_anchor_ignores_braces_in_strings(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "sample.js"
            source.write_text('function load() {\n  const text = "}";\n  return text;\n}\nfunction other() {}\n', encoding="utf-8")
            lines = detail._expand_thin_anchor(tmp, "sample.js", 1, 1)
        self.assertEqual(lines[-1], "}")
        self.assertNotIn("function other() {}", lines)

    def test_extract_validations_detects_guards_and_exceptions(self):
        body = ["if not value:", "    raise ValueError('missing')", "assert count > 0"]
        result = detail._extract_validations(body, "", "python", 10)
        self.assertEqual([item["kind"] for item in result], ["guard", "exception", "assert"])
        self.assertEqual([item["line"] for item in result], [10, 11, 12])

    def test_smart_excerpt_preserves_start_and_end(self):
        excerpt = detail.smart_excerpt(["start", "middle" * 100, "finish"], limit=80)
        self.assertIn("start", excerpt)
        self.assertIn("finish", excerpt)
        self.assertLessEqual(len(excerpt), 80)

    def test_read_source_returns_numbered_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "sample.py"
            source.write_text("one\ntwo\nthree\nfour\n", encoding="utf-8")
            result = detail.read_source(tmp, str(root / "missing.db"), "sample.py", line=3, context=1)
        self.assertEqual(result["file_path"], "sample.py")
        self.assertEqual(result["start_line"], 2)
        self.assertEqual([line["n"] for line in result["lines"]], [2, 3, 4])
        self.assertEqual([line["text"] for line in result["lines"]], ["two", "three", "four"])

    def test_read_source_decodes_gbk_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "legacy.py").write_bytes("中文注释\n".encode("gbk"))
            result = detail.read_source(tmp, str(root / "missing.db"), "legacy.py", line=1, context=0)
        self.assertEqual(result["lines"][0]["text"], "中文注释")

    def test_read_source_rejects_paths_outside_project(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as outside:
            with self.assertRaisesRegex(ValueError, "文件不在项目目录内"):
                detail.read_source(tmp, str(Path(tmp) / "missing.db"), str(Path(outside) / "secret.py"))

    def test_read_source_uses_node_span(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "sample.py"
            source.write_text("one\ntwo\nthree\nfour\n", encoding="utf-8")
            db = root / "graph.db"
            con = sqlite3.connect(db)
            try:
                con.execute(
                    "CREATE TABLE nodes(id TEXT, file_path TEXT, start_line INTEGER, end_line INTEGER, name TEXT, language TEXT)"
                )
                con.execute(
                    "INSERT INTO nodes VALUES(?,?,?,?,?,?)",
                    ("node-1", "sample.py", 2, 3, "load", "python"),
                )
                con.commit()
            finally:
                con.close()
            result = detail.read_source(tmp, str(db), "", context=0, node_id="node-1")
        self.assertEqual(result["node_name"], "load")
        self.assertEqual([line["text"] for line in result["lines"]], ["two", "three"])

    def test_route_detail_resolves_to_handler_node(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "graph.db"
            con = sqlite3.connect(db)
            try:
                con.execute("CREATE TABLE nodes(id TEXT, kind TEXT, start_line INTEGER)")
                con.execute("CREATE TABLE edges(id INTEGER PRIMARY KEY, source TEXT, target TEXT, kind TEXT)")
                con.execute("INSERT INTO nodes VALUES('handler','method',4)")
                con.execute("INSERT INTO edges(source,target,kind) VALUES('route','handler','calls')")
                con.commit()
            finally:
                con.close()
            route = {"id": "route", "kind": "route"}
            handler = {"id": "handler", "kind": "method"}
            with patch("detail.analyze_node", side_effect=[route, handler]):
                result = detail.resolve_route_detail("demo", {"root": tmp, "db": str(db)}, "route")
        self.assertEqual(result, handler)

    def test_preserving_route_id_adds_resolved_handler_metadata(self):
        route = {"id": "route", "kind": "route", "name": "GET /items"}
        handler = {"id": "handler", "kind": "method", "name": "list_items"}
        with patch("detail.analyze_node", return_value=route), patch(
            "detail.resolve_route_detail", return_value=handler
        ):
            result = detail.node_detail_preserving_id("demo", {"root": ".", "db": "unused"}, "route")
        self.assertEqual(result["id"], "route")
        self.assertEqual(result["kind"], "route")
        self.assertEqual(result["name"], "GET /items")
        self.assertEqual(result["resolved_node_id"], "handler")
        self.assertEqual(result["ai_summary_node_id"], "handler")


if __name__ == "__main__":
    unittest.main()
