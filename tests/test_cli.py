"""The CLI through a real subprocess against a seeded sandbox of harness stores."""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from hcp import adapters, cli, core, schema, tokens, validate
from hcp.model import Event, Ref, Session, Signals
from hcp.adapters import _common, claude_code, codex, cursor  # noqa: F401  (adapters load on first use; the mocks need the attributes)
from tests.fixtures import claude_code, cli_env, codex, gemini, run_cli, seed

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
        self.assertEqual((r.returncode, text(r.stdout)), (0, "hcp 0.8.1\n"))

    def test_bad_calls_exit_2_and_point_to_help(self):
        calls = [
            [], ["nope"], ["--definitely-not-a-flag"], ["status", "--bogus"], ["status", "--harness", "vim"],
            ["status", "--warn-pct", "95", "--critical-pct", "80"], ["status", "--limit", "0"],
            ["status", "--cwd", "/definitely/not/here"],
            ["checkpoint", "--max-tokens", "2001"], ["checkpoint", "--max-tokens", "219"],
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

    def test_a_bare_call_says_what_hcp_does_and_shows_two_commands_that_work(self):
        r = self.hcp()
        lines = text(r.stderr).splitlines()
        self.assertEqual((r.returncode, r.stdout), (2, b""))
        self.assertTrue(lines[0].endswith("when the first one hits its limit."))
        examples = [ln.split("  ")[1].split()[1:] for ln in lines if ln.startswith("  hcp ")]
        self.assertEqual(examples, [["status"], ["handoff", "--to", "codex"]])
        self.assertIn("HARNESS", text(self.hcp(*examples[0]).stdout))
        self.assertEqual(self.hcp(*examples[1]).returncode, 0)

    def test_the_default_is_the_protocol_ceiling_and_no_switch_raises_it(self):
        self.assertEqual(self.hcp("checkpoint", "--max-tokens", "2000").stdout, self.hcp("checkpoint").stdout)
        self.assertEqual(self.hcp("checkpoint", "--max-tokens", "2001", env=dict(self.env, HCP_TRIAL="1")).returncode, 2)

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

    def test_the_repo_root_sees_a_session_started_in_a_subfolder(self):
        if not os.path.isdir(os.path.join(self.repo, ".git")):
            self.skipTest("git is not installed")
        with tempfile.TemporaryDirectory() as tmp:
            home, env = Path(os.path.realpath(tmp)) / "home", cli_env(tmp)
            repo, web, vendored = home / "app", home / "app" / "web", home / "app" / "vendored"
            for d in (repo / ".git", web, vendored / ".git"):
                d.mkdir(parents=True)
            claude_code.write_session(home, str(vendored), session_id="vendored-1")   # a repo of its own
            self.assertEqual(json.loads(run_cli(["status", "--json"], env=env, cwd=repo).stdout), {"sessions": []})
            gone = claude_code.write_session(home, str(repo / "removed-worktree"), session_id="removed-1")
            self.assertEqual(json.loads(run_cli(["status", "--json"], env=env, cwd=repo).stdout), {"sessions": []})
            gone.unlink()
            claude_code.write_session(home, str(web), session_id="nested-1")
            r = run_cli(["handoff", "claude_code", "--to", "codex", "--format", "json"], env=env, cwd=repo)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads(r.stdout)["checkpoint"]["session_id"], "nested-1")

    def test_a_broken_store_seen_only_while_looking_in_subfolders_does_not_fail_the_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, env = Path(os.path.realpath(tmp)) / "home", cli_env(tmp)
            (home / "app" / ".git").mkdir(parents=True)

            def discover(cwd=None, limit=20):
                if cwd is None:
                    _common.problem("cursor", ValueError("another project's database is damaged"))
                return []
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.dict(os.environ, env), mock.patch.object(adapters.cursor, "discover", discover), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(["checkpoint", "auto", "--cwd", str(home / "app")])
            self.assertEqual(code, 0, err.getvalue())
            self.assertNotIn("damaged", err.getvalue())

    def test_a_home_folder_under_git_is_not_one_big_project(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, env = Path(os.path.realpath(tmp)) / "home", cli_env(tmp)
            (home / ".git").mkdir(parents=True)
            (home / "elsewhere").mkdir()
            claude_code.write_session(home, str(home / "elsewhere"), session_id="elsewhere-1")
            self.assertEqual(json.loads(run_cli(["status", "--json"], env=env, cwd=home).stdout), {"sessions": []})

    def test_a_damaged_gemini_session_is_exit_3_not_an_empty_handoff(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, env = Path(os.path.realpath(tmp)) / "home", cli_env(tmp)
            repo = home / "app"
            repo.mkdir(parents=True)
            path = gemini.write_session(home, str(repo), session_id="66666666-6666-4666-8666-666666666666", fmt="json")
            path.write_bytes(path.read_bytes()[:400])
            r = run_cli(["handoff", "gemini", "--to", "codex"], env=env, cwd=repo)
            self.assertEqual((r.returncode, r.stdout), (3, b""), r.stderr)
            self.assertIn("cannot read session", text(r.stderr))

    def test_other_project_has_nothing_unless_all(self):
        with tempfile.TemporaryDirectory() as other:
            r = self.hcp("status", cwd=other)
            self.assertEqual(r.returncode, 0)
            self.assertIn("no sessions found", text(r.stdout))
            self.assertEqual(json.loads(self.hcp("status", "--json", cwd=other).stdout), {"sessions": []})
            r = self.hcp("status", "--all", "--json", cwd=other)
            rows = json.loads(r.stdout)["sessions"]
            self.assertEqual([row["cwd"] for row in rows], ["~/code/app"] * 4)
            self.assertEqual(r.returncode, 1)
            table = text(self.hcp("status", "--all", cwd=other).stdout).splitlines()
            self.assertEqual([ln.split()[2] for ln in table[:5]], ["PROJECT"] + ["~/code/app"] * 4)
        self.assertNotIn("PROJECT", text(self.hcp("status").stdout))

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
        self.assertLessEqual(tokens.count_json(cp), 500)
        self.assertEqual(cp["source_harness"], "claude_code")
        self.assertEqual(cp["session_id"], self.box["ids"]["claude_code"])
        self.assertEqual(cp["pressure"]["level"], "rate_limited")
        self.assertTrue(cp["messages"])
        self.assertTrue(set(schema.REQUIRED) <= set(cp))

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

    def test_a_value_that_cannot_fit_is_a_store_failure_not_a_usage_error(self):
        sid = "x" * 8000
        sess = Session(Ref("claude_code", sid, "/x/t.jsonl", self.repo, 0.0), Signals(), [Event("user", "ask")])
        err = io.StringIO()
        with mock.patch.dict(os.environ, self.box["env"]), \
                mock.patch.object(adapters.claude_code, "load", return_value=sess), \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = cli.main(["checkpoint", "claude_code", "--cwd", self.repo, "--max-tokens", "500"])
            handoff_code = cli.main(["handoff", "claude_code", "--to", "codex", "--cwd", self.repo])
        self.assertEqual((code, handoff_code), (3, 3), err.getvalue())
        self.assertIn("do not fit 500 tokens", err.getvalue())
        self.assertNotIn("--max-tokens 500 is too small", err.getvalue())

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
            self.assertEqual(cp["messages"], ["user: Add a retry to fetch()", "agent: Adding a retry loop now."])
            self.assertEqual(cp["after_last_message"], ["command: pytest -q -> failed: 1 failed"])


class SessionIds(SandboxCase):
    def test_the_prefix_status_shows_resolves_everywhere(self):
        full = self.box["ids"]["claude_code"]
        out = text(self.hcp("status").stdout)
        self.assertIn(full[:8], out)
        r = self.hcp("checkpoint", full[:8])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["session_id"], full)
        r = self.hcp("handoff", full[:8], "--to", "codex", "--format", "json")
        self.assertEqual((r.returncode, json.loads(r.stdout)["checkpoint"]["session_id"]), (0, full), r.stderr)
        self.assertEqual(self.hcp("checkpoint", full[:4]).returncode, 0)

    def test_a_prefix_finds_a_session_of_another_project(self):
        with tempfile.TemporaryDirectory() as other:
            r = self.hcp("checkpoint", self.box["ids"]["codex"][:8], cwd=other)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads(r.stdout)["session_id"], self.box["ids"]["codex"])

    def test_too_short_or_unknown_prefixes_are_not_found(self):
        for source in (self.box["ids"]["claude_code"][:3], "zzzz9999", "1111-no-such"):
            r = self.hcp("checkpoint", source)
            self.assertEqual(r.returncode, 1, (source, r.stderr))
            self.assertIn("no session with id", text(r.stderr))

    def test_an_ambiguous_prefix_lists_candidates_and_exits_2(self):
        with tempfile.TemporaryDirectory() as d:
            from pathlib import Path
            root = Path(os.path.realpath(d))
            repo = root / "home" / "code" / "app"
            repo.mkdir(parents=True)
            now = time.time()
            for i in range(7):
                (claude_code if i % 2 else codex).write_session(root / "home", str(repo), session_id="abcd000%d-x" % i,
                                                                mtime=now - i * 10)
            env = cli_env(d)
            r = run_cli(["checkpoint", "abcd"], env=env, cwd=repo)
            err = text(r.stderr)
            self.assertEqual(r.returncode, 2, err)
            self.assertEqual(err.count("abcd000"), 5)
            self.assertIn("... 2 more", err)
            self.assertIn("claude_code abcd0001-x", err)
            self.assertEqual(run_cli(["checkpoint", "abcd0003"], env=env, cwd=repo).returncode, 0)
            self.assertEqual(run_cli(["handoff", "abcd", "--to", "codex"], env=env, cwd=repo).returncode, 2)


