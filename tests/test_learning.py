import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import concepts
import learning


class LearningTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temp.name)
        self.data_patch = patch("store.DATA_DIR", self.data_dir)
        self.data_patch.start()
        self.pid = "learning-test"
        db = sqlite3.connect(self.data_dir / f"{self.pid}.idx.sqlite")
        try:
            db.execute(
                "CREATE TABLE annotations(cache_key TEXT PRIMARY KEY,project_id TEXT,node_id TEXT,"
                "view_kind TEXT,depth INTEGER,payload TEXT,created_at INTEGER)"
            )
            samples = [
                ("HTTP", "L1", "协议基础", [], "handler"),
                ("API", "L2", "项目接口调用", ["HTTP"], "request"),
            ]
            for index, (name, level, explanation, prerequisites, node) in enumerate(samples):
                payload = {"knowledge": [{
                    "name": name, "category": "基础", "level": level,
                    "one_liner": explanation, "why": f"why {name}",
                    "how_in_project": f"how {name}", "pitfall": f"pitfall {name}",
                    "prerequisites": prerequisites, "related": [],
                    "code_refs": [{"node": node, "file_path": "src/api.py",
                                   "line": index + 10, "note": name}],
                }]}
                db.execute(
                    "INSERT INTO annotations VALUES(?,?,?,?,?,?,?)",
                    (f"key-{index}", self.pid, f"flow-{index}", "flow", 2,
                     json.dumps(payload, ensure_ascii=False), index + 100),
                )
            db.commit()
        finally:
            db.close()
        with patch("concepts.llm._load_knowledge_nodes", return_value=[]):
            concepts.rebuild(self.pid)

    def tearDown(self):
        self.data_patch.stop()
        self.temp.cleanup()

    def test_concept_learning_path_orders_prerequisites_in_stages(self):
        path = learning.learning_path(self.pid, mode="concept")
        self.assertEqual(path["mode"], "concept")
        self.assertEqual(len(path["stages"]), 2)
        self.assertEqual(path["stages"][0]["items"][0]["name"], "HTTP")
        self.assertEqual(path["stages"][1]["items"][0]["requires"], ["http"])
        self.assertEqual(path["next"]["id"], "http")

    def test_quiz_is_repeatable_for_seed_and_has_answered_option(self):
        first = learning.build_quiz(self.pid, count=4, types=learning.QUIZ_TYPES, seed=13)
        second = learning.build_quiz(self.pid, count=4, types=learning.QUIZ_TYPES, seed=13)
        self.assertEqual(first, second)
        self.assertEqual(len(first["questions"]), 4)
        for question in first["questions"]:
            self.assertGreaterEqual(question["answer"], 0)
            self.assertLess(question["answer"], len(question["options"]))
            chosen = question["options"][question["answer"]]
            if question["kind"] == "prerequisite":
                self.assertEqual(chosen, "HTTP" if question["concept_id"] == "api"
                                 else "无前置概念")
            elif question["kind"] == "anchor":
                self.assertEqual(chosen, "handler" if question["concept_id"] == "http" else "request")

    def test_sm2_schedule_and_review_history(self):
        state = learning.review_grade(self.pid, "http", 1)
        self.assertEqual(state["interval_days"], 0)
        self.assertEqual(state["lapses"], 1)
        state = learning.review_grade(self.pid, "http", 5)
        self.assertEqual(state["interval_days"], 1)
        self.assertEqual(state["reps"], 1)
        self.assertEqual(state["status"], "learning")
        history = learning.review_history(self.pid)
        self.assertEqual([row["grade"] for row in history], [5, 1])
        queue = learning.review_queue(self.pid, include_new=False)
        self.assertEqual(queue["stats"]["learning"], 1)

    def test_grade_rejects_unsupported_score(self):
        with self.assertRaisesRegex(ValueError, "grade"):
            learning.review_grade(self.pid, "http", 2)

    def test_quiz_rejects_unknown_question_types(self):
        with self.assertRaisesRegex(ValueError, "不支持的题型"):
            learning.build_quiz(self.pid, types=["unknown"])

    def test_grade_rejects_non_integer_values(self):
        with self.assertRaisesRegex(ValueError, "grade"):
            learning.review_grade(self.pid, "http", 3.5)


if __name__ == "__main__":
    unittest.main()
