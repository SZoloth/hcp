from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest import mock

from hcp import tail
from hcp.adapters import _common


class ModelWindow(unittest.TestCase):
    def test_claude_windows_follow_the_parsed_version(self):
        for model, size in (
            ("claude-4.5-sonnet", 200_000), ("claude-sonnet-4-5-20250929", 200_000), ("claude-3-5-sonnet", 200_000),
            ("claude-3-5-sonnet-20241022", 200_000), ("claude-3-7-sonnet-20250219", 200_000),
            ("claude-opus-4-5", 200_000), ("claude-sonnet-4-20250514", 200_000), ("claude-opus-4-20250514", 200_000),
            ("claude-haiku-4-5", 200_000), ("claude-3-opus-20240229", 200_000), ("anthropic.Claude-opus", 200_000),
            ("claude-sonnet-4-6", 1_000_000), ("claude-opus-4-6", 1_000_000), ("claude-4.6-opus", 1_000_000),
            ("claude-opus-4-6-20260101", 1_000_000), ("claude-opus-5-5", 1_000_000), ("claude-opus-5-6", 1_000_000), ("claude-opus-5-6[1m]", 1_000_000),
            ("claude-opus-5-6@20261101", 1_000_000), ("anthropic/claude-opus-5.6", 1_000_000), ("opus-5.6", 1_000_000),
            ("claude-opus-4-5[1m]", 1_000_000), ("sonnet-4.5", 200_000), ("opus", None), ("claude-sonnet-5-5", 1_000_000),
            ("claude-haiku-5-5", 1_000_000), ("claude-5.5-sonnet", 1_000_000), ("anthropic.Claude-Sonnet-5", 1_000_000),
            ("us.anthropic.claude-opus-5-5-v1:0", 1_000_000),
            ("claude-fable-5-2", 1_000_000),
            ("claude-mythos-5-1", 1_000_000),
        ):
            with self.subTest(model=model):
                self.assertEqual(_common.model_window(model), size)

    def test_other_families_and_unknown_models(self):
        self.assertEqual(_common.model_window("gpt-5-codex"), 400_000)
        self.assertEqual(_common.model_window("gpt-5.4"), 1_050_000)
        self.assertEqual(_common.model_window("openai/gpt-5.4-mini"), 400_000)
        self.assertEqual(_common.model_window("gemini-2.5-pro"), 1_048_576)
        self.assertEqual(_common.model_window("swe-2-flash-medium"), 262_144)
        self.assertIsNone(_common.model_window("swe-2-high"))
        for model in ("auto", "", "llama-3"):
            self.assertIsNone(_common.model_window(model))

    def test_override_wins_in_known_window_only(self):
        with mock.patch.dict(os.environ, {"HCP_CONTEXT_WINDOW": "777"}):
            self.assertEqual(_common.known_window("claude-opus-5-5"), 777)
            self.assertEqual(_common.known_window("llama-3"), 777)
            self.assertEqual(_common.model_window("claude-opus-5-5"), 1_000_000)


if __name__ == "__main__":
    unittest.main()


class Background(unittest.TestCase):
    """Gemini CLI, Cursor and others say in the call's own arguments that it was to run in the background."""

    def test_a_flag_in_the_arguments(self):
        for args, ok, want in (({"is_background": True}, True, (None, True, True)), ({"isBackground": True}, None, (None, True, True)),
                               ({"run_in_background": True}, False, (False, False, False)), ({"is_background": False}, True, (True, False, False)),
                               ({"is_background": "true"}, True, (True, False, False)), ({"background": True}, True, (True, False, False))):
            with self.subTest(args=args, ok=ok):
                e = _common.tool_call("shell", dict(args, command="make"), ok, "Command moved to background (PID: 1).")
                self.assertEqual((e.ok, e.pending, e.started), want)
        e = _common.tool_call("shell", {"command": "make", "is_background": True}, None, pending=True)   # the store holds no result: did it start?
        self.assertEqual((e.pending, e.started), (True, False))


def _ask(rec: dict) -> str:
    return rec["text"] if rec.get("kind") == "ask" else ""


class HeadGoal(unittest.TestCase):
    def transcript(self, preamble_bytes: int, tmp: str) -> str:
        """session metadata and a big instructions record, then the first human ask, then a second one."""
        path = os.path.join(tmp, "rollout.jsonl")
        with open(path, "w") as f:
            f.write(json.dumps({"kind": "meta", "text": "x" * 1000}) + "\n")
            for _ in range(preamble_bytes // 4000):
                f.write(json.dumps({"kind": "context", "text": "y" * 4000}) + "\n")
            f.write(json.dumps({"kind": "ask", "text": "first real ask"}) + "\n")
            f.write(json.dumps({"kind": "ask", "text": "second ask"}) + "\n")
        return path

    def goal(self, preamble_bytes: int) -> str:
        with tempfile.TemporaryDirectory() as tmp:
            return _common.head_goal(self.transcript(preamble_bytes, tmp), _ask)

    def test_an_ask_at_the_start_is_found_with_one_small_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self.transcript(8_000, tmp)
            with mock.patch.object(tail, "head", wraps=tail.head) as head:
                self.assertEqual(_common.head_goal(path, _ask), "first real ask")
        self.assertEqual([c.args[1] for c in head.call_args_list], [tail.HEAD_BYTES])

    def test_an_ask_past_the_first_64_kib_is_found_by_the_wider_read(self):
        self.assertEqual(self.goal(190_000), "first real ask")

    def test_an_ask_past_the_wide_read_is_not_found(self):
        self.assertEqual(self.goal(_common.WIDE_HEAD_BYTES + 10_000), "")

    def test_a_short_file_without_an_ask_is_read_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "t.jsonl")
            with open(path, "w") as f:
                f.write(json.dumps({"kind": "meta", "text": "x"}) + "\n")
            with mock.patch.object(tail, "head", wraps=tail.head) as head:
                self.assertEqual(_common.head_goal(path, _ask), "")
        self.assertEqual(head.call_count, 1)

    def test_a_first_line_longer_than_the_small_read_does_not_hide_the_ask(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "t.jsonl")
            with open(path, "w") as f:
                f.write(json.dumps({"kind": "meta", "text": "x" * 100_000}) + "\n")
                f.write(json.dumps({"kind": "ask", "text": "after the big record"}) + "\n")
            self.assertEqual(_common.head_goal(path, _ask), "after the big record")


