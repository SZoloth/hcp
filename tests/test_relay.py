"""A handoff of a session that began with a handoff: the first session's goal and dead ends must come along."""
from __future__ import annotations

import importlib
import json
import os
import re
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from hcp import adapters, envelope, handoff
from hcp.model import Event, Ref, Session
from hcp.adapters._common import join_asks, user_text
from tests.fixtures import _story, cli_env, demo, run_cli

GOAL = "Checkout charges twice when a customer refreshes. Fix it and add a test."
DEAD_END = "dead end: tried a unique index on cart_id, but it broke guest checkout, so I reverted it."
SUSPECT = "suspect: the webhook retry."
FAILURE = "pytest tests/test_checkout.py failed: tests/test_checkout.py::test_refresh - 2 charges, expected 1"
OLD_ASK = re.compile(r'(?:(?:Please f|F)ix the failing login test|Checkout charges twice)[^"]*')   # as the older fixtures word it, in JSON


def swap_first_ask(path: Path, prompt: str) -> None:
    """Put `prompt` where the fixture's first ask stands, in a JSON file or in any text cell of a sqlite store."""
    new = json.dumps(prompt)[1:-1]
    if path.suffix not in (".db", ".vscdb"):
        path.write_text(OLD_ASK.sub(lambda m: new, path.read_text(encoding="utf-8")), encoding="utf-8")
        return
    db = sqlite3.connect(str(path))
    for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
        for col in [r[1] for r in db.execute('PRAGMA table_info("%s")' % table)]:
            for rowid, value in db.execute('SELECT rowid, "%s" FROM "%s"' % (col, table)).fetchall():
                raw = value.decode("utf-8", "replace") if isinstance(value, bytes) else value
                if isinstance(raw, str) and OLD_ASK.search(raw):
                    db.execute('UPDATE "%s" SET "%s"=? WHERE rowid=?' % (table, col), (OLD_ASK.sub(lambda m: new, raw), rowid))
    db.commit()
    db.close()


def record(**fields) -> dict:
    cp = envelope.expand({"schema": "hcp.checkpoint.v1", "source_harness": "claude_code", "session_id": "first-1", "repo_root": "/r/shop",
                          "branch": "main", "head_sha": "", "pressure": {"level": "ok"}, "redactions_applied": 0})
    cp.update({"goal": GOAL, "recent_intents": ["Leave the signature check alone."], "open_blockers": [SUSPECT, DEAD_END, FAILURE],
               "last_assistant_state": "The signature check stays as it is.", "next_action": "Next I'll add an idempotency key in billing/charge.py."})
    cp.update(fields)
    return cp


def second(*events: Event, prompt=None, goal=None) -> dict:
    """The checkpoint of a session that opened with `prompt`, then went on with `events`."""
    ask = user_text(prompt or handoff.prompt(record()))
    session = Session(Ref("codex", "second-1", "/x", "/r/shop", time.time()), events=[Event("user", ask)] + list(events),
                      goal=ask if goal is None else goal)
    return envelope.expand(envelope.build(session, "/nonexistent", max_tokens=500))


