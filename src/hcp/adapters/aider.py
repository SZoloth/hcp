"""Aider adapter: .aider.chat.history.md in the repo, one Markdown log that every Aider run appends to.

Aider marks its own lines: `# aider chat started at <time>` opens a run, `#### ` starts a line the user typed and
`> ` one of Aider's messages. It ends both of those with two spaces, which tells them from a heading or a
quote in the model's reply. The log holds no id and no command output, so the id here comes from the path and the start time.

The file sits in the repo, so a cloned repo can carry one. A symlink, or a file that git tracks, is refused:
it is not a log that this user's Aider wrote here.
"""
from __future__ import annotations

import os
import re
import zlib
from typing import Dict, List, NamedTuple, Optional, Tuple

from hcp import tail
from hcp.adapters._common import RATE_LIMIT, contained, error_line, known_window, problem, repo_root, user_text
from hcp.model import Collector, Event, Ref, Session, Signals, assistant_event, env_path, fold

NAME = "aider"
LABEL = "Aider"
ENV = ("AIDER_CHAT_HISTORY_FILE",)

FILE = ".aider.chat.history.md"
MAX_SCAN = 8 << 20
_START = re.compile(r"# aider chat started at (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\s*\Z")
_MODEL = re.compile(r"(?:Main model|Model): (\S+) with ")
_TOKENS = re.compile(r"Tokens: ([\d.,]{1,15})([kM]?) sent\b.*?([\d.,]{1,15})([kM]?) received")
_EDITED = re.compile(r"Applied edit to (.+)")
_RAN = re.compile(r"Running (.+)")
_ADDED = re.compile(r"Added \d+ lines? of output to the chat")
_FIXING = re.compile(r"Attempt to fix (lint|test) errors\?")
_FAILED = re.compile(r"\b(?:litellm\.)?\w+(?:Error|Exception)\b|did not conform to the edit format|"
                     r"Exception while updating files|blocks? failed to match|exceeds? the .*token limit", re.I)
_SHELL = re.compile(r"(?:/(run|test)\s+|!)(.+)", re.S)
_ASKING = re.compile(r"/(?:ask|code|architect|context)\s+(.+)", re.S)
_FENCE = re.compile(r"(`{3,}|~{3,})(.*)", re.S)
_LIMITED = re.compile(r"litellm\.|\bRateLimitError\b")    # the provider's error, not a lint message about rate_limit.py
MAX_NOTE = 1000     # characters read of one of Aider's messages


class Block(NamedTuple):
    kind: str          # "user", "note" (Aider's own message) or "reply"
    lines: List[str]
    prose: List[str]   # `lines` without the fenced code


def _path(cwd: str) -> str:
    """The history of the repo at `cwd`. An absolute override outside it names no repo, so it is not used."""
    return os.path.join(os.path.abspath(cwd), env_path(*ENV) or FILE)


def root() -> str:
    return _path(repo_root(os.getcwd()) or os.getcwd())


def _ask(block: Block) -> str:
    """What the user asked for in a `user` block; "" for a slash command, a shell line or an empty prompt."""
    text = "\n".join(block.lines).strip()
    m = _ASKING.match(text)
    if m:
        text = m.group(1)
    return "" if text == "<blank>" or text.startswith(("/", "!")) else user_text(text)


def _kind(line: str) -> Tuple[str, str]:
    if line.endswith("  "):
        if line.startswith("####"):
            return "user", line[4:].strip()
        if line.startswith(">"):
            return "note", line[1:].strip()
    return "reply", line


def _is_command(line: str) -> bool:
    return line.startswith(("/", "!")) and not _ASKING.match(line)


def _blocks(newest_first: List[str]) -> List[Block]:
    """Aider's marks count only outside a code fence: a file quoted in a reply can hold the same ones. A fence that a
    reply leaves open lasts until the next closing one, so an ask in between is lost and never made up."""
    out: List[Block] = []
    fence = ""
    for line in reversed(newest_first):
        kind, text = ("reply", line) if fence else _kind(line)
        in_code = bool(fence)
        m = _FENCE.match(line) if kind == "reply" else None
        if m and not fence:
            fence, in_code = m.group(1), True
        elif m and m.group(1).startswith(fence) and not m.group(2).strip():
            fence = ""
        # A slash or shell command is one line, so what is typed after it is another prompt.
        command = kind == "user" and out and out[-1].kind == "user" and (text.startswith(("/", "!")) or _is_command(out[-1].lines[0]))
        if not out or out[-1].kind != kind or command:
            out.append(Block(kind, [], []))
        out[-1].lines.append(text)
        if not in_code:
            out[-1].prose.append(text)
    return out


_cache: Dict[tuple, tuple] = {}


def _last_run(path: str, budget: int = MAX_SCAN) -> Tuple[str, List[Block], tail.TailStats]:
    """(start time, blocks, stats) of the newest run in which the user asked for something."""
    st = os.stat(path)
    key = (path, st.st_size, st.st_mtime_ns, min(budget, MAX_SCAN))
    if key not in _cache:
        stats = tail.TailStats()
        lines: List[str] = []
        started = ""
        for raw in tail.reverse_lines(path, key[3], stats):
            line = raw.decode("utf-8", errors="replace").rstrip("\r")
            m = _START.match(line)
            if not m:
                lines.append(line)
                continue
            if any(b.kind == "user" and _ask(b) for b in _blocks(lines)):
                started = m.group(1)
                break
            lines = []
        _cache.clear()
        _cache[key] = (started, _blocks(lines), stats)
    return _cache[key]


