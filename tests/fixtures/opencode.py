"""Synthetic OpenCode stores in all three layouts: sqlite v1, sqlite v2 and the legacy JSON files."""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Dict, List, Optional, Tuple

WINDOW = 200_000
MODEL = "claude-sonnet-4-5"
SECRETS = {
    "anthropic": "sk-ant-api03-" + "A" * 40,
    "github": "ghp_" + "b" * 36,
    "aws": "AKIA" + "ABCDEFGHIJKLMNOP",
    "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJhbGljZSJ9.c2lnbmF0dXJlMTIzNDU2Nzg5",
    "path": "/Users/alice/secret-project/x.py",
}
RATE_LIMIT_MESSAGE = "Rate limit exceeded: 429 Too Many Requests"
BASE_MS = 1_767_600_000_000
_FILLER = "lorem ipsum dolor sit amet consectetur adipiscing elit sed do eiusmod tempor "

SQL_V1 = """
CREATE TABLE IF NOT EXISTS session (id TEXT PRIMARY KEY, project_id TEXT, parent_id TEXT, directory TEXT,
  title TEXT, version TEXT, time_created INTEGER, time_updated INTEGER, time_archived INTEGER);
CREATE TABLE IF NOT EXISTS message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER,
  time_updated INTEGER, data TEXT);
CREATE TABLE IF NOT EXISTS part (id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT, time_created INTEGER,
  time_updated INTEGER, data TEXT);
"""
SQL_V2 = """
CREATE TABLE IF NOT EXISTS session_v2 (id TEXT PRIMARY KEY, project_id TEXT, parent_id TEXT, directory TEXT,
  title TEXT, model TEXT, tokens_input INTEGER, tokens_output INTEGER, tokens_cache_read INTEGER,
  tokens_cache_write INTEGER, time_created INTEGER, time_updated INTEGER, time_archived INTEGER);
CREATE TABLE IF NOT EXISTS session_message (id TEXT PRIMARY KEY, session_id TEXT, type TEXT, seq INTEGER,
  time_created INTEGER, data TEXT);
CREATE TABLE IF NOT EXISTS session_part (message_id TEXT, session_id TEXT, ordinal INTEGER, type TEXT,
  call_id TEXT, time_created INTEGER, data TEXT);
"""


def store_root(home: Path) -> Path:
    return Path(home) / ".local" / "share" / "opencode"


def _usage(pct: float) -> dict:
    total = max(1, int(round(pct / 100.0 * WINDOW)))
    out = min(300, total)
    rest = total - out
    write = min(1000, rest)
    rest -= write
    inp = min(100, rest)
    return {"input": inp, "output": out, "reasoning": 0, "cache": {"read": rest - inp, "write": write}}


def _tool(name_key: str, name: str, call: str, status: str, inp: dict, output: str = "", error: str = "",
          exit_code: Optional[int] = None) -> dict:
    state = {"status": status, "input": inp, "time": {"start": BASE_MS, "end": BASE_MS + 5}}
    if status == "error":
        state["error"] = error
    else:
        state["output"] = output
        if exit_code is not None:
            state["metadata"] = {"exit": exit_code, "output": output}
    return {"type": "tool", name_key: name, "callID": call, "state": state}


