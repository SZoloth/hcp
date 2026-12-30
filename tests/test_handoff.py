"""Layer 3: the resume prompt, launch commands, and `hcp handoff`."""
from __future__ import annotations

import json
import os
import shlex
import stat
import tempfile
import unittest
from unittest import mock

from hcp import adapters, core, envelope, handoff, tokens, validate
from tests.fixtures import cli_env, run_cli, seed

SECRETS = ("sk-ant-", "ghp_", "AKIA", "/Users/alice", "eyJhbGci")


class Registry(unittest.TestCase):
    def test_every_adapter_is_a_target_and_handoff_uses_its_own_launch_and_resume(self):
        for name, mod in adapters.ADAPTERS.items():
            self.assertEqual(handoff.target_name(name), name)
            self.assertEqual(handoff.label(name), mod.LABEL)
            launch = handoff.launch(name, "do the thing")
            self.assertEqual(launch, mod.launch("do the thing"))
            self.assertEqual("do the thing" in launch, bool(launch))     # [] means that the prompt has to be pasted
            resume = handoff.resume(name, "abc123")
            self.assertEqual(resume, mod.resume("abc123"))
            self.assertEqual("abc123" in resume, bool(resume))
        self.assertEqual([hasattr(handoff, n) for n in ("_fill",)], [False])

    def test_aliases_resolve(self):
        self.assertEqual(handoff.target_name("claude"), "claude_code")
        self.assertEqual(handoff.target_name("Gemini-CLI"), "gemini")
        self.assertIsNone(handoff.target_name("vim"))
        self.assertIsNone(handoff.target_name("generic"))
        with self.assertRaises(KeyError):
            handoff.launch("vim", "x")

    def test_shell_quotes_every_argument(self):
        argv = ["codex", "it's a \"prompt\"\nwith $(subshell) and `ticks` and ; rm -rf /", "plain"]
        self.assertEqual(shlex.split(handoff.shell(argv)), argv)
        self.assertEqual(handoff.shell(["a", "b c"]), "a 'b c'")


class Prompt(unittest.TestCase):
    def test_prompt_names_the_source_and_the_rules(self):
        with tempfile.TemporaryDirectory() as d:
            box = seed(d)
            with mock.patch.dict(os.environ, box["env"]):
                ref = core.resolve("claude_code", box["repo"])
                cp = envelope.build(adapters.claude_code.load(ref), box["repo"])
        text = handoff.prompt(cp)
        self.assertTrue(text.startswith("Continue work from a Claude Code session (%s)" % cp["session_id"]))
        self.assertEqual(text.split("\n", 1)[0].count("app"), 0)   # a repo or branch name is text from outside: only in the record
        self.assertIn("# Handoff", text)
        self.assertIn("Verify git state first", text)
        self.assertIn("what the user asked for", text)
        self.assertIn("marks what was left out", text)
        self.assertIn("can stop mid-task", text)
        self.assertNotIn("Do not repeat the failed commands", text)   # it lists none
        self.assertLessEqual(tokens.count(text), 690)
        self.assertFalse(text.lstrip().startswith("-"))
        for secret in SECRETS:
            self.assertNotIn(secret, text)

    def test_prompt_survives_a_git_only_checkpoint(self):
        cp = envelope.build(None, tempfile.gettempdir())
        self.assertEqual(validate.errors(cp), [])
        text = handoff.prompt(cp)
        self.assertIn("# Handoff", text)
        self.assertIn("Verify git state first", text)
        self.assertNotIn("conversation", text)

    def test_the_prompt_says_what_the_list_of_calls_is_only_when_there_is_one(self):
        cp = dict(envelope.build(None, tempfile.gettempdir()), messages=["user: Fix it"])
        self.assertNotIn(handoff.AFTER, handoff.prompt(cp))
        cp["after_last_message"] = ["bash: make -> failed: boom"]
        text = handoff.prompt(cp)
        self.assertIn(handoff.CONVERSATION + " " + handoff.AFTER + "\n", text)
        self.assertIn("## Done after that last message\n- bash: make -> failed: boom\n", text)

    def test_an_older_checkpoint_still_warns_about_its_blockers(self):
        cp = dict(envelope.build(None, tempfile.gettempdir()), open_blockers=["make failed: boom"])
        text = handoff.prompt(cp, exported=True)
        self.assertTrue(text.endswith(" Do not repeat the blockers listed above."), text)
        self.assertNotIn("copy of the end", text)

    def test_the_prompt_names_only_what_the_record_lists(self):
        failed = [{"cmd": "make", "ok": False, "error": "boom"}]
        for extra, end in ((dict(recent_commands_or_errors=failed), "Do not repeat the failed commands listed above."),
                           (dict(recent_commands_or_errors=failed, open_blockers=["b"]), "Do not repeat the failed commands or blockers listed above."),
                           (dict(recent_commands_or_errors=[{"cmd": "make", "ok": True}]), "before you edit.")):
            text = handoff.prompt(dict(envelope.build(None, tempfile.gettempdir()), **extra), exported=True)
            self.assertTrue(text.endswith(end), text)


