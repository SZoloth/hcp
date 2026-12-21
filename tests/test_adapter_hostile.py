"""No adapter raises on a hostile record: it skips the record and keeps reading."""
from __future__ import annotations

import json
import os
import random
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hcp import tail
from hcp.adapters import claude_code, codex, cursor, gemini, generic, opencode
from tests.fixtures import claude_code as cc_fx
from tests.fixtures import codex as cx_fx
from tests.fixtures import cursor as cu_fx
from tests.fixtures import gemini as gm_fx
from tests.fixtures import opencode as oc_fx

CWD = "/Users/alice/secret-project"
CLAUDE_ID = "11111111-1111-4111-8111-111111111111"
CODEX_ID = "0199aaaa-0000-7000-8000-000000000001"
GEMINI_ID = "abcd1234-0000-4000-8000-000000000001"
DEEP = b"[" * 200_000 + b"]" * 200_000
KEYS = ("type", "role", "content", "message", "payload", "id", "call_id", "tool_use_id", "name", "arguments",
        "input", "output", "usage", "tokens", "state", "text", "error", "data", "info", "rate_limits", "primary",
        "last_token_usage", "total_tokens", "toolCalls", "args", "status", "result", "resultDisplay", "model",
        "command", "cmd", "exit_code", "metadata", "time", "cache", "messages", "$set", "tool", "timestamp",
        "isSidechain", "isMeta", "isApiErrorMessage", "is_error", "used_percent", "resets_at", "file_path")
TYPES = ("user", "assistant", "text", "tool_use", "tool_result", "tool", "message", "function_call",
         "function_call_output", "custom_tool_call", "custom_tool_call_output", "token_count", "task_complete",
         "error", "gemini", "event_msg", "response_item", "turn_context", "input_text", "output_text")
NAMES = ("Bash", "Edit", "Write", "shell", "exec_command", "exec", "apply_patch", "run_shell_command", "replace",
         "bash", "edit", "write")
SCALARS = (None, True, False, 0, -1, 5, 1e30, "", "x", "ghp_" + "a" * 36, "call_1", "rate limit 429",
           "Exit code: 1", "{}", "[1]", '{"command": ["ls"]}', "*** Update File: a.py")


def rand_value(rng: random.Random, depth: int = 0):
    r = rng.random()
    if depth > 3 or r < 0.35:
        return rng.choice(SCALARS + TYPES + NAMES)
    if r < 0.6:
        return [rand_value(rng, depth + 1) for _ in range(rng.randint(0, 3))]
    return rand_dict(rng, depth + 1)


def rand_dict(rng: random.Random, depth: int = 0) -> dict:
    d = {rng.choice(KEYS): rand_value(rng, depth) for _ in range(rng.randint(0, 6))}
    if rng.random() < 0.7:
        d["type"] = rng.choice(TYPES)
    if rng.random() < 0.4:
        d["name"] = rng.choice(NAMES)
    return d


def jl(*records) -> bytes:
    return b"".join((json.dumps(r) + "\n").encode("utf-8") for r in records)


class Sandbox(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        env = {"HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(self.home / ".claude"),
               "CODEX_HOME": str(self.home / ".codex"), "GEMINI_CLI_HOME": str(self.home),
               "OPENCODE_DATA_DIR": str(oc_fx.store_root(self.home)),
               "CURSOR_DATA_DIR": str(cu_fx.store_root(self.home))}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("HCP_CONTEXT_WINDOW", None)

    def assertLoadsCleanly(self, mod, ref, expect_user=True):
        for want in (None, {}, {"user": 1}):
            sess = mod.load(ref, want=want)
            self.assertEqual(sess.ref, ref)
        sess = mod.load(ref)
        if expect_user:
            self.assertTrue([e for e in sess.events if e.kind == "user"], "the readable records survived")
        return sess


class ClaudeRepros(Sandbox):
    def session(self, prefix=b"", suffix=b""):
        path = cc_fx.write_session(self.home, CWD, session_id=CLAUDE_ID, context_pct=40)
        path.write_bytes(prefix + path.read_bytes() + suffix)
        return claude_code.by_id(CLAUDE_ID)

    def test_deeply_nested_line_before_the_newest_usage(self):
        ref = self.session(prefix=b'{"type":"user","message":{"role":"user","content":"hi"},"x":' + DEEP + b"}\n")
        sess = self.assertLoadsCleanly(claude_code, ref)
        self.assertEqual(sess.signals.context_tokens, 80_000)

    def test_list_typed_tool_use_id(self):
        bad = {"type": "assistant", "message": {"role": "assistant", "model": "m", "content": [
            {"type": "tool_use", "id": [1], "name": "Bash", "input": {"command": "ls"}}]}}
        self.assertLoadsCleanly(claude_code, self.session(suffix=jl(bad)))

    def test_unhashable_and_odd_ids_and_content(self):
        recs = [
            {"type": "user", "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": {"a": 1}, "content": 5}]}},
            {"type": "user", "message": {"role": "user", "content": 5}},
            {"type": "assistant", "message": {"role": "assistant", "model": "m", "usage": [1], "content": 5}},
            {"type": "assistant", "message": 7},
            {"type": "assistant", "message": {"role": "assistant", "content": [None, 3, {"type": "tool_use"}]}},
        ]
        self.assertLoadsCleanly(claude_code, self.session(suffix=jl(*recs)))


