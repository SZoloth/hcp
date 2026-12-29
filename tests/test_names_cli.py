"""Protected names and phone numbers through the real CLI: every way session text can leave hcp. All names are invented."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from hcp import schema, tokens, validate
from tests.fixtures import claude_code, cli_env, run_cli, seed

ASK = "Fix the refund export for Dana Whitfield, dana.whitfield@example.com, phone 303-555-0142. She was charged twice."
# The name straddles character 280, where a long ask is cut before it is scrubbed.
LONG_ASK = ("Look at the export again. " * 11)[:270] + " Dana Whitfield called from (303) 555-0142 about it"
GONE = ("Dana", "dana", "Whitfield", "whitfield", "555-0142", "(303)")


class NamesCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.box = seed(tmp.name)
        self.repo = self.box["repo"]
        self.store = Path(self.box["paths"]["claude_code"])
        self.say("user", ASK)
        self.say("assistant", "Tried src/dana_whitfield_refund.py, reverted because DanaWhitfield is not a customer id.")
        self.say("user", LONG_ASK)
        self.list = Path(tmp.name) / "names.txt"
        self.list.write_text("# customers\nDana Whitfield\n", encoding="utf-8")
        self.env = cli_env(tmp.name)
        self.tmp = Path(tmp.name)

    def say(self, role, text):
        content = text if role == "user" else [{"type": "text", "text": text}]
        claude_code.append(self.store, {"type": role, "sessionId": "x", "cwd": self.repo, "timestamp": "2026-02-01T00:00:00.000Z",
                                        "message": {"role": role, "content": content}})

    def call(self, name, args, output, failed=False):
        """A tool call after the newest message, and its result."""
        self.ran = getattr(self, "ran", 0) + 1
        base = {"sessionId": "x", "cwd": self.repo, "timestamp": "2026-02-01T00:00:02.000Z"}
        claude_code.append(self.store, dict(base, type="assistant", message={"role": "assistant", "content": [
            {"type": "tool_use", "id": "t%d" % self.ran, "name": name, "input": args}]}), dict(base, type="user", message={"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t%d" % self.ran, "is_error": failed, "content": output}]}))

    def hcp(self, *args, input=None, **env):
        return run_cli(args, env=dict(self.env, **env), cwd=self.repo, input=input)

    def assertClean(self, data: bytes):
        out = data.decode("utf-8")
        self.assertEqual([w for w in GONE if w in out], [], out)


class EveryOutput(NamesCase):
    def test_without_a_list_the_name_shows(self):
        for setting in ("on", "off"):
            self.assertIn("DanaWhitfield", self.hcp("checkpoint", "claude_code", "--privacy", setting).stdout.decode("utf-8"))

    def test_checkpoint_and_handoff(self):
        calls = (["checkpoint", "claude_code"], ["checkpoint", "claude_code", "--format", "md"],
                 ["checkpoint", "claude_code", "--max-tokens", "220"], ["checkpoint", "claude_code", "--max-tokens", "500"],
                 *(["handoff", "claude_code", "--to", "codex", "--format", f] for f in ("prompt", "json", "cmd")))
        for call in calls:
            for how in ("flag", "env"):
                with self.subTest(call=call, how=how):
                    r = self.hcp(*call, "--names", str(self.list)) if how == "flag" else self.hcp(*call, HCP_NAMES=str(self.list))
                    self.assertEqual((r.returncode, r.stderr), (0, b""))
                    self.assertClean(r.stdout)
                    if "220" not in call:   # too small to hold the lines that named her
                        self.assertIn(b"[REDACTED:name]", r.stdout)

    def test_the_checkpoint_stays_valid_small_and_stable(self):
        for budget in (220, 300, 450, 500):
            r = self.hcp("checkpoint", "claude_code", "--max-tokens", str(budget), "--names", str(self.list))
            cp = json.loads(r.stdout)
            self.assertEqual(validate.errors(cp), [])
            self.assertLessEqual(tokens.count_json(cp), min(budget, schema.MAX_TOKENS))
            self.assertGreaterEqual(cp["redactions_applied"], 3)
            again = self.hcp("checkpoint", "-", "--max-tokens", str(budget), "--names", str(self.list), input=r.stdout)
            self.assertEqual(json.loads(again.stdout), cp)

    def test_calls_after_the_last_message(self):
        """In the description, a path, the tool's name, an error, the newest output, and across each place where a line is cut."""
        pad = "word " * 15
        calls = [("Bash", {"command": "x", "description": pad + "for Dana Whitfield at 303-555-0142"}, "ok", False),
                 ("Read", {"file_path": self.repo + "/src/dana_whitfield.py"}, "ok", False),
                 ("mcp__crm__dana_whitfield", {"query": "Dana Whitfield"}, "ok", False),
                 ("Bash", {"command": "make"}, "Error: " + pad + "Dana Whitfield (303) 555-0142 dana.whitfield@example.com", True),
                 ("Bash", {"command": "make"}, "done for Dana Whitfield " + "x" * 48 + " ok 1", False),
                 ("Bash", {"command": "make"}, "mail dana.whitfield@example.com or 303-555-0142", False)]
        for call in calls:
            self.call(*call)
            for form in ("json", "md"):
                r = self.hcp("checkpoint", "claude_code", "--format", form, "--names", str(self.list))
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertClean(r.stdout)
            cp = json.loads(self.hcp("checkpoint", "claude_code", "--names", str(self.list)).stdout)
            self.assertEqual(validate.errors(cp), [])
            self.assertTrue(cp["after_last_message"])
            again = self.hcp("checkpoint", "-", "--names", str(self.list), input=json.dumps(cp).encode())
            self.assertEqual(json.loads(again.stdout), cp)

    def test_files(self):
        out = self.tmp / "cp.json"
        self.assertEqual(self.hcp("checkpoint", "claude_code", "--out", str(out), "--names", str(self.list)).returncode, 0)
        self.assertClean(out.read_bytes())
        self.assertEqual(self.hcp("watch", "--once", "--names", str(self.list)).returncode, 1)
        for name in ("latest.json", "HANDOFF.md"):
            self.assertClean((Path(self.repo) / ".hcp" / name).read_bytes())

    def test_a_checkpoint_from_elsewhere_is_scrubbed_again(self):
        cp = json.loads(self.hcp("checkpoint", "codex").stdout)
        raw = json.dumps(dict(cp, goal=ASK, branch="fix/dana-whitfield", next_action="Ring Dana Whitfield on +13035550142.")).encode("utf-8")
        r = self.hcp("handoff", "-", "--to", "codex", "--names", str(self.list), input=raw)
        self.assertEqual(r.returncode, 0)
        self.assertClean(r.stdout)

    def test_a_generic_transcript(self):
        path = self.tmp / "chat.jsonl"
        path.write_text(json.dumps({"role": "user", "content": ASK}) + "\n", encoding="utf-8")
        r = self.hcp("checkpoint", "--transcript", str(path), "--names", str(self.list))
        self.assertEqual(r.returncode, 0)
        self.assertClean(r.stdout)

    def test_status(self):
        claude_code.append(self.store, {"type": "assistant", "error": "rate_limit", "isApiErrorMessage": True, "sessionId": "x", "cwd": self.repo,
                                        "timestamp": "2026-02-01T00:00:01.000Z", "message": {"role": "assistant", "model": "<synthetic>",
                                        "content": [{"type": "text", "text": "Dana Whitfield hit your session limit"}]}})
        plain = self.hcp("status", "--json").stdout
        self.assertIn(b"Dana Whitfield", plain)
        for extra in ([], ["--json"]):
            self.assertClean(self.hcp("status", "--names", str(self.list), *extra).stdout)


