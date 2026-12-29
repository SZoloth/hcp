import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hcp import tail
from hcp.adapters import gemini
from tests.fixtures import gemini as fx
from tests.fixtures import calls

CWD = "/Users/alice/work/proj"
SID = "abcd1234-0000-4000-8000-000000000001"
SID2 = "feed5678-0000-4000-8000-000000000002"


class GeminiCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        env = {
            "HOME": str(self.home),
            "CLAUDE_CONFIG_DIR": str(self.home / ".claude"),
            "CODEX_HOME": str(self.home / ".codex"),
            "GEMINI_CLI_HOME": str(self.home),
            "OPENCODE_DATA_DIR": str(self.home / ".local" / "share" / "opencode"),
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("HCP_CONTEXT_WINDOW", None)
        gemini._json_cache.clear()
        self.addCleanup(self.tmp.cleanup)

    def write(self, **kw):
        kw.setdefault("session_id", SID)
        return fx.write_session(self.home, kw.pop("cwd", CWD), **kw)

    def load(self, path, **kw):
        ref = gemini.discover(None, 50)
        ref = [r for r in ref if r.path == str(path)][0]
        return gemini.load(ref, **kw)

    def kinds(self, session, kind):
        return calls(session, kind) if kind in ("command", "edit", "error") else [e for e in session.events if e.kind == kind]


class Roots(GeminiCase):
    def test_root_follows_gemini_cli_home(self):
        self.assertEqual(gemini.root(), str(self.home / ".gemini"))
        with mock.patch.dict(os.environ, {"GEMINI_CLI_HOME": "/srv/g"}):
            self.assertEqual(gemini.root(), "/srv/g/.gemini")

    def test_argv(self):
        self.assertEqual(gemini.resume("abc"), ["gemini", "--resume", "abc"])
        self.assertEqual(gemini.launch("do it"), ["gemini", "-i", "do it"])

    def test_missing_store(self):
        self.assertEqual(gemini.discover(CWD), [])
        self.assertEqual(gemini.discover(None), [])
        self.assertIsNone(gemini.by_id(SID))
        s = gemini.load(tail_ref("/nonexistent/session-x.jsonl"))
        self.assertEqual(s.events, [])
        self.assertIsNone(s.signals.context_tokens)
        s = gemini.load(tail_ref("/nonexistent/session-x.json"))
        self.assertEqual(s.events, [])


def tail_ref(path):
    from hcp.model import Ref
    return Ref("gemini", "x", path, "", 0.0)


class Discover(GeminiCase):
    def test_project_root_layout(self):
        path = self.write()
        refs = gemini.discover(CWD)
        self.assertEqual([r.path for r in refs], [str(path)])
        r = refs[0]
        self.assertEqual((r.harness, r.session_id, r.cwd), ("gemini", SID, CWD))
        self.assertAlmostEqual(r.mtime, os.stat(path).st_mtime, places=3)

    def test_hash_layout(self):
        path = self.write(layout="hash")
        refs = gemini.discover(CWD)
        self.assertEqual([r.path for r in refs], [str(path)])
        self.assertEqual(refs[0].cwd, CWD)

    def registered(self, cwd=CWD, projects=None, **kw):
        """A session whose tmp dir has no `.project_root`, named by `<home>/.gemini/projects.json` instead."""
        path = self.write(cwd=cwd, **kw)
        (path.parent.parent / ".project_root").unlink()
        reg = self.home / ".gemini" / "projects.json"
        reg.write_text(json.dumps({"projects": projects if projects is not None else {cwd: path.parent.parent.name}}))
        return path

    def test_projects_json_names_a_directory_without_project_root(self):
        path = self.registered()
        refs = gemini.discover(CWD)
        self.assertEqual([(r.path, r.cwd) for r in refs], [(str(path), CWD)])
        self.assertEqual(gemini.discover("/Users/alice/work/other"), [])
        self.assertEqual([r.cwd for r in gemini.discover(None)], [CWD])
        self.assertEqual(gemini.by_id(SID).cwd, CWD)

    def test_project_root_file_wins_over_projects_json(self):
        path = self.write()
        (self.home / ".gemini" / "projects.json").write_text(
            json.dumps({"projects": {"/Users/alice/elsewhere": path.parent.parent.name}}))
        self.assertEqual(len(gemini.discover(CWD)), 1)
        self.assertEqual(gemini.discover("/Users/alice/elsewhere"), [])

