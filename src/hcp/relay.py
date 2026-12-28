"""Read hcp's own handoff back, so a session that began with one passes the first session's record on.

A reader sees such a prompt as the user's first message. `take` replaces it with a short mark and keeps what it
held; `unfold` puts that back as the history it is: asks, open failures and notes that came before the session.
"""
from __future__ import annotations

import hashlib
import re
from typing import Dict, List, NamedTuple, Optional, Tuple

from hcp.model import Event, fold


class Record(NamedTuple):
    asks: Tuple[str, ...]       # the goal, then what the user asked for later
    stopped: str
    next_action: str
    blockers: Tuple[str, ...]   # newest first
    typed: str                  # what the user wrote around the prompt


RECORDS: Dict[str, Record] = {}   # by mark; the mark is a digest of the record, so an entry never goes stale
MARK = re.compile(r"\bhcp-record-[0-9a-f]{12}\b")   # four digits longer than a prompt's own tag, which people may type
_FENCED = re.compile(r"<(hcp-record-[0-9a-f]{8})>\s*\n(?=# Handoff: )")
_MARKDOWN = re.compile(r"^# Handoff: [^\n]*\n\s*> (?:Recovered from session logs|Checkpoint from the previous session)\b", re.M)
_OPENINGS = ("Continue work from a", "Continue the work in this repo.")
CLOSING = ("Verify git state first (git status, git log -3) and compare it with the handoff before you edit. "
           "Do not repeat the failed commands or blockers listed above.")
# What `envelope.render_md` writes outside its list items: the title, the notice, headings and the line with the pressure.
_RENDERED = re.compile(r"# Handoff: |> |## |- |  - |\S.* \| pressure \w+")
_PAGE_END = re.compile(r"\n[ \t]*\n(?=[^\s#]|#(?!# ))")
LOOKING = re.compile(r"git (?:--no-pager )?(?:status|log|diff|show|branch)\b[^;&|<>]*(?:&& git (?:status|log|diff|show|branch)\b[^;&|<>]*)*$")   # what CLOSING asks for first
TYPED_CHARS = 280


def take(text: str) -> Optional[str]:
    """The mark that stands for the handoff in `text`, "" for one that held no session, None when there is none."""
    fence = _FENCED.search(text) if "<hcp-record-" in text else None
    if fence:
        body, _, after = text[fence.end():].partition("</%s>" % fence.group(1))
        before = text[:fence.start()]
        opening = max(before.rfind(o) for o in _OPENINGS)
        before = before[:opening] if opening >= 0 else before
        after = after.lstrip()
        after = after[len(CLOSING):] if after.startswith(CLOSING) else after
    else:
        page = _MARKDOWN.search(text) if "# Handoff: " in text else None
        if not page:
            return None
        before, body = text[:page.start()], text[page.start():]
        end = _PAGE_END.search(body, max(body.find("\n## "), 0) + 1)   # a paragraph after the first section that opens no other
        body, after = (body[:end.start()], body[end.end():]) if end else (body, "")
        after += "\n" + "\n".join(line for line in body.splitlines() if not _RENDERED.match(line))
    record = _read(body, fold(before + "\n" + after, TYPED_CHARS))
    if not any(record):
        return ""
    mark = "hcp-record-" + hashlib.sha256(repr(record).encode("utf-8", "replace")).hexdigest()[:12]
    RECORDS[mark] = record
    return mark


def _read(body: str, typed: str) -> Record:
    """The sections of `envelope.render_md`. Session text there is always a list item, so it cannot pose as a heading."""
    sections: Dict[str, List[str]] = {}
    items: List[str] = []
    for line in body.splitlines():
        if line.startswith("## "):
            items = sections.setdefault(line[3:].split(" /")[0].strip(), [])
        elif line.startswith("- "):
            items.append(line[2:].strip())
    first = lambda name: next(iter(sections.get(name, ())), "")  # noqa: E731
    return Record(tuple(sections.get("Goal", ())), first("Where it stopped"), first("Next action"), tuple(sections.get("Blockers", ())), typed)


def _event(line: str) -> Event:
    """A line of the blockers list as the event it came from, so that a later run can still resolve it."""
    if line.startswith(("dead end: ", "suspect: ", "to check: ")):
        return Event("note", line)
    if line.startswith("error: "):
        return Event("error", line[len("error: "):])
    cmd, sep, reason = line.partition(" failed: ")
    if not sep and line.endswith(" failed"):
        cmd = line[:-len(" failed")]
    return Event("command", cmd, False, reason)


def unfold(goal: str, events: List[Event], transient: "re.Pattern[str]") -> Tuple[str, List[Event], Optional[Record]]:
    """(goal, events, record) with each mark replaced by what it stands for. `record` is given only when the
    session has done nothing since the handoff, so its last state and next step still hold. An error that `transient`
    matches, such as the plan's limit, is not work, and neither is a look at git."""
    def known(text: str) -> Optional[str]:
        return next((m for m in MARK.findall(text) if m in RECORDS), None)

    opening = known(goal)
    if opening:
        record = RECORDS[opening]
        goal = record.asks[0] if record.asks else record.typed
        if not any(e.kind == "user" and known(e.text) == opening for e in events):   # older than the events kept
            events = [Event("user", opening)] + events
    out: List[Event] = []
    seen = set()
    idle: Optional[Record] = None
    for e in events:
        mark = known(e.text) if e.kind == "user" else None
        if not mark:
            out.append(e)
            if not (e.kind == "error" and transient.search(e.text) or e.kind == "command" and LOOKING.match(e.text)):
                idle = None
            continue
        if mark in seen:   # a store can hold the first message twice
            continue
        seen.add(mark)
        record = RECORDS[mark]
        # A detail is what notes are read from. The blockers hold what is still open of these asks, so it is blank.
        out += [Event("user", ask, detail=" ") for ask in record.asks]
        out += [_event(b) for b in reversed(record.blockers)]
        typed = fold(" ".join([record.typed, e.text.replace(mark, " ")]))
        if typed:
            out.append(Event("user", typed))
        idle = None if typed else record
    return goal, out, idle
