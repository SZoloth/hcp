"""Failure edges: closed pipes and stdin, bad bytes, deadlines, output ceilings, and a cross-harness handoff."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

from hcp import tokens, validate
from tests.fixtures import cli_env, run_cli, seed

SECRETS = ("sk-ant-", "ghp_", "AKIA", "/Users/alice", "eyJhbGci")
DEADLINE_S = 5.0
CEILING = 64 * 1024


class Chaos(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.box = seed(cls._tmp.name)
        cls.repo = cls.box["repo"]
        cls.env = cli_env(cls._tmp.name)
        cls.good = os.path.join(cls._tmp.name, "good.json")
        run_cli(["checkpoint", "--out", cls.good], env=cls.env, cwd=cls.repo)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def spawn(self, args, **kw):
        return subprocess.Popen([sys.executable, "-m", "hcp"] + list(args), env=self.env, cwd=self.repo,
                                stderr=subprocess.PIPE, **kw)

    def assertClean(self, stderr: bytes, what):
        for bad in (b"Traceback", b"BrokenPipeError", b"EPIPE", b"panicked"):
            self.assertNotIn(bad, stderr, what)

    def test_reader_closes_before_the_first_byte(self):
        for args in (["status"], ["status", "--json"], ["checkpoint"], ["schema"], ["guide"],
                     ["handoff", "claude_code", "--to", "codex"], ["inspect", self.good]):
            p = self.spawn(args, stdout=subprocess.PIPE, stdin=subprocess.DEVNULL)
            p.stdout.close()
            err = p.stderr.read()
            code = p.wait(timeout=20)
            p.stderr.close()
            self.assertIn(code, (0, 1), (args, err))
            self.assertClean(err, args)

    def test_reader_closes_after_one_byte(self):
        for args in (["status", "--all"], ["checkpoint"], ["schema"]):
            p = self.spawn(args, stdout=subprocess.PIPE, stdin=subprocess.DEVNULL)
            p.stdout.read(1)
            p.stdout.close()
            err = p.stderr.read()
            code = p.wait(timeout=20)
            p.stderr.close()
            self.assertIn(code, (0, 1), (args, err))
            self.assertClean(err, args)

    def test_watch_loop_with_a_closed_reader_exits_0(self):
        p = self.spawn(["watch", "--interval", "0.1", "--for", "5"], stdout=subprocess.PIPE, stdin=subprocess.DEVNULL)
        p.stdout.close()
        err = p.stderr.read()
        self.assertEqual(p.wait(timeout=20), 0, err)
        p.stderr.close()
        self.assertClean(err, "watch")

    def test_closed_stdin(self):
        for args in (["status"], ["checkpoint"], ["inspect", self.good], ["guide"]):
            p = self.spawn(args, stdout=subprocess.PIPE, preexec_fn=lambda: os.close(0))
            out, err = p.communicate(timeout=20)
            self.assertIn(p.returncode, (0, 1), (args, err))
            self.assertClean(err, args)
        p = self.spawn(["inspect", "-"], stdout=subprocess.PIPE, preexec_fn=lambda: os.close(0))
        out, err = p.communicate(timeout=20)
        self.assertEqual(p.returncode, 2, err)
        self.assertIn(b"--help", err + out)
        self.assertClean(err, "inspect -")

    def test_dev_null_stdin(self):
        for args in (["status"], ["checkpoint"], ["handoff", "codex", "--to", "claude"], ["schema"]):
            p = self.spawn(args, stdout=subprocess.PIPE, stdin=subprocess.DEVNULL)
            out, err = p.communicate(timeout=20)
            self.assertIn(p.returncode, (0, 1), (args, err))
            self.assertClean(err, args)
        r = run_cli(["inspect", "-"], env=self.env, cwd=self.repo, input=b"")
        self.assertEqual(r.returncode, 1)
        self.assertIn(b"not JSON", r.stdout)

    def test_invalid_utf8_on_stdin(self):
        for blob in (b"\xff\xfe\xfd", b'{"schema": "\xc3\x28"}', b"\x80" * 70000):
            r = run_cli(["inspect", "-"], env=self.env, cwd=self.repo, input=blob)
            self.assertEqual(r.returncode, 1, blob[:8])
            self.assertIn(b"not JSON", r.stdout)
            self.assertClean(r.stderr, blob[:8])

    def test_stdin_is_never_read_by_other_commands(self):
        p = self.spawn(["status", "--json"], stdout=subprocess.PIPE, stdin=subprocess.PIPE)
        out, err = p.communicate(timeout=20)
        self.assertEqual(p.returncode, 1, err)
        self.assertEqual(len(json.loads(out)["sessions"]), 4)

    def test_every_command_finishes_inside_the_deadline_and_under_the_ceiling(self):
        calls = [
            ["status"], ["status", "--json"], ["status", "--all"], ["checkpoint"], ["checkpoint", "--format", "md"],
            ["checkpoint", "codex", "--max-tokens", "400"], ["handoff", "claude_code", "--to", "codex"],
            ["handoff", "claude_code", "--to", "gemini", "--format", "json"],
            ["handoff", "opencode", "--to", "claude_code", "--format", "cmd"], ["inspect", self.good],
            ["schema"], ["guide"], ["watch", "--once"], ["--help"],
        ]
        for args in calls:
            start = time.monotonic()
            r = run_cli(args, env=self.env, cwd=self.repo)
            took = time.monotonic() - start
            self.assertLess(took, DEADLINE_S, (args, took))
            self.assertLess(len(r.stdout), CEILING, args)
            self.assertIn(r.returncode, (0, 1), (args, r.stderr))
            self.assertClean(r.stderr, args)

    def test_a_huge_store_line_does_not_break_status_or_checkpoint(self):
        with tempfile.TemporaryDirectory() as d:
            box = seed(d)
            with open(box["paths"]["claude_code"], "ab") as f:
                f.write(b'{"type":"attachment","blob":"' + b"x" * (3 << 20) + b'"}\n')
            env = cli_env(d)
            start = time.monotonic()
            for args in (["status", "--json"], ["checkpoint", "claude_code"]):
                r = run_cli(args, env=env, cwd=box["repo"])
                self.assertIn(r.returncode, (0, 1), (args, r.stderr))
                self.assertClean(r.stderr, args)
            self.assertLess(time.monotonic() - start, 2 * DEADLINE_S)
            cp = json.loads(run_cli(["checkpoint", "claude_code"], env=env, cwd=box["repo"]).stdout)
            self.assertTrue(cp["recent_intents"])

    def test_unreadable_store_entries_do_not_crash(self):
        with tempfile.TemporaryDirectory() as d:
            box = seed(d)
            for name, blob in (("junk.jsonl", b"\xff\xfe not json\n{{{\n"), ("empty.jsonl", b"")):
                folder = os.path.dirname(box["paths"]["claude_code"])
                with open(os.path.join(folder, name), "wb") as f:
                    f.write(blob)
            r = run_cli(["status", "--json"], env=cli_env(d), cwd=box["repo"])
            self.assertIn(r.returncode, (0, 1), r.stderr)
            self.assertClean(r.stderr, "status")
            json.loads(r.stdout)


class CrossHarness(unittest.TestCase):
    def test_claude_session_resumes_in_codex_without_leaking_secrets(self):
        with tempfile.TemporaryDirectory() as d:
            box = seed(d)
            env = cli_env(d)
            out = os.path.join(d, "cp.json")
            r = run_cli(["checkpoint", "claude_code", "--out", out], env=env, cwd=box["repo"])
            self.assertEqual(r.returncode, 0, r.stderr)
            with open(out, encoding="utf-8") as f:
                saved_text = f.read()
            self.assertEqual(validate.errors(json.loads(saved_text)), [])

            r = run_cli(["handoff", "claude_code", "--to", "codex", "--format", "json"], env=env, cwd=box["repo"])
            self.assertEqual(r.returncode, 0, r.stderr)
            stdout = r.stdout.decode("utf-8")
            doc = json.loads(stdout)
            cp = doc["checkpoint"]
            self.assertEqual(validate.errors(cp), [])
            self.assertLessEqual(tokens.count_json(cp), 450)
            self.assertEqual(doc["argv"][0], "codex")
            self.assertNotIn("resume_argv", doc)
            self.assertEqual(cp["source_harness"], "claude_code")
            self.assertEqual(cp["session_id"], box["ids"]["claude_code"])
            self.assertEqual(cp["pressure"]["level"], "rate_limited")
            for secret in SECRETS:
                self.assertNotIn(secret, stdout)
                self.assertNotIn(secret, saved_text)
            self.assertGreater(cp["redactions_applied"], 0)
            self.assertIn("Continue work from", doc["argv"][1])


if __name__ == "__main__":
    unittest.main()