class HandoffSource(SandboxCase):
    def test_from_session_must_belong_to_source(self):
        ids = self.box["ids"]
        r = self.hcp("handoff", "bogus_harness", "--from-session", ids["claude_code"], "--to", "codex")
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("SOURCE", text(r.stderr))
        r = self.hcp("handoff", "codex", "--from-session", ids["claude_code"], "--to", "gemini")
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("claude_code", text(r.stderr))
        r = self.hcp("handoff", ids["codex"], "--from-session", ids["claude_code"], "--to", "gemini")
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_matching_or_auto_source_is_accepted(self):
        ids = self.box["ids"]
        for source in ("claude_code", "claude", "auto", ids["claude_code"], ids["claude_code"][:8]):
            r = self.hcp("handoff", source, "--from-session", ids["claude_code"], "--to", "codex", "--format", "json")
            self.assertEqual(r.returncode, 0, (source, r.stderr))
            self.assertEqual(json.loads(r.stdout)["checkpoint"]["session_id"], ids["claude_code"])

    def test_source_defaults_to_the_newest_session(self):
        self.assertEqual(self.hcp("handoff", "--to", "codex").stdout, self.hcp("handoff", "auto", "--to", "codex").stdout)
        doc = json.loads(self.hcp("handoff", "--to", "codex", "--format", "json").stdout)
        self.assertEqual(doc["checkpoint"]["session_id"], self.box["ids"]["claude_code"])

    def test_an_unknown_source_alone_is_a_finding(self):
        r = self.hcp("handoff", "bogus_harness", "--to", "codex")
        self.assertEqual(r.returncode, 1)


