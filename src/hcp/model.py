"""The data every adapter produces and every consumer reads (HCP Layer 1, SPEC.md section 3)."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import List, NamedTuple, Optional

# A pressure level, from calm to blocked. Order matters: consumers compare indexes.
LEVELS = ("unknown", "ok", "warn", "critical", "rate_limited")
WARN_PCT = 75.0
CRITICAL_PCT = 90.0

# Newest events kept per kind (SPEC section 3.4).
WANT = {"user": 300, "assistant": 80, "call": 16}
SAID = ("user", "assistant")   # the kinds that make up the conversation
GAP = "gap"                    # the kind that stands where messages were left out
SCRUB_CHARS = 100_000          # a longer message is left out: it is scrubbed whole or not at all, and that takes up to a second here
LEFT_OUT = "(a message of %d characters, too long to check for secrets, was left out)"
LONG_CALL = "(%d characters, too long to check for secrets, left out)"
TURN = "\x1e"                  # starts each "user: " or "agent: " part of a user turn that held an hcp record; fold() removes it from any other text
# Characters of each speaker's text that fill the largest envelope (SPEC section 4.2): one estimated token covers at most 4.3. A long
# message counts for COUNTED of them, which is what an envelope can carry of it beside others.
ENOUGH = {"user": 6500, "assistant": 2700}
COUNTED = {"user": 300, "assistant": 520}
ANSWER = "user (answer)"       # how a message is labelled that answers a question of the agent's, or refuses a call
TO = " -> "                    # stands between such a question and the answer

# A session id that may reach an argv or a filename: no leading "-" or ".", no separators.
SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")

# What no reader sees: C0 and C1 controls that str.split() does not already treat as whitespace, soft hyphens,
# zero-width and bidirectional marks, tag characters and runs of variation selectors (both can spell out text a
# model reads and a person does not), and lone surrogates, which JSON can carry and UTF-8 cannot.
_ZERO_WIDTH = "\xad\u061c\u180e\u200b\u200e\u200f\u202a-\u202e\u2060-\u206f\ufeff\ufff9-\ufffb\ud800-\udfff\U000e0000-\U000e01ef"
_CONTROL = re.compile("(?:[\x00-\x08\x0e-\x1b\x7f-\x84\x86-\x9f" + _ZERO_WIDTH + "]|[\ufe00-\ufe0f]{2,})+")
_MARK = "\x00"   # stands where `visible` took something out, until it knows what to leave there
# The same without what a terminal control sequence is made of.
_HIDDEN = re.compile("(?:[\x00-\x06\x08\x0e-\x1a\x7f-\x84\x86-\x8f\x91-\x97\x99\x9a" + _ZERO_WIDTH + "]|[\ufe00-\ufe0f]{2,})+")
# A terminal control sequence, its escape character real or written out ("\\x1b", "\\u001b", "\\033", "\\e"). The groups are for `_gone`.
_WRITTEN = r"\\{1,4}(?:x1[bB]|x\{1[bB]\}|u001[bB]|u\{1[bB]\}|0?33)"
_CHARSET = r"[()](?:[AB]|[0-2](?!\d))"   # "(B", but not "(303) 555-0142"
_SEQUENCE = re.compile(
    r"(?:(?=[\\\x07\x1b\x90\x98\x9b-\x9f])(?:"   # tried nowhere else, which is most of a text
    r"\x1b\[\[[A-E]|(?:(?:\x1b|" + _WRITTEN + r"|\\{1,4}[eE])\[(?!REDACTED:)|\x9b)[0-?\x00]*[ -/]*(?P<csi>[@-~])"   # colours, cursor moves
    r"|(?:\x1b[\]P_^X]|[\x90\x98\x9d-\x9f])[^\x07\x1b\x90\x98\x9b-\x9f\n]*(?:\x07|\x9c|\x1b\\)"   # titles, links: to the end mark
    r"|(?:" + _WRITTEN + r"|\\{1,4}[eE])[\]P_^X][^\x07\x1b\\\n]*(?:\\{1,4}(?:a|x07|u0007|007)|" + _WRITTEN + r"\\{1,2})"
    r"|\x1b(?:[\]\\]|" + _CHARSET + r"|(?P<short>[6-9=>cDEFHMNOPVWXZ^_lmno|}~]))"
    r"|" + _WRITTEN + _CHARSET + r"|(?P<written>" + _WRITTEN + r"[78cDEHMNO=>])"
    r"|[\x07\x1b\x90\x98\x9b-\x9f]))+")
_BARE_CODE = re.compile(r"\[[\d;?\x00]{0,20}[mKJHGhl]\x00*")   # what is left of a colour once something else took its escape character
_IN_WRITTEN = re.compile(r"(\\(?:x\{?1?[bB]?|u\{?0{0,2}1?[bB]?|0?3{0,2}))\x00+(?=[013bB{}\[\]])")   # a mark inside a written escape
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
      a handoff from hcp holds the messages of its record, each after TURN. With `answer`, the user said it to a question
      of the agent's or to a call that they refused, and text is that question, TO and the user's words.
    kind=call: a tool call the agent made. tool is the harness's name for the tool, text says what it was for, on one
      line, and detail is all of its output, line breaks included. ok is True or False when the store says how it ended,
      and None when it does not; pending means that the store holds no result, and started that it holds only the news
      that the job began: a command left running, or a sub-agent sent off.
    kind=gap: messages stood here that the slice does not hold; text is a Gap's line.
    """
    kind: str
    text: str
    ok: Optional[bool] = None
    detail: str = ""
    tool: str = ""
    pending: bool = False
    started: bool = False
    answer: bool = False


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
    start_unread: bool = False   # the scan stopped on its byte budget before the start, so it did not meet the first ask
    goal: str = ""            # the session's first human ask, read from the head of the store