    def test_projects_json_with_other_shapes_is_ignored(self):
        path = self.registered()
        reg = self.home / ".gemini" / "projects.json"
        for body in ("not json", "[]", '{"projects": []}', '{"projects": {"/x": 5, "": "a", "/y": ""}}',
                     '{"pad": "%s", "projects": {"%s": "%s"}}' % ("x" * gemini.MAX_PROJECTS_FILE, CWD, path.parent.parent.name)):
            reg.write_text(body)
            with self.subTest(body=body[:30]):
                self.assertEqual(gemini.discover(CWD), [])
                self.assertEqual(gemini.discover(None)[0].cwd, "")
        reg.unlink()
        self.assertEqual(gemini.discover(CWD), [])

    def test_other_cwd_is_excluded(self):
        self.write()
        self.write(cwd="/Users/alice/work/other", session_id=SID2)
        self.assertEqual([r.session_id for r in gemini.discover(CWD)], [SID])
        self.assertEqual(gemini.discover("/Users/alice/nowhere"), [])
        self.assertEqual({r.session_id for r in gemini.discover(None)}, {SID, SID2})

    def test_project_root_trailing_whitespace_and_slash(self):
        path = self.write()
        marker = path.parent.parent / ".project_root"
        marker.write_text("  %s/ \n\n" % CWD, encoding="utf-8")
        self.assertEqual(len(gemini.discover(CWD)), 1)

    def test_newest_first_and_limit(self):
        a = self.write(session_id="aaaaaaaa-1", mtime=1_700_000_000)
        b = self.write(session_id="bbbbbbbb-2", mtime=1_700_000_500, fmt="json")
        self.assertEqual([r.path for r in gemini.discover(CWD)], [str(b), str(a)])
        self.assertEqual([r.path for r in gemini.discover(CWD, limit=1)], [str(b)])

    def test_ignores_stray_files_and_empty_projects(self):
        path = self.write()
        chats = path.parent
        (chats / "notes.txt").write_text("x")
        (chats / "checkpoint-1.json").write_text("{}")
        (self.home / ".gemini" / "tmp" / "empty").mkdir(parents=True)
        (self.home / ".gemini" / "tmp" / "stray.txt").write_text("x")
        self.assertEqual([r.path for r in gemini.discover(None)], [str(path)])

    def test_session_id_falls_back_to_file_stem(self):
        path = self.write()
        path.write_bytes(b'{"projectHash":"x"}\n{"id":"m1","type":"user","content":"hi"}\n')
        ref = gemini.discover(CWD)[0]
        self.assertEqual(ref.session_id, path.stem)

    def test_by_id(self):
        path = self.write()
        self.write(cwd="/Users/alice/work/other", session_id=SID2, layout="hash")
        ref = gemini.by_id(SID)
        self.assertEqual((ref.path, ref.session_id, ref.cwd), (str(path), SID, CWD))
        self.assertEqual(gemini.by_id(SID2).cwd, "")
        self.assertIsNone(gemini.by_id("00000000-nope"))
        self.assertIsNone(gemini.by_id(""))

    def test_unsafe_session_ids_never_become_refs(self):
        self.write(session_id=SID, mtime=1_700_000_000)
        for i, sid in enumerate(("--dangerously-skip-permissions", "x" * 1204, ".hidden")):
            self.write(session_id=sid, cwd="/Users/alice/work/p%d" % i, mtime=1_700_000_900)
        refs = gemini.discover(None, 10)
        self.assertEqual([r.session_id for r in refs], [SID])
        self.assertEqual([r.session_id for r in gemini.discover(None, 1)], [SID])
        for bad in ("--dangerously-skip-permissions", "x" * 1204, "a/b", "..", "-x"):
            self.assertIsNone(gemini.by_id(bad), bad[:20])


class LoadJsonl(GeminiCase):
    def test_events_signals_and_noise(self):
        path = self.write()
        s = self.load(path)
        self.assertFalse(s.truncated)
        self.assertEqual([e.text[:20] for e in self.kinds(s, "user")], [
            "Fix the failing logi", "Also rename the help", "Now run the tests ag"])
        self.assertTrue(all(not e.text.startswith("<") for e in s.events))
        self.assertEqual([e.text for e in self.kinds(s, "assistant")], [
            "I'll run the tests first.", "Renamed the helper and checked the tree.", "All tests pass now."])
        self.assertEqual([e.text for e in self.kinds(s, "edit")], [
            "/Users/alice/secret-project/x.py", "/Users/alice/work/proj/src/auth.py"])
        self.assertEqual(s.model, "gemini-2.5-pro")
        self.assertEqual(s.last_active, "2026-01-05T10:01:03.000Z")