class BadLists(NamesCase):
    """A list that cannot be used stops the run, because going on would print the names it was meant to hide."""

    def assertStops(self, r, code, *words):
        self.assertEqual((r.returncode, r.stdout), (code, b""))
        for w in words:
            self.assertIn(w, r.stderr)
        self.assertNotIn(b"Traceback", r.stderr)

    def test_missing_empty_and_broken_lists_exit_2(self):
        self.assertStops(self.hcp("checkpoint", "--names", "nope.txt"), 2, b"--names", b"no such file")
        self.assertStops(self.hcp("handoff", "auto", "--to", "codex", HCP_NAMES="nope.txt"), 2, b"HCP_NAMES", b"no such file")
        self.assertStops(self.hcp("status", "--names", ""), 2, b"no such file")
        self.list.write_text("# nobody\n", encoding="utf-8")
        self.assertStops(self.hcp("watch", "--once", "--names", str(self.list)), 2, b"holds no names")
        self.assertFalse((Path(self.repo) / ".hcp").exists())

    @unittest.skipIf(sys.platform == "win32" or not hasattr(os, "geteuid") or os.geteuid() == 0, "needs file permissions")
    def test_an_unreadable_list_exits_3(self):
        self.list.chmod(0)
        self.assertStops(self.hcp("checkpoint", "--names", str(self.list)), 3, b"cannot read")

    def test_the_flag_wins_over_the_variable_and_an_empty_variable_means_none(self):
        self.assertEqual(self.hcp("checkpoint", "claude_code", "--names", str(self.list), HCP_NAMES="nope.txt").returncode, 0)
        self.assertEqual(self.hcp("checkpoint", "claude_code", HCP_NAMES="").returncode, 0)

    def test_commands_that_print_no_session_text_ignore_the_variable(self):
        self.assertEqual(self.hcp("schema", HCP_NAMES="nope.txt").returncode, 0)


if __name__ == "__main__":
    unittest.main()
