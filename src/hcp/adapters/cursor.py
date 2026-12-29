"""Cursor adapter: chats ("composers") in the IDE's state.vscdb (sqlite, read-only).

Layout, relative to the user-data directory (the one that holds `User/`):

    User/globalStorage/state.vscdb          cursorDiskKV: `composerData:<id>` (one JSON per chat, with an
                                            ordered list of message headers) and `bubbleId:<id>:<bubble>`
                                            (one JSON per message or tool call)
    User/workspaceStorage/<hash>/workspace.json        {"folder": "file:///abs/path"}
    User/workspaceStorage/<hash>/state.vscdb           ItemTable `composer.composerData`: the chats of that folder

Discovery reads those small index rows and one `composerData` row per candidate chat, never a
conversation. A load reads only the newest bubbles it needs, in batches, and stops on the byte budget.
Every query is read-only and row-limited, and rows larger than tail.MAX_LINE are skipped.

Every field name Cursor owns is in the constants and the few small `_*` readers below, so a schema
change is a local edit.

`CURSOR_DATA_DIR` is the Cursor user-data directory, the one that holds `User/` (default: macOS
`~/Library/Application Support/Cursor`, Linux `$XDG_CONFIG_HOME/Cursor` or `~/.config/Cursor`, Windows
`%APPDATA%/Cursor`). The queries never use LIKE: cursorDiskKV can be many gigabytes, so every read is a
primary-key lookup (`key IN (...)`) or a key range (`key >= 'p:' AND key < 'p;'`) with a length bound.

Chat turn order comes in three generations, all read: `fullConversationHeadersOnly` in the composer row;
chunked `composerConvHeaders:<id>:000000...` rows when that list is empty (newer builds; the newest MAX_CHUNKS
rows are read, and the oldest one apart for the goal); and bubbles inline in `conversation` (oldest builds).

Launch and resume use the Cursor CLI (`cursor-agent`). The desktop IDE has no flag that takes a prompt
(`cursor <dir>` only opens a folder), so a handoff into the IDE is a paste of the resume prompt.
"""
from __future__ import annotations

import json
import os
import re
import sys
from contextlib import closing
from datetime import datetime, timezone
from typing import Dict, List, NamedTuple, Optional, Tuple
from urllib.parse import quote, unquote, urlparse

from hcp import tail
from hcp.adapters._common import HOSTILE, RATE_LIMIT, as_int, error_line, iso_ms, known_window, problem, real_int, user_text
from hcp.model import (Collector, Event, Ref, Session, Signals, assistant_event, env_path, fold, home,
                       safe_id)

NAME = "cursor"
LABEL = "Cursor"
ENV = ("CURSOR_DATA_DIR",)

# Store layout.
KV_TABLE = "cursorDiskKV"
ITEM_TABLE = "ItemTable"
COMPOSER_KEY = "composerData:"           # + composer id
HEADER_CHUNKS = "composerConvHeaders:%s:"    # + 000000, 000001, ... (newer builds)
BUBBLE_KEY = "bubbleId:%s:%s"            # composer id, bubble id
WORKSPACE_COMPOSERS = "composer.composerData"     # ItemTable key in a workspace db: {"allComposers": [...]}
GLOBAL_HEADERS = "composer.composerHeaders"       # ItemTable key in the global db (newer builds): same shape

# Bubble `type`.
USER, ASSISTANT = 1, 2

# A composer or header carrying any of these is not a conversation to hand off.
SKIP_FLAGS = ("isArchived", "isDraft", "isSubagent", "isBackground", "isBestOfNSubcomposer")
SKIP_PARENT = ("subagentInfo", "parentComposerId")

# Tools, matched on the lowercased `toolFormerData.name`.
SHELL_TOOLS = ("run_terminal_cmd_v2", "run_terminal_command_v2", "run_terminal_cmd", "run_terminal_command",
               "bash", "shell")
EDIT_TOOLS = ("edit_file", "edit_file_v2", "search_replace", "write", "write_file", "create_file",
              "apply_patch", "multi_edit", "multiedit", "reapply")
