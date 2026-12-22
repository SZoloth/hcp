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
    launch(prompt: str) -> list[str]   argv that starts the harness with `prompt`; [] when its vendor
                                   documents none, so a handoff to it is a paste
    resume(session_id: str) -> list[str]   argv that resumes one of its own sessions; [] when there is none

Adapters are read-only. They never write to, lock, or migrate a store, and never raise on a
malformed store: a bad file yields fewer refs or an emptier Session.
"""
from __future__ import annotations

import importlib
from collections.abc import Mapping

# One module name per adapter; add a new adapter here.
MODULES = ("claude_code", "codex", "gemini", "opencode", "cursor", "antigravity", "devin", "aider", "cline", "roo", "pi")
# Adapters whose reader has met only synthetic fixtures, never a store that the real harness wrote.
FIXTURE_ONLY = ("cursor", "antigravity", "devin", "aider", "cline", "roo", "pi")
ALIASES = {"claude": "claude_code", "claude-code": "claude_code", "gemini-cli": "gemini", "gemini_cli": "gemini",
           "agy": "antigravity", "antigravity-cli": "antigravity", "devin-cli": "devin", "roo-code": "roo", "roocode": "roo"}


class _Registry(Mapping):
    """NAME -> adapter module. A module is imported on first use, so `hcp status --harness codex` loads one."""

    def __getitem__(self, name: str):
        if name not in MODULES:
            raise KeyError(name)
        return importlib.import_module("hcp.adapters." + name)

    def __iter__(self):
        return iter(MODULES)

    def __len__(self) -> int:
        return len(MODULES)


ADAPTERS = _Registry()


def get(name: str):
    """The adapter module for a harness name or alias, or None."""
    key = (name or "").strip().lower()
    return ADAPTERS.get(ALIASES.get(key, key))