def _conversation(cwd: str, s: Dict[str, str], tool_key: str, pct: float, rate_limited: bool,
                  pad_bytes: int) -> List[Tuple[str, dict, List[dict]]]:
    """(role, message data, parts) oldest first, in the shape of the v1 store."""
    fail_out = "FAILED tests/test_login.py::test_token - AssertionError: bad token Bearer %s" % s["jwt"]
    usage = _usage(pct)

    def assistant(extra: Optional[dict] = None, tokens: Optional[dict] = None) -> dict:
        d = {"role": "assistant", "modelID": MODEL, "providerID": "anthropic", "path": {"cwd": cwd},
             "time": {"created": BASE_MS, "completed": BASE_MS + 9},
             "tokens": tokens or {"input": 50, "output": 20, "reasoning": 0, "cache": {"read": 0, "write": 0}}}
        d.update(extra or {})
        return d

    pads: List[Tuple[str, dict, List[dict]]] = []
    if pad_bytes > 0:
        big = pad_bytes >= 2_000_000
        size = 1_100_000 if big else 200_000
        text = (_FILLER * (size // len(_FILLER) + 1))[:size]
        for i in range(max(1, pad_bytes // size)):
            pads.append(("assistant", assistant(), [
                _tool(tool_key, "read", "pad-%d" % i, "completed", {"filePath": "/home/alice/big.log"}, text)]))

    conv: List[Tuple[str, dict, List[dict]]] = [
        ("user", {"role": "user", "time": {"created": BASE_MS}}, [
            {"type": "text", "text": "Fix the failing login tests. My key is %s and AWS id %s" % (s["anthropic"], s["aws"])},
            {"type": "text", "text": "Called the Read tool with the following input: {}", "synthetic": True}]),
        ("assistant", assistant(), [
            {"type": "reasoning", "text": "think about the failing test"},
            {"type": "text", "text": "I'll run the tests first."},
            _tool(tool_key, "bash", "c1", "completed", {"command": "pytest -q"}, fail_out, exit_code=1),
            _tool(tool_key, "bash", "c2", "error", {"command": "npm run build"}, error="spawn npm ENOENT\nstack...")]),
    ] + pads + [
        ("user", {"role": "user", "time": {"created": BASE_MS}}, [
            {"type": "text", "text": "Also rename the helper in src/auth.py and keep the API stable"}]),
        ("assistant", assistant(), [
            {"type": "text", "text": "Renamed the helper and checked the tree."},
            _tool(tool_key, "edit", "c3", "completed", {"filePath": s["path"]}, "ok"),
            _tool(tool_key, "write", "c4", "completed", {"filePath": cwd + "/src/auth.py"}, "ok"),
            _tool(tool_key, "bash", "c5", "completed", {"command": "git status --short"},
                  " M src/auth.py\n token=%s" % s["github"], exit_code=0)]),
        ("user", {"role": "user", "time": {"created": BASE_MS}}, [
            {"type": "text", "text": "Now run the tests again and show me the result"}]),
        ("assistant", assistant(tokens=usage), [{"type": "text", "text": "All tests pass now."}]),
    ]
    if rate_limited:
        err = {"name": "APIError", "data": {"message": RATE_LIMIT_MESSAGE, "statusCode": 429, "isRetryable": True}}
        zero = {"input": 0, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}}
        conv.append(("assistant", assistant({"error": err}, zero), []))
    if pad_bytes > 0:
        big_text = (_FILLER * 20000)[:1_100_000]
        for i in range(3):
            conv.append(("system", {"role": "system", "pad": big_text}, []))
    return conv


def _msg_id(sid: str, i: int) -> str:
    return "msg_%s_%04d" % (sid, i)


def _insert_v1(db: sqlite3.Connection, sid: str, cwd: str, conv, parent: Optional[str], archived: bool,
               updated: int) -> None:
    db.executescript(SQL_V1)
    db.execute("INSERT OR REPLACE INTO session VALUES (?,?,?,?,?,?,?,?,?)",
               (sid, "proj", parent, cwd, "Fix login", "1.0.0", BASE_MS, updated, updated if archived else None))
    for i, (_, data, parts) in enumerate(conv):
        mid, t = _msg_id(sid, i), BASE_MS + i * 1000
        db.execute("INSERT INTO message VALUES (?,?,?,?,?)", (mid, sid, t, t, json.dumps(data)))
        for j, p in enumerate(parts):
            db.execute("INSERT INTO part VALUES (?,?,?,?,?,?)",
                       ("prt_%s_%04d_%02d" % (sid, i, j), mid, sid, t + j, t + j, json.dumps(p)))


def _insert_v2(db: sqlite3.Connection, sid: str, cwd: str, conv, parent: Optional[str], archived: bool,
               updated: int) -> None:
    db.executescript(SQL_V2)
    db.execute("INSERT OR REPLACE INTO session_v2 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
               (sid, "proj", parent, cwd, "Fix login", MODEL, 0, 0, 0, 0, BASE_MS, updated,
                updated if archived else None))
    for i, (role, data, parts) in enumerate(conv):
        mid, t = _msg_id(sid, i), BASE_MS + i * 1000
        body = dict(data)
        body.pop("role", None)
        if role == "user":
            body["text"] = " ".join(p["text"] for p in parts if not p.get("synthetic"))
            parts = []
        elif role == "assistant":
            body["model"] = {"id": body.pop("modelID"), "providerID": body.pop("providerID")}
        db.execute("INSERT INTO session_message VALUES (?,?,?,?,?,?)", (mid, sid, role, i, t, json.dumps(body)))
        for j, p in enumerate(parts):
            q = p
            db.execute("INSERT INTO session_part VALUES (?,?,?,?,?,?,?)",
                       (mid, sid, j, q["type"], q.get("callID"), t + j, json.dumps(q)))


def _write_legacy(root: Path, sid: str, cwd: str, conv, parent: Optional[str], archived: bool, updated: int) -> Path:
    session = root / "storage" / "session" / "proj" / (sid + ".json")
    session.parent.mkdir(parents=True, exist_ok=True)
    time = {"created": BASE_MS, "updated": updated}
    if archived:
        time["archived"] = updated
    meta = {"id": sid, "projectID": "proj", "directory": cwd, "title": "Fix login", "version": "0.15.0", "time": time}
    if parent:
        meta["parentID"] = parent
    session.write_text(json.dumps(meta), encoding="utf-8")
    for i, (_, data, parts) in enumerate(conv):
        mid = _msg_id(sid, i)
        mdir = root / "storage" / "message" / sid
        mdir.mkdir(parents=True, exist_ok=True)
        body = dict(data, id=mid, sessionID=sid)
        body.setdefault("time", {"created": BASE_MS + i * 1000})["created"] = BASE_MS + i * 1000
        (mdir / (mid + ".json")).write_text(json.dumps(body), encoding="utf-8")
        for j, p in enumerate(parts):
            pdir = root / "storage" / "part" / mid
            pdir.mkdir(parents=True, exist_ok=True)
            (pdir / ("prt_%04d.json" % j)).write_text(
                json.dumps(dict(p, id="prt_%04d" % j, messageID=mid, sessionID=sid)), encoding="utf-8")
    return session


def write_session(home: Path, cwd: str, *, session_id: str, context_pct: float = 40.0, rate_limited: bool = False,
                  secrets: bool = True, pad_bytes: int = 0, mtime: Optional[float] = None,
                  schema: str = "v1", parent_id: Optional[str] = None, archived: bool = False) -> Path:
    """Write one session under home/.local/share/opencode. `schema` is "v1", "v2" or "legacy"."""
    s = SECRETS if secrets else {k: "REDACTED" for k in SECRETS}
    root = store_root(home)
    root.mkdir(parents=True, exist_ok=True)
    updated = int((mtime if mtime is not None else BASE_MS / 1000.0 + 60) * 1000)
    conv = _conversation(cwd, s, "tool" if schema != "v2" else "name", context_pct, rate_limited, pad_bytes)
    if schema == "legacy":
        path = _write_legacy(root, session_id, cwd, conv, parent_id, archived, updated)
    else:
        path = root / "opencode.db"
        db = sqlite3.connect(str(path))
        try:
            (_insert_v2 if schema == "v2" else _insert_v1)(db, session_id, cwd, conv, parent_id, archived, updated)
            db.commit()
        finally:
            db.close()
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path
