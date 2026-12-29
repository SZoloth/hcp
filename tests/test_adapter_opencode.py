import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hcp.adapters import opencode
from hcp.model import Ref
from tests.fixtures import opencode as fx
from tests.fixtures import calls

CWD = "/Users/alice/work/proj"
OTHER = "/Users/alice/work/other"
SCHEMAS = ("v1", "v2", "legacy")


class OpenCodeCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        env = {
            "HOME": str(self.home),
            "CLAUDE_CONFIG_DIR": str(self.home / ".claude"),
            "CODEX_HOME": str(self.home / ".codex"),
            "GEMINI_CLI_HOME": str(self.home),
            "OPENCODE_DATA_DIR": str(fx.store_root(self.home)),
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("HCP_CONTEXT_WINDOW", "XDG_DATA_HOME"):
            os.environ.pop(name, None)
        self.addCleanup(self.tmp.cleanup)

    def write(self, sid="ses_a", cwd=CWD, **kw):
        return fx.write_session(self.home, cwd, session_id=sid, **kw)

    def load(self, sid="ses_a", **kw):
        return opencode.load(opencode.by_id(sid), **kw)

    def kinds(self, session, kind):
        return calls(session, kind) if kind in ("command", "edit", "error") else [e for e in session.events if e.kind == kind]

    def db(self):
        return sqlite3.connect(str(fx.store_root(self.home) / "opencode.db"))

    def reply(self, sid, schema, *, tokens=None, error=None):
        """Append an assistant message newer than everything in the session."""
        data = {"role": "assistant", "modelID": fx.MODEL, "time": {"created": 1, "completed": 2},
                "tokens": tokens or {"input": 7, "output": 3, "reasoning": 0, "cache": {"read": 0, "write": 0}}}
        if error:
            data["error"] = error
        if schema == "legacy":
            d = fx.store_root(self.home) / "storage" / "message" / sid
            (d / ("msg_%s_9999.json" % sid)).write_text(json.dumps(dict(data, id="msg_%s_9999" % sid)))
            return
        db = self.db()
        t = fx.BASE_MS + 10_000_000
        if schema == "v1":
            db.execute("INSERT INTO message VALUES (?,?,?,?,?)", ("msg_late", sid, t, t, json.dumps(data)))
        else:
            data.pop("role")
            data["model"] = {"id": data.pop("modelID")}
            db.execute("INSERT INTO session_message VALUES (?,?,?,?,?,?)",
                       ("msg_late", sid, "assistant", 999, t, json.dumps(data)))
        db.commit()
        db.close()


class Basics(OpenCodeCase):
    def test_root_resolution(self):
        self.assertEqual(opencode.root(), str(fx.store_root(self.home)))
        with mock.patch.dict(os.environ, {"OPENCODE_DATA_DIR": ""}):
            os.environ["XDG_DATA_HOME"] = "/srv/xdg"
            self.assertEqual(opencode.root(), "/srv/xdg/opencode")
            del os.environ["XDG_DATA_HOME"]
            self.assertEqual(opencode.root(), str(self.home / ".local" / "share" / "opencode"))

    def test_argv(self):
        self.assertEqual(opencode.resume("ses_1"), ["opencode", "--session", "ses_1"])
        self.assertEqual(opencode.launch("do it"), ["opencode", "--prompt", "do it"])

    def test_missing_store(self):
        self.assertEqual(opencode.discover(CWD), [])
        self.assertEqual(opencode.discover(None), [])
        self.assertIsNone(opencode.by_id("ses_a"))
        for path in ("/nonexistent/opencode.db", "/nonexistent/storage/session/p/ses_a.json"):
            s = opencode.load(Ref("opencode", "ses_a", path, "", 0.0))
            self.assertEqual(s.events, [])
            self.assertIsNone(s.signals.context_tokens)