ARG_PATH_KEYS = ("target_file", "file_path", "path", "relative_workspace_path", "filePath", "relativeWorkspacePath",
                 "targetFile")
ARG_COMMAND_KEYS = ("command", "cmd")
ARG_PATCH_KEYS = ("patch", "input", "diff")
EXIT_KEYS = ("exitCode", "exit_code", "exitCodeV2")
DETAIL_KEYS = ("error", "stderr", "output", "message")
ERROR_KEYS = ("errorDetails", "error", "serverError")       # a bubble carrying one is a failed model call
ERROR_TEXT_KEYS = ("detail", "message", "generalMessage", "details", "title")
FAILED = ("error", "failed", "failure")
NOT_APPLIED = FAILED + ("cancelled", "canceled", "rejected", "aborted")
DONE = ("completed", "success", "done")      # a shell tool in NOT_APPLIED ran nothing: ok is False
_PATCH_FILE = re.compile(r"^\*\*\* (?:Update|Add|Delete) File: (.+)$", re.M)

DEFAULT_WINDOW = 200_000

# Bounds.
TIMEOUT = 1.0
MAX_ROW = tail.MAX_LINE                 # one bubble: a pasted image can stand in it
MAX_SCAN_ROW = 1 << 20                  # one `composerData` row of the fallback scan
MAX_INDEX_ROW = 8 << 20                 # a `composerData` row lists every bubble header: ~100 bytes each
MAX_META = 1 << 16                      # workspace.json
MAX_WORKSPACES = 2000
MAX_CANDIDATES = 400
MAX_SCAN = 200                          # composerData rows read by the global fallback scan
MAX_CHUNKS = 64                         # composerConvHeaders rows read per chat
MAX_BUBBLES = 1000
SIGNAL_BUBBLES = 40
HEAD_BUBBLES = 10                       # oldest bubbles read for the chat's first ask
HEAD_BUDGET = MAX_ROW                   # bytes of them
BATCH = 8
HEADER_BATCH = 4


class Candidate(NamedTuple):
    folder: str
    hint_ms: float


def root() -> str:
    explicit = env_path(*ENV)
    if explicit:
        return explicit
    h = home()
    if sys.platform == "darwin":
        return os.path.join(h, "Library", "Application Support", "Cursor")
    if sys.platform.startswith("win"):
        return os.path.join(env_path("APPDATA") or os.path.join(h, "AppData", "Roaming"), "Cursor")
    return os.path.join(env_path("XDG_CONFIG_HOME") or os.path.join(h, ".config"), "Cursor")


def _global_db() -> str:
    return os.path.join(root(), "User", "globalStorage", "state.vscdb")


def _workspace_dir() -> str:
    return os.path.join(root(), "User", "workspaceStorage")


def _failures() -> tuple:
    """What a damaged or locked store raises. Built on demand so importing this module loads no sqlite."""
    import sqlite3
    return (sqlite3.Error, OSError) + HOSTILE


# ---- Cursor's field names -------------------------------------------------------------------------------

def _num(v: object) -> float:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0


def _dict(v: object) -> dict:
    return v if isinstance(v, dict) else {}


def _json(raw: object) -> object:
    """The JSON value of a row (bytes or text), None when it is NULL, not text or not JSON."""
    if isinstance(raw, (bytes, bytearray)):
        raw = bytes(raw).decode("utf-8", errors="replace")
    try:
        return json.loads(raw) if isinstance(raw, str) else None
    except (ValueError, RecursionError):
        return None


def _obj(raw: object) -> dict:
    """A JSON object from a row value or {}."""
    data = _json(raw)
    return data if isinstance(data, dict) else {}


def _skippable(d: dict) -> bool:
    return any(d.get(k) for k in SKIP_FLAGS + SKIP_PARENT)


def _headers(listed: object) -> List[str]:
    """Bubble ids of a header list (`[{bubbleId, type}]`), oldest first."""
    return [h["bubbleId"] for h in listed if isinstance(h, dict) and isinstance(h.get("bubbleId"), str)] \
        if isinstance(listed, list) else []


