import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import llm


class LlmBatchTests(unittest.TestCase):
    def test_candidates_filter_noise_and_order_kinds(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "graph.db"
            con = sqlite3.connect(db)
            try:
                con.execute(
                    "CREATE TABLE nodes(id TEXT,kind TEXT,name TEXT,file_path TEXT,start_line INTEGER)"
                )
                con.executemany("INSERT INTO nodes VALUES(?,?,?,?,?)", [
                    ("m", "method", "save", "src/a.py", 4),
                    ("f", "function", "run", "src/b.py", 2),
                    ("n", "function", "x", "node_modules/x.js", 1),
                    ("r", "route", "GET /items", "src/api.py", 1),
                    ("v", "variable", "v", "src/a.py", 9),
                ])
                con.commit()
            finally:
                con.close()
            rows = llm.candidates("demo", str(db))
        self.assertEqual([row["id"] for row in rows], ["r", "f", "m"])

    def test_summarize_all_counts_done_skipped_failed(self):
        items = [{"id": "a", "name": "A"}, {"id": "b", "name": "B"}, {"id": "c", "name": "C"}]
        results = {
            "a": {"summary": "ok", "cached": False},
            "b": {"summary": "cached", "cached": True},
            "c": {"error": "boom"},
        }
        progress, done = [], []
        def fake_summarize(pid, node, force=False):
            return results[node["id"]]

        with patch("llm.candidates", return_value=items), \
             patch("llm.detail_analyze", side_effect=lambda project, node_id: {"id": node_id}), \
             patch("llm.summarize", side_effect=fake_summarize):
            result = llm.summarize_all(
                {"id": "demo", "db": "unused"}, workers=1,
                on_progress=progress.append, on_done=done.append,
            )
        self.assertEqual((result["done"], result["skipped"], result["failed"]), (1, 1, 1))
        self.assertEqual(result["total"], 3)
        self.assertFalse(result["running"])
        self.assertEqual(result["errors"][0]["id"], "c")
        self.assertTrue(progress)
        self.assertEqual(done[-1]["done"], 1)

    def test_batch_status_idle_and_stop(self):
        self.assertFalse(llm.batch_status("missing")["running"])
        self.assertFalse(llm.stop_batch("missing"))


if __name__ == "__main__":
    unittest.main()
