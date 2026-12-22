"""Synthetic Devin CLI store: sessions.db with a message tree and ACP-shaped tool call states."""
from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from typing import List, Optional

from tests.fixtures import _story as st

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, working_directory TEXT, backend_type TEXT, model TEXT, agent_mode TEXT,
  created_at INTEGER, last_activity_at INTEGER, title TEXT, main_chain_id INTEGER, workspace_dirs TEXT, metadata TEXT, hidden INTEGER);
CREATE TABLE IF NOT EXISTS message_nodes (row_id INTEGER PRIMARY KEY, session_id TEXT, node_id INTEGER, parent_node_id INTEGER,
  chat_message TEXT, created_at INTEGER, metadata TEXT);
CREATE TABLE IF NOT EXISTS tool_call_state (session_id TEXT, tool_call_id TEXT, tool_call_json TEXT, tool_call_update_json TEXT);
CREATE TABLE IF NOT EXISTS prompt_history (id INTEGER PRIMARY KEY, content TEXT, timestamp INTEGER, session_id TEXT, is_shell INTEGER);
"""


def store_root(home) -> Path:
    return Path(home) / ".local" / "share" / "devin" / "cli"


def connect(home) -> sqlite3.Connection:
    store_root(home).mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(store_root(home) / "sessions.db"))
    db.executescript(SCHEMA)
    return db


def user(text: str, typed: bool = True) -> dict:
    return {"message_id": "u-%08x" % (hash(text) & 0xffffffff), "role": "user", "content": text, "metadata": {"is_user_input": typed}}


def reply(text: str, *calls, tokens: int = 0) -> dict:
    meta = {"generation_model": st.MODEL}
    if tokens:
        meta["metrics"] = {"input_tokens": tokens - 500, "output_tokens": 200, "cache_read_tokens": 200, "cache_creation_tokens": 100}
    return {"role": "assistant", "content": text, "metadata": meta, "thinking": {"thinking": "SECRET-THOUGHT"},
            "tool_calls": [{"id": i, "name": n, "arguments": a} for i, n, a in calls]}


def tool(call_id: str, text: str) -> dict:
    return {"role": "tool", "tool_call_id": call_id, "content": text}


def messages(context_pct: float = 40.0) -> List[dict]:
    return [
        {"role": "system", "content": "You are Devin."},
        user(st.GOAL),
        reply(st.PLAN, ("c1", "exec", {"command": st.FAILED_COMMAND}), tokens=9000),
        tool("c1", st.FAILED_OUTPUT + "\n\nExit code: 1"),
        user(st.SECOND),
        user("<system_info>rules</system_info> SYNTHETIC", typed=False),
        reply(st.MIDDLE, ("c2", "edit", {"file_path": st.EDITED, "old_string": "a", "new_string": "b"}),
              ("c3", "exec", {"command": st.PASSED_COMMAND}), tokens=20000),
        tool("c2", "ok"),
        tool("c3", st.PASSED_OUTPUT + "\n\nExit code: 0"),
        user(st.THIRD),
        reply(st.LAST, tokens=st.used(context_pct)),
    ]


STATES = {"c1": {"status": "completed", "rawOutput": {"exit_code": 1}}, "c2": {"status": "completed"},
          "c3": {"status": "completed", "rawOutput": {"exit_code": 0}}}


def write_chain(db: sqlite3.Connection, session_id: str, msgs: List[dict], first: int = 1, parent: Optional[int] = None) -> int:
    """Append `msgs` as one branch and return the id of its last node."""
    for i, m in enumerate(msgs):
        node = first + i
        db.execute("INSERT INTO message_nodes (session_id, node_id, parent_node_id, chat_message, created_at) VALUES (?,?,?,?,?)",
                   (session_id, node, parent, json.dumps(m), st.BASE_S + node))
        parent = node
    return parent


def write_session(home, cwd: str, *, session_id: str, context_pct: float = 40.0, rate_limited: bool = False,
                  mtime: Optional[float] = None, msgs: Optional[List[dict]] = None) -> Path:
    """`rate_limited` is accepted for symmetry: no record of a limit is known to exist in this store."""
    db = connect(home)
    leaf = write_chain(db, session_id, messages(context_pct) if msgs is None else msgs)
    when = int(mtime if mtime is not None else time.time())
    db.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
               (session_id, cwd, "cloud", st.MODEL, "normal", st.BASE_S, when, "Fix login", leaf, json.dumps([cwd]), "{}", 0))
    db.executemany("INSERT INTO tool_call_state VALUES (?,?,?,?)", [(session_id, k, "{}", json.dumps(v)) for k, v in STATES.items()])
    db.execute("INSERT INTO prompt_history (content, timestamp, session_id, is_shell) VALUES (?,?,?,0)", (st.GOAL, st.BASE_S, session_id))
    db.commit()
    db.close()
    path = store_root(home) / "sessions.db"
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path