class Gap(NamedTuple):
    """Messages left out between two others. The agent's are not counted: only that some are missing."""
    users: int = 0        # how many of them were the user's
    more: bool = False    # part of the session was not read, so there can be more

    def __add__(self, other: "Gap") -> "Gap":   # type: ignore[override]
        return Gap(self.users + other.users, self.more or other.more)

    def line(self) -> str:
        if not self.users:
            return "… some messages not read" if self.more else "…"
        return "… %d%s user message%s left out" % (self.users, " or more" * self.more, "s" * (self.users > 1 or self.more))


_GAP = re.compile(r"…(?: some messages not read| (\d{1,6})( or more)? user messages? left out)?")


def read_gap(line: str) -> Optional[Gap]:
    """The Gap whose line this is, None for any other text."""
    m = _GAP.fullmatch(line)
    return Gap(int(m.group(1) or 0), bool(m.group(2)) or line.endswith("not read")) if m else None


def said(kind: str, text: str) -> List[Event]:
    """The messages in the text of one turn, oldest first. Every string that the envelope may cut later comes through here,
    so one that is too long to scrub whole is replaced before any of it can be carried without its context."""
    first, *carried = text.split(TURN)
    out = [Event(kind, first.strip() if carried else first)]   # a reader joins the parts of a turn with spaces
    for part in carried:
        if read_gap(part.strip()):
            out.append(Event(GAP, part.strip()))
            continue
        label, _, words = part.partition(": ")
        out.append(Event("user" if label in ("user", ANSWER) else "assistant", words.strip(), answer=label == ANSWER))
    return [_whole(e) for e in out if e.text]


def _whole(ev: Event) -> Event:
    return ev if len(ev.text) <= SCRUB_CHARS else replace(ev, text=LEFT_OUT % len(ev.text))


REPLAY_EVENTS = 256
REPLAY_CHARS = 256_000
REPLAY_WANT = dict.fromkeys((*SAID, "call"), REPLAY_EVENTS)
# Interactive results can duplicate the user's answer without the question's privacy context.
_PRIVATE_RESULTS = {"askuserquestion", "askquestion", "askuser", "askfollowupquestion", "requestuserinput",
                    "question", "notifyuser", "attemptcompletion", "planmoderespond"}


