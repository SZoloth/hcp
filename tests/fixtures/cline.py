"""Synthetic Cline and Roo Code task folders, with native tool calls or the older XML ones."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import List, Optional

from tests.fixtures import _story as st


def store_root(home) -> Path:
    return Path(home) / ".cline" / "data"


def details(cwd: str) -> dict:
    return {"type": "text", "text": "<environment_details>\n# Current Working Directory (%s) Files\napp.py\nSECRET-THOUGHT\n</environment_details>" % cwd}


def text(value: str) -> dict:
    return {"type": "text", "text": value}


def user(*parts: dict) -> dict:
    return {"role": "user", "content": list(parts)}


def reply(said: str, *calls) -> dict:
    return {"role": "assistant", "content": [text("<thinking>SECRET-THOUGHT</thinking>" + said)]
            + [{"type": "tool_use", "id": i, "name": n, "input": a} for i, n, a in calls]}


def result(call_id: str, body: str, failed: bool = False) -> dict:
    return dict({"type": "tool_result", "tool_use_id": call_id, "content": [text(body)]}, **({"is_error": True} if failed else {}))


FAILED = "Command executed.\nExit code: 1\nOutput:\n" + st.FAILED_OUTPUT
PASSED = "Command executed.\nExit code: 0\nOutput:\n" + st.PASSED_OUTPUT


def native(cwd: str) -> List[dict]:
    return [
        user(text("<task>\n%s\n</task>" % st.GOAL), details(cwd)),
        reply(st.PLAN, ("t1", "execute_command", {"command": st.FAILED_COMMAND})),
        user(result("t1", FAILED), details(cwd)),
        reply("", ("t2", "attempt_completion", {"result": st.PLAN})),
        user(result("t2", "The user has provided feedback on the results.\n<feedback>\n%s\n</feedback>" % st.SECOND)),
        reply(st.MIDDLE, ("t3", "replace_in_file", {"path": st.EDITED, "diff": "x"}), ("t4", "execute_command", {"command": st.PASSED_COMMAND})),
        user(result("t3", "The content was successfully saved."), result("t4", PASSED)),
        reply("", ("t5", "attempt_completion", {"result": st.MIDDLE})),
        user(result("t5", "<user_message>\n%s\n</user_message>" % st.THIRD)),
        reply("", ("t6", "attempt_completion", {"result": st.LAST})),
    ]


def xml(cwd: str) -> List[dict]:
    """The same session from a model without native tool calls."""
    def call(said: str, tool: str, **args) -> dict:
        body = "".join("<%s>%s</%s>\n" % (k, v, k) for k, v in args.items())
        return {"role": "assistant", "content": [text("<thinking>SECRET-THOUGHT</thinking>%s\n<%s>\n%s</%s>" % (said, tool, body, tool))]}

    return [
        user(text("<task>\n%s\n</task>" % st.GOAL), details(cwd)),
        call(st.PLAN, "execute_command", command=st.FAILED_COMMAND),
        user(text("[execute_command for '%s'] Result:" % st.FAILED_COMMAND), text(FAILED), details(cwd)),
        call("", "attempt_completion", result=st.PLAN),
        user(text("[attempt_completion] Result:"), text("<user_message>\n%s\n</user_message>" % st.SECOND)),
        call(st.MIDDLE, "replace_in_file", path=st.EDITED, diff="x"),
        user(text("[replace_in_file for '%s'] Result:" % st.EDITED), text("The content was successfully saved.")),
        call("", "execute_command", command=st.PASSED_COMMAND),
        user(text("[execute_command for '%s'] Result:" % st.PASSED_COMMAND), text(PASSED)),
        call("", "attempt_completion", result=st.MIDDLE),
        user(text("[attempt_completion] Result:"), text("<user_message>\n%s\n</user_message>" % st.THIRD)),
        call("", "attempt_completion", result=st.LAST),
    ]


def ui(context_pct: float = 40.0, rate_limited: bool = False) -> List[dict]:
    used = st.used(context_pct)
    out = [{"ts": st.BASE_S * 1000, "type": "say", "say": "task", "text": st.GOAL},
           {"ts": (st.BASE_S + 60) * 1000, "type": "say", "say": "api_req_started",
            "text": json.dumps({"request": "x", "tokensIn": used - 500, "tokensOut": 200, "cacheWrites": 100, "cacheReads": 200})}]
    if rate_limited:
        out.append({"ts": (st.BASE_S + 90) * 1000, "type": "ask", "ask": "api_req_failed", "text": st.RATE_LIMIT_TEXT})
    return out


def write_task(base, session_id: str, msgs: List[dict], sidebar: List[dict], mtime: Optional[float] = None) -> Path:
    folder = Path(base) / "tasks" / session_id
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "ui_messages.json").write_text(json.dumps(sidebar), encoding="utf-8")
    path = folder / "api_conversation_history.json"
    path.write_text(json.dumps(msgs), encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def write_session(home, cwd: str, *, session_id: str, context_pct: float = 40.0, rate_limited: bool = False,
                  mtime: Optional[float] = None, form: str = "native", indexed: bool = True) -> Path:
    base = store_root(home)
    path = write_task(base, session_id, (native if form == "native" else xml)(cwd), ui(context_pct, rate_limited), mtime)
    if indexed:
        (base / "state").mkdir(exist_ok=True)
        (base / "state" / "taskHistory.json").write_text(json.dumps(
            [{"id": session_id, "ts": 1, "task": "x", "modelId": st.MODEL, "cwdOnTaskInitialization": cwd}]), encoding="utf-8")
    return path
