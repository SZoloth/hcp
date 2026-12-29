import json
import os
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from hcp.adapters import cursor
from hcp.model import Ref
from tests.fixtures import cursor as fx

CWD = "/Users/alice/work/proj"
OTHER = "/Users/alice/work/other"
SID = "aaaaaaaa-0000-4000-8000-000000000001"
SID2 = "bbbbbbbb-0000-4000-8000-000000000002"


class CursorCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        env = {
            "HOME": str(self.home),
            "CLAUDE_CONFIG_DIR": str(self.home / ".claude"),
            "CODEX_HOME": str(self.home / ".codex"),
            "GEMINI_CLI_HOME": str(self.home),
            "OPENCODE_DATA_DIR": str(self.home / ".local" / "share" / "opencode"),
            "CURSOR_DATA_DIR": str(fx.store_root(self.home)),
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("HCP_CONTEXT_WINDOW", "XDG_CONFIG_HOME", "APPDATA"):
            os.environ.pop(name, None)
        self.addCleanup(self.tmp.cleanup)

    def write(self, sid=SID, cwd=CWD, **kw):
        return fx.write_session(self.home, cwd, session_id=sid, **kw)

    def load(self, sid=SID, **kw):
        return cursor.load(cursor.by_id(sid), **kw)

    def kinds(self, session, kind):
        return [e for e in session.events if e.kind == kind]

    def db(self):
        return sqlite3.connect(str(fx.global_db(self.home)))

    def append(self, bubble, sid=SID, bid="zzzzzzzz-late", raw=None):
        """Add one bubble newer than everything in the chat, or a raw row value under its key."""
        con = self.db()
        (value,) = con.execute("SELECT value FROM cursorDiskKV WHERE key = ?", ("composerData:" + sid,)).fetchone()
        composer = json.loads(value)
        composer["fullConversationHeadersOnly"].append({"bubbleId": bid, "type": bubble.get("type")})
        con.execute("INSERT INTO cursorDiskKV VALUES (?, ?)", ("composerData:" + sid, json.dumps(composer)))
        con.execute("INSERT INTO cursorDiskKV VALUES (?, ?)", ("bubbleId:%s:%s" % (sid, bid),
                                                                raw if raw is not None else json.dumps(bubble)))
        con.commit()
        con.close()

    def strip_bubble_usage(self):
        con = self.db()
        for old, new in (('"inputTokens": 79700', '"inputTokens": 0'), ('"outputTokens": 300', '"outputTokens": 0')):
            con.execute("UPDATE cursorDiskKV SET value = CAST(REPLACE(CAST(value AS TEXT), ?, ?) AS BLOB) "
                        "WHERE key >= 'bubbleId:' AND key < 'bubbleId;'", (old, new))
        con.commit()
        con.close()

    def patch_composer(self, sid=SID, **fields):
        con = self.db()
        (value,) = con.execute("SELECT value FROM cursorDiskKV WHERE key = ?", ("composerData:" + sid,)).fetchone()
        composer = json.loads(value)
        composer.update(fields)
        con.execute("INSERT INTO cursorDiskKV VALUES (?, ?)", ("composerData:" + sid, json.dumps(composer)))
        con.commit()
        con.close()


class Basics(CursorCase):
    def test_root_resolution(self):
        self.assertEqual(cursor.root(), str(fx.store_root(self.home)))
        del os.environ["CURSOR_DATA_DIR"]
        h = str(self.home)
        for platform, extra, expect in (
            ("darwin", {}, h + "/Library/Application Support/Cursor"),
            ("linux", {}, h + "/.config/Cursor"),
            ("linux", {"XDG_CONFIG_HOME": "/srv/xdg"}, "/srv/xdg/Cursor"),
            ("win32", {"APPDATA": "/roaming"}, "/roaming/Cursor"),
            ("win32", {}, os.path.join(h, "AppData", "Roaming", "Cursor")),
        ):
            with self.subTest(platform=platform, extra=extra), mock.patch.dict(os.environ, extra), \
                    mock.patch.object(cursor.sys, "platform", platform):
                self.assertEqual(cursor.root(), expect)

    def test_env_is_read_at_call_time(self):
        self.write()
        self.assertEqual([r.session_id for r in cursor.discover(CWD)], [SID])
        with mock.patch.dict(os.environ, {"CURSOR_DATA_DIR": str(self.home / "elsewhere")}):
            self.assertEqual(cursor.discover(CWD), [])
            self.assertIsNone(cursor.by_id(SID))
        self.assertEqual([r.session_id for r in cursor.discover(CWD)], [SID])

    def test_argv(self):
        self.assertEqual(cursor.resume(SID), ["cursor-agent", "--resume", SID])
        self.assertEqual(cursor.launch("do it"), ["cursor-agent", "do it"])

    def test_module_contract(self):
        self.assertEqual((cursor.NAME, cursor.LABEL, cursor.ENV), ("cursor", "Cursor", ("CURSOR_DATA_DIR",)))
        self.assertNotIn("sqlite3", vars(cursor), "sqlite3 is imported where it is used, not at import")

    def test_missing_store(self):
        self.assertEqual(cursor.discover(CWD), [])
        self.assertEqual(cursor.discover(None), [])
        self.assertIsNone(cursor.by_id(SID))
        s = cursor.load(Ref("cursor", SID, "/nonexistent/state.vscdb", "", 0.0))
        self.assertEqual(s.events, [])
        self.assertIsNone(s.signals.context_tokens)

    def test_context_window_table(self):
        for model, size in (
            ("claude-4.5-sonnet", 200_000), ("claude-sonnet-4-5-20250929", 200_000), ("claude-3-5-sonnet", 200_000),
            ("claude-opus-4-5", 200_000), ("claude-sonnet-4-20250514", 200_000), ("claude-haiku-4-5", 200_000),
            ("claude-sonnet-4-6", 1_000_000), ("claude-opus-4-6", 1_000_000), ("claude-4.6-opus", 1_000_000),
            ("claude-opus-5-5", 1_000_000), ("claude-5.5-sonnet", 1_000_000), ("anthropic.Claude-Sonnet-5", 1_000_000),
            ("gpt-5-codex", 400_000), ("gemini-2.5-pro", 1_048_576),
        ):
            with self.subTest(model=model):
                self.assertEqual(cursor.known_window(model), size)
        self.assertIsNone(cursor.known_window("auto"))
        self.assertIsNone(cursor.known_window(""))
        self.assertEqual(cursor._window("auto"), cursor.DEFAULT_WINDOW)
        with mock.patch.dict(os.environ, {"HCP_CONTEXT_WINDOW": "777"}):
            self.assertEqual(cursor._window("auto"), 777)
            self.assertEqual(cursor._window("claude-opus-5-5"), 777)


class Discover(CursorCase):
    def test_by_cwd(self):
        path = self.write()
        self.write(sid=SID2, cwd=OTHER)
        refs = cursor.discover(CWD)
        self.assertEqual([r.session_id for r in refs], [SID])
        self.assertEqual((refs[0].harness, refs[0].cwd, refs[0].path), ("cursor", CWD, str(path)))
        self.assertAlmostEqual(refs[0].mtime, fx.BASE_MS / 1000.0 + 60, places=2)
        self.assertEqual({r.session_id for r in cursor.discover(None)}, {SID, SID2})
        self.assertEqual(cursor.discover("/Users/alice/nowhere"), [])

