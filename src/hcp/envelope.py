"""Build the `hcp.checkpoint.v1` envelope from a normalized session slice, and render it as Markdown.

`build` is a pure function of the session, the git state and the budget: no wall clock, no model.
It derives every field, scrubs every string, then shrinks the result through the ordered `STEPS`
table until `tokens.count_json` fits the budget.
"""
from __future__ import annotations

import bisect
import copy
import os
import re
from typing import Callable, Dict, Iterator, List, Optional, Tuple

from hcp import SCHEMA_ID, gitinfo, schema, tokens
from hcp.model import CRITICAL_PCT, WANT, WARN_PCT, Event, Session, fold
from hcp.scrub import Scrubber

SCRUB_LIMIT = 2000        # longer strings are cut before scrubbing so a 1 MB tool output costs nothing
HARD_STR = 400            # schema maxLength for every free-text field
FORWARD = re.compile(r"\b(next|then i['’]ll|i['’]ll|i will|todo|remaining|still need)\b", re.I)
SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
HARNESS_NAME = re.compile(r"^[a-z][a-z0-9_]*$")
MARKER = re.compile(r"\[REDACTED:[a-z_]+\]")
FRACTION = re.compile(r"\.\d+(?=Z|[+-]\d\d:?\d\d$)")
# The full internal shape. An emitted envelope omits every optional field whose value is empty
# (None, "", [], {}, False or 0), so the budget is spent on data, not on keys.
EMPTY = {
    "model": "", "captured_at": "", "dirty_files": [], "diff_stat": "",
    "pressure": {"level": "unknown", "context_pct": None, "quota_used_pct": None, "note": "", "resets_at": None},
    "recent_intents": [], "last_assistant_state": "", "files_touched": [], "recent_commands_or_errors": [],
    "open_blockers": [], "next_action": "", "provenance": {"truncated": False, "dropped": 0},
}
KEEP = {"level"}   # nested keys kept even when empty
CAPS = {"recent_intents": WANT["user"], "files_touched": WANT["edit"],
        "recent_commands_or_errors": WANT["command"] + WANT["error"], "open_blockers": 8, "dirty_files": gitinfo.MAX_DIRTY}


class SkeletonTooLarge(ValueError):
    """The fields that cannot be cut (ids, harness name, counts) alone exceed the token budget."""


def _roots(repo_root: str, *cwds: str) -> List[str]:
    """Every spelling of the repo root a transcript path may use, found without touching any path of it.

    That is the root git reported, its realpath, and the unresolved spelling of each working
    directory inside it (a symlinked checkout, macOS /var vs /private/var).
    """
    if not repo_root:
        return []
    roots = {repo_root.rstrip(os.sep), os.path.realpath(repo_root).rstrip(os.sep)}
    for cwd in cwds:
        if not cwd:
            continue
        spelled, real = os.path.abspath(cwd), os.path.realpath(cwd)
        for root in list(roots):
            if real == root or real.startswith(root + os.sep):
                tail = real[len(root):]
                if spelled.endswith(tail):
                    roots.add(spelled[: len(spelled) - len(tail)].rstrip(os.sep))
    return sorted(roots, key=len, reverse=True)


def _relative(path: str, roots: List[str]) -> str:
    if not os.path.isabs(path):
        return path
    for root in roots:
        if path == root:
            return "."
        if path.startswith(root + os.sep):
            return path[len(root) + 1:]
    return path


def _commands(events: List[Event]) -> List[dict]:
    out = []
    for e in events:
        if e.kind == "command":
            item = {"cmd": fold(e.text)}
            if e.ok is not None:
                item["ok"] = e.ok
            if e.ok is False and e.detail:
                item["error"] = fold(e.detail)
            out.append(item)
        elif e.kind == "error":
            out.append({"cmd": "(error)", "ok": False, "error": fold(e.text)})
    return out


def _dead_ends(events: List[Event]) -> List[Tuple[str, str]]:
    """(command, error) pairs, newest first, that a resuming agent must not repeat blindly.

    A failed command is open until a later successful run of the same command. An error event is
    open until any later command succeeds. The command of an error event is "(error)".
    """
    last_fail: Dict[str, int] = {}
    last_ok: Dict[str, int] = {}
    errors: List[int] = []
    for i, e in enumerate(events):
        if e.kind == "command" and e.ok is not None:
            (last_ok if e.ok else last_fail)[fold(e.text)] = i
        elif e.kind == "error":
            errors.append(i)
    newest_ok = max(last_ok.values(), default=-1)
    open_ = [i for key, i in last_fail.items() if i > last_ok.get(key, -1)] + [i for i in errors if i > newest_ok]
    return [(fold(events[i].text) if events[i].kind == "command" else "(error)",
             fold(events[i].detail if events[i].kind == "command" else events[i].text)) for i in sorted(open_, reverse=True)]


