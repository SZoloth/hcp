"""Deterministic secret and PII scrubber.

Every string that leaves the process passes through a `Scrubber`. It applies a fixed, ordered table
of rules (`RULES`); each match is replaced with `[REDACTED:<name>]` and counts as one redaction.
Home directories collapse to `~`. Scrubbing already-scrubbed text changes nothing.
"""
from __future__ import annotations

import base64
import os
import re
from typing import Any, Callable, List, NamedTuple, Optional, Pattern

from hcp.model import visible

_KEY_PREFIXES = r"sk-|sk_|rk_|gh[pousr]_|github_pat_|xox|xapp-|AKIA|ASIA|AIza|eyJ|glpat-|npm_|hf_|ya29\."
_TOKEN_TAIL = (
    r"(?:(?:\r?\n[ \t]*|[ \t])(?!(?:" + _KEY_PREFIXES + r"))"
    r"(?=[A-Za-z0-9_-]*[0-9A-Z])[A-Za-z0-9_-]{16,}(?![A-Za-z0-9_-]))*"
)  # a key wrapped onto the next line, or folded to "key tail" by whitespace collapsing
_NOT_REDACTED = r"(?!\[?REDACTED)"
_ENV_REF_START = r"(?![$<{\[(%])"
_VALUE = r"[^\s\"',;&\\]"


class Rule(NamedTuple):
    name: str
    pattern: Pattern[str]
    accept: Optional[Callable[["re.Match[str]"], bool]] = None


_WORDS = frozenset(("true", "false", "null", "none", "nil", "undefined", "yes", "no", "on", "off"))
_ENV_START = "$<{[(%"


def _placeholder(val: str) -> bool:
    """A value that stands for a secret instead of being one: a variable reference, `***`, `xxxx`, `true`."""
    v = val.strip("\"'").lower()
    return not v or v[0] in _ENV_START or v in _WORDS or len(set(v)) == 1


def _looks_secret(m: "re.Match[str]") -> bool:
    """Generic assignments: `=` always counts; `:` needs a longer value that is not a plain word."""
    val = m.group("val")
    if m.group("kw").lower().startswith("token") and val.replace(".", "").isdigit():
        return False
    if _placeholder(val):
        return False
    if m.group("sep") == "=":
        return True
    if m.group("kw").lower().startswith("passw") and len(val) >= 4 and _opaque(val):
        return True
    return len(val) >= 6 and (len(val) >= 16 or any(c.isdigit() for c in val) or any(not (c.isalnum() or c in "-_") for c in val))


def _opaque(val: str) -> bool:
    """Letters and digits mixed, as generated values are and names mostly are not."""
    return any(c.isdigit() for c in val) and any(c.isalpha() for c in val)


def _opaque_value(m: "re.Match[str]") -> bool:
    """A value of a parameter or flag whose name only hints at a secret (`key`, `code`, `--token`)."""
    val = m.group("val").strip("\"'\\")
    return len(val) >= 12 and _opaque(val) and not _placeholder(val)


def _credentials_header(m: "re.Match[str]") -> bool:
    val = m.group("val")
    return any(c.isdigit() for c in val) or len(val) >= 20 and val.isalnum()


def _cookie(m: "re.Match[str]") -> bool:
    values = [pair.partition("=")[2] for pair in m.group("val").split(";")]
    return any(len(v) >= 12 and _opaque(v) for v in values)


def _basic_pair(m: "re.Match[str]") -> bool:
    """Base64 that decodes to printable `user:password`."""
    try:
        text = base64.b64decode(m.group("val") + "=" * (-len(m.group("val")) % 4), validate=True).decode("utf-8")
    except ValueError:
        return False
    return ":" in text and text.isprintable()


def _quoted_assignment(m: "re.Match[str]") -> bool:
    """A quoted value with spaces: after `=` always, after `:` only with a digit, so `"password": "is required"` stays."""
    val = m.group("val").strip("\"'\\")
    return not _placeholder(val) and (m.group("sep") == "=" or any(c.isdigit() for c in val))