    def test_symlinked_cwd_spellings(self):
        real = Path(os.path.realpath(self.home)) / "work" / "proj"
        real.mkdir(parents=True)
        link = Path(os.path.realpath(self.home)) / "link"
        link.symlink_to(real)
        self.write(cwd=str(real))
        self.write(sid=SID2, cwd=str(link))
        for given in (str(link), str(real), str(link) + "/"):
            self.assertEqual({r.session_id for r in cursor.discover(given)}, {SID, SID2}, given)
        self.assertEqual([r.cwd for r in cursor.discover(str(real)) if r.session_id == SID], [str(real)])

    def test_two_chats_share_a_folder_newest_first_and_limit(self):
        self.write(sid="chat-old", mtime=1_700_000_000)
        self.write(sid="chat-new", mtime=1_700_000_900)
        self.write(sid="chat-mid", mtime=1_700_000_400)
        self.assertEqual([r.session_id for r in cursor.discover(CWD)], ["chat-new", "chat-mid", "chat-old"])
        self.assertEqual([r.session_id for r in cursor.discover(CWD, limit=2)], ["chat-new", "chat-mid"])

    def test_by_id(self):
        path = self.write()
        ref = cursor.by_id(SID)
        self.assertEqual((ref.session_id, ref.cwd, ref.path), (SID, CWD, str(path)))
        self.assertIsNone(cursor.by_id("nope"))
        self.assertIsNone(cursor.by_id(""))

    def test_subagent_and_archived_chats_are_skipped(self):
        self.write(sid="chat-main")
        self.write(sid="chat-child", subagent=True)
        self.write(sid="chat-gone", archived=True)
        self.assertEqual([r.session_id for r in cursor.discover(CWD)], ["chat-main"])
        self.assertEqual([r.session_id for r in cursor.discover(None)], ["chat-main"])
        self.assertIsNone(cursor.by_id("chat-child"))
        self.assertIsNone(cursor.by_id("chat-gone"))

    def test_flags_in_the_composer_row_alone_also_skip(self):
        self.write()
        for flags in ({"isDraft": True}, {"parentComposerId": "x"}, {"isBestOfNSubcomposer": True}):
            with self.subTest(flags=flags):
                self.write(**{})
                self.patch_composer(**flags)
                self.assertEqual(cursor.discover(CWD), [])
                self.assertIsNone(cursor.by_id(SID))

    def test_empty_chats_are_skipped(self):
        self.write(sid="chat-ghost")
        self.patch_composer("chat-ghost", fullConversationHeadersOnly=[])
        self.write()
        self.assertEqual([r.session_id for r in cursor.discover(CWD)], [SID])
        self.assertIsNone(cursor.by_id("chat-ghost"))

    def test_unsafe_ids_never_become_refs(self):
        self.write(sid="chat-ok", mtime=1_700_000_000)
        for sid in ("--evil", "x" * 200, "a/b", ".."):
            self.write(sid=sid, mtime=1_700_000_900)
        self.assertEqual([r.session_id for r in cursor.discover(CWD)], ["chat-ok"])
        self.assertEqual([r.session_id for r in cursor.discover(None, 1)], ["chat-ok"])
        for sid in ("--evil", "x" * 200, "a/b", "..", ""):
            self.assertIsNone(cursor.by_id(sid))

    def test_global_header_index(self):
        self.write(index="global")
        self.write(sid=SID2, cwd=OTHER, index="global")
        self.assertEqual([r.session_id for r in cursor.discover(CWD)], [SID])
        self.assertEqual(cursor.by_id(SID).cwd, CWD)
        self.assertFalse((fx.store_root(self.home) / "User" / "workspaceStorage").exists())

    def test_both_indexes_list_a_chat_once(self):
        self.write(index="both")
        self.assertEqual([r.session_id for r in cursor.discover(CWD)], [SID])

    def test_chat_without_a_folder_is_listed_only_without_a_cwd(self):
        self.write(index="global")
        con = self.db()
        con.execute("INSERT INTO ItemTable VALUES ('composer.composerHeaders', ?)", (json.dumps({"allComposers": [
            {"composerId": SID, "lastUpdatedAt": fx.BASE_MS}]}),))
        con.commit()
        con.close()
        self.assertEqual(cursor.discover(CWD), [])
        self.assertEqual([(r.session_id, r.cwd) for r in cursor.discover(None)], [(SID, "")])

    def test_remote_and_odd_workspaces_are_ignored(self):
        self.write()
        d = fx.store_root(self.home) / "User" / "workspaceStorage"
        for name, meta in (("remote", {"folder": "vscode-remote://ssh-remote%2Bbox/home/alice/proj"}),
                           ("multi", {"workspace": "file:///a/b.code-workspace"}),
                           ("list", [1]), ("num", {"folder": 5})):
            (d / name).mkdir()
            (d / name / "workspace.json").write_text(json.dumps(meta))
            sqlite3.connect(str(d / name / "state.vscdb")).close()
        (d / "broken").mkdir()
        (d / "broken" / "workspace.json").write_text("{nope")
        (d / "stray.txt").write_text("x")
        self.assertEqual([r.session_id for r in cursor.discover(CWD)], [SID])
        self.assertEqual([r.session_id for r in cursor.discover(None)], [SID])

    def test_percent_encoded_folder_uris(self):
        cwd = "/Users/alice/my work/proj #1"
        self.write(cwd=cwd)
        self.assertEqual([r.cwd for r in cursor.discover(cwd)], [cwd])

    def test_inline_conversation_layout(self):
        self.write(layout="inline")
        self.assertEqual([r.session_id for r in cursor.discover(CWD)], [SID])
        s = self.load()
        self.assertEqual(len(self.kinds(s, "user")), 3)
        self.assertEqual(s.signals.context_tokens, 80_000)

    def test_discovery_reads_no_bubbles(self):
        self.write(pad_bytes=2_000_000)
        seen = []
        real = cursor._Db.bubbles
        with mock.patch.object(cursor._Db, "bubbles", lambda *a, **k: seen.append(a) or real(*a, **k)):
            cursor.discover(CWD)
            cursor.by_id(SID)
        self.assertEqual(seen, [])

    def test_candidate_count_is_bounded(self):
        for i in range(5):
            self.write(sid="chat-%d" % i, mtime=1_700_000_000 + i)
        with mock.patch.object(cursor, "MAX_CANDIDATES", 2):
            self.assertEqual([r.session_id for r in cursor.discover(CWD)], ["chat-4", "chat-3"])


class Generations(CursorCase):
    """The three ways a chat records its turn order."""

    LAYOUTS = ("headers", "chunked", "inline")

    def test_every_layout_discovers_and_loads_the_same_chat(self):
        seen = []
        for layout in self.LAYOUTS:
            with self.subTest(layout=layout):
                self.setUp()
                self.write(layout=layout, rate_limited=True)
                self.assertEqual([r.session_id for r in cursor.discover(CWD)], [SID])
                self.assertEqual(cursor.by_id(SID).cwd, CWD)
                s = self.load()
                seen.append(([(e.kind, e.text, e.ok) for e in s.events], s.signals.context_tokens,
                             s.signals.rate_limited))
        self.assertEqual(seen[0], seen[1])
        self.assertEqual(seen[0], seen[2])
        self.assertEqual(seen[0][1], 80_000)