    def test_context_window_table(self):
        self.assertEqual(opencode._window("claude-sonnet-4-5"), 200_000)
        self.assertEqual(opencode._window("anthropic.Claude-opus"), 200_000)
        self.assertEqual(opencode._window("claude-opus-5-5"), 1_000_000)
        self.assertEqual(opencode._window("claude-sonnet-4-20250514"), 200_000)
        self.assertEqual(opencode._window("gpt-5-codex"), 400_000)
        self.assertEqual(opencode._window("gemini-2.5-pro"), 1_048_576)
        self.assertIsNone(opencode._window("llama-3"))
        self.assertIsNone(opencode._window(""))
        with mock.patch.dict(os.environ, {"HCP_CONTEXT_WINDOW": "777"}):
            self.assertEqual(opencode._window("llama-3"), 777)
            self.assertEqual(opencode._window("claude-x"), 777)


class Discover(OpenCodeCase):
    def test_by_cwd_every_schema(self):
        for schema in SCHEMAS:
            with self.subTest(schema=schema):
                self.setUp()
                path = self.write(schema=schema)
                self.write(sid="ses_b", cwd=OTHER, schema=schema)
                refs = opencode.discover(CWD)
                self.assertEqual([r.session_id for r in refs], ["ses_a"])
                self.assertEqual((refs[0].harness, refs[0].cwd, refs[0].path), ("opencode", CWD, str(path)))
                self.assertAlmostEqual(refs[0].mtime, fx.BASE_MS / 1000.0 + 60, places=2)
                self.assertEqual({r.session_id for r in opencode.discover(None)}, {"ses_a", "ses_b"})
                self.assertEqual(opencode.discover("/Users/alice/nowhere"), [])

    def test_symlinked_cwd_finds_sessions_recorded_under_the_real_path(self):
        real = Path(os.path.realpath(self.home)) / "work" / "proj"
        real.mkdir(parents=True)
        link = Path(os.path.realpath(self.home)) / "link"
        link.symlink_to(real)
        for schema in SCHEMAS:
            with self.subTest(schema=schema):
                self.setUp()
                self.write(cwd=str(real), schema=schema)
                self.write(sid="ses_b", cwd=OTHER, schema=schema)
                for given in (str(link), str(real), str(link) + "/"):
                    refs = opencode.discover(given)
                    self.assertEqual([(r.session_id, r.cwd) for r in refs], [("ses_a", str(real))], given)

    def test_newest_first_and_limit(self):
        for schema in SCHEMAS:
            with self.subTest(schema=schema):
                self.setUp()
                self.write(sid="ses_old", schema=schema, mtime=1_700_000_000)
                self.write(sid="ses_new", schema=schema, mtime=1_700_000_900)
                self.write(sid="ses_mid", schema=schema, mtime=1_700_000_400)
                self.assertEqual([r.session_id for r in opencode.discover(CWD)], ["ses_new", "ses_mid", "ses_old"])
                self.assertEqual([r.session_id for r in opencode.discover(CWD, limit=2)], ["ses_new", "ses_mid"])

    def test_subagent_and_archived_sessions_are_skipped(self):
        for schema in SCHEMAS:
            with self.subTest(schema=schema):
                self.setUp()
                self.write(sid="ses_main", schema=schema)
                self.write(sid="ses_child", schema=schema, parent_id="ses_main")
                self.write(sid="ses_gone", schema=schema, archived=True)
                self.assertEqual([r.session_id for r in opencode.discover(CWD)], ["ses_main"])
                self.assertIsNone(opencode.by_id("ses_child"))
                self.assertIsNone(opencode.by_id("ses_gone"))

    def test_by_id_every_schema(self):
        for schema in SCHEMAS:
            with self.subTest(schema=schema):
                self.setUp()
                path = self.write(schema=schema)
                ref = opencode.by_id("ses_a")
                self.assertEqual((ref.session_id, ref.cwd, ref.path), ("ses_a", CWD, str(path)))
                self.assertIsNone(opencode.by_id("ses_nope"))
                self.assertIsNone(opencode.by_id(""))

    def test_unsafe_session_ids_never_become_refs(self):
        for schema, bad in (("v1", ("--evil", "x" * 1204, "a/b", "..")), ("v2", ("--evil", "x" * 1204, "a/b", "..")),
                            ("legacy", ("--evil", "x" * 129, ".hidden"))):
            with self.subTest(schema=schema):
                self.setUp()
                self.write(sid="ses_ok", schema=schema, mtime=1_700_000_000)
                for sid in bad:
                    self.write(sid=sid, schema=schema, mtime=1_700_000_900)
                for cwd in (CWD, None):
                    self.assertEqual([r.session_id for r in opencode.discover(cwd, 1)], ["ses_ok"])
                    self.assertEqual([r.session_id for r in opencode.discover(cwd)], ["ses_ok"])
                for sid in bad + ("",):
                    self.assertIsNone(opencode.by_id(sid), sid[:20])