def _chunk_ids(raw: object) -> List[str]:
    """Bubble ids of one `composerConvHeaders` row: a bare header list or {"headers": [...]}."""
    chunk = _json(raw)
    return _headers(chunk.get("headers") if isinstance(chunk, dict) else chunk)


def _inline(composer: dict) -> Tuple[List[str], Dict[str, dict]]:
    """Bubble ids oldest first and the bubbles stored inside the composer row itself (older builds keep
    the whole chat in `conversation`, middle builds a `conversationMap`)."""
    bubbles: Dict[str, dict] = {}
    order: List[str] = []
    conv = composer.get("conversation")
    if isinstance(conv, list):
        for i, b in enumerate(conv):
            if isinstance(b, dict):
                bid = b.get("bubbleId") if isinstance(b.get("bubbleId"), str) else "#%d" % i
                bubbles[bid] = b
                order.append(bid)
    for bid, b in _dict(composer.get("conversationMap")).items():
        if isinstance(bid, str) and isinstance(b, dict):
            bubbles.setdefault(bid, b)
    return order, bubbles


def _lexical(rich: object, depth: int = 8) -> str:
    """The text of a Lexical editor state (`richText`, a JSON string), "" when it holds none."""
    if isinstance(rich, str):
        try:
            rich = json.loads(rich)
        except (ValueError, RecursionError):
            return ""
    parts: List[str] = []

    def walk(node: object, left: int) -> None:
        if not isinstance(node, dict) or left <= 0:
            return
        if isinstance(node.get("text"), str):
            parts.append(node["text"])
        for child in node.get("children") or ():
            walk(child, left - 1)

    walk(_dict(rich).get("root"), depth)
    return " ".join(p for p in parts if p)


def _updated_ms(composer: dict) -> float:
    return _num(composer.get("lastUpdatedAt")) or _num(composer.get("createdAt"))


def _text(b: dict) -> str:
    """What a bubble says: `text`, else the plain text of its Lexical `richText`."""
    if isinstance(b.get("text"), str) and b["text"].strip():
        return b["text"]
    return _lexical(b.get("richText"))


def _created_ms(b: dict) -> float:
    """A bubble's `createdAt` (epoch ms, or an ISO 8601 string in newer builds) as epoch ms, 0.0 if unusable."""
    v = b.get("createdAt")
    if isinstance(v, str):
        s = re.sub(r"(\.\d{1,6})\d*", lambda m: m.group(1).ljust(7, "0"), v.strip())
        try:
            when = datetime.fromisoformat(s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s)
        except ValueError:
            return 0.0
        return (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).timestamp() * 1000.0
    return _num(v)


def _model(b: dict, composer: dict) -> str:
    for m in (b.get("modelInfo"), b.get("model"), _dict(composer.get("modelConfig"))):
        if isinstance(m, dict):
            m = m.get("modelName") or m.get("model") or m.get("id")
        if isinstance(m, str) and m:
            return m
    return ""


def _usage(b: dict) -> int:
    """Input plus output tokens of a bubble or composer `tokenCount` (a dict, or a bare total), 0 when none."""
    t = b.get("tokenCount")
    if isinstance(t, dict):
        return as_int(t.get("inputTokens")) + as_int(t.get("outputTokens"))
    return as_int(t)


def _strings(v: object, depth: int = 2) -> List[str]:
    """The strings in an error value, the ones Cursor words for people first."""
    if isinstance(v, str):
        return [v] if v else []
    if not isinstance(v, dict) or depth <= 0:
        return []
    out: List[str] = []
    for k in ERROR_TEXT_KEYS:
        out += _strings(v.get(k), depth - 1)
    out += [x for k, x in v.items() if k not in ERROR_TEXT_KEYS and isinstance(x, str) and x]
    out += [str(x) for k, x in v.items() if k not in ERROR_TEXT_KEYS and isinstance(x, int) and not isinstance(x, bool)]
    return out


def _error_message(b: dict) -> Tuple[str, str]:
    """(message, everything it says) of a failed model call, ("", "") when `b` is not one."""
    for key in ERROR_KEYS:
        v = b.get(key)
        if v:
            found = _strings(v)
            return (found[0] if found else key), " ".join(found + [key])
    return "", ""


