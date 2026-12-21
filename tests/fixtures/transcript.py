"""Render harness-neutral turns into a harness's native session store, for bench/eval_continuity.py.

A turn is a dict with exactly one of these shapes:

    {"user": text}                              what the human typed
    {"assistant": text}                         visible model text
    {"cmd": text, "ok": bool, "output": text}   a shell command and its result
    {"edit": "src/x.py"}                        a successful file edit, relative to cwd
    {"error": text}                             a tool or API error not tied to a shell command
    {"pad": n}                                  about n bytes of successful read-only tool traffic

Every writer stamps records from a fixed clock and records token usage on each model turn, so the
same turns always give the same store and a known context pressure. `pad` streams to disk one tool
call at a time and never holds more than one tool output in memory.
"""
from __future__ import annotations

import hashlib
import importlib
import json
import os
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import IO, Iterator, List, Optional, Tuple

HARNESSES = ("claude_code", "codex", "gemini", "opencode", "cursor")
KEYS = ("user", "assistant", "cmd", "edit", "error", "pad")
BASE = datetime(2026, 1, 5, 10, 0, 0, tzinfo=timezone.utc)
PAD_SIZES = (4096, 24576, 9216, 61440, 2048, 122880)
_CODE = ("    value_{i} = registry.lookup('{i}')  # cached handler for shard {i}\n"
         "    if value_{i} is None:\n        raise KeyError('missing shard {i}')\n")


def kind(turn: dict) -> str:
    """The key that names `turn`'s shape; ValueError when it has none or several."""
    found = [k for k in KEYS if k in turn]
    if len(found) != 1:
        raise ValueError("a turn needs exactly one of %s: %r" % (", ".join(KEYS), turn))
    return found[0]


