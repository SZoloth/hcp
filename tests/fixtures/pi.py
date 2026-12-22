"""Synthetic Pi session files: a header line, then a tree of entries linked by parentId."""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import List, Optional

from tests.fixtures import _story as st


def message(role: str, content, **extra) -> dict:
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    return {"type": "message", "message": dict({"role": role, "content": content}, **extra)}


def reply(text: str, *calls, tokens: int = 1000) -> dict:
    content = [{"type": "thinking", "thinking": "SECRET-THOUGHT"}, {"type": "text", "text": text}]
    content += [{"type": "toolCall", "id": i, "name": n, "arguments": a} for i, n, a in calls]
    return message("assistant", content, model=st.MODEL, provider="anthropic", stopReason="toolUse" if calls else "stop",
                   usage={"input": tokens - 300, "output": 100, "cacheRead": 200, "cacheWrite": 0, "totalTokens": tokens})


def result(call_id: str, tool: str, text: str, failed: bool = False) -> dict:
    return message("toolResult", text, toolCallId=call_id, toolName=tool, isError=failed)


def entries(context_pct: float = 40.0, rate_limited: bool = False) -> List[dict]:
    out = [
        message("user", st.GOAL),
        reply(st.PLAN, ("c1", "bash", {"command": st.FAILED_COMMAND}), tokens=9000),
        result("c1", "bash", st.FAILED_OUTPUT + "\n\nCommand exited with code 1", True),
        message("user", st.SECOND),
        reply(st.MIDDLE, ("c2", "edit", {"path": st.EDITED, "edits": []}), ("c3", "bash", {"command": st.PASSED_COMMAND}), tokens=20000),
        result("c2", "edit", "ok"),
        result("c3", "bash", st.PASSED_OUTPUT),
        message("user", st.THIRD),
        reply(st.LAST, tokens=st.used(context_pct)),
    ]
    if rate_limited:
        out.append(message("assistant", [], model=st.MODEL, stopReason="error", errorMessage=st.RATE_LIMIT_TEXT,
                           timestamp=(st.BASE_S + 90) * 1000))
    return out


def link(recs: List[dict], prefix: str = "e", parent: Optional[str] = None) -> List[dict]:
    """`recs` as one branch below `parent`."""
    out = []
    for i, r in enumerate(recs):
        rid = "%s%07d" % (prefix, i)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(st.BASE_S + i * 7))
        out.append(dict(r, id=rid, parentId=parent, timestamp=stamp))
        parent = rid
    return out


def write_session(home, cwd: str, *, session_id: str, context_pct: float = 40.0, rate_limited: bool = False,
                  mtime: Optional[float] = None, recs: Optional[List[dict]] = None) -> Path:
    folder = Path(home) / ".pi" / "agent" / "sessions" / ("--%s--" % re.sub(r"[/\\:]", "-", cwd.lstrip("/")))
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / ("2026-01-05T10-00-00-000Z_%s.jsonl" % session_id)
    header = {"type": "session", "version": 3, "id": session_id, "timestamp": "2026-01-05T10:00:00.000Z", "cwd": cwd}
    rows = [header] + (link(entries(context_pct, rate_limited)) if recs is None else recs)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path