    def test_commands_ok_failed_and_detail(self):
        cmds = self.kinds(self.load(self.write()), "command")
        self.assertEqual([(c.text, c.ok) for c in cmds], [("pytest -q", False), ("git status --short", True)])
        self.assertEqual(cmds[0].detail, "FAILED tests/test_login.py::test_token - AssertionError: bad token")
        self.assertEqual(cmds[1].detail, "")

    def test_set_patch_supersedes_stale_record(self):
        s = self.load(self.write())
        self.assertEqual(len(self.kinds(s, "command")), 2)
        self.assertEqual(len([e for e in self.kinds(s, "assistant") if e.text.startswith("I'll run")]), 1)

    def test_context_signals(self):
        s = self.load(self.write(context_pct=40.0))
        self.assertEqual(s.signals.context_window, 1_048_576)
        self.assertEqual(s.signals.context_tokens, round(0.4 * 1_048_576))
        self.assertEqual(s.signals.context_pct, 40.0)
        self.assertEqual(s.signals.level(), "ok")
        self.assertEqual(self.load(self.write(session_id=SID2, context_pct=95.0)).signals.level(), "critical")

    def tokens_session(self, tokens):
        p = self.write()
        fx.append(p, {"id": "m-late", "timestamp": "2026-01-05T11:00:00.000Z", "type": "gemini", "content": "ok",
                      "model": "gemini-2.5-pro", "tokens": tokens})
        return p

    def test_context_tokens_prefer_total(self):
        p = self.tokens_session({"input": 1000, "output": 50, "cached": 900, "thoughts": 30, "tool": 20, "total": 1100})
        self.assertEqual(self.load(p).signals.context_tokens, 1100)

    def test_context_tokens_sum_every_kind_but_cached_without_total(self):
        for total in (None, 0):
            tokens = {"input": 1000, "output": 50, "cached": 900, "thoughts": 30, "tool": 20}
            if total is not None:
                tokens["total"] = total
            with self.subTest(total=total):
                self.assertEqual(self.load(self.tokens_session(tokens)).signals.context_tokens, 1100)

    def test_context_tokens_ignore_non_integer_counts(self):
        p = self.tokens_session({"input": "1000", "output": 50, "thoughts": True, "tool": None, "total": "9"})
        self.assertEqual(self.load(p).signals.context_tokens, 50)

    def test_last_active_from_a_patch_without_messages(self):
        p = self.write()
        fx.append(p, {"$set": {"lastUpdated": "2026-01-06T09:30:00.000Z"}})
        self.assertEqual(self.load(p).last_active, "2026-01-06T09:30:00.000Z")

    def test_message_timestamps_win_over_patch_last_updated(self):
        p = self.write()
        fx.append(p, {"$set": {"messages": [{"id": "z", "timestamp": "2026-01-07T00:00:00.000Z", "type": "info",
                                             "content": "x"}], "lastUpdated": "2026-01-09T00:00:00.000Z"}})
        self.assertEqual(self.load(p).last_active, "2026-01-07T00:00:00.000Z")

    def test_last_active_falls_back_to_the_header(self):
        p = self.home / ".gemini" / "tmp" / "proj-x" / "chats" / "session-2026-01-05T10-00-aaaa1111.jsonl"
        p.parent.mkdir(parents=True)
        (p.parent.parent / ".project_root").write_text(CWD)
        p.write_bytes(fx._line({"sessionId": SID, "startTime": "2026-01-05T10:00:00.000Z",
                                "lastUpdated": "2026-01-05T10:05:00.000Z", "kind": "main"}))
        self.assertEqual(self.load(p).last_active, "2026-01-05T10:05:00.000Z")

