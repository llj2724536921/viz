import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import learn_bank
import learn_units


class LearnBankTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data_patch = patch("store.DATA_DIR", Path(self.temp.name))
        self.data_patch.start()
        self.pid = "bank-test"
        con = sqlite3.connect(learn_units.store.sidecar_path(self.pid))
        try:
            learn_units._ensure_tables(con)
            units = [
                {
                    "id": "u1", "project_id": self.pid, "ref_id": "n1", "kind": "function",
                    "layer": "A1", "title": "load_user", "role": "Loads a user",
                    "module": "src", "file_path": "src/user.py", "start_line": 1,
                    "end_line": 5, "level": "进阶", "noise": 0, "boiler": 0,
                    "steps": [{"no": 1, "text": "Validate user id", "line": 2},
                              {"no": 2, "text": "Fetch user data", "line": 3},
                              {"no": 3, "text": "Return user", "line": 4}],
                    "side_effects": [{"category": "database", "text": "save(user)", "line": 3}],
                    "inputs": [{"name": "user_id", "type": "str"}],
                    "outputs": {"type": "User", "summary": "Returns a user record",
                                "return_points": [{"expr": "return user", "line": 4}]},
                    "branches": [{"kind": "if", "text": "if user_id:", "line": 2}],
                    "deps": {"callers": [], "callees": [{"id": "n2", "title": "fetch_user"}]},
                    "concept_ids": [], "evidence": {"file_path": "src/user.py",
                        "start_line": 1, "end_line": 5,
                        "snippet": "def load_user(user_id):\n if user_id:\n return fetch_user(user_id)\n return user"},
                    "why_design": "", "alternatives": [], "pitfalls": [],
                    "content_hash": "h1", "built_at": 1,
                },
                {
                    "id": "u2", "project_id": self.pid, "ref_id": "n2", "kind": "function",
                    "layer": "A1", "title": "fetch_user", "role": "Fetches user from database",
                    "module": "src", "file_path": "src/user.py", "start_line": 7,
                    "end_line": 10, "level": "进阶", "noise": 0, "boiler": 0,
                    "steps": [{"no": 1, "text": "Query user table", "line": 8},
                              {"no": 2, "text": "Map user row", "line": 9},
                              {"no": 3, "text": "Return user row", "line": 10}],
                    "side_effects": [{"category": "network", "text": "fetch(url)", "line": 8}],
                    "inputs": [{"name": "user_id", "type": "str"}],
                    "outputs": {"type": "User", "summary": "Returns a user row",
                                "return_points": [{"expr": "return row", "line": 10}]},
                    "branches": [{"kind": "if", "text": "if row:", "line": 9}],
                    "deps": {"callers": [{"id": "n1", "title": "load_user"}], "callees": []},
                    "concept_ids": [], "evidence": {"file_path": "src/user.py",
                        "start_line": 7, "end_line": 10, "snippet": "def fetch_user(user_id):\n query(user_id)\n return row"},
                    "why_design": "", "alternatives": [], "pitfalls": [],
                    "content_hash": "h2", "built_at": 1,
                },
            ]
            for unit in units:
                con.execute(
                    "INSERT INTO learn_units(id,project_id,ref_id,kind,layer,title,role,module,"
                    "file_path,start_line,end_line,level,noise,boiler,steps,side_effects,inputs,"
                    "outputs,branches,deps,concept_ids,evidence,why_design,alternatives,pitfalls,"
                    "content_hash,built_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        unit["id"], unit["project_id"], unit["ref_id"], unit["kind"], unit["layer"],
                        unit["title"], unit["role"], unit["module"], unit["file_path"],
                        unit["start_line"], unit["end_line"], unit["level"], unit["noise"],
                        unit["boiler"], json.dumps(unit["steps"]),
                        json.dumps(unit["side_effects"]),
                        json.dumps(unit["inputs"]),
                        json.dumps(unit["outputs"]),
                        json.dumps(unit["branches"]),
                        json.dumps(unit["deps"]),
                        json.dumps(unit["concept_ids"]),
                        json.dumps(unit["evidence"]), unit["why_design"],
                        json.dumps(unit["alternatives"]),
                        json.dumps(unit["pitfalls"]), unit["content_hash"],
                        unit["built_at"],
                    ),
                )
            con.commit()
        finally:
            con.close()

    def tearDown(self):
        self.data_patch.stop()
        self.temp.cleanup()

    def test_build_generates_repeatable_grounded_questions_and_health(self):
        first = learn_bank.build(self.pid)
        questions = learn_bank.list_questions(self.pid, limit=1000)
        self.assertEqual(first["total"], questions["total"])
        self.assertGreater(first["total"], 0)
        self.assertTrue({"role", "flow_order", "data_flow", "branch",
                         "side_effect", "call_chain", "counterfactual",
                         "code_cloze"} <= set(first["by_type"]))
        for item in questions["items"]:
            self.assertEqual(len(item["options"]), len(item["option_analysis"]))
            self.assertGreaterEqual(len(item["options"]), 2)
            correct = item["option_analysis"][item["answer"]]
            self.assertEqual(correct["verdict"], "correct")
            self.assertTrue(correct["evidence"]["file_path"])
            for analysis in item["option_analysis"]:
                self.assertTrue(analysis["evidence"]["file_path"])
        second = learn_bank.build(self.pid)
        self.assertEqual(second["total"], first["total"])
        rebuilt = learn_bank.list_questions(self.pid, limit=1000)["items"]
        without_build_time = lambda items: [
            {key: value for key, value in item.items() if key != "built_at"}
            for item in items
        ]
        self.assertEqual(without_build_time(rebuilt), without_build_time(questions["items"]))
        health = learn_bank.health(self.pid)
        self.assertEqual(health["bank"]["total"], first["total"])
        self.assertTrue(any(item["qtype"] == "root_cause" and item["dormant"]
                            for item in health["by_type"]))

    def test_question_lookup_and_type_filter(self):
        learn_bank.build(self.pid)
        question = learn_bank.list_questions(self.pid, qtype="role", limit=1)["items"][0]
        self.assertEqual(learn_bank.question(self.pid, question["id"])["id"], question["id"])
        self.assertEqual(learn_bank.question_detail(self.pid, question["id"])["id"], question["id"])
        self.assertIsNone(learn_bank.question(self.pid, "missing"))
        self.assertEqual(learn_bank.list_questions(self.pid, qtype="role")["total"], 1)
        self.assertEqual(learn_bank.unit_counts(self.pid)["u1"], 4)
        self.assertTrue(learn_bank.is_built(self.pid))

    def test_quiz_bank_is_physical_table_with_documented_columns(self):
        learn_bank.build(self.pid)
        con = sqlite3.connect(learn_units.store.sidecar_path(self.pid))
        try:
            tables = {row[0] for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )}
            views = {row[0] for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type='view'"
            )}
            self.assertIn("quiz_bank", tables)
            self.assertNotIn("learn_bank", tables)
            self.assertNotIn("quiz_bank", views)
            columns = {row[1] for row in con.execute("PRAGMA table_info(quiz_bank)")}
            self.assertTrue({"id", "project_id", "unit_id", "concept_id", "qtype",
                             "content_hash", "created_at"} <= columns)
            row = con.execute(
                "SELECT concept_id,content_hash,created_at FROM quiz_bank LIMIT 1"
            ).fetchone()
            self.assertIsNotNone(row[1])
            self.assertIsNotNone(row[2])
        finally:
            con.close()

    def test_old_learn_bank_table_is_migrated_with_rows(self):
        con = sqlite3.connect(learn_units.store.sidecar_path(self.pid))
        try:
            con.execute(
                "CREATE TABLE learn_bank(id TEXT PRIMARY KEY,project_id TEXT,unit_id TEXT,"
                "unit_title TEXT,qtype TEXT,stem TEXT,options TEXT,answer INTEGER,"
                "option_analysis TEXT,rationale TEXT,misconception TEXT,evidence TEXT,"
                "difficulty REAL,p_value REAL,n_attempts INTEGER,template_ver INTEGER,"
                "built_at INTEGER)"
            )
            con.execute(
                "INSERT INTO learn_bank VALUES('old-q','bank-test','u1','title','role','stem',"
                "'[]',0,'[]','why','','{}',1.0,0.5,2,1,123)"
            )
            con.commit()
        finally:
            con.close()
        learn_bank.ensure_tables(self.pid)
        con = sqlite3.connect(learn_units.store.sidecar_path(self.pid))
        try:
            row = con.execute(
                "SELECT id,unit_id,p_value,n_attempts,created_at FROM quiz_bank"
            ).fetchone()
            tables = {item[0] for item in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )}
        finally:
            con.close()
        self.assertEqual(row[:4], ("old-q", "u1", 0.5, 2))
        self.assertEqual(row[4], 123)
        self.assertIn("quiz_bank", tables)
        self.assertNotIn("learn_bank", tables)

    def test_quality_helpers_reject_shell_branches_and_annotations(self):
        self.assertTrue(learn_bank._is_cond_branch({"kind": "if", "text": "if user_id:"}))
        self.assertFalse(learn_bank._is_cond_branch({"kind": "else", "text": "} else {"}))
        self.assertFalse(learn_bank._is_cond_branch(
            {"kind": "catch", "text": "} catch (Exception e) {"}
        ))
        self.assertFalse(learn_bank._code_line_ok("@Override"))
        self.assertFalse(learn_bank._code_line_ok("import os"))
        self.assertTrue(learn_bank._code_line_ok("return fetch_user(user_id)"))
        self.assertEqual(learn_bank._difficulty("入门", 0), 1.0)
        self.assertEqual(learn_bank._difficulty("深入", 5), 3.5)
        self.assertEqual(learn_bank._difficulty("未知", 0), 2.0)

    def test_rebuild_preserves_attempt_stats_and_include_boiler_option(self):
        learn_bank.build(self.pid)
        question = learn_bank.list_questions(self.pid, limit=1)["items"][0]
        con = sqlite3.connect(learn_units.store.sidecar_path(self.pid))
        try:
            con.execute(
                "UPDATE quiz_bank SET p_value=0.75,n_attempts=3 WHERE project_id=? AND id=?",
                (self.pid, question["id"]),
            )
            con.execute(
                "INSERT INTO learn_units(id,project_id,ref_id,kind,layer,title,role,module,"
                "file_path,start_line,end_line,level,noise,boiler,steps,side_effects,inputs,"
                "outputs,branches,deps,concept_ids,evidence,why_design,alternatives,pitfalls,"
                "content_hash,built_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "u3", self.pid, "n3", "function", "A1", "boiler unit", "Boiler role",
                    "src", "src/boiler.py", 1, 3, "入门", 0, 1, "[]", "[]", "[]", "{}",
                    "[]", "{}", "[]",
                    json.dumps({"file_path": "src/boiler.py", "start_line": 1,
                                "end_line": 3, "snippet": "def boiler(): pass"}),
                    "", "[]", "[]", "h3", 1,
                ),
            )
            con.commit()
        finally:
            con.close()

        default = learn_bank.build(self.pid)
        self.assertFalse(any(q["unit_id"] == "u3"
                             for q in learn_bank.list_questions(self.pid, limit=1000)["items"]))
        preserved = learn_bank.question_detail(self.pid, question["id"])
        self.assertEqual(preserved["p_value"], 0.75)
        self.assertEqual(preserved["n_attempts"], 3)

        with_boiler = learn_bank.build(self.pid, include_boiler=True)
        self.assertGreater(with_boiler["units"], default["units"])
        self.assertTrue(any(q["unit_id"] == "u3"
                            for q in learn_bank.list_questions(self.pid, limit=1000)["items"]))

    def test_build_filters_by_kind_and_qtypes(self):
        result = learn_bank.build(self.pid, kinds=["function"], qtypes=["role"])
        self.assertTrue(result["total"] > 0)
        questions = learn_bank.list_questions(self.pid, limit=1000)["items"]
        self.assertTrue(all(item["qtype"] == "role" for item in questions))
        with self.assertRaisesRegex(ValueError, "不支持的题型"):
            learn_bank.build(self.pid, qtypes=["not-a-type"])


if __name__ == "__main__":
    unittest.main()
