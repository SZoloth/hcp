"""Devin CLI adapter: <root>/sessions.db (sqlite, read-only).

`message_nodes` is a tree: a fork or a revert leaves the abandoned turns in place as sibling branches. Only the chain
that ends at the session's `main_chain_id` is the conversation, so a load walks parent ids from there. A compaction
starts a new tree that repeats the system messages and may hold none of the user's, so the asks before it come from
the nodes written earlier. Every query is row-limited, and rows larger than tail.MAX_LINE are skipped.

Newer builds may keep sessions as cli/sessions/<id>/log.jsonl. hcp does not read that layout, and says so.
"""
from __future__ import annotations

import json
import os
import re
from contextlib import closing
from datetime import datetime, timezone
from typing import Dict, Iterator, List, NamedTuple, Optional

from hcp import tail
from hcp.adapters._common import (HOSTILE, as_int, contained, error_line, iso_ms, json_obj, known_window, open_ro, problem,
                                  real_int, same_dir, store_errors, text_of, user_text)
from hcp.model import Collector, Event, Ref, Session, Signals, assistant_event, env_path, fold, home, safe_id

NAME = "devin"
LABEL = "Devin CLI"
ENV = ("DEVIN_DATA_DIR",)

SHELL_TOOLS = ("exec", "bash", "shell", "run_command")
EDIT_TOOLS = ("edit", "write", "multi_edit", "apply_patch", "create_file", "str_replace")
PATH_KEYS = ("file_path", "path", "filePath")
MAX_SESSIONS = 1000        # newest sessions considered by discovery
MAX_CHAIN = 5000           # node ids walked to find the first ask; ids only, never their content
MAX_MESSAGES = 1000
MAX_OLDER = 5000           # nodes searched for the asks before a compaction
SIGNAL_MESSAGES = 40
HEAD_MESSAGES = 10
MAX_ROW = tail.MAX_LINE    # one message: a pasted image can stand in it
MAX_OUTCOME = 1 << 20
BATCH = 8                  # messages fetched between two looks at the byte budget
_EXIT = re.compile(r"(?:\A|\n)[^\w\n]{0,3}(?:exit code|exited with(?: exit)? code)[: ]{1,2}(-?\d{1,10})\W{0,4}\Z", re.I)   # the last line


def root() -> str:
    return env_path(*ENV) or os.path.join(env_path("XDG_DATA_HOME") or os.path.join(home(), ".local", "share"), "devin", "cli")


def _db_path() -> str:
    return os.path.join(root(), "sessions.db")


def _seconds(v: object) -> float:
    """Epoch seconds from seconds, milliseconds or an ISO 8601 string; 0.0 for anything else."""
    if isinstance(v, str):
        try:
            when = datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
            return (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).timestamp()
        except (ValueError, OverflowError):
            try:
                v = float(v)
            except ValueError:
                return 0.0
    if not isinstance(v, (int, float)) or isinstance(v, bool) or not 0 < v < 1e14:
        return 0.0
    return v / 1000.0 if v > 1e11 else float(v)


def _columns(db, table: str) -> set:
    return {r[1] for r in db.execute("PRAGMA table_info(%s)" % table)}


def _open():
    db = open_ro(_db_path())
    try:
        known = {"id", "working_directory", "last_activity_at"} <= _columns(db, "sessions") and \
            {"session_id", "node_id", "parent_node_id", "chat_message"} <= _columns(db, "message_nodes")
    except store_errors():
        db.close()
        raise
    if not known:
        db.close()
        raise ValueError("sessions.db has tables this version of hcp does not know")
    return db


def _has_store() -> bool:
    if os.path.lexists(_db_path()):
        if contained(_db_path(), root()):
            return True
        problem(NAME, ValueError("sessions.db is not a regular file inside the store; hcp will not follow it"))
        return False
    try:
        with os.scandir(os.path.join(root(), "sessions")) as it:
            if any(os.path.isfile(os.path.join(e.path, "log.jsonl")) for e, _ in zip(it, range(20))):
                problem(NAME, ValueError("sessions are in the sessions/<id>/log.jsonl layout, which hcp does not read"))
    except OSError:
        pass
    return False


