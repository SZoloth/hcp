"""Synthetic Gemini CLI session store: same record shapes as the real one, fake content."""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Optional

WINDOW = 1_048_576
SECRETS = {
    "anthropic": "sk-ant-api03-" + "A" * 40,
    "github": "ghp_" + "b" * 36,
    "aws": "AKIA" + "ABCDEFGHIJKLMNOP",
    "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJhbGljZSJ9.c2lnbmF0dXJlMTIzNDU2Nzg5",
    "path": "/Users/alice/secret-project/x.py",
}
RATE_LIMIT_TEXT = ('[API Error: {"error":{"code":429,"message":"Resource has been exhausted '
                   '(e.g. check quota).","status":"RESOURCE_EXHAUSTED"}}]')
_BASE = datetime(2026, 1, 5, 10, 0, 0, tzinfo=timezone.utc)
_FILLER = "lorem ipsum dolor sit amet consectetur adipiscing elit sed do eiusmod tempor "


def _ts(n: int) -> str:
    return (_BASE + timedelta(seconds=n * 7)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _line(obj: dict) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def project_dir(home: Path, cwd: str, layout: str = "project_root") -> Path:
    name = hashlib.sha256(cwd.encode("utf-8")).hexdigest() if layout == "hash" else "proj-" + os.path.basename(cwd)
    return Path(home) / ".gemini" / "tmp" / name


def _pad(n: int, size: int) -> List[dict]:
    text = (_FILLER * (size // len(_FILLER) + 1))[:size]
    return [{"id": "pad-%d" % i, "timestamp": _ts(i), "type": "info", "content": text} for i in range(n)]


def _shell(n: int, command: str, output: str, status: str, display: str = "") -> dict:
    return {
        "id": "call-%d" % n, "name": "run_shell_command", "args": {"command": command}, "status": status,
        "result": [{"functionResponse": {"id": "call-%d" % n, "name": "run_shell_command",
                                         "response": {"output": output}}}],
        "resultDisplay": display or output, "timestamp": _ts(n),
    }


def _edit(n: int, name: str, key: str, path: str) -> dict:
    return {
        "id": "call-%d" % n, "name": name, "args": {key: path, "content": "x = 1\n"}, "status": "success",
        "result": [{"functionResponse": {"id": "call-%d" % n, "name": name, "response": {"output": "ok"}}}],
        "resultDisplay": "ok", "timestamp": _ts(n),
    }


def _gemini(n: int, text: str, calls: List[dict], inp: int, out: int) -> dict:
    return {
        "id": "m-%d" % n, "timestamp": _ts(n), "type": "gemini", "content": text,
        "thoughts": [{"subject": "Plan", "description": "think about the failing test", "timestamp": _ts(n)}],
        "toolCalls": calls, "model": "gemini-2.5-pro",
        "tokens": {"input": inp, "output": out, "cached": inp // 2, "thoughts": 20, "tool": 0, "total": inp + out + 20},
    }


def _user(n: int, text: object) -> dict:
    return {"id": "m-%d" % n, "timestamp": _ts(n), "type": "user", "content": text}


def write_session(home: Path, cwd: str, *, session_id: str, context_pct: float = 40.0, rate_limited: bool = False,
                  secrets: bool = True, pad_bytes: int = 0, mtime: Optional[float] = None,
                  fmt: str = "jsonl", layout: str = "project_root") -> Path:
    """Write one session under home/.gemini. `fmt` is "jsonl" or "json"; `layout` is "project_root" or "hash"."""
    s = SECRETS if secrets else {k: "REDACTED" for k in SECRETS}
    ctx = max(1, int(round(context_pct / 100.0 * WINDOW)))
    out = 400
    key = s["anthropic"]

    fail_out = ("Command: pytest -q\nDirectory: %s\nOutput: FAILED tests/test_login.py::test_token - "
                "AssertionError: bad token Bearer %s\nError: (none)\nExit Code: 1\nSignal: (none)" % (cwd, s["jwt"]))
    fail_display = "FAILED tests/test_login.py::test_token - AssertionError: bad token"
    g1_final = _gemini(3, "I'll run the tests first.", [_shell(3, "pytest -q", fail_out, "error", fail_display)],
                       9000, out)
    g1_stale = dict(g1_final, toolCalls=[{"id": "call-3", "name": "run_shell_command",
                                          "args": {"command": "pytest -q"}, "status": "executing"}])
    g2 = _gemini(5, "Renamed the helper and checked the tree.", [
        _edit(5, "replace", "file_path", s["path"]),
        _edit(6, "write_file", "absolute_path", cwd + "/src/auth.py"),
        _shell(7, "git status --short", " M src/auth.py\n token=%s" % s["github"], "success"),
    ], 20000, out)
    g3 = _gemini(9, "All tests pass now.", [], max(1, ctx - out - 20), out)

    head = [
        _user(1, "<session_context>You are Gemini CLI. cwd=%s</session_context>" % cwd),
        _user(2, [{"text": "Fix the failing login tests. My key is %s and AWS id %s" % (key, s["aws"])}]),
        {"id": "m-info", "timestamp": _ts(2), "type": "info", "content": "Update available 0.9.0 -> 0.10.0"},
    ]
    mid = [
        _user(4, "Also rename the helper in src/auth.py and keep the API stable"),
        {"id": "m-warn", "timestamp": _ts(4), "type": "warning", "content": "Large context"},
        g2,
        _user(8, "Now run the tests again and show me the result"),
    ]
    tail_msgs = [g3]
    if rate_limited:
        tail_msgs.append({"id": "m-err", "timestamp": _ts(10), "type": "error", "content": RATE_LIMIT_TEXT})

    before: List[dict] = []
    after: List[dict] = []
    if pad_bytes > 0:
        big = pad_bytes >= 2_000_000
        before = _pad(max(1, pad_bytes // (1_100_000 if big else 200_000)), 1_100_000 if big else 200_000)
        after = [dict(p, id="after-%d" % i) for i, p in enumerate(_pad(3, 1_100_000 if big else max(1, pad_bytes // 4)))]

    directory = project_dir(home, cwd, layout)
    chats = directory / "chats"
    chats.mkdir(parents=True, exist_ok=True)
    if layout == "project_root":
        (directory / ".project_root").write_text(cwd + "\n", encoding="utf-8")
    stamp = _BASE.strftime("%Y-%m-%dT%H-%M")
    path = chats / ("session-%s-%s.%s" % (stamp, session_id[:8], fmt))
    header = {"sessionId": session_id, "projectHash": hashlib.sha256(cwd.encode("utf-8")).hexdigest(),
              "startTime": _ts(0), "lastUpdated": _ts(10), "kind": "main"}

    if fmt == "json":
        header["messages"] = head + [g1_final] + before + mid + tail_msgs + after
        path.write_bytes(json.dumps(header, ensure_ascii=False).encode("utf-8"))
    else:
        records = [header] + head + [g1_stale, {"$set": {"messages": [g1_final], "lastUpdated": _ts(3)}}]
        records += before + mid + tail_msgs + after
        path.write_bytes(b"".join(_line(r) for r in records))
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def append(path: Path, *records: dict) -> None:
    with open(path, "ab") as f:
        for r in records:
            f.write(_line(r))
