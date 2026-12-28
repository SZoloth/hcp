"""Gemini CLI adapter: <home>/.gemini/tmp/<project>/chats/session-<time>-<id>.json or .jsonl.

A .json file is one object holding every message and must be parsed whole, so it is refused
above the byte budget. A .jsonl file is a header line followed by message records and
{"$set": {"messages": [...]}} patches, and is read from the end like any other transcript.
"""
from __future__ import annotations

import json
import os
import re
from collections import OrderedDict
from dataclasses import replace
from typing import Dict, List, Optional, Tuple

from hcp import tail
from hcp.adapters._common import (HOSTILE, RATE_LIMIT, as_int, context_window_override,
                                  error_line, head_goal, problem, session_files, text_of, user_text)
from hcp.model import Collector, Event, Ref, Session, Signals, assistant_event, env_path, fold, home, safe_id

NAME = "gemini"
LABEL = "Gemini CLI"
ENV = ("GEMINI_CLI_HOME",)

DEFAULT_WINDOW = 1_048_576
SHELL_TOOLS = ("run_shell_command",)
EDIT_TOOLS = ("write_file", "replace", "edit")
KINDS = ("user", "gemini", "info", "error", "warning")
FAILED = ("error", "cancelled")

_SESSION_ID = re.compile(rb'"sessionId"\s*:\s*"([^"\\]+)"')
_EXIT_CODE = re.compile(r"Exit Code:\s*(-?\d+)")
_REFERENCED = "--- Content from referenced files ---"
_RESULT_CAP = 4000
_CACHE_SIZE = 32
MAX_PROJECTS_FILE = 1 << 20
_json_cache: "OrderedDict[tuple, Session]" = OrderedDict()


def root() -> str:
    return os.path.join(env_path(*ENV) or home(), ".gemini")


def _read_text(path: str, n: int = 4096) -> str:
    return tail.head(path, n).decode("utf-8", errors="replace")


def _norm(path: str) -> str:
    return os.path.normpath(path) if path else ""


def _slug_paths() -> Dict[str, str]:
    """tmp directory name -> project path, from `<root>/projects.json` ({"projects": {path: name}}).

    A tmp/<name> directory without a `.project_root` file is named by this registry instead.
    """
    raw = tail.head(os.path.join(root(), "projects.json"), MAX_PROJECTS_FILE)
    try:
        data = json.loads(raw.decode("utf-8", errors="replace"))
    except (ValueError, RecursionError):
        return {}
    projects = data.get("projects") if isinstance(data, dict) else None
    out: Dict[str, str] = {}
    for path in sorted(projects) if isinstance(projects, dict) else ():
        name = projects[path]
        if isinstance(path, str) and path and isinstance(name, str) and name:
            out.setdefault(name, path)
    return out


def _projects(cwd: Optional[str]) -> List[Tuple[str, str]]:
    """(project dir, project cwd) for every tmp/<project> dir that belongs to `cwd` (all when None)."""
    tmp = os.path.join(root(), "tmp")
    try:
        names = sorted(os.listdir(tmp))
    except OSError:
        return []
    hashes = set()
    if cwd and any(len(n) == 64 for n in names):   # hashlib costs ms on every status; load it only for hashed dirs
        import hashlib
        for c in {cwd, os.path.realpath(cwd)}:
            hashes.add(hashlib.sha256(c.encode("utf-8")).hexdigest())
    wanted = {_norm(cwd), _norm(os.path.realpath(cwd))} if cwd else set()
    registry = _slug_paths()
    out = []
    for name in names:
        d = os.path.join(tmp, name)
        if not os.path.isdir(d):
            continue
        marker = _read_text(os.path.join(d, ".project_root")).strip() or registry.get(name, "")
        if cwd is None:
            out.append((d, marker))
        elif marker and _norm(marker) in wanted:
            out.append((d, marker))
        elif name in hashes:
            out.append((d, cwd))
    return out


def _chat_files(project: str) -> List[Tuple[float, str]]:
    return session_files(os.path.join(project, "chats"), (".json", ".jsonl"), "session-")


def _stem(path: str) -> str:
    return os.path.basename(path).rsplit(".", 1)[0]


def _session_id(path: str) -> str:
    m = _SESSION_ID.search(tail.head(path, 4096))
    return m.group(1).decode("utf-8", errors="replace") if m else _stem(path)


def discover(cwd: Optional[str] = None, limit: int = 20) -> List[Ref]:
    found = []
    for project, pcwd in _projects(cwd):
        for mtime, path in _chat_files(project):
            found.append((mtime, path, pcwd))
    found.sort(reverse=True)
    refs = []
    for mtime, path, pcwd in found:
        sid = _session_id(path)
        if safe_id(sid):
            refs.append(Ref(NAME, sid, path, pcwd, mtime))
            if len(refs) >= limit:
                break
    return refs


