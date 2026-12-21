"""Adapter registry (HCP Layer 1).

Every adapter is a module that exposes:

    NAME: str                      registry key, e.g. "codex"
    ENV: tuple[str, ...]           env vars that override its store root, highest priority first
    LABEL: str                     human name, e.g. "Codex CLI"
    root() -> str                  store root after env overrides (may not exist)
    discover(cwd: str | None, limit: int) -> list[Ref]
                                   sessions for `cwd` (any cwd when None), newest first; must not
                                   parse transcripts beyond a bounded head read
    by_id(session_id: str) -> Ref | None
                                   discover and by_id return only sessions whose id passes model.SAFE_ID
    load(ref: Ref, budget: int = tail.DEFAULT_BUDGET, want: dict | None = None) -> Session
                                   one bounded reverse scan: signals + a normalized slice. `want`
                                   maps event kind -> count (None = model.WANT; {} = signals only,
                                   stop as soon as the newest usage record is found)
    launch(prompt: str) -> list[str]   argv that starts the harness interactively with `prompt`
    resume(session_id: str) -> list[str]   argv that resumes one of its own sessions

Adapters are read-only. They never write to, lock, or migrate a store, and never raise on a
malformed store: a bad file yields fewer refs or an emptier Session.
"""
from __future__ import annotations

from hcp.adapters import claude_code, codex, cursor, gemini, opencode

ADAPTERS = {m.NAME: m for m in (claude_code, codex, gemini, opencode, cursor)}
ALIASES = {"claude": "claude_code", "claude-code": "claude_code", "gemini-cli": "gemini", "gemini_cli": "gemini"}


def get(name: str):
    """The adapter module for a harness name or alias, or None."""
    key = (name or "").strip().lower()
    return ADAPTERS.get(ALIASES.get(key, key))
