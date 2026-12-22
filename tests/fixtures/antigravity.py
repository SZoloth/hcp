"""Synthetic Antigravity CLI store: brain/<id>/.system_generated/logs/transcript.jsonl plus the optional indexes."""
from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from typing import List, Optional

from tests.fixtures import _story as st


def store_root(home) -> Path:
    return Path(home) / ".gemini" / "antigravity-cli"


def transcript(home, session_id: str) -> Path:
    return store_root(home) / "brain" / session_id / ".system_generated" / "logs" / "transcript.jsonl"


def row(step: int, source: str, kind: str, content: str = "", **extra) -> dict:
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(st.BASE_S + step * 7))
    return dict({"step_index": step, "source": source, "type": kind, "status": "DONE", "created_at": stamp, "content": content}, **extra)


def ask(step: int, text: str, meta: str = "") -> dict:
    return row(step, "USER_EXPLICIT", "USER_INPUT",
               "<USER_REQUEST>\n%s\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nThe current local time is: 2026-01-05.%s\n</ADDITIONAL_METADATA>" % (text, meta))


def plan(step: int, text: str, *calls, tokens: int = 0) -> dict:
    """A model step. Arguments are JSON text whose values are JSON text again, as the compact transcript has them."""
    extra = {"input_tokens": tokens - 500, "cache_read_tokens": 300, "output_tokens": 200} if tokens else {}
    return row(step, "MODEL", "PLANNER_RESPONSE", text, model=st.MODEL, thinking="thinking about SECRET-THOUGHT",
               tool_calls=[{"name": n, "args": json.dumps({k: json.dumps(v) for k, v in a.items()})} for n, a in calls], **extra)


def result(step: int, kind: str, body: str, **extra) -> dict:
    return row(step, "MODEL", kind, "Created At: 2026-01-05T10:00:00Z\nCompleted At: 2026-01-05T10:00:01Z\n" + body, **extra)


def records(cwd: str, context_pct: float = 40.0, rate_limited: bool = False, workspace_line: bool = False) -> List[dict]:
    out = [
        ask(0, st.GOAL, "\nWorkspace: %s" % cwd if workspace_line else ""),
        row(1, "SYSTEM", "CONVERSATION_HISTORY"),
        plan(2, st.PLAN, ("run_command", {"CommandLine": st.FAILED_COMMAND, "Cwd": cwd}), tokens=9000),
        result(3, "RUN_COMMAND", "The command failed with exit code: 1\nOutput:\n" + st.FAILED_OUTPUT),
        ask(4, st.SECOND),
        plan(5, st.MIDDLE, ("replace_file_content", {"TargetFile": os.path.join(cwd, st.EDITED)}),
             ("run_command", {"CommandLine": st.PASSED_COMMAND, "Cwd": cwd}), tokens=20000),
        result(6, "CODE_ACTION", "The following changes were made"),
        result(7, "RUN_COMMAND", "The command completed successfully.\nOutput:\n" + st.PASSED_OUTPUT),
        ask(8, st.THIRD),
        plan(9, st.LAST, tokens=st.used(context_pct)),
    ]
    if rate_limited:
        out.append(row(10, "SYSTEM", "ERROR_MESSAGE", status="ERROR", error=st.RATE_LIMIT_TEXT))
    return out


def write_records(home, session_id: str, recs: List[dict], mtime: Optional[float] = None) -> Path:
    path = transcript(home, session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in recs), encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def index(home, session_id: str, cwd: str, parent: str = "") -> Path:
    path = store_root(home) / "conversation_summaries.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(path))
    db.execute("CREATE TABLE IF NOT EXISTS conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT, workspace_uris TEXT, "
               "last_modified_time TEXT, parent_conversation_id TEXT)")
    db.execute("INSERT OR REPLACE INTO conversation_summaries VALUES (?,?,?,?,?)",
               (session_id, "t", json.dumps([Path(cwd).as_uri()]), "2026-01-05", parent))
    db.commit()
    db.close()
    return path


def write_session(home, cwd: str, *, session_id: str, context_pct: float = 40.0, rate_limited: bool = False,
                  mtime: Optional[float] = None, indexed: bool = True) -> Path:
    if indexed:
        index(home, session_id, cwd)
    return write_records(home, session_id, records(cwd, context_pct, rate_limited), mtime)
