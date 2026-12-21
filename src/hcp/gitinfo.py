"""Read-only git snapshot of a working directory. Never raises; missing git or a non-repo gives empties."""
from __future__ import annotations

import os
import subprocess
from typing import Dict, List, Union

TIMEOUT_S = 2.0
MAX_DIRTY = 20
# A repo's own config must not run anything: no pager, fsmonitor or external diff driver.
_GIT = ["git", "--no-pager", "-c", "core.fsmonitor=false", "-c", "diff.external=", "-c", "core.quotepath=off"]

Snapshot = Dict[str, Union[str, List[str]]]


def _empty() -> Snapshot:
    return {"repo_root": "", "branch": "", "head_sha": "", "dirty_files": [], "diff_stat": ""}


def _git(cwd: str, *args: str) -> str:
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0", LC_ALL="C", GIT_TERMINAL_PROMPT="0")
    env.pop("GIT_EXTERNAL_DIFF", None)
    try:
        done = subprocess.run(
            _GIT + ["-C", cwd] + list(args),
            stdin=subprocess.DEVNULL, capture_output=True, timeout=TIMEOUT_S, env=env,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""
    return done.stdout.decode("utf-8", "replace")


def _branch(header: str) -> str:
    """Branch name from the `## ...` line of `status --branch`; '' when detached or unborn without a name."""
    text = header[3:].strip()
    for prefix in ("No commits yet on ", "Initial commit on "):
        if text.startswith(prefix):
            return text[len(prefix):].strip()
    if text.startswith("HEAD (no branch)"):
        return ""
    return text.split("...", 1)[0].strip()


def snapshot(cwd: str) -> Snapshot:
    snap = _empty()
    if not cwd or not os.path.isdir(cwd):
        return snap
    top = _git(cwd, "rev-parse", "--show-toplevel", "--short=12", "HEAD").splitlines()
    if not top:
        return snap
    snap["repo_root"] = top[0]
    if len(top) > 1:
        snap["head_sha"] = top[1].strip()
    lines = _git(cwd, "status", "--porcelain=v1", "--branch", "--untracked-files=normal").splitlines()
    if lines and lines[0].startswith("## "):
        snap["branch"] = _branch(lines[0])
        lines = lines[1:]
    snap["dirty_files"] = [ln for ln in lines if ln.strip()][:MAX_DIRTY]
    snap["diff_stat"] = _git(cwd, "diff", "--no-textconv", "--no-ext-diff", "--shortstat", "HEAD").strip()
    return snap
