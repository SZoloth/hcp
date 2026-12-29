"""The session behind the handoff at the top of README.md: a real bug, a fix that was reverted, and a limit mid-task, after an edit."""
from __future__ import annotations

from pathlib import Path

from tests.fixtures.claude_code import _Rec, line, slug, text_block, tool_id

SESSION_ID = "7c1f0d52-3b8e-4c55-9a61-2f4f0f6f8f10"
FAILED = "FAILED tests/test_checkout.py::test_refresh - 2 charges, expected 1"


def write_session(home, cwd: str, session_id: str = SESSION_ID) -> Path:
    r = _Rec(cwd, session_id)
    recs = [r.user("Checkout charges twice when a customer refreshes. Fix it and add a test.")]
    run = r.tool("Bash", {"command": "pytest tests/test_checkout.py"}, 90_000)
    recs += [run, r.result(tool_id(run), "Exit code 1\n" + FAILED, True)]
    recs.append(r.assistant([text_block("I tried a unique index on cart_id, but it broke guest checkout, so I reverted it. "
                                        "I suspect the webhook retry.")], 120_000))
    recs.append(r.user("Leave the signature check alone."))
    recs.append(r.assistant([text_block("The signature check stays as it is. Next I'll add an idempotency key in "
                                        "billing/charge.py.")], 164_000))
    edit = r.tool("Edit", {"file_path": cwd + "/billing/charge.py", "old_string": "charge(cart)", "new_string": "charge(cart, key)"}, 164_000)
    again = r.tool("Bash", {"command": "pytest tests/test_checkout.py", "description": "Run the checkout tests"}, 164_000)
    recs += [edit, r.result(tool_id(edit), "The file has been updated."), again, r.result(tool_id(again), "14 passed in 2.31s")]
    limit = r.api_error("rate_limit", "You've hit your session limit · resets 5pm (UTC)")
    del limit["timestamp"]   # as in claude_code.write_session: the limit is live whenever the fixture runs
    path = Path(home) / ".claude" / "projects" / slug(cwd) / (session_id + ".jsonl")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"".join(line(x) for x in recs + [limit]))
    return path