    def test_both_schema_generations_in_one_db(self):
        self.write(sid="ses_old", schema="v1", mtime=1_700_000_000)
        self.write(sid="ses_new", schema="v2", mtime=1_700_000_500)
        self.assertEqual([r.session_id for r in opencode.discover(CWD)], ["ses_new", "ses_old"])
        self.assertEqual(self.load("ses_old").signals.context_tokens, 80_000)
        self.assertEqual(self.load("ses_new").signals.context_tokens, 80_000)

    def test_db_wins_over_legacy_files(self):
        self.write(sid="ses_db", schema="v1")
        self.write(sid="ses_file", schema="legacy")
        self.assertEqual([r.session_id for r in opencode.discover(CWD)], ["ses_db"])

    def test_legacy_scan_is_bounded(self):
        self.write(sid="ses_a", schema="legacy")
        with mock.patch.object(opencode, "LEGACY_SCAN", 0):
            self.assertEqual(opencode.discover(CWD), [])

    def test_unreadable_stores_yield_nothing(self):
        root = fx.store_root(self.home)
        root.mkdir(parents=True)
        (root / "opencode.db").write_bytes(b"this is not a sqlite database" * 100)
        self.assertEqual(opencode.discover(CWD), [])
        self.assertIsNone(opencode.by_id("ses_a"))
        s = opencode.load(Ref("opencode", "ses_a", str(root / "opencode.db"), CWD, 0.0))
        self.assertEqual(s.events, [])
        (root / "opencode.db").write_bytes(b"")
        self.assertEqual(opencode.discover(None), [])
        con = sqlite3.connect(str(root / "opencode.db"))
        con.execute("CREATE TABLE unrelated (x)")
        con.commit()
        con.close()
        self.assertEqual(opencode.discover(None), [])

    def test_legacy_garbage_files_are_skipped(self):
        self.write(schema="legacy")
        d = fx.store_root(self.home) / "storage" / "session" / "proj"
        (d / "broken.json").write_text("{nope")
        (d / "list.json").write_text("[]")
        (d / "bytes.json").write_bytes(b"\xff\xfe\x00")
        self.assertEqual([r.session_id for r in opencode.discover(CWD)], ["ses_a"])


class Load(OpenCodeCase):
    def test_events_every_schema(self):
        for schema in SCHEMAS:
            with self.subTest(schema=schema):
                self.setUp()
                self.write(schema=schema)
                s = self.load()
                self.assertFalse(s.truncated)
                self.assertEqual([e.text[:20] for e in self.kinds(s, "user")], [
                    "Fix the failing logi", "Also rename the help", "Now run the tests ag"])
                self.assertTrue(all("Called the Read tool" not in e.text for e in s.events))
                self.assertEqual([e.text for e in self.kinds(s, "assistant")], [
                    "I'll run the tests first.", "Renamed the helper and checked the tree.", "All tests pass now."])
                self.assertEqual([e.text for e in self.kinds(s, "edit")], [
                    "/Users/alice/secret-project/x.py", "/Users/alice/work/proj/src/auth.py"])
                self.assertEqual([(c.text, c.ok) for c in self.kinds(s, "command")], [
                    ("pytest -q", False), ("npm run build", False), ("git status --short", True)])
                self.assertEqual(s.model, fx.MODEL)
                self.assertEqual(s.last_active, "2026-01-05T08:00:05Z")

    def test_command_failure_details(self):
        for schema in SCHEMAS:
            with self.subTest(schema=schema):
                self.setUp()
                self.write(schema=schema)
                cmds = self.kinds(self.load(), "command")
                self.assertTrue(cmds[0].detail.startswith("FAILED tests/test_login.py::test_token"))
                self.assertEqual(cmds[1].detail, "spawn npm ENOENT")
                self.assertEqual(cmds[2].detail, "")

