"""Shared plumbing for the CLI and the watcher: find sessions, read their pressure, write files."""
from __future__ import annotations

import dataclasses
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import List, Optional

from hcp import adapters
from hcp.model import CRITICAL_PCT, LEVELS, WARN_PCT, Ref, Signals, fold, safe_id
from hcp.scrub import Scrubber

PRESSURE_LEVELS = ("warn", "critical", "rate_limited")
ACTIVE_HOURS = 24.0
PLAN_WINDOW_S = 7 * 86400   # the longest quota window: a session idle for longer is not rate limited now
_FRACTION = re.compile(r"\.\d+(?=Z|[+-]\d\d:?\d\d$)")


PREFIX_MIN = 4        # shortest session-id prefix that names a session
PREFIX_SCAN = 500     # sessions read per adapter when matching a prefix


class UnsafePath(Exception):
    """A path hcp is about to write is a symlink."""


class AmbiguousSession(Exception):
    """A session-id prefix that matches several sessions. `candidates` are their refs, newest first."""

    def __init__(self, prefix: str, candidates: List[Ref]):
        super().__init__("%r matches %d sessions" % (prefix, len(candidates)))
        self.prefix = prefix
        self.candidates = candidates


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


def sessions(cwd: Optional[str], harness: Optional[str] = None, limit: int = 20,
             errors: Optional[List[str]] = None) -> List[Ref]:
    """Sessions whose cwd is `cwd` or its git repo root (any cwd when None), newest first.

    A failing adapter is skipped; its message is appended to `errors` when given.
    """
    if harness:
        mod = adapters.get(harness)
        mods = [mod] if mod else []
    else:
        mods = list(adapters.ADAPTERS.values())
    wheres: List[Optional[str]] = [None]
    if cwd is not None:
        # a harness may have stored the project under a symlink's own spelling or its target's
        root = repo_root(cwd)
        wheres = list(dict.fromkeys([os.path.abspath(cwd), os.path.realpath(cwd)] + ([root] if root else [])))
    seen = set()
    out: List[Ref] = []
    for mod in mods:
        for where in wheres:
            try:
                refs = mod.discover(where, limit)
            except Exception as e:  # an adapter bug must not hide the other harnesses
                if errors is not None:
                    errors.append("%s: %s: %s" % (mod.NAME, type(e).__name__, e))
                continue
            for ref in refs:
                key = (ref.harness, ref.session_id)
                if key not in seen:
                    seen.add(key)
                    out.append(ref)
    out.sort(key=lambda r: (-r.mtime, r.harness, r.session_id))
    return out[:limit]


def _by_prefix(prefix: str, cwd: str) -> List[Ref]:
    """Sessions whose id starts with `prefix`: those of `cwd` if any, else those of any project."""
    for where in (cwd, None):
        found = [r for r in sessions(where, None, PREFIX_SCAN) if r.session_id.startswith(prefix)]
        if found:
            return found
    return []


def resolve(source: Optional[str], cwd: str) -> Optional[Ref]:
    """A harness name or alias -> its newest session for `cwd`; a session id, or a prefix of one of
    at least PREFIX_MIN characters -> that session; None or "auto" -> the newest session of any
    harness for `cwd`. Raises AmbiguousSession when a prefix names several sessions."""
    key = (source or "").strip()
    if not key or key.lower() == "auto":
        found = sessions(cwd, None, 1)
        return found[0] if found else None
    if adapters.get(key):
        found = sessions(cwd, key, 1)
        return found[0] if found else None
    for mod in adapters.ADAPTERS.values():
        try:
            ref = mod.by_id(key)
        except Exception:
            continue
        if ref:
            return ref
    if len(key) >= PREFIX_MIN and safe_id(key):
        found = _by_prefix(key, cwd)
        if len(found) > 1:
            raise AmbiguousSession(key, found)
        return found[0] if found else None
    return None


def _epoch(iso: Optional[str]) -> Optional[float]:
    """Seconds since the epoch for an ISO 8601 timestamp (UTC when it names no zone), or None."""
    if not iso:
        return None
    text = _FRACTION.sub("", iso.strip())
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        return None
    return (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).timestamp()


# "resets 5pm (UTC)", "will reset at 3:30pm (America/Denver)", "resets Dec 25 at 9am", "limit reached|1751234567"
_RESET_CLOCK = re.compile(r"\bresets?\s+(?:at\s+|on\s+)?(?:(?P<month>[A-Z][a-z]{2})[a-z]*\.?\s+(?P<day>\d{1,2})(?:,|\s+at|,\s*at)?\s+)?"
                          r"(?P<hour>\d{1,2})(?::(?P<minute>\d\d))?\s*(?P<half>[ap])\.?m\b\.?(?:\s*\((?P<zone>[\w/+-]+)\))?")
_RESET_EPOCH = re.compile(r"\|\s*(\d{10})\b")
_MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


