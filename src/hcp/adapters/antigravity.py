"""Antigravity CLI adapter: <root>/brain/<conversation-id>/.system_generated/logs/transcript.jsonl.

Each line is one step. A PLANNER_RESPONSE carries the reply and its `tool_calls`; the results are the steps after it,
matched by position, because nothing in a result names its call. A command that fails still has status DONE. Newer
builds record its `exit_code`; before that, only its text gives the code.

A transcript has no field for the project. The workspace comes from the first of these that knows it: the
optional `conversation_summaries.db`, `history.jsonl`, a `Workspace` line that the CLI itself wrote into the transcript, the
directory a command ran in, and the git repo that holds most of the paths the tools used.
"""
from __future__ import annotations

import json
import os
import re
from collections import Counter
from contextlib import closing
from typing import Dict, List, Optional, Tuple

from hcp import tail
from hcp.adapters._common import (HOSTILE, RATE_LIMIT, as_int, contained, head_goal, json_obj, known_window, open_ro,
                                  problem, real_int, repo_root, same_dir, store_errors, text_of, tool_call, uri_path, user_text)
from hcp.model import Collector, Event, Ref, Session, Signals, assistant_event, env_path, fold, home, safe_id

NAME = "antigravity"
LABEL = "Antigravity CLI"
ENV = ("ANTIGRAVITY_DATA_DIR",)

SHELL_TOOLS = ("run_command",)
NOT_DONE = ("CANCELED", "INVALID")     # a call in one of these states changed nothing
UNPLACED = {"status": None}     # stands for the results of a step when nothing says which call each belongs to
PATH_ARGS = ("Path", "TargetFile", "AbsolutePath", "DirectoryPath", "SearchPath", "SearchDirectory", "Cwd")
BOOKKEEPING = ("CHECKPOINT", "CONVERSATION_HISTORY", "SYSTEM_MESSAGE", "EPHEMERAL_MESSAGE")
MAX_CONVERSATIONS = 200       # newest transcripts discovery opens to find a workspace the indexes do not give
MAX_ROWS = 2000               # rows read of the summaries database, newest first
EDGE_BYTES = 1 << 16          # read from each end of a transcript to find its workspace
REQUEST, REQUEST_END = "<USER_REQUEST>", "</USER_REQUEST>"
_WORKSPACE = re.compile(r"^[^\w\n]*workspace(?:[ _](?:root|dir|directory|path|uri))?[^\w\n]{0,8}[:=][ \t]*[\"'`]?(file://[^\s\"'`<>]+|/[^\n\"'`<>]+)", re.I | re.M)
_STAMPS = re.compile(r"\A(?:(?:Created|Completed) At: .*\n?)+")
_EXIT = re.compile(r"^[^\w\n]*(?:The )?command (?:exited|failed) with (?:exit )?code:? (-?\d{1,10})\.?[ \t]*$", re.I | re.M)
_TOLD = re.compile(r"\A[^\w\n]*(?:The command completed successfully\.?|(?:The )?command (?:exited|failed) with (?:exit )?code:? -?\d{1,10}\.?)[ \t]*\n"
                   r"(?:Output:[ \t]*\n)?", re.I)     # the CLI's own words, each matched whole, before a command's output
_PASSED = re.compile(r"^[^\w\n]*The command completed successfully\.?[ \t]*$", re.I | re.M)


def root() -> str:
    return env_path(*ENV) or os.path.join(home(), ".gemini", "antigravity-cli")


def _transcript(session_id: str) -> str:
    return os.path.join(root(), "brain", session_id, ".system_generated", "logs", "transcript.jsonl")


def _args(call: dict) -> dict:
    """A call's arguments. The compact transcript stores them, and each value in them, as JSON text."""
    out = {}
    for key, value in json_obj(call.get("args")).items():
        if isinstance(value, str) and value[:1] == '"' and value[-1:] == '"':
            try:
                value = json.loads(value)
            except ValueError:
                pass
        out[key] = value
    return out