class Thresholds(SandboxCase):
    def test_checkpoint_and_handoff_take_the_same_thresholds_as_status(self):
        cp = json.loads(self.hcp("checkpoint", "codex", "--warn-pct", "30", "--critical-pct", "40").stdout)
        self.assertEqual(cp["pressure"]["level"], "critical")
        cp = json.loads(self.hcp("checkpoint", "codex").stdout)
        self.assertEqual(cp["pressure"]["level"], "ok")
        doc = json.loads(self.hcp("handoff", "codex", "--to", "claude_code", "--format", "json",
                                  "--warn-pct", "30", "--critical-pct", "40").stdout)
        self.assertEqual(doc["checkpoint"]["pressure"]["level"], "critical")
        for cmd in (("checkpoint",), ("handoff", "codex", "--to", "codex")):
            self.assertEqual(self.hcp(*cmd, "--warn-pct", "90", "--critical-pct", "80").returncode, 2)


class Messages(SandboxCase):
    def test_paths_in_messages_are_scrubbed_of_the_home_directory(self):
        project = os.path.join(self.box["home"], "emptyproj")
        os.makedirs(project, exist_ok=True)
        r = self.hcp("status", cwd=project)
        self.assertIn("no sessions found for ~/emptyproj", text(r.stdout))
        self.assertNotIn(self.box["home"], text(r.stdout))
        r = self.hcp("checkpoint", cwd=project)
        self.assertIn("~/emptyproj", text(r.stderr))
        self.assertNotIn(self.box["home"], text(r.stderr))
        r = self.hcp("checkpoint", "codex", cwd=project)
        self.assertEqual(r.returncode, 1)
        self.assertIn("~/emptyproj", text(r.stderr))
        self.assertNotIn(self.box["home"], text(r.stderr))
        r = self.hcp("status", "--cwd", os.path.join(project, "missing"))
        self.assertEqual(r.returncode, 2)
        self.assertNotIn(self.box["home"], text(r.stderr))


