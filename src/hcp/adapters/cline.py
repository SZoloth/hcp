"""Cline adapter: the VS Code extension's task folders, and ~/.cline/data, where its command line version keeps the same layout."""
from __future__ import annotations

from typing import List, Optional

from hcp import tail
from hcp.adapters._cline_tasks import Store
from hcp.model import Ref, Session

NAME = "cline"
LABEL = "Cline"
ENV = ("CLINE_DATA_DIR",)
_store = Store(NAME, "saoudrizwan.claude-dev", ENV[0], ".cline/data")

root, by_id = _store.root, _store.by_id


def discover(cwd: Optional[str] = None, limit: int = 20) -> List[Ref]:
    return _store.discover(cwd, limit)


def load(ref: Ref, budget: int = tail.DEFAULT_BUDGET, want: Optional[dict] = None) -> Session:
    return _store.load(ref, budget, want)


def launch(prompt: str) -> List[str]:
    return ["cline", "-i", prompt]     # without -i, Cline runs the prompt once and approves every tool call itself


def resume(session_id: str) -> List[str]:
    return []   # `cline --id` takes a session of the command line version, not a task of the extension
