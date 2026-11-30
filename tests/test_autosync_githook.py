import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import autosync
import githook


class AutoSyncHookTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data_patch = patch("store.DATA_DIR", Path(self.temp.name) / "data")
        self.data_patch.start()

    def tearDown(self):
        self.data_patch.stop()
        self.temp.cleanup()

    def test_queue_deduplicates_and_drops_poison_after_three_failures(self):
        autosync.enqueue("proj-a", "post-commit", "abcd1234", "/project")
        first = autosync.consume("proj-a", lambda _: {"ok": True}, limit=5)
        self.assertEqual(first["consumed"], 1)

        autosync.enqueue("proj-a", "post-merge", "ef12", "/project")
        for expected_try in (1, 2):
            result = autosync.consume(
                "proj-a", lambda _: (_ for _ in ()).throw(RuntimeError("temporary")),
                limit=5,
            )
            self.assertEqual(result["results"][0]["tries"], expected_try)
        dropped = autosync.consume(
            "proj-a", lambda _: (_ for _ in ()).throw(RuntimeError("poison")),
            limit=5,
        )
        self.assertEqual(dropped["results"][0]["status"], "dropped")
        self.assertEqual(autosync.status("proj-a")["pending"], 0)

    def test_queue_discards_malformed_and_expired_events(self):
        root = autosync.ensure_dir()
        (root / "bad.json").write_text("{broken", encoding="utf-8")
        autosync.enqueue("proj-a", "post-commit", "abc", "/project", now=10)
        pending = autosync.list_pending("proj-a", now=10 + autosync.MAX_AGE + 1)
        self.assertEqual(pending, [])
        self.assertFalse((root / "bad.json").exists())

    @unittest.skipUnless(subprocess.run(
        ["git", "--version"], capture_output=True).returncode == 0, "git is unavailable")
    def test_hooks_install_preserves_user_script_and_uninstall_removes_only_our_block(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            hook_dir = root / ".git" / "hooks"
            hook_dir.mkdir(exist_ok=True)
            user_hook = hook_dir / "post-commit"
            user_hook.write_text("#!/bin/sh\necho keep-me\n", encoding="utf-8")
            status = githook.install(str(root), "proj-a")
            self.assertEqual(set(status["installed"]), set(githook.HOOKS))
            content = user_hook.read_text(encoding="utf-8")
            self.assertIn("echo keep-me", content)
            self.assertIn(githook.MARK_BEGIN, content)
            self.assertIn("codegraph sync", content)
            removed = githook.uninstall(str(root))
            self.assertEqual(removed["installed"], [])
            self.assertEqual(user_hook.read_text(encoding="utf-8").strip(),
                             "#!/bin/sh\necho keep-me")

    def test_hook_checkout_rejects_dirty_tree_without_explicit_override(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            status = githook.checkout(str(root), "main")
            self.assertFalse(status["ok"])
            self.assertIn("Git 工作区", status["error"])


if __name__ == "__main__":
    unittest.main()
