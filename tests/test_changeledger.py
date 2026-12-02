import subprocess
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import changeledger


class ChangeLedgerTests(unittest.TestCase):
    def test_parse_diff_extracts_hunk_ranges(self):
        diff = (
            "diff --git a/src/file.py b/src/file.py\n"
            "--- a/src/file.py\n+++ b/src/file.py\n"
            "@@ -4,2 +4,3 @@ def load():\n-old()\n+new()\n+return 1\n"
        )
        files = changeledger.parse_diff(diff)
        self.assertEqual(files[0]["file_path"], "src/file.py")
        self.assertEqual(files[0]["hunks"][0]["old_start"], 4)
        self.assertEqual(files[0]["hunks"][0]["old_count"], 2)
        self.assertEqual(files[0]["hunks"][0]["new_count"], 3)

    @unittest.skipUnless(subprocess.run(
        ["git", "--version"], capture_output=True).returncode == 0, "git is unavailable")
    def test_ingest_working_tree_saves_symbol_changes_idempotently(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "repo"
            root.mkdir()
            data = Path(temp) / "sidecar"
            with patch("store.DATA_DIR", data):
                subprocess.run(["git", "init", "-q"], cwd=root, check=True)
                subprocess.run(["git", "config", "user.email", "test@example.invalid"],
                               cwd=root, check=True)
                subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)
                source = root / "app.py"
                source.write_text(
                    "def load(value):\n    return fetch(value)\n", encoding="utf-8"
                )
                subprocess.run(["git", "add", "app.py"], cwd=root, check=True)
                subprocess.run(["git", "commit", "-qm", "base"], cwd=root, check=True)
                source.write_text(
                    "def load(value):\n    return fetch_one(value)\n", encoding="utf-8"
                )
                project = {"id": "ledger-test", "root": str(root)}

                first = changeledger.ingest("ledger-test", project)
                changes = changeledger.list_changes("ledger-test", set_id=first["set_id"])
                self.assertEqual(changes["total"], 1)
                item = changes["items"][0]
                self.assertEqual(item["file_path"], "app.py")
                self.assertEqual(item["change_type"], "callgraph")
                self.assertIn("fetch_one", item["delta"])
                history = changeledger.node_history(
                    "ledger-test", project, stable_key=item["stable_key"]
                )
                self.assertEqual(history["stable_key"], item["stable_key"])
                self.assertEqual(len(history["items"]), 1)
                self.assertEqual(history["items"][0]["id"], item["id"])
                graph_db = Path(temp) / "graph.db"
                con = sqlite3.connect(graph_db)
                try:
                    con.execute(
                        "CREATE TABLE nodes(id TEXT,file_path TEXT,qualified_name TEXT,"
                        "name TEXT,kind TEXT)"
                    )
                    con.execute(
                        "INSERT INTO nodes VALUES(?,?,?,?,?)",
                        ("node-1", "app.py", "load", "load", "function"),
                    )
                    con.commit()
                finally:
                    con.close()
                project["db"] = str(graph_db)
                by_node = changeledger.node_history(
                    "ledger-test", project, node_id="node-1"
                )
                self.assertEqual(by_node["stable_key"], item["stable_key"])
                self.assertEqual(by_node["node_id"], "node-1")
                again = changeledger.ingest("ledger-test", project)
                self.assertEqual(again["units"], 1)
                stored = changeledger.get_change("ledger-test", item["id"])
                enriched = {"node_id", "callers", "routes", "risk", "risk_reasons"}
                self.assertEqual(
                    {k: v for k, v in stored.items() if k not in enriched},
                    {k: v for k, v in item.items() if k not in enriched},
                )
                # 图索引可用后，变更单元应绑定节点并补影响指标
                self.assertEqual(stored["node_id"], "node-1")

                base = subprocess.run(
                    ["git", "rev-parse", "HEAD"], cwd=root, check=True,
                    capture_output=True, text=True,
                ).stdout.strip()
                source.write_text(
                    "def load(value):\n    return fetch_two(value)\n", encoding="utf-8"
                )
                subprocess.run(["git", "add", "app.py"], cwd=root, check=True)
                subprocess.run(["git", "commit", "-qm", "change call"], cwd=root, check=True)
                target = subprocess.run(
                    ["git", "rev-parse", "HEAD"], cwd=root, check=True,
                    capture_output=True, text=True,
                ).stdout.strip()

                committed = changeledger.ingest(
                    "ledger-test", project, scope="commit", ref=target
                )
                self.assertEqual(committed["units"], 1)
                ranged = changeledger.ingest(
                    "ledger-test", project, scope="range", ref=f"{base}..{target}"
                )
                self.assertEqual(ranged["units"], 1)
                self.assertEqual(ranged["sets"][0]["kind"], "range")
                listed = changeledger.list_sets("ledger-test")
                self.assertGreaterEqual(listed["total"], 3)
                self.assertIn("callgraph", listed["sets"][0]["types"])
                detail = changeledger.change_set_detail(
                    "ledger-test", committed["set_id"]
                )
                self.assertEqual(detail["stats"]["units"], 1)
                self.assertEqual(detail["files"][0]["units"][0]["change_type"], "callgraph")


if __name__ == "__main__":
    unittest.main()