class StoreFailure(SandboxCase):
    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, self.box["env"]), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv) + ["--cwd", self.repo])
        return code, out.getvalue(), err.getvalue()

    def test_status_exits_3_when_a_requested_store_failed_and_nothing_was_read(self):
        with mock.patch.object(adapters.codex, "discover", side_effect=RuntimeError("boom")):
            code, out, err = self.run_main("status", "--harness", "codex", "--json")
        self.assertEqual(code, 3, err)
        self.assertIn("store failed", err)
        self.assertEqual(json.loads(out), {"sessions": [], "errors": ["codex: RuntimeError: boom"]})

    def test_status_keeps_its_normal_exit_code_when_other_stores_gave_rows(self):
        with mock.patch.object(adapters.codex, "discover", side_effect=RuntimeError("boom")):
            code, out, err = self.run_main("status")
        self.assertEqual(code, 1, err)
        self.assertIn("store failed", err)
        self.assertNotIn("codex ", out)

    def test_every_store_failing_is_exit_3_in_table_mode_too(self):
        with mock.patch.object(core, "sessions", side_effect=lambda cwd, h=None, limit=20, errors=None: (errors.append("x: boom"), [])[1]):
            code, out, err = self.run_main("status")
        self.assertEqual(code, 3, err)
        self.assertIn("no sessions found", out)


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
        self.assertRegex(out, r"\ntotal \d+ / 2000 tokens, aim 500\n$")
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
        fat = dict(cp, recent_intents=["word " * 70] * 20, files_touched=["pkg/%03d/module.py" % i for i in range(60)])
        r = self.hcp("inspect", "-", input=json.dumps(fat).encode())
        self.assertEqual(r.returncode, 1)
        self.assertIn("over budget", text(r.stdout))

    def test_json_report(self):
        r = self.hcp("inspect", self.good, "--json")
        doc = json.loads(r.stdout)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(set(doc), {"valid", "errors", "tokens"})
        self.assertEqual((doc["valid"], doc["errors"]), (True, []))
        self.assertEqual((doc["tokens"]["target"], doc["tokens"]["limit"]), (500, 2000))
        self.assertEqual(doc["tokens"]["fields"]["pressure"] > 0, True)
        self.assertGreater(doc["tokens"]["total"], sum(1 for _ in doc["tokens"]["fields"]))
        with open(self.good, encoding="utf-8") as f:
            cp = json.load(f)
        del cp["pressure"]
        r = self.hcp("inspect", "-", "--json", input=json.dumps(cp).encode())
        doc = json.loads(r.stdout)
        self.assertEqual((r.returncode, doc["valid"]), (1, False))
        self.assertTrue(doc["errors"])
        r = self.hcp("inspect", "-", "--json", input=b"not json")
        doc = json.loads(r.stdout)
        self.assertEqual((r.returncode, doc["valid"], doc["tokens"]["fields"]), (1, False, {}))
        self.assertIn("not JSON", doc["errors"][0])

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

    def test_status_rows_scrub_the_id_model_and_note(self):
        token = "ghp_" + "b" * 36
        home = os.path.expanduser("~")
        sig = Signals(rate_limited=True, rate_limit_note="limit hit, key %s" % token)
        sess = Session(Ref("claude_code", token, "/x/t.jsonl", "", 0.0), sig, [], model="%s/models/x" % home)
        ref = Ref("claude_code", token, "/x/t.jsonl", "", time.time())
        with mock.patch.object(adapters.claude_code, "load", return_value=sess):
            row = core.status_rows([ref], 75, 90)[0]
        for field in ("session_id", "model", "note"):
            self.assertNotIn("ghp_", row[field], field)
        self.assertEqual(row["session_id"], "[REDACTED:github_token]")
        self.assertEqual(row["model"], "~/models/x")
        self.assertNotIn(token, core.dump_json({"sessions": [row]}))

    def test_status_never_prints_a_secret_shaped_session_id(self):
        token = "ghp_" + "c" * 36
        path = os.path.join(self.box["home"], ".claude", "projects", "-x", token + ".jsonl")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            with open(path, "w") as f:
                f.write(json.dumps({"type": "user", "sessionId": token, "cwd": self.repo, "timestamp": "2026-02-01T00:00:00.000Z",
                                    "message": {"role": "user", "content": "hi"}}) + "\n")
            for args in (("status", "--all"), ("status", "--all", "--json")):
                r = self.hcp(*args)
                self.assertNotIn(token, text(r.stdout))
                self.assertNotIn("ghp_" + "c" * 8, text(r.stdout))
        finally:
            os.remove(path)

    def test_write_atomic_never_follows_a_planted_temp_name(self):
        with tempfile.TemporaryDirectory() as d:
            victim = os.path.join(d, "victim.txt")
            with open(victim, "w") as f:
                f.write("keep me")
            os.symlink(victim, os.path.join(d, ".f.txt.%d.tmp" % os.getpid()))
            core.write_atomic(os.path.join(d, "f.txt"), "new")
            with open(victim) as f:
                self.assertEqual(f.read(), "keep me")
            with open(os.path.join(d, "f.txt")) as f:
                self.assertEqual(f.read(), "new")

    def test_write_atomic_removes_its_temp_file_on_failure_and_honours_umask(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "f.txt")
            with mock.patch("hcp.core.os.replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    core.write_atomic(path, "a")
            self.assertEqual(os.listdir(d), [])
            old = os.umask(0o027)
            try:
                core.write_atomic(path, "a")
            finally:
                os.umask(old)
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o640)
            self.assertEqual(os.listdir(d), ["f.txt"])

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