class CodexRepros(Sandbox):
    def session(self, suffix=b"", prefix=b""):
        path = cx_fx.write_session(self.home, CWD, session_id=CODEX_ID, context_pct=40)
        data = path.read_bytes()
        head, rest = data.split(b"\n", 1)
        path.write_bytes(head + b"\n" + prefix + rest + suffix)
        return codex.by_id(CODEX_ID)

    def item(self, **payload):
        return {"timestamp": "2026-01-05T11:00:00.000Z", "type": "response_item", "payload": payload}

    def test_deeply_nested_line(self):
        ref = self.session(prefix=b'{"type":"response_item","payload":{"type":"message","x":' + DEEP + b"}}\n")
        self.assertLoadsCleanly(codex, ref)

    def test_dict_typed_arguments(self):
        ref = self.session(suffix=jl(self.item(type="function_call", name="shell",
                                               arguments={"command": ["ls"]}, call_id="c9")))
        sess = self.assertLoadsCleanly(codex, ref)
        self.assertIn("ls", [e.text for e in sess.events if e.kind == "command"])

    def test_nested_and_odd_arguments(self):
        recs = [self.item(type="function_call", name="shell", arguments=arg, call_id="c%d" % i)
                for i, arg in enumerate((5, [1], None, '{"command": 3}', '{"command": [1, [2]]}', "[" * 100_000))]
        self.assertLoadsCleanly(codex, self.session(suffix=jl(*recs)))

    def test_non_list_content(self):
        recs = [self.item(type="message", role="user", content=5), self.item(type="message", role="assistant", content="x"),
                self.item(type="message", role="user", content={"text": "y"})]
        self.assertLoadsCleanly(codex, self.session(suffix=jl(*recs)))

    def test_unhashable_call_ids(self):
        recs = [self.item(type="function_call_output", call_id=[1], output="x"),
                self.item(type="custom_tool_call", name="apply_patch", call_id={"a": 1}, input="*** Update File: a.py"),
                self.item(type="custom_tool_call", name="exec", call_id=[2], input='cmd: "ls"'),
                self.item(type="function_call", name="shell", call_id=[3], arguments='{"command":"ls"}'),
                self.item(type="custom_tool_call_output", call_id=[4], output={"a": 1})]
        self.assertLoadsCleanly(codex, self.session(suffix=jl(*recs)))

    def test_output_that_is_deeply_nested_json_text(self):
        recs = [self.item(type="function_call", name="shell", arguments='{"command":"ls"}', call_id="d1"),
                self.item(type="function_call_output", call_id="d1", output="{" + '"a":{' * 50_000)]
        self.assertLoadsCleanly(codex, self.session(suffix=jl(*recs)))


class GeminiRepros(Sandbox):
    def test_hostile_messages_in_jsonl_and_json(self):
        msgs = [{"id": [1], "type": "user", "content": 5}, {"id": {"a": 1}, "type": "gemini", "content": [None]},
                {"type": "gemini", "toolCalls": [5, {"name": [1], "args": 3, "status": {}}], "tokens": 7},
                {"type": "gemini", "toolCalls": {"a": 1}, "content": {"text": 1}}, {"type": "error", "content": 5}]
        for fmt in ("jsonl", "json"):
            with self.subTest(fmt=fmt):
                path = gm_fx.write_session(self.home, CWD, session_id=GEMINI_ID, fmt=fmt)
                if fmt == "jsonl":
                    gm_fx.append(path, *msgs, {"$set": {"messages": msgs}})
                else:
                    data = json.loads(path.read_text())
                    data["messages"] += msgs
                    path.write_text(json.dumps(data))
                ref = gemini.by_id(GEMINI_ID)
                self.assertLoadsCleanly(gemini, ref, expect_user=False)

    def test_deep_json_file_gives_an_empty_session(self):
        path = gm_fx.write_session(self.home, CWD, session_id=GEMINI_ID, fmt="json")
        path.write_bytes(b'{"messages":' + DEEP + b"}")
        self.assertLoadsCleanly(gemini, gemini.discover(None, 5)[0], expect_user=False)


