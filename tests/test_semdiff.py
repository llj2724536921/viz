import unittest

import semdiff


class SemanticDiffTests(unittest.TestCase):
    def test_python_fingerprints_ignore_formatting_and_comments(self):
        first = semdiff.symbols_of(
            "def load(value: int) -> int:\n    # note\n    return fetch(value)\n",
            "src/app.py",
        )
        second = semdiff.symbols_of(
            "def load(value: int) -> int:  # changed note\n"
            "    return fetch(value)\n",
            "src/app.py",
        )
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0]["body_hash"], second[0]["body_hash"])
        self.assertEqual(first[0]["sig_hash"], second[0]["sig_hash"])
        self.assertEqual(semdiff.classify(first[0], second[0])[0], "unchanged")

    def test_python_changes_classify_signature_calls_and_control_flow(self):
        old = semdiff.symbols_of(
            "def load(value):\n    return fetch(value)\n", "app.py"
        )[0]
        signature = semdiff.symbols_of(
            "def load(value, strict=False):\n    return fetch(value)\n", "app.py"
        )[0]
        self.assertEqual(semdiff.classify(old, signature)[0], "sig")

        calls = semdiff.symbols_of(
            "def load(value):\n    return fetch_one(value)\n", "app.py"
        )[0]
        self.assertEqual(semdiff.classify(old, calls)[0], "callgraph")
        self.assertIn("fetch_one", semdiff.diff_symbols([old], [calls])[0]["description"])

        branch = semdiff.symbols_of(
            "def load(value):\n    if value:\n        return fetch(value)\n    return None\n",
            "app.py",
        )[0]
        self.assertEqual(semdiff.classify(old, branch)[0], "branch")

    def test_python_class_methods_have_independent_symbols(self):
        symbols = semdiff.symbols_of(
            "class Store:\n"
            "    value = 1\n"
            "    def load(self):\n"
            "        return read()\n",
            "store.py",
        )
        self.assertEqual([(item["kind"], item["qualified"]) for item in symbols], [
            ("class", "Store"), ("method", "Store::load"),
        ])
        self.assertNotEqual(symbols[0]["body_hash"], symbols[1]["body_hash"])

    def test_self_recursive_calls_are_not_reported_as_new_dependencies(self):
        symbol = semdiff.symbols_of(
            "class Store:\n    def load(self):\n        return self.load()\n",
            "store.py",
        )[1]
        self.assertEqual(symbol["calls"], [])

    def test_brace_language_symbols_are_low_precision_and_strings_are_ignored(self):
        source = (
            'class Store { public int load(int value) { '
            'if (value > 0) { return fetch("}"); } return value; } }'
        )
        symbols = semdiff.symbols_of(source, "Store.java")
        method = next(item for item in symbols if item["qualified"] == "Store::load")
        self.assertEqual(method["precision"], "low")
        self.assertEqual(method["kind"], "method")
        self.assertEqual(method["controls"].get("if"), 1)

    def test_rename_matches_unique_body_and_file_fallback_is_stable(self):
        old = semdiff.symbols_of("def before():\n    return 3\n", "a.py")
        new = semdiff.symbols_of("def after():\n    return 3\n", "a.py")
        change = semdiff.diff_symbols(old, new)[0]
        self.assertEqual(change["change_type"], "rename")
        self.assertEqual(semdiff.lang_of("x.ts"), "brace")
        self.assertEqual(semdiff.lang_of("x.txt"), "other")
        fallback = semdiff.symbols_of("def broken(:", "broken.py")
        self.assertEqual(fallback[0]["kind"], "file")
        self.assertEqual(fallback[0]["precision"], "low")


if __name__ == "__main__":
    unittest.main()
