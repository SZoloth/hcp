"""The CLI through a real subprocess against a seeded sandbox of harness stores."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from hcp import adapters, core, schema, tokens, validate
from tests.fixtures import cli_env, run_cli, seed

SECRETS = ("sk-ant-", "ghp_", "AKIA", "/Users/alice", "eyJhbGci")


def text(b: bytes) -> str:
    return b.decode("utf-8")


class SandboxCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.box = seed(cls._tmp.name)
        cls.repo = cls.box["repo"]
        cls.env = cli_env(cls._tmp.name)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def hcp(self, *args, cwd=None, input=None, env=None):
        return run_cli(args, env=env or self.env, cwd=cwd or self.repo, input=input)

    def assertNoSecrets(self, s: str):
        for secret in SECRETS:
            self.assertNotIn(secret, s)


class HelpAndUsage(SandboxCase):
    def test_help_goes_to_stdout_and_exits_0(self):
        for args in ([], ["status"], ["checkpoint"], ["handoff"], ["watch"], ["inspect"], ["schema"], ["guide"]):
            r = self.hcp(*args, "--help")
            self.assertEqual(r.returncode, 0, args)
            self.assertIn("usage", text(r.stdout).lower())
            self.assertEqual(r.stderr, b"")

    def test_version(self):
        r = self.hcp("--version")
        self.assertEqual((r.returncode, text(r.stdout)), (0, "hcp 0.1.0\n"))

    def test_bad_calls_exit_2_and_point_to_help(self):
        calls = [
            [], ["nope"], ["--definitely-not-a-flag"], ["status", "--bogus"], ["status", "--harness", "vim"],
            ["status", "--warn-pct", "95", "--critical-pct", "80"], ["status", "--limit", "0"],
            ["status", "--cwd", "/definitely/not/here"],
            ["checkpoint", "--max-tokens", "501"], ["checkpoint", "--max-tokens", "219"],
            ["checkpoint", "claude", "--transcript", "x"], ["checkpoint", "--transcript", "/nope/x.jsonl"],
            ["handoff"], ["handoff", "claude"], ["handoff", "claude", "--to", "nope"],
            ["handoff", "claude", "--to", "codex", "--format", "xml"],
            ["watch", "--once", "--interval", "2"], ["watch", "--interval", "0"],
            ["inspect"], ["inspect", "/definitely/not/here.json"],
        ]
        for args in calls:
            r = self.hcp(*args)
            err = text(r.stderr)
            self.assertEqual(r.returncode, 2, (args, err))
            self.assertTrue("--help" in err or "usage" in err, (args, err))
            self.assertNotIn("Traceback", err)
            self.assertEqual(r.stdout, b"", args)

    def test_unknown_target_names_the_valid_ones(self):
        err = text(self.hcp("handoff", "claude", "--to", "nope").stderr)
        for name in ("claude_code", "codex", "gemini", "opencode"):
            self.assertIn(name, err)


class Status(SandboxCase):
    def test_table_lists_every_harness_and_flags_pressure(self):
        r = self.hcp("status")
        out = text(r.stdout)
        self.assertEqual(r.returncode, 1, out)
        for name in ("claude_code", "codex", "gemini", "opencode"):
            self.assertIn(name, out)
        self.assertIn("rate_limited", out)
        self.assertTrue(out.startswith("HARNESS"))
        self.assertNoSecrets(out)

    def test_json_rows(self):
        r = self.hcp("status", "--json")
        rows = {s["harness"]: s for s in json.loads(r.stdout)["sessions"]}
        self.assertEqual(set(rows), {"claude_code", "codex", "gemini", "opencode"})
        self.assertEqual(rows["claude_code"]["level"], "rate_limited")
        self.assertAlmostEqual(rows["claude_code"]["context_pct"], 82.0, delta=1.0)
        self.assertEqual(rows["codex"]["level"], "ok")
        self.assertEqual(rows["claude_code"]["session_id"], self.box["ids"]["claude_code"])
        self.assertEqual(r.returncode, 1)

    def test_newest_first(self):
        rows = json.loads(self.hcp("status", "--json").stdout)["sessions"]
        ages = [s["age_s"] for s in rows]
        self.assertEqual(ages, sorted(ages))
        self.assertEqual(rows[0]["harness"], "claude_code")

    def test_harness_filter_and_thresholds(self):
        r = self.hcp("status", "--harness", "codex", "--json")
        self.assertEqual(r.returncode, 0)
        self.assertEqual([s["harness"] for s in json.loads(r.stdout)["sessions"]], ["codex"])
        r = self.hcp("status", "--harness", "codex", "--warn-pct", "30", "--json")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(json.loads(r.stdout)["sessions"][0]["level"], "warn")
        r = self.hcp("status", "--harness", "codex", "--warn-pct", "30", "--critical-pct", "40", "--json")
        self.assertEqual(json.loads(r.stdout)["sessions"][0]["level"], "critical")

    def test_alias_harness(self):
        r = self.hcp("status", "--harness", "claude", "--json")
        self.assertEqual([s["harness"] for s in json.loads(r.stdout)["sessions"]], ["claude_code"])

    def test_limit(self):
        self.assertEqual(len(json.loads(self.hcp("status", "--json", "--limit", "2").stdout)["sessions"]), 2)

    def test_subdirectory_of_the_repo_sees_repo_sessions(self):
        sub = os.path.join(self.repo, "pkg")
        os.makedirs(sub, exist_ok=True)
        if not os.path.isdir(os.path.join(self.repo, ".git")):
            self.skipTest("git is not installed")
        rows = json.loads(self.hcp("status", "--json", cwd=sub).stdout)["sessions"]
        self.assertEqual(len(rows), 4)

    def test_other_project_has_nothing_unless_all(self):
        with tempfile.TemporaryDirectory() as other:
            r = self.hcp("status", cwd=other)
            self.assertEqual(r.returncode, 0)
            self.assertIn("no sessions found", text(r.stdout))
            self.assertEqual(json.loads(self.hcp("status", "--json", cwd=other).stdout), {"sessions": []})
            r = self.hcp("status", "--all", "--json", cwd=other)
            self.assertEqual(len(json.loads(r.stdout)["sessions"]), 4)
            self.assertEqual(r.returncode, 1)

    def test_empty_home_is_exit_0(self):
        with tempfile.TemporaryDirectory() as empty:
            r = run_cli(["status", "--all"], env=cli_env(empty), cwd=empty)
            self.assertEqual(r.returncode, 0)
            self.assertIn("no sessions found", text(r.stdout))


class Checkpoint(SandboxCase):
    def cp(self, *args, **kw):
        r = self.hcp("checkpoint", *args, **kw)
        self.assertEqual(r.returncode, 0, text(r.stderr))
        out = text(r.stdout)
        self.assertNoSecrets(out)
        return json.loads(out)

    def test_auto_picks_the_newest_session_and_is_valid(self):
        cp = self.cp()
        self.assertEqual(validate.errors(cp), [])
        self.assertLessEqual(tokens.count_json(cp), 450)
        self.assertEqual(cp["source_harness"], "claude_code")
        self.assertEqual(cp["session_id"], self.box["ids"]["claude_code"])
        self.assertEqual(cp["pressure"]["level"], "rate_limited")
        self.assertTrue(cp["recent_intents"])
        self.assertTrue(set(schema.REQUIRED) <= set(cp))
        for key in ("last_assistant_state", "next_action", "open_blockers"):
            self.assertIn(key, cp)   # the fields that survive a tight budget longest

    def test_each_harness_by_name_alias_and_id(self):
        for harness, sid in self.box["ids"].items():
            for source in (harness, sid):
                cp = self.cp(source)
                self.assertEqual((cp["source_harness"], cp["session_id"]), (harness, sid), source)
                self.assertEqual(validate.errors(cp), [])
        self.assertEqual(self.cp("claude")["source_harness"], "claude_code")

    def test_git_state_is_captured(self):
        if not self.box["git"]:
            self.skipTest("git is not installed")
        cp = self.cp("--max-tokens", "500")
        self.assertRegex(cp["head_sha"], r"^[0-9a-f]{8}$")
        # diff_stat is recoverable with `git diff`, so a full session drops it first; a git-only
        # checkpoint has room for it
        empty = os.path.join(self._tmp.name, "empty-home")
        os.makedirs(empty, exist_ok=True)
        r = self.hcp("checkpoint", env=dict(self.env, CLAUDE_CONFIG_DIR=empty, CODEX_HOME=empty,
                                            GEMINI_CLI_HOME=empty, OPENCODE_DATA_DIR=empty))
        self.assertIn("1 file changed", json.loads(r.stdout)["diff_stat"])
        for f in cp.get("dirty_files", []):
            self.assertIn("app.py", f)
        self.assertEqual(cp["repo_root"], "~/code/app")   # scrubbed: no sandbox path leaks
        # at the default budget the diff stat is the first thing to go; the head and branch stay
        default = self.cp()
        self.assertEqual((default["branch"], default["repo_root"]), ("main", "~/code/app"))

    def test_max_tokens_is_honoured(self):
        self.assertLessEqual(tokens.count_json(self.cp("--max-tokens", "380")), 380)

    def test_the_smallest_allowed_budget_fits_every_harness_with_a_real_session_id(self):
        from hcp import cli
        self.assertEqual(cli.MIN_TOKENS, 220)
        for harness, sid in self.box["ids"].items():
            with self.subTest(harness=harness):
                cp = self.cp(sid, "--max-tokens", str(cli.MIN_TOKENS))
                self.assertEqual(cp["session_id"], sid)
                self.assertEqual(validate.errors(cp), [])
                self.assertLessEqual(tokens.count_json(cp), cli.MIN_TOKENS)
        self.assertEqual(self.hcp("checkpoint", "--max-tokens", str(cli.MIN_TOKENS - 1)).returncode, 2)

    def test_the_minimum_leaves_headroom_over_the_skeleton_of_a_uuid_session(self):
        from hcp import cli, envelope
        from hcp.model import Event, Ref, Session, Signals
        uuid = "7d1c9a52-3b0e-4f10-9c2a-0d6e5f4a8b11"
        sig = Signals(context_tokens=200000, context_window=200000, rate_limited=True, rate_limit_note="x" * 300,
                      resets_at="2026-12-21T23:00:00Z", quota_used_pct=100.0)
        for harness in ("claude_code", "gemini_cli"):
            sess = Session(Ref(harness, uuid, "/x/t.jsonl", "", 0.0), sig, [Event("user", "ask %d" % i) for i in range(300)],
                           "claude-opus-4-5-20251101", "feature/a-long-branch-name", "2026-12-21T18:04:11Z", 1, True)
            with self.subTest(harness=harness):
                cp = envelope.build(sess, self.repo, max_tokens=cli.MIN_TOKENS)
                self.assertEqual(cp["session_id"], uuid)
                self.assertLessEqual(tokens.count_json(cp), cli.MIN_TOKENS)
                with self.assertRaises(ValueError):
                    envelope.build(sess, self.repo, max_tokens=cli.MIN_TOKENS - 40)

    def test_a_budget_below_the_skeleton_is_a_usage_error(self):
        r = self.hcp("checkpoint", "--max-tokens", "150")
        self.assertEqual(r.returncode, 2)
        self.assertIn("--max-tokens", text(r.stderr))
        self.assertIn("--help", text(r.stderr))

    def test_markdown(self):
        r = self.hcp("checkpoint", "codex", "--format", "md")
        out = text(r.stdout)
        self.assertEqual(r.returncode, 0)
        self.assertTrue(out.startswith("# Handoff"))
        self.assertNoSecrets(out)

    def test_out_writes_atomically_and_prints_a_receipt(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "cp.json")
            r = self.hcp("checkpoint", "claude_code", "--out", path)
            self.assertEqual(r.returncode, 0)
            self.assertIn("wrote %s" % path, text(r.stdout))
            self.assertEqual(os.listdir(d), ["cp.json"])
            with open(path, encoding="utf-8") as f:
                self.assertEqual(validate.errors(json.load(f)), [])

    def test_no_session_falls_back_to_git_only(self):
        with tempfile.TemporaryDirectory() as d:
            if shutil.which("git"):
                subprocess.run(["git", "init", "-q", d], check=True, env=cli_env(self._tmp.name))
            r = self.hcp("checkpoint", cwd=d)
            self.assertEqual(r.returncode, 0)
            self.assertIn("git-only", text(r.stderr))
            self.assertEqual(validate.errors(json.loads(r.stdout)), [])
            r = self.hcp("checkpoint", "no-such-session-id", cwd=d)
            self.assertEqual(r.returncode, 1)
            self.assertEqual(r.stdout, b"")
            self.assertIn("no session with id no-such-session-id", text(r.stderr))
            r = self.hcp("checkpoint", "codex", cwd=d)
            self.assertEqual(r.returncode, 1)
            self.assertIn("no codex session", text(r.stderr))

    def test_transcript(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "chat.jsonl")
            with open(path, "w", encoding="utf-8") as f:
                for rec in ({"role": "user", "content": "Add a retry to fetch()"},
                            {"role": "assistant", "content": "Adding a retry loop now."},
                            {"type": "command", "command": "pytest -q", "exit_code": 1, "stderr": "1 failed"}):
                    f.write(json.dumps(rec) + "\n")
            cp = self.cp("--transcript", path)
            self.assertEqual(validate.errors(cp), [])
            self.assertIn("Add a retry to fetch()", cp["recent_intents"])


class Inspect(SandboxCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.good = os.path.join(self.dir.name, "good.json")
        self.hcp("checkpoint", "--out", self.good)

    def test_valid_file_and_stdin(self):
        r = self.hcp("inspect", self.good)
        out = text(r.stdout)
        self.assertEqual(r.returncode, 0, out)
        self.assertTrue(out.startswith("valid\n"))
        self.assertIn("/ 500", out)
        self.assertIn("pressure", out)
        with open(self.good, "rb") as f:
            r = self.hcp("inspect", "-", input=f.read())
        self.assertEqual((r.returncode, text(r.stdout).splitlines()[0]), (0, "valid"))

    def test_invalid_and_over_budget_are_findings(self):
        with open(self.good, encoding="utf-8") as f:
            cp = json.load(f)
        broken = dict(cp)
        del broken["pressure"]
        r = self.hcp("inspect", "-", input=json.dumps(broken).encode())
        self.assertEqual(r.returncode, 1)
        self.assertTrue(text(r.stdout).startswith("invalid"))
        fat = dict(cp, recent_intents=["word " * 70] * 12, files_touched=["pkg/%03d/module.py" % i for i in range(60)])
        r = self.hcp("inspect", "-", input=json.dumps(fat).encode())
        self.assertEqual(r.returncode, 1)
        self.assertIn("over budget", text(r.stdout))

    def test_garbage_input_is_a_finding_not_a_traceback(self):
        for blob in (b"\xff\xfe\x00{", b"not json at all", b"", b"[1, 2", b"[" * 100000):
            r = self.hcp("inspect", "-", input=blob)
            self.assertEqual(r.returncode, 1, blob[:10])
            self.assertIn("not JSON", text(r.stdout))
            self.assertNotIn(b"Traceback", r.stderr)

    def test_non_object_json_is_invalid(self):
        for blob in (b"[]", b"7", b"null", b'"x"'):
            r = self.hcp("inspect", "-", input=blob)
            self.assertEqual(r.returncode, 1, blob)
            self.assertNotIn(b"Traceback", r.stderr)

    def test_directory_is_a_usage_error(self):
        self.assertEqual(self.hcp("inspect", self.dir.name).returncode, 2)


class SchemaAndGuide(SandboxCase):
    def test_schema_is_the_module_schema(self):
        r = self.hcp("schema")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(json.loads(r.stdout), schema.SCHEMA)
        self.assertTrue(text(r.stdout).endswith("}\n"))

    def test_guide_is_short_and_covers_every_command(self):
        r = self.hcp("guide")
        out = text(r.stdout)
        self.assertEqual(r.returncode, 0)
        self.assertLessEqual(tokens.count(out), 450)
        for word in ("status", "checkpoint", "handoff", "watch", "inspect", "schema", "HCP_CONTEXT_WINDOW", "Exit"):
            self.assertIn(word, out)


class Core(SandboxCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, self.box["env"])
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_sessions_across_adapters_newest_first(self):
        refs = core.sessions(self.repo)
        self.assertEqual([r.harness for r in refs], ["claude_code", "codex", "gemini", "opencode"])
        self.assertEqual(len(core.sessions(self.repo, limit=2)), 2)
        self.assertEqual([r.harness for r in core.sessions(self.repo, "codex")], ["codex"])
        self.assertEqual(core.sessions(self.repo, "no-such-harness"), [])

    def test_resolve(self):
        self.assertEqual(core.resolve(None, self.repo).harness, "claude_code")
        self.assertEqual(core.resolve("auto", self.repo).harness, "claude_code")
        self.assertEqual(core.resolve("Codex", self.repo).harness, "codex")
        self.assertEqual(core.resolve("claude-code", self.repo).harness, "claude_code")
        self.assertEqual(core.resolve(self.box["ids"]["gemini"], "/").harness, "gemini")
        self.assertIsNone(core.resolve("no-such-id", self.repo))
        with tempfile.TemporaryDirectory() as other:
            self.assertIsNone(core.resolve("codex", other))

    def test_status_rows_match_refs_one_to_one(self):
        refs = core.sessions(self.repo)
        rows = core.status_rows(refs, 75, 90)
        self.assertEqual([r["harness"] for r in rows], [r.harness for r in refs])
        self.assertEqual(core.worst_level(rows), "rate_limited")
        self.assertEqual(core.most_pressured(rows), 0)
        self.assertEqual(core.worst_level([]), "unknown")

    def test_a_failing_adapter_is_reported_not_fatal(self):
        errors = []
        with mock.patch.object(adapters.codex, "discover", side_effect=RuntimeError("boom")):
            refs = core.sessions(self.repo, errors=errors)
        self.assertEqual(len(refs), 3)
        self.assertEqual(len(errors), 1)
        self.assertIn("boom", errors[0])

    def test_write_atomic(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "f.txt")
            self.assertTrue(core.write_atomic(path, "a", only_if_changed=True))
            self.assertFalse(core.write_atomic(path, "a", only_if_changed=True))
            self.assertTrue(core.write_atomic(path, "a"))
            self.assertTrue(core.write_atomic(path, "b", only_if_changed=True))
            self.assertEqual(os.listdir(d), ["f.txt"])


if __name__ == "__main__":
    unittest.main()