def _dsn_password(m: "re.Match[str]") -> bool:
    val = m.group("val")
    if re.fullmatch(r"[\d/.,%]+", val) and "pass" in m.group("keep").lower():   # a test tally: "pass = 1200"
        return False
    return val[0] not in "/~." and not _placeholder(val) and re.search(r"[0-9!@#%^&*+]", val) is not None


def _argument_secret(m: "re.Match[str]") -> bool:
    val = m.group("val").strip("\"'\\")
    return not _placeholder(val) and not val.startswith("-")


def _quoted_secret(m: "re.Match[str]") -> bool:
    """A quoted value next to the word "password" that is not a plain word or a variable's name."""
    val = m.group("val")[1:-1]
    return not _placeholder(val) and re.search(r"[0-9]|[^\w.-]", val) is not None


def _credential_pair(m: "re.Match[str]") -> bool:
    """`user:password` where the password is not a variable reference."""
    user, sep, pw = m.group("val").strip("\"'\\").partition(":")
    return bool(sep) and bool(pw) and not _placeholder(pw)


def _port_mapping(m: "re.Match[str]") -> bool:
    return re.fullmatch(r"\d{1,5}(?::\d{1,5})?", m.group("val")) is None


def _encoded(m: "re.Match[str]") -> bool:
    """Base64 of `user:password` has a digit, padding, or several capitals; the word "Authentication" has none."""
    val = m.group("val")
    return bool(re.search(r"[0-9+/=]", val)) or sum(c.isupper() for c in val) >= 2


def _rule(name: str, pattern: str, flags: int = 0, accept=None) -> Rule:
    return Rule(name, re.compile(pattern, flags), accept)


_ARG = r"(?:\\?\"[^\"\\\n]*\\?\"|'[^'\n]*'|[^\s\"'\\]+)"   # one shell word, quoted or not
_SAME_COMMAND = r"(?:[^\n|;&]*?|(?:[^\n|;&\"']|\"[^\"\n]*\"|'[^'\n]*')*?)"   # a quoted "|" or "&" does not end it

_PEM_NAME = r" ?[A-Z0-9 ]*PRIVATE KEY(?: BLOCK)? ?-{4,5}"
_B64 = r"[A-Za-z0-9+/=]"
_KEYWORD = r"(?:api[_-]?key|access[_-]?key|private[_-]?key|auth[_-]?key|secret|token|passw(?:or)?d|passphrase|credential)s?"
# Vendor prefixes that are followed by nothing but a secret. The value must hold a digit, so a slug that
# happens to start the same way ("pypi-publish-workflow-for-releases") stays.
_VENDOR = (r"sk-or-v1-|gsk_|xai-|pplx-|do[oprt]_v1_|pypi-|shp(?:at|ca|pa|ss)_|lin_(?:api|oauth)_|vc[pkai]_|ntn_|figd_|dapi|sbp_|"
           r"hv[sbr]\.|r8_|dp\.(?:pt|st|ct|sa)\.|tskey-[a-z]+-|dckr_[a-z]?[po]at_|whsec_|AGE-SECRET-KEY-1|SG\.|glsa_|sq0[a-z]{3}-")