def _refs(cwd: Optional[str], limit: int, sid: Optional[str] = None) -> List[Ref]:
    if not _has_store():
        return []
    try:
        with closing(_open()) as db:
            cols = _columns(db, "sessions")
            where = ["length(id) <= 128"]
            if "hidden" in cols:      # `/rm-session` hides a session instead of deleting it
                where.append("(hidden IS NULL OR hidden = 0)")
            if sid is not None:
                where.append("id = ?")
            dirs = "workspace_dirs" if "workspace_dirs" in cols else "NULL"
            rows = db.execute("SELECT id, working_directory, last_activity_at, CASE WHEN length(%s) < 65536 THEN %s END FROM sessions WHERE %s "
                              "ORDER BY last_activity_at DESC LIMIT ?" % (dirs, dirs, " AND ".join(where)),
                              ([sid] if sid is not None else []) + [MAX_SESSIONS]).fetchall()
    except store_errors() as e:
        problem(NAME, e)
        return []
    out = []
    for row_id, folder, active, more in rows:
        try:
            extra = json.loads(more) if isinstance(more, str) else []
        except (ValueError, RecursionError):
            extra = []
        dirs = [d for d in [folder] + (extra if isinstance(extra, list) else []) if isinstance(d, str) and d]
        hit = next((d for d in dirs if same_dir(d, cwd)), None)
        if safe_id(row_id) and (hit is not None or cwd is None):
            out.append(Ref(NAME, row_id, _db_path(), hit or "", _seconds(active)))
    out.sort(key=lambda r: -r.mtime)
    return out[:limit]


def discover(cwd: Optional[str] = None, limit: int = 20) -> List[Ref]:
    return _refs(cwd, limit)


def by_id(session_id: str) -> Optional[Ref]:
    found = _refs(None, 1, session_id) if safe_id(session_id) else []
    return found[0] if found else None


class Node(NamedTuple):
    message: dict
    at: float