    def test_chunked_headers_span_several_rows_and_are_read_in_key_order(self):
        self.write(layout="chunked", pad_bytes=60 * fx.PAD_ROW)
        con = self.db()
        keys = [k for (k,) in con.execute("SELECT key FROM cursorDiskKV WHERE key >= 'composerConvHeaders:' "
                                          "AND key < 'composerConvHeaders;' ORDER BY key")]
        con.close()
        self.assertEqual(keys, ["composerConvHeaders:%s:%06d" % (SID, n) for n in range(2)])
        s = self.load(want={"user": 3, "assistant": 3, "command": 12})
        self.assertEqual([e.text[:12] for e in self.kinds(s, "user")], ["Fix the fail", "Also rename ", "Now run the "])

    def test_chunks_of_other_chats_are_not_mixed_in(self):
        self.write(layout="chunked")
        self.write(sid=SID2, layout="chunked", cwd=OTHER)
        self.assertEqual(len(self.kinds(self.load(SID), "user")), 3)
        self.assertEqual(len(self.kinds(self.load(SID2), "user")), 3)

    def test_chunked_chat_without_chunks_is_empty(self):
        self.write(layout="chunked")
        con = self.db()
        con.execute("DELETE FROM cursorDiskKV WHERE key >= 'composerConvHeaders:' AND key < 'composerConvHeaders;'")
        con.commit()
        con.close()
        self.assertEqual(cursor.discover(CWD), [])
        ref = Ref("cursor", SID, str(fx.global_db(self.home)), CWD, 0.0)
        self.assertEqual(cursor.load(ref).events, [])

    def test_hostile_chunks(self):
        self.write(layout="chunked")
        key = "composerConvHeaders:%s:" % SID
        con = self.db()
        for n, raw in ((1, b"{broken"), (2, b"5"), (3, b'[1, null, {"bubbleId": 5}, {"x": 1}, "s"]'),
                       (4, b'{"headers": [{"bubbleId": "nowhere"}]}'), (5, b"\xff\xfe"), (6, b"[" * 100_000),
                       (7, b"null")):
            con.execute("INSERT INTO cursorDiskKV VALUES (?, ?)", ("%s%06d" % (key, n), raw))
        con.execute("INSERT INTO cursorDiskKV VALUES (?, ?)", (key + "000008", b"[" + b" " * cursor.MAX_INDEX_ROW + b"]"))
        con.commit()
        con.close()
        s = self.load()
        self.assertEqual(len(self.kinds(s, "user")), 3)
        self.assertEqual(s.ref.session_id, SID)

    def long_chunked_chat(self):
        turns = [{"user": "Port the importer to async"}] + [{"assistant": "step %d" % i} for i in range(230)]
        turns.append({"user": "newest ask after a long chat"})
        fx.write_turns(self.home, CWD, SID, turns, mtime=1_767_700_000, layout="chunked")

    def test_a_long_chunked_chat_keeps_its_newest_turns_and_its_goal(self):
        self.long_chunked_chat()
        with mock.patch.object(cursor, "MAX_CHUNKS", 2):
            s = self.load(want={"user": 6, "assistant": 3})
        self.assertEqual(self.kinds(s, "user")[-1].text, "newest ask after a long chat")
        self.assertEqual([e.text for e in self.kinds(s, "assistant")], ["step 227", "step 228", "step 229"])
        self.assertEqual(s.goal, "Port the importer to async")
        self.assertTrue(s.truncated)

    def test_chunks_that_all_fit_are_not_truncated(self):
        self.long_chunked_chat()
        s = self.load(want={"user": 6, "assistant": 300})
        self.assertEqual(len(self.kinds(s, "user")), 2)
        self.assertFalse(s.truncated)
        self.assertEqual(s.goal, "Port the importer to async")

    def test_chunk_count_is_bounded(self):
        self.write(layout="chunked", pad_bytes=60 * fx.PAD_ROW)
        with mock.patch.object(cursor, "MAX_CHUNKS", 1):
            s = self.load()
        self.assertLessEqual(len(self.kinds(s, "user")), 3)
        self.assertTrue(s.events)

    def test_inline_conversation_with_odd_entries(self):
        self.write(layout="inline")
        self.patch_composer(conversation=[None, 5, "x", {"type": 1, "text": "inline ask"},
                                          {"type": 2, "text": "inline answer", "bubbleId": 7}])
        s = self.load()
        self.assertEqual([(e.kind, e.text) for e in s.events], [("user", "inline ask"), ("assistant", "inline answer")])

    def test_inline_and_header_bubbles_can_mix(self):
        self.write()
        self.patch_composer(conversationMap={"extra": {"type": 1, "text": "from the map"}})
        self.append({"type": 1}, bid="extra", raw=b"{broken")
        self.assertEqual(self.kinds(self.load(), "user")[-1].text, "from the map")


class Bubbles(CursorCase):
    def test_json_encoded_string_dict_and_corrupt_params(self):
        self.write()
        string = {"name": fx.SHELL, "status": "completed", "params": json.dumps({"command": "from string"}),
                  "result": json.dumps({"output": "", "exitCode": 0})}
        dicts = {"name": fx.SHELL, "status": "completed", "params": {"cmd": "from dict"}, "result": {"exit_code": 3,
                                                                                                     "stderr": "bad"}}
        raw_only = {"name": "run_terminal_cmd", "status": "completed", "rawArgs": json.dumps({"command": "from raw"}),
                    "params": "{corrupt"}
        corrupt = {"name": fx.SHELL, "status": "completed", "params": "{corrupt", "rawArgs": "[1]", "result": "{"}
        double = {"name": fx.SHELL, "status": "completed", "params": json.dumps(json.dumps({"command": "twice"}))}
        for i, tool in enumerate((string, dicts, raw_only, corrupt, double)):
            self.append({"type": 2, "text": "", "toolFormerData": tool}, bid="tt%d" % i)
        cmds = [(c.text, c.ok, c.detail) for c in self.kinds(self.load(), "command")][-3:]
        self.assertEqual(cmds, [("from string", True, ""), ("from dict", False, "bad"), ("from raw", True, "")])

    def test_rich_text_fills_in_an_empty_text(self):
        self.write()
        lexical = {"root": {"type": "root", "children": [
            {"type": "paragraph", "children": [{"type": "text", "text": "please"}, {"type": "text", "text": "retry"}]},
            {"type": "paragraph", "children": [{"type": "mention", "text": "@file"}]}]}}
        self.append({"type": 1, "text": "", "richText": json.dumps(lexical)}, bid="r1")
        self.append({"type": 1, "text": "  ", "richText": "{not json"}, bid="r2")
        self.append({"type": 1, "text": "", "richText": json.dumps({"root": {"children": [{"children": 5}]}})}, bid="r3")
        users = [e.text for e in self.kinds(self.load(), "user")]
        self.assertEqual(users[-1], "please retry @file")
        self.assertEqual(len(users), 4)

    def test_thinking_bubbles_are_not_visible_text(self):
        self.write()
        self.append({"type": 2, "text": "I should think about the tests", "isThought": True}, bid="t1")
        texts = [e.text for e in self.kinds(self.load(), "assistant")]
        self.assertNotIn("I should think about the tests", texts)
        self.assertEqual(texts[-1], "All tests pass now.")