RULES: List[Rule] = [
    _rule("private_key", r"-{4,5} ?BEGIN" + _PEM_NAME + r".*?-{4,5} ?END" + _PEM_NAME, re.S),
    _rule("private_key", r"-{4,5} ?BEGIN" + _PEM_NAME + r".*", re.S),
    # The end of a key whose BEGIN line was cut off, a bare DER body, and a PuTTY key.
    _rule("private_key", r"(?:(?<!" + _B64 + r")" + _B64 + r"{16,}\s+)+(?:" + _B64 + r"{1,80}\s+)?-{4,5} ?END" + _PEM_NAME),
    _rule("private_key", r"(?<!" + _B64 + r")MII" + _B64 + r"{60,}"),
    _rule("private_key", r"(?P<keep>\bPrivate-Lines: \d+\s+)(?:(?<!" + _B64 + r")" + _B64 + r"{16,}\s*)+"),
    _rule("anthropic_key", r"(?<![A-Za-z0-9])sk-ant-[A-Za-z0-9_-]{8,}" + _TOKEN_TAIL),
    _rule("openai_key", r"(?<![A-Za-z0-9])sk-(?:proj-|svcacct-|admin-)[A-Za-z0-9_-]{16,}" + _TOKEN_TAIL),
    _rule("openai_key", r"(?<![A-Za-z0-9])sk-[A-Za-z0-9]{20,}" + _TOKEN_TAIL),
    _rule("stripe_key", r"(?<![A-Za-z0-9])(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}" + _TOKEN_TAIL),
    _rule("google_key", r"(?<![A-Za-z0-9])AIza[0-9A-Za-z_-]{35,}" + _TOKEN_TAIL),
    _rule("google_oauth", r"(?<![A-Za-z0-9])ya29\.[A-Za-z0-9_-]{20,}" + _TOKEN_TAIL),
    _rule("github_token", r"(?<![A-Za-z0-9])(?:gh[pousr]_[A-Za-z0-9]{20,255}|github_pat_[A-Za-z0-9_]{20,255})" + _TOKEN_TAIL),
    _rule("gitlab_token", r"(?<![A-Za-z0-9])glpat-[A-Za-z0-9_-]{20,}" + _TOKEN_TAIL),
    _rule("npm_token", r"(?<![A-Za-z0-9])npm_[A-Za-z0-9]{36,}" + _TOKEN_TAIL),
    _rule("huggingface_token", r"(?<![A-Za-z0-9])hf_[A-Za-z0-9]{30,}" + _TOKEN_TAIL),
    _rule("aws_access_key", r"(?<![A-Z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Z0-9])"),
    _rule("aws_secret",
          r"(?P<keep>aws[_ -]?secret[_ -]?(?:access[_ -]?)?key\\?[\"']?(?:\s*[:=]\s*|\s+)\\?[\"']?)" + _NOT_REDACTED
          + r"(?=[A-Za-z0-9/+=]*(?-i:[0-9A-Z/+]))[A-Za-z0-9/+=]{20,}", re.I),
    _rule("slack_token", r"(?<![A-Za-z0-9])(?:xox[abpors]|xapp)-[A-Za-z0-9-]{10,}" + _TOKEN_TAIL),
    _rule("slack_webhook", r"https?://hooks\.slack\.com/(?:services|triggers|workflows)/[A-Za-z0-9/_-]{8,}"),
    _rule("webhook", r"https?://(?:\w+\.)?discord(?:app)?\.com/api/webhooks/\d+/[A-Za-z0-9_-]{16,}"),
    _rule("bot_token", r"(?<!\d)\d{8,10}:AA[A-Za-z0-9_-]{30,}"),
    _rule("api_key", r"(?<![A-Za-z0-9])(?:" + _VENDOR + r")(?=[A-Za-z_.-]*[0-9])[A-Za-z0-9_.-]{20,}" + _TOKEN_TAIL),
    _rule("api_key", r"(?<![A-Za-z0-9])SK[0-9a-f]{32}(?![0-9a-f])"),
    _rule("basic_auth", r"(?P<keep>\bbasic\s+)(?P<val>[A-Za-z0-9+/]{12,}={0,2})(?![A-Za-z0-9+/=])", re.I, _basic_pair),
    _rule("basic_auth", r"(?P<keep>\bauthorization\\?[\"']?\s*[:=]\s*\\?[\"']?basic\s+)(?P<val>[A-Za-z0-9+/]{8,}={0,2})(?![A-Za-z0-9+/=])",
          re.I, _encoded),
    _rule("bearer", r"(?P<keep>\b(?i:bearer)\s+)(?=[A-Za-z0-9._~+/=-]*[0-9A-Z._/+=])[A-Za-z0-9._~+/=-]{16,}"),
    _rule("bearer", r"(?P<keep>\bbearer(?:%20|\\?[\"']?\s*[:=,]?\s*\\?[\"']))(?P<val>[A-Za-z0-9._~+/=-]{16,})|"
                    r"(?P<keep2>\bbearer\s*[:=]\s*)(?P<val2>[A-Za-z0-9._~+/=-]{16,})", re.I,
          lambda m: _opaque(m.group("val") or m.group("val2"))),
    # header and payload alone are enough to leak the claims: a JWT cut before its signature still counts
    _rule("jwt", r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{5,}\.(?:eyJ[A-Za-z0-9_-]{5,}|[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{8,})(?:\.[A-Za-z0-9_-]*)*…?"),
    _rule("auth_header", r"(?P<keep>\bauthorization\\?[\"']?\s*[:=]\s*\\?[\"']?(?:[A-Za-z][\w-]*\s+)?)" + _NOT_REDACTED
          + r"(?P<val>[A-Za-z0-9+/=_.~:-]{16,})", re.I, _credentials_header),
    _rule("cookie", r"(?P<keep>\b(?:set-)?cookie\\?[\"']?\s*[:=]\s*\\?[\"']?)"
          r"(?P<val>[\w.$-]+=[^\s;,\"'\\]+(?:;\s*[\w.$-]+=[^\s;,\"'\\]+)*)", re.I, _cookie),
    # A signed URL is a credential, and so is a key or an OAuth code in a query string.
    _rule("url_secret", r"(?P<keep>[?&;](?:[\w-]*signature|[\w-]*credential|sig|key|code|auth|authkey|session|sid|jwt|ticket|pass|pwd)=)"
          + _NOT_REDACTED + r"(?P<val>[^\s&#\"'<>\\]{12,})", re.I, _opaque_value),
    _rule("url_password", r"(?P<keep>\b(?:postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|rediss?|amqps?)://[^\s:/@]*:)(?!\d{2,5}/)"
          + _NOT_REDACTED + r"[^\s,;\"']+(?=@)"),
    _rule("url_password", r"(?P<keep>\bhttps?://)(?P<val>[A-Za-z0-9_-]{20,})(?=@)", 0, _opaque_value),
    # The password may hold "@": the userinfo ends at the last "@" before the host. The password ends at "@", or, when a cut made before scrubbing removed the "@", at the cut ("…" or the
    # end of the text). A cut tail must be 8+ characters and not all digits, so "host:8080" stays a port.
    _rule("url_password", r"(?P<keep>\b[A-Za-z][A-Za-z0-9+.-]*://[^\s:/@\[]*:)" + _NOT_REDACTED
          + r"(?:[^\s/?#]+(?=@)|(?![0-9]+(?:…|$))[^\s/?#@…]{8,}(?=…|$))"),
    _rule("cli_password", r"(?P<keep>\bcurl\b" + _SAME_COMMAND + r"\s(?:-[A-Za-z]*u\s*|--(?:proxy-)?user(?:\s+|=)))" + _NOT_REDACTED
          + r"(?P<val>" + _ARG + ")", 0, _credential_pair),
    _rule("cli_password", r"(?P<keep>(?<![\w-])--(?:password|passwd|pwd)(?:=|[ \t]+))" + _NOT_REDACTED
          + r"(?P<val>" + _ARG + ")", 0, _argument_secret),
    _rule("cli_password", r"(?P<keep>\b(?:mysql(?:admin|dump|check|import|show|slap)?|mariadb(?:-[a-z]+)?)\b" + _SAME_COMMAND + r"\s-p)"
          + _NOT_REDACTED + r"(?!-)(?P<val>" + _ARG + ")", 0, _port_mapping),
    _rule("cli_password", r"(?P<keep>\b(?:sshpass\s+-p|redis-cli\b" + _SAME_COMMAND + r"\s(?:-a|--pass))\s*)" + _NOT_REDACTED
          + r"(?P<val>" + _ARG + ")", 0, _argument_secret),
    _rule("cli_password", r"(?P<keep>\bdocker\s+login\b" + _SAME_COMMAND + r"\s-p\s*)" + _NOT_REDACTED + r"(?P<val>" + _ARG + ")",
          0, _argument_secret),
    _rule("cli_password", r"(?P<keep>(?<![\w-])--?(?:[\w-]+-)?(?:token|api-?key|secret|secret-key|access-key)(?:=|[ \t]+))" + _NOT_REDACTED
          + r"(?P<val>" + _ARG + ")", 0, _opaque_value),
    _rule("cli_password", r"(?P<keep>\b(?:login|user)\s+\S+\s+password\s+)" + _NOT_REDACTED + r"(?P<val>[^\s\"']{6,})", 0, _opaque_value),
    _rule("secret", r"(?P<keep>(?<![A-Za-z0-9$-])(?:pwd|pass)\s*=\s*)" + _NOT_REDACTED + r"(?P<val>[^\s;\"']{4,})", re.I, _dsn_password),
    _rule("secret", r"(?P<keep>" + _KEYWORD + r"\\?[\"']?\s*(?P<sep>[:=])\s*)(?P<val>\\?\"[^\"\\\n]*\s[^\"\\\n]*\\?\"|'[^'\n]*\s[^'\n]*')",
          re.I, _quoted_assignment),
    # prose: the password "Tr0ub4dor&3"
    _rule("secret", r"(?P<keep>\b(?:password|passphrase|passcode|passwd|secret|token|api key)\s+(?:is\s+|was\s+|of\s+)?)" + _NOT_REDACTED
          + r"(?P<val>\"[^\"\s]{4,}\"|'[^'\s]{4,}'|`[^`\s]{4,}`)", re.I, _quoted_secret),
    _rule("email", r"(?<![\w.%+-])(?!git@)[\w.%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}(?![A-Za-z0-9-])(?!:[A-Za-z0-9_~./-])"),
    _rule(
        "secret",
        r"(?P<keep>(?<![A-Za-z0-9_.-])[A-Za-z0-9_.-]*"
        r"(?P<kw>api[_-]?key|access[_-]?key|private[_-]?key|auth[_-]?key|secret|token|passw(?:or)?d|credential)s?"
        r"[A-Za-z0-9_.-]*\\?[\"']?\s*(?P<sep>[:=])\s*\\?[\"']?)"
        r"(?P<val>" + _NOT_REDACTED + _ENV_REF_START + r"(?![^\s\"',;&\\]*\()" + _VALUE + r"{3,})",
        re.I,
        _looks_secret,
    ),
    _rule("home_win", r"(?:\b[A-Za-z]:|\\{2,4}[\w.$-]+)[\\/]{1,2}(?:Users|Documents and Settings)[\\/]{1,2}(?:[\w.@+-]+(?: [\w.@+-]+)?(?=[\\/])|[\w.@+-]+)[\\/]{0,2}"),
    # a Windows drive as WSL and MSYS spell it, then Linux and macOS homes, then the user in Claude Code's project slugs
    _rule("home", r"(?<![\w.~/-])(?:/mnt)?/[a-z]/Users/[\w.@+-]+(?=/|\b)"),
    _rule("home", r"(?<![\w.~-])(?:/var)?/(?:Users|home)/[\w.@+-]+(?=/|\b)"),
    _rule("home_slug", r"(?<=projects/)-(?:Users|home)-[A-Za-z0-9]+(?=-|/|\b)"),
]

_HOME_TOKEN = "~"


def _redaction(rule: Rule, m: "re.Match[str]") -> str:
    if rule.name == "home":
        return _HOME_TOKEN
    if rule.name == "home_win":
        return _HOME_TOKEN + "/" if m.group(0).endswith(("\\", "/")) else _HOME_TOKEN
    if rule.name == "home_slug":
        return "-" + _HOME_TOKEN
    groups = m.groupdict()
    return (groups.get("keep") or groups.get("keep2") or "") + "[REDACTED:%s]" % rule.name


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
        text = visible(text)   # a zero-width character inside a key would hide it from every rule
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