def _args(tool: dict) -> dict:
    out: dict = {}
    for key in ("rawArgs", "params"):
        v = tool.get(key)
        out.update(v if isinstance(v, dict) else _obj(v))
    return out


def _result(tool: dict) -> dict:
    v = tool.get("result")
    return v if isinstance(v, dict) else _obj(v)


def _edit_paths(args: dict) -> List[str]:
    for key in ARG_PATH_KEYS:
        if isinstance(args.get(key), str) and args[key]:
            return [args[key]]
    for key in ARG_PATCH_KEYS:
        if isinstance(args.get(key), str):
            found = _PATCH_FILE.findall(args[key])
            if found:
                return [p.strip() for p in found[:5]]
    return []


def _window(model: str) -> int:
    return known_window(model) or DEFAULT_WINDOW


# ---- reading --------------------------------------------------------------------------------------------

def _size(raw: object) -> int:
    return len(raw) if isinstance(raw, (str, bytes, bytearray)) else 0


class _Db:
    """One state.vscdb opened read-only. Reads are keyed and row-limited."""

    def __init__(self, path: str):
        import sqlite3
        self.conn = sqlite3.connect("file:%s?mode=ro" % quote(path), uri=True, timeout=TIMEOUT)
        self.conn.text_factory = lambda b: b.decode("utf-8", errors="replace")
        self.bytes = 0
        self.budget = tail.DEFAULT_BUDGET   # only `bubbles` stops on it: index rows are few, and a chat left out would go unsaid
        self.unread: Optional[str] = None   # the first bubble that `bubbles` had no budget left for
        self.skipped = False                # a bubble was too large to read

    def close(self) -> None:
        self.conn.close()

    def item(self, key: str) -> dict:
        """ItemTable value `key` as a JSON object, {} when absent, oversized or not JSON."""
        row = self.conn.execute("SELECT value FROM %s WHERE key = ? AND length(value) <= ? LIMIT 1" % ITEM_TABLE,
                                (key, MAX_INDEX_ROW)).fetchone()
        return _obj(row[0]) if row else {}

    def kv(self, keys: List[str], cap: int) -> Dict[str, dict]:
        """cursorDiskKV rows for `keys` (at most 50) whose value is at most `cap` bytes, as JSON objects."""
        sql = "SELECT key, value FROM %s WHERE key IN (%s) AND length(value) <= ? LIMIT ?" % (
            KV_TABLE, ",".join("?" * len(keys)))
        out: Dict[str, dict] = {}
        for key, raw in self.conn.execute(sql, list(keys) + [cap, len(keys)]):
            self.bytes += _size(raw)
            data = _obj(raw)
            if data:
                out[str(key)] = data
        return out

    def key_range(self, prefix: str, cap: int, limit: int, newest: bool = False) -> List[Tuple[str, object]]:
        """(key, value) rows whose key starts with `prefix`, key ascending (descending when `newest`), as a key
        range on the primary key (never LIKE, which would scan the whole table). Values over `cap` bytes are
        not read."""
        upper = prefix[:-1] + chr(ord(prefix[-1]) + 1)
        sql = "SELECT key, value FROM %s WHERE key >= ? AND key < ? AND length(value) <= ? ORDER BY key %s LIMIT ?" % (
            KV_TABLE, "DESC" if newest else "")
        rows = self.conn.execute(sql, (prefix, upper, cap, limit)).fetchall()
        self.bytes += sum(_size(v) for _, v in rows)
        return [(str(k), v) for k, v in rows]

    def chunk_headers(self, sid: str) -> Tuple[List[str], Optional[List[str]]]:
        """(bubble ids oldest first, ids of the oldest chunk) from the chunked `composerConvHeaders:<id>:000000...`
        rows. A long chat's recent turns are the ones a handoff needs, so the ids come from the newest MAX_CHUNKS
        rows. The oldest chunk is None when every row was read, and otherwise it is read apart for the chat's goal."""
        prefix = HEADER_CHUNKS % sid
        rows = self.key_range(prefix, MAX_INDEX_ROW, MAX_CHUNKS, newest=True)
        first: Optional[List[str]] = None
        if len(rows) >= MAX_CHUNKS:
            oldest = self.key_range(prefix, MAX_INDEX_ROW, 1)
            if oldest and oldest[0][0] != rows[-1][0]:
                first = _chunk_ids(oldest[0][1])
        out: List[str] = []
        for _, raw in reversed(rows):
            out += _chunk_ids(raw)
        return out, first

    def has_chunks(self, sid: str) -> bool:
        prefix = HEADER_CHUNKS % sid
        row = self.conn.execute("SELECT 1 FROM %s WHERE key >= ? AND key < ? AND length(value) <= ? LIMIT 1" % KV_TABLE,
                                (prefix, prefix[:-1] + chr(ord(prefix[-1]) + 1), MAX_INDEX_ROW)).fetchone()
        return row is not None

    def composers(self, ids: List[str]) -> Dict[str, dict]:
        rows = self.kv([COMPOSER_KEY + i for i in ids], MAX_INDEX_ROW)
        return {k[len(COMPOSER_KEY):]: v for k, v in rows.items()}

    def bubbles(self, sid: str, ids: List[str]) -> Dict[str, dict]:
        """The bubbles of `ids`, read one at a time in that order. Once the budget is spent, `unread` names the first one left."""
        out: Dict[str, dict] = {}
        self.unread = None
        for n, i in enumerate(ids):
            if n and self.bytes >= self.budget:
                self.unread = i
                break
            key = BUBBLE_KEY % (sid, i)
            row = self.kv([key], MAX_ROW).get(key)
            if row:
                out[i] = row
            elif self.conn.execute("SELECT 1 FROM %s WHERE key = ? AND length(value) > ? LIMIT 1" % KV_TABLE, (key, MAX_ROW)).fetchone():
                self.skipped = True
        return out


