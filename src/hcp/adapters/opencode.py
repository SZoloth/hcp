"""OpenCode adapter: <root>/opencode.db (sqlite, two schema generations) or the legacy JSON file store.

Every query is read-only and row-limited: discovery reads one row per session, and a load reads
only the newest messages of one session and their parts. Rows larger than tail.MAX_LINE are skipped.
"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from typing import Dict, List, NamedTuple, Optional, Tuple
from urllib.parse import quote

from hcp import tail
from hcp.adapters.generic import RATE_LIMIT, env_window, first_line, iso_ms, user_text
from hcp.model import Collector, Event, Ref, Session, Signals, env_path, fold, home

NAME = "opencode"
LABEL = "OpenCode"
ENV = ("OPENCODE_DATA_DIR",)

SHELL_TOOLS = ("bash",)
EDIT_TOOLS = ("edit", "write", "patch")
WINDOWS = (("claude", 200_000), ("gpt-5", 400_000), ("gemini", 1_048_576))
MAX_MESSAGES = 200
SIGNAL_MESSAGES = 40
LEGACY_SCAN = 500
MAX_ROW = tail.MAX_LINE
ABORTED = "MessageAbortedError"


@dataclass(frozen=True)
class Schema:
    """Table and column names of one sqlite schema generation."""
    session: str
    message: str
    part: str
    role_col: str        # message column holding the role; "" means data.role
    message_order: str
    part_type_col: str   # part column holding the part type; "" means data.type
    part_order: str


V1 = Schema("session", "message", "part", "", "time_created DESC, id DESC", "", "time_created, id")
V2 = Schema("session_v2", "session_message", "session_part", "type", "seq DESC, time_created DESC, id DESC",
            "type", "ordinal")
SCHEMAS = (V2, V1)


class Msg(NamedTuple):
    id: str
    role: str
    created_ms: float
    data: dict


def root() -> str:
    explicit = env_path(*ENV)
    if explicit:
        return explicit
    return os.path.join(env_path("XDG_DATA_HOME") or os.path.join(home(), ".local", "share"), "opencode")


def _db_path() -> str:
    return os.path.join(root(), "opencode.db")


def _obj(raw: object) -> dict:
    if isinstance(raw, (bytes, bytearray)):
        raw = bytes(raw).decode("utf-8", errors="replace")
    try:
        data = json.loads(raw) if isinstance(raw, str) else None
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _num(v: object) -> float:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0


def _int(v: object) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) else 0


def _dict(v: object) -> dict:
    return v if isinstance(v, dict) else {}


class _Db:
    def __init__(self, path: str):
        self.path = path
        self.conn = sqlite3.connect("file:%s?mode=ro" % quote(path), uri=True, timeout=1.0)
        self.conn.text_factory = lambda b: b.decode("utf-8", errors="replace")
        try:
            names = {r[0] for r in self.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        except sqlite3.Error:
            self.conn.close()
            raise
        self.schemas = [s for s in SCHEMAS if {s.session, s.message, s.part} <= names]
        self.bytes = 0

    def close(self) -> None:
        self.conn.close()

    def _columns(self, table: str) -> set:
        return {r[1] for r in self.conn.execute("PRAGMA table_info(%s)" % table)}

    def sessions(self, s: Schema, cwd: Optional[str], limit: int, sid: Optional[str] = None) -> List[Ref]:
        cols = self._columns(s.session)
        where, args = [], []  # type: List[str], list
        if "parent_id" in cols:
            where.append("(parent_id IS NULL OR parent_id = '')")
        if "time_archived" in cols:
            where.append("(time_archived IS NULL OR time_archived = 0)")
        if cwd is not None:
            where.append("directory = ?")
            args.append(cwd)
        if sid is not None:
            where.append("id = ?")
            args.append(sid)
        sql = "SELECT id, directory, time_updated FROM %s%s ORDER BY time_updated DESC LIMIT ?" % (
            s.session, " WHERE " + " AND ".join(where) if where else "")
        rows = self.conn.execute(sql, args + [limit]).fetchall()
        return [Ref(NAME, str(r[0]), self.path, r[1] if isinstance(r[1], str) else "", _num(r[2]) / 1000.0)
                for r in rows]

    def owner(self, sid: str) -> Optional[Schema]:
        for s in self.schemas:
            if self.conn.execute("SELECT 1 FROM %s WHERE id = ? LIMIT 1" % s.session, (sid,)).fetchone():
                return s
        return None


class _SqlStore:
    def __init__(self, db: _Db, schema: Schema):
        self.db, self.s = db, schema

    def messages(self, sid: str, limit: int) -> Tuple[List[Msg], bool]:
        s = self.s
        sql = "SELECT id, %s, time_created, data FROM %s WHERE session_id = ? AND length(data) <= ? " \
              "ORDER BY %s LIMIT ?" % (s.role_col or "NULL", s.message, s.message_order)
        rows = self.db.conn.execute(sql, (sid, MAX_ROW, limit + 1)).fetchall()
        out = []
        for mid, role, created, raw in rows[:limit]:
            self.db.bytes += len(raw or "")
            data = _obj(raw)
            out.append(Msg(str(mid), role if isinstance(role, str) else str(data.get("role") or ""),
                           _num(created), data))
        return out, len(rows) > limit

    def parts(self, sid: str, ids: List[str]) -> Dict[str, List[dict]]:
        if not ids:
            return {}
        s = self.s
        sql = "SELECT message_id, %s, data FROM %s WHERE session_id = ? AND message_id IN (%s) " \
              "AND length(data) <= ? ORDER BY %s" % (s.part_type_col or "NULL", s.part,
                                                      ",".join("?" * len(ids)), s.part_order)
        out = {}  # type: Dict[str, List[dict]]
        for mid, ptype, raw in self.db.conn.execute(sql, [sid] + ids + [MAX_ROW]):
            self.db.bytes += len(raw or "")
            data = _obj(raw)
            if "type" not in data and isinstance(ptype, str):
                data["type"] = ptype
            out.setdefault(str(mid), []).append(data)
        return out

    @property
    def bytes(self) -> int:
        return self.db.bytes


class _FileStore:
    """The legacy layout: storage/message/<session>/<msg>.json and storage/part/<msg>/<part>.json."""

    def __init__(self, storage: str):
        self.storage = storage
        self.bytes = 0

    def _read(self, path: str) -> dict:
        try:
            if os.path.getsize(path) > MAX_ROW:
                return {}
            with open(path, "rb") as f:
                raw = f.read()
        except OSError:
            return {}
        self.bytes += len(raw)
        return _obj(raw)

    @staticmethod
    def _names(directory: str) -> List[str]:
        try:
            return sorted(n for n in os.listdir(directory) if n.endswith(".json"))
        except OSError:
            return []

    def messages(self, sid: str, limit: int) -> Tuple[List[Msg], bool]:
        directory = os.path.join(self.storage, "message", sid)
        names = self._names(directory)
        out = []
        for name in reversed(names[-limit:]):
            data = self._read(os.path.join(directory, name))
            created = _num(_dict(data.get("time")).get("created"))
            out.append(Msg(str(data.get("id") or name[:-5]), str(data.get("role") or ""), created, data))
        return out, len(names) > limit

    def parts(self, sid: str, ids: List[str]) -> Dict[str, List[dict]]:
        out = {}  # type: Dict[str, List[dict]]
        for mid in ids:
            directory = os.path.join(self.storage, "part", mid)
            out[mid] = [self._read(os.path.join(directory, n)) for n in self._names(directory)]
        return out


def _window(model: str) -> Optional[int]:
    override = env_window()
    if override:
        return override
    low = model.lower()
    for key, size in WINDOWS:
        if key in low:
            return size
    return None


def _model_id(data: dict) -> str:
    m = data.get("modelID") or data.get("model")
    if isinstance(m, dict):
        m = m.get("id") or m.get("modelID")
    return m if isinstance(m, str) else ""


def _text_parts(parts: List[dict]) -> List[str]:
    return [p["text"] for p in parts
            if p.get("type") == "text" and isinstance(p.get("text"), str)
            and not p.get("synthetic") and not p.get("ignored")]


class _Scan:
    """State of one newest-first pass over OpenCode messages."""

    def __init__(self, want: Optional[dict]):
        self.col = Collector(want)
        self.replied = False
        self.ctx: Optional[int] = None
        self.limited = False
        self.note = ""
        self.model = ""
        self.last_active = ""

    @property
    def done(self) -> bool:
        return self.col.full() and self.ctx is not None and self.replied

    def feed(self, m: Msg, parts: List[dict]) -> None:
        if not self.last_active:
            self.last_active = iso_ms(m.created_ms or _num(_dict(m.data.get("time")).get("created")))
        if m.role == "user":
            text = m.data.get("text") if isinstance(m.data.get("text"), str) else " ".join(_text_parts(parts))
            self.col.add(Event("user", user_text(text)))
        elif m.role == "assistant":
            self._assistant(m.data, parts)

    def _assistant(self, data: dict, parts: List[dict]) -> None:
        err = data.get("error")
        if isinstance(err, dict):
            self._error(err)
        else:
            self.replied = True
        model = _model_id(data)
        if model and not self.model:
            self.model = model
        tokens = _dict(data.get("tokens"))
        if self.ctx is None:
            cache = _dict(tokens.get("cache"))
            total = (_int(tokens.get("input")) + _int(tokens.get("output"))
                     + _int(cache.get("read")) + _int(cache.get("write")))
            if total:
                self.ctx = total
        for p in reversed(parts):
            if p.get("type") == "tool" or isinstance(p.get("state"), dict):
                self._tool(p)
        text = " ".join(_text_parts(parts))
        self.col.add(Event("assistant", fold(text, 280)))

    def _error(self, err: dict) -> None:
        name = str(err.get("name") or "")
        if name == ABORTED:
            return
        d = _dict(err.get("data"))
        message = str(d.get("message") or "")
        self.col.add(Event("error", fold("%s: %s" % (name, message) if message else name, 200)))
        probe = " ".join(str(x) for x in (d.get("statusCode"), name, message, d.get("responseBody")) if x)
        if not self.replied and not self.limited and RATE_LIMIT.search(probe):
            self.limited, self.note = True, fold(message or name, 160)

    def _tool(self, p: dict) -> None:
        name = str(p.get("tool") or p.get("name") or "").lower()
        state = _dict(p.get("state"))
        status = state.get("status")
        inp = _dict(state.get("input"))
        detail = first_line(state.get("error") or state.get("output"))
        if name in SHELL_TOOLS:
            cmd = inp.get("command")
            if not isinstance(cmd, str):
                return
            code = _dict(state.get("metadata")).get("exit")
            if status == "error" or (status == "completed" and isinstance(code, int) and code != 0):
                ok = False
            else:
                ok = True if status == "completed" else None
            self.col.add(Event("command", fold(cmd, 200), ok, detail if ok is False else ""))
        elif status == "error":
            self.col.add(Event("error", fold("%s: %s" % (name, detail) if detail else name, 200)))
        elif name in EDIT_TOOLS:
            for key in ("filePath", "path", "file_path"):
                if isinstance(inp.get(key), str) and inp[key]:
                    self.col.add(Event("edit", inp[key]))
                    break


def _run(ref: Ref, store, want: Optional[dict]) -> Session:
    scan = _Scan(want)
    limit = MAX_MESSAGES if scan.col.want else SIGNAL_MESSAGES
    msgs, more = store.messages(ref.session_id, limit)
    parts = store.parts(ref.session_id, [m.id for m in msgs]) if scan.col.want else {}
    broke = False
    for m in msgs:
        scan.feed(m, parts.get(m.id, []))
        if scan.done:
            broke = True
            break
    sig = Signals(
        context_tokens=scan.ctx,
        context_window=_window(scan.model),
        rate_limited=scan.limited,
        rate_limit_note=scan.note,
    )
    return Session(
        ref=ref,
        signals=sig,
        events=scan.col.events(),
        model=scan.model,
        last_active=scan.last_active,
        bytes_scanned=store.bytes,
        truncated=more and not broke,
    )


def _legacy_storage() -> str:
    return os.path.join(root(), "storage")


def _legacy_sessions(cwd: Optional[str], limit: int, sid: Optional[str] = None) -> List[Ref]:
    base = os.path.join(_legacy_storage(), "session")
    files = []
    try:
        for project in os.listdir(base):
            d = os.path.join(base, project)
            for name in os.listdir(d) if os.path.isdir(d) else []:
                if name.endswith(".json") and (sid is None or name[:-5] == sid):
                    try:
                        files.append((os.stat(os.path.join(d, name)).st_mtime, os.path.join(d, name)))
                    except OSError:
                        continue
    except OSError:
        return []
    files.sort(reverse=True)
    out = []
    for fmtime, path in files[:LEGACY_SCAN]:
        try:
            if os.path.getsize(path) > MAX_ROW:
                continue
            with open(path, "rb") as f:
                data = _obj(f.read())
        except OSError:
            continue
        t = _dict(data.get("time"))
        if data.get("parentID") or data.get("parent_id") or t.get("archived"):
            continue
        directory = data.get("directory") if isinstance(data.get("directory"), str) else ""
        if cwd is not None and directory != cwd:
            continue
        mtime = _num(t.get("updated")) / 1000.0 or fmtime
        out.append(Ref(NAME, str(data.get("id") or os.path.basename(path)[:-5]), path, directory, mtime))
        if len(out) >= limit:
            break
    out.sort(key=lambda r: r.mtime, reverse=True)
    return out


def _sql_sessions(cwd: Optional[str], limit: int, sid: Optional[str] = None) -> List[Ref]:
    try:
        with closing(_Db(_db_path())) as db:
            refs = [r for s in db.schemas for r in db.sessions(s, cwd, limit, sid)]
    except (sqlite3.Error, OSError, ValueError):
        return []
    refs.sort(key=lambda r: r.mtime, reverse=True)
    return refs[:limit]


def discover(cwd: Optional[str] = None, limit: int = 20) -> List[Ref]:
    if os.path.isfile(_db_path()):
        return _sql_sessions(cwd, limit)
    return _legacy_sessions(cwd, limit)


def by_id(session_id: str) -> Optional[Ref]:
    if not session_id:
        return None
    if os.path.isfile(_db_path()):
        found = _sql_sessions(None, 1, session_id)
    else:
        found = _legacy_sessions(None, 1, session_id)
    return found[0] if found else None


def load(ref: Ref, budget: int = tail.DEFAULT_BUDGET, want: Optional[dict] = None) -> Session:
    try:
        if ref.path.endswith(".json"):
            storage = os.path.dirname(os.path.dirname(os.path.dirname(ref.path)))
            return _run(ref, _FileStore(storage), want)
        with closing(_Db(ref.path)) as db:
            schema = db.owner(ref.session_id)
            if schema is None:
                return Session(ref=ref)
            return _run(ref, _SqlStore(db, schema), want)
    except (sqlite3.Error, OSError, ValueError):
        return Session(ref=ref)


def launch(prompt: str) -> List[str]:
    return ["opencode", "--prompt", prompt]


def resume(session_id: str) -> List[str]:
    return ["opencode", "--session", session_id]