def _blockers(dead_ends: List[Tuple[str, str]]) -> List[str]:
    return [("%s failed: %s" % (cmd, err) if err else "%s failed" % cmd) if cmd != "(error)" else "error: %s" % err
            for cmd, err in dead_ends]


def _forward_sentence(text: str) -> str:
    hits = [s for s in SENTENCE_END.split(text) if FORWARD.search(s)]
    return hits[-1] if hits else ""


def _next_action(events: List[Event], dead_ends: List[Tuple[str, str]]) -> str:
    last = {k: -1 for k in ("user", "assistant")}
    for i, e in enumerate(events):
        if e.kind in last:
            last[e.kind] = i
    ask = fold(events[last["user"]].text) if last["user"] >= 0 else ""
    if ask and last["assistant"] < last["user"]:
        return "Answer: " + ask
    if last["assistant"] >= 0:
        step = _forward_sentence(fold(events[last["assistant"]].text))
        if step:
            return step
    if dead_ends:
        cmd, err = dead_ends[0]
        return "Fix: " + (cmd if cmd != "(error)" else err)   # the error text is already in open_blockers
    return "Continue: " + ask if ask else ""


def _pressure(session: Optional[Session], warn_pct: float, critical_pct: float) -> dict:
    sig = session.signals if session else None
    if sig is None:
        return dict(EMPTY["pressure"])
    return {"level": sig.level(warn_pct, critical_pct), "context_pct": sig.context_pct, "quota_used_pct": sig.quota_used_pct, "note": fold(sig.rate_limit_note) if sig.rate_limited else "",
            "resets_at": sig.resets_at}


def _harness(session: Optional[Session]) -> str:
    name = session.ref.harness.lower() if session else ""
    return name if HARNESS_NAME.match(name) else "generic"


def _assemble(session: Optional[Session], cwd: str, warn_pct: float, critical_pct: float) -> dict:
    where = cwd or (session.ref.cwd if session else "")
    snap = gitinfo.snapshot(where)
    root = snap["repo_root"] or (os.path.abspath(where) if where else "")
    roots = _roots(root, where, session.ref.cwd if session else "")
    events = [e for e in (session.events if session else []) if e.text]
    texts = lambda kind: [fold(e.text) for e in events if e.kind == kind]  # noqa: E731
    edits: Dict[str, None] = {}
    for path in texts("edit"):
        edits.pop(path, None)
        edits[path] = None
    dead_ends = _dead_ends(events)
    return {
        "schema": SCHEMA_ID,
        "source_harness": _harness(session),
        "session_id": session.ref.session_id if session else "",
        "model": session.model if session else "",
        "captured_at": FRACTION.sub("", session.last_active) if session else "",
        "repo_root": root,
        "branch": snap["branch"] or (session.branch if session else ""),
        "head_sha": snap["head_sha"][:8],
        "dirty_files": list(snap["dirty_files"]),
        "diff_stat": snap["diff_stat"],
        "pressure": _pressure(session, warn_pct, critical_pct),
        "recent_intents": texts("user"),
        "last_assistant_state": (texts("assistant") or [""])[-1],
        "files_touched": [_relative(p, roots) for p in edits],
        "recent_commands_or_errors": _commands(events),
        "open_blockers": _blockers(dead_ends),
        "next_action": _next_action(events, dead_ends),
        "redactions_applied": 0,
        "provenance": {
                       "truncated": bool(session.truncated) if session else False, "dropped": 0},
    }


# ---- fitting -----------------------------------------------------------------------------------
# A step removes or cuts exactly one unit per call and returns False once it has nothing left to do.

Step = Callable[[dict], bool]
Slot = Tuple[object, object, bool]   # container, key or index, cut from the left (paths)


def _slots(cp: dict) -> Iterator[Slot]:
    for key in ("last_assistant_state", "next_action", "diff_stat"):
        yield cp, key, False
    yield cp["pressure"], "note", False
    for key in ("recent_intents", "open_blockers", "files_touched", "dirty_files"):
        for i in range(len(cp[key])):
            yield cp[key], i, key in ("files_touched", "dirty_files")
    for item in cp["recent_commands_or_errors"]:
        for key in ("cmd", "error"):
            if key in item:
                yield item, key, False