def _cwd_variants(cwd: Optional[str]) -> Optional[List[str]]:
    """The absolute `cwd` and its realpath (a symlinked folder is recorded under either); None for no filter."""
    if cwd is None:
        return None
    p = os.path.abspath(cwd)
    return sorted({p, os.path.realpath(p)})


def _uri_path(uri: object) -> str:
    """The local path of a `file://` URI, "" for anything else (remote workspaces have no local path)."""
    if not isinstance(uri, str):
        return ""
    u = urlparse(uri)
    if u.scheme != "file":
        return ""
    p = unquote(u.path)
    if re.match(r"^/[A-Za-z]:", p):
        p = p[1:]
    return os.path.normpath(p) if p else ""


def _header_folder(entry: dict) -> str:
    """The folder of an entry of the global `composer.composerHeaders` list."""
    uri = _dict(entry.get("workspaceIdentifier")).get("uri")
    if isinstance(uri, dict):
        if uri.get("scheme") not in (None, "file"):
            return ""
        p = uri.get("fsPath") or uri.get("path")
        return os.path.normpath(p) if isinstance(p, str) and p else ""
    return _uri_path(uri)


def _workspaces() -> List[Tuple[str, str]]:
    """(folder, state db) of each local workspace, most recently used first."""
    rows = []
    try:
        with os.scandir(_workspace_dir()) as it:
            for n, e in enumerate(it):
                if n >= MAX_WORKSPACES:
                    break
                try:
                    db = os.path.join(e.path, "state.vscdb")
                    mtime = os.stat(db).st_mtime
                    meta = os.path.join(e.path, "workspace.json")
                    if os.path.getsize(meta) > MAX_META:
                        continue
                    with open(meta, "rb") as f:
                        folder = _uri_path(_obj(f.read()).get("folder"))
                except OSError:
                    continue
                if folder:
                    rows.append((mtime, folder, db))
    except OSError:
        return []
    rows.sort(reverse=True)
    return [(folder, db) for _, folder, db in rows]


def _matches(folder: str, wanted: Optional[List[str]]) -> bool:
    if wanted is None:
        return True
    return folder in wanted or os.path.realpath(folder) in wanted