    def test_context_window_env_override(self):
        path = self.write(context_pct=40.0)
        with mock.patch.dict(os.environ, {"HCP_CONTEXT_WINDOW": "500000"}):
            self.assertEqual(self.load(path).signals.context_window, 500000)
        with mock.patch.dict(os.environ, {"HCP_CONTEXT_WINDOW": "junk"}):
            self.assertEqual(self.load(path).signals.context_window, 1_048_576)

    def test_want_empty_reads_signals_only(self):
        path = self.write(pad_bytes=3_000_000)
        full = self.load(path)
        sig = self.load(path, want={})
        self.assertEqual(sig.events, [])
        self.assertEqual(sig.signals.context_tokens, full.signals.context_tokens)
        self.assertFalse(sig.truncated)
        self.assertLess(sig.bytes_scanned, full.bytes_scanned)

    def test_custom_want(self):
        s = self.load(self.write(), want={"user": 1, "assistant": 1, "call": 1})
        self.assertEqual(len(self.kinds(s, "user")), 1)
        self.assertEqual(self.kinds(s, "user")[0].text[:12], "Now run the ")
        s = self.load(self.write(), want={"call": 1})
        self.assertEqual([e.text for e in s.events], ["git status --short"])
        self.assertEqual(self.kinds(s, "assistant"), [])

    def test_eof_bloat_is_bounded(self):
        path = self.write(pad_bytes=3_000_000)
        s = self.load(path)
        self.assertEqual(len(self.kinds(s, "user")), 3)
        self.assertLessEqual(s.bytes_scanned, path.stat().st_size)
        capped = self.load(path, want={"user": 1})
        self.assertEqual(len(self.kinds(capped, "user")), 1)
        self.assertFalse(capped.truncated)
        self.assertLess(capped.bytes_scanned, s.bytes_scanned)

    def test_budget_exhausted_marks_truncated(self):
        s = self.load(self.write(pad_bytes=3_000_000), budget=200_000)
        self.assertTrue(s.truncated)
        self.assertLessEqual(s.bytes_scanned, 200_000 + tail.CHUNK)

    def test_malformed_lines_and_invalid_utf8(self):
        path = self.write()
        with open(path, "ab") as f:
            f.write(b"{not json\n")
            f.write(b"\xff\xfe\x00garbage\n")
            f.write(b'{"id":"m-99","type":"user","content":"caf\xe9 \xff done"}\n')
            f.write(b'{"id":"m-100","type":"gemini","content":"half written", "tok')
        s = self.load(path)
        users = self.kinds(s, "user")
        self.assertIn("caf", users[-1].text)
        self.assertIn("done", users[-1].text)
        self.assertEqual(s.signals.context_tokens, round(0.4 * 1_048_576))

    def test_all_garbage_file(self):
        path = self.write()
        path.write_bytes(b"\x00\x01\x02not json at all\n" * 50)
        s = self.load(path)
        self.assertEqual(s.events, [])
        self.assertIsNone(s.signals.context_tokens)


class Pressure(GeminiCase):
    def test_rate_limit_active_when_newer_than_last_reply(self):
        s = self.load(self.write(rate_limited=True))
        self.assertTrue(s.signals.rate_limited)
        self.assertIn("RESOURCE_EXHAUSTED", s.signals.rate_limit_note)
        self.assertIsNone(s.signals.resets_at)
        self.assertEqual(s.signals.level(), "rate_limited")

    def test_rate_limit_cleared_by_later_reply(self):
        path = self.write(rate_limited=True)
        fx.append(path, {"id": "m-200", "timestamp": "2026-01-05T11:00:00.000Z", "type": "gemini",
                         "content": "Back online.", "model": "gemini-2.5-pro",
                         "tokens": {"input": 1000, "output": 10, "cached": 0, "thoughts": 0, "tool": 0, "total": 1010}})
        s = self.load(path)
        self.assertFalse(s.signals.rate_limited)
        self.assertEqual(s.signals.context_tokens, 1010)

