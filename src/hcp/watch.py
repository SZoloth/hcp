"""Poll a repo's sessions and keep `.hcp/latest.json` + `.hcp/HANDOFF.md` current while one is under pressure."""
from __future__ import annotations

import os
import time
from typing import Callable, List, Optional, Tuple

from hcp import adapters, core, envelope, schema
from hcp.adapters import _common

OUT_DIR = ".hcp"


def write_handoff_files(cp: dict, folder: str) -> bool:
    """Write latest.json, HANDOFF.md and the self-ignoring .gitignore. Rewrites only what changed.

    Raises core.UnsafePath, before writing anything, when `.hcp` or one of its files is a symlink.
    """
    out = os.path.join(folder, OUT_DIR)
    names = ("latest.json", "HANDOFF.md", ".gitignore")
    for path in [out] + [os.path.join(out, n) for n in names]:
        core.refuse_symlink(path)
    os.makedirs(out, exist_ok=True)
    wrote = core.write_atomic(os.path.join(out, "latest.json"), core.dump_json(cp), only_if_changed=True)
    wrote = core.write_atomic(os.path.join(out, "HANDOFF.md"), envelope.render_md(cp).rstrip("\n") + "\n",
                              only_if_changed=True) or wrote
    core.write_atomic(os.path.join(out, ".gitignore"), "*\n", only_if_changed=True)
    return wrote


def tick(cwd: str, warn_pct: float, critical_pct: float, max_tokens: int = schema.DEFAULT_TOKENS,
         active_hours: float = core.ACTIVE_HOURS, now: Optional[float] = None) -> Tuple[str, bool]:
    """One poll. Returns (worst level among live sessions, whether any file changed on disk).

    Only sessions written within `active_hours` count. The newest of those under pressure is written out.
    """
    real = os.path.realpath(cwd)
    crashed: List[str] = []
    refs = core.sessions(cwd, errors=crashed)   # the spelling as given, so a session stored under a symlink is found
    _common.PROBLEMS.extend(e for e in crashed if e not in _common.PROBLEMS)
    rows = core.status_rows(refs, warn_pct, critical_pct, active_hours, now)
    worst = core.worst_level(rows)
    pick = core.most_pressured(rows)
    if pick < 0:
        return worst, False
    ref = refs[pick]
    session = adapters.get(ref.harness).load(ref)
    if not session.events:   # the store was locked since, or holds no work: keep the last good handoff
        return worst, False
    session.signals = core.live_signals(session.signals, ref.mtime, time.time() if now is None else now)
    cp = envelope.build(session, real, max_tokens=max_tokens, warn_pct=warn_pct, critical_pct=critical_pct)
    return worst, write_handoff_files(cp, core.repo_root(real) or real)


def run(cwd: str, warn_pct: float, critical_pct: float, once: bool, interval: float,
        duration: Optional[float], emit: Callable[[str], None],
        sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
        active_hours: float = core.ACTIVE_HOURS) -> int:
    """`hcp watch`. Once: exit 1 when a session is under pressure, 3 when none could be read. Loop: print each change of state, exit 0."""
    if once:
        worst, wrote = tick(cwd, warn_pct, critical_pct, active_hours=active_hours)
        pressure = worst in core.PRESSURE_LEVELS
        emit("%s%s" % (worst, " (handoff written to %s)" % OUT_DIR if wrote else ""))
        if worst == "unknown" and _common.PROBLEMS:
            return 3
        return 1 if pressure else 0
    deadline = None if duration is None else clock() + duration
    last = None
    unread: List[str] = []
    try:
        while True:
            _common.PROBLEMS.clear()
            worst, wrote = tick(cwd, warn_pct, critical_pct, active_hours=active_hours)
            state = worst
            if state != last or wrote:
                emit("%s %s%s" % (time.strftime("%H:%M:%S"), worst, " (handoff written to %s)" % OUT_DIR if wrote else ""))
                last = state
            for p in _common.PROBLEMS:   # said once per change: a watcher that cannot see a store must not look calm
                if p not in unread:
                    emit("%s cannot read a store: %s" % (time.strftime("%H:%M:%S"), p))
            unread = list(_common.PROBLEMS)
            _common.PROBLEMS.clear()
            left = interval if deadline is None else min(interval, deadline - clock())
            if left <= 0:
                return 0
            sleep(left)
    except KeyboardInterrupt:
        return 0