def _candidates(gdb: _Db, wanted: Optional[List[str]]) -> Dict[str, Candidate]:
    """composer id -> (folder, last-updated hint) for the chats of `wanted` folders (all when None)."""
    found: Dict[str, Candidate] = {}

    def add(entry: object, folder: str) -> None:
        if not isinstance(entry, dict) or _skippable(entry):
            return
        sid = entry.get("composerId")
        if not safe_id(sid):
            return
        hint = _updated_ms(entry)
        old = found.get(sid)
        if old is None or hint > old.hint_ms:
            found[sid] = Candidate(folder or (old.folder if old else ""), hint)

    for folder, db_path in _workspaces():
        if not _matches(folder, wanted):
            continue
        try:
            with closing(_Db(db_path)) as db:
                entries = db.item(WORKSPACE_COMPOSERS).get("allComposers")
        except _failures() as e:
            problem(NAME, e)
            continue
        for entry in entries if isinstance(entries, list) else ():
            add(entry, folder)
    try:
        headers = gdb.item(GLOBAL_HEADERS).get("allComposers")
    except _failures() as e:
        problem(NAME, e)
        headers = None
    for entry in headers if isinstance(headers, list) else ():
        if isinstance(entry, dict):
            folder = _header_folder(entry)
            if (folder or wanted is None) and _matches(folder, wanted):
                add(entry, folder)
    return found


class _Turns(NamedTuple):
    order: List[str]              # bubble ids, oldest first
    inline: Dict[str, dict]       # bubbles stored in the composer row itself
    head: List[str]               # the ids the first ask is looked for in
    skipped: bool                 # header chunks older than `order` were left unread


def _turns(db: _Db, sid: str, composer: dict) -> _Turns:
    """The turn order and any inline bubbles, from whichever generation the chat uses."""
    order, first = _headers(composer.get("fullConversationHeadersOnly")), None
    if not order:
        order, first = db.chunk_headers(sid)
    inline_order, inline = _inline(composer)
    order = order or inline_order
    return _Turns(order, inline, order if first is None else first, first is not None)


def _fetch(db: _Db, sid: str, ids: List[str], inline: Dict[str, dict]) -> Dict[str, dict]:
    """The stored bubbles among `ids`; the ones the composer row already holds are not queried."""
    return db.bubbles(sid, [i for i in ids if i not in inline])


def _has_conversation(db: _Db, sid: str, composer: dict) -> bool:
    return bool(_headers(composer.get("fullConversationHeadersOnly")) or _inline(composer)[1] or db.has_chunks(sid))


def _ref(db: _Db, sid: str, composer: dict, cand: Optional[Candidate], path: str, fallback: float) -> Optional[Ref]:
    if _skippable(composer) or not _has_conversation(db, sid, composer):
        return None
    ms = max(_updated_ms(composer), cand.hint_ms if cand else 0.0)
    return Ref(NAME, sid, path, cand.folder if cand else "", ms / 1000.0 if ms else fallback)


def _scan_unindexed(gdb: _Db, seen: set, path: str, fallback: float) -> List[Ref]:
    """Chats no workspace lists (no folder open), by a capped range scan of the composerData rows."""
    out = []
    for key, raw in gdb.key_range(COMPOSER_KEY, MAX_SCAN_ROW, MAX_SCAN):
        sid = key[len(COMPOSER_KEY):]
        composer = _obj(raw)
        if sid in seen or not safe_id(sid) or not composer:
            continue
        ref = _ref(gdb, sid, composer, None, path, fallback)
        if ref:
            out.append(ref)
    return out


def discover(cwd: Optional[str] = None, limit: int = 20) -> List[Ref]:
    path = _global_db()
    if not os.path.isfile(path):
        return []
    wanted = _cwd_variants(cwd)
    try:
        fallback = os.stat(path).st_mtime
        with closing(_Db(path)) as gdb:
            cands = _candidates(gdb, wanted)
            ordered = sorted(cands.items(), key=lambda kv: kv[1].hint_ms, reverse=True)[:MAX_CANDIDATES]
            refs: List[Ref] = []
            for i in range(0, len(ordered), HEADER_BATCH):
                chunk = [sid for sid, _ in ordered[i:i + HEADER_BATCH]]
                for sid, composer in gdb.composers(chunk).items():
                    ref = _ref(gdb, sid, composer, cands.get(sid), path, fallback)
                    if ref:
                        refs.append(ref)
                if len(refs) >= limit:
                    break
            if wanted is None and len(refs) < limit:
                refs += _scan_unindexed(gdb, set(cands), path, fallback)
    except _failures() as e:
        problem(NAME, e)
        return []
    refs.sort(key=lambda r: r.mtime, reverse=True)
    return refs[:limit]