def _calls(rec: dict) -> List[Tuple[str, dict]]:
    calls = rec.get("tool_calls")
    return [(str(c.get("name") or ""), _args(c)) for c in (calls if isinstance(calls, list) else []) if isinstance(c, dict)]


# ---- workspace ---------------------------------------------------------------------------------

class _Index:
    """What the store's own indexes say about conversations: workspaces, and which ones are sub-agents."""

    def __init__(self) -> None:
        self.dirs: Dict[str, List[str]] = {}
        self.children = set()
        self.error: Optional[BaseException] = None
        try:
            self._summaries()
        except store_errors() as e:
            self.error = e
        self._history()

    def _summaries(self) -> None:
        path = os.path.join(root(), "conversation_summaries.db")
        if not contained(path, root()):
            return
        with closing(open_ro(path)) as db:
            for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table' LIMIT 50").fetchall():
                quoted = '"%s"' % table.replace('"', '""')
                cols = {r[1] for r in db.execute("PRAGMA table_info(%s)" % quoted)}
                if not {"conversation_id", "workspace_uris"} <= cols:
                    continue
                parent = "parent_conversation_id" if "parent_conversation_id" in cols else "''"
                order = " ORDER BY last_modified_time DESC" if "last_modified_time" in cols else ""
                for sid, uris, up in db.execute("SELECT conversation_id, workspace_uris, %s FROM %s WHERE length(workspace_uris) < 65536%s LIMIT ?"
                                                % (parent, quoted, order), (MAX_ROWS,)):
                    if up:
                        self.children.add(sid)
                    try:
                        found = json.loads(uris)
                    except HOSTILE:
                        continue
                    self.add(sid, found if isinstance(found, list) else [found])

    def _history(self) -> None:
        path = os.path.join(root(), "history.jsonl")
        if not contained(path, root()):
            return
        try:
            for line in tail.reverse_lines(path, 1 << 20):
                rec = tail.parse(line) or {}
                sid = rec.get("conversationId")
                if isinstance(sid, str) and sid not in self.dirs:
                    self.add(sid, [rec.get("workspace")])
        except OSError:
            pass

    def add(self, sid: object, uris: list) -> None:
        paths = [p for p in map(uri_path, uris) if p]
        if isinstance(sid, str) and paths:
            self.dirs[sid] = paths


def _edges(path: str) -> List[dict]:
    """The records in the first and last EDGE_BYTES of a transcript."""
    lines = tail.head(path, EDGE_BYTES).split(b"\n")
    try:
        lines += list(tail.reverse_lines(path, EDGE_BYTES))
    except OSError:
        pass
    return [rec for rec in map(tail.parse, lines) if rec]


def _request(content: str) -> Tuple[Optional[str], str]:
    """(what the user typed, what the CLI wrote around it). The first is None when the CLI marked no request."""
    start, end = content.find(REQUEST), content.rfind(REQUEST_END)
    if not 0 <= start < end:
        return None, content
    return content[start + len(REQUEST):end], content[:start] + "\n" + content[end + len(REQUEST_END):]


def _infer_workspace(path: str) -> str:
    """The project directory as far as the transcript itself shows it, or ''."""
    ran_in, repos = Counter(), Counter()    # type: Tuple[Counter, Counter]
    for rec in _edges(path):
        for key in ("workspace", "Workspace"):
            if uri_path(rec.get(key)):
                return uri_path(rec[key])
        if rec.get("type") in ("USER_INPUT",) + BOOKKEEPING and isinstance(rec.get("content"), str):
            typed, own = _request(rec["content"])
            m = _WORKSPACE.search(own) if typed is not None else None    # never from the words the user typed
            if m:
                return uri_path(m.group(1).strip())
        for _, args in _calls(rec):
            for key in PATH_ARGS:
                where = uri_path(args.get(key))
                try:
                    repo = repo_root(where) if where else ""
                except (OSError, ValueError):      # a path that no file system can hold
                    continue
                if key == "Cwd" and where:
                    ran_in[repo or where] += 1
                elif repo:
                    repos[repo] += 1
    votes = (ran_in or repos).most_common(1)
    return votes[0][0] if votes else ""


