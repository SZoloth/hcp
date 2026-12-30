"""Helpers the adapters share."""
from __future__ import annotations

import json
import os
import re
import stat
import sys
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Tuple, Union

from hcp import tail
from hcp.model import TO, TURN, Edit, Event, env_path, fold, home

# What one hostile record can raise inside an adapter's per-record handling. The record is skipped.
HOSTILE = (TypeError, AttributeError, ValueError, KeyError, RecursionError)

# Stores that exist but could not be read, as "opencode: database is locked". An adapter never raises on a bad
# store; it notes the failure here, so the CLI can say "cannot read" where it would otherwise say "no session".
PROBLEMS: List[str] = []


def problem(harness: str, error: BaseException) -> None:
    line = "%s: %s" % (harness, fold(error, 160) or type(error).__name__)
    if line not in PROBLEMS:
        PROBLEMS.append(line)


def repo_root(cwd: str) -> str:
    """The nearest ancestor of `cwd` (itself included) holding a `.git` entry, else ''."""
    cur = os.path.realpath(cwd)
    while True:
        if os.path.exists(os.path.join(cur, ".git")):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            return ""
        cur = parent


def same_dir(recorded: object, cwd: Optional[str]) -> bool:
    """Whether a directory a store recorded is `cwd`, under either's symlinked spelling. None matches any."""
    if cwd is None:
        return True
    if not isinstance(recorded, str) or not os.path.isabs(recorded):
        return False
    try:
        return os.path.normpath(recorded) == os.path.abspath(cwd) or os.path.realpath(recorded) == os.path.realpath(cwd)
    except (OSError, ValueError):   # a stored path with a NUL byte
        return False


def contained(path: str, base: str) -> bool:
    """`path` is a regular file, not a symlink, and no symlink on the way takes it out of `base`."""
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return False
        top = os.path.realpath(base)
        return os.path.realpath(path).startswith(top.rstrip(os.sep) + os.sep)
    except (OSError, ValueError):
        return False


def uri_path(uri: object) -> str:
    """The local path of a file:// URI or an absolute path, "" for anything else."""
    if not isinstance(uri, str):
        return ""
    if uri.startswith("file://"):
        from urllib.parse import unquote
        uri = unquote(uri[7:])
        if re.match(r"/[A-Za-z]:", uri):
            uri = uri[1:]
    return uri if os.path.isabs(uri) else ""


def json_file(path: str, base: str, limit: int) -> object:
    """The parsed JSON of a small file inside `base`; None when it is missing, unsafe, too big or malformed."""
    if not contained(path, base):
        return None
    try:
        if os.path.getsize(path) > limit:
            return None
        with open(path, "rb") as f:
            return json.loads(f.read(limit + 1).decode("utf-8", errors="replace"))
    except (OSError, ValueError, RecursionError):
        return None


def json_obj(raw: object) -> dict:
    """`raw` when it is a dict, else the dict its JSON text holds, else {}."""
    if isinstance(raw, (bytes, bytearray)):
        raw = bytes(raw).decode("utf-8", errors="replace")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, RecursionError):
            return {}
    return raw if isinstance(raw, dict) else {}


def open_ro(path: str):
    """A read-only sqlite connection. A WAL database in a directory hcp cannot write to opens only as immutable;
    that is safe when no WAL holds newer rows, so it is tried only then."""
    import sqlite3
    from urllib.parse import quote
    uri = "file:%s?mode=ro" % quote(os.path.abspath(path))

    def connect(address: str):
        conn = sqlite3.connect(address, uri=True, timeout=1.0)
        conn.text_factory = lambda b: b.decode("utf-8", errors="replace")
        try:
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        except sqlite3.Error:
            conn.close()
            raise
        return conn

    try:
        return connect(uri)
    except sqlite3.OperationalError as e:
        wal = path + "-wal"
        if "unable to open" not in str(e) or os.path.exists(wal) and os.path.getsize(wal):
            raise
        return connect(uri + "&immutable=1")


