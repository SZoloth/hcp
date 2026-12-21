"""HCP Layer 3: turn a checkpoint into the prompt and command that continue it in another harness."""
from __future__ import annotations

import os
import shlex
from typing import Dict, List, Optional

from hcp import adapters, envelope

# argv templates are the fallback; an adapter's own launch()/resume() wins when it has one.
TARGETS: Dict[str, dict] = {
    "claude_code": {"label": "Claude Code", "launch": ["claude", "{prompt}"], "resume": ["claude", "--resume", "{id}"]},
    "codex": {"label": "Codex CLI", "launch": ["codex", "{prompt}"], "resume": ["codex", "resume", "{id}"]},
    "gemini": {"label": "Gemini CLI", "launch": ["gemini", "-i", "{prompt}"], "resume": ["gemini", "--resume", "{id}"]},
    "opencode": {"label": "OpenCode", "launch": ["opencode", "--prompt", "{prompt}"],
                 "resume": ["opencode", "--session", "{id}"]},
}


def target_name(name: str) -> Optional[str]:
    """The canonical TARGETS key for a name or alias, or None."""
    mod = adapters.get(name)
    return mod.NAME if mod and mod.NAME in TARGETS else None


def label(name: str) -> str:
    key = target_name(name)
    return TARGETS[key]["label"] if key else name


def _fill(template: List[str], **values: str) -> List[str]:
    return [part.format(**values) if "{" in part else part for part in template]


def launch(target: str, prompt: str) -> List[str]:
    key = target_name(target)
    if key is None:
        raise KeyError(target)
    mod = adapters.get(key)
    fn = getattr(mod, "launch", None)
    return list(fn(prompt)) if fn else _fill(TARGETS[key]["launch"], prompt=prompt)


def resume(target: str, session_id: str) -> List[str]:
    key = target_name(target)
    if key is None:
        raise KeyError(target)
    mod = adapters.get(key)
    fn = getattr(mod, "resume", None)
    return list(fn(session_id)) if fn else _fill(TARGETS[key]["resume"], id=session_id)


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
