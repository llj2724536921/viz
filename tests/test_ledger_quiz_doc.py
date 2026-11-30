import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import changeledger
import ledgerdoc
import quiz


class LedgerQuizDocTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data_patch = patch("store.DATA_DIR", Path(self.temp.name))
        self.data_patch.start()
        self.pid = "quiz-doc-test"
        changeledger.ensure_tables(self.pid)
        con = sqlite3.connect(changeledger.store.sidecar_path(self.pid))
        try:
            con.execute(
                "INSERT INTO change_sets "
                "(id,project_id,kind,sha,branch,subject,file_count,unit_count,"
                "behavior_count,ingested_at,root) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                ("commit:abc", self.pid, "commit", "abc", "main", "improve loading",
                 1, 1, 1, 10, "."),
            )
            con.execute(
                "INSERT INTO change_units "
                "(id,change_set_id,project_id,file_path,stable_key,name,kind,qualified,"
                "change_type,behavior_changed,behavior_flags,delta,old_start,old_end,"
                "new_start,new_end,hunk_lines,old_fp,new_fp,precision,risk,risk_reasons,"
                "callers,routes,evidence) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("unit-1", "commit:abc", self.pid, "src/app.py", "src/app.py|function|load",
                 "load", "function", "load", "callgraph", 1, '["callgraph"]',
                 "新增调用 fetch_user", 2, 4, 2, 4, "[]", "{}", "{}",
                 "high", 1, "[]", 0, 0, '{"source":"commit"}'),
            )
            con.commit()
        finally:
            con.close()

    def tearDown(self):
        self.data_patch.stop()
        self.temp.cleanup()

    def test_quiz_rotates_types_and_grades_from_server_side_answer(self):
        first = quiz.build_quiz(self.pid, "commit:abc", count=7, seed=4)
        second = quiz.build_quiz(self.pid, "commit:abc", count=7, seed=4)
        self.assertEqual(first, second)
        self.assertEqual({item["kind"] for item in first["questions"]}, set(quiz.TYPES))
        question = first["questions"][0]
        wrong = (question["answer"] + 1) % len(question["options"])
        result = quiz.grade(self.pid, "commit:abc", question["id"], wrong)
        self.assertFalse(result["correct"])
        correct = quiz.grade(
            self.pid, "commit:abc", question["id"], question["answer"]
        )
        self.assertTrue(correct["correct"])
        self.assertEqual(quiz.progress(self.pid, "commit:abc")["answered"], 1)

    def test_export_contains_six_chapters_and_explicit_unrun_sections(self):
        result = ledgerdoc.build(
            self.pid, {"root": "."}, "commit:abc", include_brief=True, include_quiz=True,
        )
        for heading in ("变更摘要", "改了什么", "变更归属", "影响面",
                        "验证", "证据索引", "答辩卡", "自测"):
            self.assertIn(f"## {heading}", result["markdown"])
        self.assertIn("未执行受影响测试", result["markdown"])
        self.assertIn("尚不可判定", result["markdown"])
        self.assertIn("参考答案", result["markdown"])
        self.assertTrue(ledgerdoc.filename("commit:abc", "change report").endswith(".md"))

    def test_export_rejects_unknown_chapter(self):
        with self.assertRaisesRegex(ValueError, "章节"):
            ledgerdoc.build(self.pid, {"root": "."}, "commit:abc", sections=["missing"])


if __name__ == "__main__":
    unittest.main()
