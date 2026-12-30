"""OpenCode adapter: <root>/opencode.db (sqlite, two schema generations) or the legacy JSON file store.

Every query is read-only and row-limited: discovery reads one row per session, and a load reads
only the newest messages of one session and their parts. Rows larger than tail.MAX_LINE are skipped.
"""
from __future__ import annotations

import json
import os
from contextlib import closing
from dataclasses import dataclass
from typing import Dict, List, NamedTuple, Optional, Tuple

from hcp import tail
from hcp.adapters._common import (HOSTILE, RATE_LIMIT, answer, as_int, iso_ms, known_window, problem, real_int,
                                  text_of, tool_call, user_text)
from hcp.model import Collector, Event, Ref, Session, Signals, assistant_event, env_path, fold, home, safe_id

NAME = "opencode"
LABEL = "OpenCode"
ENV = ("OPENCODE_DATA_DIR",)

SHELL_TOOLS = ("bash", "shell")
MAX_MESSAGES = 200
SIGNAL_MESSAGES = 40
MAX_DIRECTORIES = 50   # recent session directories checked for a symlinked spelling of the one asked for
HEAD_MESSAGES = 10     # oldest messages read for the session's first ask
BATCH = 8              # messages whose parts are read between two looks at the byte budget
LEGACY_SCAN = 500
MAX_ROW = tail.MAX_LINE   # a message or a text part
MAX_PART = 1 << 20        # any other part: a tool result or a file
HEAD_BUDGET = MAX_ROW     # bytes read for the first ask, apart from the scan's own
ABORTED = "MessageAbortedError"
# Whether a part holds text, for a schema without a type column.
_TEXT_PART_SQL = "instr(replace(substr(CAST(data AS TEXT), 1, 500), ' ', ''), '\"type\":\"text\"') > 0"
# model.SAFE_ID as SQL, so ids that fail it do not use up a query's LIMIT.
_SAFE_ID_SQL = "(length(id) <= 128 AND id GLOB '[A-Za-z0-9]*' AND id NOT GLOB '*[^A-Za-z0-9._:-]*')"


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
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _cwd_variants(cwd: Optional[str]) -> Optional[List[str]]:
    """The absolute `cwd` and its realpath (a symlinked directory is recorded under either); None for no filter."""
    if cwd is None:
        return None
    p = os.path.abspath(cwd)
    return sorted({p, os.path.realpath(p)})


def _respelled(recorded: List[str], wanted: List[str]) -> List[str]:
    """The `recorded` directories that are `wanted` ones spelled through a symlink the caller did not type:
    a session started in ~/link, looked up as its target, as `link/sub/..`, or from a subdirectory."""
    out = []
    for d in recorded:
        try:
            if d not in wanted and os.path.isabs(d) and os.path.realpath(d) in wanted:
                out.append(d)
        except (OSError, ValueError):   # a stored path with a NUL byte
            continue
    return out


def _num(v: object) -> float:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0


def _size(raw: object) -> int:
    return len(raw) if isinstance(raw, (str, bytes, bytearray)) else 0


def _dict(v: object) -> dict:
    return v if isinstance(v, dict) else {}


def _store_errors() -> tuple:
    """What a read of a store can raise. sqlite3 loads only once a database is in play."""
    try:
        import sqlite3
    except ImportError:
        return (OSError,) + HOSTILE
    return (sqlite3.Error, OSError) + HOSTILE


