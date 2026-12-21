"""Generic JSONL transcript reader.

Not registered in ADAPTERS: it has no store to discover. Callers hand it a file with `load_file`.
Records are OpenAI-chat style, {"role": "user"|"assistant"|"tool", "content": str | [{type, text}]},
and optional {"type": "command", "command": str, "exit_code": int, "stderr": str}.
"""
from __future__ import annotations

import os
from typing import Optional

from hcp import tail
from hcp.adapters._common import HOSTILE, error_line, head_goal, text_of, user_text
from hcp.model import Collector, Event, Ref, Session, assistant_event, fold

NAME = "generic"
LABEL = "Generic transcript"


def _command(rec: dict, col: Collector) -> None:
    cmd = rec.get("command")
    if not isinstance(cmd, str):
        return
    code = rec.get("exit_code")
    ok = None
    if isinstance(code, int) and not isinstance(code, bool):
        ok = code == 0
    detail = error_line(rec.get("stderr")) if ok is False else ""
    col.add(Event("command", fold(cmd, 200), ok, detail))


def load_file(path: str, budget: int = tail.DEFAULT_BUDGET, want: Optional[dict] = None) -> Session:
    """One bounded reverse scan of a transcript file. Never raises; an unreadable file gives an empty Session."""
    try:
        mtime = os.stat(path).st_mtime
    except OSError:
        mtime = 0.0
    ref = Ref(NAME, os.path.splitext(os.path.basename(path))[0], path, "", mtime)
    col = Collector(want)
    stats = tail.TailStats()
    last_active = ""
    broke = False
    try:
        for line in tail.reverse_lines(path, budget, stats):
            if col.full():
                broke = True
                break
            rec = tail.parse(line, stats)
            if rec is None:
                continue
            try:
                if not last_active and isinstance(rec.get("timestamp"), str):
                    last_active = rec["timestamp"]
                role = rec.get("role")
                if rec.get("type") == "command":
                    _command(rec, col)
                elif role == "assistant":
                    col.add(assistant_event(text_of(rec.get("content"))))
                elif role == "user":
                    col.add(Event("user", user_text(text_of(rec.get("content")))))
            except HOSTILE:
                stats.bad_json += 1
    except OSError:
        pass
    return Session(
        ref=ref,
        events=col.events(),
        last_active=last_active,
        bytes_scanned=stats.bytes_read,
        truncated=not broke and not stats.exhausted,
        goal=head_goal(path, _head_user) if col.want.get("user") else "",
    )


def _head_user(rec: dict) -> str:
    return user_text(text_of(rec.get("content"))) if rec.get("role") == "user" else ""