_inferred: Dict[tuple, str] = {}


def _workspaces(sid: str, path: str, mtime: float, index: _Index) -> List[str]:
    if sid in index.dirs:
        return index.dirs[sid]
    key = (path, mtime)
    if key not in _inferred:
        _inferred[key] = _infer_workspace(path)
    return [_inferred[key]] if _inferred[key] else []


def discover(cwd: Optional[str] = None, limit: int = 20) -> List[Ref]:
    brain = os.path.join(root(), "brain")
    found = []
    try:
        names = os.listdir(brain)
    except OSError:
        return []
    for sid in names:
        path = _transcript(sid) if safe_id(sid) else ""
        try:
            found.append((os.stat(path).st_mtime, sid, path))
        except (OSError, ValueError):
            continue
    found.sort(reverse=True)
    index = _Index()
    out: List[Ref] = []
    unplaced = False
    opened = 0
    for mtime, sid, path in found:
        if len(out) >= limit:
            break
        if sid in index.children or not contained(path, brain):
            continue
        if sid not in index.dirs:
            opened += 1
            if opened > MAX_CONVERSATIONS:
                continue
        dirs = _workspaces(sid, path, mtime, index)
        unplaced = unplaced or not dirs
        hit = next((d for d in dirs if same_dir(d, cwd)), "")
        if hit or cwd is None:
            out.append(Ref(NAME, sid, path, hit or (dirs[0] if dirs else ""), mtime))
    if index.error and unplaced:    # the database is optional, so it matters only when a workspace stayed unknown
        problem(NAME, index.error)
    return out


def by_id(session_id: str) -> Optional[Ref]:
    path = _transcript(session_id) if safe_id(session_id) else ""
    if not path or not contained(path, os.path.join(root(), "brain")):
        return None
    mtime = os.stat(path).st_mtime
    dirs = _workspaces(session_id, path, mtime, _Index())
    return Ref(NAME, session_id, path, dirs[0] if dirs else "", mtime)


# ---- transcript --------------------------------------------------------------------------------

def _user(rec: dict) -> str:
    """What the human typed: the CLI wraps it in <USER_REQUEST> and adds metadata blocks after it."""
    if rec.get("type") != "USER_INPUT" or rec.get("source") not in ("USER_EXPLICIT", None):
        return ""
    text = text_of(rec.get("content"))
    typed = _request(text)[0]
    return user_text(text) if typed is None else user_text(typed, typed=True)


