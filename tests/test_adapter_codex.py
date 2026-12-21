from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hcp import tail
from hcp.adapters import codex
from tests.fixtures import codex as fx

CWD = "/Users/alice/secret-project"
UUID_A = "0199aaaa-0000-7000-8000-000000000001"
UUID_B = "0199bbbb-0000-7000-8000-000000000002"
ENV = ("HOME", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "GEMINI_CLI_HOME", "OPENCODE_DATA_DIR", "HCP_CONTEXT_WINDOW")


class Base(unittest.TestCase):
    def setUp(self):
        self._saved = {k: os.environ.get(k) for k in ENV}
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        os.environ["HOME"] = str(self.home)
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.home / ".claude")
        os.environ["CODEX_HOME"] = str(self.home / ".codex")
        os.environ["GEMINI_CLI_HOME"] = str(self.home)
        os.environ["OPENCODE_DATA_DIR"] = str(self.home / ".local/share/opencode")
        os.environ.pop("HCP_CONTEXT_WINDOW", None)

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def write(self, sid=UUID_A, cwd=CWD, **kw):
        return fx.write_session(self.home, cwd, session_id=sid, **kw)

    def load(self, sid=UUID_A, **kw):
        return codex.load(codex.by_id(sid), **kw)

    def kinds(self, sess, kind):
        return [e for e in sess.events if e.kind == kind]

    def rec(self, n=900):
        r = fx._Rec(UUID_A)
        r.n = n
        return r