def store_errors() -> tuple:
    """What a read of a store can raise. sqlite3 loads only once a database is in play."""
    try:
        import sqlite3
    except ImportError:
        return (OSError,) + HOSTILE
    return (sqlite3.Error, OSError) + HOSTILE


def app_config_dir() -> str:
    """Where desktop apps such as VS Code keep their per-user data."""
    if sys.platform == "darwin":
        return os.path.join(home(), "Library", "Application Support")
    if os.name == "nt":
        return env_path("APPDATA") or os.path.join(home(), "AppData", "Roaming")
    return env_path("XDG_CONFIG_HOME") or os.path.join(home(), ".config")


USER_NOISE = ("<", "Caveat:", "This session is being continued", "[Request interrupted", "# AGENTS.md instructions")
# What opens as harness text even in a record that the harness marks as typed: its own wrappers and notes.
_WRAPPER = re.compile(r"\[Request interrupted|</?(?:command-|local-command-|bash-|skill-format|tick\b|task-notification|remote-review|system-|user-prompt-|ide_|"
                      r"teammate-message|agent-message|cross-session-|channel\b|slack-|environment_|user_instructions|user_shell_|turn_aborted|INSTRUCTIONS)")
RATE_LIMIT = re.compile(r"\b429\b|RESOURCE_EXHAUSTED|quota|rate[\s_-]?limit|too many requests", re.I)
TEXT_TYPES = (None, "text", "input_text", "output_text")


def text_of(content: object) -> str:
    """The visible text of a message `content`: a string, a {text} part, or a list of those."""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        content = [content]
    if not isinstance(content, list):
        return ""
    out = []
    for part in content:
        if isinstance(part, str):
            out.append(part)
        elif isinstance(part, dict) and part.get("type") in TEXT_TYPES and isinstance(part.get("text"), str):
            out.append(part["text"])
    return "\n".join(t for t in out if t)


def _drop_reminders(text: str) -> str:
    """`text` without its <system-reminder> blocks. One that is never closed stays, and ends the search."""
    out, at = [], 0
    while True:
        start = text.find("<system-reminder>", at)
        end = text.find("</system-reminder>", start) if start >= 0 else -1
        if end < 0:
            return "".join(out) + text[at:]
        out.append(text[at:start])
        at = end + len("</system-reminder>")


def user_text(text: str, typed: bool = False) -> str:
    """What the human typed, on one line; "" when `text` is empty or harness-injected. A handoff that hcp wrote gives the
    messages of its record instead, each after TURN, and then what the human typed around it. `typed` says that the harness
    recorded the text as typed input, so that a tag which opens it is something the user pasted."""
    t = _drop_reminders(text or "").strip()
    noise = _WRAPPER.match(t) if typed else t.startswith(USER_NOISE)
    if not t or noise and not t.startswith("<hcp-record-"):   # someone can copy a prompt from its tag on
        return ""
    if "<hcp-record-" not in t and "# Handoff: " not in t:
        return fold(t)
    from hcp import handoff   # it imports the adapters
    parts = []   # type: List[str]
    for _ in range(handoff.MAX_TRIES):   # a turn can hold more than one
        record = handoff.unwrap(t)
        if record is None:
            break
        before, messages, t = record
        parts += (["user: " + before] if parts and before else [] if parts else [before]) + messages
    if not parts:
        return fold(t)
    parts.append("user: " + fold(t))   # last, because it also holds what a caller joins on
    return TURN.join(parts) if any(p not in ("", "user: ") for p in parts) else ""


def answer(question: object, reply: object) -> Event:
    """What the user said to a question of the agent's, or when refusing the call that `question` names."""
    asked, words = fold(question).replace(TO, " → "), fold(reply)
    return Event("user", asked + TO + words if asked and words else words, answer=True)