def _cut_text(s: str, limit: int, left: bool) -> str:
    """`s` cut to `limit` characters with an ellipsis, from the right (or from the left for paths).
    A redaction marker is dropped whole rather than cut in two."""
    at = limit - 1 if not left else len(s) - (limit - 1)
    for m in MARKER.finditer(s):
        if m.start() < at < m.end():
            at = m.end() if left else m.start()
    return "…" + s[at:].lstrip() if left else s[:at].rstrip() + "…"


def _cut(limit: int) -> Step:
    def step(cp: dict) -> bool:
        over = [(len(c[k]), c, k, left) for c, k, left in _slots(cp) if len(c[k]) > limit]
        if not over:
            return False
        _, container, key, left = max(over, key=lambda o: o[0])
        container[key] = _cut_text(container[key], limit, left)
        return True
    return step


def _clear(container: str, key: str, empty: object = "") -> Step:
    def step(cp: dict) -> bool:
        holder = cp[container] if container else cp
        if holder[key] == empty or (empty is None and holder[key] is None):
            return False
        holder[key] = empty
        return True
    return step


def _keep(key: str, n: int, newest: bool = True) -> Step:
    """Trim list `key` to `n` items, removing the oldest first (or the last when newest is False)."""
    def step(cp: dict) -> bool:
        items = cp[key]
        if len(items) <= n:
            return False
        del items[0 if newest else -1]
        return True
    return step


def _keep_commands(n: int, spare_failures: bool) -> Step:
    def step(cp: dict) -> bool:
        items = cp["recent_commands_or_errors"]
        if len(items) <= n:
            return False
        for i, item in enumerate(items):
            if item.get("ok") is not False or not spare_failures:
                del items[i]
                return True
        return False
    return step


STEPS: Tuple[Tuple[str, Step], ...] = (
    # What a resuming agent can recover itself (git state, timestamps, the model name) goes first.
    # What exists only in the transcript (asks, where it stopped, dead ends) goes last, and no
    # string is cut below 100 characters until the lists are short.
    ("strings to 280", _cut(280)),
    ("strings to 160", _cut(160)),
    ("dirty files to 3", _keep("dirty_files", 3, False)),
    ("diff stat (git diff recovers it)", _clear("", "diff_stat")),
    ("files to 6", _keep("files_touched", 6)),
    ("commands to 5, successes first", _keep_commands(5, True)),
    ("intents to 4", _keep("recent_intents", 4)),
    ("dirty files to 0 (git status recovers them)", _keep("dirty_files", 0, False)),
    ("captured_at", _clear("", "captured_at")),
    ("model", _clear("", "model")),
    ("strings to 100", _cut(100)),
    ("files to 3", _keep("files_touched", 3)),
    ("commands to 3, successes first", _keep_commands(3, True)),
    ("blockers to 3", _keep("open_blockers", 3, False)),
    ("intents to 3", _keep("recent_intents", 3)),
    ("files to 1", _keep("files_touched", 1)),
    ("commands to 2, failures last", _keep_commands(2, True)),
    ("blockers to 2", _keep("open_blockers", 2, False)),
    ("intents to 2", _keep("recent_intents", 2)),
    ("strings to 80", _cut(80)),
    ("commands to 1", _keep_commands(1, True)),
    ("files to 0", _keep("files_touched", 0)),
    ("strings to 60", _cut(60)),
    ("blockers to 1", _keep("open_blockers", 1, False)),
    ("intents to 1", _keep("recent_intents", 1)),
    ("commands to 0", _keep_commands(0, False)),
    ("resets_at", _clear("pressure", "resets_at", None)),
    ("strings to 32", _cut(32)),
    ("intents to 0", _keep("recent_intents", 0)),
    ("blockers to 0", _keep("open_blockers", 0, False)),
    ("note", _clear("pressure", "note")),
    ("last assistant state", _clear("", "last_assistant_state")),
    ("next action", _clear("", "next_action")),
    ("head sha", _clear("", "head_sha")),
    ("repo root", _clear("", "repo_root")),
    ("branch", _clear("", "branch")))


def _run(step: Step, cp: dict, units: int) -> int:
    done = 0
    while done < units and step(cp):
        done += 1
    return done


def _clone(cp: dict) -> dict:
    """A copy a step can edit without touching `cp`: every list and dict is new, strings are shared."""
    out = dict(cp)
    for key, value in cp.items():
        if type(value) is list:
            out[key] = [dict(v) if type(v) is dict else v for v in value]
        elif type(value) is dict:
            out[key] = dict(value)
    return out