class _Db:
    def __init__(self, path: str):
        import sqlite3
        from urllib.parse import quote
        self.path = path
        self.conn = sqlite3.connect("file:%s?mode=ro" % quote(path), uri=True, timeout=1.0)
        self.conn.text_factory = lambda b: b.decode("utf-8", errors="replace")
        try:
            names = {r[0] for r in self.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        except sqlite3.Error:
            self.conn.close()
            raise
        self.schemas = [s for s in SCHEMAS if {s.session, s.message, s.part} <= names]
        if names and not self.schemas:
            problem(NAME, ValueError("opencode.db has tables this version of hcp does not know"))

    def close(self) -> None:
        self.conn.close()

    def _columns(self, table: str) -> set:
        return {r[1] for r in self.conn.execute("PRAGMA table_info(%s)" % table)}

    def sessions(self, s: Schema, cwds: Optional[List[str]], limit: int, sid: Optional[str] = None) -> List[Ref]:
        cols = self._columns(s.session)
        where: List[str] = [_SAFE_ID_SQL]
        args: list = []
        if "parent_id" in cols:
            where.append("(parent_id IS NULL OR parent_id = '')")
        if "time_archived" in cols:
            where.append("(time_archived IS NULL OR time_archived = 0)")
        if cwds is not None:
            recent = self.conn.execute("SELECT directory FROM %s GROUP BY directory ORDER BY MAX(time_updated) DESC LIMIT ?"
                                       % s.session, (MAX_DIRECTORIES,))
            cwds = cwds + _respelled([r[0] for r in recent if isinstance(r[0], str)], cwds)
            where.append("directory IN (%s)" % ",".join("?" * len(cwds)))
            args.extend(cwds)
        if sid is not None:
            where.append("id = ?")
            args.append(sid)
        sql = "SELECT id, directory, time_updated FROM %s%s ORDER BY time_updated DESC LIMIT ?" % (
            s.session, " WHERE " + " AND ".join(where) if where else "")
        rows = self.conn.execute(sql, args + [limit]).fetchall()
        return [Ref(NAME, str(r[0]), self.path, r[1] if isinstance(r[1], str) else "", _num(r[2]) / 1000.0)
                for r in rows if safe_id(str(r[0]))]

    def owner(self, sid: str) -> Optional[Schema]:
        for s in self.schemas:
            if self.conn.execute("SELECT 1 FROM %s WHERE id = ? LIMIT 1" % s.session, (sid,)).fetchone():
                return s
        return None


class _SqlStore:
    def __init__(self, db: _Db, schema: Schema):
        self.db, self.s = db, schema
        self.bytes, self.budget = 0, tail.DEFAULT_BUDGET
        self.skipped = False   # a message or a text was too large to read

    def messages(self, sid: str, limit: int, oldest: bool = False) -> Tuple[List[Msg], bool]:
        s = self.s
        order = s.message_order.replace(" DESC", " ASC") if oldest else s.message_order
        sql = "SELECT id, %s, time_created, CASE WHEN length(data) <= ? THEN data END FROM %s WHERE session_id = ? " \
              "ORDER BY %s LIMIT ?" % (s.role_col or "NULL", s.message, order)
        out = []  # type: List[Msg]
        for mid, role, created, raw in self.db.conn.execute(sql, (MAX_ROW, sid, limit + 1)):
            if len(out) == limit or out and self.bytes >= self.budget:
                return out, True
            self.skipped = self.skipped or raw is None
            self.bytes += _size(raw)
            data = _obj(raw)
            out.append(Msg(str(mid), role if isinstance(role, str) else str(data.get("role") or ""),
                           _num(created), data))
        return out, False

    def parts(self, sid: str, ids: List[str]) -> Dict[str, List[dict]]:
        if not ids:
            return {}
        s = self.s
        sql = "SELECT message_id, %s, CASE WHEN length(data) <= ? THEN data END FROM %s WHERE session_id = ? AND message_id IN (%s) " \
              "AND (length(data) <= ? OR %s) ORDER BY %s" % (
                  s.part_type_col or "NULL", s.part, ",".join("?" * len(ids)),
                  "%s = 'text'" % s.part_type_col if s.part_type_col else _TEXT_PART_SQL, s.part_order)
        out = {}  # type: Dict[str, List[dict]]
        for mid, ptype, raw in self.db.conn.execute(sql, [MAX_ROW, sid] + ids + [MAX_PART]):
            self.skipped = self.skipped or raw is None
            self.bytes += _size(raw)
            data = _obj(raw)
            if "type" not in data and isinstance(ptype, str):
                data["type"] = ptype
            out.setdefault(str(mid), []).append(data)
        return out


class _FileStore:
    """The legacy layout: storage/message/<session>/<msg>.json and storage/part/<msg>/<part>.json."""

    def __init__(self, storage: str):
        self.storage = storage
        self.bytes, self.budget = 0, tail.DEFAULT_BUDGET
        self.skipped = False

    def _read(self, path: str) -> dict:
        try:
            if os.path.getsize(path) > MAX_ROW:
                self.skipped = True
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

    def messages(self, sid: str, limit: int, oldest: bool = False) -> Tuple[List[Msg], bool]:
        directory = os.path.join(self.storage, "message", sid)
        names = self._names(directory)
        out = []
        for name in names[:limit] if oldest else reversed(names[-limit:]):
            if out and self.bytes >= self.budget:
                return out, True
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
    return known_window(model)


def _model_id(data: dict) -> str:
    m = data.get("modelID") or data.get("model")
    if isinstance(m, dict):
        m = m.get("id") or m.get("modelID")
    return m if isinstance(m, str) else ""


def _text_parts(parts: List[dict]) -> List[str]:
    return [p["text"] for p in parts
            if p.get("type") == "text" and isinstance(p.get("text"), str)
            and not p.get("synthetic") and not p.get("ignored")]


def _user(m: Msg, parts: List[dict]) -> str:
    text = m.data.get("text") if isinstance(m.data.get("text"), str) else " ".join(_text_parts(parts))
    return user_text(text)


def _goal(store, sid: str) -> str:
    """The first human ask of a session, from its oldest messages. It has a budget of its own: the scan of the newest
    ones can have spent the first."""
    store.budget = store.bytes + HEAD_BUDGET
    msgs, _ = store.messages(sid, HEAD_MESSAGES, oldest=True)
    for m in msgs:
        if m.role != "user":
            continue
        try:
            text = _user(m, store.parts(sid, [m.id]).get(m.id, []))
        except HOSTILE:
            continue
        if text:
            return text
    return ""


def _answers(p: dict) -> List[Event]:
    """What the user answered to the questions of one `question` call: a list of choices or typed words for each."""
    state = _dict(p.get("state"))
    asked, given = _dict(state.get("input")).get("questions"), _dict(state.get("metadata")).get("answers")
    if (p.get("tool") or p.get("name")) != "question" or not isinstance(asked, list) or not isinstance(given, list):
        return []
    return [answer(q.get("question"), ", ".join(w for w in words if isinstance(w, str)))
            for q, words in zip(asked, given) if isinstance(q, dict) and isinstance(words, list)]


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
            self.col.add(Event("user", _user(m, parts)))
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
            total = (as_int(tokens.get("input")) + as_int(tokens.get("output")) + as_int(tokens.get("reasoning"))
                     + as_int(cache.get("read")) + as_int(cache.get("write")))
            if total:
                self.ctx = total
        if self.col.replay:
            texts = []
            has_parts = any(_text_parts(parts))
            for p in reversed(parts):
                if p.get("type") == "tool" or isinstance(p.get("state"), dict):
                    self.col.add(assistant_event("\n".join(reversed(texts))))
                    texts.clear()
                    for event in reversed(_answers(p)):
                        self.col.add(event)
                    self._tool(p)
                else:
                    texts.extend(reversed(_text_parts([p])))
            self.col.add(assistant_event("\n".join(reversed(texts)) if has_parts else text_of(data.get("content"))))
            return
        spoke = False
        for p in reversed(parts):
            spoke = spoke or any(t.strip() for t in _text_parts([p]))
            if p.get("type") == "tool" or isinstance(p.get("state"), dict):
                for event in reversed(_answers(p)):
                    self.col.add(event)
                if not spoke:   # what stands before a text was not done after it
                    self._tool(p)
        # Schema V2 may keep the reply inline in `content` instead of in text parts.
        self.col.add(assistant_event("\n".join(_text_parts(parts)) or text_of(data.get("content"))))

    def _error(self, err: dict) -> None:
        name = str(err.get("name") or "")
        if name == ABORTED:
            return
        d = _dict(err.get("data"))
        message = str(d.get("message") or "")
        probe = " ".join(str(x) for x in (d.get("statusCode"), name, message, d.get("responseBody")) if x)
        if not self.replied and not self.limited and RATE_LIMIT.search(probe):
            self.limited, self.note = True, fold(message or name, 160)

    def _tool(self, p: dict) -> None:
        name = str(p.get("tool") or p.get("name") or "").lower()
        state = _dict(p.get("state"))
        status = state.get("status")
        ran = name in SHELL_TOOLS and real_int(_dict(state.get("metadata")).get("exit"))
        ok = False if status == "error" or status == "completed" and ran else True if status == "completed" else None
        args, meta = _dict(state.get("input")), _dict(state.get("metadata"))
        started = ok is True and real_int(meta.get("exit")) is None and (args.get("background") is True or meta.get("background") is True)
        self.col.add(tool_call(name, args, ok, state.get("error") or state.get("output") or text_of(state.get("content")),
                               pending=ok is None, started=started))


def _run(ref: Ref, store, want: Optional[dict], budget: int) -> Session:
    scan = _Scan(want)
    store.budget = budget
    limit = MAX_MESSAGES if scan.col.want else SIGNAL_MESSAGES
    msgs, more = store.messages(ref.session_id, limit)
    broke, parts = False, {}   # type: bool, Dict[str, List[dict]]
    for n, m in enumerate(msgs):
        if scan.col.want and n % BATCH == 0:
            if n and store.bytes >= budget:
                more = True
                break
            parts = store.parts(ref.session_id, [m.id for m in msgs[n:n + BATCH]])
        try:
            scan.feed(m, parts.get(m.id, []))
        except HOSTILE:
            pass
        if scan.done:
            broke = True
            break
    goal = _goal(store, ref.session_id) if scan.col.want.get("user") else ""   # before `skipped` and `bytes` are read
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
        truncated=store.skipped or more and not broke,
        start_unread=more and not broke,
        goal=goal,
    )


