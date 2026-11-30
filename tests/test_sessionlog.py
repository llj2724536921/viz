import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import agents
import sessionlog
import store
import changeledger


class SessionLogTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.project_root = self.root / "project"
        self.project_root.mkdir()
        self.data_patch = patch("store.DATA_DIR", self.root / "sidecar")
        self.data_patch.start()
        self.project = {"id": "session-test", "root": str(self.project_root)}

    def tearDown(self):
        self.data_patch.stop()
        self.temp.cleanup()

    def test_ingest_is_incremental_and_detail_retrieves_turns_and_edits(self):
        target = self.project_root / "app.py"
        target.write_text("before\n", encoding="utf-8")
        session_path = self.root / "claude.jsonl"
        session_path.write_text("\n".join([
            json.dumps({"cwd": str(self.project_root), "timestamp": 1700000000,
                        "message": {"role": "user", "content": "Update app"}}),
            json.dumps({"message": {"role": "assistant", "content": [
                {"type": "tool_use", "name": "Edit",
                 "input": {"file_path": str(target), "old_string": "before",
                           "new_string": "after"}},
            ]}}),
        ]) + "\n", encoding="utf-8")
        parsed = agents.parse_claude(session_path, self.project_root)
        with patch("sessionlog.agents.discover_file", return_value=[session_path]), \
             patch("sessionlog.agents.parse_file", return_value=parsed) as parse:
            first = sessionlog.ingest("session-test", self.project, agents_list=["claude"])
            second = sessionlog.ingest("session-test", self.project, agents_list=["claude"])
        self.assertEqual(first["sessions"], 1)
        self.assertEqual(second["sessions"], 0)
        self.assertEqual(second["skipped"], 1)
        parse.assert_called_once_with("claude", str(session_path), str(self.project_root))
        self.assertEqual(first["summary"]["edits"], 1)
        detail = sessionlog.session_detail("session-test", "claude:claude")
        self.assertEqual(detail["turns"][0]["text"], "Update app")
        self.assertEqual(json.loads(detail["turns"][1]["tools"]), ["Edit"])
        self.assertEqual(detail["edits"][0]["rel_path"], "app.py")
        self.assertEqual(detail["edits"][0]["turn_id"], detail["turns"][1]["id"])
        timeline = sessionlog.timeline("session-test")
        self.assertEqual(timeline[0]["rel_path"], "app.py")

    def test_force_reingest_updates_summary_without_double_counting_sessions(self):
        parsed = {
            "session": {"id": "sid", "agent": "codex", "path": str(self.root / "codex.jsonl"),
                        "cwd": str(self.project_root)},
            "turns": [{"role": "user", "text": "one"}],
            "edits": [],
        }
        path = Path(parsed["session"]["path"])
        path.write_text("{}\n", encoding="utf-8")
        with patch("sessionlog.agents.discover_file", return_value=[path]), \
             patch("sessionlog.agents.parse_file", return_value=parsed):
            sessionlog.ingest("session-test", self.project, agents_list=["codex"])
            sessionlog.ingest("session-test", self.project, force=True,
                              agents_list=["codex"])
        summary = sessionlog.sessions_summary("session-test")
        self.assertEqual(summary["sessions"], 1)
        self.assertEqual(summary["edits"], 0)

    def test_symbol_attribution_distinguishes_ai_mixed_human_and_unknown(self):
        sessionlog.ensure_tables("session-test")

        def add_edit(edit_id, old, new, kind="edit"):
            con = store.open_sidecar("session-test")
            try:
                con.execute(
                    "INSERT INTO ai_edits "
                    "(id,session_id,project_id,agent,tool,rel_path,old_string,new_string,kind) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    (edit_id, "claude:sid", "session-test", "claude", "Edit",
                     "app.py", old, new, kind),
                )
                con.commit()
            finally:
                con.close()

        unit = {"file_path": "app.py"}
        add_edit("ai", "before", "after")
        ai = sessionlog.attribute_unit(
            "session-test", self.project, "set", unit, "before", "after"
        )
        self.assertEqual((ai["verdict"], ai["confidence"]), ("ai", "high"))

        add_edit("mixed", "before", "AI version")
        mixed = sessionlog.attribute_unit(
            "session-test", self.project, "set", unit, "before", "final version"
        )
        self.assertEqual(mixed["verdict"], "mixed")

        human = sessionlog.attribute_unit(
            "session-test", self.project, "set", unit, "old", "new",
            session_covered=True, replayed="old",
        )
        self.assertEqual(human["verdict"], "human")
        unknown = sessionlog.attribute_unit(
            "session-test", self.project, "set", unit, "old", "new",
            session_covered=False, replayed="old",
        )
        self.assertEqual(unknown["verdict"], "unknown")

        add_edit("hash", None, None, "attributed_hash")
        cursor = sessionlog.attribute_unit(
            "session-test", self.project, "set", unit, "old", "new"
        )
        self.assertEqual((cursor["verdict"], cursor["confidence"]), ("ai", "low"))

    def test_attribution_isolated_to_changed_symbol_within_same_file(self):
        sessionlog.ensure_tables("session-test")
        old_text = (
            "def first():\n    return 'old'\n\n"
            "def second():\n    return 'unchanged'\n"
        )
        new_text = (
            "def first():\n    return 'ai'\n\n"
            "def second():\n    return 'human'\n"
        )
        edit_old = "def first():\n    return 'old'"
        edit_new = "def first():\n    return 'ai'"
        con = store.open_sidecar("session-test")
        try:
            con.execute(
                "INSERT INTO ai_edits "
                "(id,session_id,project_id,agent,tool,rel_path,old_string,new_string,kind) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                ("split-edit", "claude:split", "session-test", "claude", "Edit",
                 "split.py", edit_old, edit_new, "edit"),
            )
            con.commit()
        finally:
            con.close()
        first = sessionlog.attribute_unit(
            "session-test", self.project, "set",
            {"file_path": "split.py", "stable_key": "split.py|function|first",
             "old_start": 1, "old_end": 2, "new_start": 1, "new_end": 2},
            old_text, new_text, session_covered=True,
        )
        second = sessionlog.attribute_unit(
            "session-test", self.project, "set",
            {"file_path": "split.py", "stable_key": "split.py|function|second",
             "old_start": 4, "old_end": 5, "new_start": 4, "new_end": 5},
            old_text, new_text, session_covered=True,
        )
        self.assertEqual(first["verdict"], "ai")
        self.assertEqual(second["verdict"], "human")

    @unittest.skipUnless(
        subprocess.run(["git", "--version"], capture_output=True).returncode == 0,
        "git is unavailable",
    )
    def test_commit_ingest_persists_symbol_level_session_attribution(self):
        subprocess.run(["git", "init", "-q"], cwd=self.project_root, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.invalid"],
                       cwd=self.project_root, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=self.project_root, check=True)
        source = self.project_root / "app.py"
        old_text = "def load():\n    return 1\n"
        new_text = "def load():\n    return 2\n"
        source.write_text(old_text, encoding="utf-8")
        subprocess.run(["git", "add", "app.py"], cwd=self.project_root, check=True)
        subprocess.run(["git", "commit", "-qm", "base"], cwd=self.project_root, check=True)
        base = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=self.project_root, check=True,
            capture_output=True, text=True,
        ).stdout.strip()
        _, base_time, _ = changeledger._commit_metadata(str(self.project_root), base)
        parsed = {
            "session": {"id": "sid", "agent": "claude", "path": "",
                        "cwd": str(self.project_root), "started_at": base_time},
            "turns": [{"role": "user", "text": "Change load", "ts": base_time}],
            "edits": [{
                "id": "edit-1", "agent": "claude", "kind": "edit", "file_path": "app.py",
                "old": "return 1", "new": "return 2", "ts": base_time,
            }],
        }
        sessionlog._save_session("session-test", self.project, parsed)
        source.write_text(new_text, encoding="utf-8")
        subprocess.run(["git", "add", "app.py"], cwd=self.project_root, check=True)
        subprocess.run(["git", "commit", "-qm", "update load"], cwd=self.project_root, check=True)
        target = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=self.project_root, check=True,
            capture_output=True, text=True,
        ).stdout.strip()
        ingested = changeledger.ingest(
            "session-test", self.project, scope="commit", ref=target
        )
        events = sessionlog.timeline_events("session-test")
        self.assertIn("commit", {item["type"] for item in events})
        self.assertIn("session", {item["type"] for item in events})
        attribution = sessionlog.attribute_change(
            "session-test", self.project, ingested["set_id"]
        )
        self.assertEqual(attribution["ai"], 1)
        persisted = sessionlog.attribution_for_set(
            "session-test", ingested["set_id"]
        )
        record = next(iter(persisted.values()))
        self.assertEqual(record["verdict"], "ai")
        self.assertEqual(record["session_id"], "claude:sid")


if __name__ == "__main__":
    unittest.main()