    def test_rate_limit_older_than_reply_is_ignored(self):
        path = self.write()
        path.write_bytes(b"".join(fx._line(r) for r in [
            {"sessionId": SID, "kind": "main"},
            {"id": "e", "type": "error", "content": "quota exceeded"},
            {"id": "g", "type": "gemini", "content": "ok", "tokens": {"input": 10, "output": 5}},
            {"id": "u", "type": "user", "content": "go on"},
        ]))
        self.assertFalse(self.load(path).signals.rate_limited)

    def test_other_errors_are_not_rate_limits(self):
        path = self.write()
        fx.append(path, {"id": "e2", "timestamp": "2026-01-05T11:00:00.000Z", "type": "error",
                         "content": "Tool failed: ENOENT   no such file"})
        s = self.load(path)
        self.assertFalse(s.signals.rate_limited)

    def test_rate_limit_phrases(self):
        for text in ("Error 429 Too Many Requests", "You exceeded your current quota", "Rate limit reached",
                     "rate-limit hit", "RESOURCE_EXHAUSTED: try later"):
            with self.subTest(text=text):
                path = self.write(session_id=SID2)
                fx.append(path, {"id": "e", "type": "error", "content": text})
                self.assertTrue(self.load(path).signals.rate_limited)
                path.unlink()


class ToolCalls(GeminiCase):
    def records(self, *messages):
        path = self.write()
        path.write_bytes(b"".join(fx._line(r) for r in ({"sessionId": SID, "kind": "main"},) + messages))
        return path

    def gem(self, calls):
        return {"id": "g1", "type": "gemini", "content": "", "toolCalls": calls,
                "tokens": {"input": 10, "output": 5}}

    def test_exit_code_in_output_fails_a_successful_status(self):
        out = "Command: make\nOutput: boom\nError: make: *** [all] Error 2\nExit Code: 2"
        call = {"id": "c", "name": "run_shell_command", "args": {"command": "make"}, "status": "success",
                "result": [{"functionResponse": {"response": {"output": out}}}]}
        cmd = self.kinds(self.load(self.records(self.gem([call]))), "command")[0]
        self.assertIs(cmd.ok, False)
        self.assertEqual(cmd.detail, "Error: make: *** [all] Error 2")

    def test_a_structured_result_keeps_the_names_of_its_fields(self):
        call = {"id": "c", "name": "vault", "args": {"id": 1}, "status": "success",
                "result": [{"functionResponse": {"response": {"api_key": "s3cr3tvalue12"}}}]}
        (event,) = [e for e in self.load(self.records(self.gem([call]))).events if e.kind == "call"]
        self.assertEqual((event.text, event.detail), ("with id", '{"api_key": "s3cr3tvalue12"}'))   # so the scrubber can tell

    def test_cancelled_and_unfinished_commands(self):
        calls = [
            {"id": "a", "name": "run_shell_command", "args": {"command": "sleep 99"}, "status": "cancelled"},
            {"id": "b", "name": "run_shell_command", "args": {"command": "ls"}},
        ]
        cmds = self.kinds(self.load(self.records(self.gem(calls))), "command")
        self.assertEqual([(c.text, c.ok) for c in cmds], [("sleep 99", False), ("ls", None)])
        self.assertEqual(cmds[0].detail, "cancelled")

    def test_failed_edit_is_an_error_not_an_edit(self):
        calls = [{"id": "a", "name": "replace", "args": {"file_path": "/home/alice/a.py"}, "status": "error",
                  "resultDisplay": "could not find the string to replace"}]
        s = self.load(self.records(self.gem(calls)))
        self.assertEqual(self.kinds(s, "edit"), [])
        self.assertEqual(self.kinds(s, "error")[0].text, "replace: could not find the string to replace")

    def test_edit_tool_arg_names(self):
        calls = [{"id": "1", "name": "write_file", "args": {"file_path": "/home/alice/a.py"}, "status": "success"},
                 {"id": "2", "name": "edit", "args": {"absolute_path": "/home/alice/b.py"}, "status": "success"},
                 {"id": "3", "name": "read_file", "args": {"absolute_path": "/home/alice/c.py"}, "status": "success"}]
        s = self.load(self.records(self.gem(calls)))
        self.assertEqual([e.text for e in self.kinds(s, "edit")], ["/home/alice/a.py", "/home/alice/b.py"])