def by_id(session_id: str) -> Optional[Ref]:
    path = _global_db()
    if not safe_id(session_id) or not os.path.isfile(path):
        return None
    try:
        fallback = os.stat(path).st_mtime
        with closing(_Db(path)) as gdb:
            composer = gdb.composers([session_id]).get(session_id)
            if composer is None:
                return None
            return _ref(gdb, session_id, composer, _candidates(gdb, None).get(session_id), path, fallback)
    except _failures() as e:
        problem(NAME, e)
        return None


class _Scan:
    """State of one newest-first pass over a chat's bubbles."""

    def __init__(self, want: Optional[dict], composer: dict):
        self.col = Collector(want)
        self.composer = composer
        self.replied = False
        self.ctx: Optional[int] = None
        self.chat_ctx = _chat_context(composer)      # the composer row's own figure: the fallback
        self.limited = False
        self.note = ""
        self.model = ""
        self.last_active = ""

    @property
    def done(self) -> bool:
        return self.col.full() and (self.ctx is not None or self.chat_ctx is not None) and self.replied

    def feed(self, b: dict) -> None:
        if not self.last_active and _created_ms(b) > 0:
            self.last_active = iso_ms(_created_ms(b))
        kind = b.get("type")
        if kind == USER:
            self.col.add(Event("user", user_text(_text(b))))
        elif kind == ASSISTANT or isinstance(b.get("toolFormerData"), dict):
            self._assistant(b)

    def _assistant(self, b: dict) -> None:
        err, probe = _error_message(b)
        if err:
            self._error(err, probe)
        else:
            self.replied = True
        model = _model(b, self.composer)
        if model and not self.model:
            self.model = model
        if self.ctx is None and _usage(b):
            self.ctx = _usage(b)
        if isinstance(b.get("toolFormerData"), dict):
            self._tool(b["toolFormerData"])
        if not err and not b.get("isThought"):
            self.col.add(assistant_event(_text(b)))

    def _error(self, message: str, probe: str) -> None:
        self.col.add(Event("error", fold(message, 200)))
        if not self.replied and not self.limited and RATE_LIMIT.search(probe):
            self.limited, self.note = True, fold(message, 160)

    def _tool(self, tool: dict) -> None:
        name = str(tool.get("name") or "").lower()
        status = str(tool.get("status") or "").lower()
        args, res = _args(tool), _result(tool)
        if name in SHELL_TOOLS:
            cmd = next((args[k] for k in ARG_COMMAND_KEYS if isinstance(args.get(k), str)), None)
            if cmd is None:
                return
            code = next((c for c in map(real_int, (res.get(k) for k in EXIT_KEYS)) if c is not None), None)
            if status in NOT_APPLIED or (code is not None and code != 0):
                ok: Optional[bool] = False
            else:
                ok = True if status in DONE or code == 0 else None
            detail = _detail(tool, res) if ok is False and self.col.wants("command") else ""
            self.col.add(Event("command", fold(cmd, 200), ok, detail))
        elif status in FAILED:
            detail = _detail(tool, res) if self.col.wants("error") else ""
            self.col.add(Event("error", fold("%s: %s" % (name, detail) if detail else name, 200)))
        elif name in EDIT_TOOLS and status not in NOT_APPLIED:
            for p in reversed(_edit_paths(args)):     # newest first, like the scan
                self.col.add(Event("edit", p))


def _detail(tool: dict, res: dict) -> str:
    """The most informative line of a failed tool's own error or output, "" when it has none."""
    for source in (tool.get("error"), *(res.get(k) for k in DETAIL_KEYS)):
        detail = error_line(source) if isinstance(source, str) else ""
        if detail:
            return detail
    return ""


