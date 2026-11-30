import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import learn_bank
import learn_session
import learn_units


class LearnSessionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data_patch = patch("store.DATA_DIR", Path(self.temp.name))
        self.data_patch.start()
        self.pid = "session-test"
        con = sqlite3.connect(learn_units.store.sidecar_path(self.pid))
        try:
            learn_units._ensure_tables(con)
            learn_bank._ensure_tables(con)
            unit_values = (
                "u1", self.pid, "ref1", "function", "A1", "unit one", "Loads data",
                "src", "app.py", 1, 5, "进阶", 0, 0,
                json.dumps([{"no": 1, "text": "load data", "line": 2}]),
                "[]", "[]", "{}", "[]", "{}", "[]",
                json.dumps({"file_path": "app.py", "start_line": 1, "end_line": 5,
                            "snippet": "def load(): return data"}),
                "", "[]", "[]", "hash", 1,
            )
            con.execute(
                "INSERT INTO learn_units(id,project_id,ref_id,kind,layer,title,role,module,"
                "file_path,start_line,end_line,level,noise,boiler,steps,side_effects,inputs,"
                "outputs,branches,deps,concept_ids,evidence,why_design,alternatives,pitfalls,"
                "content_hash,built_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                unit_values,
            )
            for index in range(8):
                qid = f"q{index}"
                options = [f"correct {index}", "wrong A", "wrong B", "wrong C"]
                analyses = [
                    {"idx": idx, "verdict": "correct" if idx == 0 else "distractor",
                     "why": "evidence", "evidence": {"file_path": "app.py", "line": idx + 1},
                     "belongs_to": "unit one"}
                    for idx in range(4)
                ]
                con.execute(
                    "INSERT INTO quiz_bank(id,project_id,unit_id,unit_title,qtype,stem,options,"
                    "answer,option_analysis,rationale,misconception,evidence,difficulty,p_value,"
                    "n_attempts,template_ver,built_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        qid, self.pid, "u1", "unit one", "role", f"question {index}",
                        json.dumps(options), 0, json.dumps(analyses), "rationale", "",
                        json.dumps({"file_path": "app.py", "line": 1}), 0.4, None, 0, 1, 1,
                    ),
                )
            con.commit()
        finally:
            con.close()

    def tearDown(self):
        self.data_patch.stop()
        self.temp.cleanup()

    def test_session_hides_answers_resumes_and_reinserts_wrong_item(self):
        started = learn_session.start_session(self.pid, n=6, seed=10, mode="new")
        self.assertEqual(len(started["plan"]), 6)
        self.assertNotIn("answer", started["plan"][0])
        self.assertNotIn("option_analysis", started["plan"][0])
        resumed = learn_session.start_session(self.pid, n=6, seed=10, mode="new")
        self.assertTrue(resumed["resumed"])
        self.assertEqual(resumed["plan"], started["plan"])
        resumed_without_seed = learn_session.start_session(self.pid, n=6, mode="new")
        self.assertTrue(resumed_without_seed["resumed"])
        self.assertEqual(resumed_without_seed["session_id"], started["session_id"])

        first = started["plan"][0]
        question = learn_bank.question(self.pid, first["qid"])
        _, expected, _ = learn_session._shuffle_options(question, started["session_id"], 1)
        wrong_pick = (expected + 1) % len(first["options"])
        answer = learn_session.answer(
            self.pid, started["session_id"], first["qid"], picked=wrong_pick,
        )
        self.assertFalse(answer["correct"])
        self.assertIn("insert", answer)
        session = learn_session.get_session(self.pid, started["session_id"])
        self.assertGreaterEqual(len(session["plan"]), 7)
        self.assertIn(f'{first["qid"]}|1', session["answered"])
        repeated = next(item for item in session["plan"] if item["qid"] == first["qid"]
                        and item["occurrence"] == 2)
        _, expected_again, _ = learn_session._shuffle_options(question, started["session_id"], 2)
        self.assertNotEqual(first["options"], repeated["options"])
        correct_answer = learn_session.answer(
            self.pid, started["session_id"], first["qid"], occurrence=2,
            picked=expected_again,
        )
        self.assertTrue(correct_answer["correct"])
        wrong = learn_session.wrongbook(self.pid)
        self.assertEqual(wrong["summary"]["active"], 1)
        self.assertEqual(wrong["items"][0]["passed"], 1)
        self.assertEqual(learn_session.practice_stats(self.pid)["answered"], 2)
        self.assertEqual(
            learn_session.answer(self.pid, started["session_id"], first["qid"],
                                 occurrence=2, picked=expected_again),
            correct_answer,
        )

    def test_quiz_attempts2_is_physical_table_with_documented_columns(self):
        learn_session.ensure_tables(self.pid)
        con = sqlite3.connect(learn_units.store.sidecar_path(self.pid))
        try:
            tables = {row[0] for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )}
            views = {row[0] for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type='view'"
            )}
            self.assertIn("quiz_attempts2", tables)
            self.assertNotIn("learn_answers", tables)
            self.assertNotIn("quiz_attempts2", views)
            columns = {row[1] for row in con.execute("PRAGMA table_info(quiz_attempts2)")}
            self.assertTrue({"id", "unit_id", "qtype", "seq", "mode"} <= columns)
        finally:
            con.close()

    def test_old_learn_answers_table_is_migrated_with_rows(self):
        con = sqlite3.connect(learn_units.store.sidecar_path(self.pid))
        try:
            con.execute(
                "CREATE TABLE learn_answers(attempt_id TEXT PRIMARY KEY,project_id TEXT,"
                "session_id TEXT,question_id TEXT,occurrence INTEGER,picked INTEGER,"
                "correct INTEGER,latency_ms INTEGER,at INTEGER)"
            )
            con.execute(
                "INSERT INTO learn_answers VALUES('a1','session-test','ls1','q0',2,1,1,30,99)"
            )
            con.commit()
        finally:
            con.close()
        learn_session.ensure_tables(self.pid)
        con = sqlite3.connect(learn_units.store.sidecar_path(self.pid))
        try:
            row = con.execute(
                "SELECT id,seq,picked,correct,latency_ms,at,unit_id,qtype,mode "
                "FROM quiz_attempts2"
            ).fetchone()
            tables = {item[0] for item in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )}
        finally:
            con.close()
        self.assertEqual(row[:6], ("a1", 2, 1, 1, 30, 99))
        self.assertIn("quiz_attempts2", tables)
        self.assertNotIn("learn_answers", tables)

    def test_finish_marks_session_finished_and_is_idempotent(self):
        started = learn_session.start_session(self.pid, n=2, seed=7, mode="new")
        first = learn_session.finish(self.pid, started["session_id"])
        self.assertEqual(first["session_id"], started["session_id"])
        self.assertEqual(first["state"], "finished")
        self.assertEqual(first["total"], 2)
        self.assertEqual(first["answered"], 0)
        self.assertEqual(first["wrong"], 0)
        self.assertGreater(first["finished_at"], 0)
        session = learn_session.session_get(self.pid, started["session_id"])
        self.assertEqual(session["state"], "finished")
        again = learn_session.finish(self.pid, started["session_id"])
        self.assertEqual(again["finished_at"], first["finished_at"])

    def test_wrongbook_reset_requires_scope_and_can_clear_all(self):
        with self.assertRaisesRegex(ValueError, "question_id"):
            learn_session.reset_wrongbook(self.pid)
        learn_session.start_session(self.pid, n=1, mode="new", seed=1)
        result = learn_session.reset_wrongbook(self.pid, all_=True)
        self.assertEqual(result, {"all": "all", "removed": 0})

    def test_mixed_session_does_not_duplicate_wrong_question_and_wrong_mode_requires_due_items(self):
        con = sqlite3.connect(learn_units.store.sidecar_path(self.pid))
        try:
            learn_session._ensure_tables(con)
            con.execute(
                "INSERT INTO wrong_book(project_id,question_id,wrong_count,passed,rep_target,"
                "box,next_due,status,last_at,in_session_reinserted) "
                "VALUES(?, 'q0', 1, 0, 3, 1, 0, 'active', 0, 0)",
                (self.pid,),
            )
            con.commit()
        finally:
            con.close()

        mixed = learn_session.start_session(
            self.pid, n=4, mode="mixed", seed=3, question_ids=["q0"]
        )
        self.assertEqual(len(mixed["plan"]), 1)
        self.assertEqual(mixed["plan"][0]["qid"], "q0")
        self.assertEqual(mixed["plan"][0]["origin"], "wrong")
        learn_session.reset_wrongbook(self.pid, all_=True)

        with self.assertRaisesRegex(ValueError, "没有到期错题"):
            learn_session.start_session(self.pid, n=4, mode="wrong", seed=4)


if __name__ == "__main__":
    unittest.main()