def by_id(session_id: str) -> Optional[Ref]:
    if not safe_id(session_id):
        return None
    everything = []
    for project, pcwd in _projects(None):
        for mtime, path in _chat_files(project):
            everything.append((mtime, path, pcwd))
    everything.sort(reverse=True)
    short = session_id[:8]
    likely = [e for e in everything if short in os.path.basename(e[1])]
    for mtime, path, pcwd in likely + [e for e in everything if e not in likely]:
        if _session_id(path) == session_id or _stem(path) == session_id:
            return Ref(NAME, session_id, path, pcwd, mtime)
    return None


def _strings(obj: object, out: List[str], depth: int = 0) -> None:
    if depth > 6 or sum(map(len, out)) > _RESULT_CAP:
        return
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            _strings(v, out, depth + 1)
    elif isinstance(obj, list):
        for v in obj:
            _strings(v, out, depth + 1)


def _error_line(text: str) -> str:
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("Error:"):
            body = s[len("Error:"):].strip()
            if body and body != "(none)":
                return fold(body, 160)
    return ""


class _Scan:
    """State of one newest-first pass over Gemini message records."""

    def __init__(self, want: Optional[dict]):
        self.col = Collector(want)
        self.seen = set()
        self.replied = False
        self.ctx: Optional[int] = None
        self.limited = False
        self.note = ""
        self.model = ""
        self.last_active = ""

    @property
    def done(self) -> bool:
        return self.col.full() and self.ctx is not None and self.replied

    def feed(self, m: dict) -> None:
        mid = m.get("id")
        if isinstance(mid, str):
            if mid in self.seen:
                return
            self.seen.add(mid)
        if not self.last_active and isinstance(m.get("timestamp"), str):
            self.last_active = m["timestamp"]
        kind = m.get("type")
        if kind == "gemini":
            self._gemini(m)
        elif kind == "user":
            self.col.add(Event("user", user_text(self._user(m.get("content")))))
        elif kind == "error":
            self._error(m)

    @staticmethod
    def _user(content: object) -> str:
        return text_of(content).split(_REFERENCED, 1)[0]

    def _gemini(self, m: dict) -> None:
        self.replied = True
        if not self.model and isinstance(m.get("model"), str):
            self.model = m["model"]
        tokens = m.get("tokens")
        if self.ctx is None and isinstance(tokens, dict):
            total = _token_total(tokens)
            if total:
                self.ctx = total
        calls = m.get("toolCalls")
        if isinstance(calls, list):
            for call in reversed(calls):
                if isinstance(call, dict):
                    self._tool(call)
        self.col.add(assistant_event(text_of(m.get("content"))))

    def _error(self, m: dict) -> None:
        text = text_of(m.get("content"))
        self.col.add(Event("error", fold(text, 200)))
        if not self.replied and not self.limited and RATE_LIMIT.search(text):
            self.limited, self.note = True, fold(text, 160)

    def _tool(self, call: dict) -> None:
        name = call.get("name")
        args = call.get("args") if isinstance(call.get("args"), dict) else {}
        status = call.get("status")
        if name in SHELL_TOOLS:
            cmd = args.get("command")
            if isinstance(cmd, str) and self.col.wants("command"):
                ok, detail = self._outcome(call)
                self.col.add(Event("command", fold(cmd, 200), ok, detail))
        elif status in FAILED:
            if not self.col.wants("error"):
                return
            _, detail = self._outcome(call)
            self.col.add(Event("error", fold("%s: %s" % (name, detail or status), 200)))
        elif name in EDIT_TOOLS:
            for key in ("file_path", "absolute_path", "path"):
                if isinstance(args.get(key), str) and args[key]:
                    self.col.add(Event("edit", args[key]))
                    break

    @staticmethod
    def _outcome(call: dict) -> Tuple[Optional[bool], str]:
        display = call.get("resultDisplay")
        parts: List[str] = [display] if isinstance(display, str) else []
        _strings(call.get("result"), parts)
        text = "\n".join(parts)[:_RESULT_CAP]
        m = _EXIT_CODE.search(text)
        status = call.get("status")
        detail = _error_line(text) or error_line(display if isinstance(display, str) else text)
        if status == "cancelled":
            return False, detail or "cancelled"
        if status == "error" or (m and int(m.group(1)) != 0):
            return False, detail
        if status == "success":
            return True, ""
        return None, ""


def _token_total(tokens: dict) -> int:
    """Tokens of one model call: the store's own `total` when it has one, else every counted kind.

    `cached` is a subset of `input`, so it is never added.
    """
    total = as_int(tokens.get("total"))
    if total > 0:
        return total
    return sum(as_int(tokens.get(k)) for k in ("input", "output", "thoughts", "tool"))