class _Scan:
    """State of one newest-first pass over the steps."""

    def __init__(self, want: Optional[dict]):
        self.col = Collector(want)
        self.sig = Signals()
        self.seen = set()
        self.asks: Dict[int, str] = {}    # what the newest state of a step that the user typed says
        self.results: List[dict] = []     # steps after the planner step not reached yet, newest first
        self.replied = False
        self.model = ""
        self.last_active = ""

    @property
    def done(self) -> bool:
        return self.col.full() and self.sig.context_tokens is not None and self.replied

    def feed(self, rec: dict) -> None:
        step = rec.get("step_index")
        if isinstance(step, int):
            if step in self.seen:     # an older state of a step that was written again, or one that was rewound
                return
            self.seen.add(step)
        if not self.last_active and isinstance(rec.get("created_at"), str):
            self.last_active = rec["created_at"]
        if not self.model and isinstance(rec.get("model"), str):
            self.model = rec["model"]
        if self.sig.context_tokens is None:
            total = sum(as_int(rec.get(k)) for k in ("input_tokens", "cache_read_tokens", "output_tokens"))
            self.sig.context_tokens = total if total > 0 else None
        kind = rec.get("type")
        if kind == "USER_INPUT":
            self.results = []
            ask = _user(rec)
            if isinstance(step, int):
                self.asks[step] = ask
            self.col.add(Event("user", ask))
        elif kind == "PLANNER_RESPONSE":
            self._planner(rec)
        elif kind == "ERROR_MESSAGE":
            self._error(_result_text(rec))
        elif kind not in BOOKKEEPING:
            self.results.append(rec)

    def head_user(self, rec: dict) -> str:
        """What the user typed at a step, as the pass over the end left it: an older state can hold words that were taken back."""
        step = rec.get("step_index")
        return self.asks.get(step, "") if isinstance(step, int) and step in self.seen else _user(rec)

    def _error(self, text: str) -> None:
        if not self.replied and not self.sig.rate_limited and RATE_LIMIT.search(text):
            self.sig.rate_limited, self.sig.rate_limit_note = True, fold(text, 160)

    def _planner(self, rec: dict) -> None:
        text = text_of(rec.get("content"))
        calls = _calls(rec)
        if rec.get("status") == "ERROR":
            self._error(_result_text(rec))
            text = ""
        elif text or calls:
            self.replied = True
        results, self.results = self.results[::-1], []
        if len(results) != len(calls):    # a step is missing or extra, so only a result's own type can place it
            ran = iter([r for r in results if r.get("type") == "RUN_COMMAND"])
            unknown = UNPLACED if results else {}
            one = sum(name in SHELL_TOOLS for name, _ in calls) == 1
            results = [next(ran, unknown) if one and name in SHELL_TOOLS else unknown for name, _ in calls]
        for (name, args), result in list(zip(calls, results))[::-1]:
            self._tool(name, args, result)
        self.col.add(assistant_event(text))

    def _tool(self, name: str, args: dict, result: dict) -> None:
        text = _result_text(result)
        status = result.get("status")
        pending = not result or status == "RUNNING"
        ran = False
        ok: Optional[bool] = None if pending or result is UNPLACED else status != "ERROR" and status not in NOT_DONE
        if ok and name in SHELL_TOOLS:
            head = text.partition("\nOutput:")[0]     # the CLI's own words come first; the command's can say anything
            found = _EXIT.search(head)
            code = real_int(result.get("exit_code"))
            if code is None and found:
                code = int(found.group(1))
            ok = code == 0 if code is not None else True if _PASSED.search(head) else None
            ran = ok is not None
        if name in SHELL_TOOLS:
            text = _TOLD.sub("", text)
        self.col.add(tool_call(name, args, ok, text or (str(status) if ok is False else ""), pending, started=status == "RUNNING" or None, ran=ran))


def _result_text(rec: dict) -> str:
    error = rec.get("error")
    return "\n".join(t for t in (text_of(error), _STAMPS.sub("", text_of(rec.get("content")))) if t)


def load(ref: Ref, budget: int = tail.DEFAULT_BUDGET, want: Optional[dict] = None) -> Session:
    scan, stats = _Scan(want), tail.TailStats()
    broke = False
    try:
        for line in tail.reverse_lines(ref.path, budget, stats) if contained(ref.path, root()) else ():
            rec = tail.parse(line, stats)
            if rec is None:
                continue
            try:
                scan.feed(rec)
            except HOSTILE:
                stats.bad_json += 1
            if scan.done:
                broke = True
                break
    except OSError as e:
        problem(NAME, e)
    scan.sig.context_window = known_window(scan.model)
    goal = ""
    if scan.col.want.get("user") and stats.bytes_read:
        # the CLI drops old steps from transcript.jsonl when it compacts; its sibling keeps them for longer
        full = os.path.join(os.path.dirname(ref.path), "transcript_full.jsonl")
        goal = (head_goal(full, scan.head_user) if contained(full, root()) else "") or head_goal(ref.path, scan.head_user)
    return Session(ref=ref, signals=scan.sig, events=scan.col.events(), model=scan.model, last_active=scan.last_active,
                   bytes_scanned=stats.bytes_read, truncated=stats.unread(broke) and stats.bytes_read > 0,
                   start_unread=stats.start_unread(broke), goal=goal)


def launch(prompt: str) -> List[str]:
    return ["agy", "-i", prompt]


def resume(session_id: str) -> List[str]:
    return ["agy", "--conversation", session_id]