    def test_signals_every_schema(self):
        for schema in SCHEMAS:
            with self.subTest(schema=schema):
                self.setUp()
                self.write(schema=schema, context_pct=40.0)
                sig = self.load().signals
                self.assertEqual((sig.context_tokens, sig.context_window, sig.context_pct), (80_000, 200_000, 40.0))
                self.assertEqual(sig.level(), "ok")
                self.assertFalse(sig.rate_limited)
        self.setUp()
        self.write(context_pct=92.5)
        self.assertEqual(self.load().signals.level(), "critical")

    def test_context_window_env_override(self):
        self.write()
        with mock.patch.dict(os.environ, {"HCP_CONTEXT_WINDOW": "100000"}):
            self.assertEqual(self.load().signals.context_pct, 80.0)

    def test_unknown_model_has_no_window(self):
        self.write()
        con = self.db()
        con.execute("UPDATE message SET data = REPLACE(data, 'claude-sonnet-4-5', 'llama-3')")
        con.commit()
        con.close()
        sig = self.load().signals
        self.assertEqual(sig.context_tokens, 80_000)
        self.assertIsNone(sig.context_window)
        self.assertIsNone(sig.context_pct)
        self.assertEqual(sig.level(), "unknown")

    def test_want_empty_every_schema(self):
        for schema in SCHEMAS:
            with self.subTest(schema=schema):
                self.setUp()
                self.write(schema=schema, rate_limited=True)
                s = self.load(want={})
                self.assertEqual(s.events, [])
                self.assertEqual(s.signals.context_tokens, 80_000)
                self.assertTrue(s.signals.rate_limited)

    def test_custom_want(self):
        self.write()
        s = self.load(want={"call": 1})
        self.assertEqual([(e.kind, e.tool, e.text) for e in s.events], [("call", "bash", "git status --short")])

    def test_rate_limit_active_then_cleared(self):
        for schema in SCHEMAS:
            with self.subTest(schema=schema):
                self.setUp()
                self.write(schema=schema, rate_limited=True)
                s = self.load()
                self.assertTrue(s.signals.rate_limited)
                self.assertEqual(s.signals.rate_limit_note, fx.RATE_LIMIT_MESSAGE)
                self.assertEqual(s.signals.level(), "rate_limited")
                self.assertEqual(s.signals.context_tokens, 80_000)
                self.reply("ses_a", schema)
                s = self.load()
                self.assertFalse(s.signals.rate_limited)
                self.assertEqual(s.signals.context_tokens, 10)

    def test_rate_limit_message_patterns(self):
        for schema in ("v1", "v2"):
            for status, name, message, limited in (
                (429, "APIError", "x", True),
                (None, "APIError", "You exceeded your current quota", True),
                (None, "RateLimitError", "slow down", True),
                (500, "APIError", "internal server error", False),
                (401, "APIError", "bad key", False),
                (None, "MessageAbortedError", "", False),
            ):
                with self.subTest(schema=schema, message=message):
                    self.setUp()
                    self.write(schema=schema)
                    data = {"message": message}
                    if status:
                        data["statusCode"] = status
                    self.reply("ses_a", schema, error={"name": name, "data": data})
                    self.assertEqual(self.load().signals.rate_limited, limited)

    def test_message_limit_bounds_the_read(self):
        for schema in SCHEMAS:
            with self.subTest(schema=schema):
                self.setUp()
                self.write(schema=schema)
                with mock.patch.object(opencode, "MAX_MESSAGES", 2):
                    s = self.load()
                self.assertTrue(s.truncated)
                self.assertEqual([e.text[:12] for e in self.kinds(s, "user")], ["Now run the "])
                self.assertEqual([e for e in s.events if e.kind == "call"], [])
                self.assertEqual(s.signals.context_tokens, 80_000)

    def test_the_first_ask_and_the_newest_messages_survive_a_spent_byte_budget(self):
        for schema in SCHEMAS:
            with self.subTest(schema=schema):
                self.setUp()
                self.write(schema=schema, pad_bytes=1_900_000)   # tool results of 200 kB each
                whole = self.load()
                with mock.patch.object(opencode.tail, "DEFAULT_BUDGET", 3_400_000):   # the fixture's three system messages take 3.3 MB
                    s = opencode.load(opencode.by_id("ses_a"), 3_400_000)
                self.assertTrue(s.goal.startswith("Fix the failing login tests."), s.goal)
                self.assertEqual(self.kinds(s, "user")[-1].text, "Now run the tests again and show me the result")
                self.assertTrue(s.truncated)
                self.assertLess(s.bytes_scanned, whole.bytes_scanned)

