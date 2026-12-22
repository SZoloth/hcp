"""Roo Code adapter: the VS Code extension's task folders. It has no documented command that takes a prompt."""
from __future__ import annotations

from typing import List, Optional

from hcp import tail
from hcp.adapters._cline_tasks import Store
from hcp.model import Ref, Session

NAME = "roo"
LABEL = "Roo Code"
ENV = ("ROO_DATA_DIR",)      # the extension's storage folder, or its `customStoragePath`
_store = Store(NAME, "rooveterinaryinc.roo-cline", ENV[0])

root, by_id = _store.root, _store.by_id


def discover(cwd: Optional[str] = None, limit: int = 20) -> List[Ref]:
    return _store.discover(cwd, limit)


def load(ref: Ref, budget: int = tail.DEFAULT_BUDGET, want: Optional[dict] = None) -> Session:
    return _store.load(ref, budget, want)


def launch(prompt: str) -> List[str]:
    return []


def resume(session_id: str) -> List[str]:
    return []