class ErrorLine(unittest.TestCase):
    def test_a_numbered_failure_heading_stays_with_its_error(self):
        out = ("  1) [webkit] › checkout.spec.ts:42:5 › applies coupon\n"
               "    Error: Timed out 5000ms waiting for expect(locator).toHaveText(\"$90.00\")")
        got = _common.error_line(out)
        self.assertTrue(got.startswith("1) [webkit] › checkout.spec.ts:42:5 › applies coupon Error: Timed out"), got)

    def test_a_heading_the_error_is_not_indented_under_stays_out(self):
        self.assertEqual(_common.error_line("1) first run\nError: not nested under it"), "Error: not nested under it")

    def test_a_line_that_only_announces_gives_way_to_the_detail_under_it(self):
        self.assertEqual(_common.error_line("Testing failed:\n\tT.testScroll(): average: 1.82, maximum allowed: 0.50\n** TEST FAILED **"),
                         "T.testScroll(): average: 1.82, maximum allowed: 0.50")
        self.assertEqual(_common.error_line("✘ [ERROR] A request to the API (/pages/docs) failed.\n  Authentication error [code: 10000]"),
                         "✘ [ERROR] A request to the API (/pages/docs) failed. Authentication error [code: 10000]")

    def test_an_announcement_takes_nothing_from_an_unindented_line(self):
        self.assertEqual(_common.error_line("Build failed:\nSee the log at out/build.log"), "Build failed:")

    def test_an_error_with_no_specifics_takes_the_measurement_above_it(self):
        self.assertEqual(_common.error_line("peak RSS 3.4 GB (limit 2.0 GB)\nAssertionError: memory budget exceeded"),
                         "AssertionError: memory budget exceeded | peak RSS 3.4 GB (limit 2.0 GB)")
        self.assertEqual(_common.error_line("Compiling foo\nerror: linking failed"), "error: linking failed")
        self.assertEqual(_common.error_line("took 3 s\nTypeError: x.y is not a function"), "TypeError: x.y is not a function")

    def test_a_traceback_gives_its_exception_not_a_frame(self):
        out = 'Traceback (most recent call last):\n  File "/srv/run.py", line 9, in <module>\n    main(cfg["db"])\nKeyError: \'db\''
        self.assertEqual(_common.error_line(out), "KeyError: 'db'")
        self.assertEqual(_common.error_line("Error: Command failed:\n    at ChildProcess.exithandler (node:child_process:422:12)"),
                         "Error: Command failed:")

    def test_an_unrelated_measurement_is_not_attached(self):
        self.assertEqual(_common.error_line("Installed 412 packages in 9s\nerror: permission denied"), "error: permission denied")

    def test_a_plain_error_line_is_unchanged(self):
        self.assertEqual(_common.error_line("building\nerror[E0308]: mismatched types\n  --> src/a.rs"),
                         "error[E0308]: mismatched types")


class ToolCall(unittest.TestCase):
    def text(self, args, **kw):
        return _common.tool_call("t", args, **kw).text

    def test_the_description_wins_then_the_main_argument(self):
        self.assertEqual(self.text({"command": "ls  -la", "description": "List\nfiles"}), "List files")
        self.assertEqual(self.text({"command": "ls  -la"}), "ls -la")
        self.assertEqual(self.text({"command": ["git", "status"]}), "git status")
        self.assertEqual(self.text({"path": "/w", "pattern": "TODO"}), "TODO")
        for key in ("file_path", "filePath", "AbsolutePath", "TargetFile", "relative_workspace_path", "notebook_path"):
            self.assertEqual(self.text({"content": "x", key: "a.py"}), "a.py")
        self.assertEqual(self.text({"path": "file:///w/a%20b.py"}), "/w/a b.py")
        self.assertEqual(self.text({"path": "a.py"}, what="b.py"), "b.py")

    def test_a_value_of_an_unknown_argument_is_never_carried(self):
        for args in ({"value": "hunter2hunter2", "name": "x"}, {"password": "hunter2hunter2"}, {"chars": "hunter2hunter2"}):
            self.assertEqual(self.text(args), "with " + ", ".join(args))
        self.assertEqual(self.text({}), "no arguments")


class ExitCodes(unittest.TestCase):
    def test_real_int_rejects_booleans_and_non_integers(self):
        self.assertEqual([_common.real_int(v) for v in (0, 3, -1)], [0, 3, -1])
        self.assertEqual([_common.real_int(v) for v in (True, False, None, "1", 1.0, [])], [None] * 6)