    def test_a_message_too_large_to_read_marks_the_session(self):
        for schema in SCHEMAS:
            with self.subTest(schema=schema):
                self.setUp()
                path = self.write(schema=schema)
                self.assertFalse(self.load().truncated)
                if schema == "legacy":
                    part = sorted((fx.store_root(self.home) / "storage" / "part").rglob("*.json"))[0]
                    part.write_text(json.dumps({"type": "text", "text": "x" * 5000}))
                else:
                    con = self.db()
                    con.execute({"v1": "UPDATE part SET data = ? WHERE id = (SELECT MIN(id) FROM part)",
                                 "v2": "UPDATE session_message SET data = ? WHERE seq = 0"}[schema], (json.dumps({"type": "text", "text": "x" * 5000}),))
                    con.commit()
                    con.close()
                with mock.patch.object(opencode, "MAX_ROW", 4000):
                    s = opencode.load(Ref("opencode", "ses_a", str(path), CWD, 0.0))
                self.assertTrue(s.truncated)
                self.assertEqual(len(self.kinds(s, "user")), 2)

    def test_messages_query_is_limited(self):
        self.write()
        con = self.db()
        for i in range(600):
            con.execute("INSERT INTO message VALUES (?,?,?,?,?)",
                        ("old%d" % i, "ses_a", i, i, json.dumps({"role": "user", "time": {"created": i}})))
            con.execute("INSERT INTO part VALUES (?,?,?,?,?,?)",
                        ("oldp%d" % i, "old%d" % i, "ses_a", i, i, json.dumps({"type": "text", "text": "old ask %d" % i})))
        con.commit()
        con.close()
        s = self.load(want={"user": 1000})
        self.assertTrue(s.truncated)
        self.assertLessEqual(len(self.kinds(s, "user")), 200)
        self.assertLess(s.bytes_scanned, 30_000)
        s = self.load(want={"user": 1000})
        self.assertTrue(s.truncated)
        self.assertLessEqual(len(self.kinds(s, "user")), opencode.MAX_MESSAGES)

    def test_a_large_tool_result_is_skipped_and_a_large_text_part_is_read(self):
        for schema in ("v1", "v2"):
            with self.subTest(schema=schema):
                self.setUp()
                self.write(schema=schema)
                con = self.db()
                part = {"v1": "part", "v2": "session_part"}[schema]
                rows = con.execute("SELECT rowid, data FROM %s" % part).fetchall()
                (tool, _), (text, _) = ([(i, d) for i, d in rows if want in d][-1] for want in ('"bash"', "All tests pass now."))
                con.execute("UPDATE %s SET data = json_set(data, '$.pad', ?) WHERE rowid = ?" % part, ("x" * 3_000_000, tool))
                con.execute("UPDATE %s SET data = json_set(data, '$.pad', ?) WHERE rowid = ?" % part, ("x" * 2_000_000, text))
                con.commit()
                con.close()
                s = self.load()
                self.assertEqual(self.kinds(s, "assistant")[-1].text, "All tests pass now.")
                self.assertTrue(2_000_000 < s.bytes_scanned < 2_100_000, s.bytes_scanned)

    def test_padding_under_the_cap_still_loads(self):
        self.write(pad_bytes=400_000)
        s = self.load()
        self.assertEqual(len(self.kinds(s, "user")), 3)
        self.assertGreater(s.bytes_scanned, 400_000)

