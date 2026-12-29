"""The continuity eval (bench/eval_continuity.py): its cases are well formed, its scorer is strict,
and checkpoints do not fall below the recorded baseline."""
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

# Recall over every expected item, rounded down to 2 decimals. Raise these when a change raises the score; never lower them
# to make a change pass. They were set when the end of the conversation, word for word, replaced fields picked by rule, which had scored
# 0.98, 0.91, 0.92 and 0.62 with this scorer (BENCHMARKS.md). The per-field floors exist because the total alone can hide a field going to zero.
FLOOR, DEV_FLOOR, BLIND_FLOOR, HOLDOUT_FLOOR = 0.79, 0.75, 0.84, 0.66
# The repo owner approved 0.66 for the holdout cases on 2026-12-28 (it was 0.67): the list of last commands takes room, so one original
# request of 80 no longer fits.
FIELD_FLOORS = {"goal": 0.96, "dead_ends": 0.39, "open_blockers": 1.0, "next_action": 1.0}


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

    def checkpoint(self, *messages):
        return dict(ev.envelope.build(None, ""), messages=list(messages))

    def found(self, *messages):
        got = ev.score(self.CASE, self.checkpoint(*messages))
        return {f: c["found"] for f, c in got["counts"].items()}, len(got["notes"])

    def test_an_item_counts_wherever_the_checkpoint_carries_it(self):
        self.assertEqual(self.found("user: Fix the duplicate rows in the export", "agent: pytest gave 1004 rows. Maybe a race in the cache. Next: rerun"),
                         ({"goal": 1, "dead_ends": 1, "open_blockers": 1, "next_action": 1}, 0))
        older = dict(ev.envelope.build(None, ""), goal="Fix duplicate rows in the export", open_blockers=["pytest failed: 1004 != 1000"])
        self.assertEqual(ev.score(self.CASE, older)["counts"]["dead_ends"], {"found": 1, "expected": 1})

    def test_every_keyword_of_an_item_is_needed_and_each_miss_is_noted(self):
        self.assertEqual(self.found("user: Fix the export", "agent: pytest failed on the cache"),
                         ({"goal": 0, "dead_ends": 0, "open_blockers": 0, "next_action": 0}, 4))


class BaselineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.res = ev.evaluate()

    def test_no_case_crashes(self):
        self.assertEqual(self.res["crashes"], [], [r.get("crash") for r in self.res["cases"]])

    def test_every_envelope_fits_the_budget(self):
        self.assertEqual(self.res["over_budget"], [])
        self.assertLessEqual(self.res["max_tokens"], ev.MAX_TOKENS)

    def test_overall_recall_does_not_regress(self):
        self.assertGreaterEqual(self.res["overall"]["recall"], FLOOR, ev.table(self.res))

    def test_no_field_recall_regresses(self):
        for field, floor in FIELD_FLOORS.items():
            self.assertGreaterEqual(self.res["fields"][field]["recall"], floor, field)

    def test_only_cursor_cases_are_skipped_and_only_without_cursor_support(self):
        skipped = {s["id"] for s in self.res["skipped"]}
        cursor = {c["id"] for c in ev.load_cases() if c["harness"] == "cursor"}
        self.assertEqual(skipped, set() if ev.cursor_ready() else cursor)
        self.assertEqual(self.res["cases_run"] + len(skipped), 25)


class OtherCaseFilesTest(unittest.TestCase):
    """Cases whose authors had not seen how a checkpoint is made. The floors are the current scores, rounded down.

    Only the totals of the holdout cases have been looked at. Keep it that way, or write new ones."""
    FLOORS = {"continuity_dev.json": DEV_FLOOR, "continuity_blind.json": BLIND_FLOOR, "continuity_holdout.json": HOLDOUT_FLOOR}

    def test_scores_do_not_regress(self):
        for name, floor in self.FLOORS.items():
            with self.subTest(cases=name):
                res = ev.evaluate(ev.load_cases(ROOT / "tests" / "data" / name))
                self.assertEqual((res["crashes"], res["over_budget"]), ([], []))
                self.assertGreaterEqual(res["overall"]["recall"], floor)   # not ev.table(res): it would show the holdout cases


if __name__ == "__main__":
    unittest.main()