class OpenCodeRepros(Sandbox):
    def test_non_text_rows_and_odd_shapes(self):
        oc_fx.write_session(self.home, CWD, session_id="ses_a", schema="v1")
        db = sqlite3.connect(str(oc_fx.store_root(self.home) / "opencode.db"))
        t = oc_fx.BASE_MS + 5_000_000
        db.execute("INSERT INTO message VALUES (?,?,?,?,?)", ("msg_int", "ses_a", t, t, 5))
        db.execute("INSERT INTO message VALUES (?,?,?,?,?)", ("msg_list", "ses_a", t + 1, t, "[1,2]"))
        db.execute("INSERT INTO message VALUES (?,?,?,?,?)", ("msg_deep", "ses_a", t + 2, t, "[" * 100_000))
        db.execute("INSERT INTO message VALUES (?,?,?,?,?)",
                   ("msg_odd", "ses_a", t + 3, t, json.dumps({"role": "assistant", "tokens": [1], "error": 5,
                                                             "modelID": [1], "time": 3})))
        db.execute("INSERT INTO part VALUES (?,?,?,?,?,?)", ("prt_x", "msg_odd", "ses_a", t, t,
                                                              json.dumps({"type": "tool", "tool": [1], "state": 5})))
        db.execute("INSERT INTO part VALUES (?,?,?,?,?,?)", ("prt_y", "msg_odd", "ses_a", t, t, "7"))
        db.commit()
        db.close()
        self.assertLoadsCleanly(opencode, opencode.by_id("ses_a"))


class CursorRepros(Sandbox):
    def test_odd_rows_beside_real_ones(self):
        cu_fx.write_session(self.home, CWD, session_id="chat-a")
        db = sqlite3.connect(str(cu_fx.global_db(self.home)))
        key = "bubbleId:chat-a:%s"
        for i, raw in enumerate((b"5", b"[]", b'{"type":2,"toolFormerData":[1],"errorDetails":[[[]]]}', b"[" * 100_000,
                                 json.dumps({"type": 2, "toolFormerData": {"name": [1], "params": "[" * 50_000}}).encode())):
            db.execute("INSERT INTO cursorDiskKV VALUES (?, ?)", (key % ("odd%d" % i), raw))
        row = json.loads(db.execute("SELECT value FROM cursorDiskKV WHERE key = 'composerData:chat-a'").fetchone()[0])
        row["fullConversationHeadersOnly"] += [{"bubbleId": "odd%d" % i, "type": 2} for i in range(5)]
        db.execute("INSERT INTO cursorDiskKV VALUES ('composerData:chat-a', ?)", (json.dumps(row),))
        db.commit()
        db.close()
        self.assertLoadsCleanly(cursor, cursor.by_id("chat-a"))


def mutate(rng: random.Random, node, rate: float = 0.12):
    """A copy of `node` with random sub-nodes swapped for hostile values."""
    if rng.random() < rate:
        return rand_value(rng, 2)
    if isinstance(node, dict):
        return {k: mutate(rng, v, rate) for k, v in node.items()}
    if isinstance(node, list):
        return [mutate(rng, v, rate) for v in node]
    return node


def mutate_lines(rng: random.Random, data: bytes, keep_first: bool = False) -> bytes:
    """Every JSONL record mutated (about half of them), plus random shapes between them."""
    out = []
    for i, raw in enumerate(data.split(b"\n")):
        if not raw:
            continue
        if len(raw) > tail.MAX_LINE or (keep_first and i == 0):
            out.append(raw)
            continue
        rec = json.loads(raw)
        out.append(json.dumps(mutate(rng, rec) if rng.random() < 0.5 else rec).encode())
        if rng.random() < 0.2:
            out.append(json.dumps(rand_dict(rng)).encode())
    return b"\n".join(out) + b"\n"