    def test_error_details_with_numeric_codes(self):
        for err, limited in (({"message": "slow down", "statusCode": 429}, True),
                             ({"message": "boom", "code": 500}, False),
                             ({"code": "rate_limited"}, True), ({"statusCode": True}, False)):
            with self.subTest(err=err):
                self.setUp()
                self.write()
                self.append({"type": 2, "text": "", "errorDetails": err})
                s = self.load()
                self.assertEqual(s.signals.rate_limited, limited)
                self.assertTrue(self.kinds(s, "error"))

    def test_error_field_as_string_or_dict(self):
        self.write()
        self.append({"type": 2, "error": "usage quota reached"}, bid="e1")
        s = self.load()
        self.assertTrue(s.signals.rate_limited)
        self.assertEqual(s.signals.rate_limit_note, "usage quota reached")


class UnindexedChats(CursorCase):
    def test_global_range_scan_finds_chats_no_workspace_lists(self):
        self.write(index="global")
        con = self.db()
        con.execute("DELETE FROM ItemTable")
        con.commit()
        con.close()
        self.assertEqual([(r.session_id, r.cwd) for r in cursor.discover(None)], [(SID, "")])
        self.assertEqual(cursor.discover(CWD), [])
        self.assertEqual(cursor.by_id(SID).cwd, "")

    def test_scan_is_capped_and_skips_known_chats(self):
        for i in range(4):
            self.write(sid="loose-%d" % i, index="global", mtime=1_700_000_000 + i)
        con = self.db()
        con.execute("DELETE FROM ItemTable")
        con.commit()
        con.close()
        self.write(sid="known", mtime=1_700_000_100)
        with mock.patch.object(cursor, "MAX_SCAN", 2):
            ids = [r.session_id for r in cursor.discover(None)]
        self.assertEqual(ids, ["known", "loose-0"])
        self.assertEqual(len(cursor.discover(None)), 5)

    def test_scan_is_not_used_for_a_cwd_or_when_the_limit_is_met(self):
        self.write(sid="known")
        self.write(sid="loose", index="global", cwd=OTHER)
        con = self.db()
        con.execute("DELETE FROM ItemTable WHERE key = 'composer.composerHeaders'")
        con.commit()
        con.close()
        calls = []
        real = cursor._Db.key_range
        with mock.patch.object(cursor._Db, "key_range", lambda self, *a: calls.append(a[0]) or real(self, *a)):
            cursor.discover(CWD)
            cursor.discover(None, 1)
        self.assertEqual(calls, [])


class Load(CursorCase):
    def test_events(self):
        self.write()
        s = self.load()
        self.assertFalse(s.truncated)
        self.assertEqual([e.text[:20] for e in self.kinds(s, "user")], [
            "Fix the failing logi", "Also rename the help", "Now run the tests ag"])
        self.assertTrue(all("user_info" not in e.text for e in s.events))
        self.assertEqual([e.text for e in self.kinds(s, "assistant")], [
            "I'll run the tests first.", "Renamed the helper and checked the tree.", "All tests pass now."])
        self.assertEqual([e.text for e in self.kinds(s, "edit")], [
            "/Users/alice/secret-project/x.py", "/Users/alice/work/proj/src/auth.py"])
        self.assertEqual([(c.text, c.ok) for c in self.kinds(s, "command")], [
            ("pytest -q", False), ("npm run build", False), ("git status --short", True)])
        self.assertEqual(s.model, fx.MODEL)
        self.assertEqual(s.last_active, "2026-01-05T08:00:11Z")

    def test_events_are_chronological(self):
        self.write()
        kinds = [e.kind for e in self.load().events]
        self.assertEqual(kinds, ["user", "assistant", "command", "command", "user", "assistant", "edit", "edit",
                                 "command", "user", "assistant"])

    def test_command_failure_details(self):
        self.write()
        cmds = self.kinds(self.load(), "command")
        self.assertTrue(cmds[0].detail.startswith("FAILED tests/test_login.py::test_token"))
        self.assertEqual(cmds[1].detail, "spawn npm ENOENT")
        self.assertEqual(cmds[2].detail, "")

    def test_signals(self):
        self.write(context_pct=40.0)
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

    def test_bubble_usage_beats_the_composer_row(self):
        self.write()
        self.patch_composer(tokenCount={"inputTokens": 1, "outputTokens": 1})
        self.assertEqual(self.load().signals.context_tokens, 80_000)

    def test_composer_token_count_is_the_fallback(self):
        self.write()
        self.strip_bubble_usage()
        for count, expect in (({"inputTokens": 40_000, "outputTokens": 500}, 40_500), (41_000, 41_000)):
            self.patch_composer(tokenCount=count)
            sig = self.load().signals
            self.assertEqual((sig.context_tokens, sig.context_window), (expect, 200_000))
            self.assertEqual(self.load(want={}).signals.context_tokens, expect)

    def test_usage_percent_needs_a_known_window(self):
        self.write()
        self.strip_bubble_usage()
        self.patch_composer(contextUsagePercent=25.0)
        sig = self.load().signals
        self.assertEqual((sig.context_tokens, sig.context_window, sig.context_pct), (50_000, 200_000, 25.0))
        self.patch_composer(contextUsagePercent=25.0, modelConfig={"modelName": "claude-opus-5-5"})
        self.assertEqual(self.load().signals.context_tokens, 250_000)
        self.patch_composer(contextUsagePercent=25.0, modelConfig={"modelName": "auto"})
        con = self.db()
        con.execute("UPDATE cursorDiskKV SET value = CAST(REPLACE(CAST(value AS TEXT), 'claude-4.5-sonnet', 'auto') "
                    "AS BLOB) WHERE key >= 'bubbleId:' AND key < 'bubbleId;'")
        con.commit()
        con.close()
        self.assertIsNone(self.load().signals.context_tokens)
        self.patch_composer(contextUsagePercent=250.0)
        self.assertIsNone(self.load().signals.context_tokens)

    def test_large_claude_models_get_a_large_window(self):
        self.write()
        con = self.db()
        con.execute("UPDATE cursorDiskKV SET value = CAST(REPLACE(CAST(value AS TEXT), 'claude-4.5-sonnet', "
                    "'claude-opus-4-6') AS BLOB) WHERE key >= 'bubbleId:' AND key < 'bubbleId;'")
        con.commit()
        con.close()
        sig = self.load().signals
        self.assertEqual((sig.context_window, sig.context_pct), (1_000_000, 8.0))

    def test_no_usage_anywhere_is_unknown(self):
        self.write()
        self.strip_bubble_usage()
        sig = self.load().signals
        self.assertIsNone(sig.context_tokens)
        self.assertIsNone(sig.context_window)
        self.assertEqual(sig.level(), "unknown")

    def test_want_empty_stops_early(self):
        self.write(rate_limited=True)
        s = self.load(want={})
        self.assertEqual(s.events, [])
        self.assertEqual(s.signals.context_tokens, 80_000)
        self.assertTrue(s.signals.rate_limited)

    def test_want_empty_skips_pad_it_does_not_need(self):
        self.write(pad_bytes=8_000_000)
        s = self.load(want={})
        self.assertEqual(s.signals.context_tokens, 80_000)
        self.assertLess(s.bytes_scanned, 100_000)

    def test_custom_want(self):
        self.write()
        s = self.load(want={"edit": 1, "error": 0})
        self.assertEqual([(e.kind, e.text[-12:]) for e in s.events], [("edit", "/src/auth.py")])

