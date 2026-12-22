"""A synthetic .aider.chat.history.md, laid out the way aider 0.86 writes one: Aider ends its own lines with two spaces."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from tests.fixtures import _story as st


def ask(text: str) -> str:
    return "\n" + "".join("#### %s  \n" % ln for ln in text.splitlines())


def note(*lines: str) -> str:
    return "".join("> %s  \n" % ln for ln in lines)


def start(when: str = "2026-01-05 10:00:00") -> str:
    return "\n# aider chat started at %s\n\n" % when


def body(context_pct: float = 40.0, rate_limited: bool = False) -> str:
    out = note("Aider v0.86.1", "Main model: %s with diff edit format" % st.MODEL, "Git repo: .git with 12 files")
    out += ask(st.GOAL) + "\n%s\n\n" % st.PLAN
    out += ask("/test " + st.FAILED_COMMAND) + note(*st.FAILED_OUTPUT.splitlines()) + note("Added 2 lines of output to the chat.")
    out += ask(st.SECOND) + "\n%s\n\n%s\n```python\n<<<<<<< SEARCH\nx\n=======\ny\n>>>>>>> REPLACE\n```\n\n" % (st.MIDDLE, st.EDITED)
    out += note("Tokens: 20k sent, 200 received. Cost: $0.01 message, $0.02 session.", "Applied edit to " + st.EDITED)
    out += ask("/run " + st.PASSED_COMMAND)
    out += ask(st.THIRD) + "\n%s\n\n" % st.LAST
    out += note("Tokens: %.1fk sent, 0 received. Cost: $0.01 message, $0.03 session." % (st.used(context_pct) / 1000.0))
    return out + (note("litellm.RateLimitError: " + st.RATE_LIMIT_TEXT) if rate_limited else "")


def write_session(home, cwd: str, *, session_id: str = "", context_pct: float = 40.0, rate_limited: bool = False,
                  mtime: Optional[float] = None, text: Optional[str] = None) -> Path:
    """The id is not stored in the file: hcp derives it from the path and the start time."""
    path = Path(cwd) / ".aider.chat.history.md"
    path.write_text(start() + body(context_pct, rate_limited) if text is None else text, encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path