class Cli(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.box = seed(cls._tmp.name)
        cls.env = cli_env(cls._tmp.name)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def hcp(self, *args, env=None):
        return run_cli(("handoff",) + args, env=env or self.env, cwd=self.box["repo"])

    def test_prompt_is_the_default_format(self):
        r = self.hcp("claude_code", "--to", "gemini")
        out = r.stdout.decode()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Continue work from a Claude Code session", out)
        self.assertIn("Verify git state first", out)
        for secret in SECRETS:
            self.assertNotIn(secret, out)

    def test_cmd_is_a_launch_line_for_each_target(self):
        for target, mod in adapters.ADAPTERS.items():
            if not mod.launch("x"):
                continue
            r = self.hcp("claude_code", "--to", target, "--format", "cmd")
            self.assertEqual(r.returncode, 0)
            argv = shlex.split(r.stdout.decode())
            self.assertEqual(argv[0], mod.launch("x")[0])
            self.assertIn("Continue work from", " ".join(argv))
            self.assertTrue(r.stdout.decode().endswith("\n"))

    def test_json_other_target_has_no_resume_argv(self):
        r = self.hcp("claude_code", "--to", "codex", "--format", "json")
        doc = json.loads(r.stdout)
        self.assertEqual(set(doc), {"checkpoint", "target", "capability", "launch_mode", "argv"})
        self.assertEqual(doc["target"], "codex")
        self.assertEqual(doc["argv"][0], "codex")
        self.assertEqual(validate.errors(doc["checkpoint"]), [])
        self.assertLessEqual(tokens.count_json(doc["checkpoint"]), 500)

    def test_json_same_target_adds_resume_argv(self):
        for target, sid in self.box["ids"].items():
            doc = json.loads(self.hcp(target, "--to", target, "--format", "json").stdout)
            self.assertEqual(doc["resume_argv"], handoff.resume(target, sid), target)

    def test_alias_target_and_from_session(self):
        doc = json.loads(self.hcp("claude", "--to", "claude", "--format", "json").stdout)
        self.assertEqual(doc["target"], "claude_code")
        self.assertIn("resume_argv", doc)
        sid = self.box["ids"]["codex"]
        doc = json.loads(self.hcp("auto", "--from-session", sid, "--to", "gemini", "--format", "json").stdout)
        self.assertEqual(doc["checkpoint"]["session_id"], sid)

    def test_clipboard_copies_the_prompt(self):
        with tempfile.TemporaryDirectory() as d:
            sink = os.path.join(d, "clip.txt")
            tool = os.path.join(d, "bin", "pbcopy")
            os.makedirs(os.path.dirname(tool))
            with open(tool, "w") as f:
                f.write("#!/bin/sh\nexec /bin/cat > %s\n" % shlex.quote(sink))
            os.chmod(tool, os.stat(tool).st_mode | stat.S_IXUSR)
            r = self.hcp("claude_code", "--to", "codex", "--clipboard",
                         env=cli_env(self._tmp.name, PATH=os.path.dirname(tool)))
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("clipboard", r.stdout.decode())
            with open(sink, encoding="utf-8") as f:
                self.assertIn("Continue work from a Claude Code session", f.read())

    def test_clipboard_without_a_tool_exits_3_and_still_prints(self):
        with tempfile.TemporaryDirectory() as empty:
            r = self.hcp("claude_code", "--to", "codex", "--clipboard", env=cli_env(self._tmp.name, PATH=empty))
            self.assertEqual(r.returncode, 3)
            self.assertIn("Continue work from", r.stdout.decode())
            self.assertIn("clipboard", r.stderr.decode())


if __name__ == "__main__":
    unittest.main()
