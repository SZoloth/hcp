"""The Cursor adapter through the real CLI: status, checkpoint, handoff (as source and target) and watch."""
from __future__ import annotations

import json
import os
import shlex
import tempfile
import time
import unittest
from pathlib import Path

from hcp import tokens, validate
from tests.fixtures import cli_env, run_cli, seed
from tests.fixtures import cursor as fx

SECRETS = ("sk-ant-", "ghp_", "AKIA", "/Users/alice", "eyJhbGci")


def text(b: bytes) -> str:
    return b.decode("utf-8")


def cursor_only(directory: str, **kw) -> dict:
    """A repo whose only session is a Cursor chat."""
    root = Path(os.path.realpath(directory))
    (root / "home").mkdir()
    repo = root / "home" / "code" / "app"
    repo.mkdir(parents=True)
    kw.setdefault("session_id", "cursor-only-1")
    kw.setdefault("mtime", time.time() - 60)
    fx.write_session(root / "home", str(repo), **kw)
    return {"repo": str(repo), "env": cli_env(root), "root": root}


class Seeded(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.box = seed(cls._tmp.name, cursor=True)
        cls.repo = cls.box["repo"]
        cls.env = cli_env(cls._tmp.name)
        cls.sid = cls.box["ids"]["cursor"]

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def hcp(self, *args, env=None):
        return run_cli(args, env=env or self.env, cwd=self.repo)


class Status(Seeded):
    def test_table_lists_cursor(self):
        r = self.hcp("status")
        out = text(r.stdout)
        self.assertIn("cursor", out)
        self.assertIn(self.sid[:8], out)
        self.assertIn(fx.MODEL, out)
        for secret in SECRETS:
            self.assertNotIn(secret, out)

    def test_json_row(self):
        r = self.hcp("status", "--harness", "cursor", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        (row,) = json.loads(r.stdout)["sessions"]
        self.assertEqual((row["harness"], row["session_id"], row["model"], row["level"]),
                         ("cursor", self.sid, fx.MODEL, "ok"))
        self.assertEqual((row["context_tokens"], row["context_window"]), (104_000, 200_000))
        self.assertAlmostEqual(row["context_pct"], 52.0, delta=0.1)
        self.assertFalse(row["stale"])

    def test_cursor_is_found_from_a_subdirectory_of_the_repo(self):
        sub = os.path.join(self.repo, "pkg")
        os.makedirs(sub, exist_ok=True)
        r = run_cli(["status", "--harness", "cursor", "--json"], env=self.env, cwd=sub)
        self.assertEqual([s["harness"] for s in json.loads(r.stdout)["sessions"]], ["cursor"])

    def test_without_a_cursor_store_it_is_simply_absent(self):
        empty = os.path.join(self._tmp.name, "no-cursor")
        os.makedirs(empty, exist_ok=True)
        r = self.hcp("status", "--json", env=dict(self.env, CURSOR_DATA_DIR=empty))
        harnesses = {s["harness"] for s in json.loads(r.stdout)["sessions"]}
        self.assertNotIn("cursor", harnesses)
        self.assertIn("claude_code", harnesses)

    def test_rate_limited_chat_is_flagged(self):
        with tempfile.TemporaryDirectory() as d:
            box = cursor_only(d, rate_limited=True)
            r = run_cli(["status", "--json"], env=box["env"], cwd=box["repo"])
            (row,) = json.loads(r.stdout)["sessions"]
            self.assertEqual((row["level"], row["rate_limited"], r.returncode), ("rate_limited", True, 1))
            self.assertEqual(row["note"], fx.RATE_LIMIT_MESSAGE)


class Checkpoint(Seeded):
    def cp(self, *args):
        r = self.hcp("checkpoint", "cursor", "--format", "json", *args)
        self.assertEqual(r.returncode, 0, text(r.stderr))
        self.assertNotIn(b"Traceback", r.stderr)
        for secret in SECRETS:
            self.assertNotIn(secret, text(r.stdout))
        return json.loads(r.stdout)

    def test_valid_small_and_scrubbed(self):
        cp = self.cp()
        self.assertEqual(validate.errors(cp), [])
        self.assertEqual((cp["source_harness"], cp["session_id"]), ("cursor", self.sid))
        self.assertLessEqual(tokens.count_json(cp), 450)
        self.assertEqual(cp["repo_root"], "~/code/app")

    def test_carries_the_slice(self):
        cp = self.cp("--max-tokens", "500")
        self.assertTrue(any("Fix the failing login tests" in t for t in cp["recent_intents"]), cp["recent_intents"])
        flat = json.dumps(cp)
        self.assertIn("npm run build", flat)
        self.assertIn("auth.py", flat)

    def test_by_session_id_and_by_prefix(self):
        for source in (self.sid, self.sid[:8]):
            r = self.hcp("checkpoint", source, "--format", "json")
            self.assertEqual(r.returncode, 0, text(r.stderr))
            self.assertEqual(json.loads(r.stdout)["source_harness"], "cursor")

    def test_markdown_passes_through_inspect(self):
        r = self.hcp("checkpoint", "cursor", "--format", "md")
        self.assertEqual(r.returncode, 0)
        self.assertTrue(text(r.stdout).startswith("# Handoff"))
        for secret in SECRETS:
            self.assertNotIn(secret, text(r.stdout))
        inspect = run_cli(["inspect", "-"], env=self.env, cwd=self.repo,
                          input=self.hcp("checkpoint", "cursor", "--format", "json").stdout)
        self.assertEqual(inspect.returncode, 0, text(inspect.stdout))

    def test_a_huge_chat_still_checkpoints_inside_the_budget(self):
        with tempfile.TemporaryDirectory() as d:
            box = cursor_only(d, pad_bytes=6_000_000)
            t0 = time.monotonic()
            r = run_cli(["checkpoint", "cursor", "--format", "json"], env=box["env"], cwd=box["repo"])
            self.assertEqual(r.returncode, 0, text(r.stderr))
            self.assertLess(time.monotonic() - t0, 20)
            cp = json.loads(r.stdout)
            self.assertEqual(validate.errors(cp), [])
            self.assertLessEqual(tokens.count_json(cp), 450)


class Handoff(Seeded):
    def test_to_cursor_prints_a_cursor_agent_command(self):
        r = self.hcp("handoff", "codex", "--to", "cursor", "--format", "cmd")
        self.assertEqual(r.returncode, 0, text(r.stderr))
        argv = shlex.split(text(r.stdout))
        self.assertEqual(argv[0], "cursor-agent")
        self.assertEqual(len(argv), 2)
        self.assertIn("Continue work from a Codex CLI session", argv[1])
        for secret in SECRETS:
            self.assertNotIn(secret, argv[1])

    def test_to_cursor_json(self):
        r = self.hcp("handoff", "claude_code", "--to", "cursor", "--format", "json")
        doc = json.loads(r.stdout)
        self.assertEqual(doc["target"], "cursor")
        self.assertEqual(doc["argv"][0], "cursor-agent")
        self.assertNotIn("resume_argv", doc)

    def test_from_cursor_to_another_harness(self):
        r = self.hcp("handoff", "cursor", "--to", "codex", "--format", "json")
        doc = json.loads(r.stdout)
        self.assertEqual(doc["checkpoint"]["source_harness"], "cursor")
        self.assertEqual(doc["argv"][0], "codex")
        self.assertIn("Continue work from a Cursor session", doc["argv"][-1])
        self.assertLessEqual(tokens.count_json(doc["checkpoint"]), 450)

    def test_cursor_to_cursor_adds_the_resume_command(self):
        doc = json.loads(self.hcp("handoff", "cursor", "--to", "cursor", "--format", "json").stdout)
        self.assertEqual(doc["resume_argv"], ["cursor-agent", "--resume", self.sid])

    def test_unknown_target_lists_cursor(self):
        r = self.hcp("handoff", "cursor", "--to", "nope")
        self.assertEqual(r.returncode, 2)
        self.assertIn("cursor", text(r.stderr))


class Watch(unittest.TestCase):
    def test_once_writes_the_handoff_files_for_a_cursor_chat(self):
        with tempfile.TemporaryDirectory() as d:
            box = cursor_only(d, context_pct=80.0)
            r = run_cli(["watch", "--once"], env=box["env"], cwd=box["repo"])
            self.assertEqual(r.returncode, 1, text(r.stderr))
            out = Path(box["repo"]) / ".hcp"
            cp = json.loads((out / "latest.json").read_text(encoding="utf-8"))
            self.assertEqual(validate.errors(cp), [])
            self.assertEqual((cp["source_harness"], cp["pressure"]["level"]), ("cursor", "warn"))
            self.assertTrue((out / "HANDOFF.md").read_text(encoding="utf-8").startswith("# Handoff"))
            for secret in SECRETS:
                self.assertNotIn(secret, (out / "latest.json").read_text(encoding="utf-8"))

    def test_a_calm_chat_writes_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            box = cursor_only(d, context_pct=20.0)
            r = run_cli(["watch", "--once"], env=box["env"], cwd=box["repo"])
            self.assertEqual(r.returncode, 0, text(r.stderr))
            self.assertFalse((Path(box["repo"]) / ".hcp" / "latest.json").exists())


if __name__ == "__main__":
    unittest.main()