class DiscoverTests(Base):
    def test_missing_and_empty_store(self):
        self.assertEqual(codex.discover(CWD), [])
        self.assertEqual(codex.discover(None), [])
        self.assertIsNone(codex.by_id(UUID_A))
        (self.home / ".codex" / "sessions" / "2026" / "01" / "05").mkdir(parents=True)
        self.assertEqual(codex.discover(CWD), [])

    def test_by_cwd_newest_first_by_filename(self):
        self.write(UUID_A, mtime=1_767_600_000)
        self.write(UUID_B, mtime=1_767_700_000)
        self.write("0199cccc-0000-7000-8000-000000000003", cwd="/Users/alice/other", mtime=1_767_800_000)
        refs = codex.discover(CWD, 10)
        self.assertEqual([r.session_id for r in refs], [UUID_B, UUID_A])
        self.assertEqual(refs[0].cwd, CWD)
        self.assertEqual(refs[0].harness, "codex")
        self.assertEqual(len(codex.discover(CWD, 1)), 1)
        self.assertEqual(len(codex.discover(None, 10)), 3)
        self.assertEqual(codex.discover(None, 10)[0].session_id, "0199cccc-0000-7000-8000-000000000003")

    def test_skips_exec_and_subagent_sessions(self):
        p = self.write(UUID_A, mtime=1_767_600_000)
        self.write(UUID_B, mtime=1_767_700_000)
        exec_path = self.write("0199dddd-0000-7000-8000-000000000004", mtime=1_767_800_000)
        sub_path = self.write("0199eeee-0000-7000-8000-000000000005", mtime=1_767_900_000)
        exec_path.write_bytes(exec_path.read_bytes().replace(b'"codex_cli_rs"', b'"codex_exec"', 1))
        sub_path.write_bytes(sub_path.read_bytes().replace(
            b'"source":"cli"', b'"source":{"subagent":{"thread_spawn":{"depth":1}}}', 1))
        self.assertEqual([r.session_id for r in codex.discover(CWD, 10)], [UUID_B, UUID_A])
        self.assertEqual(codex.by_id(UUID_A).path, str(p))

    def test_meta_with_spaced_json_separators(self):
        # json.dumps defaults put a space after every colon; the head regexes must allow it.
        d = self.home / ".codex" / "sessions" / "2026" / "02" / "01"
        d.mkdir(parents=True)
        meta = {"type": "session_meta", "payload": {"id": UUID_A, "cwd": CWD, "originator": "codex_cli_rs",
                                                     "source": "cli", "git": {"branch": "feature/x"}}}
        path = d / ("rollout-2026-02-01T10-00-00-%s.jsonl" % UUID_A)
        path.write_text(json.dumps(meta) + "\n")
        self.assertIn('"cwd": "', path.read_text())
        refs = codex.discover(CWD)
        self.assertEqual([(r.session_id, r.cwd) for r in refs], [(UUID_A, CWD)])
        self.assertEqual(codex._meta(str(path)), {"cwd": CWD, "branch": "feature/x"})
        self.assertEqual(codex.by_id(UUID_A).cwd, CWD)
        exec_path = d / ("rollout-2026-02-01T10-00-01-%s.jsonl" % UUID_B)
        meta["payload"]["originator"] = "codex_exec"
        exec_path.write_text(json.dumps(meta) + "\n")
        self.assertIsNone(codex._meta(str(exec_path)))
        self.assertEqual([r.session_id for r in codex.discover(CWD)], [UUID_A])

    def test_head_read_is_bounded_with_huge_first_line(self):
        p = self.write()
        first = p.read_bytes().split(b"\n", 1)[0]
        self.assertGreater(len(first), 20_000)
        self.assertEqual(codex.discover(CWD)[0].cwd, CWD)

    def other_project_rollouts(self, day, n):
        d = self.home / ".codex" / "sessions" / "2026" / "02" / day
        d.mkdir(parents=True, exist_ok=True)
        meta = {"type": "session_meta", "payload": {"id": "x", "cwd": "/elsewhere", "originator": "codex_cli_rs",
                                                     "source": "cli"}}
        for i in range(n):
            (d / ("rollout-2026-02-%sT10-00-00-%036d.jsonl" % (day, i))).write_text(json.dumps(meta) + "\n")

    def test_newer_sessions_of_other_projects_do_not_hide_this_one(self):
        self.write(UUID_A, mtime=1_767_600_000)
        self.other_project_rollouts("01", 600)
        self.assertEqual([r.session_id for r in codex.discover(CWD)], [UUID_A])

    def test_head_reads_per_call_are_capped(self):
        self.write(UUID_A, mtime=1_767_600_000)
        d = self.home / ".codex" / "sessions" / "2026" / "02" / "01"
        d.mkdir(parents=True)
        for i in range(codex.MAX_HEADS + 5):
            (d / ("rollout-2026-02-01T10-00-00-%036d.jsonl" % i)).write_text("")
        with mock.patch.object(codex, "_meta", wraps=codex._meta) as meta:
            self.assertEqual(codex.discover(CWD), [])
        self.assertEqual(meta.call_count, codex.MAX_HEADS)
        self.assertEqual(codex.by_id(UUID_A).session_id, UUID_A)

    def test_discover_stops_at_limit_without_reading_older_heads(self):
        self.write(UUID_A, mtime=1_767_700_000)
        self.write(UUID_B, mtime=1_767_600_000)
        with mock.patch.object(codex, "_meta", wraps=codex._meta) as meta:
            self.assertEqual([r.session_id for r in codex.discover(CWD, 1)], [UUID_A])
        self.assertEqual(meta.call_count, 1)

    def test_unsafe_ids_never_become_refs(self):
        good = self.write(UUID_A, mtime=1_767_600_000).read_bytes()
        day = self.home / ".codex" / "sessions" / "2026" / "02" / "01"
        day.mkdir(parents=True)
        for stem in ("--evil", "-x", "x" * 200):
            (day / ("rollout-2026-02-01T10-00-00-%s.jsonl" % stem)).write_bytes(good)
        self.assertEqual([r.session_id for r in codex.discover(CWD)], [UUID_A])
        self.assertEqual([r.session_id for r in codex.discover(None)], [UUID_A])
        for bad in ("", "../x", UUID_A + "/x", "--evil", "-x", "x" * 200, UUID_A + "\n"):
            self.assertIsNone(codex.by_id(bad), repr(bad))

    def test_argv_and_env(self):
        self.assertEqual(codex.resume("abc"), ["codex", "resume", "abc"])
        self.assertEqual(codex.launch("do it"), ["codex", "do it"])
        self.assertEqual(codex.root(), str(self.home / ".codex"))
        os.environ["CODEX_HOME"] = str(self.home / "elsewhere")
        self.assertEqual(codex.root(), str(self.home / "elsewhere"))