def refusal(tool: object, args: dict, reply: object) -> Event:
    return answer("%s: %s" % (tool or "tool", tool_call(tool, args).text), reply)   # its case is kept, for the scrubber to read


# The line that names a failure, strongest first: a tool's own error or failure marker, then any line
# that says something went wrong. Progress dots ("..F."), banners and exit-code lines never count.
_ERROR_MARK = re.compile(r"^(?:E\s{2,}|E\s+\w*(?:Error|Exception)|FAILED\b|FAIL\b|--- FAIL|error(?:\[\w+\])?:|Error:|ERROR\b|"
                         r"fatal:|panic:|[\w.]+(?:Error|Exception)\b:?|npm ERR!|✗|✘)")
_ERROR_WORD = re.compile(r"\b(?:error|errors|fail(?:ed|ure|s)?|fatal|panic|exception|denied|not found|no such|cannot|can't|"
                         r"unable|refused|timed out|timeout|killed|invalid|missing|unauthori[sz]ed|forbidden|"
                         r"expected|assert(?:ion)?|undefined|conflict|abort(?:ed)?)\b", re.I)
# Stack frames and test tallies sit next to the reason and never are it.
_NOISE_LINE = re.compile(r"^(?:Traceback \(most recent.*|File \".+\", line \d+.*|at \S.*[:(]\S*\d+\)?|(?:\[\w+\]\s*)?Tests? run:.*|Exit code:? -?\d+|Wall time|Process exited|[.sxFEs%\[\]0-9 ]+|Output:|Error: \(none\)|[=_\-*#~ ]{3,}.*[=_\-*#~ ]{3,}|"
                         r"[=_\-*#~]{3,})$", re.I)
# "ERROR: command exited with code 1" says that it failed, which `ok` says already. Used only when nothing else is left.
_ONLY_EXIT = re.compile(r"^(?:.*\b(?:exit(?:ed)?(?: with)?|failed with|returned)(?: an?)?(?: non-zero)?(?: exit)?(?: code| status)?:? -?\d+\W*|"
                        r"(?:npm ERR!|npm error) (?:code|errno|path|command|A complete log).*|.*\bELIFECYCLE\b.*|error: test failed, to rerun pass.*)$", re.I)
_LOG_PREFIX = re.compile(r"^(?:>\s+)+(?=\S)")
ERROR_SCAN = 4096    # characters read from each end of a long output


_FAILURE_HEADING = re.compile(r"^\s*\d+\)\s+\S")
# A line that announces the reason instead of giving it ("Testing failed:", "A request to the API failed.").
_ANNOUNCES = re.compile(r"(?::|\bfailed\.?)$", re.I)
_SPECIFIC = re.compile(r"[\d\"'`/]|\w\.\w")
_LIMIT = re.compile(r"\b(?:limit|max(?:imum)?|min(?:imum)?|expected|actual|peak|budget|threshold|waiting|\d+ of \d+)\b", re.I)
_GENERIC_ASSERT = re.compile(r"^Error: expect\(\w*\)\.[\w.]+\(\w*\)")   # the placeholder text of a matcher, no values
_MEASURED = re.compile(r"\d\s*(?:%|[KMGT]i?B\b|ms\b|s\b)|\b\d+\s*(?:of|/)\s*\d+\b")


