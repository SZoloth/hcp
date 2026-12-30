"""The hcp.checkpoint.v1 JSON Schema (HCP Layer 2). `schemas/checkpoint.v1.json` is generated from it."""
from __future__ import annotations

from hcp import SCHEMA_ID

MAX_TOKENS = 2000      # protocol ceiling for one envelope, and the default hard stop
TARGET_TOKENS = 500    # the size to aim for: only the user's words, the agent's last reply and the calls after it may pass it

_STR = {"type": "string"}
_SHORT = {"type": "string", "maxLength": 400}
_STRS = {"type": "array", "items": _SHORT}
_NUM = {"type": "number", "minimum": 0}

# Always present. Every other field is omitted when its value is empty ("", [], 0, false or null);
# a consumer reads a missing field as that empty value.
REQUIRED = ("schema", "source_harness", "session_id", "repo_root", "branch", "head_sha", "pressure",
            "redactions_applied")

SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "https://raw.githubusercontent.com/SZoloth/hcp/main/schemas/checkpoint.v1.json",
    "title": SCHEMA_ID,
    "description": "Portable checkpoint of one coding-agent session: how its conversation ended, its git state, "
                   "and how much pressure it was under. Built from native stores with zero LLM tokens; "
                   "aims for %d tokens and never passes %d. Optional fields are omitted when empty." % (TARGET_TOKENS, MAX_TOKENS),
    "type": "object",
    "additionalProperties": True,
    "required": list(REQUIRED),
    "properties": {
        "schema": {"const": SCHEMA_ID},
        "source_harness": {"type": "string", "pattern": "^[a-z][a-z0-9_]*$"},
        "session_id": _STR,
        "model": _STR,
        "captured_at": {"type": "string", "description": "ISO 8601 time of the newest record read"},
        "repo_root": _STR,
        "branch": _STR,
        "head_sha": {"type": "string", "pattern": "^([0-9a-f]{7,40})?$", "description": "short HEAD sha; '' when not a git repo"},
        "dirty_files": {**_STRS, "description": "git status --short lines"},
        "diff_stat": {"type": "string", "description": "git diff --shortstat against HEAD"},
        "pressure": {
            "type": "object",
            "additionalProperties": True,
            "required": ["level"],
            "properties": {
                "level": {"enum": ["unknown", "ok", "warn", "critical", "rate_limited"]},
                "context_pct": _NUM,
                "quota_used_pct": _NUM,
                "note": {**_SHORT, "description": "the harness's own rate-limit message"},
                "resets_at": {"type": "string", "description": "ISO 8601 UTC"},
            },
        },
        "messages": {"type": "array", "items": _STR,
                     "description": "what the user said and the end of the conversation, word for word after scrubbing, oldest first: "
                                    "'user: ...', 'agent: ...', or 'user (answer): <question> -> <answer>' for what the user answered "
                                    "to a question of the agent's or said when refusing a call. '\u2026' marks a cut inside a message, and an item that starts with it "
                                    "stands where messages were left out"},
        "after_last_message": {**_STRS, "description": "the tool calls the agent made after the newest of messages, oldest first: "
                                                       "'<tool>: <what> -> <how it ended>'"},
        "goal": {**_SHORT, "description": "the session's first human ask"},
        "recent_intents": {**_STRS, "description": "the human's recent asks, oldest first, harness noise removed; "
                                                   "the ask that equals goal is left out"},
        "last_assistant_state": _SHORT,
        "files_touched": {**_STRS, "description": "files the agent wrote, oldest first"},
        "recent_commands_or_errors": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": True,
                "required": ["cmd"],
                "properties": {
                    "cmd": _SHORT,
                    "ok": {"type": "boolean", "description": "absent when no result was seen"},
                    "error": _SHORT,
                },
            },
        },
        "open_blockers": {**_STRS, "description": "what to check before retrying, newest first: open failures "
                                                  "and the dead ends, suspicions and checks the session stated"},
        "next_action": _SHORT,
        "redactions_applied": {"type": "integer", "minimum": 0},
        "privacy": {"enum": ["off"], "description": "present when the producer left personal details (emails, phone "
                                                    "numbers, listed names) in; secrets are still redacted"},
        "provenance": {
            "type": "object",
            "additionalProperties": True,
            "properties": {
                "truncated": {"type": "boolean", "description": "part of the transcript was not read"},
                "dropped": {"type": "integer", "minimum": 0, "description": "items cut to fit the token budget"},
            },
        },
    },
}
