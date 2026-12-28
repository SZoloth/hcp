"""Pi adapter: <agent dir>/sessions/--<cwd slug>--/<time>_<id>.jsonl, a documented format.

The first line is a header with the id and cwd. Every later entry names its parent, so a file can hold several
branches; the last entry is the live one. The reverse scan follows parent ids from it and skips abandoned branches.
"""
from __future__ import annotations

import os
import re
from typing import Dict, List, Optional

from hcp import tail
from hcp.adapters._common import (HOSTILE, RATE_LIMIT, as_int, contained, error_line, head_goal, iso_ms, known_window,
                                  problem, same_dir, session_files, text_of, user_text)
from hcp.model import Collector, Event, Ref, Session, Signals, assistant_event, env_path, fold, home, safe_id

NAME = "pi"
LABEL = "Pi"
ENV = ("PI_CODING_AGENT_SESSION_DIR", "PI_CODING_AGENT_DIR")

EDIT_TOOLS = ("edit", "write")
_EXIT_LINE = re.compile(r"Command (?:exited with code \d+|timed out after .*|aborted)\s*\Z")


def root() -> str:
    """The directory that holds the session files, or one folder of them per project."""
    custom = env_path(ENV[0])
    if custom:
        return os.path.expanduser(custom)
    return os.path.join(os.path.expanduser(env_path(ENV[1]) or os.path.join(home(), ".pi", "agent")), "sessions")


def _slug(cwd: str) -> str:
    return "--%s--" % re.sub(r"[/\\:]", "-", re.sub(r"^[/\\]", "", cwd))


def _folders(cwd: Optional[str]) -> List[str]:
    top = root()
    if cwd is not None and not env_path(ENV[0]):
        return [os.path.join(top, s) for s in sorted({_slug(os.path.abspath(cwd)), _slug(os.path.realpath(cwd))})]
    try:
        return [top] + [e.path for e in os.scandir(top) if e.is_dir()]
    except OSError:
        return []


def _header(path: str) -> dict:
    rec = tail.parse(tail.head(path).split(b"\n", 1)[0]) or {}
    return rec if rec.get("type") == "session" else {}


def _refs(cwd: Optional[str], suffix: str, limit: int) -> List[Ref]:
    files = sorted((f for d in _folders(cwd) for f in session_files(d, (suffix,))), reverse=True)
    out: List[Ref] = []
    for mtime, path in files:
        if len(out) >= limit:
            break
        head = _header(path) if contained(path, root()) else {}
        where = head.get("cwd") if isinstance(head.get("cwd"), str) else ""
        if safe_id(head.get("id")) and same_dir(where, cwd):
            out.append(Ref(NAME, head["id"], path, where, mtime))
    return out


def discover(cwd: Optional[str] = None, limit: int = 20) -> List[Ref]:
    return _refs(cwd, ".jsonl", limit)


def by_id(session_id: str) -> Optional[Ref]:
    if not safe_id(session_id):
        return None
    return next((r for r in _refs(None, "_%s.jsonl" % session_id, 5) if r.session_id == session_id), None)


