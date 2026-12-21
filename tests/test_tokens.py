import json
import unittest

from hcp import tokens

# (text, tokens counted by the cl100k_base encoding), measured once with the cl100k_base ranks.
REAL = [
    ("Hello, world!", 4),
    ("I fixed the failing parser test, but the build still breaks on the TypeScript upgrade. "
     "Next I'll pin the compiler version and rerun the suite.", 30),
    ("Add a retry wrapper around the sync client and make sure the tests still pass", 15),
    ("pytest -q tests/test_client.py -k retry", 10),
    ("git diff --stat HEAD~3 -- src/hcp", 11),
    ("FAILED tests/test_client.py::test_retry - AssertionError: expected 3 calls, got 1", 19),
    ("src/hcp/envelope.py", 6),
    ("~/projects/acme-web/packages/ui/src/components/Button.tsx", 12),
    ('{"cmd":"npm run build","ok":false,"error":"error TS2322: Type \'string\' is not assignable to type \'number\'."}', 32),
    ('{"level":"warn","context_pct":91.0,"headroom_tokens":18000,"quota_used_pct":null,'
     '"rate_limited":false,"note":"","resets_at":null}', 39),
    ("2026-12-21T18:04:11Z", 13),
    ("7d1c9a52-3b0e-4f10-9c2a-0d6e5f4a8b11", 33),
    ("The quick brown fox jumps over the lazy dog. Pack my box with five dozen liquor jugs.", 20),
]


class Exact(unittest.TestCase):
    def test_pinned_counts(self):
        # (text, base rule count, scaled count): count = ceil(base * 1.65)
        cases = [
            ("", 0, 0),
            ("a", 1, 2),
            ("go home", 2, 4),             # " home" fuses with its space
            ("hello world", 3, 5),         # a 5-letter word outside a fused position costs 2
            ("hello  world", 5, 9),        # two spaces cost 1; "world" after them costs 2
            ("2024", 2, 4),                # "202" + "4"
            ("a1", 2, 4),
            ("snake_case_name", 4, 7),     # "_case" and "_name" fuse the underscore
            ("src/hcp/scrub.py", 5, 9),
            ("a\nb", 3, 5),                # a newline run costs 1
            ("a\n\n\nb", 3, 5),
            ("a\n    b", 4, 7),            # newline, then indentation that is not one fused space
            ("héllo", 3, 5),               # a non-ASCII character splits the letter run
            ("日本", 4, 7),                # 3-byte characters cost 2
            ('{"a":1}', 5, 9),
            ("(", 1, 2),
            ("--flag", 2, 4),              # "--" is one token, "flag" another
            ("ALLCAPS", 3, 5),             # mixed or capital runs: 1 + (n - 1) // 3
            ("camelCaseWord", 5, 9),
        ]
        for text, base, want in cases:
            with self.subTest(text=text):
                self.assertEqual(tokens._base(text), base)
                self.assertEqual(tokens.count(text), want)

    def test_count_json_is_the_compact_serialization(self):
        obj = {"a": [1, 2], "b": "x y", "é": None}
        self.assertEqual(tokens.count_json(obj), tokens.count(json.dumps(obj, ensure_ascii=False, separators=(",", ":"))))
        self.assertEqual(tokens.count_json({"a": [1, 2], "b": "x y"}), 20)

    def test_empty_json_values(self):
        self.assertEqual(tokens.count_json({}), 2)
        self.assertEqual(tokens.count_json([]), 2)
        self.assertEqual(tokens.count_json(None), 2)


class Behavior(unittest.TestCase):
    def test_deterministic(self):
        text = "Refactor src/hcp/envelope.py\n\tthen run: pytest -q"
        self.assertEqual(tokens.count(text), tokens.count(text))

    def test_monotonic_under_appending(self):
        text = "The retry wrapper lives in src/sync/client.py and wraps every call."
        counts = [tokens.count(text[:i]) for i in range(0, len(text) + 1, 5)]
        self.assertEqual(counts, sorted(counts))

    def test_handles_every_character_class(self):
        junk = "".join(chr(c) for c in range(0, 300)) + "😀 \u00a0 \u200b \x00"
        self.assertGreater(tokens.count(junk), 0)

    def test_long_tokens_cost_more(self):
        self.assertLess(tokens.count("word"), tokens.count("wordwordwordwordwordword"))


class Calibration(unittest.TestCase):
    """A few cl100k counts as a quick guard; tests/test_token_calibration.py holds the full corpus."""

    def test_no_sample_is_under_counted(self):
        for text, real in REAL:
            with self.subTest(text=text[:40]):
                self.assertGreaterEqual(tokens.count(text), real)

    def test_scale_is_165_percent_of_the_base_rule(self):
        for text, _ in REAL:
            self.assertEqual(tokens.count(text), -(-tokens._base(text) * 165 // 100))


if __name__ == "__main__":
    unittest.main()
