"""Poll a repo's sessions and keep `.hcp/latest.json` + `.hcp/HANDOFF.md` current while one is under pressure."""
from __future__ import annotations

import os
import sys
import time
from typing import Callable, Optional, Tuple

from hcp import adapters, core, envelope, schema

OUT_DIR = ".hcp"


def write_handoff_files(cp: dict, folder: str) -> bool:
    """Write latest.json, HANDOFF.md and the self-ignoring .gitignore. Rewrites only what changed."""
    out = os.path.join(folder, OUT_DIR)
    os.makedirs(out, exist_ok=True)
    wrote = core.write_atomic(os.path.join(out, "latest.json"), core.dump_json(cp), only_if_changed=True)
    wrote = core.write_atomic(os.path.join(out, "HANDOFF.md"), envelope.render_md(cp).rstrip("\n") + "\n",
                              only_if_changed=True) or wrote
    core.write_atomic(os.path.join(out, ".gitignore"), "*\n", only_if_changed=True)
    return wrote


def tick(cwd: str, warn_pct: float, critical_pct: float, max_tokens: int = schema.DEFAULT_TOKENS) -> Tuple[str, bool]:
    """One poll. Returns (worst level seen, whether any file changed on disk)."""
    cwd = os.path.realpath(cwd)
    refs = core.sessions(cwd)
    rows = core.status_rows(refs, warn_pct, critical_pct)
    worst = core.worst_level(rows)
    if not any(core.is_pressure(r) for r in rows):
        return worst, False
    ref = refs[core.most_pressured(rows)]
    session = adapters.get(ref.harness).load(ref)
    cp = envelope.build(session, cwd, max_tokens=max_tokens)
    return worst, write_handoff_files(cp, core.repo_root(cwd) or cwd)


def run(cwd: str, warn_pct: float, critical_pct: float, once: bool, interval: float,
        duration: Optional[float], emit: Callable[[str], None],
        sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic) -> int:
    """`hcp watch`. Once: exit 1 when a session is under pressure. Loop: print each change of state, exit 0."""
    if once:
        worst, wrote = tick(cwd, warn_pct, critical_pct)
        pressure = worst in core.PRESSURE_LEVELS
        emit("%s%s" % (worst, " (handoff written to %s)" % OUT_DIR if wrote else ""))
        return 1 if pressure else 0
    deadline = None if duration is None else clock() + duration
    last = None
    try:
        while True:
            worst, wrote = tick(cwd, warn_pct, critical_pct)
            state = worst
            if state != last or wrote:
                emit("%s %s%s" % (time.strftime("%H:%M:%S"), worst, " (handoff written to %s)" % OUT_DIR if wrote else ""))
                last = state
            left = interval if deadline is None else min(interval, deadline - clock())
            if left <= 0:
                return 0
            sleep(left)
    except KeyboardInterrupt:
        return 0