    def test_rate_limit_active_then_cleared(self):
        self.write(rate_limited=True)
        s = self.load()
        self.assertTrue(s.signals.rate_limited)
        self.assertEqual(s.signals.rate_limit_note, fx.RATE_LIMIT_MESSAGE)
        self.assertEqual(s.signals.level(), "rate_limited")
        self.assertEqual(self.kinds(s, "error")[0].text, fx.RATE_LIMIT_MESSAGE)
        self.assertEqual(s.signals.context_tokens, 80_000)
        self.append(fx.assistant("back again", tokens=10))
        s = self.load()
        self.assertFalse(s.signals.rate_limited)
        self.assertEqual(s.signals.context_tokens, 10)
        self.assertEqual(self.kinds(s, "error")[0].text, fx.RATE_LIMIT_MESSAGE)

    def test_a_tool_call_after_the_limit_also_clears_it(self):
        self.write(rate_limited=True)
        self.append(fx.command("late", "ls", "a b"))
        self.assertFalse(self.load().signals.rate_limited)

    def test_rate_limit_message_patterns(self):
        shapes = (
            ({"error": "ERROR_RATE_LIMITED"}, True),
            ({"details": {"title": "Slow down", "detail": "You exceeded your current quota"}}, True),
            ({"error": "ERROR_OPENAI", "details": {"detail": "429 too many requests"}}, True),
            ("rate limit hit", True),
            ({"details": {"detail": "internal server error"}}, False),
            ({"error": "ERROR_BAD_API_KEY", "details": {"detail": "bad key"}}, False),
        )
        for err, limited in shapes:
            with self.subTest(err=err):
                self.setUp()
                self.write()
                self.append({"type": 2, "text": "", "errorDetails": err})
                self.assertEqual(self.load().signals.rate_limited, limited)

    def test_words_about_limits_in_a_normal_reply_do_not_flag(self):
        self.write()
        self.append(fx.assistant("The API returns 429 when you hit the rate limit; add a quota check."))
        self.assertFalse(self.load().signals.rate_limited)

    def test_a_failed_tool_that_mentions_a_limit_is_an_error_not_a_rate_limit(self):
        self.write()
        self.append(fx.command("late", "curl api", "HTTP 429 rate limit exceeded", code=22))
        s = self.load()
        self.assertFalse(s.signals.rate_limited)
        self.assertEqual(self.kinds(s, "command")[-1].ok, False)

    def test_errors_are_events(self):
        self.write()
        self.append(fx.failure("overloaded"))
        self.assertEqual([e.text for e in self.kinds(self.load(), "error")], ["overloaded"])

    def test_failed_non_shell_tool_is_an_error_event(self):
        self.write()
        self.append(fx._tool("read_file_v2", "late", "error", {"targetFile": "/x"}, "", "ENOENT: no such file\nat x"))
        self.assertEqual([e.text for e in self.kinds(self.load(), "error")], ["read_file_v2: ENOENT: no such file"])

    def test_tool_outcomes(self):
        self.write()
        self.append(fx._tool(fx.SHELL, "r1", "loading", {"command": "sleep 5"}))
        self.append(fx._tool(fx.SHELL, "r2", "completed", {"command": "true"}, {"output": "", "exitCode": 0}), bid="zz2")
        self.append(fx._tool(fx.SHELL, "r3", "completed", {"command": "false"}, {"output": "boom\nmore", "exit_code": 1}),
                    bid="zz3")
        self.append(fx._tool(fx.SHELL, "r4", "cancelled", {"command": "rm -rf x"}), bid="zz4")
        self.append(fx._tool(fx.SHELL, "r5", "pending", {"cmd": "later"}), bid="zz5")
        self.append(fx._tool("run_terminal_cmd", "r6", "rejected", {"command": "no"}), bid="zz6")
        self.append(fx._tool("run_terminal_cmd_v2", "r7", "aborted", {"command": "stop"}), bid="zz7")
        last = self.kinds(self.load(), "command")[-7:]
        self.assertEqual([(c.text, c.ok) for c in last], [("sleep 5", None), ("true", True), ("false", False),
                                                          ("rm -rf x", False), ("later", None), ("no", False),
                                                          ("stop", False)])
        self.assertEqual(last[2].detail, "boom")

    def test_a_boolean_exit_code_is_unknown_not_0_or_1(self):
        self.write()
        for n, value in enumerate((True, False)):
            self.append(fx._tool(fx.SHELL, "b%d" % n, "running", {"command": "job%d" % n}, {"exitCodeV2": value}),
                        bid="zzb%d" % n)
        self.append(fx._tool(fx.SHELL, "b2", "running", {"command": "job2"}, {"exitCodeV2": True, "exit_code": 3}),
                    bid="zzb2")
        last = self.kinds(self.load(), "command")[-3:]
        self.assertEqual([(c.text, c.ok) for c in last], [("job0", None), ("job1", None), ("job2", False)])

    def test_failed_command_detail_is_the_error_line_not_the_first_line(self):
        self.write()
        out = "> app@1.0 build\n> tsc -p .\nsrc/a.ts(3,1): error TS2304: Cannot find name 'x'.\n"
        self.append(fx._tool(fx.SHELL, "d1", "completed", {"command": "npm run build"}, {"output": out, "exitCodeV2": 2}))
        self.assertEqual(self.kinds(self.load(), "command")[-1].detail, "src/a.ts(3,1): error TS2304: Cannot find name 'x'.")

    def test_error_detail_is_built_only_for_events_the_slice_keeps(self):
        self.write()
        for n in range(4):
            self.append(fx._tool(fx.SHELL, "w%d" % n, "error", {"command": "make %d" % n}, "", "boom %d" % n), bid="zzw%d" % n)
        with mock.patch.object(cursor, "error_line", wraps=cursor.error_line) as spy:
            s = self.load(want={"command": 2})
        self.assertEqual([c.detail for c in self.kinds(s, "command")], ["boom 2", "boom 3"])
        self.assertEqual(spy.call_count, 2)

    def test_edit_tools_and_paths(self):
        self.write()
        patch = "*** Begin Patch\n*** Update File: src/a.py\n@@\n-x\n+y\n*** Add File: src/b.py\n+z\n*** End Patch"
        self.append(fx._tool("apply_patch", "e1", "completed", {"patch": patch}), bid="e1")
        self.append(fx._tool("write", "e2", "completed", {"file_path": "/w/c.py", "contents": "x"}), bid="e2")
        self.append(fx._tool("edit_file", "e3", "error", {"targetFile": "/w/never.py"}, "", "failed"), bid="e3")
        self.append(fx._tool("edit_file_v2", "e4", "cancelled", {"relativeWorkspacePath": "/w/rejected.py"}), bid="e4")
        self.append(fx._tool("read_file_v2", "e5", "completed", {"targetFile": "/w/read.py"}), bid="e5")
        self.append(fx._tool("reapply", "e6", "completed", {"target_file": "/w/d.py"}), bid="e6")
        self.append(fx._tool("multi_edit", "e7", "completed", {"relative_workspace_path": "/w/e.py"}), bid="e7")
        edits = [e.text for e in self.kinds(self.load(want={"edit": 8}), "edit")]
        self.assertEqual(edits[-5:], ["src/a.py", "src/b.py", "/w/c.py", "/w/d.py", "/w/e.py"])
        self.assertNotIn("/w/never.py", edits)
        self.assertNotIn("/w/rejected.py", edits)
        self.assertNotIn("/w/read.py", edits)