class _Scan:
    """State of one newest-first pass over the live branch."""

    def __init__(self, want: Optional[dict]):
        self.col = Collector(want)
        self.results: Dict[str, dict] = {}
        self.sig = Signals()
        self.settled = False      # the context size is known, or a compaction made older ones stale
        self.replied = False
        self.model = ""
        self.last_active = ""
        self.first_ask = ""       # the oldest ask fed so far

    @property
    def done(self) -> bool:
        return self.col.full() and self.settled and self.replied

    def feed(self, rec: dict) -> None:
        if not self.last_active and isinstance(rec.get("timestamp"), str):
            self.last_active = rec["timestamp"]
        if rec.get("type") == "compaction":
            self.settled = True
        m = rec.get("message")
        if rec.get("type") != "message" or not isinstance(m, dict):
            return
        role = m.get("role")
        if role == "user":
            ask = user_text(text_of(m.get("content")))
            self.first_ask = ask or self.first_ask
            self.col.add(Event("user", ask))
        elif role == "toolResult" and isinstance(m.get("toolCallId"), str):
            self.results.setdefault(m["toolCallId"], m)
        elif role == "assistant":
            self._assistant(m)
        elif role == "bashExecution" and isinstance(m.get("command"), str):   # typed by the user as !command
            code = m.get("exitCode")
            ok = code == 0 if isinstance(code, int) and not isinstance(code, bool) else None
            self.col.add(Event("command", fold(m["command"], 200), ok, error_line(m.get("output")) if ok is False else ""))

    def _assistant(self, m: dict) -> None:
        if isinstance(m.get("model"), str) and not self.model:
            self.model = m["model"]
        failed = m.get("stopReason") == "error"
        if failed:
            text = str(m.get("errorMessage") or "")
            self.col.add(Event("error", fold(text, 200)))
            if not self.replied and not self.sig.rate_limited and RATE_LIMIT.search(text):
                self.sig.rate_limited, self.sig.rate_limit_note = True, fold(text, 160)
                self.sig.rate_limited_at = iso_ms(m.get("timestamp")) or None
        elif m.get("stopReason") != "aborted":
            self.replied = True
        usage = m.get("usage")
        if not self.settled and isinstance(usage, dict):
            total = as_int(usage.get("totalTokens")) or sum(
                as_int(usage.get(k)) for k in ("input", "output", "cacheRead", "cacheWrite"))
            if total > 0:
                self.sig.context_tokens, self.settled = total, True
        content = m.get("content")
        for part in reversed(content if isinstance(content, list) else []):
            if isinstance(part, dict) and part.get("type") == "toolCall":
                self._tool(part)
        self.col.add(assistant_event(text_of(content)))

    def _tool(self, call: dict) -> None:
        name, args = str(call.get("name")), call.get("arguments")
        args = args if isinstance(args, dict) else {}
        result = self.results.get(call["id"]) if isinstance(call.get("id"), str) else None
        failed = bool(result) and result.get("isError") is True
        text = text_of(result.get("content")) if failed else ""
        text = text[:-200] + _EXIT_LINE.sub("", text[-200:])
        if name == "bash":
            if isinstance(args.get("command"), str):
                ok = None if result is None else not failed
                self.col.add(Event("command", fold(args["command"], 200), ok, error_line(text)))
        elif failed:
            self.col.add(Event("error", fold("%s: %s" % (name, error_line(text) or "failed"), 200)))
        elif name in EDIT_TOOLS and isinstance(args.get("path"), str):
            self.col.add(Event("edit", args["path"]))


def _head_user(rec: dict) -> str:
    m = rec.get("message")
    return user_text(text_of(m.get("content"))) if isinstance(m, dict) and m.get("role") == "user" else ""


def load(ref: Ref, budget: int = tail.DEFAULT_BUDGET, want: Optional[dict] = None) -> Session:
    scan, stats = _Scan(want), tail.TailStats()
    parent: object = None    # the id the next older entry on this branch has; None accepts any
    lost = 0
    broke = at_root = False
    try:
        for line in tail.reverse_lines(ref.path, budget, stats) if contained(ref.path, root()) else ():
            rec = tail.parse(line, stats)
            if stats.skipped_long + stats.bad_json != lost:   # the parent may be the line that could not be read
                lost, parent = stats.skipped_long + stats.bad_json, None
            if rec is None or rec.get("type") == "session" or parent is not None and rec.get("id") != parent:
                continue
            parent = rec.get("parentId") if isinstance(rec.get("parentId"), str) else None
            at_root = parent is None and isinstance(rec.get("id"), str) and "parentId" in rec
            try:
                scan.feed(rec)
            except HOSTILE:
                stats.bad_json += 1
                lost += 1
            if scan.done or at_root:     # what stands before a branch's first entry belongs to other branches
                broke = True
                break
    except OSError as e:
        problem(NAME, e)
    scan.sig.context_window = known_window(scan.model)
    goal = ""
    if scan.col.want.get("user") and stats.bytes_read:
        # A scan that stopped before the root takes the file's first ask, which every branch but an edited first one shares.
        goal = scan.first_ask if at_root else head_goal(ref.path, _head_user)
    return Session(ref=ref, signals=scan.sig, events=scan.col.events(), model=scan.model, last_active=scan.last_active,
                   bytes_scanned=stats.bytes_read, truncated=not broke and not stats.exhausted and stats.bytes_read > 0,
                   goal=goal)


def launch(prompt: str) -> List[str]:
    return ["pi", prompt]


def resume(session_id: str) -> List[str]:
    return ["pi", "--session", session_id]
