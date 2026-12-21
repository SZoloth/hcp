"""Shared plumbing for the CLI and the watcher: find sessions, read their pressure, write files."""
from __future__ import annotations

import json
import os
import time
from typing import Dict, List, Optional

from hcp import adapters
from hcp.model import CRITICAL_PCT, LEVELS, WARN_PCT, Ref, Signals
from hcp.scrub import Scrubber

PRESSURE_LEVELS = ("warn", "critical", "rate_limited")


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
        root = repo_root(cwd)
        wheres = [os.path.realpath(cwd)] + ([root] if root and root != os.path.realpath(cwd) else [])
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


def resolve(source: Optional[str], cwd: str) -> Optional[Ref]:
    """A harness name or alias -> its newest session for `cwd`; a session id -> that session;
    None or "auto" -> the newest session of any harness for `cwd`."""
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
    return None


def status_rows(refs: List[Ref], warn_pct: float = WARN_PCT, critical_pct: float = CRITICAL_PCT) -> List[dict]:
    """One row of pressure signals per ref, in order. Reads only the newest usage record of each."""
    now = time.time()
    scrub = Scrubber()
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
        rows.append({
            "harness": ref.harness,
            "session_id": ref.session_id,
            "age_s": max(0, int(now - ref.mtime)),
            "model": scrub(model),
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
    return row["level"] in PRESSURE_LEVELS


def worst_level(rows: List[dict]) -> str:
    return max((r["level"] for r in rows), key=LEVELS.index, default="unknown")


def most_pressured(rows: List[dict]) -> int:
    """Index of the row that needs a handoff first: highest level, then fullest context, then newest."""
    return max(range(len(rows)),
               key=lambda i: (LEVELS.index(rows[i]["level"]), rows[i]["context_pct"] or 0.0, -rows[i]["age_s"]))


def dump_json(obj: object) -> str:
    return json.dumps(obj, indent=2, ensure_ascii=False) + "\n"


def write_atomic(path: str, text: str, only_if_changed: bool = False) -> bool:
    """Write `text` to `path` through a temp file in the same directory. Returns whether it wrote."""
    data = text.encode("utf-8")
    if only_if_changed:
        try:
            with open(path, "rb") as f:
                if f.read() == data:
                    return False
        except OSError:
            pass
    folder, name = os.path.split(os.path.abspath(path))
    tmp = os.path.join(folder, ".%s.%d.tmp" % (name, os.getpid()))
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return True


def summary_line(row: Dict[str, object]) -> str:
    pct = row["context_pct"]
    return "%s %s %s" % (row["level"], row["harness"], "%.0f%%" % pct if pct is not None else "-")