    def test_user_content_parts_and_referenced_files(self):
        user = {"id": "u", "type": "user", "content": [
            {"text": "Explain @src/a.py"}, {"text": "\n--- Content from referenced files ---\nsecret body"}]}
        s = self.load(self.records(user, self.gem([])))
        self.assertEqual(self.kinds(s, "user")[0].text, "Explain @src/a.py")

    def test_noise_user_messages_are_dropped(self):
        noise = ["<system-reminder>x</system-reminder>", "Caveat: ignore", "[Request interrupted by user]",
                 "This session is being continued from a previous", "# AGENTS.md instructions for /x", "   "]
        records = [{"id": "n%d" % i, "type": "user", "content": t} for i, t in enumerate(noise)]
        s = self.load(self.records(*records))
        self.assertEqual(self.kinds(s, "user"), [])


class LoadJson(GeminiCase):
    def test_json_file_matches_jsonl(self):
        a = self.load(self.write(session_id=SID, fmt="jsonl"))
        b = self.load(self.write(session_id=SID2, fmt="json", layout="hash"))
        self.assertEqual(a.events, b.events)
        self.assertEqual(a.signals, b.signals)
        self.assertFalse(b.truncated)

    def test_json_rate_limit(self):
        s = self.load(self.write(fmt="json", rate_limited=True))
        self.assertTrue(s.signals.rate_limited)

    def test_json_over_budget_is_refused(self):
        path = self.write(fmt="json", pad_bytes=3_000_000)
        s = self.load(path, budget=1_000_000)
        self.assertTrue(s.truncated)
        self.assertEqual(s.events, [])
        self.assertIsNone(s.signals.context_tokens)
        self.assertEqual(s.bytes_scanned, 0)

    def test_json_within_budget_loads(self):
        path = self.write(fmt="json", pad_bytes=3_000_000)
        s = self.load(path, budget=tail.DEFAULT_BUDGET)
        self.assertFalse(s.truncated)
        self.assertEqual(len(self.kinds(s, "user")), 3)

    def test_unchanged_json_file_is_parsed_once(self):
        path = self.write(fmt="json")
        ref = gemini.discover(None, 5)[0]
        real = json.loads
        with mock.patch.object(gemini.json, "loads", side_effect=real) as loads:
            first = gemini.load(ref)
            second = gemini.load(ref)
            self.assertEqual(loads.call_count, 1)
            self.assertEqual(first, second)
            first.events.clear()
            first.signals.context_tokens = 1
            third = gemini.load(ref)
            self.assertEqual(third, second)
            self.assertEqual(loads.call_count, 1)
            gemini.load(ref, want={})
            self.assertEqual(loads.call_count, 2)
            data = json.loads(path.read_text())
            data["messages"].append({"id": "m-new", "type": "user", "content": "one more thing"})
            path.write_text(json.dumps(data))
            fresh = gemini.load(ref)
            self.assertEqual(loads.call_count, 4)
            self.assertEqual(self.kinds(fresh, "user")[-1].text, "one more thing")

    def test_json_cache_is_bounded(self):
        for i in range(gemini._CACHE_SIZE + 8):
            path = self.write(fmt="json", session_id="%08d-0000-4000-8000-000000000000" % i, cwd="/Users/alice/p%d" % i)
            gemini.load(gemini.discover("/Users/alice/p%d" % i, 1)[0])
        self.assertEqual(len(gemini._json_cache), gemini._CACHE_SIZE)

    def test_json_want_empty(self):
        s = self.load(self.write(fmt="json"), want={})
        self.assertEqual(s.events, [])
        self.assertIsNotNone(s.signals.context_tokens)

    def test_malformed_json_gives_empty_session(self):
        path = self.write(fmt="json")
        path.write_bytes(path.read_bytes()[:200])
        s = self.load(path)
        self.assertEqual(s.events, [])
        self.assertIsNone(s.signals.context_tokens)

    def test_json_with_wrong_shape(self):
        path = self.write(fmt="json")
        for body in (b"[]", b'{"messages": 5}', b'{"messages": [1, "x", null, {"type": "user", "content": 4}]}', b"\xff\xfe"):
            with self.subTest(body=body):
                path.write_bytes(body)
                self.assertEqual(self.load(path).events, [])


if __name__ == "__main__":
    unittest.main()