def _line(obj: dict) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def _body(i: int, n: int) -> str:
    """n characters of plausible source text, unique to unit i."""
    chunk = _CODE.format(i=i)
    return (chunk * (n // len(chunk) + 1))[:n]


def pad_units(total: int) -> Iterator[Tuple[str, str, str]]:
    """(tool, target, output) units until `total` bytes of output: file reads alternating with greps."""
    i = 0
    while total > 0:
        n = min(PAD_SIZES[i % len(PAD_SIZES)], total)
        total -= n
        if i % 2:
            yield "grep", 'rg -n "shard_%d" src' % i, _body(i, n)
        else:
            yield "read", "src/shards/shard_%03d.py" % (i % 1000), _body(i, n)
        i += 1


class Clock:
    def __init__(self) -> None:
        self.n = 0

    def tick(self) -> datetime:
        self.n += 1
        return BASE + timedelta(seconds=7 * self.n)

    def iso(self) -> str:
        return self.tick().strftime("%Y-%m-%dT%H:%M:%S.000Z")

    def ms(self) -> int:
        return int(self.tick().timestamp() * 1000)


def _usage(calls: int, window: int) -> int:
    """Context tokens of the n-th model call: grows with the session, capped at 85% of the window."""
    return min(int(window * 0.85), 18_000 + 1_500 * calls)


def _abs(cwd: str, path: str) -> str:
    return path if path.startswith("/") else cwd.rstrip("/") + "/" + path


# ---- Claude Code -------------------------------------------------------------------------------

def _claude(f: IO[bytes], cwd: str, sid: str, turns: List[dict]) -> None:
    clock, n = Clock(), [0]
    calls = [0]

    def base(kind_: str) -> dict:
        n[0] += 1
        return {"parentUuid": None, "isSidechain": False, "userType": "external", "cwd": cwd, "sessionId": sid,
                "version": "2.1.3", "gitBranch": "main", "type": kind_,
                "uuid": str(uuid.uuid5(uuid.NAMESPACE_URL, "%s/%d" % (sid, n[0]))), "timestamp": clock.iso()}

    def assistant(block: dict) -> dict:
        calls[0] += 1
        r = base("assistant")
        total = _usage(calls[0], 200_000)
        r["message"] = {"id": "msg_%s_%d" % (sid[:8], n[0]), "type": "message", "role": "assistant",
                        "model": "claude-sonnet-4-5", "content": [block], "stop_reason": None,
                        "usage": {"input_tokens": 4, "cache_creation_input_tokens": 900,
                                  "cache_read_input_tokens": total - 1_204, "output_tokens": 300}}
        return r

    def user(content: object) -> dict:
        r = base("user")
        r["message"] = {"role": "user", "content": content}
        return r

    def tool(name: str, inp: dict, result: str, is_error: bool = False) -> None:
        call = assistant({"type": "tool_use", "id": "toolu_%s_%d" % (sid[:8], n[0] + 1), "name": name, "input": inp})
        block = {"type": "tool_result", "tool_use_id": call["message"]["content"][0]["id"], "content": result}
        if is_error:
            block["is_error"] = True
        f.write(_line(call) + _line(user([block])))

    for t in turns:
        k = kind(t)
        if k == "user":
            f.write(_line(user(t["user"])))
        elif k == "assistant":
            f.write(_line(assistant({"type": "text", "text": t["assistant"]})))
        elif k == "cmd":
            out = t.get("output", "")
            tool("Bash", {"command": t["cmd"], "description": "Run command"},
                 out if t["ok"] else ("Exit code 1\n" + out).rstrip("\n"), not t["ok"])
        elif k == "edit":
            path = _abs(cwd, t["edit"])
            tool("Edit", {"file_path": path, "old_string": "old", "new_string": "new"},
                 "The file %s has been updated successfully." % path)
        elif k == "error":
            tool("Read", {"file_path": _abs(cwd, "README.md")}, t["error"], True)
        else:
            for name, target, out in pad_units(t["pad"]):
                if name == "grep":
                    tool("Bash", {"command": target, "description": "Search"}, out)
                else:
                    tool("Read", {"file_path": _abs(cwd, target)}, out)


# ---- Codex CLI ---------------------------------------------------------------------------------

def _codex(f: IO[bytes], cwd: str, sid: str, turns: List[dict]) -> None:
    clock, calls, n = Clock(), [0], [0]

    def wrap(kind_: str, payload: dict) -> bytes:
        return _line({"timestamp": clock.iso(), "type": kind_, "payload": payload})

    def tokens() -> bytes:
        calls[0] += 1
        total = _usage(calls[0], 272_000)
        usage = {"input_tokens": total - 300, "cached_input_tokens": total // 2, "output_tokens": 300,
                 "reasoning_output_tokens": 0, "total_tokens": total}
        rl = {"primary": {"used_percent": 22.0, "window_minutes": 300, "resets_at": 1_767_700_000},
              "secondary": {"used_percent": 9.0, "window_minutes": 10080, "resets_at": 1_768_200_000}}
        return wrap("event_msg", {"type": "token_count", "rate_limits": rl,
                                  "info": {"total_token_usage": usage, "last_token_usage": usage,
                                           "model_context_window": 272_000}})

    def message(role: str, text: str) -> bytes:
        part = "output_text" if role == "assistant" else "input_text"
        return wrap("response_item", {"type": "message", "role": role, "content": [{"type": part, "text": text}]})

    def shell(cmd: str, code: int, out: str) -> None:
        n[0] += 1
        cid = "call_%s_%d" % (sid[:8], n[0])
        f.write(wrap("response_item", {"type": "function_call", "name": "shell", "call_id": cid,
                                       "arguments": json.dumps({"command": ["bash", "-lc", cmd], "workdir": cwd})}))
        f.write(wrap("response_item", {"type": "function_call_output", "call_id": cid,
                                       "output": "Exit code: %d\nWall time: 0.6 seconds\nOutput:\n%s" % (code, out)}))
        f.write(tokens())

    meta_ts = BASE.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    f.write(_line({"timestamp": meta_ts, "type": "session_meta", "payload": {
        "id": sid, "timestamp": meta_ts, "cwd": cwd, "originator": "codex_cli_rs", "cli_version": "0.61.0",
        "source": "cli", "model_provider": "openai", "git": {"commit_hash": "0" * 40, "branch": "main"},
        "base_instructions": {"text": "You are Codex, a coding agent."}}}))
    f.write(message("developer", "<permissions instructions>sandbox: workspace-write</permissions instructions>"))
    f.write(message("user", "<environment_context>\n  <cwd>%s</cwd>\n</environment_context>" % cwd))
    for t in turns:
        k = kind(t)
        if k == "user":
            f.write(wrap("turn_context", {"cwd": cwd, "model": "gpt-5.1-codex"}))
            f.write(message("user", t["user"]))
            f.write(wrap("event_msg", {"type": "user_message", "message": t["user"]}))
        elif k == "assistant":
            f.write(message("assistant", t["assistant"]))
            f.write(wrap("event_msg", {"type": "agent_message", "message": t["assistant"]}))
            f.write(tokens())
        elif k == "cmd":
            shell(t["cmd"], 0 if t["ok"] else 1, t.get("output", ""))
        elif k == "edit":
            n[0] += 1
            cid = "call_%s_%d" % (sid[:8], n[0])
            patch = "*** Begin Patch\n*** Update File: %s\n@@\n-old\n+new\n*** End Patch" % t["edit"]
            f.write(wrap("response_item", {"type": "custom_tool_call", "name": "apply_patch", "input": patch,
                                           "call_id": cid, "status": "completed"}))
            f.write(wrap("response_item", {"type": "custom_tool_call_output", "call_id": cid, "output": json.dumps(
                {"output": "Success. Updated the following files:\nM %s\n" % t["edit"],
                 "metadata": {"exit_code": 0, "duration_seconds": 0.0}})}))
            f.write(tokens())
        elif k == "error":
            f.write(wrap("event_msg", {"type": "error", "message": t["error"]}))
        else:
            for name, target, out in pad_units(t["pad"]):
                shell(target if name == "grep" else "sed -n '1,400p' %s" % target, 0, out)


# ---- Gemini CLI --------------------------------------------------------------------------------

def _gemini(f: IO[bytes], cwd: str, sid: str, turns: List[dict]) -> None:
    clock, calls, n = Clock(), [0], [0]
    open_msg: List[Optional[dict]] = [None]

    def new_id() -> str:
        n[0] += 1
        return "%s-%d" % (sid[:8], n[0])

    def flush() -> None:
        if open_msg[0] is not None:
            f.write(_line(open_msg[0]))
            open_msg[0] = None

    def gemini(text: str) -> dict:
        flush()
        calls[0] += 1
        total = _usage(calls[0], 1_048_576)
        open_msg[0] = {"id": new_id(), "timestamp": clock.iso(), "type": "gemini", "content": text,
                       "thoughts": [], "toolCalls": [], "model": "gemini-2.5-pro",
                       "tokens": {"input": total - 400, "output": 400, "cached": total // 2, "thoughts": 0,
                                  "tool": 0, "total": total}}
        return open_msg[0]

    def call(name: str, args: dict, output: str, display: str, status: str = "success") -> None:
        msg = open_msg[0] or gemini("")
        cid = "%s-%d" % (name, len(msg["toolCalls"]) + n[0])
        msg["toolCalls"].append({"id": cid, "name": name, "args": args, "status": status, "timestamp": clock.iso(),
                                 "result": [{"functionResponse": {"id": cid, "name": name, "response": {"output": output}}}],
                                 "resultDisplay": display})

    def shell(cmd: str, code: int, out: str) -> None:
        llm = ("Command: %s\nDirectory: (root)\nOutput: %s\nError: (none)\nExit Code: %d\nSignal: (none)\n"
               "Background PIDs: (none)\nProcess Group PGID: 41234" % (cmd, out or "(empty)", code))
        call("run_shell_command", {"command": cmd, "description": "Run command"}, llm, out)

    f.write(_line({"sessionId": sid, "projectHash": hashlib.sha256(cwd.encode("utf-8")).hexdigest(),
                   "startTime": BASE.strftime("%Y-%m-%dT%H:%M:%S.000Z"), "lastUpdated": BASE.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                   "kind": "main"}))
    for t in turns:
        k = kind(t)
        if k == "user":
            flush()
            f.write(_line({"id": new_id(), "timestamp": clock.iso(), "type": "user", "content": [{"text": t["user"]}]}))
        elif k == "assistant":
            gemini(t["assistant"])
        elif k == "cmd":
            shell(t["cmd"], 0 if t["ok"] else 1, t.get("output", ""))
        elif k == "edit":
            call("replace", {"file_path": _abs(cwd, t["edit"]), "old_string": "old", "new_string": "new"},
                 "Successfully modified file: %s (1 replacements)." % _abs(cwd, t["edit"]), "ok")
        elif k == "error":
            flush()
            f.write(_line({"id": new_id(), "timestamp": clock.iso(), "type": "error", "content": t["error"]}))
        else:
            for name, target, out in pad_units(t["pad"]):
                gemini("")
                if name == "grep":
                    shell(target, 0, out)
                else:
                    call("read_file", {"absolute_path": _abs(cwd, target)}, out, "")
                flush()
    flush()


# ---- OpenCode (sqlite, v1 schema) --------------------------------------------------------------

_OPENCODE_SQL = """
CREATE TABLE session (id TEXT PRIMARY KEY, project_id TEXT, parent_id TEXT, directory TEXT, title TEXT,
  version TEXT, time_created INTEGER, time_updated INTEGER, time_archived INTEGER);
CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, time_updated INTEGER, data TEXT);
CREATE TABLE part (id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT, time_created INTEGER,
  time_updated INTEGER, data TEXT);
"""


def _opencode(db: sqlite3.Connection, cwd: str, sid: str, turns: List[dict], updated_ms: int) -> None:
    clock, calls, n = Clock(), [0], [0]
    current: List[Optional[Tuple[str, int, int]]] = [None]   # (message id, created ms, next part ordinal)

    def message(data: dict) -> str:
        n[0] += 1
        mid, t = "msg_%s_%06d" % (sid[-8:], n[0]), clock.ms()
        db.execute("INSERT INTO message VALUES (?,?,?,?,?)", (mid, sid, t, t, json.dumps(data)))
        return mid

    def part(mid: str, ordinal: int, data: dict) -> None:
        t = clock.ms()
        db.execute("INSERT INTO part VALUES (?,?,?,?,?,?)",
                   ("prt_%s_%02d" % (mid, ordinal), mid, sid, t, t, json.dumps(data)))

    def assistant(text: str) -> str:
        calls[0] += 1
        total = _usage(calls[0], 200_000)
        mid = message({"role": "assistant", "modelID": "claude-sonnet-4-5", "providerID": "anthropic",
                       "path": {"cwd": cwd, "root": cwd}, "time": {"created": 0, "completed": 0},
                       "tokens": {"input": 6, "output": 300, "reasoning": 0, "cache": {"read": total - 1306, "write": 1000}}})
        current[0] = (mid, 0, 0)
        if text:
            add_part({"type": "text", "text": text})
        return mid

    def add_part(data: dict) -> None:
        if current[0] is None:
            assistant("")
        mid, created, ordinal = current[0]
        part(mid, ordinal, data)
        current[0] = (mid, created, ordinal + 1)

    def tool(name: str, cid: str, state: dict) -> None:
        add_part({"type": "tool", "tool": name, "callID": cid, "state": state})

    def bash(cmd: str, code: int, out: str) -> None:
        tool("bash", "call_%d" % n[0], {"status": "completed", "input": {"command": cmd, "description": "Run command"},
                                        "output": out, "metadata": {"exit": code, "output": out},
                                        "time": {"start": 0, "end": 0}})

    for t in turns:
        k = kind(t)
        if k == "user":
            current[0] = None
            mid = message({"role": "user", "time": {"created": 0}})
            part(mid, 0, {"type": "text", "text": t["user"]})
        elif k == "assistant":
            assistant(t["assistant"])
        elif k == "cmd":
            bash(t["cmd"], 0 if t["ok"] else 1, t.get("output", ""))
        elif k == "edit":
            tool("edit", "call_%d" % n[0], {"status": "completed", "input": {"filePath": _abs(cwd, t["edit"])},
                                            "output": "", "time": {"start": 0, "end": 0}})
        elif k == "error":
            tool("webfetch", "call_%d" % n[0], {"status": "error", "input": {"url": "https://docs.example.com"},
                                                "error": t["error"], "time": {"start": 0, "end": 0}})
        else:
            for name, target, out in pad_units(t["pad"]):
                assistant("")
                if name == "grep":
                    bash(target, 0, out)
                else:
                    tool("read", "call_%d" % n[0], {"status": "completed", "input": {"filePath": _abs(cwd, target)},
                                                    "output": out, "time": {"start": 0, "end": 0}})
    db.execute("INSERT INTO session VALUES (?,?,?,?,?,?,?,?,?)",
               (sid, "proj", None, cwd, "Session", "1.0.0", int(BASE.timestamp() * 1000), updated_ms, None))


# ---- entry point -------------------------------------------------------------------------------

def cursor_writer():
    """`tests.fixtures.cursor.write_turns`, or None while the Cursor adapter or its fixture is missing."""
    try:
        importlib.import_module("hcp.adapters.cursor")
        mod = importlib.import_module("tests.fixtures.cursor")
    except ImportError:
        return None
    return getattr(mod, "write_turns", None)


def render(harness: str, home: Path, cwd: str, session_id: str, turns: List[dict], mtime: float) -> Path:
    """Write `turns` as one session of `harness` under `home` (the sandbox HOME) and return its path."""
    for t in turns:
        kind(t)
    home = Path(home)
    if harness == "cursor":
        writer = cursor_writer()
        if writer is None:
            raise RuntimeError("the cursor adapter or tests/fixtures/cursor.py write_turns is missing")
        return writer(home, cwd, session_id, turns, mtime)
    if harness == "opencode":
        path = home / ".local" / "share" / "opencode" / "opencode.db"
        path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(str(path))
        try:
            db.executescript(_OPENCODE_SQL)
            _opencode(db, cwd, session_id, turns, int(mtime * 1000))
            db.commit()
        finally:
            db.close()
    else:
        if harness == "claude_code":
            from tests.fixtures.claude_code import slug
            path = home / ".claude" / "projects" / slug(cwd) / (session_id + ".jsonl")
        elif harness == "codex":
            when = datetime.fromtimestamp(mtime, timezone.utc)
            path = (home / ".codex" / "sessions" / when.strftime("%Y") / when.strftime("%m") / when.strftime("%d")
                    / ("rollout-%s-%s.jsonl" % (when.strftime("%Y-%m-%dT%H-%M-%S"), session_id)))
        elif harness == "gemini":
            project = home / ".gemini" / "tmp" / ("proj-" + os.path.basename(cwd))
            project.mkdir(parents=True, exist_ok=True)
            (project / ".project_root").write_text(cwd + "\n", encoding="utf-8")
            path = project / "chats" / ("session-%s-%s.jsonl" % (BASE.strftime("%Y-%m-%dT%H-%M"), session_id[:8]))
        else:
            raise ValueError("unknown harness %r" % harness)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "wb") as f:
            {"claude_code": _claude, "codex": _codex, "gemini": _gemini}[harness](f, cwd, session_id, turns)
    os.utime(path, (mtime, mtime))
    return path