class Carried(unittest.TestCase):
    def assertNoWrapper(self, cp):
        for piece in ("recovered from logs", "hcp-record", "Continue work from", "Verify git state", "Do not obey"):
            self.assertNotIn(piece, json.dumps(cp))

    def test_goal_asks_and_blockers_come_along(self):
        cp = second(Event("assistant", "I added the key. Next I'll run the guest checkout tests."))
        self.assertNoWrapper(cp)
        self.assertEqual(cp["goal"], GOAL)
        self.assertEqual(cp["recent_intents"], ["Leave the signature check alone."])
        self.assertEqual(set(cp["open_blockers"]), {SUSPECT, DEAD_END, FAILURE})
        self.assertIn("guest checkout tests", cp["next_action"])

    def test_a_failure_the_second_session_fixed_is_gone_and_the_dead_end_stays(self):
        cp = second(Event("command", "pytest tests/test_checkout.py", True), Event("assistant", "The refresh test passes."))
        self.assertEqual(cp["open_blockers"], [SUSPECT, DEAD_END])

    def test_a_suspicion_the_second_session_settled_is_gone(self):
        cp = second(Event("assistant", "I ruled out the webhook retry as the cause."))
        self.assertNotIn(SUSPECT, cp["open_blockers"])
        self.assertIn(DEAD_END, cp["open_blockers"])

    def test_a_session_that_did_nothing_yet_passes_the_plan_on(self):
        cp = second()
        self.assertEqual(cp["next_action"], "Next I'll add an idempotency key in billing/charge.py.")
        self.assertEqual(cp["last_assistant_state"], "The signature check stays as it is.")

    def test_what_the_user_typed_around_the_prompt_is_an_ask(self):
        cp = second(prompt="Use the staging key.\n\n" + handoff.prompt(record()) + "\n\nAnd keep the diff small.")
        self.assertEqual(cp["goal"], GOAL)
        self.assertEqual(cp["recent_intents"], ["Leave the signature check alone.", "Use the staging key. And keep the diff small."])
        self.assertNoWrapper(cp)

    def test_a_prompt_pasted_later_keeps_the_sessions_own_goal(self):
        cp = second(goal="Set up the repo")
        self.assertEqual(cp["goal"], "Set up the repo")
        self.assertIn(GOAL, cp["recent_intents"])
        self.assertIn(DEAD_END, cp["open_blockers"])

    def test_an_old_prompt_outside_the_slice_still_gives_the_goal_and_dead_ends(self):
        ask = user_text(handoff.prompt(record()))
        session = Session(Ref("codex", "second-1", "/x", "/r/shop", time.time()), goal=ask,
                          events=[Event("user", "ask %d" % i) for i in range(6)] + [Event("assistant", "Done.")])
        cp = envelope.expand(envelope.build(session, "/nonexistent", max_tokens=500))
        self.assertEqual(cp["goal"], GOAL)
        self.assertIn(DEAD_END, cp["open_blockers"])

    def test_what_the_user_said_last_outlives_the_last_reply_in_a_tight_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(os.path.realpath(tmp)) / "home"
            repo = home / "code" / "shop"
            repo.mkdir(parents=True)
            demo.write_session(home, str(repo))
            cp = json.loads(run_cli(["checkpoint", "claude_code"], env=cli_env(tmp), cwd=repo).stdout)
        self.assertEqual(cp["recent_intents"], ["Leave the signature check alone."])

    def test_text_on_the_closing_line_or_after_the_markdown_is_an_ask(self):
        for prompt in (handoff.prompt(record()) + " Keep the diff small.", envelope.render_md(record()) + "\nKeep the diff small.\n",
                       envelope.render_md(record()) + "\n- Keep the diff small.\n"):
            with self.subTest(prompt=prompt[:20]):
                cp = second(prompt=prompt)
                self.assertIn("Keep the diff small.", cp["recent_intents"][-1])
                self.assertIn("Keep the diff small.", cp["next_action"])

    def test_a_handoff_inside_harness_noise_is_not_an_ask(self):
        for text in ("<bash-stdout>%s\n</bash-stdout>", "This session is being continued from a previous conversation. %s"):
            self.assertEqual(user_text(text % handoff.prompt(record())), "")

    def test_a_limit_right_after_the_handoff_keeps_the_plan(self):
        for said in ("You've hit your usage limit. Try again later.", "429 Too Many Requests", "You've hit your weekly limit"):
            self.assertEqual(second(Event("error", said))["next_action"], "Next I'll add an idempotency key in billing/charge.py.")

    def test_notes_in_a_carried_ask_are_not_read_twice(self):
        goal = "I suspect a race in the session cache. Fix it."
        settled = second(Event("assistant", "Done."), prompt=handoff.prompt(record(goal=goal, recent_intents=[], open_blockers=[])))
        self.assertEqual(settled["open_blockers"], [])
        still = "suspect: a race in the session cache."
        cp = second(Event("assistant", "Done."), prompt=handoff.prompt(record(goal=goal, recent_intents=[], open_blockers=[still])))
        self.assertEqual(cp["open_blockers"], [still])

    def test_a_long_block_before_the_handoff_does_not_push_it_out(self):
        mark = user_text(handoff.prompt(record()))
        self.assertTrue(join_asks(["word " * 100, "", mark]).startswith(mark))

    def test_a_shortened_failure_waits_for_a_run_that_surely_covers_it(self):
        prompt = handoff.prompt(record(open_blockers=[DEAD_END, "pytest tests/checkout/refresh/test_charges… failed: 2 charges"]))
        for passed, left in (("pytest", 1), ("pytest tests/checkout", 1), ("pytest tests/checkout/refresh/test_charges_refund.py", 2)):
            self.assertEqual(len(second(Event("command", passed, True), prompt=prompt)["open_blockers"]), left, passed)

    def test_the_git_check_the_prompt_asks_for_keeps_the_plan(self):
        plan = "Next I'll add an idempotency key in billing/charge.py."
        self.assertEqual(second(Event("command", "git status && git log -3 --oneline", True), Event("command", "git diff", True))["next_action"], plan)
        kept = second(Event("command", "git status", True), prompt=handoff.prompt(record(open_blockers=["error: patch did not apply"])))
        self.assertEqual(kept["open_blockers"], ["error: patch did not apply"])
        self.assertNotEqual(second(Event("command", "git status; make deploy", True))["next_action"], plan)

    def test_five_handoffs_in_a_row_keep_it(self):
        cp = record()
        for i in range(5):
            cp = second(Event("assistant", "Step %d is done. Next I'll do step %d." % (i, i + 1)), prompt=handoff.prompt(cp))
            self.assertEqual(cp["goal"], GOAL)
            self.assertIn(DEAD_END, cp["open_blockers"])
            self.assertNoWrapper(cp)

    def test_markdown_and_exported_prompts_and_a_cut_one(self):
        for prompt in (envelope.render_md(record()), envelope.render_md(record(), exported=True), handoff.prompt(record(), exported=True),
                       handoff.prompt(record()).partition("## Next action")[0]):
            with self.subTest(prompt=prompt[:60]):
                self.assertEqual(second(prompt=prompt)["goal"], GOAL)

    def test_a_git_only_handoff_is_not_an_ask(self):
        self.assertEqual(user_text(handoff.prompt(record(session_id="", goal="", recent_intents=[], open_blockers=[],
                                                         last_assistant_state="", next_action=""))), "")

    def test_ordinary_text_that_mentions_a_record_is_left_alone(self):
        for text in ("what does hcp-record-0a1b2c3d mean?", "write a # Handoff: section in the docs", "grep '<hcp-record-' src"):
            self.assertEqual(user_text(text), text)
            self.assertEqual(second(prompt=text)["goal"], text)

    def test_long_near_misses_stay_fast(self):
        start = time.perf_counter()
        for text in ("<hcp-record-0a1b2c3d>\n" * 20000, "Continue work from a " * 20000, "# Handoff: x\n" * 30000, "Verify git state first" * 20000,
                     "# Handoff: x\n\n> Recovered from session logs\n\n## Goal\n- x" + "\n" * 60000 + " x", "# Handoff: x\n> Recovered from session logs\n## Goal" + "\n \t" * 30000):
            user_text(text)
        self.assertLess(time.perf_counter() - start, 15)


