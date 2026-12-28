"""Read-only git snapshot of a working directory. Never raises; missing git or a non-repo gives empties.

Two `git` processes run at once: `status --porcelain=v2 --branch` (branch, head, dirty files) and
`diff --shortstat HEAD`. The repo root comes from a walk up the directory tree, so a snapshot costs
about one `git` start-up of wall time, not three.
"""
from __future__ import annotations

import os
import signal
import subprocess
import time
from typing import Dict, List, Optional, Tuple, Union

TIMEOUT_S = 2.0
MAX_DIRTY = 20
SHA_LEN = 12
UNREAD = "not read: git status took too long, so changed files are not listed"
# Turn off what a repo's config could run during a snapshot: the pager, fsmonitor, and external diff
# drivers. A clean filter defined in .git/config can still run when status re-hashes a file; reading a
# repo whose .git/config an attacker wrote is out of scope, as it is for git itself.
_GIT = ["git", "--no-pager", "-c", "core.fsmonitor=false", "-c", "diff.external=", "-c", "core.quotepath=off"]
_STATUS = ["status", "--porcelain=v2", "--branch", "--untracked-files=normal", "-z"]
_DIFF = ["diff", "--no-textconv", "--no-ext-diff", "--shortstat", "HEAD"]
_SPLITS = {"1": 8, "2": 9, "u": 10}   # separators before the path in an ordinary, renamed or unmerged entry
_QUOTED = frozenset('"\\ \x7f')   # besides control characters: what makes `git status --short` quote a path
_ESCAPES = {"\a": "\\a", "\b": "\\b", "\t": "\\t", "\n": "\\n", "\v": "\\v", "\f": "\\f", "\r": "\\r",
            '"': '\\"', "\\": "\\\\"}

Snapshot = Dict[str, Union[str, List[str]]]
Run = Optional[Tuple[int, str]]   # (exit code, stdout); None when git did not start or ran out of time


def _empty() -> Snapshot:
    return {"repo_root": "", "branch": "", "head_sha": "", "dirty_files": [], "diff_stat": ""}


def _env() -> Dict[str, str]:
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0", LC_ALL="C", GIT_TERMINAL_PROMPT="0")
    env.pop("GIT_EXTERNAL_DIFF", None)
    return env


def _start(cwd: str, args: List[str], env: Dict[str, str]) -> Optional["subprocess.Popen[bytes]"]:
    try:
        return subprocess.Popen(_GIT + ["-C", cwd] + args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, env=env, start_new_session=os.name == "posix")
    except (OSError, ValueError):
        return None


def _finish(proc: Optional["subprocess.Popen[bytes]"], deadline: float) -> Run:
    if proc is None:
        return None
    try:
        out, _ = proc.communicate(timeout=max(0.05, deadline - time.monotonic()))
    except (OSError, subprocess.SubprocessError, ValueError):
        # Kill the whole process group: a `git` wrapper's child can hold stdout open after git dies.
        try:
            if os.name == "posix" and isinstance(proc.pid, int) and proc.pid > 1:
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except (OSError, ValueError):
            pass
        try:
            proc.communicate(timeout=0.5)
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
        return None
    return proc.returncode, out.decode("utf-8", "replace")


def _toplevel(cwd: str) -> str:
    """The physical directory holding the nearest `.git` above `cwd`, as `git rev-parse --show-toplevel` says."""
    cur = os.path.realpath(cwd)
    while True:
        dot = os.path.join(cur, ".git")
        if os.path.isfile(dot) or os.path.isfile(os.path.join(dot, "HEAD")):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            return ""
        cur = parent


def _quote(path: str) -> str:
    """`path` as `git status --short` prints it: C-quoted when it holds a control character, space, quote or backslash."""
    if not any(c < " " or c in _QUOTED for c in path):
        return path
    out = []
    for c in path:
        if c in _ESCAPES:
            out.append(_ESCAPES[c])
        elif c < " " or c == "\x7f":
            out.append("\\%03o" % ord(c))
        else:
            out.append(c)
    return '"' + "".join(out) + '"'


def _parse(text: str) -> Tuple[str, str, List[str]]:
    """(branch, head_sha, dirty lines as `XY path`) from `status --porcelain=v2 -z`."""
    branch, sha, dirty = "", "", []
    fields = text.split("\0")
    i = 0
    while i < len(fields):
        entry = fields[i]
        i += 1
        kind = entry[:1]
        if kind == "#":
            name, _, value = entry[2:].partition(" ")
            if name == "branch.head" and value != "(detached)":
                branch = value.strip()
            elif name == "branch.oid" and value != "(initial)":
                sha = value.strip()[:SHA_LEN]
        elif kind in _SPLITS:
            parts = entry.split(" ", _SPLITS[kind])
            xy = parts[1].replace(".", " ")
            path = _quote(parts[-1])
            if kind == "2":
                path = "%s -> %s" % (_quote(fields[i] if i < len(fields) else ""), path)
                i += 1
            dirty.append("%s %s" % (xy, path))
        elif kind == "?":
            dirty.append("?? " + _quote(entry[2:]))
    return branch, sha, dirty


def snapshot(cwd: str) -> Snapshot:
    snap = _empty()
    if not cwd or not os.path.isdir(cwd):
        return snap
    env = _env()
    deadline = time.monotonic() + TIMEOUT_S
    status = _start(cwd, _STATUS, env)
    diff = _start(cwd, _DIFF, env) if status is not None else None
    # GIT_DIR and GIT_WORK_TREE move the work tree; only git knows where it went then.
    asked = _start(cwd, ["rev-parse", "--show-toplevel"], env) if "GIT_DIR" in env or "GIT_WORK_TREE" in env else None
    ran = _finish(status, deadline)
    stat = _finish(diff, deadline)
    top = _finish(asked, deadline) if asked is not None else None
    if asked is None:
        root = _toplevel(cwd)
    else:
        root = top[1].strip() if top and top[0] == 0 else ""
    if not root or status is None or (ran is not None and ran[0] != 0):
        return snap
    snap["repo_root"] = root
    if ran is None:   # too slow to list its files in time: the commit and branch are cheap, and the reader must know what is missing
        head = _finish(_start(cwd, ["rev-parse", "HEAD", "--abbrev-ref", "HEAD"], env), time.monotonic() + TIMEOUT_S / 2)
        names = head[1].split("\n") if head and head[0] == 0 else []
        if len(names) > 1:
            snap["head_sha"], snap["branch"] = names[0][:SHA_LEN], "" if names[1] == "HEAD" else names[1]
        snap["diff_stat"] = UNREAD
        return snap
    branch, sha, dirty = _parse(ran[1])
    snap["branch"], snap["head_sha"], snap["dirty_files"] = branch, sha, dirty[:MAX_DIRTY]
    if stat is not None and stat[0] == 0:
        snap["diff_stat"] = stat[1].strip()
    return snap


def tracked(path: str) -> Optional[bool]:
    """Whether git tracks `path`: the file came with the repo, so somebody else may have written it. None when git
    does not say, as in a repo that another user owns."""
    folder, name = os.path.split(path)
    ran = _finish(_start(folder, ["ls-files", "--error-unmatch", "--", ":(literal)" + name], _env()), time.monotonic() + TIMEOUT_S)
    return {0: True, 1: False}.get(ran[0]) if ran is not None else None
