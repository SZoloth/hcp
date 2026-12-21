"""Synthetic Cursor stores: the global state.vscdb plus the per-workspace index, in the shapes cursor.py reads."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, List, Optional
from urllib.parse import quote

WINDOW = 200_000
MODEL = "claude-4.5-sonnet"
SECRETS = {
    "anthropic": "sk-ant-api03-" + "A" * 40,
    "github": "ghp_" + "b" * 36,
    "aws": "AKIA" + "ABCDEFGHIJKLMNOP",
    "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJhbGljZSJ9.c2lnbmF0dXJlMTIzNDU2Nzg5",
    "path": "/Users/alice/secret-project/x.py",
}
RATE_LIMIT_MESSAGE = "Rate limit exceeded: 429 Too Many Requests"
BASE_MS = 1_767_600_000_000
PAD_ROW = 512 * 1024          # one pad bubble: under the adapter's per-row cap, so it is read, not skipped
SHELL = "run_terminal_command_v2"
COMPOSER = "composerData:"

KV_SQL = "CREATE TABLE IF NOT EXISTS cursorDiskKV (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)"
ITEM_SQL = "CREATE TABLE IF NOT EXISTS ItemTable (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)"


def store_root(home) -> Path:
    """The value to give CURSOR_DATA_DIR: the directory that holds `User/`."""
    return Path(home) / ".config" / "Cursor"


def global_db(home) -> Path:
    return store_root(home) / "User" / "globalStorage" / "state.vscdb"


def workspace_dir(home, cwd: str) -> Path:
    return store_root(home) / "User" / "workspaceStorage" / hashlib.md5(cwd.encode()).hexdigest()


def _iso(i: int) -> str:
    return datetime.fromtimestamp(BASE_MS / 1000.0 + i, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _bubble(kind: int, text: str = "", **extra) -> dict:
    b = {"_v": 2, "type": kind, "text": text, "richText": "", "tokenCount": {"inputTokens": 0, "outputTokens": 0}}
    if kind == 2:
        b["modelInfo"] = {"modelName": MODEL}
    b.update(extra)
    return b


def user(text: str) -> dict:
    return _bubble(1, text)


def assistant(text: str, tokens: Optional[int] = None) -> dict:
    b = _bubble(2, text)
    if tokens:
        out = min(300, tokens)
        b["tokenCount"] = {"inputTokens": tokens - out, "outputTokens": out}
    return b


def _tool(name: str, call: str, status: str, args: dict, result: object = "", error: str = "") -> dict:
    tool = {"tool": 15, "toolCallId": call, "status": status, "name": name,
            "rawArgs": json.dumps(args), "params": json.dumps(args),
            "result": result if isinstance(result, str) else json.dumps(result)}
    if error:
        tool["error"] = error
    return _bubble(2, "", capabilityType=15, toolFormerData=tool)


def command(call: str, cmd: str, output: str, code: int = 0) -> dict:
    return _tool(SHELL, call, "completed", {"command": cmd, "cwd": "/work"}, {"output": output, "exitCodeV2": code})


def failed_command(call: str, cmd: str, error: str) -> dict:
    return _tool("run_terminal_cmd", call, "error", {"command": cmd}, "", error)


def edit(call: str, path: str, name: str = "edit_file_v2") -> dict:
    key = {"edit_file_v2": "relativeWorkspacePath", "search_replace": "file_path"}.get(name, "file_path")
    return _tool(name, call, "completed", {key: path, "contents": "x"}, {"ok": True})


def failure(message: str) -> dict:
    return _bubble(2, "", errorDetails={"error": "ERROR_UNKNOWN", "details": {"title": "Error", "detail": message}})


def _pad(i: int) -> dict:
    return _tool("read_file_v2", "pad-%d" % i, "completed", {"targetFile": "/home/alice/big.log"},
                 {"contents": "lorem ipsum dolor sit amet " * (PAD_ROW // 27)})


def _usage(pct: float) -> int:
    return max(1, int(round(pct / 100.0 * WINDOW)))


def _conversation(s: dict, pct: float, rate_limited: bool, pad_bytes: int) -> Iterator[dict]:
    fail_out = "FAILED tests/test_login.py::test_token - AssertionError: bad token Bearer %s" % s["jwt"]
    yield user("Fix the failing login tests. My key is %s and AWS id %s" % (s["anthropic"], s["aws"]))
    yield user("<user_info>OS: darwin. Shell: zsh.</user_info>")
    yield assistant("I'll run the tests first.")
    yield command("c1", "pytest -q", fail_out, code=1)
    yield failed_command("c2", "npm run build", "spawn npm ENOENT\nstack...")
    for i in range(pad_bytes // PAD_ROW):
        yield _pad(i)
    yield user("Also rename the helper in src/auth.py and keep the API stable")
    yield assistant("Renamed the helper and checked the tree.")
    yield edit("c3", s["path"])
    yield edit("c4", "/Users/alice/work/proj/src/auth.py", "search_replace")
    yield command("c5", "git status --short", " M src/auth.py\n token=%s" % s["github"])
    yield user("Now run the tests again and show me the result")
    yield assistant("All tests pass now.", tokens=_usage(pct))
    if rate_limited:
        yield failure(RATE_LIMIT_MESSAGE)


def _render(turns: list) -> Iterator[dict]:
    """One bubble per turn, a stream of them for a `pad` turn; nothing is built whole."""
    n = 0
    for t in turns:
        n += 1
        if "user" in t:
            yield user(t["user"])
        elif "assistant" in t:
            yield assistant(t["assistant"])
        elif "cmd" in t:
            ok = t.get("ok")
            yield command("t%d" % n, t["cmd"], t.get("output", ""), 0 if ok is not False else 1)
        elif "edit" in t:
            yield edit("t%d" % n, t["edit"])
        elif "error" in t:
            yield failure(t["error"])
        elif "pad" in t:
            for i in range(max(0, int(t["pad"])) // PAD_ROW):
                yield _pad(n * 1_000_000 + i)


def _bid(i: int) -> str:
    return "%08d-b0b0-4000-8000-000000000000" % i


def _write(home, cwd: str, sid: str, bubbles: Iterator[dict], *, mtime: Optional[float], name: str = "Fix login",
           flags: Optional[dict] = None, layout: str = "headers", index: str = "workspace",
           composer_extra: Optional[dict] = None) -> Path:
    root = store_root(home)
    path = global_db(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    updated = int((mtime if mtime is not None else BASE_MS / 1000.0 + 60) * 1000)
    db = sqlite3.connect(str(path))
    try:
        db.execute(KV_SQL)
        db.execute(ITEM_SQL)
        headers: List[dict] = []
        inline: List[dict] = []
        for i, b in enumerate(bubbles):
            bid = _bid(i)
            b = dict(b, bubbleId=bid, createdAt=_iso(i))
            headers.append({"bubbleId": bid, "type": b["type"]})
            if layout == "inline":
                inline.append(b)
            else:
                db.execute("INSERT INTO cursorDiskKV VALUES (?, ?)", ("bubbleId:%s:%s" % (sid, bid),
                                                                       json.dumps(b).encode("utf-8")))
            if i % 100 == 99:
                db.commit()
        composer = {"_v": 3, "composerId": sid, "name": name, "createdAt": BASE_MS, "lastUpdatedAt": updated,
                    "unifiedMode": "agent", "status": "completed", "modelConfig": {"modelName": MODEL}}
        composer.update(flags or {})
        composer.update(composer_extra or {})
        if layout == "inline":
            composer["conversation"] = inline
        elif layout == "chunked":
            composer.update(_v=18, fullConversationHeadersOnly=[], headerLog={})
            for n in range(0, len(headers), 50):
                db.execute("INSERT INTO cursorDiskKV VALUES (?, ?)", ("composerConvHeaders:%s:%06d" % (sid, n // 50),
                                                                       json.dumps(headers[n:n + 50]).encode("utf-8")))
        else:
            composer["fullConversationHeadersOnly"] = headers
        db.execute("INSERT INTO cursorDiskKV VALUES (?, ?)", (COMPOSER + sid, json.dumps(composer)))
        entry = {"type": "head", "composerId": sid, "name": name, "createdAt": BASE_MS, "lastUpdatedAt": updated,
                 "unifiedMode": "agent"}
        entry.update(flags or {})
        if index in ("global", "both"):
            row = db.execute("SELECT value FROM ItemTable WHERE key = 'composer.composerHeaders'").fetchone()
            data = json.loads(row[0]) if row else {"allComposers": []}
            head = dict(entry, workspaceIdentifier={"id": hashlib.md5(cwd.encode()).hexdigest(), "uri": {
                "$mid": 1, "fsPath": cwd, "external": "file://" + quote(cwd), "path": cwd, "scheme": "file"}})
            data["allComposers"] = [e for e in data["allComposers"] if e.get("composerId") != sid] + [head]
            db.execute("INSERT INTO ItemTable VALUES (?, ?)", ("composer.composerHeaders", json.dumps(data)))
        db.commit()
    finally:
        db.close()
    if index in ("workspace", "both"):
        _register(root, cwd, entry, mtime)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _register(root: Path, cwd: str, entry: dict, mtime: Optional[float]) -> None:
    d = root / "User" / "workspaceStorage" / hashlib.md5(cwd.encode()).hexdigest()
    d.mkdir(parents=True, exist_ok=True)
    (d / "workspace.json").write_text(json.dumps({"folder": "file://" + quote(cwd)}), encoding="utf-8")
    db = sqlite3.connect(str(d / "state.vscdb"))
    try:
        db.execute(ITEM_SQL)
        row = db.execute("SELECT value FROM ItemTable WHERE key = 'composer.composerData'").fetchone()
        data = json.loads(row[0]) if row else {"allComposers": [], "selectedComposerIds": []}
        data["allComposers"] = [e for e in data["allComposers"] if e.get("composerId") != entry["composerId"]] + [entry]
        db.execute("INSERT INTO ItemTable VALUES (?, ?)", ("composer.composerData", json.dumps(data)))
        db.commit()
    finally:
        db.close()
    if mtime is not None:
        os.utime(d / "state.vscdb", (mtime, mtime))


def write_session(home, cwd: str, *, session_id: str, context_pct: float = 40.0, rate_limited: bool = False,
                  mtime: Optional[float] = None, secrets: bool = True, pad_bytes: int = 0, name: str = "Fix login",
                  subagent: bool = False, archived: bool = False, layout: str = "headers",
                  index: str = "workspace") -> Path:
    """Write one chat under home/.config/Cursor (set CURSOR_DATA_DIR to `store_root(home)`).

    `layout` is "headers" (a bubble row per message, listed in the composer row), "chunked" (newer builds: the
    list is split over `composerConvHeaders:<id>:NNNNNN` rows) or "inline" (older builds: `conversation` in
    the composer row). `index` is how the chat is tied to a folder: "workspace", "global" or "both".
    """
    s = SECRETS if secrets else {k: "REDACTED" for k in SECRETS}
    flags: dict = {}
    if subagent:
        flags["subagentInfo"] = {"parentComposerId": "parent-chat", "subagentTypeName": "explore"}
    if archived:
        flags["isArchived"] = True
    return _write(home, cwd, session_id, _conversation(s, context_pct, rate_limited, pad_bytes), mtime=mtime,
                  name=name, flags=flags, layout=layout, index=index)


def write_turns(home: Path, cwd: str, session_id: str, turns: list, mtime: float, *,
                context_pct: Optional[float] = None, layout: str = "headers") -> Path:
    """Render `turns` in order into one chat the adapter reads back.

    Turns: {"user": str}, {"assistant": str}, {"cmd": str, "ok": bool, "output": str}, {"edit": path},
    {"error": str}, {"pad": n} (about n bytes of successful tool traffic, written as 512 KiB rows one at a
    time). `context_pct` records the chat's context use as the composer row's `tokenCount`. `layout` is as in
    `write_session`.
    """
    extra = {}
    if context_pct is not None:
        used = _usage(context_pct)
        extra = {"tokenCount": {"inputTokens": used - 300, "outputTokens": 300}}
    return _write(home, cwd, session_id, _render(turns), mtime=mtime, composer_extra=extra, layout=layout)
