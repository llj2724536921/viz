import json
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import chat
import server


class ChatTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db_path = self.root / "graph.db"
        con = sqlite3.connect(self.db_path)
        try:
            con.execute(
                "CREATE TABLE nodes(id TEXT,kind TEXT,name TEXT,qualified_name TEXT,"
                "file_path TEXT,start_line INTEGER,end_line INTEGER,signature TEXT)"
            )
            con.executemany("INSERT INTO nodes VALUES(?,?,?,?,?,?,?,?)", [
                ("fn-1", "function", "helper", "pkg.helper", "src/helper.py", 10, 20, "helper(x)"),
                ("fn-2", "function", "other", "pkg.other", "src/other.py", 1, 5, "other()"),
            ])
            con.commit()
        finally:
            con.close()
        self.project = {"root": str(self.root), "db": str(self.db_path)}
        chat.clear_sessions("chat-test")

    def tearDown(self):
        chat.clear_sessions("chat-test")
        self.temp.cleanup()

    def test_resolves_exact_id_name_and_qualified_name(self):
        self.assertEqual(chat._resolve_ref(self.project, "fn-1")["name"], "helper")
        self.assertEqual(chat._resolve_ref(self.project, "helper")["id"], "fn-1")
        self.assertEqual(chat._resolve_ref(self.project, "pkg.helper")["id"], "fn-1")
        self.assertIsNone(chat._resolve_ref(self.project, "missing"))

    def test_build_context_combines_selected_node_and_at_reference(self):
        with patch("chat.store.sidecar_path") as sidecar, \
             patch("chat.detail.analyze_node", side_effect=lambda root, db, node_id: {
                 "id": node_id, "name": node_id, "file_path": "src/helper.py",
                 "start_line": 1, "end_line": 2, "kind": "function",
                 "inputs": [], "output": {}, "validations": [], "source_code": "pass",
             }):
            sidecar.return_value.exists.return_value = False
            result = chat.build_context(
                "chat-test", self.project, "How does @pkg.helper work?", node_id="fn-2"
            )
        self.assertEqual([node["id"] for node in result["nodes"]], ["fn-2", "fn-1"])
        self.assertEqual(result["unresolved"], [])

    def test_answer_keeps_bounded_conversation_history(self):
        with patch("chat.build_context", return_value={"nodes": [], "unresolved": []}), \
             patch("chat.llm.chat", side_effect=["answer one", "answer two"]) as llm_chat:
            first = chat.answer("chat-test", self.project, "question one")
            second = chat.answer(
                "chat-test", self.project, "question two", session_id=first["session_id"]
            )
        self.assertEqual(second["answer"], "answer two")
        self.assertEqual(second["session_id"], first["session_id"])
        self.assertIn("question one", str(llm_chat.call_args_list[1].args[0]))

    def test_answer_returns_used_nodes_in_api_shape(self):
        context = {"nodes": [{
            "id": "fn-1", "name": "helper", "kind": "function",
            "file_path": "src/helper.py", "start_line": 10, "end_line": 20,
            "facts": "helper facts",
        }], "unresolved": []}
        with patch("chat.build_context", return_value=context), \
             patch("chat.llm.chat", return_value="answer"):
            result = chat.answer("chat-test", self.project, "what does it do?")
        self.assertEqual(result["used_nodes"], [{
            "id": "fn-1", "name": "helper", "kind": "function",
            "file_path": "src/helper.py", "line": 10,
        }])

    def test_answer_rejects_empty_or_oversized_questions(self):
        with self.assertRaisesRegex(ValueError, "不能为空"):
            chat.answer("chat-test", self.project, " ")
        with self.assertRaisesRegex(ValueError, "2000"):
            chat.answer("chat-test", self.project, "x" * 2001)


class ChatApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        chat.clear_sessions("demo")
        self.project = {"root": self.temp.name, "db": str(Path(self.temp.name) / "graph.db")}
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
        chat.clear_sessions("demo")
        self.temp.cleanup()

    def _post(self, path, body):
        request = urllib.request.Request(
            self.base + path, data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with urllib.request.urlopen(request) as response:
            return json.loads(response.read().decode("utf-8"))

    def test_chat_action_passes_project_and_payload(self):
        result = {"session_id": "session-1", "answer": "代码回答", "used_nodes": []}
        with patch("server.chat.answer", return_value=result) as answer:
            response = self._post("/api/projects/demo/chat", {
                "question": "问题", "node_id": "fn-1", "references": ["helper"],
            })
        self.assertEqual(response["answer"], "代码回答")
        self.assertEqual(answer.call_args.args[0], "demo")
        self.assertEqual(answer.call_args.args[2], "问题")
        self.assertEqual(answer.call_args.kwargs["node_id"], "fn-1")

    def test_chat_clear_action_clears_project_sessions(self):
        chat._session("demo", None)
        response = self._post("/api/projects/demo/chat-clear", {})
        self.assertTrue(response["ok"])
        self.assertEqual(chat.clear_sessions("demo"), 0)

    def test_chat_action_rejects_non_post(self):
        with self.assertRaises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(self.base + "/api/projects/demo/chat")
        self.assertEqual(error.exception.code, 405)
        error.exception.close()


if __name__ == "__main__":
    unittest.main()