class LoadTests(Base):
    def test_events_filter_noise_and_match_commands(self):
        self.write()
        sess = self.load()
        users = [e.text for e in self.kinds(sess, "user")]
        self.assertEqual(len(users), 4)
        self.assertTrue(users[0].startswith("Please fix the failing login test"))
        self.assertEqual(users[-1], "Great. Run the linter and summarize what changed.")
        blob = " ".join(users)
        for noise in ("AGENTS.md", "environment_context", "permissions"):
            self.assertNotIn(noise, blob)
        cmds = self.kinds(sess, "command")
        self.assertEqual([(c.text, c.ok) for c in cmds],
                         [("pytest -x tests/test_login.py", False), ("pytest -q", True),
                          ("git status --short", True), ("ruff check .", True)])
        self.assertTrue(cmds[0].detail.startswith("FAILED tests/test_login.py::test_login"))
        self.assertEqual(cmds[1].detail, "")
        self.assertEqual([e.text for e in self.kinds(sess, "edit")],
                         ["/Users/alice/secret-project/x.py", "/Users/alice/secret-project/tests/test_regression.py"])
        asst = [e.text for e in self.kinds(sess, "assistant")]
        self.assertTrue(asst[-1].startswith("Lint is clean"))
        self.assertEqual(len([a for a in asst if a.startswith("Lint is clean")]), 1)
        self.assertEqual(sess.model, "gpt-5.1-codex")
        self.assertEqual(sess.branch, "feature/login-fix")
        self.assertTrue(sess.last_active.startswith("2026-01-05"))
        self.assertFalse(sess.truncated)

    def test_failure_detection_variants(self):
        p = self.write()
        r = self.rec()
        fx.append(
            p,
            r.call("shell", {"command": ["bash", "-lc", "make"]}, "v1"),
            r.output("v1", json.dumps({"output": "make: *** No rule\n", "metadata": {"exit_code": 2}})),
            r.call("exec_command", {"cmd": "npm test"}, "v2"),
            r.output("v2", "Chunk ID: 1\nWall time: 1.0 seconds\nProcess exited with code 127\nOutput:\nnpm: command not found"),
            r.call("shell", {"command": ["ls", "-la"]}, "v3"),
            r.output("v3", [{"type": "output_text", "text": "Exit code: 0\nOutput:\nok"}]),
            r.call("exec_command", {"cmd": "tail -f log"}, "v4"),
            r.output("v4", "Process running with session ID 5\nOutput:\n"),
            r.call("shell", {"command": ["echo", "hi"]}, "v5"),
        )
        cmds = self.kinds(self.load(), "command")[-5:]
        self.assertEqual([(c.text, c.ok, c.detail) for c in cmds], [
            ("make", False, "make: *** No rule"),
            ("npm test", False, "npm: command not found"),
            ("ls -la", True, ""),
            ("tail -f log", None, ""),
            ("echo hi", None, ""),
        ])

    def test_apply_patch_edits_and_failure(self):
        p = self.write()
        r = self.rec()
        patch = ("*** Begin Patch\n*** Update File: src/a.py\n@@\n-x\n+y\n*** Add File: src/b.py\n+z\n"
                 "*** Delete File: src/old.py\n*** End Patch")
        bad = "*** Begin Patch\n*** Update File: src/nope.py\n*** End Patch"
        fx.append(p, r.custom("apply_patch", patch, "p1"), r.output("p1", "Exit code: 0\nOutput:\nSuccess", custom=True),
                  r.custom("apply_patch", bad, "p2"),
                  r.output("p2", "Exit code: 1\nOutput:\nFailed to find expected lines in src/nope.py", custom=True))
        sess = self.load()
        edits = [e.text for e in self.kinds(sess, "edit")]
        self.assertEqual(edits[-2:], ["src/a.py", "src/b.py"])
        self.assertNotIn("src/nope.py", edits)
        self.assertNotIn("src/old.py", edits)
        self.assertEqual(self.kinds(sess, "error")[-1].text, "apply_patch: Failed to find expected lines in src/nope.py")

    def test_exec_js_extracts_each_command(self):
        p = self.write()
        r = self.rec()
        js = 'const a = await tools.exec_command({cmd: "echo \\"hi\\"", yield_time_ms: 50});\n' \
             'const b = await tools.exec_command({"cmd": "ls -1", workdir: "/x"});'
        fx.append(p, r.custom("exec", js, "e1"), r.output("e1", "Process exited with code 3\nOutput:\nboom", custom=True))
        cmds = self.kinds(self.load(), "command")[-2:]
        self.assertEqual([(c.text, c.ok, c.detail) for c in cmds], [
            ('echo "hi"', False, "boom"), ("ls -1", False, "boom")])

    def test_task_complete_supplies_assistant_state_without_message(self):
        p = self.write()
        r = self.rec()
        fx.append(p, r.event("task_complete", last_agent_message="Handed off: tests green."))
        self.assertEqual(self.kinds(self.load(), "assistant")[-1].text, "Handed off: tests green.")

    def test_event_msg_error_is_error_event(self):
        p = self.write()
        r = self.rec()
        fx.append(p, r.event("error", message="stream disconnected before completion"))
        sess = self.load()
        self.assertEqual(self.kinds(sess, "error")[-1].text, "stream disconnected before completion")
        self.assertFalse(sess.signals.rate_limited)

    def test_want_limits_counts(self):
        self.write()
        sess = self.load(want={"edit": 1, "command": 1})
        self.assertEqual(sorted(e.kind for e in sess.events), ["command", "edit"])