class _Store:
    """The live chain of one session."""

    def __init__(self, db, sid: str, budget: int = tail.DEFAULT_BUDGET):
        self.db, self.sid, self.budget, self.bytes = db, sid, budget, 0
        self.seen = set()    # message ids already returned by `nodes`
        self.skipped = False    # a message was too large to read
        row = db.execute("SELECT main_chain_id FROM sessions WHERE id = ?", (sid,)).fetchone() \
            if "main_chain_id" in _columns(db, "sessions") else None
        leaf = row[0] if row else None
        if leaf is None or not db.execute("SELECT 1 FROM message_nodes WHERE session_id = ? AND node_id = ? LIMIT 1", (sid, leaf)).fetchone():
            row = db.execute("SELECT node_id FROM message_nodes WHERE session_id = ? ORDER BY node_id DESC LIMIT 1", (sid,)).fetchone()
            leaf = row[0] if row else None
        self.leaf = leaf

    def chain(self, limit: int) -> list:
        """Node ids from the leaf towards the root. The depth bound ends a cycle."""
        if self.leaf is None:
            return []
        return [r[0] for r in self.db.execute(
            "WITH RECURSIVE chain(node, depth) AS (SELECT ?, 0 UNION ALL "
            "SELECT m.parent_node_id, depth + 1 FROM chain JOIN message_nodes m ON m.session_id = ? AND m.node_id = node "
            "WHERE m.parent_node_id IS NOT NULL AND depth + 1 < ?) SELECT node FROM chain LIMIT ?",
            (self.leaf, self.sid, limit, limit))]

    def nodes(self, ids: list) -> List[Node]:
        """The messages of `ids`, in that order. Devin writes a message again after a compaction; each counts once."""
        at = "created_at" if "created_at" in _columns(self.db, "message_nodes") else "NULL"
        rows = {}
        for node, raw, when in self.db.execute(
                "SELECT node_id, CASE WHEN length(CAST(chat_message AS BLOB)) > ? THEN 0 ELSE chat_message END, %s "
                "FROM message_nodes WHERE session_id = ? AND node_id IN (%s) LIMIT ?"
                % (at, ",".join("?" * len(ids))), [MAX_ROW, self.sid] + ids + [len(ids)]):
            if raw == 0:
                self.skipped = True
                continue
            self.bytes += len(raw) if isinstance(raw, (str, bytes)) else 0
            rows[node] = Node(json_obj(raw), _seconds(when))
        out = []
        for node in ids:
            if node in rows:
                mid = rows[node].message.get("message_id")
                if not isinstance(mid, str) or mid not in self.seen:
                    out.append(rows[node])
                    self.seen.add(mid if isinstance(mid, str) else None)
        return out

    def outcomes(self, ids: List[str]) -> Dict[str, dict]:
        """tool call id -> its final update: ACP shaped, with a `status` and what the tool returned."""
        if not ids or not {"session_id", "tool_call_id", "tool_call_update_json"} <= _columns(self.db, "tool_call_state"):
            return {}
        out = {}
        for start in range(0, len(ids), 500):
            part = ids[start:start + 500]
            for cid, raw in self.db.execute(
                    "SELECT tool_call_id, tool_call_update_json FROM tool_call_state WHERE session_id = ? AND tool_call_id IN (%s) "
                    "AND length(CAST(tool_call_update_json AS BLOB)) <= ? LIMIT ?" % ",".join("?" * len(part)), [self.sid] + part + [MAX_OUTCOME, len(part)]):
                self.bytes += len(raw) if isinstance(raw, (str, bytes)) else 0
                out[cid] = json_obj(raw)
        return out

    def older_asks(self, ids: list, keep: int) -> List[str]:
        """The last `keep` things typed before the compaction that began this chain, newest first."""
        start = ids[-1]
        for node, message in zip(ids[::-1], self._each(ids[::-1])):    # the system messages the new tree repeats
            if message.get("role") != "system":
                break
            start = node
        if real_int(start) is None:
            return []
        return self._typed("node_id < ? AND node_id >= ?", [start, start - MAX_OLDER], "DESC", keep)

    def _each(self, ids: list) -> Iterator[dict]:
        for node in ids:
            row = self.db.execute("SELECT chat_message FROM message_nodes WHERE session_id = ? AND node_id = ? AND "
                                  "length(CAST(chat_message AS BLOB)) <= ? LIMIT 1", (self.sid, node, MAX_ROW)).fetchone()
            yield json_obj(row[0]) if row else {}

    def _typed(self, where: str, args: list, order: str, keep: int, rows_max: int = MAX_OLDER) -> List[str]:
        out = []     # type: List[str]
        rows = self.db.execute("SELECT chat_message FROM message_nodes WHERE session_id = ? AND %s AND length(CAST(chat_message AS BLOB)) <= ? "
                               "ORDER BY node_id %s LIMIT ?" % (where, order), [self.sid] + args + [MAX_ROW, rows_max])
        for (raw,) in rows:
            if self.bytes >= self.budget:
                break
            self.bytes += len(raw) if isinstance(raw, (str, bytes)) else 0
            text = _user(json_obj(raw)) if isinstance(raw, (str, bytes)) and "is_user_input" in str(raw) else ""
            if text and text not in out:      # every new tree writes the last asks again
                out.append(text)
                if len(out) >= keep:
                    break
        return out

    def first_ask(self) -> str:
        """The first thing typed into this session, whichever tree holds it."""
        return next(iter(self._typed("node_id >= 0", [], "ASC", 1, HEAD_MESSAGES)), "")

    def first_prompt(self) -> str:
        """The oldest line typed into this session, for a chain that starts after a compaction."""
        if not {"content", "session_id", "id"} <= _columns(self.db, "prompt_history"):
            return ""
        shell = " AND (is_shell IS NULL OR is_shell = 0)" if "is_shell" in _columns(self.db, "prompt_history") else ""
        rows = self.db.execute("SELECT content FROM prompt_history WHERE session_id = ? AND length(content) <= ?%s ORDER BY id LIMIT ?"
                               % shell, (self.sid, MAX_ROW, HEAD_MESSAGES))
        return next((t for t in (user_text(text_of(r[0])) for r in rows) if t and not t.startswith("/")), "")


def _metadata(message: dict) -> dict:
    return json_obj(message.get("metadata"))


def _user(message: dict) -> str:
    """The human's words. Devin marks the user messages it makes itself with `is_user_input: false`."""
    if message.get("role") != "user" or _metadata(message).get("is_user_input") is False:
        return ""
    return user_text(text_of(message.get("content")))


def _calls(message: dict) -> List[dict]:
    """[{id, name, args}] in either spelling: {id, name, arguments} or OpenAI's {id, function: {...}}."""
    out = []
    calls = message.get("tool_calls")
    for c in calls if isinstance(calls, list) else []:
        if isinstance(c, dict):
            fn = c.get("function") if isinstance(c.get("function"), dict) else c
            out.append({"id": c.get("id"), "name": str(fn.get("name") or ""), "args": json_obj(fn.get("arguments"))})
    return out


def _exit_code(update: dict, text: str) -> Optional[int]:
    for box in (update.get("rawOutput"), update.get("raw_output"), update):
        for key in ("exit_code", "exitCode"):
            if isinstance(box, dict) and real_int(box.get(key)) is not None:
                return box[key]
    found = _EXIT.search(text[-100:])
    return int(found.group(1)) if found else None