class Collector:
    """Gathers events newest-first during a reverse scan and says when it has enough.

    Each speaker has limits of their own, so that an agent that says much does not push out the user, who says little: a number
    of messages, and ENOUGH text. Past either, no older message of that speaker is taken, and a gap stands where one was
    left out. The oldest request met stays all the same: in a scan that reaches the start it is the session's first. Tool calls
    are kept only until the first message is: those are the calls made after the newest one."""

    def __init__(self, want: Optional[dict] = None):
        self.replay = want is REPLAY_WANT
        self._replay_chars = 0
        self._replay_capped = False
        self.want = dict(WANT if want is None else want)
        self._rev: List[Event] = []
        self._n = {k: 0 for k in self.want}
        self._chars = {k: 0 for k in SAID}   # of message text kept, as COUNTED
        self._gap: Optional[Gap] = None      # what was left out since the last message kept
        self._oldest: Optional[Event] = None   # a request past the limits, the oldest so far
        self._before: Optional[Gap] = None   # what was left out before that one

    def add(self, ev: Event) -> None:
        if ev.answer:
            self._keep(_whole(ev))
        elif ev.kind in SAID:
            for part in reversed(said(ev.kind, ev.text)):
                self._keep(part)
        else:
            self._keep(ev)

    def _keep(self, ev: Event) -> None:
        if self.replay:
            if ev.text and self.wants(ev.kind):
                ev = self._bounded(ev) if ev.kind == "call" else ev
                ev = replace(ev, text=visible(ev.text), detail=visible(ev.detail), tool=visible(ev.tool))
                size = len(ev.text) + len(ev.detail) + len(ev.tool)
                if size + self._replay_chars > REPLAY_CHARS:
                    self._replay_capped = True
                elif ev.text:
                    self._rev.append(ev)
                    self._replay_chars += size
            return
        if ev.kind == GAP:
            self._miss(read_gap(ev.text) or Gap())
            return
        if not ev.text or not self.wants(ev.kind):
            if ev.text and ev.kind in SAID and self.want.get(ev.kind):
                if ev.kind == "user" and not ev.answer:
                    self._miss_oldest()
                    self._oldest = ev
                else:
                    self._miss(Gap(users=int(ev.kind == "user")))
            return
        if ev.kind not in SAID:
            ev = self._bounded(ev)   # first, so that output nothing will read is not cleaned
        ev = replace(ev, text=visible(ev.text), detail=visible(ev.detail), tool=visible(ev.tool))
        if not ev.text:
            return
        if ev.kind in SAID:
            self._chars[ev.kind] += min(len(ev.text), COUNTED[ev.kind])
            self._miss_oldest()
            if self._gap:
                self._rev.append(Event(GAP, self._gap.line()))
                self._gap = None
        self._n[ev.kind] += 1
        self._rev.append(ev)

    def _miss(self, gap: Gap) -> None:
        if self._oldest:
            self._before = (self._before or Gap()) + gap
        else:
            self._gap = (self._gap or Gap()) + gap

    def _miss_oldest(self) -> None:
        """An older message was met, so the oldest request until now is one of those left out."""
        if self._oldest:
            self._gap = (self._gap or Gap()) + Gap(users=1) + (self._before or Gap())
            self._oldest = self._before = None

    def _bounded(self, ev: Event) -> Event:
        """A call without what nothing will read: only a failure, or the newest call, shows any of its output."""
        detail = ev.detail if self.replay or ev.ok is False or not self._n[ev.kind] else ""
        if self.replay and ev.tool.lower().rsplit(".", 1)[-1].replace("_", "") in _PRIVATE_RESULTS:
            detail = ""
        if len(detail) > SCRUB_CHARS:
            detail = LONG_CALL % len(detail) if self.replay or ev.ok is False else ""
        return replace(ev, text=ev.text if len(ev.text) <= SCRUB_CHARS else LONG_CALL % len(ev.text), detail=detail,
                       tool=ev.tool if len(ev.tool) <= SCRUB_CHARS else "tool")

    def wants(self, kind: str) -> bool:
        """Whether an event of `kind` would still be kept, so a caller can skip the work of building one."""
        if self.replay:
            return not self.full()
        if kind in SAID:
            return self._n.get(kind, 0) < self.want.get(kind, 0) and self._chars[kind] < ENOUGH[kind]
        return self._n.get(kind, 0) < self.want.get(kind, 0) and not any(self._n.get(k) for k in SAID)

    def full(self) -> bool:
        """Neither speaker's messages are wanted any more, and then no call is either."""
        if self.replay:
            return self._replay_capped or len(self._rev) >= REPLAY_EVENTS
        if any(self.want.get(k) for k in SAID):
            return not any(self.wants(k) for k in SAID)
        return all(self._n[k] >= v for k, v in self.want.items())

    def events(self) -> List[Event]:
        if self.replay:
            return ([Event(GAP, Gap(more=True).line())] if self.full() else []) + self._rev[::-1]
        older = [self._before, self._oldest and replace(self._oldest, text=visible(self._oldest.text)), self._gap]
        return [Event(GAP, e.line()) if isinstance(e, Gap) else e for e in older if e] + self._rev[::-1]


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


def _code(m: "re.Match[str]") -> str:
    """What stays of terminal control sequences. The last letter of one can be the start of a key instead, and then the key keeps it."""
    from hcp.scrub import secret_start   # scrub imports this module
    text, end = m.string, m.end()
    if end not in (m.end("csi"), m.end("short"), m.end("written")):
        return _MARK
    before, after = (secret_start().match(text, at) is not None for at in (end - 1, end))
    if m.end("written") == end and (before or not after):   # as likely "\\x1b" and then a word, which hides nothing
        return m.group("written")
    return _MARK + text[end - 1] if before and not after else _MARK   # "\x1b[" cut off before "AKIA..."


def _bare_code(m: "re.Match[str]") -> str:
    from hcp.scrub import secret_start
    return _MARK if secret_start().match(m.string, m.end()) else m.group()


def visible(text: str) -> str:
    """`text` without the characters no reader sees and without terminal control sequences. Whitespace is kept, and a space is put
    where a word would otherwise run into a secret and hide it.

    Every message, call, error and output passes through here before the scrubber's rules, because either can hide a secret."""
    text = _HIDDEN.sub(_MARK, text)
    for _ in range(4):   # taking one out can put another together
        text = _SEQUENCE.sub(_code, text)
        if _MARK not in text or not _SEQUENCE.search(text.replace(_MARK, "")):
            break
        text = _IN_WRITTEN.sub(r"\1", text)
    text = _BARE_CODE.sub(_bare_code, _CONTROL.sub(_MARK, text))
    if _MARK not in text:
        return text
    parts, breaks, at = text.split(_MARK), [], 0
    for part in parts[:-1]:
        at += len(part)
        breaks.append(at)
    from hcp.scrub import apart
    text, at, out = "".join(parts), 0, []
    for cut in apart(text, breaks):
        out.append(text[at:cut])
        at = cut
    return " ".join(out + [text[at:]])


def one_line(text: object) -> str:
    """`text` on one line, its spacing otherwise kept: for paths, where a double space is part of the name."""
    return _BREAKS.sub(" ", visible(str(text or "")))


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
