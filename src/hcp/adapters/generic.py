"""Generic JSONL transcript reader, plus the text helpers the Gemini and OpenCode adapters share.

Not registered in ADAPTERS: it has no store to discover. Callers hand it a file with `load_file`.
Records are OpenAI-chat style, {"role": "user"|"assistant"|"tool", "content": str | [{type, text}]},
and optional {"type": "command", "command": str, "exit_code": int, "stderr": str}.
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from typing import Optional

from hcp import tail
from hcp.model import Collector, Event, Ref, Session, env_path, fold

NAME = "generic"
LABEL = "Generic transcript"

USER_NOISE = ("<", "Caveat:", "This session is being continued", "[Request interrupted", "# AGENTS.md instructions")
RATE_LIMIT = re.compile(r"\b429\b|RESOURCE_EXHAUSTED|quota|rate[\s_-]?limit|too many requests", re.I)
TEXT_TYPES = (None, "text", "input_text", "output_text")


def text_of(content: object) -> str:
    """The visible text of a message `content`: a string, a {text} part, or a list of those."""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        content = [content]
    if not isinstance(content, list):
        return ""
    out = []
    for part in content:
        if isinstance(part, str):
            out.append(part)
        elif isinstance(part, dict) and part.get("type") in TEXT_TYPES and isinstance(part.get("text"), str):
            out.append(part["text"])
    return "\n".join(t for t in out if t)


def user_text(text: str) -> str:
    """What the human typed, folded to 280 characters; "" when `text` is empty or harness-injected."""
    t = (text or "").strip()
    if not t or t.startswith(USER_NOISE):
        return ""
    return fold(t, 280)


def first_line(text: object, limit: int = 160) -> str:
    for line in str(text or "").splitlines():
        if line.strip():
            return fold(line, limit)
    return ""


def env_window() -> Optional[int]:
    """HCP_CONTEXT_WINDOW as a positive integer, or None when unset or invalid."""
    raw = env_path("HCP_CONTEXT_WINDOW")
    try:
        n = int(raw) if raw else 0
    except ValueError:
        return None
    return n if n > 0 else None


def iso_ms(ms: object) -> str:
    """Epoch milliseconds as an ISO 8601 UTC string, "" when not a usable number."""
    try:
        dt = datetime.fromtimestamp(float(ms) / 1000.0, timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return ""
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _command(rec: dict, col: Collector) -> None:
    cmd = rec.get("command")
    if not isinstance(cmd, str):
        return
    code = rec.get("exit_code")
    ok = None
    if isinstance(code, int) and not isinstance(code, bool):
        ok = code == 0
    detail = first_line(rec.get("stderr")) if ok is False else ""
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
            if not last_active and isinstance(rec.get("timestamp"), str):
                last_active = rec["timestamp"]
            role = rec.get("role")
            if rec.get("type") == "command":
                _command(rec, col)
            elif role == "assistant":
                col.add(Event("assistant", fold(text_of(rec.get("content")), 280)))
            elif role == "user":
                col.add(Event("user", user_text(text_of(rec.get("content")))))
    except OSError:
        pass
    return Session(
        ref=ref,
        events=col.events(),
        last_active=last_active,
        bytes_scanned=stats.bytes_read,
        truncated=not broke and not stats.exhausted,
    )