def _chat_context(composer: dict) -> Optional[int]:
    """Tokens in use according to the composer row: its `tokenCount`, else `contextUsagePercent` of a window
    that is actually known (a guessed window would invent the number)."""
    used = _usage(composer)
    if used:
        return used
    pct = composer.get("contextUsagePercent")
    window = known_window(_model({}, composer))
    if isinstance(pct, (int, float)) and not isinstance(pct, bool) and 0 < pct <= 100 and window:
        return int(window * pct / 100.0)
    return None


def _goal(db: _Db, sid: str, order: List[str], inline: Dict[str, dict]) -> str:
    """The first human ask of a chat, from its oldest bubbles. It is nearly always the first bubble, so
    the reads start at one row and grow, and stop at HEAD_BUBBLES. They have a budget of their own, because the scan
    of the newest bubbles can have spent the first one."""
    db.budget = db.bytes + HEAD_BUDGET
    stop, i, size = min(len(order), HEAD_BUBBLES), 0, 1
    while i < stop:
        chunk = order[i:min(i + size, stop)]
        i += len(chunk)
        size *= 2
        rows = _fetch(db, sid, chunk, inline)
        for bid in chunk:
            if bid == db.unread:   # a later ask is not the first one
                return ""
            b = rows.get(bid) or inline.get(bid)
            if not isinstance(b, dict) or b.get("type") != USER:
                continue
            try:
                text = user_text(_text(b))
            except HOSTILE:
                continue
            if text:
                return text
    return ""


def _run(ref: Ref, db: _Db, composer: dict, want: Optional[dict], budget: int) -> Session:
    scan = _Scan(want, composer)
    turns = _turns(db, ref.session_id, composer)
    order, inline = turns.order, turns.inline
    db.budget = budget
    limit = MAX_BUBBLES if scan.col.want else SIGNAL_BUBBLES
    newest = order[::-1]
    broke = spent = False
    stop, i, size = min(len(newest), limit), 0, 2     # small first reads: a signals-only load needs one bubble
    while i < stop:
        chunk = newest[i:min(i + size, stop)]
        i += len(chunk)
        size = min(size * 2, BATCH)
        rows = _fetch(db, ref.session_id, chunk, inline)
        for bid in chunk:
            if bid == db.unread:   # nothing older either: the messages must have no gap
                spent = True
                break
            b = rows.get(bid) or inline.get(bid)
            if b is None:
                continue
            try:
                scan.feed(b)
            except HOSTILE:
                pass
            if scan.done:
                broke = True
                break
        if broke or spent:
            break
        if db.bytes >= budget:
            spent = True
            break
    ctx = scan.ctx if scan.ctx is not None else scan.chat_ctx
    model = scan.model or _model({}, composer)
    goal = _goal(db, ref.session_id, turns.head, inline) if scan.col.want.get("user") else ""
    return Session(
        ref=ref,
        signals=Signals(
            context_tokens=ctx,
            context_window=_window(model) if ctx is not None else None,
            rate_limited=scan.limited,
            rate_limit_note=scan.note,
        ),
        events=scan.col.events(),
        model=model,
        last_active=scan.last_active or iso_ms(_updated_ms(composer)),
        bytes_scanned=db.bytes,
        truncated=db.skipped or not broke and (spent or len(newest) > limit or turns.skipped),
        goal=goal,
    )


def load(ref: Ref, budget: int = tail.DEFAULT_BUDGET, want: Optional[dict] = None) -> Session:
    try:
        with closing(_Db(ref.path)) as db:
            composer = db.composers([ref.session_id]).get(ref.session_id)
            if composer is None:
                return Session(ref=ref)
            return _run(ref, db, composer, want, budget)
    except _failures() as e:
        problem(NAME, e)
        return Session(ref=ref)


def launch(prompt: str) -> List[str]:
    return ["cursor-agent", prompt]


def resume(session_id: str) -> List[str]:
    return ["cursor-agent", "--resume", session_id]