    def test_malformed_rows_and_invalid_utf8(self):
        self.write()
        con = self.db()
        t = fx.BASE_MS + 5_000_000
        con.execute("INSERT INTO message VALUES ('bad1','ses_a',?,?,'{not json')", (t, t))
        con.execute("INSERT INTO message VALUES ('bad2','ses_a',?,?,'[1,2]')", (t + 1, t + 1))
        con.execute("INSERT INTO message VALUES ('bad3','ses_a',?,?,NULL)", (t + 2, t + 2))
        con.execute("INSERT INTO message VALUES ('u9','ses_a',?,?,?)", (t + 3, t + 3, json.dumps({"role": "user"})))
        con.execute("INSERT INTO part VALUES ('p9','u9','ses_a',?,?,CAST(? AS TEXT))",
                    (t, t, b'{"type":"text","text":"caf\xe9 \xff done"}'))
        con.execute("INSERT INTO part VALUES ('p10','u9','ses_a',?,?,'{broken')", (t + 1, t + 1))
        con.commit()
        con.close()
        s = self.load()
        users = self.kinds(s, "user")
        self.assertIn("caf", users[-1].text)
        self.assertIn("done", users[-1].text)
        self.assertEqual(s.signals.context_tokens, 80_000)

    def test_part_with_wrong_shapes(self):
        self.write()
        con = self.db()
        t = fx.BASE_MS + 5_000_000
        con.execute("INSERT INTO message VALUES ('a9','ses_a',?,?,?)", (t, t, json.dumps({
            "role": "assistant", "tokens": "many", "error": "boom", "modelID": 5})))
        for i, body in enumerate(({"type": "tool", "tool": "bash", "state": "running"},
                                  {"type": "tool", "tool": "bash", "state": {"status": "completed", "input": []}},
                                  {"type": "tool", "state": {}}, {"type": "text", "text": 5}, {"type": 7})):
            con.execute("INSERT INTO part VALUES (?,?,?,?,?,?)", ("pp%d" % i, "a9", "ses_a", t, t, json.dumps(body)))
        con.commit()
        con.close()
        self.assertEqual(len(self.kinds(self.load(), "user")), 3)

    def test_running_tool_has_unknown_outcome(self):
        self.write()
        con = self.db()
        t = fx.BASE_MS + 5_000_000
        con.execute("INSERT INTO message VALUES ('a9','ses_a',?,?,?)", (t, t, json.dumps({"role": "assistant"})))
        con.execute("INSERT INTO part VALUES ('pr','a9','ses_a',?,?,?)", (t, t, json.dumps({
            "type": "tool", "tool": "bash", "state": {"status": "running", "input": {"command": "sleep 5"}}})))
        con.commit()
        con.close()
        last = self.kinds(self.load(), "command")[-1]
        self.assertEqual((last.text, last.ok), ("sleep 5", None))

    def test_session_row_without_messages(self):
        self.write()
        con = self.db()
        con.execute("DELETE FROM message")
        con.execute("DELETE FROM part")
        con.commit()
        con.close()
        s = self.load()
        self.assertEqual(s.events, [])
        self.assertIsNone(s.signals.context_tokens)
        self.assertFalse(s.truncated)

    def test_db_missing_message_table(self):
        self.write()
        con = self.db()
        con.execute("DROP TABLE part")
        con.commit()
        con.close()
        ref = Ref("opencode", "ses_a", str(fx.store_root(self.home) / "opencode.db"), CWD, 0.0)
        self.assertEqual(opencode.load(ref).events, [])
        self.assertEqual(opencode.discover(CWD), [])


class SchemaV2Shapes(OpenCodeCase):
    """Shapes the second sqlite generation writes: a `shell` tool, block-list output, inline reply text."""

    def add_reply(self, content, parts, tokens=None):
        t = fx.BASE_MS + 10_000_000
        data = {"model": {"id": fx.MODEL}, "time": {"created": t},
                "tokens": tokens or {"input": 10, "output": 5, "reasoning": 7, "cache": {"read": 0, "write": 0}}}
        if content is not None:
            data["content"] = content
        con = self.db()
        con.execute("INSERT INTO session_message VALUES (?,?,?,?,?,?)", ("msg_v2", "ses_a", "assistant", 999, t, json.dumps(data)))
        for i, part in enumerate(parts):
            con.execute("INSERT INTO session_part VALUES (?,?,?,?,?,?,?)",
                        ("msg_v2", "ses_a", i, part["type"], part.get("callID"), t + i, json.dumps(part)))
        con.commit()
        con.close()

    @staticmethod
    def shell(call, command, status, content, exit_code):
        return {"type": "tool", "name": "shell", "callID": call, "state": {
            "status": status, "input": {"command": command, "workdir": CWD},
            "content": content, "metadata": {"exit": exit_code, "status": status, "truncated": False}}}

