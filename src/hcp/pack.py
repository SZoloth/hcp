"""Build an `hcp.pack.v1`: an opt-in alternative to a checkpoint that spends up to 2,000 tokens on three things.

- What the user said, every turn that fits, and then the agent's replies, each whole or not at all.
- Shell commands that failed and that no later run of the same command is known to have passed.
- Files whose edit was later reversed exactly.

The last two come only from what the harness records: exit statuses and the arguments of edits. No text is read for its meaning.
Every string is scrubbed whole and cut after. `build` is a pure function of the session, the git state and the limit.
"""
from __future__ import annotations

import json
import os
import re
import shlex
from typing import Dict, List, NamedTuple, Optional, Tuple

from hcp import envelope, schema, tokens
from hcp.envelope import AGENT, SkeletonTooLarge  # noqa: F401  (callers catch it)
from hcp.model import CRITICAL_PCT, SCRUB_CHARS, WARN_PCT, Edit, Event, Session, fold
from hcp.scrub import Scrubber

SCHEMA_ID = "hcp.pack.v1"
CALLS = 400                # the newest tool calls that the evidence is taken from
WANT = {"call": CALLS}     # what to ask of an adapter for them: calls alone, from the whole session
EVIDENCE_TOKENS = 400      # the most that failures and reversed edits cost, or a quarter of the pack when that is less
REPLY_TOKENS = 800         # room kept for the agent's last reply when it is no longer than this
NEWEST_SHARE = 0.5         # of the room for the user's turns, the most that the newest takes when they do not all fit
LEAST_TURN = 160           # characters: a turn of the user's is cut to no less than this, and left out when there is no room for that
COMMAND_CHARS = 160        # what a failed command shows of itself
REASON_CHARS = 160         # and of why it failed
KEPT = ("source_harness", "session_id", "repo_root", "branch", "head_sha", "privacy")