class Fuzz(Sandbox):
    """Seeded mutations of real records and random shapes through every adapter: load() always returns."""

    ROUNDS = 25

    def test_claude_code(self):
        for seed in range(self.ROUNDS):
            path = cc_fx.write_session(self.home, CWD, session_id=CLAUDE_ID, context_pct=30)
            path.write_bytes(mutate_lines(random.Random(seed), path.read_bytes()))
            with self.subTest(seed=seed):
                self.assertLoadsCleanly(claude_code, claude_code.by_id(CLAUDE_ID), expect_user=False)

    def test_codex(self):
        for seed in range(self.ROUNDS):
            path = cx_fx.write_session(self.home, CWD, session_id=CODEX_ID, context_pct=30)
            path.write_bytes(mutate_lines(random.Random(seed), path.read_bytes(), keep_first=True))
            with self.subTest(seed=seed):
                self.assertLoadsCleanly(codex, codex.by_id(CODEX_ID), expect_user=False)

    def test_gemini_jsonl_and_json(self):
        for seed in range(self.ROUNDS):
            rng = random.Random(seed)
            path = gm_fx.write_session(self.home, CWD, session_id=GEMINI_ID, fmt="jsonl")
            path.write_bytes(mutate_lines(rng, path.read_bytes(), keep_first=True))
            with self.subTest(seed=seed, fmt="jsonl"):
                self.assertLoadsCleanly(gemini, gemini.by_id(GEMINI_ID), expect_user=False)
            path = gm_fx.write_session(self.home, CWD, session_id=GEMINI_ID, fmt="json")
            data = json.loads(path.read_text())
            data["messages"] = [mutate(rng, m) for m in data["messages"]] + [rand_dict(rng) for _ in range(20)]
            path.write_text(json.dumps(data))
            with self.subTest(seed=seed, fmt="json"):
                self.assertLoadsCleanly(gemini, gemini.discover(None, 5)[0], expect_user=False)

    def test_opencode_sqlite(self):
        for schema in ("v1", "v2"):
            for seed in range(self.ROUNDS):
                rng = random.Random(seed)
                db_path = oc_fx.store_root(self.home) / "opencode.db"
                db_path.unlink(missing_ok=True)
                oc_fx.write_session(self.home, CWD, session_id="ses_a", schema=schema)
                db = sqlite3.connect(str(db_path))
                table = {"v1": ("message", "part"), "v2": ("session_message", "session_part")}[schema]
                for t in table:
                    for rowid, raw in db.execute("SELECT rowid, data FROM %s" % t).fetchall():
                        if rng.random() < 0.5:
                            db.execute("UPDATE %s SET data = ? WHERE rowid = ?" % t,
                                       (json.dumps(mutate(rng, json.loads(raw))), rowid))
                db.commit()
                db.close()
                with self.subTest(schema=schema, seed=seed):
                    self.assertLoadsCleanly(opencode, opencode.by_id("ses_a"), expect_user=False)

    def test_cursor_sqlite(self):
        for seed, layout in [(n, k) for n in range(self.ROUNDS) for k in ("headers", "chunked", "inline")]:
            rng = random.Random(seed)
            db_path = cu_fx.global_db(self.home)
            db_path.unlink(missing_ok=True)
            cu_fx.write_session(self.home, CWD, session_id="chat-a", index="both", layout=layout)
            db = sqlite3.connect(str(db_path))
            for table in ("cursorDiskKV", "ItemTable"):
                for rowid, raw in db.execute("SELECT rowid, value FROM %s" % table).fetchall():
                    if rng.random() < 0.5:
                        db.execute("UPDATE %s SET value = ? WHERE rowid = ?" % table,
                                   (json.dumps(mutate(rng, json.loads(raw))), rowid))
            db.commit()
            db.close()
            for ref in cursor.discover(None, 5) + cursor.discover(CWD, 5):
                with self.subTest(seed=seed, layout=layout):
                    self.assertLoadsCleanly(cursor, ref, expect_user=False)
            with self.subTest(seed=seed, layout=layout, by_id=True):
                ref = cursor.by_id("chat-a")
                if ref:
                    self.assertLoadsCleanly(cursor, ref, expect_user=False)

    def test_opencode_legacy_files(self):
        for seed in range(self.ROUNDS):
            rng = random.Random(seed)
            oc_fx.write_session(self.home, CWD, session_id="ses_a", schema="legacy")
            for f in (oc_fx.store_root(self.home) / "storage").rglob("*.json"):
                if f.parent.parent.name != "session" and rng.random() < 0.5:
                    f.write_text(json.dumps(mutate(rng, json.loads(f.read_text()))))
            with self.subTest(seed=seed):
                self.assertLoadsCleanly(opencode, opencode.by_id("ses_a"), expect_user=False)

    def test_generic(self):
        rng = random.Random(3)
        path = self.home / "t.jsonl"
        path.write_bytes(jl(*[dict(rand_dict(rng), role=rng.choice(("user", "assistant", "tool")),
                                   type=rng.choice(("command", "message"))) for _ in range(300)]))
        for want in (None, {}):
            self.assertEqual(generic.load_file(str(path), want=want).ref.harness, "generic")

    def test_tail_parse_never_raises_on_random_bytes(self):
        rng = random.Random(11)
        for _ in range(200):
            blob = bytes(rng.randrange(256) for _ in range(rng.randint(0, 60)))
            tail.parse(blob, tail.TailStats())


if __name__ == "__main__":
    unittest.main()