def _goal_of(m: object) -> str:
    """The human text of one message when it is a user turn, else ""."""
    if not isinstance(m, dict) or m.get("type") != "user":
        return ""
    return user_text(_Scan._user(m.get("content")))


def _head_user(rec: dict) -> str:
    patch = rec.get("$set")
    if isinstance(patch, dict):
        msgs = patch.get("messages")
        for m in msgs if isinstance(msgs, list) else []:
            text = _goal_of(m)
            if text:
                return text
        return ""
    return _goal_of(rec)


def _finish(ref: Ref, scan: _Scan, scanned: int, truncated: bool, goal: str = "") -> Session:
    sig = Signals(
        context_tokens=scan.ctx,
        context_window=context_window_override() or DEFAULT_WINDOW,
        rate_limited=scan.limited,
        rate_limit_note=scan.note,
    )
    return Session(
        ref=ref,
        signals=sig,
        events=scan.col.events(),
        model=scan.model,
        last_active=scan.last_active,
        bytes_scanned=scanned,
        truncated=truncated,
        goal=goal,
    )


def _stamp(scan: _Scan, obj: dict) -> None:
    """Take `lastUpdated` of a header or patch as the last activity when no message gave one."""
    if not scan.last_active and isinstance(obj.get("lastUpdated"), str):
        scan.last_active = obj["lastUpdated"]


def _feed(scan: _Scan, m: object, stats: Optional[tail.TailStats] = None) -> None:
    if not isinstance(m, dict):
        return
    try:
        scan.feed(m)
    except HOSTILE:
        if stats is not None:
            stats.bad_json += 1


def _cache_key(ref: Ref, budget: int, want: Optional[dict], st: os.stat_result) -> tuple:
    return (ref.path, st.st_size, st.st_mtime_ns, budget, None if want is None else tuple(sorted(want.items())))


def _load_json(ref: Ref, budget: int, want: Optional[dict]) -> Session:
    st = os.stat(ref.path)
    key = _cache_key(ref, budget, want, st)
    hit = _json_cache.get(key)
    if hit is not None:
        _json_cache.move_to_end(key)
        return replace(hit, ref=ref, signals=replace(hit.signals), events=list(hit.events))
    scan = _Scan(want)
    if st.st_size > budget:
        return _finish(ref, scan, 0, True)
    with open(ref.path, "rb") as f:
        data = json.loads(f.read().decode("utf-8", errors="replace"))
    messages = data.get("messages") if isinstance(data, dict) else None
    for m in reversed(messages if isinstance(messages, list) else []):
        _feed(scan, m)
        if scan.done:
            break
    if isinstance(data, dict) and not scan.last_active and isinstance(data.get("lastUpdated"), str):
        scan.last_active = data["lastUpdated"]
    goal = ""
    if scan.col.want.get("user"):
        for m in messages if isinstance(messages, list) else []:
            try:
                goal = _goal_of(m)
            except HOSTILE:
                continue
            if goal:
                break
    out = _finish(ref, scan, st.st_size, False, goal)
    _json_cache[key] = out
    while len(_json_cache) > _CACHE_SIZE:
        _json_cache.popitem(last=False)
    return replace(out, signals=replace(out.signals), events=list(out.events))


def _load_jsonl(ref: Ref, budget: int, want: Optional[dict]) -> Session:
    scan = _Scan(want)
    stats = tail.TailStats()
    broke = False
    for line in tail.reverse_lines(ref.path, budget, stats):
        if b'"type"' not in line and b'"$set"' not in line and b'"lastUpdated"' not in line:
            continue
        rec = tail.parse(line, stats)
        if rec is None:
            continue
        patch = rec.get("$set")
        if isinstance(patch, dict):
            msgs = patch.get("messages")
            for m in reversed(msgs if isinstance(msgs, list) else []):
                _feed(scan, m, stats)
            _stamp(scan, patch)
        elif rec.get("type") in KINDS:
            _feed(scan, rec, stats)
        else:
            _stamp(scan, rec)     # the header line
        if scan.done:
            broke = True
            break
    goal = head_goal(ref.path, _head_user) if scan.col.want.get("user") else ""
    return _finish(ref, scan, stats.bytes_read, not broke and not stats.exhausted, goal)


def load(ref: Ref, budget: int = tail.DEFAULT_BUDGET, want: Optional[dict] = None) -> Session:
    loader = _load_json if ref.path.endswith(".json") else _load_jsonl
    try:
        return loader(ref, budget, want)
    except (OSError,) + HOSTILE as e:
        problem(NAME, e)
        return _finish(ref, _Scan(want), 0, False)


def launch(prompt: str) -> List[str]:
    return ["gemini", "-i", prompt]


def resume(session_id: str) -> List[str]:
    return ["gemini", "--resume", session_id]
