import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import brief
import changeledger
import sessionlog
import storyline


class StorylineBriefTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data_patch = patch("store.DATA_DIR", Path(self.temp.name))
        self.data_patch.start()
        self.pid = "story-test"
        changeledger.ensure_tables(self.pid)
        con = sqlite3.connect(changeledger.store.sidecar_path(self.pid))
        try:
            con.execute(
                "INSERT INTO change_sets "
                "(id,project_id,kind,sha,branch,subject,file_count,unit_count,"
                "behavior_count,ingested_at,root) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                ("working:abc", self.pid, "working", "abc", "main", "local change",
                 1, 1, 1, 10, "."),
            )
            con.execute(
                "INSERT INTO change_units "
                "(id,change_set_id,project_id,file_path,stable_key,name,kind,qualified,"
                "change_type,behavior_changed,behavior_flags,delta,old_start,old_end,"
                "new_start,new_end,hunk_lines,old_fp,new_fp,precision,risk,risk_reasons,"
                "callers,routes,evidence) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("unit-1", "working:abc", self.pid, "src/app.py", "src/app.py|function|load",
                 "load", "function", "load", "callgraph", 1, '["callgraph"]',
                 "新增调用 fetch_user", 2, 4, 2, 4,
                 '[{"old_start":2,"new_start":2,"header":"@@ -2,3 +2,3 @@"}]',
                 "{}", "{}", "high", 1, "[]", 0, 0, '{"source":"working"}'),
            )
            con.commit()
        finally:
            con.close()

    def tearDown(self):
        self.data_patch.stop()
        self.temp.cleanup()

    def test_evidence_ids_are_content_stable_and_story_is_grounded(self):
        first = storyline.build_change(self.pid, {"root": "."}, "working:abc", "30s")
        second = storyline.build_change(self.pid, {"root": "."}, "working:abc", "30s")
        self.assertEqual(
            [item["id"] for item in first["evidence"]],
            [item["id"] for item in second["evidence"]],
        )
        self.assertTrue(all(sentence["evidence_ids"] for sentence in first["sentences"]))
        self.assertIn("fetch_user", first["summary"] + first["sentences"][1]["text"])
        self.assertTrue(first["sections"])
        self.assertEqual(first["evidence"][0]["label"], first["evidence"][0]["title"])

    def test_brief_caches_by_evidence_hash_and_tiers_validate(self):
        story = storyline.build_change(self.pid, {"root": "."}, "working:abc")
        first = brief.render_change(self.pid, story, tier="30s")
        cached = brief.render_change(self.pid, story, tier="30s")
        self.assertFalse(first["_cached"])
        self.assertTrue(cached["_cached"])
        self.assertTrue(first["markdown"].startswith("# 变更答辩卡（30s）"))
        self.assertEqual(first["confidence"], 1.0)
        self.assertEqual(first["tier_label"], "30 秒")
        self.assertTrue(first["sections"][0]["sentences"][0]["ev_ids"])
        self.assertEqual(first["evidence_hash"], first["_evidence_hash"])
        self.assertFalse(brief.is_stale(
            self.pid, "change", "working:abc", "30s", first["_evidence_hash"]
        ))
        with self.assertRaisesRegex(ValueError, "tier"):
            brief.render_change(self.pid, story, tier="unknown")

    def test_evidence_changes_invalidate_cache(self):
        story = storyline.build_change(self.pid, {"root": "."}, "working:abc")
        old = brief.render_change(self.pid, story, tier="3m")
        changed = {**story, "summary": "updated local facts"}
        new = brief.render_change(self.pid, changed, tier="3m")
        self.assertFalse(new["_cached"])
        self.assertNotEqual(old["_evidence_hash"], new["_evidence_hash"])

    def test_story_includes_local_session_attribution_evidence(self):
        sessionlog.ensure_tables(self.pid)
        con = changeledger.store.open_sidecar(self.pid)
        try:
            con.execute(
                "INSERT INTO unit_attribution "
                "(unit_id,project_id,change_set_id,verdict,confidence,agent,session_id,"
                "edit_id,reason,evidence,computed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                ("unit-1", self.pid, "working:abc", "ai", "high", "claude",
                 "claude:s1", "edit-1", "重放一致", "{}", 10),
            )
            con.commit()
        finally:
            con.close()
        story = storyline.build_change(self.pid, {"root": "."}, "working:abc")
        self.assertEqual(story["changes"][0]["attribution"]["verdict"], "ai")
        session_evidence = [item for item in story["evidence"] if item["type"] == "session"]
        self.assertEqual(session_evidence[0]["content"]["session_id"], "claude:s1")


if __name__ == "__main__":
    unittest.main()
