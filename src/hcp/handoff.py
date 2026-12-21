"""HCP Layer 3: turn a checkpoint into the prompt and command that continue it in another harness."""
from __future__ import annotations

import os
import shlex
from typing import List, Optional

from hcp import adapters, envelope


def target_name(name: str) -> Optional[str]:
    """The canonical harness name for a name or alias, or None."""
    mod = adapters.get(name)
    return mod.NAME if mod else None


def label(name: str) -> str:
    mod = adapters.get(name)
    return mod.LABEL if mod else name


def launch(target: str, prompt: str) -> List[str]:
    """argv that starts `target` with `prompt`. Raises KeyError for an unknown target."""
    mod = adapters.get(target)
    if mod is None:
        raise KeyError(target)
    return list(mod.launch(prompt))


def resume(target: str, session_id: str) -> List[str]:
    """argv that resumes one of `target`'s own sessions. Raises KeyError for an unknown target."""
    mod = adapters.get(target)
    if mod is None:
        raise KeyError(target)
    return list(mod.resume(session_id))


def prompt(cp: dict) -> str:
    """A paste-ready prompt: where the work came from, the Markdown handoff, and how to start safely."""
    repo = os.path.basename((cp.get("repo_root") or "").rstrip("/")) or "this repo"
    where = "%s@%s" % (repo, cp["branch"]) if cp.get("branch") else repo
    sid = cp.get("session_id") or "unknown"
    head = "Continue work from a %s session (%s) in %s." % (label(cp.get("source_harness", "")), sid, where)
    tail = ("Verify git state first (git status, git log -3) and compare it with the handoff before you edit. "
            "Do not repeat the failed commands or blockers listed above.")
    return "\n\n".join((head, envelope.render_md(cp).strip(), tail))


def shell(argv: List[str]) -> str:
    return " ".join(shlex.quote(a) for a in argv)