def error_line(text: object, limit: int = 160) -> str:
    """The most informative line of a failed tool's output, folded to `limit`; "" when it holds none.

    A tool's own failure marker wins ("E   AssertionError: ...", "FAILED tests/x.py::t", "error[E0308]:",
    "fatal: ..."), then the first line with an error word, then the first line that is not noise. When the
    chosen line is indented under a numbered failure heading ("1) [webkit] › spec.ts:42 › applies coupon"),
    the heading comes with it, because it says which test and project failed. A line that only announces a
    reason ("Testing failed:") takes, or gives way to, the indented line under it, and one that names nothing specific
    ("error: timed out waiting for the condition") takes a measurement on the line above it.
    """
    s = str(text or "")
    if len(s) > 2 * ERROR_SCAN:
        head, end = s[:ERROR_SCAN], s[-ERROR_SCAN:]   # without the word that each cut may have halved: it can be a redaction marker
        s = head[:max(head.rfind(" "), head.rfind("\n")) + 1] + "\n" + re.sub(r"\A\S+", "", end)
    raw = [ln.rstrip() for ln in s.splitlines()]
    kept = [(i, ln) for i, ln in ((i, _LOG_PREFIX.sub("", ln.strip())) for i, ln in enumerate(raw)) if ln and not _NOISE_LINE.match(ln)]
    kept = [(i, ln) for i, ln in kept if not _ONLY_EXIT.match(ln)] or kept
    for pattern in (_ERROR_MARK, _ERROR_WORD):
        for n, (i, ln) in enumerate(kept):
            if pattern.search(ln):
                return fold(_with_context(raw, kept, n), limit)
    return fold(kept[0][1], limit) if kept else ""


def _with_context(raw: List[str], kept: List[Tuple[int, str]], n: int) -> str:
    """kept[n] joined with the neighbor that says what failed or why, when it has one (see `error_line`)."""
    def indent(at: int) -> int:
        return len(raw[at]) - len(raw[at].lstrip())

    i, line = kept[n]
    if n:
        j, above = kept[n - 1]
        if _FAILURE_HEADING.match(raw[j]) and indent(i) > indent(j):
            return above if _GENERIC_ASSERT.match(line) else above + " " + line
    if _ANNOUNCES.search(line) and n + 1 < len(kept) and indent(kept[n + 1][0]) > indent(i):
        below = kept[n + 1][1]
        return line + " " + below if _SPECIFIC.search(line) or not _SPECIFIC.search(below) else below
    if n and not _SPECIFIC.search(line) and _MEASURED.search(kept[n - 1][1]) and _LIMIT.search(kept[n - 1][1]):
        return line + " | " + kept[n - 1][1].rstrip(" .")
    return line


# What a call was for, by the names harnesses give the argument, best first: its own description, then its main argument.
_MAIN = ("description", "command", "cmd", "commandline", "pattern", "regex", "query", "url", "filepath", "targetfile", "absolutepath",
         "notebookpath", "relativeworkspacepath", "path", "directorypath", "searchpath", "prompt")
# Arguments that do not change what a command does or where. Any other argument makes two calls different runs.
_NOT_THE_RUN = {"description", "explanation", "justification", "timeout", "timeoutms", "yieldtimems", "maxoutputtokens", "requiresapproval",
                "runinbackground", "isbackground", "withescalatedpermissions", "sandboxpermissions", "dangerouslydisablesandbox"}
_COMMAND = ("command", "cmd", "commandline")
_OLD_NEW = (("oldstring", "newstring"), ("oldtext", "newtext"), ("oldstr", "newstr"))
_EVERY = ("replaceall", "allowmultiple", "expectedreplacements")   # more than one place: the reverse need not restore the file
_BACKGROUND = ("runinbackground", "isbackground")   # the arguments with which a call asks not to be waited for


def _key(name: object) -> str:
    return str(name).replace("_", "").lower()


def digest(*parts: object) -> str:
    import hashlib   # not at the top: status needs none
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode("utf-8", "replace")).hexdigest()


def edit(path: object, before: object, after: object) -> Tuple[Edit, ...]:
    """The evidence of one replacement, () when there is no path or no text on both sides: only such a one has an exact reverse."""
    if not all(isinstance(v, str) and v for v in (path, before, after)) or before == after:
        return ()
    return (Edit(str(path), digest(before), digest(after)),)