def _fit(cp: dict, max_tokens: int) -> None:
    """Shrink `cp` in place until `tokens.count_json` is at most `max_tokens`, cutting as little as possible.

    The result is the one `_fit_stepwise` gives, found with a handful of counts. Applying every step
    of `STEPS`, one unit at a time, makes a line of states, and the answer is the first one that fits.
    A pass over the line records the state at the end of each step. The search then counts states,
    starting where a straight line between the two ends meets the budget. A fit is accepted only
    after an exact count of the final envelope. When the search cannot vouch for its answer (nothing
    fits, or the count of `provenance.dropped` tips the result over), `_fit_stepwise` decides.
    """
    provenance = cp["provenance"]
    provenance["dropped"] += _run(_cut(HARD_STR), cp, 1 << 30)
    size = tokens.count_json(compact(cp))
    if size <= max_tokens:
        return
    ends: List[int] = []
    steps: List[Step] = []
    states: List[dict] = []   # the state at the end of each step that did something
    work, total = _clone(cp), 0
    for _, step in STEPS:
        units = _run(step, work, 1 << 30)
        if units:
            total += units
            ends.append(total)
            steps.append(step)
            states.append(_clone(work))
    dropped = provenance["dropped"]

    def state_at(t: int) -> dict:
        i = bisect.bisect_left(ends, t)
        if ends[i] == t:
            return states[i]
        out = _clone(states[i - 1] if i else cp)
        _run(steps[i], out, t - (ends[i - 1] if i else 0))
        return out

    def count(t: int, drop: Optional[int] = None) -> int:
        """Tokens after `t` units. `_fit_stepwise` leaves out the units of the step it is in when it
        probes, and only adds them once the step is done; `drop=None` copies that."""
        out = dict(state_at(t))
        i = bisect.bisect_left(ends, t)
        out["provenance"] = dict(out["provenance"], dropped=dropped + (ends[i - 1] if i else 0) if drop is None else drop)
        return tokens.count_json(compact(out))

    floor = count(total) if total else size
    if floor <= max_tokens:
        # Find the first step that fits when applied in full, then the fewest of its units that fit.
        first, over, last, under = -1, size, len(ends) - 1, floor    # `over` > budget >= `under`
        tries = 0
        while last - first > 1:
            at = first + 1 + (last - first - 1) // 2
            if tries % 3 != 2:   # where the line from (start, over) to (last, under) meets the budget
                aim = -(-(over - max_tokens) * (ends[last] - (ends[first] if first >= 0 else 0)) // (over - under))
                at = min(last - 1, max(first + 1, bisect.bisect_left(ends, (ends[first] if first >= 0 else 0) + aim)))
            tries += 1
            fit = count(ends[at])
            if fit <= max_tokens:
                last, under = at, fit
            else:
                first, over = at, fit
        start = ends[last - 1] if last else 0
        lo, hi = 1, ends[last] - start
        while lo < hi:
            mid = (lo + hi) // 2
            lo, hi = (lo, mid) if count(start + mid) <= max_tokens else (mid + 1, hi)
        need = start + lo
        if count(need, dropped + need) <= max_tokens:
            final = _clone(state_at(need))
            final["provenance"]["dropped"] = dropped + need
            cp.clear()
            cp.update(final)
            return
    _fit_stepwise(cp, max_tokens)


def _fit_stepwise(cp: dict, max_tokens: int) -> None:
    """The reference fit. Each step is applied only as far as needed: the smallest number of units
    that fits is found by bisection on copies. It costs a few serializations per step."""
    fits = lambda c: tokens.count_json(compact(c)) <= max_tokens  # noqa: E731
    provenance = cp["provenance"]
    provenance["dropped"] += _run(_cut(HARD_STR), cp, 1 << 30)
    if fits(cp):
        return
    for _, step in STEPS:
        total = _run(step, copy.deepcopy(cp), 1 << 30)
        if not total:
            continue
        need = total
        if fits(_applied(step, cp, total)):
            lo, hi = 1, total
            while lo < hi:
                mid = (lo + hi) // 2
                lo, hi = (lo, mid) if fits(_applied(step, cp, mid)) else (mid + 1, hi)
            need = lo
        provenance["dropped"] += _run(step, cp, need)
        if fits(cp):
            return
    raise SkeletonTooLarge("the checkpoint skeleton alone needs %d tokens, over the %d budget" % (tokens.count_json(compact(cp)), max_tokens))


def _applied(step: Step, cp: dict, units: int) -> dict:
    trial = copy.deepcopy(cp)
    _run(step, trial, units)
    return trial


def _cap(cp: dict) -> None:
    """Drop list items beyond the per-list caps, oldest first (failures last for commands)."""
    for key, cap in CAPS.items():
        step = _keep_commands(cap, True) if key == "recent_commands_or_errors" else _keep(key, cap, key in ("recent_intents", "files_touched"))
        cp["provenance"]["dropped"] += _run(step, cp, 1 << 30)


def build(session: Optional[Session], cwd: str, *, max_tokens: int = schema.DEFAULT_TOKENS,
          warn_pct: float = WARN_PCT, critical_pct: float = CRITICAL_PCT) -> dict:
    """A scrubbed envelope valid against `schema.SCHEMA`, at most `max_tokens` (capped at 500) by `tokens.count_json`."""
    scrubber = Scrubber(home=os.path.expanduser("~"))
    cp = _assemble(session, cwd, warn_pct, critical_pct)
    _cap(cp)
    _run(_cut(SCRUB_LIMIT), cp, 1 << 30)
    cp = scrubber.walk(cp)
    cp["redactions_applied"] = scrubber.count
    _fit(cp, min(max_tokens, schema.MAX_TOKENS))
    return compact(cp)


# ---- Markdown ----------------------------------------------------------------------------------

def _empty(v: object) -> bool:
    return v is None or v is False or v in ("", [], {}) or (type(v) in (int, float) and v == 0)


def compact(cp: dict) -> dict:
    """The emitted form: optional fields with empty values removed. Required fields always stay."""
    out = {}
    for key, value in cp.items():
        if key == "pressure":   # a measured 0% is data; only unknown values are dropped
            value = {k: v for k, v in value.items() if k in KEEP or v not in (None, "")}
        elif isinstance(value, dict):
            value = {k: v for k, v in value.items() if k in KEEP or not _empty(v)}
        if key in schema.REQUIRED or not _empty(value):
            out[key] = value
    return out


def expand(cp: dict) -> dict:
    """A compacted envelope with every optional field filled back in with its empty value."""
    full = copy.deepcopy(EMPTY)
    for key, value in cp.items():
        full[key] = {**full[key], **value} if isinstance(value, dict) and isinstance(full.get(key), dict) else value
    return full


def _code(text: str) -> str:
    return "`` %s ``" % text if "`" in text else "`%s`" % text


def _summary(cp: dict) -> str:
    p = cp["pressure"]
    source = [cp["source_harness"]]
    if cp["session_id"]:
        source.append("session %s" % cp["session_id"])
    source += [x for x in (cp["model"], "as of %s" % cp["captured_at"] if cp["captured_at"] else "") if x]
    pressure = ["pressure %s" % p["level"]]
    if p["context_pct"] is not None:
        pressure.append("context %s%%" % p["context_pct"])
    if p["quota_used_pct"] is not None:
        pressure.append("quota %s%% used" % p["quota_used_pct"])
    if p["note"]:
        pressure.append(p["note"])
    if p["resets_at"]:
        pressure.append("resets %s" % p["resets_at"])
    return "%s | %s" % (", ".join(source), ", ".join(pressure))


def _command_line(item: dict) -> str:
    mark = {True: "✓", False: "✗"}.get(item.get("ok"), "?")
    line = "- %s %s" % (mark, item["cmd"] if item["cmd"] == "(error)" else _code(item["cmd"]))
    return line + (" — %s" % item["error"] if item.get("error") else "")


def _section(title: str, lines: List[str]) -> List[str]:
    return ["", "## " + title] + lines if lines else []


def render_md(cp: dict) -> str:
    cp = expand(cp)
    name = os.path.basename(cp["repo_root"].rstrip("/\\")) or "(no git repo)"
    title = "# Handoff: %s" % name + (" @ %s" % cp["branch"] if cp["branch"] else "")
    git = []
    if cp["head_sha"]:
        git.append("- head: %s" % _code(cp["head_sha"]))
    if cp["dirty_files"]:
        git.append("- dirty:")
        git += ["  - %s" % _code(f) for f in cp["dirty_files"]]
    if cp["diff_stat"]:
        git.append("- diff: %s" % cp["diff_stat"])
    out = [title, "", _summary(cp)]
    out += _section("Goal", ["- %s" % t for t in cp["recent_intents"]])
    out += _section("Where it stopped", [cp["last_assistant_state"]] if cp["last_assistant_state"] else [])
    out += _section("Next action", [cp["next_action"]] if cp["next_action"] else [])
    out += _section("Blockers / dead ends (do not repeat)", ["- %s" % b for b in cp["open_blockers"]])
    out += _section("Commands", [_command_line(c) for c in cp["recent_commands_or_errors"]])
    out += _section("Files touched", ["- %s" % _code(f) for f in cp["files_touched"]])
    out += _section("Git state", git)
    return "\n".join(out) + "\n"
