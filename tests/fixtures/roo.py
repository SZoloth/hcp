"""Synthetic Roo Code task folders: Cline's layout with a history_item.json, and the model named in the context block."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

from tests.fixtures import _story as st
from tests.fixtures import cline


def store_root(home) -> Path:
    return Path(home) / ".config" / "Code" / "User" / "globalStorage" / "rooveterinaryinc.roo-cline"


def write_session(home, cwd: str, *, session_id: str, context_pct: float = 40.0, rate_limited: bool = False,
                  mtime: Optional[float] = None, form: str = "native", indexed: bool = True) -> Path:
    msgs = (cline.native if form == "native" else cline.xml)(cwd)
    msgs.insert(-1, cline.user(cline.text("<environment_details>\n# Current Mode\n<model>%s</model>\n</environment_details>" % st.MODEL)))
    path = cline.write_task(store_root(home), session_id, msgs, cline.ui(context_pct, rate_limited), mtime)
    if indexed:
        (path.parent / "history_item.json").write_text(json.dumps({"id": session_id, "workspace": cwd, "mode": "code"}), encoding="utf-8")
    return path