    def test_iso_and_epoch_timestamps(self):
        self.write()
        self.append({"type": 2, "text": "epoch", "createdAt": 1_800_000_000_000})
        self.assertEqual(self.load().last_active, "2027-01-15T08:00:00Z")
        self.append({"type": 2, "text": "iso", "createdAt": "2027-02-01T10:00:00.123456789Z"}, bid="zz2")
        self.assertEqual(self.load().last_active, "2027-02-01T10:00:00Z")
        self.append({"type": 2, "text": "junk", "createdAt": "yesterday"}, bid="zz3")
        self.assertEqual(self.load().last_active, "2027-02-01T10:00:00Z")

    def test_bubble_limit_bounds_the_read(self):
        self.write()
        with mock.patch.object(cursor, "MAX_BUBBLES", 2):
            s = self.load()
        self.assertTrue(s.truncated)
        self.assertEqual([e.text[:12] for e in self.kinds(s, "user")], ["Now run the "])
        self.assertEqual(self.kinds(s, "command"), [])
        self.assertEqual(s.signals.context_tokens, 80_000)

    def test_scan_stops_once_the_conversation_window_is_full(self):
        self.write()
        con = self.db()
        for i in range(300):
            bid = "old%04d" % i
            con.execute("INSERT INTO cursorDiskKV VALUES (?, ?)", ("bubbleId:%s:%s" % (SID, bid), json.dumps(
                {"type": 1, "text": "old ask %d" % i})))
        (value,) = con.execute("SELECT value FROM cursorDiskKV WHERE key = ?", ("composerData:" + SID,)).fetchone()
        composer = json.loads(value)
        composer["fullConversationHeadersOnly"] = [{"bubbleId": "old%04d" % i, "type": 1} for i in range(300)] + \
            composer["fullConversationHeadersOnly"]
        con.execute("INSERT INTO cursorDiskKV VALUES (?, ?)", ("composerData:" + SID, json.dumps(composer)))
        con.commit()
        con.close()
        s = self.load(want={"user": 3, "assistant": 3})
        self.assertFalse(s.truncated)
        self.assertLess(s.bytes_scanned, 60_000)
        self.assertEqual(len(self.kinds(s, "user")), 3)

    def test_goal_is_the_first_human_ask_in_every_layout(self):
        for layout in ("headers", "chunked", "inline"):
            with self.subTest(layout=layout):
                self.write(layout=layout)
                self.assertTrue(self.load().goal.startswith("Fix the failing login tests."), layout)

    def test_goal_is_not_the_newest_ask_and_skips_injected_blocks(self):
        turns = [{"user": "<user_info>OS: darwin</user_info>"}, {"user": "Port the importer to async"}]
        for i in range(30):
            turns += [{"assistant": "step %d" % i}, {"user": "keep going %d" % i}]
        fx.write_turns(self.home, CWD, SID, turns, mtime=1_767_700_000)
        s = self.load(want={"user": 1, "assistant": 1})
        self.assertEqual([e.text for e in self.kinds(s, "user")], ["keep going 29"])
        self.assertEqual(s.goal, "Port the importer to async")

    def test_model_falls_back_to_the_composer_when_no_bubble_names_one(self):
        fx.write_turns(self.home, CWD, SID, [{"user": "just a question"}], mtime=1_767_700_000)
        self.assertEqual(self.load().model, fx.MODEL)

    def test_assistant_events_carry_the_whole_text(self):
        long = "Checked the importer. " + "It reads rows one at a time. " * 30 + "The last step is verifying the output."
        fx.write_turns(self.home, CWD, SID, [{"user": "go"}, {"assistant": long}], mtime=1_767_700_000)
        ev = self.kinds(self.load(), "assistant")[-1]
        self.assertEqual(ev.text, long)

    def test_inline_chats_and_empty_key_lists_query_no_bubble_rows(self):
        self.write(layout="inline")
        with mock.patch.object(cursor._Db, "kv", autospec=True, side_effect=cursor._Db.kv) as kv:
            s = self.load()
        self.assertEqual(len(self.kinds(s, "user")), 3)
        self.assertEqual([c for c in kv.call_args_list if c.args[1] and c.args[1][0].startswith("bubbleId:")], [])
        with closing(cursor._Db(str(fx.global_db(self.home)))) as db:
            statements = []
            db.conn.set_trace_callback(statements.append)
            self.assertEqual(db.bubbles(SID, []), {})
        self.assertEqual(statements, [])

    def test_goal_needs_the_user_kind(self):
        self.write()
        for want in ({}, {"assistant": 3, "command": 12}):
            with self.subTest(want=want):
                self.assertEqual(self.load(want=want).goal, "")
        self.assertNotEqual(self.load(want={"user": 1}).goal, "")

    def test_goal_read_is_small_keyed_and_bounded(self):
        turns = [{"user": "Port the importer to async"}, {"pad": 6 * fx.PAD_ROW}, {"user": "later"}]
        fx.write_turns(self.home, CWD, SID, turns, mtime=1_767_700_000)
        ref = cursor.by_id(SID)
        with mock.patch.object(cursor._Db, "bubbles", autospec=True, side_effect=cursor._Db.bubbles) as bubbles:
            s = cursor.load(ref, want={"user": 1})
        self.assertEqual(s.goal, "Port the importer to async")
        asked = [len(c.args[2]) for c in bubbles.call_args_list]
        self.assertEqual(asked[-1], 1)      # one row when the first bubble is the ask

    def test_goal_reads_grow_but_stop_at_head_bubbles(self):
        turns = [{"assistant": "a%d" % i} for i in range(cursor.HEAD_BUBBLES - 1)] + [{"user": "last in reach"}] + \
               [{"user": "too deep"}]
        fx.write_turns(self.home, CWD, SID, turns, mtime=1_767_700_000)
        ref = cursor.by_id(SID)
        asked = []
        real = cursor._Db.bubbles

        def spy(db, sid, ids):
            asked.append(len(ids))
            return real(db, sid, ids)

        with mock.patch.object(cursor._Db, "bubbles", spy):
            self.assertEqual(cursor.load(ref, want={"user": 1}).goal, "last in reach")
        self.assertEqual(asked[-4:], [1, 2, 4, 3])      # the goal's own reads: 1 + 2 + 4 + 3 == HEAD_BUBBLES

    def test_goal_search_stops_after_the_oldest_bubbles(self):
        turns = [{"assistant": "a%d" % i} for i in range(4)] + [{"user": "too deep"}]
        fx.write_turns(self.home, CWD, SID, turns, mtime=1_767_700_000)
        with mock.patch.object(cursor, "HEAD_BUBBLES", 3):
            self.assertEqual(self.load(want={"user": 1}).goal, "")
        self.assertEqual(self.load(want={"user": 1}).goal, "too deep")

    def test_goal_with_missing_or_hostile_bubbles(self):
        self.write()
        con = self.db()
        (value,) = con.execute("SELECT value FROM cursorDiskKV WHERE key = ?", ("composerData:" + SID,)).fetchone()
        composer = json.loads(value)
        composer["fullConversationHeadersOnly"] = [{"bubbleId": "gone", "type": 1}, {"bubbleId": "bad", "type": 1}] + \
            composer["fullConversationHeadersOnly"]
        con.execute("INSERT INTO cursorDiskKV VALUES (?, ?)", ("composerData:" + SID, json.dumps(composer)))
        con.execute("INSERT INTO cursorDiskKV VALUES (?, ?)", ("bubbleId:%s:bad" % SID, json.dumps({"type": 1, "text": 7})))
        con.commit()
        con.close()
        self.assertTrue(self.load(want={"user": 1}).goal.startswith("Fix the failing login tests."))