class SignalTests(Base):
    def test_context_pct_window_and_quota(self):
        self.write(context_pct=40.0)
        sig = self.load().signals
        self.assertEqual(sig.context_tokens, 108_800)
        self.assertEqual(sig.context_window, 272_000)
        self.assertEqual(sig.context_pct, 40.0)
        self.assertEqual(sig.quota_used_pct, 35.0)
        self.assertEqual(sig.level(), "ok")
        self.assertFalse(sig.rate_limited)
        self.assertEqual(sig.rate_limit_note, "")

    def test_quota_is_the_larger_window(self):
        p = self.write()
        fx.append(p, self.rec().tokens(50_000, 20.0, secondary=80.0))
        sig = self.load().signals
        self.assertEqual(sig.quota_used_pct, 80.0)
        self.assertEqual(sig.level(), "warn")

    def test_window_default_missing_and_env_override(self):
        p = self.write()
        r = self.rec()
        rec = r.tokens(136_000, 10.0)
        del rec["payload"]["info"]["model_context_window"]
        fx.append(p, rec)
        self.assertEqual(self.load().signals.context_window, 272_000)
        os.environ["HCP_CONTEXT_WINDOW"] = "400000"
        self.assertEqual(self.load().signals.context_window, 400_000)

    def test_rate_limit_active_with_reset(self):
        self.write(rate_limited=True)
        sig = self.load().signals
        self.assertTrue(sig.rate_limited)
        self.assertEqual(sig.level(), "rate_limited")
        self.assertEqual(sig.quota_used_pct, 100.0)
        self.assertEqual(sig.rate_limit_note, "primary limit 100% used (300 min window)")
        self.assertEqual(sig.resets_at, "2026-01-06T11:46:40Z")
        self.assertEqual(sig.context_tokens, 108_800)

    def test_limited_by_used_percent_alone(self):
        p = self.write()
        fx.append(p, self.rec().tokens(50_000, 20.0, secondary=100.0))
        sig = self.load().signals
        self.assertTrue(sig.rate_limited)
        self.assertEqual(sig.rate_limit_note, "secondary limit 100% used (10080 min window)")
        self.assertEqual(sig.resets_at, "2026-01-07T11:46:40Z")

    def test_rate_limit_cleared_by_later_assistant_message(self):
        p = self.write(rate_limited=True)
        r = self.rec()
        fx.append(p, r.message("user", "try again"), r.message("assistant", "Back online."))
        sig = self.load().signals
        self.assertFalse(sig.rate_limited)
        self.assertEqual(sig.resets_at, None)
        self.assertEqual(sig.quota_used_pct, 100.0)

    def test_rate_limit_cleared_by_later_low_quota(self):
        p = self.write(rate_limited=True)
        r = self.rec()
        fx.append(p, r.message("assistant", "Back online."), r.tokens(70_000, 3.0, secondary=31.0))
        sig = self.load().signals
        self.assertFalse(sig.rate_limited)
        self.assertEqual(sig.quota_used_pct, 31.0)
        self.assertEqual(sig.context_tokens, 70_000)

    def test_usage_limit_error_message_after_last_reply(self):
        p = self.write()
        r = self.rec()
        fx.append(p, r.event("error", message="You've hit your usage limit. Try again later."))
        sig = self.load().signals
        self.assertTrue(sig.rate_limited)
        self.assertIn("usage limit", sig.rate_limit_note)

    def test_null_info_and_rate_limits_do_not_raise(self):
        p = self.write()
        fx.append(p, self.rec().event("token_count", info=None, rate_limits=None))
        self.assertEqual(self.load().signals.context_tokens, 108_800)

    def test_signals_only_stops_early(self):
        self.write(pad_bytes=6_000_000)
        ref = codex.by_id(UUID_A)
        full = codex.load(ref)
        sig_only = codex.load(ref, want={})
        self.assertEqual(sig_only.signals, full.signals)
        self.assertEqual(sig_only.events, [])
        self.assertFalse(sig_only.truncated)
        self.assertLess(sig_only.bytes_scanned, 3_000_000)
        self.assertLess(sig_only.bytes_scanned, full.bytes_scanned)