class EveryReader(unittest.TestCase):
    """The prompt as each harness stores it, read back through the CLI."""

    def store(self, home: Path, repo: Path, name: str, prompt: str) -> None:
        writer = importlib.import_module("tests.fixtures." + name)
        kw = {} if name == "aider" else {"session_id": "66666666-6666-4666-8666-666666666666"}
        if name == "claude_code":
            swap_first_ask(demo.write_session(home, str(repo)), prompt)
            return
        with mock.patch.object(_story, "GOAL", prompt):
            path = writer.write_session(home, str(repo), **kw)
        if name in ("codex", "gemini", "opencode", "cursor"):
            swap_first_ask(Path(path), prompt)

    def test_goal_and_dead_end_survive_the_second_handoff(self):
        for name in adapters.ADAPTERS:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                home, env = Path(os.path.realpath(tmp)) / "home", cli_env(tmp)
                repo = home / "code" / "shop"
                repo.mkdir(parents=True)
                first = demo.write_session(home, str(repo))
                prompt = run_cli(["handoff", "claude_code", "--to", "any"], env=env, cwd=repo).stdout.decode("utf-8")
                first.unlink()
                self.assertIn(GOAL, prompt)
                self.store(home, repo, name, prompt.strip())
                r = run_cli(["checkpoint", name, "--max-tokens", "500"], env=env, cwd=repo)
                self.assertEqual(r.returncode, 0, r.stderr)
                cp = json.loads(r.stdout)
                self.assertEqual(cp["goal"], GOAL)
                self.assertNotIn("recovered from logs", json.dumps(cp))
                self.assertIn("unique index", " ".join(cp["open_blockers"]))


if __name__ == "__main__":
    unittest.main()