def discover(cwd: Optional[str] = None, limit: int = 20) -> List[Ref]:
    """The newest run in `cwd`'s own history file. The logs are spread over repos, so None finds nothing."""
    if cwd is None or limit < 1:
        return []
    path = _path(cwd)
    if not os.path.lexists(path):
        return []
    if os.path.isabs(env_path(*ENV) or "") and not path.startswith(os.path.join(os.path.abspath(cwd), "")):
        return []
    if not contained(path, cwd):
        problem(NAME, ValueError("%s is a symlink or outside the repo; hcp will not follow it" % path))
        return []
    from hcp import gitinfo
    came_with_repo = gitinfo.tracked(path) if repo_root(cwd) else False
    if came_with_repo is not False:
        problem(NAME, ValueError("%s is committed to git, so it may be someone else's log; hcp will not read it" % path if came_with_repo
                                 else "git cannot say whether %s came with the repo; hcp will not read it" % path))
        return []
    try:
        started, blocks, _ = _last_run(path)
        if not any(b.kind == "user" and _ask(b) for b in blocks):
            return []
        real = os.path.realpath(path)
        sid = "%08x-%s" % (zlib.crc32((real + started).encode("utf-8", "replace")), re.sub(r"\D", "", started) or "run")
        return [Ref(NAME, sid, path, os.path.abspath(cwd), os.stat(path).st_mtime)]
    except OSError as e:
        problem(NAME, e)
        return []


def by_id(session_id: str) -> Optional[Ref]:
    """Only for the current directory; core also matches ids against the sessions of --cwd."""
    here = os.getcwd()
    return next((r for d in dict.fromkeys((here, repo_root(here) or here)) for r in discover(d) if r.session_id == session_id), None)


def _count(number: str, unit: str) -> int:
    try:
        return int(float(number.replace(",", "").rstrip(".")) * {"": 1, "k": 1000, "M": 1_000_000}[unit])
    except ValueError:
        return 0


class _Scan:
    """State of one newest-first pass over a run's blocks."""

    def __init__(self, want: Optional[dict]):
        self.col = Collector(want)
        self.sig = Signals()
        self.model = ""
        self.replied = False
        self.fed_back = False    # the block after this one says that command output went to the model

    def feed(self, b: Block) -> None:
        if b.kind == "reply":
            text = "\n".join(b.prose).strip()
            self.replied = self.replied or bool(text)
            self.col.add(assistant_event(text))
        elif b.kind == "user":
            m = _SHELL.match("\n".join(b.lines).strip())
            if m:   # Aider feeds a /test back to the model only when it failed; it logs no other exit status
                failed = m.group(1) == "test" and self.fed_back
                self.col.add(Event("command", fold(m.group(2), 200), False if failed else None))
            else:
                self.col.add(Event("user", _ask(b)))
            self.fed_back = False
        else:
            self.fed_back = any(_ADDED.match(ln) for ln in b.lines)
            for i in range(len(b.lines) - 1, -1, -1):
                self._note(b.lines, i)

    def _note(self, lines: List[str], i: int) -> None:
        line = lines[i][:MAX_NOTE]
        tokens = _TOKENS.match(line)
        if tokens:
            self.replied = True
            if self.sig.context_tokens is None:
                self.sig.context_tokens = _count(*tokens.group(1, 2)) + _count(*tokens.group(3, 4)) or None
            return
        for pattern, kind in ((_EDITED, "edit"), (_RAN, "command")):
            m = pattern.match(line)
            if m:
                self.col.add(Event(kind, fold(m.group(1), 200)))
                return
        m = _MODEL.match(line)
        if m:
            self.model = self.model or m.group(1)
        elif _FIXING.match(line):
            what = _FIXING.match(line).group(1)
            why = error_line("\n".join(ln for ln in (raw[:MAX_NOTE] for raw in lines[max(0, i - 40):i]) if not _FAILED.search(ln) and not _TOKENS.match(ln)
                                       and not _EDITED.match(ln) and not _ADDED.match(ln)))
            self.col.add(Event("error", fold("%s failed after the edit%s" % (what, ": " + why if why else ""), 200)))
        elif _FAILED.search(line):
            self.col.add(Event("error", fold(line, 200)))
            if not self.replied and not self.sig.rate_limited and _LIMITED.search(line) and RATE_LIMIT.search(line):
                self.sig.rate_limited, self.sig.rate_limit_note = True, fold(line, 160)


def load(ref: Ref, budget: int = tail.DEFAULT_BUDGET, want: Optional[dict] = None) -> Session:
    if not contained(ref.path, os.path.dirname(ref.path)):
        return Session(ref=ref)
    try:
        started, blocks, stats = _last_run(ref.path, budget)
    except OSError as e:
        problem(NAME, e)
        return Session(ref=ref)
    scan = _Scan(want)
    for b in reversed(blocks):
        scan.feed(b)
    scan.sig.context_window = known_window(scan.model)
    cut = not started and not stats.exhausted
    goal = "" if cut else next((_ask(b) for b in blocks if b.kind == "user" and _ask(b)), "")
    return Session(ref=ref, signals=scan.sig, events=scan.col.events(), model=scan.model,
                   bytes_scanned=stats.bytes_read, truncated=cut, goal=goal if scan.col.want.get("user") else "")


def launch(prompt: str) -> List[str]:
    return ["aider", "--message", prompt]


def resume(session_id: str) -> List[str]:
    return []   # `--restore-chat-history` reloads the whole log, not one run