    def test_byte_budget_truncates(self):
        self.write(pad_bytes=12_000_000)
        s = self.load(budget=600_000, want={"user": 3, "assistant": 3, "command": 12})
        self.assertTrue(s.truncated)
        self.assertLess(s.bytes_scanned, 600_000 + (cursor.BATCH + 1) * fx.PAD_ROW)
        self.assertEqual(len(self.kinds(s, "user")), 2)

    def test_the_byte_budget_drops_the_oldest_bubbles_and_never_the_newest(self):
        turns = [{"user": "first ask"}, {"assistant": "ok"}] + [{"pad": fx.PAD_ROW}] * 6 + [{"user": "the newest ask"}]
        fx.write_turns(self.home, CWD, SID, turns, mtime=1_767_700_000)
        for budget in (1, fx.PAD_ROW // 2, 3 * fx.PAD_ROW):
            with self.subTest(budget=budget), mock.patch.object(cursor.tail, "DEFAULT_BUDGET", budget):
                s = cursor.load(cursor.by_id(SID), budget)
                self.assertEqual([e.text for e in self.kinds(s, "user")], ["the newest ask"])
                self.assertTrue(s.truncated)
                self.assertEqual(s.goal, "first ask")

    def test_discovery_lists_every_chat_whatever_their_rows_weigh(self):
        sids = ["%s-%d" % (SID, i) for i in range(6)]
        for i, sid in enumerate(sids):
            fx.write_turns(self.home, CWD, sid, [{"user": "ask"}], mtime=1_767_700_000 + i)
        with mock.patch.object(cursor.tail, "DEFAULT_BUDGET", 10):
            self.assertEqual([r.session_id for r in cursor.discover(CWD)], sids[::-1])

    def test_a_bubble_too_large_to_read_marks_the_session(self):
        fx.write_turns(self.home, CWD, SID, [{"user": "old ask"}, {"user": "x" * 5000}, {"assistant": "ok"}], mtime=1_767_700_000)
        self.assertFalse(self.load().truncated)
        with mock.patch.object(cursor, "MAX_ROW", 4000):
            s = self.load()
        self.assertEqual([e.text for e in self.kinds(s, "user")], ["old ask"])
        self.assertTrue(s.truncated)

    def test_padding_under_the_budget_still_loads(self):
        self.write(pad_bytes=2_000_000)
        s = self.load()
        self.assertEqual(len(self.kinds(s, "user")), 3)
        self.assertFalse(s.truncated)
        self.assertGreater(s.bytes_scanned, 1_500_000)

    def test_missing_bubble_rows_are_skipped(self):
        self.write()
        con = self.db()
        con.execute("DELETE FROM cursorDiskKV WHERE key LIKE ?", ("bubbleId:%s:%08d%%" % (SID, 2),))
        con.commit()
        con.close()
        self.assertEqual(len(self.kinds(self.load(), "user")), 3)

    def test_session_row_without_bubbles(self):
        self.write()
        con = self.db()
        con.execute("DELETE FROM cursorDiskKV WHERE key LIKE 'bubbleId:%'")
        con.commit()
        con.close()
        s = self.load()
        self.assertEqual(s.events, [])
        self.assertIsNone(s.signals.context_tokens)
        self.assertEqual(s.last_active, "2026-01-05T08:01:00Z")

    def test_text_and_blob_values_both_decode(self):
        self.write()
        con = self.db()
        con.execute("UPDATE cursorDiskKV SET value = CAST(value AS TEXT) WHERE key LIKE 'bubbleId:%'")
        con.commit()
        con.close()
        self.assertEqual(len(self.kinds(self.load(), "user")), 3)

    def test_write_turns_round_trip(self):
        turns = [{"user": "build it"}, {"assistant": "on it"}, {"cmd": "make", "ok": False, "output": "E: boom\nx"},
                 {"edit": "src/x.py"}, {"pad": 1_200_000}, {"cmd": "make", "ok": True, "output": "done"},
                 {"error": "model overloaded"}, {"user": "again"}, {"assistant": "done"}]
        fx.write_turns(self.home, CWD, SID, turns, time.time(), context_pct=30)
        s = self.load()
        self.assertEqual([(e.kind, e.text, e.ok, e.detail) for e in s.events], [
            ("user", "build it", None, ""), ("assistant", "on it", None, ""), ("command", "make", False, "E: boom"),
            ("edit", "src/x.py", None, ""), ("command", "make", True, ""), ("error", "model overloaded", None, ""),
            ("user", "again", None, ""), ("assistant", "done", None, "")])
        self.assertEqual((s.signals.context_tokens, s.signals.context_window), (60_000, 200_000))
        self.assertGreater(s.bytes_scanned, 1_000_000)


class Hostile(CursorCase):
    def test_corrupt_json_values_are_ignored(self):
        self.write()
        for bid, raw in (("x1", b"{not json"), ("x2", b"[1,2]"), ("x3", b"\xff\xfe\x00"), ("x4", b"5"),
                         ("x5", b"[" * 100_000), ("x6", b""), ("x7", b'{"type":1,"text":"caf\xe9 \xff done"}')):
            self.append({"type": 1}, raw=raw, bid=bid)
        s = self.load()
        self.assertEqual(s.signals.context_tokens, 80_000)
        self.assertIn("done", self.kinds(s, "user")[-1].text)
        self.assertEqual(len(self.kinds(s, "user")), 4)

    def test_corrupt_composer_row_means_no_chat(self):
        self.write()
        con = self.db()
        con.execute("INSERT INTO cursorDiskKV VALUES (?, ?)", ("composerData:" + SID, b"{broken"))
        con.commit()
        con.close()
        self.assertEqual(cursor.discover(CWD), [])
        self.assertIsNone(cursor.by_id(SID))
        ref = Ref("cursor", SID, str(fx.global_db(self.home)), CWD, 0.0)
        self.assertEqual(cursor.load(ref).events, [])

    def test_wrong_shapes_everywhere(self):
        self.write()
        t = "bubbleId:%s:" % SID
        con = self.db()
        odd = {
            "w1": {"type": 2, "toolFormerData": "x", "tokenCount": [1], "modelInfo": 5, "errorDetails": 7},
            "w2": {"type": 2, "toolFormerData": {"name": [1], "status": 5, "params": 3, "result": [1]}},
            "w3": {"type": 2, "toolFormerData": {"name": fx.SHELL, "rawArgs": "[1]", "params": {"command": 7}}},
            "w4": {"type": 1, "text": 5},
            "w5": {"type": "user", "text": "hi", "createdAt": [1]},
            "w6": {"type": 2, "tokenCount": {"inputTokens": "many", "outputTokens": True}, "error": {"x": [1]}},
            "w7": {"type": 2, "text": "t", "toolFormerData": {"name": "edit_file", "params": {"file_path": 5}}},
        }
        for bid, body in odd.items():
            con.execute("INSERT INTO cursorDiskKV VALUES (?, ?)", (t + bid, json.dumps(body)))
        con.commit()
        con.close()
        self.patch_composer(fullConversationHeadersOnly=[{"bubbleId": b} for b in odd] + [
            {"bubbleId": 5}, "x", None, {"type": 1}], contextTokensUsed="lots", modelConfig=[1],
            lastUpdatedAt="soon", createdAt=None)
        s = self.load()
        self.assertEqual(s.ref.session_id, SID)
        self.assertIsInstance(s.events, list)
        for want in (None, {}, {"user": 1}):
            self.assertEqual(cursor.load(s.ref, want=want).ref, s.ref)

    def test_missing_tables(self):
        self.write()
        con = self.db()
        con.execute("DROP TABLE cursorDiskKV")
        con.commit()
        con.close()
        ref = Ref("cursor", SID, str(fx.global_db(self.home)), CWD, 0.0)
        self.assertEqual(cursor.discover(CWD), [])
        self.assertEqual(cursor.discover(None), [])
        self.assertIsNone(cursor.by_id(SID))
        self.assertEqual(cursor.load(ref).events, [])

    def test_missing_item_table_only_loses_the_index(self):
        self.write(index="both")
        con = self.db()
        con.execute("DROP TABLE ItemTable")
        con.commit()
        con.close()
        self.assertEqual([r.session_id for r in cursor.discover(CWD)], [SID])
        self.assertEqual(len(self.kinds(self.load(), "user")), 3)

    def test_workspace_db_without_the_table_is_skipped(self):
        self.write()
        self.write(sid=SID2, cwd=OTHER)
        ws = fx.workspace_dir(self.home, CWD) / "state.vscdb"
        ws.write_bytes(b"not sqlite" * 50)
        self.assertEqual(cursor.discover(CWD), [])
        self.assertEqual([r.session_id for r in cursor.discover(OTHER)], [SID2])

    def test_non_sqlite_state_file(self):
        path = fx.global_db(self.home)
        path.parent.mkdir(parents=True)
        path.write_bytes(b"this is not a sqlite database" * 100)
        self.assertEqual(cursor.discover(CWD), [])
        self.assertEqual(cursor.discover(None), [])
        self.assertIsNone(cursor.by_id(SID))
        s = cursor.load(Ref("cursor", SID, str(path), CWD, 0.0))
        self.assertEqual(s.events, [])
        path.write_bytes(b"")
        self.assertEqual(cursor.discover(None), [])
        self.assertEqual(cursor.load(Ref("cursor", SID, str(path), CWD, 0.0)).events, [])

    def test_a_db_locked_by_another_writer_times_out_without_hanging(self):
        path = self.write()
        ref = cursor.by_id(SID)
        writer = sqlite3.connect(str(path), isolation_level=None)
        writer.execute("BEGIN EXCLUSIVE")
        self.addCleanup(writer.close)
        with mock.patch.object(cursor, "TIMEOUT", 0.1):
            t0 = time.monotonic()
            self.assertEqual(cursor.discover(CWD), [])
            self.assertIsNone(cursor.by_id(SID))
            s = cursor.load(ref)
            self.assertEqual(s.events, [])
            self.assertLess(time.monotonic() - t0, 10)
        writer.execute("ROLLBACK")
        self.assertEqual(len(self.kinds(self.load(), "user")), 3)

    def test_oversized_bubble_rows_are_skipped(self):
        self.write()
        big = json.dumps({"type": 1, "text": "x" * (cursor.MAX_ROW + 10)})
        self.append({"type": 1}, raw=big, bid="huge")
        s = self.load()
        self.assertEqual(len(self.kinds(s, "user")), 3)
        self.assertLess(s.bytes_scanned, 100_000)
        self.assertEqual(s.signals.context_tokens, 80_000)

    def test_row_just_under_the_cap_is_read(self):
        self.write()
        text = "y" * (cursor.MAX_ROW - 200)
        self.append({"type": 1, "text": text}, bid="big")
        self.assertEqual(len(self.kinds(self.load(want={"user": 1}), "user")), 1)

    def test_oversized_composer_row_means_no_chat(self):
        self.write()
        with mock.patch.object(cursor, "MAX_INDEX_ROW", 100):
            self.assertEqual(cursor.discover(CWD), [])
            self.assertIsNone(cursor.by_id(SID))
        self.assertEqual([r.session_id for r in cursor.discover(CWD)], [SID])

    def test_oversized_index_rows_are_skipped(self):
        self.write(index="both")
        with mock.patch.object(cursor, "MAX_INDEX_ROW", 100):
            self.assertEqual(cursor.discover(CWD), [])

    def test_huge_workspace_json_is_ignored(self):
        self.write()
        (fx.workspace_dir(self.home, CWD) / "workspace.json").write_text(
            json.dumps({"folder": "file://" + CWD, "pad": "x" * (cursor.MAX_META + 1)}))
        self.assertEqual(cursor.discover(CWD), [])

    def test_workspace_scan_is_bounded(self):
        self.write()
        with mock.patch.object(cursor, "MAX_WORKSPACES", 0):
            self.assertEqual(cursor.discover(CWD), [])

    def test_bounded_queries(self):
        """Every statement carries a LIMIT or a unique key lookup; none scans the table."""
        self.write(index="both")
        statements = []
        real = sqlite3.connect

        def spy(*a, **k):
            con = real(*a, **k)
            con.set_trace_callback(statements.append)
            return con

        with mock.patch("sqlite3.connect", spy):
            cursor.discover(CWD)
            cursor.by_id(SID)
            self.load()
        data = [s for s in statements if "FROM" in s]
        self.assertTrue(data)
        self.assertFalse([s for s in statements if "LIKE" in s.upper()])
        self.assertTrue(all("LIMIT" in s for s in data), [s for s in data if "LIMIT" not in s])


class ReadOnly(CursorCase):
    def test_every_connection_is_opened_read_only(self):
        self.write(index="both")
        calls = []
        real = sqlite3.connect

        def spy(*a, **k):
            calls.append((a, k))
            return real(*a, **k)

        with mock.patch("sqlite3.connect", spy):
            cursor.discover(CWD)
            cursor.discover(None)
            cursor.by_id(SID)
            self.load()
        self.assertTrue(calls)
        for a, k in calls:
            self.assertTrue(a[0].startswith("file:") and a[0].endswith("?mode=ro"), a[0])
            self.assertTrue(k.get("uri"))

    def test_nothing_is_written_to_any_store_file(self):
        self.write(index="both")
        root = fx.store_root(self.home)

        def snapshot():
            return {str(p): (p.stat().st_mtime_ns, p.read_bytes()) for p in sorted(root.rglob("*")) if p.is_file()}

        before = snapshot()
        listing = sorted(str(p) for p in root.rglob("*"))
        self.load()
        self.load(want={})
        cursor.discover(CWD)
        cursor.discover(None)
        cursor.by_id(SID)
        self.assertEqual(snapshot(), before)
        self.assertEqual(sorted(str(p) for p in root.rglob("*")), listing)

    def test_a_store_in_a_read_only_directory_still_loads(self):
        self.write()
        root = fx.store_root(self.home)
        dirs = [p for p in [root] + list(root.rglob("*")) if p.is_dir()]
        try:
            for d in dirs:
                os.chmod(d, 0o555)
            self.assertEqual([r.session_id for r in cursor.discover(CWD)], [SID])
            self.assertEqual(len(self.kinds(self.load(), "user")), 3)
        finally:
            for d in dirs:
                os.chmod(d, 0o755)


if __name__ == "__main__":
    unittest.main()
