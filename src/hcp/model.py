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
WANT = {"user": 80, "assistant": 80, "command": 12, "edit": 20, "error": 4}
SAID = ("user", "assistant")   # the kinds that make up the conversation
SCRUB_CHARS = 100_000          # a longer message is left out: it is scrubbed whole or not at all, and that takes up to a second here
LEFT_OUT = "(a message of %d characters, too long to check for secrets, was left out)"
TURN = "\x1e"                  # starts each "user: " or "agent: " part of a user turn that held an hcp record; fold() removes it from any other text
TAIL_CHARS = 9000              # enough message text for the largest budget: one estimated token covers at most 4.3 characters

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

    kind=user|assistant: text is what was said, on one line and otherwise word for word. A user turn that held
      a handoff from hcp holds the messages of its record, each after TURN.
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
    truncated: bool = False   # part was not read: the scan stopped on its byte budget, or a record was too large to read
    goal: str = ""            # the session's first human ask, read from the head of the store


def said(kind: str, text: str) -> List[Event]:
    """The messages in the text of one turn, oldest first. Every string that the envelope may cut later comes through here,
    so one that is too long to scrub whole is replaced before any of it can be carried without its context."""
    first, *carried = text.split(TURN)
    out = [Event(kind, first.strip() if carried else first)]   # a reader joins the parts of a turn with spaces
    for part in carried:
        label, _, words = part.partition(": ")
        out.append(Event("user" if label == "user" else "assistant", words.strip()))
    return [e if len(e.text) <= SCRUB_CHARS else replace(e, text=LEFT_OUT % len(e.text)) for e in out if e.text]


class Collector:
    """Gathers events newest-first during a reverse scan and says when it has enough.

    The messages it keeps are the end of the conversation without a gap: once there is TAIL_CHARS of text, or
    a message had to be left out, no older one is taken from either speaker."""

    def __init__(self, want: Optional[dict] = None):
        self.want = dict(WANT if want is None else want)
        self._rev: List[Event] = []
        self._n = {k: 0 for k in self.want}
        self._said = 0   # characters of message text kept
        self._closed = False   # a message was left out

    def add(self, ev: Event) -> None:
        if ev.kind in SAID:
            for part in reversed(said(ev.kind, ev.text)):
                self._keep(part)
        else:
            self._keep(ev)

    def _keep(self, ev: Event) -> None:
        if not ev.text or not self.wants(ev.kind):
            self._closed = self._closed or bool(ev.text and ev.kind in SAID and self.want.get(ev.kind))
            return
        if _CONTROL.search(ev.text) or _CONTROL.search(ev.detail):
            ev = replace(ev, text=_CONTROL.sub("", ev.text), detail=_CONTROL.sub("", ev.detail))
            if not ev.text:
                return
        if ev.kind in SAID:
            self._said += len(ev.text)
        self._n[ev.kind] += 1
        self._rev.append(ev)

    def wants(self, kind: str) -> bool:
        """Whether an event of `kind` would still be kept, so a caller can skip the work of building one."""
        return self._n.get(kind, 0) < self.want.get(kind, 0) and not (kind in SAID and self._tail_done())

    def _tail_done(self) -> bool:
        asked = [k for k in SAID if self.want.get(k)]
        return self._closed or self._said >= TAIL_CHARS or bool(asked) and all(self._n[k] >= self.want[k] for k in asked)

    def full(self) -> bool:
        """Every kind is saturated, or the conversation is: commands and edits older than it are stale."""
        return self._tail_done() or all(self._n[k] >= v for k, v in self.want.items())

    def events(self) -> List[Event]:
        return list(reversed(self._rev))


def assistant_event(text: object) -> Event:
    """What the model said in one turn."""
    return Event("assistant", fold(text))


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
