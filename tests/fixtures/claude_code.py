"""Synthetic Claude Code session store: same record shapes as the real one, fake content."""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Optional

WINDOW = 200_000
SECRETS = {
    "anthropic": "sk-ant-api03-" + "A" * 40,
    "github": "ghp_" + "b" * 36,
    "aws": "AKIA" + "ABCDEFGHIJKLMNOP",
    "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJhbGljZSJ9.c2lnbmF0dXJlMTIzNDU2Nzg5",
    "path": "/Users/alice/secret-project/x.py",
}
_BASE = datetime(2026, 1, 5, 10, 0, 0, tzinfo=timezone.utc)
_FILLER = "lorem ipsum dolor sit amet consectetur adipiscing elit sed do eiusmod tempor "


def slug(cwd: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", cwd)


def line(obj: dict) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def append(path: Path, *records: dict) -> None:
    with open(path, "ab") as f:
        for r in records:
            f.write(line(r))


class _Rec:
    def __init__(self, cwd: str, session_id: str):
        self.cwd, self.sid, self.n = cwd, session_id, 0

    def _base(self, kind: str) -> dict:
        self.n += 1
        ts = (_BASE + timedelta(seconds=self.n * 7)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        uid = str(uuid.uuid5(uuid.NAMESPACE_URL, "%s/%d" % (self.sid, self.n)))
        return {"parentUuid": None, "isSidechain": False, "userType": "external", "cwd": self.cwd,
                "sessionId": self.sid, "version": "2.0.0", "gitBranch": "feature/login-fix",
                "type": kind, "uuid": uid, "timestamp": ts}

    def user(self, content, **extra) -> dict:
        r = self._base("user")
        r["message"] = {"role": "user", "content": content}
        r.update(extra)
        return r

    def result(self, tool_id: str, text: str, is_error: bool = False) -> dict:
        block = {"type": "tool_result", "tool_use_id": tool_id, "content": text}
        if is_error:
            block["is_error"] = True
        return self.user([block])

    def assistant(self, blocks: list, tokens: int = 0, model: str = "claude-sonnet-4-5") -> dict:
        r = self._base("assistant")
        out = min(300, tokens)
        creation = min(1200, max(0, tokens - out))
        fresh = min(5, max(0, tokens - out - creation))
        r["message"] = {"id": "msg_" + r["uuid"][:12], "type": "message", "role": "assistant", "model": model,
                        "content": blocks, "stop_reason": None,
                        "usage": {"input_tokens": fresh, "cache_creation_input_tokens": creation,
                                  "cache_read_input_tokens": max(0, tokens - out - creation - fresh),
                                  "output_tokens": out}}
        return r

    def tool(self, name: str, inp: dict, tokens: int = 0) -> dict:
        tid = "toolu_%s_%d" % (self.sid[:8], self.n + 1)
        return self.assistant([{"type": "tool_use", "id": tid, "name": name, "input": inp}], tokens)

    def api_error(self, error: str, text: str) -> dict:
        r = self._base("assistant")
        r["isApiErrorMessage"] = True
        r["error"] = error
        r["message"] = {"id": "msg_" + r["uuid"][:12], "type": "message", "role": "assistant",
                        "model": "<synthetic>", "content": [{"type": "text", "text": text}],
                        "usage": {"input_tokens": 0, "output_tokens": 0}}
        return r


def tool_id(rec: dict) -> str:
    return rec["message"]["content"][0]["id"]


def text_block(text: str) -> dict:
    return {"type": "text", "text": text}


def _filler(n: int) -> str:
    return (_FILLER * (n // len(_FILLER) + 1))[:n]


def _noise(rec: _Rec, total: int) -> List[dict]:
    sizes = [200_000, 1_200_000, 60_000, 700_000]
    out, i = [], 0
    while total > 0:
        n = min(sizes[i % len(sizes)], total)
        total -= n
        if i % 2:
            out.append({"type": "attachment", "uuid": str(i), "timestamp": _BASE.isoformat(),
                        "attachment": {"type": "file", "content": _filler(n)}})
        else:
            out.append(rec.result("toolu_unmatched_%d" % i, _filler(n)))
        i += 1
    return out


def write_usage(home: Path, five_hour=None, seven_day=None, age_s: float = 60, account: str = "acct-1",
                signed_in: str = "acct-1", resets_in_s: float = 7200) -> Path:
    """Claude Code's settings file with its saved plan usage (seen in 2.1.354), when CLAUDE_CONFIG_DIR is set."""
    now = time.time()
    ends = datetime.fromtimestamp(now + resets_in_s, timezone.utc).isoformat()
    window = lambda pct: None if pct is None else {"utilization": pct, "resets_at": ends, "limit_dollars": None}  # noqa: E731
    path = Path(home) / ".claude" / ".claude.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "numStartups": 3, "tipsHistory": {"note": 'a \\"cachedUsageUtilization\\": {} inside a string'},
        "oauthAccount": {"accountUuid": signed_in, "emailAddress": "alice@example.com"},
        "cachedUsageUtilization": {"fetchedAtMs": int((now - age_s) * 1000), "accountUuid": account,
                                   "utilization": {"five_hour": window(five_hour), "seven_day": window(seven_day)}},
        "projects": {}}, indent=2))
    return path


def write_session(home: Path, cwd: str, *, session_id: str, context_pct: float = 40.0,
                  rate_limited: bool = False, secrets: bool = True, pad_bytes: int = 0,
                  mtime: Optional[float] = None) -> Path:
    s = SECRETS if secrets else {k: "[redacted-fixture]" for k in SECRETS}
    bearer = "Bearer " + s["jwt"]
    r = _Rec(cwd, session_id)
    tokens = int(round(WINDOW * context_pct / 100.0))
    recs: List[dict] = [{"type": "summary", "summary": "Fix login token handling", "leafUuid": "0" * 8}]

    recs.append(r.user("Caveat: The messages below were generated by the user while running local commands. "
                       "DO NOT respond to these messages or otherwise consider them in your response.", isMeta=True))
    recs.append(r.user("<command-message>review is running…</command-message>\n<command-name>/review</command-name>\n"
                       "<command-args>the auth module</command-args>"))
    recs.append(r.user("<local-command-stdout>review queued</local-command-stdout>"))
    recs.append(r.user("Please fix the failing login test in %s. My token is %s and the key is %s."
                       % (s["path"], s["anthropic"], s["github"])))
    recs.append(r.assistant([{"type": "thinking", "thinking": "internal reasoning that must never surface",
                              "signature": "sig"}], 20_000))
    recs.append(r.assistant([text_block("I'll run the failing test first to see the error.")], 20_500))
    run = r.tool("Bash", {"command": "pytest -x tests/test_login.py", "description": "Run test"}, 21_000)
    recs += [run, r.result(tool_id(run), "Exit code 1\nFAILED tests/test_login.py::test_login - AssertionError: "
                           "token %s rejected for %s\nAWS_KEY=%s\n%s" % (s["github"], bearer, s["aws"], "x" * 40), True)]
    edit = r.tool("Edit", {"file_path": s["path"], "old_string": "a", "new_string": "b"}, 22_000)
    recs += [edit, r.result(tool_id(edit), "The file %s has been updated." % s["path"])]
    recs.append(r.user("Also add a regression test please"))
    recs.append(r.user([{"type": "text", "text": "<system-reminder>\nRemember the todo list.\n</system-reminder>"}]))
    write = r.tool("Write", {"file_path": "/Users/alice/secret-project/tests/test_regression.py",
                             "content": "def test_it():\n    assert True\n"}, 23_000)
    recs += [write, r.result(tool_id(write), "File created successfully")]
    recs.append(r.user("Why did the header say %s earlier? Do not leak it." % bearer))
    recs.append(r.user("This session is being continued from a previous conversation that ran out of context. "
                       "The summary below covers the earlier part.", isCompactSummary=True))
    recs.append(r.assistant([text_block("The header was a stale fixture value; it is now removed.")], 25_000))

    lead = b"".join(line(x) for x in recs)
    noise = b"".join(line(x) for x in _noise(r, pad_bytes))

    final: List[dict] = [r.user("Rerun the login test, then run the linter.")]
    rerun = r.tool("Bash", {"command": "pytest -x tests/test_login.py", "description": "Rerun test"}, tokens)
    final += [rerun, r.result(tool_id(rerun), "Exit code 1\nFAILED tests/test_login.py::test_login - AssertionError: "
                              "assert 1767607200 > 1767607200 (token expires_at is not after now)", True)]
    lint = r.tool("Bash", {"command": "ruff check ."}, tokens)
    final += [lint, r.result(tool_id(lint), "All checks passed!")]
    final.append(r.assistant([text_block("Lint passes, but test_login still fails on the token expiry assertion. "
                                         "Next I'll check the token expiry comparison in x.py.")], tokens))
    if rate_limited:
        final.append(r.api_error("rate_limit", "You've hit your session limit · resets 5pm (UTC)"))
        # The fixture's clock stands at 2026-01-05, long past that 5pm. Without its own time the record counts as
        # written when the file was, so the limit is live in every test run.
        del final[-1]["timestamp"]
    trailing = b""
    if pad_bytes:
        trailing = b"".join(line({"type": "attachment", "uuid": "t%d" % i, "timestamp": _BASE.isoformat(),
                                  "attachment": {"type": "file", "content": _filler(n)}})
                            for i, n in enumerate((1_100_000, 300_000, 80_000)))

    path = Path(home) / ".claude" / "projects" / slug(cwd) / (session_id + ".jsonl")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(lead + noise + b"".join(line(x) for x in final) + trailing)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path