class ChaosTests(Base):
    def test_malformed_lines_bad_utf8_and_truncated_tail(self):
        p = self.write()
        good = self.rec().message("user", "after the garbage")
        bad = self.rec().message("user", "bad bytes XX here")
        with open(p, "ab") as f:
            f.write(b"not json at all\n[1,2]\n")
            f.write(fx.line(bad).replace(b"XX", b"\xff\xfe"))
            f.write(fx.line(good))
            f.write(b'{"type":"response_item","payload":{"type":"mess')
        sess = self.load()
        users = [e.text for e in self.kinds(sess, "user")]
        self.assertEqual(users[-1], "after the garbage")
        self.assertTrue(any("bad bytes" in u for u in users))
        self.assertEqual(sess.signals.context_tokens, 108_800)

    def test_garbage_empty_and_vanished_files_yield_empty_session(self):
        d = self.home / ".codex" / "sessions" / "2026" / "01" / "05"
        d.mkdir(parents=True)
        for name, data in (("g", b"\x00\xff\xfe\n{{{\n"), ("e", b"")):
            sid = "0199ffff-0000-7000-8000-00000000000" + ("1" if name == "g" else "2")
            (d / ("rollout-2026-01-05T10-00-00-%s.jsonl" % sid)).write_bytes(data)
            sess = codex.load(codex.by_id(sid))
            self.assertEqual(sess.events, [])
            self.assertEqual(sess.signals.level(), "unknown")
        ref = codex.by_id(sid)
        os.unlink(ref.path)
        self.assertEqual(codex.load(ref).events, [])

    def test_eof_bloat_still_yields_final_turns(self):
        p = self.write(pad_bytes=6_000_000)
        self.assertGreater(p.stat().st_size, 7_000_000)
        sess = self.load()
        self.assertEqual(self.kinds(sess, "user")[-1].text, "Great. Run the linter and summarize what changed.")
        self.assertEqual(self.kinds(sess, "command")[-1].text, "ruff check .")
        self.assertEqual(sess.signals.context_tokens, 108_800)
        self.assertEqual(len(self.kinds(sess, "user")), 4)

    def test_budget_exhausted_marks_truncated(self):
        self.write(pad_bytes=6_000_000)
        sess = self.load(budget=1_000_000)
        self.assertTrue(sess.truncated)
        self.assertLessEqual(sess.bytes_scanned, 1_000_000 + tail.CHUNK)

    def test_fixture_is_deterministic(self):
        a = self.write(pad_bytes=300_000).read_bytes()
        b = self.write(pad_bytes=300_000).read_bytes()
        self.assertEqual(a, b)

    def test_secrets_left_for_the_scrubber(self):
        users = " ".join(e.text for e in self.kinds(self.load_written(), "user"))
        self.assertIn(fx.SECRETS["anthropic"], users)

    def load_written(self):
        self.write()
        return self.load()


if __name__ == "__main__":
    unittest.main()
