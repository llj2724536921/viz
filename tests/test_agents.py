import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import agents


class AgentAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "project"
        self.root.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def test_timestamps_normalize_timezone_offsets(self):
        self.assertEqual(
            agents._ts("2024-01-02T03:04:05Z"),
            agents._ts("2024-01-02T11:04:05+08:00"),
        )

    def _jsonl(self, name, rows):
        path = self.root / name
        path.write_text(
            "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8"
        )
        return path

    def test_claude_parses_tool_edits_and_rejects_other_project(self):
        source = self.root / "src"
        source.mkdir()
        target = source / "app.py"
        target.write_text("before\n", encoding="utf-8")
        path = self._jsonl("claude.jsonl", [
            {"cwd": str(self.root), "gitBranch": "feature", "timestamp": 1700000000,
             "message": {"role": "user", "content": "Fix app"}},
            {"message": {"role": "assistant", "model": "claude-test", "content": [
                {"type": "tool_use", "id": "tool-1", "name": "Edit",
                 "input": {"file_path": str(target), "old_string": "before",
                           "new_string": "after"}},
            ]}},
        ])
        parsed = agents.parse_claude(path, self.root)
        self.assertEqual(parsed["session"]["branch"], "feature")
        self.assertEqual(parsed["session"]["model"], "claude-test")
        self.assertEqual(parsed["turns"][0]["text"], "Fix app")
        self.assertEqual(parsed["edits"][0]["file_path"], "src/app.py")
        self.assertEqual(parsed["edits"][0]["new"], "after")

        other = self._jsonl("other.jsonl", [{"cwd": str(self.root.parent)}])
        self.assertIsNone(agents.parse_claude(other, self.root))

    def test_codex_apply_patch_respects_project_paths(self):
        (self.root / "existing.py").write_text("old\n", encoding="utf-8")
        patch_text = (
            "*** Begin Patch\n"
            "*** Update File: existing.py\n"
            "@@ -1 +1 @@\n"
            "-old\n"
            "+new\n"
            "*** Add File: created.py\n"
            "+created()\n"
            "*** End Patch\n"
        )
        edits = agents._codex_patch_edits(patch_text, self.root, "sid", 1700000000)
        self.assertEqual([item["file_path"] for item in edits],
                         ["existing.py", "created.py"])
        self.assertEqual(edits[0]["old"], "old")
        self.assertEqual(edits[0]["new"], "new")
        self.assertEqual(edits[1]["kind"], "add")
        outside = agents._codex_patch_edits(
            "*** Update File: ../outside.py\n+bad", self.root, "sid", None
        )
        self.assertEqual(outside, [])
        command_edits = agents._codex_edits_from_call(
            "exec_command",
            {"cmd": "apply_patch <<'PATCH'\n*** Begin Patch\n"
                    "*** Update File: existing.py\n@@\n-old\n+new\n"
                    "*** End Patch\nPATCH"},
            self.root, "sid", 1700000000,
        )
        self.assertEqual(command_edits[0]["file_path"], "existing.py")

    def test_parse_codex_event_stream_and_cursor_database(self):
        (self.root / "code.py").write_text("old\n", encoding="utf-8")
        path = self._jsonl("codex.jsonl", [
            {"type": "session_meta", "payload": {"cwd": str(self.root)}},
            {"type": "response_item", "timestamp": 1700000000,
             "payload": {"type": "message", "role": "user", "content": "Change it"}},
            {"type": "response_item", "timestamp": 1700000001,
             "payload": {"type": "function_call", "name": "apply_patch",
                         "arguments": "*** Begin Patch\n*** Update File: code.py\n-old\n+new\n*** End Patch"}},
        ])
        parsed = agents.parse_codex(path, self.root)
        self.assertEqual(parsed["turns"][0]["text"], "Change it")
        self.assertEqual(parsed["edits"][0]["file_path"], "code.py")

        db = self.root / "cursor.db"
        con = sqlite3.connect(db)
        con.execute(
            "CREATE TABLE edits(id TEXT,file_path TEXT,timestamp INTEGER,"
            "old_hash TEXT,new_hash TEXT)"
        )
        con.execute(
            "INSERT INTO edits VALUES('e1', ?, 1700000000, 'old', 'new')",
            (str(self.root / "code.py"),),
        )
        con.commit()
        con.close()
        cursor = agents.parse_cursor(db, self.root)
        self.assertEqual(cursor["edits"][0]["kind"], "attributed_hash")
        self.assertEqual(cursor["edits"][0]["new_hash"], "new")

    def test_claude_subagent_keeps_filename_identity_and_parent_link(self):
        subagent = self.root / "parent-session" / "subagents"
        subagent.mkdir(parents=True)
        path = subagent / "agent-worker.jsonl"
        path.write_text(
            json.dumps({"cwd": str(self.root), "sessionId": "parent-session",
                        "message": {"role": "assistant", "content": "delegated work"}})
            + "\n",
            encoding="utf-8",
        )
        parsed = agents.parse_claude(path, self.root)
        self.assertEqual(parsed["session"]["id"], "agent-worker")
        self.assertEqual(parsed["session"]["parent_session_id"], "parent-session")
        self.assertTrue(parsed["session"]["is_subagent"])

    def test_collect_uses_configured_discovery_roots(self):
        session_dir = self.root / "sessions"
        session_dir.mkdir()
        file_path = session_dir / "s.jsonl"
        file_path.write_text(json.dumps({"cwd": str(self.root)}) + "\n", encoding="utf-8")
        with patch.dict(agents.AGENT_ROOTS, {"claude": session_dir}):
            output = agents.collect(self.root, agents=["claude"])
        self.assertEqual(len(output), 1)
        self.assertEqual(output[0]["session"]["id"], "s")


if __name__ == "__main__":
    unittest.main()