def _edits(args: dict) -> Tuple[Edit, ...]:
    given = {_key(k): v for k, v in args.items()}
    path = given.get("filepath") or given.get("path") or given.get("absolutepath")
    out = ()   # type: Tuple[Edit, ...]
    for part in [given] + [{_key(k): v for k, v in e.items()} for e in (given["edits"] if isinstance(given.get("edits"), list) else []) if isinstance(e, dict)]:
        if all(part.get(k) in (None, False) or real_int(part.get(k)) == 1 for k in _EVERY):
            out += tuple(e for old, new in _OLD_NEW for e in edit(path, part.get(old), part.get(new)))
    return out


def tool_call(tool: object, args: dict, ok: Optional[bool] = None, output: object = "", pending: bool = False, what: str = "",
              started: Optional[bool] = None, ran: bool = False, where: str = "") -> Event:
    """One tool call the agent made. `what` stands in for the argument that says what it was for. When no argument is known to say
    that, only the names of the arguments are carried: a value apart from its name can be a secret that no rule sees. The text and
    the output are passed on whole, because the envelope scrubs them before it cuts them. `started` says that the result is only the
    news that a job began; None leaves that to the call's own arguments. `ran` says that this is one shell command and that the store
    records that it ran and how it ended (not that it was refused, blocked or left running), and `where` is the directory it ran in."""
    given: Dict[str, str] = {}
    for key, value in args.items():
        if isinstance(value, list) and value and all(isinstance(v, str) for v in value):
            value = " ".join(value)
        if isinstance(value, str) and value.strip():
            given.setdefault(str(key).replace("_", "").lower(), value)
    command = (what or next((given[k] for k in _COMMAND if k in given), "")) if ran and ok is not None and not pending else ""
    what = what or next((given[k] for k in _MAIN if k in given), "")
    text = fold(uri_path(what) or what) or ("with " + fold(", ".join(map(str, args))) if args else "no arguments")
    name = tool if isinstance(tool, str) else ""
    if started is None:
        started = not pending and any(v is True and str(k).replace("_", "").lower() in _BACKGROUND for k, v in args.items())
    if started and ok is not False:
        return Event("call", text, None, "", name, pending=True, started=True)
    rest = {_key(k): v for k, v in args.items() if _key(k) not in _NOT_THE_RUN and _key(k) not in _COMMAND}
    return Event("call", text, ok, output if isinstance(output, str) else "", name, pending, command=command,
                 run=digest(name, where, command, rest) if command else "",
                 place=digest(name, where, rest) if command else "",
                 edits=_edits(args) if ok and not pending else ())


def as_int(v: object) -> int:
    """`v` when it is a real integer (not a bool) of a size a counter can have, else 0."""
    return v if isinstance(v, int) and not isinstance(v, bool) and abs(v) < 1 << 53 else 0


def real_int(v: object) -> Optional[int]:
    """`v` when it is a real integer (JSON `true` and `false` are not), else None: an unknown value."""
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def context_window_override() -> Optional[int]:
    """HCP_CONTEXT_WINDOW as a positive integer, or None when unset or invalid."""
    raw = env_path("HCP_CONTEXT_WINDOW")
    try:
        n = int(raw) if raw else 0
    except ValueError:
        return None
    return n if n > 0 else None


# Context windows by model family. Claude 4.6 and later (opus, sonnet, haiku, fable, mythos, all 5.x) have a native 1M
# window; earlier Claude has 200k. The version is parsed, not substring-matched, so "claude-3-5-sonnet" and
# "claude-sonnet-4-20250514" (a date, not a minor version) stay at 200k.
# The first key found in the name wins, so a longer name stands before the one it starts with.
WINDOWS = (("gemini", 1_048_576), ("gpt-5.4-mini", 400_000), ("gpt-5.4-nano", 400_000), ("gpt-5.4", 1_050_000), ("gpt-5", 400_000),
           ("swe-2-flash", 262_144))   # Devin lists no window for its other SWE-2 models
