"""Synthetic Codex CLI session store: same record shapes as real rollouts, fake content."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Optional

WINDOW = 272_000
RESET_EPOCH = 1_767_700_000
SECRETS = {
    "anthropic": "sk-ant-api03-" + "A" * 40,
    "github": "ghp_" + "b" * 36,
    "aws": "AKIA" + "ABCDEFGHIJKLMNOP",
    "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJhbGljZSJ9.c2lnbmF0dXJlMTIzNDU2Nzg5",
    "path": "/Users/alice/secret-project/x.py",
}
_BASE = datetime(2026, 1, 5, 10, 0, 0, tzinfo=timezone.utc)
_FILLER = "lorem ipsum dolor sit amet consectetur adipiscing elit sed do eiusmod tempor "


def line(obj: dict) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def append(path: Path, *records: dict) -> None:
    with open(path, "ab") as f:
        for r in records:
            f.write(line(r))


def _filler(n: int) -> str:
    return (_FILLER * (n // len(_FILLER) + 1))[:n]


class _Rec:
    def __init__(self, session_id: str):
        self.sid, self.n = session_id, 0

    def _wrap(self, kind: str, payload: dict) -> dict:
        self.n += 1
        ts = (_BASE + timedelta(seconds=self.n * 7)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        return {"timestamp": ts, "type": kind, "payload": payload}

    def message(self, role: str, text: str) -> dict:
        kind = "output_text" if role == "assistant" else "input_text"
        return self._wrap("response_item", {"type": "message", "role": role, "content": [{"type": kind, "text": text}]})

    def call(self, name: str, args: dict, call_id: str) -> dict:
        return self._wrap("response_item", {"type": "function_call", "name": name,
                                            "arguments": json.dumps(args), "call_id": call_id})

    def custom(self, name: str, text: str, call_id: str) -> dict:
        return self._wrap("response_item", {"type": "custom_tool_call", "name": name, "input": text,
                                            "call_id": call_id, "status": "completed"})

    def output(self, call_id: str, output, custom: bool = False) -> dict:
        kind = "custom_tool_call_output" if custom else "function_call_output"
        return self._wrap("response_item", {"type": kind, "call_id": call_id, "output": output})

    def tokens(self, total: int, primary: float, secondary: float = 30.0, reached: Optional[str] = None) -> dict:
        usage = {"input_tokens": max(0, total - 200), "cached_input_tokens": total // 2,
                 "output_tokens": min(200, total), "reasoning_output_tokens": 0, "total_tokens": total}
        rl = {"primary": {"used_percent": primary, "window_minutes": 300, "resets_at": RESET_EPOCH},
              "secondary": {"used_percent": secondary, "window_minutes": 10080, "resets_at": RESET_EPOCH + 86400},
              "rate_limit_reached_type": reached}
        return self._wrap("event_msg", {"type": "token_count",
                                        "info": {"total_token_usage": usage, "last_token_usage": usage,
                                                 "model_context_window": WINDOW},
                                        "rate_limits": rl})

    def event(self, kind: str, **fields) -> dict:
        return self._wrap("event_msg", dict(type=kind, **fields))

    def context(self, model: str = "gpt-5.1-codex") -> dict:
        return self._wrap("turn_context", {"cwd": "/Users/alice/secret-project", "model": model})


def shell_output(code: int, body: str) -> str:
    return "Exit code: %d\nWall time: 0.4 seconds\nOutput:\n%s" % (code, body)


def write_session(home: Path, cwd: str, *, session_id: str, context_pct: float = 40.0,
                  rate_limited: bool = False, secrets: bool = True, pad_bytes: int = 0,
                  mtime: Optional[float] = None) -> Path:
    s = SECRETS if secrets else {k: "[redacted-fixture]" for k in SECRETS}
    bearer = "Bearer " + s["jwt"]
    r = _Rec(session_id)
    total = int(round(WINDOW * context_pct / 100.0))
    meta_ts = _BASE.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    meta = {"timestamp": meta_ts, "type": "session_meta", "payload": {
        "id": session_id, "timestamp": meta_ts, "cwd": cwd, "originator": "codex_cli_rs",
        "cli_version": "0.58.0", "source": "cli", "model_provider": "openai",
        "git": {"commit_hash": "0" * 40, "branch": "feature/login-fix"},
        "base_instructions": {"text": _filler(24_000)}}}

    recs: List[dict] = [
        r.message("developer", "<permissions instructions>sandbox: workspace-write</permissions instructions>"),
        r.message("user", "# AGENTS.md instructions for %s\n\n<INSTRUCTIONS>be careful</INSTRUCTIONS>" % cwd),
        r.message("user", "<environment_context>\n  <cwd>%s</cwd>\n</environment_context>" % cwd),
        r.message("user", "Please fix the failing login test in %s. My token is %s and the key is %s."
                  % (s["path"], s["anthropic"], s["github"])),
        r.context(),
        r.message("assistant", "I'll run the failing test first to see the error."),
        r.call("shell", {"command": ["bash", "-lc", "pytest -x tests/test_login.py"], "workdir": cwd}, "call_1"),
        r.output("call_1", shell_output(1, "FAILED tests/test_login.py::test_login - AssertionError: token %s rejected "
                                           "for %s\nAWS_KEY=%s" % (s["github"], bearer, s["aws"]))),
        r.custom("apply_patch", "*** Begin Patch\n*** Update File: %s\n@@\n-a\n+b\n*** End Patch" % s["path"], "call_2"),
        r.output("call_2", json.dumps({"output": "Success. Updated the following files:\nM x.py\n",
                                       "metadata": {"exit_code": 0, "duration_seconds": 0.0}}), custom=True),
        r.tokens(30_000, 12.0),
        r.message("user", "Also add a regression test please"),
        r.custom("apply_patch", "*** Begin Patch\n*** Add File: /Users/alice/secret-project/tests/test_regression.py\n"
                                "+def test_it():\n+    assert True\n*** End Patch", "call_3"),
        r.output("call_3", "Exit code: 0\nWall time: 0.0 seconds\nOutput:\nSuccess. Updated the following files:\nA t.py\n",
                 custom=True),
        r.call("exec_command", {"cmd": "pytest -q", "workdir": cwd}, "call_4"),
        r.output("call_4", "Chunk ID: ab12\nWall time: 0.3 seconds\nProcess exited with code 0\nOutput:\n2 passed"),
        r.custom("exec", 'const r = await tools.exec_command({cmd: "git status --short", workdir: "%s"});\ntext(r);' % cwd,
                 "call_5"),
        r.output("call_5", [{"type": "input_text", "text": "Process exited with code 0\nOutput:\n M x.py"}], custom=True),
        r.message("user", "Why did the header say %s earlier? Do not leak it." % bearer),
        r.message("assistant", "The header was a stale fixture value; it is now removed."),
        r.tokens(60_000, 14.0),
    ]
    lead = b"".join(line(x) for x in recs)

    noise, i, left = [], 0, pad_bytes
    sizes = [200_000, 1_200_000, 60_000, 700_000]
    while left > 0:
        n = min(sizes[i % len(sizes)], left)
        left -= n
        noise.append(r.output("call_pad_%d" % i, _filler(n)) if i % 2 == 0 else
                     r._wrap("event_msg", {"type": "exec_command_output_delta", "chunk": _filler(n)}))
        i += 1

    final: List[dict] = [
        r.context(),
        r.message("user", "Great. Run the linter and summarize what changed."),
        r.call("shell", {"command": ["ruff", "check", "."]}, "call_6"),
        r.output("call_6", shell_output(0, "All checks passed!")),
        r.message("assistant", "Lint is clean. I fixed the token check in x.py and added a regression test."),
    ]
    if rate_limited:
        final.append(r.tokens(total, 100.0, reached="primary"))
    else:
        final.append(r.tokens(total, 35.0))
    final.append(r.event("task_complete", last_agent_message="Lint is clean. I fixed the token check in x.py and "
                                                              "added a regression test."))
    trailing = b""
    if pad_bytes:
        trailing = b"".join(line(r._wrap("event_msg", {"type": "exec_command_output_delta", "chunk": _filler(n)}))
                            for n in (1_100_000, 300_000, 80_000))

    when = datetime.fromtimestamp(mtime, timezone.utc) if mtime is not None else _BASE
    name = "rollout-%s-%s.jsonl" % (when.strftime("%Y-%m-%dT%H-%M-%S"), session_id)
    path = Path(home) / ".codex" / "sessions" / when.strftime("%Y") / when.strftime("%m") / when.strftime("%d") / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(line(meta) + lead + b"".join(line(x) for x in noise) + b"".join(line(x) for x in final) + trailing)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path