class _Scan:
    """State of one newest-first pass over the chain."""

    def __init__(self, want: Optional[dict]):
        self.col = Collector(want)
        self.updates: Dict[str, dict] = {}
        self.results: Dict[str, str] = {}
        self.sig = Signals()
        self.model = ""
        self.last_active = ""

    @property
    def done(self) -> bool:
        return self.col.full() and self.sig.context_tokens is not None

    def feed(self, node: Node) -> None:
        m = node.message
        if not self.last_active and node.at:
            self.last_active = iso_ms(node.at * 1000)
        role = m.get("role")
        if role == "user":
            self.col.add(Event("user", _user(m)))
        elif role == "tool" and isinstance(m.get("tool_call_id"), str):
            self.results.setdefault(m["tool_call_id"], text_of(m.get("content")))
        elif role == "assistant":
            meta = _metadata(m)
            if not self.model and isinstance(meta.get("generation_model"), str):
                self.model = meta["generation_model"]
            used = json_obj(meta.get("metrics"))
            total = sum(as_int(used.get(k)) for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens"))
            if self.sig.context_tokens is None and total > 0:
                self.sig.context_tokens = total
            for call in reversed(_calls(m)):
                self._tool(call)
            self.col.add(assistant_event(text_of(m.get("content"))))

    def _tool(self, call: dict) -> None:
        cid = call["id"] if isinstance(call["id"], str) else ""
        name, args, update = call["name"], call["args"], self.updates.get(cid, {})
        text = self.results.get(cid, "")
        code = _exit_code(update, text) if name in SHELL_TOOLS else None
        failed = update.get("status") == "failed" or code not in (None, 0)
        if name in SHELL_TOOLS:
            cmd = args.get("command")
            if isinstance(cmd, list):
                cmd = " ".join(str(c) for c in cmd)
            if isinstance(cmd, str):     # "completed" without an exit code says only that the shell returned
                ok = False if failed else True if code == 0 else None
                self.col.add(Event("command", fold(cmd, 200), ok, error_line(text) if failed else ""))
        elif failed:
            self.col.add(Event("error", fold("%s: %s" % (name, error_line(text) or "failed"), 200)))
        elif name in EDIT_TOOLS:
            path = next((args[k] for k in PATH_KEYS if isinstance(args.get(k), str) and args[k]), "")
            self.col.add(Event("edit", path))


def _run(ref: Ref, db, budget: int, want: Optional[dict]) -> Session:
    store = _Store(db, ref.session_id, budget)
    signals_only = want == {}
    keep = SIGNAL_MESSAGES if signals_only else MAX_MESSAGES
    ids = store.chain(keep + 1 if signals_only else MAX_CHAIN)
    scan = _Scan(want)
    read = 0
    while read < min(keep, len(ids)) and store.bytes < budget and not scan.done:
        nodes = store.nodes(ids[read:min(keep, read + BATCH)])
        read += BATCH
        if not signals_only:
            scan.updates = store.outcomes([c["id"] for n in nodes for c in _calls(n.message) if isinstance(c["id"], str)])
        for node in nodes:
            try:
                scan.feed(node)
            except HOSTILE:
                continue
            if scan.done:
                break
    asks = scan.col.want.get("user", 0)
    if asks and 0 < len(ids) <= read and not any(e.kind == "user" for e in scan.col.events()):
        for text in store.older_asks(ids, asks):
            scan.col.add(Event("user", text))
    goal = ""
    if scan.col.want.get("user") and ids:
        store.seen.clear()
        if len(ids) < MAX_CHAIN:
            goal = next((t for i in ids[::-1][:HEAD_MESSAGES] for t in (_user(n.message) for n in store.nodes([i])) if t), "")
        goal = goal or store.first_ask() or store.first_prompt()
    if not scan.model:
        row = db.execute("SELECT model FROM sessions WHERE id = ?", (ref.session_id,)).fetchone() if "model" in _columns(db, "sessions") else None
        scan.model = row[0] if row and isinstance(row[0], str) else ""
    scan.sig.context_window = known_window(scan.model)
    return Session(ref=ref, signals=scan.sig, events=scan.col.events(), model=scan.model, last_active=scan.last_active,
                   bytes_scanned=store.bytes, truncated=store.skipped or len(ids) > read and not scan.done, goal=goal)


def load(ref: Ref, budget: int = tail.DEFAULT_BUDGET, want: Optional[dict] = None) -> Session:
    if not _has_store():
        return Session(ref=ref)
    try:
        with closing(_open()) as db:
            return _run(ref, db, budget, want)
    except store_errors() as e:
        problem(NAME, e)
        return Session(ref=ref)


def launch(prompt: str) -> List[str]:
    return ["devin", "--", prompt]


def resume(session_id: str) -> List[str]:
    return ["devin", "-r", session_id]