class ExpiredPressure(unittest.TestCase):
    def test_checkpoint_does_not_report_a_rate_limit_that_status_calls_expired(self):
        with tempfile.TemporaryDirectory() as d:
            box = seed(d)
            path = claude_code.write_session(__import__("pathlib").Path(box["home"]), box["repo"],
                                             session_id="99999999-9999-4999-8999-999999999999",
                                             rate_limited=True, mtime=time.time() - 9 * 86400)
            self.assertTrue(os.path.isfile(path))
            env = cli_env(d)
            cp = json.loads(run_cli(["checkpoint", "99999999"], env=env, cwd=box["repo"]).stdout)
            self.assertNotEqual(cp["pressure"]["level"], "rate_limited")
            rows = json.loads(run_cli(["status", "--json"], env=env, cwd=box["repo"]).stdout)["sessions"]
            old = [r for r in rows if r["session_id"].startswith("99999999")][0]
            self.assertNotEqual(old["level"], "rate_limited")


class SymlinkedProject(unittest.TestCase):
    """OpenCode records a session's directory as the process saw it, so a symlinked project is stored under the link."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = os.path.realpath(tmp.name)
        self.env = cli_env(self.tmp)
        self.real = os.path.join(self.tmp, "real", "proj")
        self.link = os.path.join(self.tmp, "link")
        os.makedirs(self.real)
        os.symlink(self.real, self.link)
        from pathlib import Path
        from tests.fixtures import opencode
        opencode.write_session(Path(self.tmp) / "home", self.link, session_id="ses_symlinked_1", mtime=time.time() - 60)

    def hcp(self, *args):
        return run_cli(args, env=self.env, cwd=self.tmp)

    def test_status_finds_a_session_stored_under_the_symlink_spelling(self):
        r = self.hcp("status", "--json", "--cwd", self.link)
        rows = json.loads(r.stdout)["sessions"]
        self.assertEqual([(s["harness"], s["session_id"]) for s in rows], [("opencode", "ses_symlinked_1")], r.stderr)

    def test_the_target_a_subdirectory_and_dotdot_find_it_too(self):
        sub = os.path.join(self.real, "sub")
        os.makedirs(sub)
        os.makedirs(os.path.join(self.real, ".git"))
        for cwd in (self.real, sub, os.path.join(self.link, "sub"), os.path.join(self.link, "sub", "..")):
            with self.subTest(cwd=cwd):
                rows = json.loads(self.hcp("status", "--json", "--cwd", cwd).stdout)["sessions"]
                self.assertEqual([s["session_id"] for s in rows], ["ses_symlinked_1"])

    def test_checkpoint_finds_it_too(self):
        r = self.hcp("checkpoint", "--cwd", self.link)
        self.assertEqual(r.returncode, 0, r.stderr)
        cp = json.loads(r.stdout)
        self.assertEqual((cp["source_harness"], cp["session_id"]), ("opencode", "ses_symlinked_1"))

    def test_the_target_path_still_works_for_sessions_stored_under_it(self):
        from pathlib import Path
        from tests.fixtures import opencode
        opencode.write_session(Path(self.tmp) / "home", self.real, session_id="ses_real_2", mtime=time.time() - 30)
        rows = json.loads(self.hcp("status", "--json", "--cwd", self.link).stdout)["sessions"]
        self.assertEqual({s["session_id"] for s in rows}, {"ses_symlinked_1", "ses_real_2"})

    def test_watch_finds_it_and_writes_into_the_real_directory(self):
        from pathlib import Path
        from tests.fixtures import opencode
        opencode.write_session(Path(self.tmp) / "home", self.link, session_id="ses_hot_3", context_pct=95.0,
                               mtime=time.time() - 10)
        r = self.hcp("watch", "--once", "--cwd", self.link)
        self.assertEqual(r.returncode, 1, r.stderr)
        with open(os.path.join(self.real, ".hcp", "latest.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["session_id"], "ses_hot_3")

    def test_dotdot_means_the_targets_parent(self):
        r = self.hcp("status", "--json", "--cwd", self.link + "/..")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["sessions"], [])

    def test_a_missing_directory_is_still_a_usage_error(self):
        r = self.hcp("status", "--cwd", self.link + "/nope")
        self.assertEqual(r.returncode, 2)
        self.assertIn("is not a directory", text(r.stderr))