def _note_reset(note: str, written: float) -> Optional[float]:
    """When the limit in a harness's own message ends, or None when it does not say. Claude Code gives the reset
    only as clock text. That names the first such time after `written`, when the message was recorded."""
    m = _RESET_EPOCH.search(note)
    if m:
        return float(m.group(1))
    m = _RESET_CLOCK.search(note)
    if not m or m.group("month") and m.group("month") not in _MONTHS:
        return None
    try:
        if not 1 <= int(m.group("hour")) <= 12:
            return None
        zone = None
        if m.group("zone"):
            if m.group("zone").upper() in ("UTC", "GMT"):
                zone = timezone.utc
            else:
                from zoneinfo import ZoneInfo
                zone = ZoneInfo(m.group("zone"))
        start = datetime.fromtimestamp(written, zone)
        when = start.replace(hour=int(m.group("hour")) % 12 + (12 if m.group("half") == "p" else 0),
                             minute=int(m.group("minute") or 0), second=0, microsecond=0)
        if m.group("month"):
            when = when.replace(month=_MONTHS.index(m.group("month")) + 1, day=int(m.group("day")))
            if when < start - timedelta(days=180):
                when = when.replace(year=when.year + 1)
        elif when <= start:
            when += timedelta(days=1)
        return when.timestamp()
    except (ValueError, OverflowError, OSError, LookupError):   # an impossible date, or a zone this machine lacks
        return None


def live_signals(sig: Signals, mtime: float, now: float) -> Signals:
    """`sig` without a rate limit or quota that has run out: its reset time passed, or the session
    (last written at `mtime`) is older than the longest plan window."""
    resets = _epoch(sig.resets_at)
    if resets is None and sig.rate_limited:
        resets = _note_reset(sig.rate_limit_note, _epoch(sig.rate_limited_at) or mtime)
    if (resets is not None and resets <= now) or now - mtime > PLAN_WINDOW_S:
        return dataclasses.replace(sig, rate_limited=False, rate_limit_note="", quota_used_pct=None)
    return sig


def status_rows(refs: List[Ref], warn_pct: float = WARN_PCT, critical_pct: float = CRITICAL_PCT,
                active_hours: float = ACTIVE_HOURS, now: Optional[float] = None) -> List[dict]:
    """One row of pressure signals per ref, in order. Reads only the newest usage record of each.

    A rate limit whose reset time has passed no longer counts, nor does one on a session idle for over
    7 days. A session written more than `active_hours` ago is `stale`: its level is shown, but
    `is_pressure` ignores it.
    """
    now = time.time() if now is None else now
    scrub = Scrubber(home=os.path.expanduser("~"))
    rows = []
    for ref in refs:
        sig, model = Signals(), ""
        mod = adapters.get(ref.harness)
        try:
            sess = mod.load(ref, want={}) if mod else None
        except Exception:
            sess = None
        if sess is not None:
            sig, model = sess.signals, sess.model
        age_s = max(0, int(now - ref.mtime))
        sig = live_signals(sig, ref.mtime, now)
        rows.append({
            "harness": ref.harness,
            "session_id": scrub(ref.session_id),
            "age_s": age_s,
            "stale": age_s > active_hours * 3600,
            "model": scrub(fold(model, 120)),
            "context_pct": sig.context_pct,
            "context_tokens": sig.context_tokens,
            "context_window": sig.context_window,
            "headroom_tokens": sig.headroom_tokens,
            "quota_used_pct": sig.quota_used_pct,
            "rate_limited": sig.rate_limited,
            "level": sig.level(warn_pct, critical_pct),
            "note": scrub(sig.rate_limit_note),
            "resets_at": sig.resets_at,
        })
    return rows


def is_pressure(row: dict) -> bool:
    """Under pressure and live: a stale session's pressure is shown but never acted on."""
    return row["level"] in PRESSURE_LEVELS and not row["stale"]


def worst_level(rows: List[dict]) -> str:
    """The highest level among live (not stale) rows."""
    return max((r["level"] for r in rows if not r["stale"]), key=LEVELS.index, default="unknown")


def most_pressured(rows: List[dict]) -> int:
    """Index of the live row under pressure that was written last, or -1 when there is none."""
    live = [i for i, r in enumerate(rows) if is_pressure(r)]
    return min(live, key=lambda i: (rows[i]["age_s"], -LEVELS.index(rows[i]["level"]), -(rows[i]["context_pct"] or 0.0)),
               default=-1)


def dump_json(obj: object) -> str:
    return json.dumps(obj, indent=2, ensure_ascii=False) + "\n"


def refuse_symlink(path: str) -> None:
    """Raise UnsafePath when `path` is a symlink (a missing path is fine)."""
    if os.path.islink(path):
        raise UnsafePath("%s is a symlink; hcp will not write through it" % path)


def write_atomic(path: str, text: str, only_if_changed: bool = False) -> bool:
    """Write `text` to `path` through an exclusive temp file in the same directory. Returns whether it wrote."""
    data = text.encode("utf-8")
    if os.path.exists(path) and not os.path.isfile(path) and not os.path.isdir(path):   # /dev/stdout, a FIFO: a rename would replace it
        with open(path, "wb") as f:
            f.write(data)
        return True
    if only_if_changed:
        try:
            with open(path, "rb") as f:
                if f.read() == data:
                    return False
        except OSError:
            pass
    import tempfile   # not at the top: status never writes, and tempfile costs 5 ms to import
    folder, name = os.path.split(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".%s." % name, suffix=".tmp")   # O_EXCL, unpredictable name
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        umask = os.umask(0)
        os.umask(umask)
        os.chmod(tmp, 0o666 & ~umask)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return True