# A harness may also drop the vendor ("opus-5.6") or mark the long window itself ("claude-opus-4-5[1m]").
CLAUDE_WINDOW, LARGE_CLAUDE_WINDOW = 200_000, 1_000_000
LARGE_CLAUDE = (4, 6)
_CLAUDE_AFTER = re.compile(r"(?<![a-z])(?:opus|sonnet|haiku|fable|mythos)[-_. ]?(\d{1,2})(?!\d)(?:[-._](\d{1,2})(?!\d))?")
_CLAUDE_BEFORE = re.compile(r"claude[-_. ](\d{1,2})(?!\d)(?:[-._](\d{1,2})(?!\d))?[-_. ](?:opus|sonnet|haiku|fable|mythos)")


def model_window(model: str) -> Optional[int]:
    """The context window the model family gives, None for an unknown model. Ignores HCP_CONTEXT_WINDOW."""
    low = (model or "").lower()
    m = _CLAUDE_AFTER.search(low) or _CLAUDE_BEFORE.search(low)
    if "claude" in low or m:
        if "[1m]" in low or m and (int(m.group(1)), int(m.group(2) or 0)) >= LARGE_CLAUDE:
            return LARGE_CLAUDE_WINDOW
        return CLAUDE_WINDOW
    for key, size in WINDOWS:
        if key in low:
            return size
    return None


def known_window(model: str) -> Optional[int]:
    """The window HCP_CONTEXT_WINDOW or the model family gives, None for an unknown model."""
    return context_window_override() or model_window(model)


def unquote_json(raw: Union[bytes, str]) -> str:
    """The text of a JSON string body (the bytes between its quotes), "" when it does not decode."""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    try:
        return json.loads('"' + raw + '"')
    except ValueError:
        return ""


def iso_ms(ms: object) -> str:
    """Epoch milliseconds as an ISO 8601 UTC string, "" when not a usable number."""
    if isinstance(ms, bool) or not isinstance(ms, (int, float)):
        return ""
    try:
        dt = datetime.fromtimestamp(ms / 1000.0, timezone.utc)
    except (OverflowError, OSError, ValueError):
        return ""
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def session_files(directory: str, suffixes: Tuple[str, ...] = (".jsonl",), prefix: str = "") -> List[Tuple[float, str]]:
    """(mtime, path) for each regular file in `directory` named `prefix`*`suffixes`; [] when unreadable."""
    out: List[Tuple[float, str]] = []
    try:
        with os.scandir(directory) as it:
            for e in it:
                if e.name.startswith(prefix) and e.name.endswith(suffixes) and e.is_file():
                    try:
                        out.append((e.stat().st_mtime, e.path))
                    except OSError:
                        continue
    except OSError:
        pass
    return out


WIDE_HEAD_BYTES = 512 << 10    # the retry read when the first HEAD_BYTES hold no human ask


def _first_ask(data: bytes, full: bool, user_of: Callable[[dict], str], marker: bytes) -> str:
    lines = data.split(b"\n")
    if full:
        lines.pop()   # the last line is cut by the head read
    for line in lines:
        if not line.strip() or (marker and marker not in line):
            continue
        rec = tail.parse(line)
        if rec is None:
            continue
        try:
            text = user_of(rec)
        except HOSTILE:
            continue
        if text:
            return text
    return ""


def head_goal(path: str, user_of: Callable[[dict], str], marker: bytes = b"") -> str:
    """The first human ask at the head of a JSONL transcript, "" when there is none.

    The reverse scan keeps only the newest asks and can run out of budget long before the start of
    a large file, so the session's original goal is read from the head instead. It is nearly always in
    the first tail.HEAD_BYTES. An interactive Codex rollout puts session metadata, project instructions
    and environment records first, so when that read is full and holds no ask, one bounded read of
    WIDE_HEAD_BYTES follows. `user_of` maps one record to its cleaned user text ("" for any other
    record); `marker` skips lines that lack it.
    """
    for size in (tail.HEAD_BYTES, WIDE_HEAD_BYTES):
        data = tail.head(path, size)
        full = len(data) >= size
        text = _first_ask(data, full, user_of, marker)
        if text or not full:
            return text
    return ""
