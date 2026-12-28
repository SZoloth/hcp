"""The data every adapter produces and every consumer reads (HCP Layer 1, SPEC.md section 3)."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import List, Optional

# A pressure level, from calm to blocked. Order matters: consumers compare indexes.
LEVELS = ("unknown", "ok", "warn", "critical", "rate_limited")
WARN_PCT = 75.0
CRITICAL_PCT = 90.0

# Newest events kept per kind (SPEC section 3.4).
WANT = {"user": 6, "assistant": 24, "command": 12, "edit": 20, "error": 4}
RECENT_REPLIES = 3   # replies that end the scan, and whose suspicions still count; older ones give dead ends only

# A session id that may reach an argv or a filename: no leading "-" or ".", no separators.
SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")

# What no reader sees: C0 and C1 controls that str.split() does not already treat as whitespace, soft hyphens,
# zero-width and bidirectional marks, tag characters and runs of variation selectors (both can spell out text a
# model reads and a person does not), and lone surrogates, which JSON can carry and UTF-8 cannot.
_CONTROL = re.compile("[\x00-\x08\x0e-\x1b\x7f-\x84\x86-\x9f\xad\u061c\u180e\u200b\u200e\u200f\u202a-\u202e\u2060-\u206f"
                      "\ufeff\ufff9-\ufffb\ud800-\udfff\U000e0000-\U000e01ef]|[\ufe00-\ufe0f]{2,}")
_BREAKS = re.compile("[\t-\r\x1c-\x1f\x85\u2028\u2029]+")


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
    rate_limited_at: Optional[str] = None   # ISO 8601 time of the record that says so, when it has one
    quota_current: bool = False   # the quota was read apart from the session and holds now, whatever limit the session last met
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
    kind=note: text is a labelled line from an earlier handoff ("dead end: ..."). Only `relay` makes these.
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
    goal: str = ""            # the session's first human ask, read from the head of the store


class Collector:
    """Gathers events newest-first during a reverse scan and says when every kind is saturated."""

    def __init__(self, want: Optional[dict] = None):
        self.want = dict(WANT if want is None else want)
        self._rev: List[Event] = []
        self._n = {k: 0 for k in self.want}

    def add(self, ev: Event) -> None:
        if not ev.text or self._n.get(ev.kind, 0) >= self.want.get(ev.kind, 0):
            return
        if _CONTROL.search(ev.text) or _CONTROL.search(ev.detail):
            ev = replace(ev, text=_CONTROL.sub("", ev.text), detail=_CONTROL.sub("", ev.detail))
            if not ev.text:
                return
        self._n[ev.kind] += 1
        self._rev.append(ev)

    def wants(self, kind: str) -> bool:
        """Whether an event of `kind` would still be kept, so a caller can skip the work of building one."""
        return self._n.get(kind, 0) < self.want.get(kind, 0)

    def full(self) -> bool:
        """Every kind is saturated, or the conversation window is: once the oldest kept user ask and
        the kept assistant turns are found, older commands and edits are stale and the scan can stop."""
        done = {k: self._n[k] >= (min(v, RECENT_REPLIES) if k == "assistant" else v) for k, v in self.want.items()}
        return all(done.values()) or bool(done.get("user") and done.get("assistant", True))

    def events(self) -> List[Event]:
        return list(reversed(self._rev))


ASSISTANT_CHARS = 280   # an assistant event's text, as shown in the envelope
PROSE_CHARS = 4000      # an assistant event's own text, kept in `detail` for prose extraction
_PROSE_HEAD = 1600      # of which this much from the start: a long reply states its next step at the end


def assistant_event(text: object) -> Event:
    """An assistant event: `text` folded to ASSISTANT_CHARS, and in `detail`, when folding changed it, the
    unfolded text with its line breaks (its start and end when it is longer than PROSE_CHARS)."""
    raw = str(text or "").strip()
    shown = fold(raw, ASSISTANT_CHARS)
    if len(raw) > PROSE_CHARS:   # drop the line each cut lands in, so no half sentence is read as a whole one
        head, tail = raw[:_PROSE_HEAD], raw[_PROSE_HEAD - PROSE_CHARS:]
        raw = (head.rpartition("\n")[0] or head) + "\n\n" + (tail.partition("\n")[2] or tail)
    return Event("assistant", shown, detail=raw if shown != raw else "")


def env_path(*names: str) -> Optional[str]:
    """The first set, non-empty environment variable among `names`, read at call time."""
    for n in names:
        v = os.environ.get(n)
        if v:
            return v
    return None


_SUBSECOND = re.compile(r"\.\d+(?=Z|[+-]\d\d:?\d\d$)")


def epoch(iso: Optional[str]) -> Optional[float]:
    """Seconds since the epoch for an ISO 8601 timestamp (UTC when it names no zone), or None."""
    if not iso:
        return None
    text = _SUBSECOND.sub("", iso.strip())
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        return None
    return (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).timestamp()


def home() -> str:
    return os.path.expanduser("~")


def safe_id(session_id: object) -> bool:
    return isinstance(session_id, str) and SAFE_ID.match(session_id) is not None


def visible(text: str) -> str:
    """`text` without the characters no reader sees. Whitespace is kept."""
    return _CONTROL.sub("", text)


def one_line(text: object) -> str:
    """`text` on one line, its spacing otherwise kept: for paths, where a double space is part of the name."""
    return visible(_BREAKS.sub(" ", str(text or "")))


_TAIL_FRACTION = 0.4


def fold(text: object, limit: int = 0) -> str:
    """Drop control characters, collapse whitespace, and cut to `limit` characters with an ellipsis.

    A cut falls on a word boundary when one lies in the last 40% of `limit`, so a token is never
    split in two. It never falls inside a phone number or a protected name.
    """
    s = " ".join(visible(str(text or "")).split())
    if not limit or len(s) <= limit:
        return s
    cut = max(0, limit - 1)
    head = s[:cut]
    if s[cut] != " ":
        space = head.rfind(" ")
        if space >= cut - int(limit * _TAIL_FRACTION):
            head = head[:space]
    from hcp.scrub import whole   # scrub imports this module
    return s[:whole(s, len(head.rstrip()))].rstrip() + "…"
