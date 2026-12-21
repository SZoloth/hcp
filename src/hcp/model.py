"""The data every adapter produces and every consumer reads (HCP Layer 1, SPEC.md section 3)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import List, Optional

# A pressure level, from calm to blocked. Order matters: consumers compare indexes.
LEVELS = ("unknown", "ok", "warn", "critical", "rate_limited")
WARN_PCT = 75.0
CRITICAL_PCT = 90.0

# Event kinds in a normalized session slice, and how many of each a checkpoint keeps (newest first).
WANT = {
    "user": 6,        # what the human asked, harness noise removed
    "assistant": 3,   # what the agent last said
    "command": 12,    # shell commands with outcome
    "edit": 20,       # files the agent wrote
    "error": 4,       # tool or API errors not tied to a command
}


@dataclass(frozen=True)
class Ref:
    """A located session: enough to show it in `status` and to load it. Cheap to produce."""
    harness: str
    session_id: str
    path: str            # transcript file, sqlite db, or session file
    cwd: str             # working directory the session ran in ("" if unknown)
    mtime: float         # last write, seconds since epoch


@dataclass
class Signals:
    """Quota and context pressure read from native records. None means not reported by the store."""
    context_tokens: Optional[int] = None
    context_window: Optional[int] = None
    rate_limited: bool = False
    rate_limit_note: str = ""            # the harness's own words, e.g. "weekly limit · resets 11pm"
    resets_at: Optional[str] = None      # ISO 8601 UTC when the store gives a machine-readable reset
    quota_used_pct: Optional[float] = None  # plan quota used (e.g. a 5-hour or weekly window), 0-100

    @property
    def context_pct(self) -> Optional[float]:
        if not self.context_tokens or not self.context_window:
            return None
        return round(100.0 * self.context_tokens / self.context_window, 1)

    @property
    def headroom_tokens(self) -> Optional[int]:
        if self.context_tokens is None or not self.context_window:
            return None
        return max(0, self.context_window - self.context_tokens)

    def level(self, warn_pct: float = WARN_PCT, critical_pct: float = CRITICAL_PCT) -> str:
        if self.rate_limited:
            return "rate_limited"
        pcts = [p for p in (self.context_pct, self.quota_used_pct) if p is not None]
        if not pcts:
            return "unknown"
        top = max(pcts)
        if top >= critical_pct:
            return "critical"
        if top >= warn_pct:
            return "warn"
        return "ok"


@dataclass(frozen=True)
class Event:
    """One item of a normalized session slice.

    kind=user|assistant: text is what was said.
    kind=command: text is the command line; ok is True/False when the outcome is known; detail is
      the first meaningful error line when it failed.
    kind=edit: text is the file path written.
    kind=error: text is the error message.
    """
    kind: str
    text: str
    ok: Optional[bool] = None
    detail: str = ""


@dataclass
class Session:
    ref: Ref
    signals: Signals = field(default_factory=Signals)
    events: List[Event] = field(default_factory=list)   # chronological, oldest first
    model: str = ""
    branch: str = ""          # git branch the harness recorded, if any
    last_active: str = ""     # ISO 8601 timestamp of the newest record read, "" if unknown
    bytes_scanned: int = 0
    truncated: bool = False   # the scan stopped on its byte budget before the start of the file


class Collector:
    """Gathers events newest-first during a reverse scan and says when every kind is saturated."""

    def __init__(self, want: Optional[dict] = None):
        self.want = dict(WANT if want is None else want)
        self._rev: List[Event] = []
        self._n = {k: 0 for k in self.want}

    def add(self, ev: Event) -> None:
        if not ev.text or self._n.get(ev.kind, 0) >= self.want.get(ev.kind, 0):
            return
        self._n[ev.kind] += 1
        self._rev.append(ev)

    def full(self) -> bool:
        """Every kind is saturated, or the conversation window is: once the oldest kept user ask and
        the kept assistant turns are found, older commands and edits are stale and the scan can stop."""
        done = {k: self._n[k] >= v for k, v in self.want.items()}
        return all(done.values()) or bool(done.get("user") and done.get("assistant", True))

    def events(self) -> List[Event]:
        return list(reversed(self._rev))


def env_path(*names: str) -> Optional[str]:
    """The first set, non-empty environment variable among `names`, read at call time."""
    for n in names:
        v = os.environ.get(n)
        if v:
            return v
    return None


def home() -> str:
    return os.path.expanduser("~")


def fold(text: object, limit: int = 0) -> str:
    """Collapse whitespace; cut to `limit` characters with an ellipsis when limit > 0."""
    s = " ".join(str(text or "").split())
    if limit and len(s) > limit:
        return s[: max(0, limit - 1)].rstrip() + "…"
    return s