def _legacy_storage() -> str:
    return os.path.join(root(), "storage")


def _legacy_sessions(cwd: Optional[str], limit: int, sid: Optional[str] = None) -> List[Ref]:
    wanted = _cwd_variants(cwd)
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
        if wanted is not None and directory not in wanted and not _respelled([directory], wanted):
            continue
        mtime = _num(t.get("updated")) / 1000.0 or fmtime
        session_id = str(data.get("id") or os.path.basename(path)[:-5])
        if not safe_id(session_id):
            continue
        out.append(Ref(NAME, session_id, path, directory, mtime))
        if len(out) >= limit:
            break
    out.sort(key=lambda r: r.mtime, reverse=True)
    return out


def _sql_sessions(cwd: Optional[str], limit: int, sid: Optional[str] = None) -> List[Ref]:
    wanted = _cwd_variants(cwd)
    try:
        with closing(_Db(_db_path())) as db:
            refs = [r for s in db.schemas for r in db.sessions(s, wanted, limit, sid)]
    except _store_errors() as e:
        problem(NAME, e)
        return []
    refs.sort(key=lambda r: r.mtime, reverse=True)
    return refs[:limit]


def discover(cwd: Optional[str] = None, limit: int = 20) -> List[Ref]:
    if os.path.isfile(_db_path()):
        return _sql_sessions(cwd, limit)
    return _legacy_sessions(cwd, limit)


def by_id(session_id: str) -> Optional[Ref]:
    if not safe_id(session_id):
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
            return _run(ref, _FileStore(storage), want, budget)
        with closing(_Db(ref.path)) as db:
            schema = db.owner(ref.session_id)
            if schema is None:
                return Session(ref=ref)
            return _run(ref, _SqlStore(db, schema), want, budget)
    except _store_errors() as e:
        problem(NAME, e)
        return Session(ref=ref)


def launch(prompt: str) -> List[str]:
    return ["opencode", "--prompt", prompt]


def resume(session_id: str) -> List[str]:
    return ["opencode", "--session", session_id]
