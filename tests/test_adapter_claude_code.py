from __future__ import annotations

import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hcp import tail
from hcp.adapters import claude_code as cc
from tests.fixtures import claude_code as fx
from tests.fixtures import calls

CWD = "/Users/alice/secret-project"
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

    def write(self, sid="s1", cwd=CWD, **kw):
        return fx.write_session(self.home, cwd, session_id=sid, **kw)

    def load(self, path, **kw):
        ref = cc.by_id(path.stem)
        return cc.load(ref, **kw)

    def kinds(self, sess, kind):
        return calls(sess, kind) if kind in ("command", "edit", "error") else [e for e in sess.events if e.kind == kind]


class PlanQuota(Base):
    def quota(self, **usage):
        fx.write_usage(self.home, **usage)
        return self.load(self.write(context_pct=20.0)).signals

    def test_the_fuller_window_sets_quota_and_level_before_any_limit(self):
        sig = self.quota(five_hour=91, seven_day=40)
        self.assertEqual((sig.quota_used_pct, sig.level(), sig.rate_limited), (91.0, "critical", False))
        self.assertRegex(sig.resets_at, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(self.quota(five_hour=None, seven_day=84).quota_used_pct, 84.0)

    def test_a_reading_that_no_longer_holds_is_unknown(self):
        for why, usage in (("read hours ago", {"age_s": 3 * 3600}), ("window started over", {"resets_in_s": -60}),
                           ("another account", {"signed_in": "acct-2"}), ("signed out", {"signed_in": ""}), ("from the future", {"age_s": -3 * 3600})):
            with self.subTest(why):
                sig = self.quota(five_hour=91, **usage)
                self.assertEqual((sig.quota_used_pct, sig.resets_at, sig.level()), (None, None, "ok"))

    def test_an_unexpected_shape_is_unknown(self):
        path = fx.write_usage(self.home, five_hour=91)
        good = json.loads(path.read_text())
        now_ms = good["cachedUsageUtilization"]["fetchedAtMs"]
        for value in (None, [], "x", {}, {"fetchedAtMs": now_ms}, {"fetchedAtMs": now_ms, "utilization": [1]},
                      {"fetchedAtMs": now_ms, "utilization": {"five_hour": {"utilization": "91"}}},
                      {"fetchedAtMs": now_ms, "utilization": {"five_hour": {"utilization": True}, "seven_day": {"utilization": 9100}}}):
            with self.subTest(value=value):
                if isinstance(value, dict):   # past the owner check, so the shape itself is what is refused
                    value = dict(value, accountUuid=good["oauthAccount"]["accountUuid"])
                path.write_text(json.dumps(dict(good, cachedUsageUtilization=value)))
                self.assertIsNone(self.load(self.write()).signals.quota_used_pct)
        path.write_bytes(b'{"cachedUsageUtilization": {"fetchedAtMs": 17\xff')
        self.assertIsNone(self.load(self.write()).signals.quota_used_pct)

    def test_a_limit_already_hit_keeps_its_own_message(self):
        fx.write_usage(self.home, five_hour=100)
        sig = self.load(self.write(rate_limited=True)).signals
        self.assertEqual((sig.level(), sig.quota_used_pct, sig.resets_at), ("rate_limited", 100.0, None))

    def test_overage_counts_as_full(self):
        self.assertEqual(self.quota(five_hour=101, seven_day=40).quota_used_pct, 100.0)

    def test_without_a_config_dir_the_file_is_in_the_home_folder(self):
        path = fx.write_usage(self.home, five_hour=91)
        path.rename(self.home / ".claude.json")
        del os.environ["CLAUDE_CONFIG_DIR"]
        self.assertEqual(self.load(self.write()).signals.quota_used_pct, 91.0)


class DiscoverTests(Base):
    def test_missing_and_empty_store(self):
        self.assertEqual(cc.discover(CWD), [])
        self.assertEqual(cc.discover(None), [])
        self.assertIsNone(cc.by_id("nope"))
        (self.home / ".claude" / "projects").mkdir(parents=True)
        self.assertEqual(cc.discover(CWD), [])

    def test_by_cwd_newest_first_and_ignores_subdirs(self):
        self.write("old", mtime=1_700_000_000)
        p_new = self.write("new", mtime=1_700_100_000)
        self.write("other", cwd="/Users/alice/other", mtime=1_700_200_000)
        sub = p_new.parent / "new" / "subagents"
        sub.mkdir(parents=True)
        (sub / "agent-1.jsonl").write_text("{}\n")
        refs = cc.discover(CWD, 10)
        self.assertEqual([r.session_id for r in refs], ["new", "old"])
        self.assertEqual(refs[0].cwd, CWD)
        self.assertEqual(refs[0].harness, "claude_code")
        self.assertEqual(len(cc.discover(CWD, 1)), 1)
        self.assertEqual([r.session_id for r in cc.discover(None, 10)], ["other", "new", "old"])

    def test_slug_collision_filtered_by_head_cwd(self):
        self.write("a", cwd="/Users/alice/a-b", mtime=1_700_000_000)
        clash = self.write("b", cwd="/Users/alice/a/b", mtime=1_700_000_500)
        self.write("c", cwd="/Users/alice/a-b", mtime=1_700_001_000)
        self.assertEqual(clash.parent.name, "-Users-alice-a-b")
        self.assertEqual([r.session_id for r in cc.discover("/Users/alice/a-b")], ["c", "a"])

    def test_head_cwd_with_spaced_json_separators(self):
        # json.dumps defaults put a space after the colon; a compact-only regex finds no cwd.
        d = self.home / ".claude" / "projects" / fx.slug(CWD)
        d.mkdir(parents=True)
        head = {"type": "user", "cwd": CWD, "sessionId": "spaced",
                "message": {"role": "user", "content": "hi"}}
        (d / "spaced.jsonl").write_text(json.dumps(head) + "\n")
        self.assertIn('"cwd": "', (d / "spaced.jsonl").read_text())
        self.assertEqual(cc.by_id("spaced").cwd, CWD)
        self.assertEqual(cc.discover(CWD)[0].cwd, CWD)
        # same slug, different cwd: only the head cwd can tell them apart
        self.assertEqual(fx.slug("/Users/alice/secret/project"), fx.slug(CWD))
        (d / "clash.jsonl").write_text(json.dumps(dict(head, cwd="/Users/alice/secret/project")) + "\n")
        self.assertEqual([r.session_id for r in cc.discover(CWD)], ["spaced"])

    def head_blob_session(self, pad: int, sid: str = "blob", cwd: str = CWD) -> Path:
        """A transcript whose first record is `pad` bytes of request blob, so `cwd` starts after the 64 KiB head."""
        d = self.home / ".claude" / "projects" / fx.slug(cwd)
        d.mkdir(parents=True, exist_ok=True)
        owner = {"type": "session-owner", "blob": "x" * pad}
        user = {"type": "user", "cwd": cwd, "sessionId": sid, "message": {"role": "user", "content": "hi"}}
        path = d / (sid + ".jsonl")
        path.write_bytes(fx.line(owner) + fx.line(user))
        return path

    def test_cwd_past_the_64k_head_is_found_by_the_wider_read(self):
        path = self.head_blob_session(80_000)
        self.assertNotIn(b'"cwd"', path.read_bytes()[: tail.HEAD_BYTES])
        self.assertEqual(cc.by_id("blob").cwd, CWD)
        self.assertEqual(cc.discover(None)[0].cwd, CWD)
        # the recorded cwd still settles a slug collision
        clash = self.head_blob_session(80_000, "clash", "/Users/alice/secret/project")
        self.assertEqual(clash.parent.name, path.parent.name)
        self.assertEqual([r.session_id for r in cc.discover(CWD)], ["blob"])

    def test_cwd_search_is_bounded(self):
        self.head_blob_session(cc.CWD_SCAN + 10_000)
        self.assertEqual(cc.by_id("blob").cwd, "")

    def test_wider_read_only_happens_when_the_head_has_no_cwd(self):
        self.write("fast")
        with mock.patch.object(tail, "head", wraps=tail.head) as head:
            self.assertEqual(cc._head_cwd(str(self.home / ".claude" / "projects" / fx.slug(CWD) / "fast.jsonl")), CWD)
        self.assertEqual([c.args[1:] for c in head.call_args_list], [()])

    def test_by_id(self):
        p = self.write("abc-123")
        ref = cc.by_id("abc-123")
        self.assertEqual(ref.path, str(p))
        self.assertEqual(ref.cwd, CWD)
        for bad in ("", "../x", "a/b", ".hidden"):
            self.assertIsNone(cc.by_id(bad))

    def test_unsafe_session_ids_never_become_refs(self):
        self.write("good", mtime=1_700_000_000)
        for sid in ("--dangerously-skip-permissions", "-x", ".hidden", "x" * 200, "a b"):
            self.write(sid, mtime=1_700_000_500)
        for cwd in (CWD, None):
            self.assertEqual([r.session_id for r in cc.discover(cwd, 10)], ["good"])
        for bad in ("--dangerously-skip-permissions", "-x", "x" * 200, "a b", "good\n"):
            self.assertIsNone(cc.by_id(bad), repr(bad))
        self.assertEqual(cc.by_id("good").session_id, "good")

    def test_argv_and_env(self):
        self.assertEqual(cc.resume("abc"), ["claude", "--resume", "abc"])
        self.assertEqual(cc.launch("do it"), ["claude", "do it"])
        self.assertEqual(cc.root(), str(self.home / ".claude"))
        del os.environ["CLAUDE_CONFIG_DIR"]
        self.assertEqual(cc.root(), str(self.home / ".claude"))


class LoadTests(Base):
    def test_terminal_escapes_in_text_and_paths_do_not_reach_events(self):
        path = self.write()
        r = fx._Rec(CWD, "s1")
        r.n = 900
        edit = r.tool("Write", {"file_path": "/tmp/\x1b[31mred.py", "content": "x"})
        fx.append(path, r.user("evil \x1b]52;c;ZWNobw==\x07 \x1b[2Jclear"), edit, r.result(fx.tool_id(edit), "ok"))
        sess = self.load(path)
        for e in sess.events:
            self.assertNotRegex(e.text + e.detail, "[\x00-\x08\x0e-\x1f\x7f-\x9f]")
        self.assertIn("evil clear", [e.text for e in self.kinds(sess, "user")])
        self.assertIn("/tmp/red.py", [e.text for e in self.kinds(sess, "edit")])

    def test_events_filter_noise_and_match_commands(self):
        sess = self.load(self.write())
        users = [e.text for e in self.kinds(sess, "user")]
        self.assertEqual(len(users), 5)
        self.assertTrue(users[0].startswith("/review the auth module"))
        self.assertTrue(users[1].startswith("Please fix the failing login test"))
        self.assertEqual(users[-1], "Rerun the login test, then run the linter.")
        blob = " ".join(users)
        for noise in ("Caveat", "local-command", "system-reminder", "continued from a previous"):
            self.assertNotIn(noise, blob)
        asst = [e.text for e in self.kinds(sess, "assistant")]
        self.assertTrue(asst[-1].startswith("Lint passes, but test_login still fails"))
        self.assertIn("Next I'll check the token expiry comparison in x.py.", asst[-1])
        self.assertNotIn("internal reasoning", " ".join(asst))
        cmds = self.kinds(sess, "command")
        self.assertEqual([(c.text, c.ok) for c in cmds],
                         [("Run test", False), ("Rerun test", False), ("ruff check .", True)])   # its own description, when it has one
        self.assertTrue(cmds[0].detail.startswith("FAILED tests/test_login.py::test_login - AssertionError: token"))
        self.assertTrue(cmds[1].detail.startswith("FAILED tests/test_login.py::test_login - AssertionError: assert"))
        self.assertEqual(cmds[2].detail, "")
        self.assertEqual([e.text for e in self.kinds(sess, "edit")],
                         ["/Users/alice/secret-project/x.py", "/Users/alice/secret-project/tests/test_regression.py"])
        self.assertEqual(sess.model, "claude-sonnet-4-5")
        self.assertEqual(sess.branch, "feature/login-fix")
        self.assertTrue(sess.last_active.startswith("2026-01-05"))
        self.assertFalse(sess.truncated)

    def test_fixture_ends_in_a_coherent_mid_task_stop(self):
        sess = self.load(self.write(rate_limited=True))
        cmds = self.kinds(sess, "command")
        pytest_runs = [c for c in cmds if c.text in ("Run test", "Rerun test")]
        self.assertTrue(pytest_runs and all(c.ok is False for c in pytest_runs), "the login test never passes")
        self.assertIn("AssertionError", pytest_runs[-1].detail)
        last = self.kinds(sess, "assistant")[-1].text
        self.assertIn("still fails", last)
        self.assertRegex(last, r"Next I'll \w+")
        self.assertNotRegex(last, r"(?i)lint is clean|\bfixed\b|all tests pass")
        self.assertIn("(UTC)", sess.signals.rate_limit_note)
        self.assertNotIn("America/", sess.signals.rate_limit_note)

    def test_a_long_message_is_kept_whole_without_the_reminders_put_into_it(self):
        p = self.write()
        fx.append(p, _rec("user", "x \n" * 400 + "<system-reminder>Today is\nMonday.</system-reminder>"))
        self.assertEqual(self.kinds(self.load(p), "user")[-1].text, " ".join("x" * 400))

    def test_command_without_result_is_unknown_and_exit_only_detail(self):
        p = self.write()
        r = fx._Rec(CWD, "s1")
        r.n = 500
        pending = r.tool("Bash", {"command": "sleep 100"})
        failed = r.tool("Bash", {"command": "false"})
        fx.append(p, failed, r.result(fx.tool_id(failed), "Exit code 1", True), pending)
        cmds = self.kinds(self.load(p), "command")
        self.assertEqual([(c.text, c.ok, c.detail) for c in cmds[-2:]],
                         [("false", False, "Exit code 1"), ("sleep 100", None, "")])

    def test_failed_edit_is_an_error_not_an_edit(self):
        p = self.write()
        r = fx._Rec(CWD, "s1")
        r.n = 500
        bad = r.tool("Edit", {"file_path": "/Users/alice/secret-project/nope.py"})
        fx.append(p, bad, r.result(fx.tool_id(bad), "File does not exist.", True))
        sess = self.load(p)
        self.assertNotIn("/Users/alice/secret-project/nope.py", [e.text for e in self.kinds(sess, "edit")])
        self.assertEqual(self.kinds(sess, "error")[-1].text, "edit: File does not exist.")

    def test_api_error_is_not_a_rate_limit(self):
        p = self.write()
        r = fx._Rec(CWD, "s1")
        r.n = 500
        fx.append(p, r.api_error("server_error", "API Error: 500 overloaded"))
        sess = self.load(p)
        self.assertFalse(sess.signals.rate_limited)

    def test_want_limits_counts(self):
        sess = self.load(self.write(), want={"call": 2})
        self.assertEqual([(e.kind, e.tool) for e in sess.events], [("call", "Bash"), ("call", "Bash")])

    def after(self, *records):
        p = self.write()
        fx.append(p, *records)
        return [(e.tool, e.text, e.ok, e.pending) for e in self.load(p).events if e.kind == "call"]

    def test_reads_and_sub_agents_count_and_a_sidechain_does_not(self):
        r = fx._Rec(CWD, "s1")
        r.n = 500
        read, agent, side = (r.tool("Read", {"file_path": "/w/a.py"}), r.tool("Agent", {"prompt": "Look at every file", "description": "Map the code"}),
                             dict(r.tool("Bash", {"command": "inside"}), isSidechain=True))
        self.assertEqual(self.after(read, r.result(fx.tool_id(read), "x"), agent, side), [("Read", "/w/a.py", True, False), ("Agent", "Map the code", None, True)])

    def test_a_job_started_in_the_background_has_only_started(self):
        r = fx._Rec(CWD, "s1")
        r.n = 500
        told = "Command running in background with ID: b1. Output is being written to: /tmp/b1.output"
        for name, args, extra, error, want in (
                ("Bash", {"command": "make", "run_in_background": True}, None, False, "started"), ("Agent", {"prompt": "x", "run_in_background": True}, None, False, "started"),
                ("Agent", {"prompt": "x"}, {"isAsync": True, "status": "async_launched", "agentId": "a1"}, False, "started"),
                ("Agent", {"prompt": "x"}, {"status": "remote_launched", "taskId": "a1"}, False, "started"),
                ("Bash", {"command": "make"}, {"stdout": "", "backgroundTaskId": "b1"}, False, "started"),   # moved there after it ran for long
                ("Agent", {"prompt": "x", "run_in_background": True}, {"status": "completed", "agentId": "a1"}, False, True),
                ("Bash", {"command": "make"}, {"stdout": told, "stderr": ""}, False, True), ("Bash", {"command": "make", "run_in_background": False}, None, False, True),
                ("Bash", {"command": "make"}, "Error: x", False, True), ("Bash", {"command": "make", "run_in_background": True}, None, True, False)):
            with self.subTest(name=name, args=args, extra=extra, error=error):
                call = r.tool(name, args)
                result = r.result(fx.tool_id(call), told, error)
                if extra is not None:
                    result["toolUseResult"] = extra
                p = self.write()
                fx.append(p, call, result)
                e = [e for e in self.load(p).events if e.kind == "call"][-1]
                self.assertEqual("started" if e.started else e.ok, want)
                self.assertEqual((e.started, e.started), (e.pending, e.ok is None))
        call = r.tool("Bash", {"command": "make", "run_in_background": True})
        self.assertEqual(self.after(call), [("Bash", "make", None, True)])

    def test_a_call_that_stands_before_the_text_of_its_turn_was_made_before_it(self):
        r = fx._Rec(CWD, "s1")
        r.n = 500
        call = lambda n: {"type": "tool_use", "id": n, "name": "Bash", "input": {"command": n}}  # noqa: E731
        self.assertEqual(self.after(r.assistant([call("a"), fx.text_block("Then:"), call("b"), call("c")])), [("Bash", "b", None, True), ("Bash", "c", None, True)])

    def test_window_closes_at_oldest_kept_user_ask(self):
        sess = self.load(self.write(), want={"user": 1, "assistant": 0, "call": 50})
        kinds = [e.kind for e in sess.events]
        self.assertEqual(kinds[0], "user")
        self.assertEqual(kinds.count("user"), 1)


def _rec(kind, text):
    r = fx._Rec(CWD, "s1")
    r.n = 900
    return r.user(text) if kind == "user" else r.assistant([fx.text_block(text)], 1000)


class SignalTests(Base):
    def test_context_pct_and_window(self):
        sig = self.load(self.write(context_pct=40.0)).signals
        self.assertEqual(sig.context_tokens, 80_000)
        self.assertEqual(sig.context_window, 200_000)
        self.assertEqual(sig.context_pct, 40.0)
        self.assertEqual(sig.level(), "ok")
        self.assertFalse(sig.rate_limited)
        self.assertEqual(self.load(self.write("hi", context_pct=92.5)).signals.level(), "critical")

    def test_window_is_1m_past_200k_or_marked_model_or_env(self):
        self.assertEqual(self.load(self.write("big", context_pct=120.0)).signals.context_window, 1_000_000)
        p = self.write("m1")
        fx.append(p, fx._Rec(CWD, "m1").assistant([fx.text_block("hi")], 50_000, model="claude-opus-4-5[1m]"))
        self.assertEqual(self.load(p).signals.context_window, 1_000_000)
        os.environ["HCP_CONTEXT_WINDOW"] = "100000"
        sig = self.load(self.write("env", context_pct=40.0)).signals
        self.assertEqual((sig.context_window, sig.context_pct), (100_000, 80.0))

    def window_after(self, model: str, tokens: int = 150_000) -> int:
        p = self.write(re.sub(r"\W", "_", model), context_pct=10.0)
        fx.append(p, fx._Rec(CWD, "w").assistant([fx.text_block("hi")], tokens, model=model))
        return self.load(p).signals.context_window

    def test_native_1m_models_have_a_large_window_without_a_suffix(self):
        for model in ("claude-opus-5-6", "claude-opus-5-6[1m]", "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-opus-4-6", "claude-sonnet-4-6"):
            with self.subTest(model=model):
                self.assertEqual(self.window_after(model), 1_000_000)

    def test_older_models_keep_200k_and_are_matched_by_version_not_substring(self):
        for model in ("claude-3-5-sonnet", "claude-sonnet-4-20250514", "claude-sonnet-4-5", "claude-opus-4-5-20251101",
                      "claude-opus-4-1", "claude-3-7-sonnet-20250219", "claude-haiku-4-5"):
            with self.subTest(model=model):
                self.assertEqual(self.window_after(model), 200_000)

    def test_opus_5_6_record_shape(self):
        # The keys a live Claude Code transcript writes for claude-opus-5-6: `iterations` repeats the usage
        # of the same request, so it must not be added again.
        rec = fx._Rec(CWD, "o56").assistant([fx.text_block("Next I'll run the tests.")], model="claude-opus-5-6")
        rec.update(requestedModel="claude-opus-5-6", effort="medium", advisorModel=None)
        usage = {"input_tokens": 2, "cache_creation_input_tokens": 53_569, "cache_read_input_tokens": 700_000,
                 "output_tokens": 148}
        rec["message"]["usage"] = dict(usage, output_tokens_details={"thinking_tokens": 0}, service_tier="standard",
                                       cache_creation={"ephemeral_1h_input_tokens": 53_569, "ephemeral_5m_input_tokens": 0},
                                       iterations=[dict(usage, type="message")], speed="standard", fallback_credit=None)
        p = self.write("o56", context_pct=10.0)
        fx.append(p, rec)
        sess = self.load(p)
        self.assertEqual((sess.model, sess.signals.context_tokens, sess.signals.context_window),
                         ("claude-opus-5-6", 753_719, 1_000_000))
        self.assertEqual(sess.signals.level(), "warn")

    def test_a_session_compacted_since_its_last_reply_reports_the_compacted_size(self):
        r = fx._Rec(CWD, "cmp")
        p = self.write("cmp", context_pct=10.0)
        boundary = dict(r._base("system"), subtype="compact_boundary", content="Conversation compacted",
                        compactMetadata={"trigger": "auto", "preTokens": 960_000, "postTokens": 29_000})
        summary = r.user("This session is being continued from a previous conversation. " + "Summary. " * 3000, isCompactSummary=True)
        fx.append(p, r.assistant([fx.text_block("ok")], 960_000, model="claude-opus-5-6"), boundary, summary)
        sess = self.load(p)
        self.assertEqual((sess.model, sess.signals.context_tokens, sess.signals.level()), ("claude-opus-5-6", 29_000, "ok"))
        self.assertFalse(any("being continued" in e.text for e in sess.events))
        fx.append(p, r.assistant([fx.text_block("back")], 90_000, model="claude-opus-5-6"))
        self.assertEqual(self.load(p).signals.context_tokens, 90_000)

    def test_a_hostile_compact_boundary_is_ignored(self):
        for meta in (None, [], {"postTokens": True}, {"postTokens": "9"}, {}):
            with self.subTest(meta=meta):
                p = self.write("hostile", context_pct=40.0)
                fx.append(p, dict(fx._Rec(CWD, "hostile")._base("system"), subtype="compact_boundary", compactMetadata=meta))
                self.assertEqual(self.load(p).signals.context_tokens, 80_000)

    def test_env_override_beats_a_native_1m_model(self):
        os.environ["HCP_CONTEXT_WINDOW"] = "300000"
        self.assertEqual(self.window_after("claude-opus-5-5"), 300_000)

    def test_rate_limit_active(self):
        sig = self.load(self.write(rate_limited=True)).signals
        self.assertTrue(sig.rate_limited)
        self.assertEqual(sig.level(), "rate_limited")
        self.assertIn("session limit", sig.rate_limit_note)
        self.assertIn("resets 5pm", sig.rate_limit_note)
        self.assertIsNone(sig.resets_at)
        self.assertEqual(sig.context_tokens, 80_000)

    def test_rate_limit_cleared_by_later_success(self):
        p = self.write(rate_limited=True)
        r = fx._Rec(CWD, "s1")
        r.n = 900
        fx.append(p, r.user("try again"), r.assistant([fx.text_block("Back online.")], 90_000))
        sig = self.load(p).signals
        self.assertFalse(sig.rate_limited)
        self.assertEqual(sig.rate_limit_note, "")
        self.assertEqual(sig.context_tokens, 90_000)

    def test_weekly_limit_text_kept(self):
        p = self.write()
        r = fx._Rec(CWD, "s1")
        r.n = 900
        fx.append(p, r.api_error("rate_limit", "You've hit your weekly limit · resets Nov 12 at 11pm (UTC)"))
        sig = self.load(p).signals
        self.assertTrue(sig.rate_limited)
        self.assertIn("weekly limit", sig.rate_limit_note)

    def test_signals_only_stops_early(self):
        p = self.write(pad_bytes=6_000_000)
        ref = cc.by_id("s1")
        full = cc.load(ref)
        sig_only = cc.load(ref, want={})
        self.assertEqual(sig_only.signals, full.signals)
        self.assertEqual(sig_only.events, [])
        self.assertFalse(sig_only.truncated)
        self.assertLess(sig_only.bytes_scanned, 3_000_000)
        self.assertLess(sig_only.bytes_scanned, full.bytes_scanned)

    def test_signals_only_with_active_limit_still_reads_context(self):
        sess = cc.load(cc.by_id(self.write(rate_limited=True).stem), want={})
        self.assertTrue(sess.signals.rate_limited)
        self.assertEqual(sess.signals.context_tokens, 80_000)


class ChaosTests(Base):
    def test_malformed_lines_bad_utf8_and_truncated_tail(self):
        p = self.write()
        r = fx._Rec(CWD, "s1")
        r.n = 900
        good = r.user("after the garbage")
        with open(p, "ab") as f:
            f.write(b"not json at all\n")
            f.write(b"[1,2,3]\n")
            f.write(b'{"type":"user","message":{"role":"user","content":"bad bytes \xff\xfe here"}}\n')
            f.write(fx.line(good))
            f.write(b'{"type":"assistant","message":{"role":"assistant","con')
        sess = self.load(p)
        users = [e.text for e in self.kinds(sess, "user")]
        self.assertEqual(users[-1], "after the garbage")
        self.assertTrue(any("bad bytes" in u for u in users))
        self.assertEqual(sess.signals.context_tokens, 80_000)

    def test_garbage_file_and_empty_file_yield_empty_session(self):
        for name, data in (("g", b"\x00\xff\xfe garbage \n{{{\n"), ("e", b"")):
            d = self.home / ".claude" / "projects" / "-x"
            d.mkdir(parents=True, exist_ok=True)
            (d / (name + ".jsonl")).write_bytes(data)
            sess = cc.load(cc.by_id(name))
            self.assertEqual(sess.events, [])
            self.assertIsNone(sess.signals.context_tokens)
            self.assertEqual(sess.signals.level(), "unknown")

    def test_vanished_file_does_not_raise(self):
        p = self.write()
        ref = cc.by_id("s1")
        p.unlink()
        sess = cc.load(ref)
        self.assertEqual(sess.events, [])

    def test_eof_bloat_still_yields_final_turns(self):
        p = self.write(pad_bytes=6_000_000)
        self.assertGreater(p.stat().st_size, 7_000_000)
        sess = cc.load(cc.by_id("s1"))
        self.assertEqual(self.kinds(sess, "user")[-1].text, "Rerun the login test, then run the linter.")
        self.assertEqual(self.kinds(sess, "command")[-1].text, "ruff check .")
        self.assertEqual(sess.signals.context_tokens, 80_000)
        self.assertEqual(len(self.kinds(sess, "user")), 5)

    def test_budget_exhausted_marks_truncated(self):
        self.write(pad_bytes=6_000_000)
        sess = cc.load(cc.by_id("s1"), budget=1_000_000)
        self.assertTrue(sess.truncated)
        self.assertLessEqual(sess.bytes_scanned, 1_000_000 + tail.CHUNK)
        self.assertIsNone(sess.signals.context_tokens)

    def test_secrets_are_left_for_the_scrubber(self):
        users = " ".join(e.text for e in self.kinds(self.load(self.write()), "user"))
        self.assertIn(fx.SECRETS["anthropic"], users)

    def test_fixture_is_deterministic(self):
        a = self.write("d1", pad_bytes=300_000).read_bytes()
        b = self.write("d1", pad_bytes=300_000).read_bytes()
        self.assertEqual(a, b)


if __name__ == "__main__":
    unittest.main()
