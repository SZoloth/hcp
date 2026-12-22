"""The continuity eval (bench/eval_continuity.py): its cases are well formed, its scorer is strict,
and the current extractor does not fall below its recorded baseline."""
from __future__ import annotations

import importlib.util
import unittest
from collections import Counter
from pathlib import Path

from tests.fixtures import transcript

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("eval_continuity", ROOT / "bench" / "eval_continuity.py")
ev = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ev)

# Micro F1 of the extractor on all 25 cases, rounded down to 2 decimals (v0.2 scored 0.866; v0.1
# scored 0.383 on the 20 non-Cursor cases). Raise these when an extractor change raises the score; never lower them to make
# a change pass. The per-field floors exist because overall F1 alone can hide a field going to zero.
F1_FLOOR = 0.98            # measured 0.9827
DEV_FLOOR, BLIND_FLOOR, HOLDOUT_FLOOR = 0.87, 0.91, 0.63
FIELD_F1_FLOORS = {"goal": 1.0, "dead_ends": 0.98, "open_blockers": 0.90, "next_action": 1.0}


class CaseFileTest(unittest.TestCase):
    def test_25_cases_5_per_harness(self):
        cases = ev.load_cases()
        self.assertEqual(len(cases), 25)
        self.assertEqual(len({c["id"] for c in cases}), 25)
        self.assertEqual(Counter(c["harness"] for c in cases), {h: 5 for h in transcript.HARNESSES})

    def test_every_turn_and_expectation_is_well_formed(self):
        for c in ev.load_cases():
            for t in c["turns"]:
                transcript.kind(t)
            e = c["expect"]
            self.assertEqual(set(e), {"goal", "dead_ends", "open_blockers", "next_action", "forbid"}, c["id"])
            self.assertTrue(e["goal"], c["id"])
            for item in e["dead_ends"] + e["open_blockers"] + e["forbid"]:
                self.assertTrue(item and all(isinstance(k, str) and k for k in item), c["id"])

    def test_sparse_cases_put_50_mb_after_the_only_ask(self):
        sparse = [c for c in ev.load_cases() if sum(t.get("pad", 0) for t in c["turns"]) >= 50 << 20]
        self.assertGreaterEqual(len(sparse), 2)
        for c in sparse:
            self.assertIn(c["harness"], ("claude_code", "codex"))
            self.assertEqual(sum("user" in t for t in c["turns"]), 1, c["id"])
            self.assertIn("user", c["turns"][0], c["id"])


class ScorerTest(unittest.TestCase):
    CASE = {"expect": {"goal": ["export", "duplicate"], "dead_ends": [["pytest", "1004"]],
                       "open_blockers": [["race", "cache"]], "next_action": ["rerun"],
                       "forbid": [["pnmp"]]}}

    def test_a_perfect_envelope_scores_only_true_positives(self):
        cp = {"recent_intents": ["Fix the duplicate rows in the export", "continue"],
              "open_blockers": ["I suspect a race in the session cache", "pytest -q failed: 1004 rows != 1000"],
              "next_action": "Rerun the export test"}
        got = ev.score(self.CASE, cp)
        self.assertEqual(got["notes"], [])
        self.assertEqual({f: c["tp"] for f, c in got["counts"].items()},
                         {"goal": 1, "dead_ends": 1, "open_blockers": 1, "next_action": 1})

    def test_one_blocker_cannot_satisfy_two_expectations(self):
        case = {"expect": dict(self.CASE["expect"], dead_ends=[["pytest"], ["pytest"]], open_blockers=[])}
        got = ev.score(case, {"recent_intents": ["export duplicate"], "open_blockers": ["pytest failed"],
                              "next_action": "rerun"})
        self.assertEqual(got["counts"]["dead_ends"], {"tp": 1, "fp": 0, "fn": 1})

    def test_misses_and_forbidden_blockers_are_counted(self):
        cp = {"recent_intents": ["continue"], "open_blockers": ["pnmp lint failed: command not found", "pytest failed: F"],
              "next_action": "Answer: continue"}
        got = ev.score(self.CASE, cp)
        c = got["counts"]
        self.assertEqual(c["goal"], {"tp": 0, "fp": 1, "fn": 1})
        self.assertEqual(c["dead_ends"], {"tp": 0, "fp": 0, "fn": 1})
        self.assertEqual(c["open_blockers"], {"tp": 0, "fp": 2, "fn": 1})
        self.assertEqual(c["next_action"], {"tp": 0, "fp": 1, "fn": 1})
        self.assertEqual(got["forbid_hits"], 1)

    def test_a_goal_field_wins_over_recent_intents(self):
        got = ev.score(self.CASE, {"goal": "Fix duplicate rows in the export", "recent_intents": ["continue"]})
        self.assertEqual(got["counts"]["goal"]["tp"], 1)


class BaselineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.res = ev.evaluate()

    def test_no_case_crashes(self):
        self.assertEqual(self.res["crashes"], [], [r.get("crash") for r in self.res["cases"]])

    def test_every_envelope_fits_the_budget(self):
        self.assertEqual(self.res["over_budget"], [])
        self.assertLessEqual(self.res["max_tokens"], ev.MAX_TOKENS)

    def test_no_resolved_or_transient_failure_is_listed(self):
        self.assertEqual(self.res["forbid_hits"], 0)

    def test_overall_f1_does_not_regress(self):
        self.assertGreaterEqual(self.res["overall"]["f1"], F1_FLOOR, ev.table(self.res))

    def test_no_field_f1_regresses(self):
        for field, floor in FIELD_F1_FLOORS.items():
            self.assertGreaterEqual(self.res["fields"][field]["f1"], floor, field)

    def test_only_cursor_cases_are_skipped_and_only_without_cursor_support(self):
        skipped = {s["id"] for s in self.res["skipped"]}
        cursor = {c["id"] for c in ev.load_cases() if c["harness"] == "cursor"}
        self.assertEqual(skipped, set() if ev.cursor_ready() else cursor)
        self.assertEqual(self.res["cases_run"] + len(skipped), 25)


class OtherCaseFilesTest(unittest.TestCase):
    """Cases whose authors had not seen the extractor. They show what the tuned 25 cases cannot, so a rule that
    helps those and hurts these is overfit. The floors are the current scores, rounded down.

    The v0.4 rules were written after reading what v0.3 missed on the dev and blind cases, so those two no longer
    measure unseen text. The holdout cases still do: only their totals have been looked at. Keep it that way, or
    write new ones."""
    FLOORS = {"continuity_dev.json": DEV_FLOOR, "continuity_blind.json": BLIND_FLOOR, "continuity_holdout.json": HOLDOUT_FLOOR}

    def test_scores_do_not_regress(self):
        for name, floor in self.FLOORS.items():
            with self.subTest(cases=name):
                res = ev.evaluate(ev.load_cases(ROOT / "tests" / "data" / name))
                self.assertEqual((res["crashes"], res["over_budget"]), ([], []))
                self.assertGreaterEqual(res["overall"]["f1"], floor, ev.table(res))


if __name__ == "__main__":
    unittest.main()