def dumps(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n"


class Failure(NamedTuple):
    call: Event    # the newest failed run
    times: int     # runs that failed since the last one known to have passed


_CMD_NOT_FOUND = re.compile(
    r"(?:^|\n)(?:(?:[\w./-]+: )?(?:line \d+: )?)?(?:command not found: (?P<a1>\S+)|(?P<a2>\S+): command not found(?:\s|$)|\d+: (?P<a3>\S+): not found(?:\s|$))",
    re.IGNORECASE,
)
_SHELL_META = frozenset("|&;<>`$\n\r(){}")
_LAUNCHERS = (("python3", "-m"), ("python", "-m"))
_TRAILING_SLASH_TOOLS = frozenset(("mypy", "pytest", "ruff", "flake8", "pylint", "pyright", "eslint", "tsc"))
_KNOWN_TOOLS = frozenset((
    "npm", "pnpm", "yarn", "npx", "pnpx", "bunx", "pip", "pip2", "pip3", "pipx",
    "python", "python2", "python3", "node", "deno", "bun",
    "cargo", "rustc", "go", "ruby", "make", "cmake", "git", "docker", "podman", "pytest",
    "mypy", "ruff", "tsc", "eslint", "uv", "poetry", "rg", "fd", "jq", "psql", "nginx",
))
_ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _first_in_and_chain(command: str) -> Optional[str]:
    """Return the first component of a passing `A && B` command, which ran before any later command could change cwd or shell state.
    Rejects `||`, `;`, `|`, subshells, brace groups, unquoted single `&`, and newlines."""
    if "&&" not in command:
        return None
    parts, cur, quote, esc = [], [], "", False
    i, n = 0, len(command)
    while i < n:
        ch = command[i]
        if esc:
            cur.append(ch)
            esc = False
            i += 1
            continue
        if ch == "\\" and quote != "'":
            cur.append(ch)
            esc = True
            i += 1
            continue
        if quote:
            cur.append(ch)
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            cur.append(ch)
            i += 1
            continue
        if ch == "&":
            if i + 1 < n and command[i + 1] == "&":
                part = "".join(cur).strip()
                if not part:
                    return None
                parts.append(part)
                cur = []
                i += 2
                continue
            return None   # unquoted single `&` (backgrounded list or fd redirect)
        if ch in ("|", ";", "\n", "\r", "(", ")", "{", "}"):
            return None
        cur.append(ch)
        i += 1
    if quote or esc:
        return None
    tail = "".join(cur).strip()
    if not tail:
        return None
    parts.append(tail)
    if len(parts) <= 1:
        return None
    first = parts[0]
    parsed = _parse_simple(first)
    if not parsed or _ENV_ASSIGN.match(parsed[0]):
        return None
    return first


def _parse_simple(command: str) -> Optional[Tuple[str, ...]]:
    if not command or command != command.strip() or any(ch in _SHELL_META for ch in command):
        return None
    try:
        argv = shlex.split(command)
    except ValueError:
        return None
    return tuple(argv) if argv else None


def _canonical_cmd(command: str) -> Optional[Tuple[str, ...]]:
    """Normalize safe same-environment shell respellings into an exact argv tuple."""
    raw = _parse_simple(command)
    if not raw:
        return None
    argv = list(raw)
    rewrote = False
    if len(argv) >= 3 and argv[0] in ("pnpm", "npm", "yarn") and argv[1] == "exec":
        argv = [argv[0]] + argv[2:]
        rewrote = True
    for prefix in _LAUNCHERS:
        k = len(prefix)
        if len(argv) > k and tuple(argv[:k]) == prefix:
            argv = argv[k:]
            rewrote = True
            break
    if argv and argv[0] in _TRAILING_SLASH_TOOLS:
        cleaned = [argv[0]]
        for tok in argv[1:]:
            if len(tok) > 1 and tok.endswith("/") and not tok.startswith("-"):
                cleaned.append(tok.rstrip("/"))
                rewrote = True
            else:
                cleaned.append(tok)
        argv = cleaned
    if len(argv) >= 2 and argv[0] == "git" and argv[1] == "commit":
        norm = ["git", "commit"]
        i = 2
        while i < len(argv):
            tok = argv[i]
            if tok in ("-m", "--message") and i + 1 < len(argv):
                norm.append("-m")
                i += 2
                rewrote = True
            elif tok == "-am" and i + 1 < len(argv):
                norm.extend(["-a", "-m"])
                i += 2
                rewrote = True
            elif tok.startswith("--message="):
                norm.append("-m")
                i += 1
                rewrote = True
            else:
                norm.append(tok)
                i += 1
        argv = norm
    if "tsc" in argv[:2]:
        norm = []
        i = 0
        while i < len(argv):
            if argv[i] in ("-p", "--project") and i + 1 < len(argv) and argv[i + 1] == ".":
                i += 2
                rewrote = True
            else:
                norm.append(argv[i])
                i += 1
        argv = norm
    return tuple(argv) if rewrote else None


def _near_spelling(a: str, b: str) -> bool:
    """Whether `a` (an unknown executable) is within Damerau-Levenshtein distance 1 of `b`."""
    if (a == b or a in _KNOWN_TOOLS or abs(len(a) - len(b)) > 1 or min(len(a), len(b)) < 4
            or a.rstrip("0123456789") == b.rstrip("0123456789")):
        return False
    m, n = len(a), len(b)
    dp = [[0] * (n + 1) for _ in range(m + 1)]
    for i in range(m + 1):
        dp[i][0] = i
    for j in range(n + 1):
        dp[0][j] = j
    for i in range(1, m + 1):
        for j in range(1, n + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            dp[i][j] = min(dp[i - 1][j] + 1, dp[i][j - 1] + 1, dp[i - 1][j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                dp[i][j] = min(dp[i][j], dp[i - 2][j - 2] + 1)
    return dp[m][n] <= 1


def _missing_typed_binary(call: Event) -> Optional[Tuple[str, Tuple[str, ...]]]:
    """If `call` failed because the executable the user typed was not found, return (binary, rest_of_argv)."""
    if not call.detail:
        return None
    argv = _parse_simple(call.command)
    if not argv:
        return None
    for m in _CMD_NOT_FOUND.finditer(call.detail):
        missing = (m.group("a1") or m.group("a2") or m.group("a3") or "").rstrip(":")
        if missing == argv[0]:
            return argv[0], argv[1:]
    return None


def failures(calls: List[Event]) -> Tuple[List[Failure], int]:
    """(open failures, newest first; how many commands failed and later passed), from calls oldest first. Only a run whose outcome the
    store records counts, and only the same command (or a passing `&&` prefix, safe respelling, or corrected typo) in the same place clears one."""
    ended: Dict[str, bool] = {}
    ended_place_cmd: set = set()
    ended_parsed: set = set()
    ended_canon: set = set()
    passed_by_args: Dict[Tuple[str, Tuple[str, ...]], set] = {}
    first: Dict[str, Event] = {}
    times: Dict[str, int] = {}
    cleared = set()
    for call in reversed(calls):
        if not call.run or call.ok is None:
            continue
        place = call.place
        if call.ok:
            ended[call.run] = True
            if place:
                ended_place_cmd.add((place, call.command))
                parsed = _parse_simple(call.command)
                if parsed:
                    ended_parsed.add((place, parsed))
                    passed_by_args.setdefault((place, parsed[1:]), set()).add(parsed[0])
                canon = _canonical_cmd(call.command)
                if canon:
                    ended_canon.add((place, canon))
                part = _first_in_and_chain(call.command)
                if part:
                    ended_place_cmd.add((place, part))
                    pparsed = _parse_simple(part)
                    if pparsed:
                        ended_parsed.add((place, pparsed))
                        passed_by_args.setdefault((place, pparsed[1:]), set()).add(pparsed[0])
                    pcanon = _canonical_cmd(part)
                    if pcanon:
                        ended_canon.add((place, pcanon))
        else:
            parsed = _parse_simple(call.command) if place else None
            canon = _canonical_cmd(call.command) if place else None
            typo = _missing_typed_binary(call) if place else None
            typo_fixed = bool(typo and any(_near_spelling(typo[0], ok_bin) for ok_bin in passed_by_args.get((place, typo[1]), ())))
            # Check exact run, exact && prefix, canonical same-env respelling, or a corrected binary typo in the same place.
            if (ended.get(call.run)
                    or typo_fixed
                    or (place and (place, call.command) in ended_place_cmd)
                    or (place and parsed and (place, parsed) in ended_canon)
                    or (place and canon and ((place, canon) in ended_canon or (place, canon) in ended_parsed))):
                cleared.add(call.run)
            else:
                first.setdefault(call.run, call)
                times[call.run] = times.get(call.run, 0) + 1
    return [Failure(call, times[run]) for run, call in first.items()], len(cleared)


def reversed_edits(calls: List[Event]) -> List[Tuple[str, int]]:
    """(path, edits undone), newest first: an edit counts when a later one put back exactly the text that it replaced, and it was not
    made again after that."""
    ops: Dict[tuple, List[Tuple[int, Edit]]] = {}
    for n, call in enumerate(calls):
        for e in call.edits if call.ok else ():
            ops.setdefault((e.path,) + tuple(sorted((e.before, e.after))), []).append((n, e))
    undone: Dict[str, List[int]] = {}
    for (path, *_), done in ops.items():
        if done[-1][1] != done[0][1]:
            undone.setdefault(path, []).append(done[-1][0])
    return [(path, len(at)) for path, at in sorted(undone.items(), key=lambda kv: -max(kv[1]))]


class _Pack:
    """A pack while it is filled. Every text was scrubbed before the first is placed, so the count of redactions stands."""

    def __init__(self, head: dict, talk: "envelope._Talk", calls: dict, stop: int):
        self.head, self.talk, self.calls, self.stop = head, talk, calls, stop
        self.failed: List[str] = []
        self.undone: List[str] = []
        self.users = [n for n in talk.all if n in talk.newest + talk.first + talk.others]
        self.agents = talk.last_reply + talk.older_replies

    def doc(self, texts: Optional[Dict[int, str]] = None) -> dict:
        talk, chosen = self.talk, {**self.talk.chosen, **(texts or {})}
        users = [n for n in self.users if n in chosen]
        whole = sum(chosen[n] == talk.clean(n) for n in users)
        turns = {"user": len(self.users), "user_whole": whole, "user_cut": len(users) - whole,
                 "agent": len(self.agents), "agent_whole": sum(n in chosen for n in self.agents)}
        out = dict(self.head, messages=talk.lines(texts or {}), failed_commands=self.failed, reversed_edits=self.undone)
        out["evidence"] = dict(self.calls, commands_listed=len(self.failed), turns=turns)
        return {k: v for k, v in out.items() if v not in ("", []) or k in schema.REQUIRED}

    def size(self, texts: Optional[Dict[int, str]] = None) -> int:
        doc = self.doc(texts)
        return max(tokens.count(dumps(doc)), tokens.count(render_md(doc)))

    def fits(self, texts: Dict[int, str], limit: int) -> bool:
        if sum(map(len, texts.values())) > limit * envelope.TOKEN_CHARS:   # so that a long text is not counted
            return False
        return self.size(texts) <= limit

    def put(self, texts: Dict[int, str], limit: int) -> bool:
        if not self.fits(texts, limit):
            return False
        self.talk.chosen.update(texts)
        return True


def _failed_line(f: Failure, root: str, scrub: Scrubber, again: Scrubber) -> str:
    call = f.call
    named = call.tool if envelope.TOOL_NAME.fullmatch(call.tool) else "tool"
    tool, command = scrub(named), scrub(fold(call.command))
    if root:
        command = command.replace(root + "/", "")
    why = envelope._error(call.detail, scrub, again)
    line = "%s: %s -> failed%s%s" % (tool.lower() if tool == named else tool, envelope._start(command, COMMAND_CHARS),
                                     " %d times" % f.times if f.times > 1 else "", ": " + envelope._start(why, REASON_CHARS) if why else "")
    return envelope._start(again(line), envelope.HARD_STR)


def _undone_line(path: str, times: int, root: str, scrub: Scrubber, again: Scrubber) -> str:
    path = scrub(fold(path))
    if root and path.startswith(root + "/"):
        path = path[len(root) + 1:]
    return again(envelope._end(path, COMMAND_CHARS)) + ": %d edit%s" % (times, "s" * (times > 1))


def _evidence(pack: _Pack, open_failures: List[Failure], undone: List[Tuple[str, int]], root: str, scrub: Scrubber, again: Scrubber) -> None:
    """List the newest failures and reversed edits, in their share of the room. The counts beside them say how many there were."""
    limit = pack.size() + min(EVIDENCE_TOKENS, pack.stop // 4)
    read = 0
    for f in open_failures:
        size = len(f.call.command) + len(f.call.detail)
        if read and read + size > SCRUB_CHARS:   # scrubbing takes time, and this bounds it
            break
        read += size
        pack.failed.append(_failed_line(f, root, scrub, again))
        if pack.size() > limit:
            pack.failed.pop()
            break
    for path, times in undone:
        pack.undone.append(_undone_line(path, times, root, scrub, again))
        if pack.size() > limit:
            pack.undone.pop()
            break


def _users(pack: _Pack, readable: List[int], again: Scrubber) -> None:
    """Every turn of the user's, whole when they all fit. Else the newest first, in up to half of the room; then the others, all cut to
    one length, the longest that fits; and when even LEAST_TURN is too long, without the oldest of them, but with the first request."""
    clean = {n: pack.talk.clean(n) for n in readable}
    reply = pack.talk.last_reply
    keep = tokens.count(pack.talk.clean(reply[0])) + envelope.LABEL_TOKENS if reply else 0
    room = pack.stop - (keep if keep <= min(REPLY_TOKENS, pack.stop * 2 // 5) else 0)
    if not clean or pack.put(clean, room):
        return

    def cut(which: List[int], length: int) -> Dict[int, str]:
        return {n: envelope._middle_out(clean[n], length) for n in which}

    def place(which: List[int], limit: int) -> bool:
        """Put `which` in, all cut to the longest length that fits. A cut can uncover something to scrub, which can be longer."""
        length = envelope._longest(lambda k: pack.fits(cut(which, k), limit), LEAST_TURN, int(pack.stop * envelope.TOKEN_CHARS))
        while length >= LEAST_TURN:
            if pack.put({n: text if text == clean[n] else again(text) for n, text in cut(which, length).items()}, limit):
                return True
            length -= 10
        return False

    if not pack.fits(cut(readable, LEAST_TURN), room) and pack.fits(cut(readable, LEAST_TURN), pack.stop):
        room = pack.stop   # a reply gives way to a turn of the user's
    newest = pack.talk.newest or readable[:1]
    start = pack.size()
    if not place(newest, start + int((room - start) * NEWEST_SHARE)):
        place(newest, pack.stop)
    first = [n for n in pack.talk.first if n in clean and n not in newest]
    others = [n for n in readable if n not in newest + first]
    while first + others:
        most = envelope._longest(lambda k: pack.fits(cut(first + others[:k], LEAST_TURN), room), 0, len(others))
        if place(first + others[:most], room) or not most:
            break
        others = others[:most - 1]


def build(session: Session, calls: Session, cwd: str, *, max_tokens: int = schema.MAX_TOKENS) -> dict:
    """A scrubbed pack of at most `max_tokens` for both `dumps` and `render_md`. `calls` is the same session, loaded with WANT."""
    scrub, again = Scrubber(home=os.path.expanduser("~")), Scrubber(home=os.path.expanduser("~"))   # `again`: for text already counted
    raw = envelope._assemble(session, cwd, WARN_PCT, CRITICAL_PCT)
    root = raw["repo_root"].rstrip("/\\")
    head = {"schema": SCHEMA_ID, **scrub.walk({k: raw[k] for k in KEPT}), "pressure": {"level": raw["pressure"]["level"]}}
    events = [e for e in calls.events if e.kind == "call"]
    open_failures, passed = failures(events)
    undone = reversed_edits(events)
    talk = envelope._Talk(envelope._conversation(session), scrub)
    counts = {"calls_read": len(events), "calls_limit": CALLS, "all_calls_read": not calls.truncated and len(events) < CALLS,
              "all_messages_read": not session.truncated, "commands_failed": len(open_failures), "commands_passed_later": passed,
              "edits_reversed": sum(n for _, n in undone)}
    pack = _Pack(head, talk, counts, min(max_tokens, schema.MAX_TOKENS))
    readable = [n for n in talk.all if talk.readable(n) and talk.clean(n)]   # all are scrubbed here, before any is placed
    pack.head["redactions_applied"] = 10 ** 6   # a number as long as any that can come, until all of the evidence is scrubbed too
    if pack.size() > pack.stop:
        raise SkeletonTooLarge("the pack's fixed fields alone need %d tokens, over the limit of %d" % (pack.size(), pack.stop))
    _evidence(pack, open_failures, undone, scrub(root), scrub, again)
    pack.head["redactions_applied"] = scrub.count
    _users(pack, [n for n in sorted(readable, reverse=True) if n in pack.users], again)
    for n in pack.agents:   # newest first; one that is too long gives way to an older one that is not
        if n in readable:
            pack.put({n: talk.clean(n)}, pack.stop)
    return pack.doc()


def render_md(pack: dict) -> str:
    """The pack as Markdown: the form of a checkpoint, with the evidence after it. `hcp` recognizes it in a later session."""
    seen = pack["evidence"]
    out = envelope.render_md(pack).rstrip("\n").split("\n\n## Git state")
    lines = out[:1]
    if pack.get("failed_commands"):
        lines += ["", "## Failed commands with no later pass"] + ["- " + f for f in pack["failed_commands"]]
    if pack.get("reversed_edits"):
        lines += ["", "## Edits made and then reversed"] + ["- " + e for e in pack["reversed_edits"]]
    note = "tool calls read: %d%s" % (seen["calls_read"], "" if seen["all_calls_read"] else ", the newest only")
    unlisted = seen["commands_failed"] - seen["commands_listed"]
    note += ", failed commands not listed: %d" % unlisted if unlisted else ""
    body = envelope._ROLE_TAG.sub("‹", "\n".join(lines)) + ("\n\n## Git state" + out[1] if len(out) > 1 else "")
    head, sep, rest = body.partition("\n\n## ")
    return "%s | %s%s%s\n" % (head, note, sep, rest)
