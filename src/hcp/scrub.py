"""Deterministic secret and PII scrubber.

Every string that leaves the process passes through a `Scrubber`. It applies a fixed, ordered table
of rules (`RULES`); each match is replaced with `[REDACTED:<name>]` and counts as one redaction.
Home directories collapse to `~`. Scrubbing already-scrubbed text changes nothing.
"""
from __future__ import annotations

import os
import re
from typing import Any, Callable, List, NamedTuple, Optional, Pattern

_TOKEN_TAIL = (
    r"(?:(?:\r?\n[ \t]*|[ \t])(?!(?:sk-|gh[pousr]_|github_pat_|xox|AKIA|ASIA|AIza|eyJ))"
    r"(?=[A-Za-z0-9_-]*[0-9A-Z])[A-Za-z0-9_-]{16,}(?![A-Za-z0-9_-]))*"
)  # a key wrapped onto the next line, or folded to "key tail" by whitespace collapsing
_NOT_REDACTED = r"(?!\[?REDACTED)"
_ENV_REF_START = r"(?![$<{\[(%])"
_VALUE = r"[^\s\"',;&\\]"


class Rule(NamedTuple):
    name: str
    pattern: Pattern[str]
    accept: Optional[Callable[["re.Match[str]"], bool]] = None


def _looks_secret(m: "re.Match[str]") -> bool:
    """Generic assignments: `=` always counts; `:` needs a value that is not a plain word."""
    val = m.group("val")
    if m.group("kw").lower().startswith("token") and val.replace(".", "").isdigit():
        return False
    if m.group("sep") == "=":
        return True
    return len(val) >= 16 or any(c.isdigit() for c in val) or any(not (c.isalnum() or c in "-_") for c in val)


def _rule(name: str, pattern: str, flags: int = 0, accept=None) -> Rule:
    return Rule(name, re.compile(pattern, flags), accept)


RULES: List[Rule] = [
    _rule("private_key", r"-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----.*?-----END [A-Z ]*PRIVATE KEY(?: BLOCK)?-----", re.S),
    _rule("private_key", r"-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----.*", re.S),
    _rule("anthropic_key", r"(?<![A-Za-z0-9])sk-ant-[A-Za-z0-9_-]{8,}" + _TOKEN_TAIL),
    _rule("openai_key", r"(?<![A-Za-z0-9])sk-(?:proj-|svcacct-|admin-)[A-Za-z0-9_-]{16,}" + _TOKEN_TAIL),
    _rule("openai_key", r"(?<![A-Za-z0-9])sk-[A-Za-z0-9]{20,}" + _TOKEN_TAIL),
    _rule("google_key", r"(?<![A-Za-z0-9])AIza[0-9A-Za-z_-]{35,}" + _TOKEN_TAIL),
    _rule("github_token", r"(?<![A-Za-z0-9])(?:gh[pousr]_[A-Za-z0-9]{20,255}|github_pat_[A-Za-z0-9_]{20,255})" + _TOKEN_TAIL),
    _rule("aws_access_key", r"(?<![A-Z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Z0-9])"),
    _rule("aws_secret", r"(?P<keep>aws_?secret_?access_?key\\?[\"']?\s*[:=]\s*\\?[\"']?)" + _NOT_REDACTED + r"[A-Za-z0-9/+=]{40,}", re.I),
    _rule("slack_token", r"(?<![A-Za-z0-9])xox[abpors]-[A-Za-z0-9-]{10,}" + _TOKEN_TAIL),
    _rule("bearer", r"(?P<keep>\b(?i:bearer)\s+)(?=[A-Za-z0-9._~+/=-]*[0-9A-Z._/+=])[A-Za-z0-9._~+/=-]{16,}"),
    _rule("jwt", r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{5,}\.eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*"),
    _rule("url_password", r"(?P<keep>\b[A-Za-z][A-Za-z0-9+.-]*://[^\s:/@]*:)" + _NOT_REDACTED + r"[^\s@/]+(?=@)"),
    _rule("email", r"(?<![A-Za-z0-9._%+-])(?!git@)[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}(?![A-Za-z0-9-])(?!:[A-Za-z0-9_~./-])"),
    _rule(
        "secret",
        r"(?P<keep>(?<![A-Za-z0-9_.-])[A-Za-z0-9_.-]*"
        r"(?P<kw>api[_-]?key|access[_-]?key|private[_-]?key|auth[_-]?key|secret|token|passw(?:or)?d|credential)s?"
        r"[A-Za-z0-9_.-]*\\?[\"']?\s*(?P<sep>[:=])\s*\\?[\"']?)"
        r"(?P<val>" + _NOT_REDACTED + _ENV_REF_START + r"(?![^\s\"',;&\\]*\()" + _VALUE + r"{6,})",
        re.I,
        _looks_secret,
    ),
    _rule("home", r"(?<![A-Za-z0-9_.~-])/(?:Users|home)/[A-Za-z0-9._@+-]+(?=/|\b)"),
    _rule("home_win", r"\b[A-Za-z]:\\{1,2}Users\\{1,2}[A-Za-z0-9._@+-]+(?:\\{1,2}|\b)"),
]

_HOME_TOKEN = "~"


def _redaction(rule: Rule, m: "re.Match[str]") -> str:
    if rule.name == "home":
        return _HOME_TOKEN
    if rule.name == "home_win":
        return _HOME_TOKEN + "/" if m.group(0).endswith("\\") else _HOME_TOKEN
    return (m.groupdict().get("keep") or "") + "[REDACTED:%s]" % rule.name


class Scrubber:
    """`Scrubber(home)(text)` returns scrubbed text; `.count` totals redactions across calls."""

    def __init__(self, home: Optional[str] = None):
        self.count = 0
        self._rules = list(RULES)
        home = (home or "").rstrip("/\\")
        if len(home) > 1 and home != "~":
            # git reports real paths, so a symlinked $HOME must match in both spellings, longest first
            spellings = sorted({home, os.path.realpath(home).rstrip("/\\")}, key=len, reverse=True)
            for spelling in reversed(spellings):
                exact = re.compile(r"(?<![A-Za-z0-9_.~-])" + re.escape(spelling) + r"(?![A-Za-z0-9_-])")
                self._rules.insert(0, Rule("home", exact))

    def __call__(self, text: str) -> str:
        if not text:
            return text
        for rule in self._rules:
            text = rule.pattern.sub(lambda m, r=rule: self._apply(r, m), text)
        return text

    def _apply(self, rule: Rule, m: "re.Match[str]") -> str:
        if rule.accept is not None and not rule.accept(m):
            return m.group(0)
        self.count += 1
        return _redaction(rule, m)

    def walk(self, obj: Any) -> Any:
        """A scrubbed deep copy of a JSON value. Dict keys are left alone."""
        if isinstance(obj, str):
            return self(obj)
        if isinstance(obj, dict):
            return {k: self.walk(v) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [self.walk(v) for v in obj]
        return obj