    def test_shell_tool_is_a_command_and_its_block_output_is_the_error(self):
        self.write(schema="v2")
        blocks = [{"type": "text", "text": "compiling\nmake: *** [all] Error 2\n"}]
        self.add_reply(None, [self.shell("s1", "make all", "completed", blocks, 2),
                              self.shell("s2", "git status", "completed", [{"type": "text", "text": "clean"}], 0)])
        cmds = self.kinds(self.load(), "command")
        self.assertEqual([(c.text, c.ok, c.detail) for c in cmds[-2:]], [
            ("make all", False, "make: *** [all] Error 2"), ("git status", True, "")])

    def test_a_job_left_in_the_background_has_only_started(self):
        self.write(schema="v2")
        said = [{"type": "text", "text": "Shell moved to the background"}]
        flagged, moved, ended = (self.shell("s%d" % n, "job %d" % n, "completed", said, code) for n, code in ((1, None), (2, None), (3, 0)))
        flagged["state"]["input"]["background"] = moved["state"]["metadata"]["background"] = ended["state"]["metadata"]["background"] = True
        self.add_reply(None, [flagged, moved, ended])
        self.assertEqual([(e.text, e.ok, e.started) for e in self.load().events if e.kind == "call"][-3:], [("job 1", None, True), ("job 2", None, True), ("job 3", True, False)])

    def test_a_boolean_exit_is_not_a_failure_code(self):
        self.write(schema="v2")
        ok = [{"type": "text", "text": "done"}]
        self.add_reply(None, [self.shell("s1", "job one", "completed", ok, True),
                              self.shell("s2", "job two", "completed", ok, False),
                              self.shell("s3", "job three", "completed", ok, 1)])
        cmds = self.kinds(self.load(), "command")[-3:]
        self.assertEqual([(c.text, c.ok) for c in cmds], [("job one", True), ("job two", True), ("job three", False)])

    def test_failed_non_shell_tool_reports_the_block_output(self):
        self.write(schema="v2")
        part = {"type": "tool", "name": "read", "callID": "r1", "state": {
            "status": "error", "input": {"filePath": "/x"}, "content": [{"type": "text", "text": "ENOENT: no such file"}]}}
        self.add_reply(None, [part])
        self.assertEqual(self.kinds(self.load(), "error")[-1].text, "read: ENOENT: no such file")

    def test_output_and_error_still_win_over_content(self):
        self.write(schema="v2")
        part = self.shell("s1", "npm test", "error", [{"type": "text", "text": "from content"}], 1)
        part["state"]["error"] = "spawn npm ENOENT"
        self.add_reply(None, [part])
        self.assertEqual(self.kinds(self.load(), "command")[-1].detail, "spawn npm ENOENT")

    def test_reasoning_tokens_count_toward_context(self):
        self.write(schema="v2")
        self.add_reply(None, [])
        self.assertEqual(self.load().signals.context_tokens, 22)

    def test_inline_reply_text_when_there_are_no_text_parts(self):
        self.write(schema="v2")
        inline = [{"type": "reasoning", "text": "hidden thought"}, {"type": "text", "text": "Inline answer.", "state": {}}]
        self.add_reply(inline, [])
        self.assertEqual(self.kinds(self.load(), "assistant")[-1].text, "Inline answer.")

    def test_text_parts_win_over_inline_content(self):
        self.write(schema="v2")
        self.add_reply([{"type": "text", "text": "inline copy"}], [{"type": "text", "text": "Part answer."}])
        self.assertEqual(self.kinds(self.load(), "assistant")[-1].text, "Part answer.")


class ReadOnly(OpenCodeCase):
    def test_load_never_writes_the_database(self):
        path = self.write()
        before = (path.stat().st_mtime_ns, path.read_bytes())
        self.load()
        opencode.discover(CWD)
        opencode.by_id("ses_a")
        self.assertEqual((path.stat().st_mtime_ns, path.read_bytes()), before)
        self.assertEqual(sorted(p.name for p in path.parent.iterdir()), ["opencode.db"])


if __name__ == "__main__":
    unittest.main()
