"""Deterministic secret and PII scrubber.

Every string that leaves the process passes through a `Scrubber`. It applies a fixed, ordered table
of rules (`RULES`); each match is replaced with `[REDACTED:<name>]` and counts as one redaction.
Home directories collapse to `~`. Names the user listed (`protect`) go last. Scrubbing already-scrubbed
text changes nothing.
"""
from __future__ import annotations

import base64
import os
import re
from typing import Any, Callable, Iterable, List, NamedTuple, Optional, Pattern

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
_PASSWORD_WORDS = frozenset(("string", "str", "text", "password", "passwd", "required", "optional", "hidden", "secret", "invalid", "missing",
                             "incorrect", "changeme", "example", "input", "boolean", "varchar", "redacted"))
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


def _opaque_pass(m: "re.Match[str]") -> bool:
    return _opaque(m.group("val")) and not _placeholder(m.group("val"))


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


def _random_value(m: "re.Match[str]") -> bool:
    """Opaque, and not a function name or a path: "refresh token rotate_refresh_token_v2", "auth token src/auth/v2_tokens"."""
    parts = re.split(r"[_/-]", m.group("val"))
    return _opaque_value(m) and not (len(parts) > 1 and all(re.fullmatch(r"[A-Za-z]*\d{0,4}", p) for p in parts))


def _named_key(m: "re.Match[str]") -> bool:
    """`FAL_KEY=<value>`: a long opaque value, unless the name says the key is public or only finds something."""
    val = m.group("val")
    return len(val) >= 16 and _opaque(val) and re.search(
        r"(?:^|_)(?:public|pub|publishable|cache|primary|foreign|partition|sort|idempotency|object|s3|row|group)_?key$", m.group("name"), re.I) is None


def _json_password(m: "re.Match[str]") -> bool:
    """`"password": "swordfish"`, but not a type, a form label or a translation of the word."""
    return m.group("val").lower() not in _PASSWORD_WORDS and not _placeholder(m.group("val"))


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


def _bare_password(m: "re.Match[str]") -> bool:
    """`12:ana@example.com` is a line number and an address; `10234:hunter2@proxy.example.com` is a proxy login."""
    return not _placeholder(m.group("val")) and (not m.group("user").isdigit() or _opaque(m.group("val")))


def _port_mapping(m: "re.Match[str]") -> bool:
    return re.fullmatch(r"\d{1,5}(?::\d{1,5})?", m.group("val")) is None


def _encoded(m: "re.Match[str]") -> bool:
    """Base64 of `user:password` has a digit, padding, or several capitals; the word "Authentication" has none."""
    val = m.group("val")
    return bool(re.search(r"[0-9+/=]", val)) or sum(c.isupper() for c in val) >= 2


def _us_number(digits: str) -> bool:
    """Ten digits, or eleven with a leading 1, that North America could assign: no area code or exchange starts with 0 or 1."""
    d = [int(c) for c in digits if c.isdecimal()]
    if len(d) == 11 and d[0] == 1:
        d = d[1:]
    return len(d) == 10 and d[0] > 1 and d[3] > 1 and d[1:3] != [1, 1]


def _phone(m: "re.Match[str]") -> bool:
    """Digits grouped as a phone number. Ten bare digits are an id or a timestamp far more often, so they need `+1` or a label."""
    if not _us_number(m.group("num")):
        return False
    before, after = m.string[max(0, m.start() - 14):m.start()], m.string[m.end():m.end() + 14]
    if re.search(r"\d[-.]$", before) or re.match(r"[-.]\d", after):   # part of a longer id, version or decimal
        return False
    a, b = m.group("a"), m.group("b")
    if m.group(0).startswith("+") or m.group("open") and a.startswith(")"):
        return True
    if not (a and b):
        if before[-1:].isalnum() or after[:1].isalnum():   # inside a UUID: "9f3c-a303-5550142b..."
            return False
        if re.fullmatch(r"(?:[01]\d|2[0-3])[0-5]\d[0-5]\d-(?:0\d|1[0-2])(?:00|30)", m.group(0)):   # a time and its UTC offset
            return False
        return "-" in (a, b, m.group("one") and m.group("one")[-1])
    if a == b == ".":
        return not before[-1:].isalnum() or re.search(r"\\[nrt]$", before) is not None
    if a.isspace() and b.isspace():   # a row of numbers: "200 512 4096", "300 250 1024 512"
        round_area = m.group("area")[1:] == "00" and m.group("area")[0] in "234567"
        row = re.search(r"\d\d\s$", before) and not re.search(r"\d{3}\D\d{3}\D\d{4}\s$", before) \
            or re.match(r"\s\d\d", after) and not re.match(r"\s\(?\d{3}\D{1,2}\d{3}\D\d{4}", after)
        return not (round_area or row)
    return True


def _foreign_phone(m: "re.Match[str]") -> bool:
    """`+44 20 7946 0958` or `+447911 123456`. "+2026-12-22" and "+22-12-2026 09:30" are added lines in a diff."""
    s = m.group(0)
    if re.match(r"\+(?:[0-2]?\d|3[01])([-.])(?:0?[1-9]|1[0-2])\1(?:19|20)\d\d(?!\d)", s):
        return False
    return re.match(r"\+(?:\d{1,3}|44\d{2,4})\D", s) is not None and sum(c.isdecimal() for c in s) >= 9


def _rule(name: str, pattern: str, flags: int = 0, accept=None) -> Rule:
    return Rule(name, re.compile(pattern, flags), accept)


_DOMAIN = r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}(?![A-Za-z0-9-])"
_ARG = r"(?:\\?\"[^\"\\\n]*\\?\"|'[^'\n]*'|[^\s\"'\\]+)"   # one shell word, quoted or not


def _command(name: str) -> str:
    """`name` and what follows it in the same shell command; a quoted "|" or "&" does not end it. The match runs from the
    last `name` before a flag, so a text that repeats `name` is read once and not once for each."""
    word = r"\b(?:" + name + r")\b"
    return word + r"(?:(?:(?!" + word + r")[^\n|;&])*?|(?:(?!" + word + r")(?:[^\n|;&\"']|\"[^\"\n]*\"|'[^'\n]*'))*?)"


_PEM_NAME = r" ?[A-Z0-9 ]*PRIVATE KEY(?: BLOCK)? ?-{4,5}"
_B64 = r"[A-Za-z0-9+/=]"
_KEYWORD = r"(?:api[_-]?key|access[_-]?key|private[_-]?key|auth[_-]?key|secret|token|passw(?:or)?d|passphrase|credential)s?"
# Vendor prefixes that are followed by nothing but a secret. The value must hold a digit, so a slug that
# happens to start the same way ("pypi-publish-workflow-for-releases") stays.
_VENDOR = (r"sk-or-v1-|gsk_|xai-|pplx-|do[oprt]_v1_|pypi-|shp(?:at|ca|pa|ss)_|lin_(?:api|oauth)_|vc[pkai]_|ntn_|figd_|dapi|sbp_|"
           r"hv[sbr]\.|r8_|dp\.(?:pt|st|ct|sa)\.|tskey-[a-z]+-|dckr_[a-z]?[po]at_|whsec_|AGE-SECRET-KEY-1|SG\.|glsa_|sq0[a-z]{3}-|"
           r"sb_secret_|cf[uak]t_|sntry[su]_|PMAK-|NRAK-|HRKU-|pscale_(?:tkn|pw|oauth)_|gl(?:cbt|dt|ffct|ft|imt|agent|oas|ptt|rt|soat)-|"
           r"lsv2_[a-z]{2}_|tvly-|pcsk_|rubygems_|GOCSPX-|rdme_|pul-|pnu_|xkeysib-|shippo_(?:live|test)_|"
           r"EZ[AT]K|duffel_(?:live|test)_|dt0c01\.|AKCp|LTAI|CLOJARS_|sm_[aps]at_|sk-None-|AT[AC]TT3|EAACEdEose0cBA|EAA[MC]|"
           r"GR1348941|fo1_")
# Formats whose prefix is too common to stand alone ("key_", "re_", "secret_"), so the rest of the shape has to match.
_SHAPES = (r"(?:napi|rnd|nfp|e2b|jina|ph[xs]|sgp|api_org)_[A-Za-z0-9]{24,}|tfp_[\w-]{40,}|sk_[0-9a-f]{32,}|key_[0-9a-f]{40,}|(?:fc|key)-[0-9a-f]{32}|re_[A-Za-z0-9]{8}_[A-Za-z0-9]{16,}|secret_[A-Za-z0-9]{32,}|"
           r"cio[A-Za-z0-9]{32}|pa-[\w-]{40,}|BSA[\w-]{27,28}|EAAA[\w-]{40,}|1//0[\w-]{40,}|[0-9a-f]{32}-us\d{1,2}|"
           r"pat[A-Za-z0-9]{14}\.[0-9a-f]{40,}|pat-(?:na|eu)\d-[0-9a-f-]{30,}|[\w~.]{3}\dQ~[\w~.-]{31,34}|[A-Za-z0-9]{14}\.atlasv1\.[\w=-]{40,}|"
           r"sk\.eyJ[\w-]{10,}\.[\w-]{10,}|(?:fm2_|fm1[ar]_|ABSK|ops_eyJ|glc_eyJ|sntrys_eyJ)[A-Za-z0-9+/=_-]{20,}|"
           r"(?:prod|dev|preview):[a-z0-9-]+\|[A-Za-z0-9+/=]{30,}|\d/\d{10,}/\d{10,}:[0-9a-f]{32}")

_GAP = r"(?:[-.\u2010-\u2015]|[^\S\n])"   # between the groups of a phone number

RULES: List[Rule] = [
    # To its END line, or to the end of the text when that line is missing.
    _rule("private_key", r"-{4,5} ?BEGIN" + _PEM_NAME + r"(?:.*?-{4,5} ?END" + _PEM_NAME + r"|.*)", re.S),
    # The end of a key whose BEGIN line was cut off (read from its first line only), a bare DER body, and a PuTTY key.
    _rule("private_key", r"(?<!" + _B64 + r"{16}\s)(?:(?<!" + _B64 + r")" + _B64 + r"{16,}\s+)+(?:" + _B64 + r"{1,80}\s+)?-{4,5} ?END" + _PEM_NAME),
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
    _rule("slack_token", r"(?<![A-Za-z0-9])(?:xox[abdeoprs]|xapp)-[A-Za-z0-9-]{10,}" + _TOKEN_TAIL),
    _rule("slack_webhook", r"https?://hooks\.slack\.com/(?:services|triggers|workflows)/[A-Za-z0-9/_-]{8,}"),
    _rule("webhook", r"https?://(?:\w+\.)?discord(?:app)?\.com/api/webhooks/\d+/[A-Za-z0-9_-]{16,}"),
    _rule("bot_token", r"(?<!\d)\d{8,10}:AA[A-Za-z0-9_-]{30,}"),
    _rule("api_key", r"(?<![A-Za-z0-9])(?:" + _VENDOR + r")(?=[A-Za-z_.-]*[0-9])[A-Za-z0-9_.-]{20,}" + _TOKEN_TAIL),
    _rule("api_key", r"(?<![A-Za-z0-9])(?:" + _SHAPES + r")(?![A-Za-z0-9])", 0, lambda m: any(c.isdigit() for c in m.group(0))),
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
    _rule("url_password", r"(?P<keep>\bhttps?://)(?P<val>[A-Za-z0-9_-]{12,})(?=@)", 0, _opaque_value),
    # The password may hold "@": the userinfo ends at the last "@" before the host. The password ends at "@", or, when a cut made before scrubbing removed the "@", at the cut ("…" or the
    # end of the text). A cut tail must be 8+ characters and not all digits, so "host:8080" stays a port.
    _rule("url_password", r"(?P<keep>\b[A-Za-z][A-Za-z0-9+.-]{0,30}://[^\s:/@\[]*:)" + _NOT_REDACTED
          + r"(?:[^\s/?#]+(?=@)|(?![0-9]+(?:…|$))[^\s/?#@…]{8,}(?=…|$))"),
    _rule("cli_password", r"(?P<keep>" + _command("curl") + r"\s(?:-[A-Za-z]*u\s*|--(?:proxy-)?user(?:\s+|=)))" + _NOT_REDACTED
          + r"(?P<val>" + _ARG + ")", 0, _credential_pair),
    _rule("cli_password", r"(?P<keep>(?<![\w-])--(?:password|passwd|pwd)(?:=|[ \t]+))" + _NOT_REDACTED
          + r"(?P<val>" + _ARG + ")", 0, _argument_secret),
    _rule("cli_password", r"(?P<keep>" + _command(r"mysql(?:admin|dump|check|import|show|slap)?|mariadb(?:-[a-z]+)?") + r"\s-p)"
          + _NOT_REDACTED + r"(?!-)(?P<val>" + _ARG + ")", 0, _port_mapping),
    _rule("cli_password", r"(?P<keep>(?:\bsshpass\s+-p|" + _command("redis-cli") + r"\s(?:-a|--pass))\s*)" + _NOT_REDACTED
          + r"(?P<val>" + _ARG + ")", 0, _argument_secret),
    _rule("cli_password", r"(?P<keep>" + _command(r"docker\s+login") + r"\s-p\s*)" + _NOT_REDACTED + r"(?P<val>" + _ARG + ")",
          0, _argument_secret),
    _rule("cli_password", r"(?P<keep>(?<![\w-])--?(?:[\w-]+-)?(?:token|api-?key|secret|secret-key|access-key)(?:=|[ \t]+))" + _NOT_REDACTED
          + r"(?P<val>" + _ARG + ")", 0, _opaque_value),
    _rule("cli_password", r"(?P<keep>\b(?:login|user)\s+\S+\s+password\s+)" + _NOT_REDACTED + r"(?P<val>[^\s\"']{6,})", 0, _opaque_value),
    _rule("secret", r"(?P<keep>(?<![A-Za-z0-9$-])(?:pwd|pass)\s*=\s*)" + _NOT_REDACTED + r"(?P<val>[^\s;\"']{4,})", re.I, _dsn_password),
    _rule("secret", r"(?P<keep>" + _KEYWORD + r"\\?[\"']?\s*(?P<sep>[:=])\s*)(?P<val>\\?\"[^\"\\\n]*\s[^\"\\\n]*\\?\"|'[^'\n]*\s[^'\n]*')",
          re.I, _quoted_assignment),
    _rule("secret", r"(?P<keep>(?<![A-Za-z0-9$-])(?:pwd|pass)\\?[\"']?\s*:\s*\\?[\"'])" + _NOT_REDACTED + r"(?P<val>[^\s\"'\\]{6,})", re.I, _opaque_pass),
    _rule("secret", r"(?P<keep>[\"']passw(?:or)?d\\?[\"']\s*:\s*\\?[\"'])" + _NOT_REDACTED + r"(?P<val>[^\s\"'\\]{4,})(?=\\?[\"'])", re.I, _json_password),
    # FAL_KEY=…, RAILS_MASTER_KEY: …, AccountKey=…, "encryptionKey": "…"
    _rule("secret", r"(?P<keep>(?<![A-Za-z0-9_])(?P<name>[A-Z][A-Z0-9_]{0,60}_KEY|(?i:[a-z0-9_]{0,40}"
          r"(?:account|master|encryption|signing|shared|service|subscription|webhook|session|license|role)_?key))\\?[\"']?\s*[:=]\s*\\?[\"']?)"
          + _NOT_REDACTED + _ENV_REF_START + r"(?P<val>" + _VALUE + r"{16,})", 0, _named_key),
    # the same without "=": "auth token 7bded3f0…", "CLOUDFLARE_API_KEY b928f7f2…"
    _rule("secret", r"(?P<keep>(?<![A-Za-z0-9_])(?:[A-Z][A-Z0-9_]{0,60}_(?:KEY|TOKEN|SECRET)|(?i:(?:api|auth|access|secret|refresh)[ _-](?:key|token)))"
          r"\s+(?:is\s+|was\s+)?[\"'`]?)" + _NOT_REDACTED + r"(?P<val>[A-Za-z0-9_+/=-]{20,})", 0, _random_value),
    # prose: the password "Tr0ub4dor&3"
    _rule("secret", r"(?P<keep>\b(?:password|passphrase|passcode|passwd|secret|token|api key)\s+(?:is\s+|was\s+|of\s+)?)" + _NOT_REDACTED
          + r"(?P<val>\"[^\"\s]{4,}\"|'[^'\s]{4,}'|`[^`\s]{4,}`)", re.I, _quoted_secret),
    # A password shaped like an email address or a phone number: "password is hunter2@example.com". With `privacy` off,
    # no later rule would take it.
    _rule("secret", r"(?P<keep>\b(?:password|passphrase|passcode|passwd|pass|pwd|secret|token|api key)\s*(?:[:=]|\bis\b|\bwas\b)\s*)" + _NOT_REDACTED
          + r"(?P<val>[^\s\"',;<>]+@" + _DOMAIN + r"|\+?\(?\d{3}\)?[-. ]?\d{3}[-. ]\d{4}(?!\d))", re.I),
    # sqlplus scott/tiger@db.example.com
    _rule("cli_password", r"(?P<keep>" + _command("sqlplus|sqlcl|sqlldr|expdp|impdp|rman") + r"\s[\"']?[\w$#.-]+/)" + _NOT_REDACTED
          + r"(?P<val>[^\s/\"']+)(?=@)", re.I, _argument_secret),
    # admin:pass@db.example.com, with no scheme. Its tail looks like an email address, but it is a secret, so it must go
    # when `privacy` is off too. The password may hold "@" and "/", so it ends at the last "@" before a host. Not
    # "mailto:ana@example.com", a line number from grep, a URL, a port and a path, or "origin:git@github.com".
    _rule("url_password", r"(?P<keep>(?<![\w.%+@-])(?!(?:mailto|e-?mail|to|from|cc|bcc|by|reply-to|author|contact):)(?P<user>[\w.%+@-]+):)"
          r"(?!git@|//|\d{2,5}/)" + _NOT_REDACTED + r"(?P<val>[^\s:\[\]\"'<>]{3,})(?=@" + _DOMAIN + ")", re.I, _bare_password),
    _rule("email", r"(?<![\w.%+-])(?!git@)[\w.%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}(?![A-Za-z0-9-])(?!:[A-Za-z0-9_~./-])"),
    _rule(
        "secret",
        # `name` is taken whole or not at all, so a long word is not tried at every length.
        r"(?P<keep>(?<![A-Za-z0-9_.-])"
        r"(?=[A-Za-z0-9_.-]*(?P<kw>api[_-]?key|access[_-]?key|private[_-]?key|auth[_-]?key|secret|token|passw(?:or)?d|credential))"
        r"(?=(?P<name>[A-Za-z0-9_.-]+))(?P=name)\\?[\"']?\s*(?P<sep>[:=])\s*\\?[\"']?)"
        r"(?P<val>" + _NOT_REDACTED + _ENV_REF_START + r"(?![^\s\"',;&\\]*\()" + _VALUE + r"{3,})",
        re.I,
        _looks_secret,
    ),
    # After every secret rule: a phone rule that ran first would cut digits out of a token and hide the rest of it.
    _rule("phone", r"(?<!\d)(?P<num>(?P<one>\+?1" + _GAP + r"?)?(?P<open>\()?(?P<area>\d{3})(?P<a>\)?" + _GAP + r"?)\d{3}(?P<b>" + _GAP
          + r"?)\d{4})(?!\d)(?:\s?(?:x|ext\.?)\s?\d{1,6}(?!\w))?", re.I, _phone),
    # +442079460958. Eleven digits or more, and not a date: "+202612220930" is an added line in a diff.
    _rule("phone", r"(?<![\d+])\+(?!20\d\d(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01]))[2-9]\d{10,12}(?!\d)"),
    _rule("phone", r"(?<![\d+])\+[2-9]\d{0,2}(?:" + _GAP + r"?\(?\d{1,4}\)?){2,6}(?!\d)", 0, _foreign_phone),
    _rule("phone", r"(?P<keep>(?:phone|mobile|fax|whatsapp|(?<![A-Za-z])(?:tel|cell|sms)|(?<![A-Za-z_])call(?: (?:me|us|him|her|them))?(?: (?:at|on|back))?)"
          r"(?:[ _-]?(?:number|num|no))?\\?[\"']?\s*(?:(?:[:=#]|is\b)\s*)?\\?[\"']?)(?P<val>\+?(?:1" + _GAP + r"?)?\(?\d{3}\)?" + _GAP + r"?\d{3}" + _GAP + r"?\d{4})(?![^\W_])", re.I,
          lambda m: _us_number(m.group("val"))),
    _rule("home_win", r"(?:\b[A-Za-z]:|\\{2,4}[\w.$-]+)[\\/]{1,2}(?:Users|Documents and Settings)[\\/]{1,2}(?:[\w.@+-]+(?: [\w.@+-]+)?(?=[\\/])|[\w.@+-]+)[\\/]{0,2}"),
    # a Windows drive as WSL and MSYS spell it, then Linux and macOS homes, then the user in Claude Code's project slugs
    _rule("home", r"(?<![\w.~/-])(?:/mnt)?/[a-z]/Users/[\w.@+-]+(?=/|\b)"),
    _rule("home", r"(?<![\w.~-])(?:/var)?/(?:Users|home)/[\w.@+-]+(?=/|\b)"),
    _rule("home_slug", r"(?<=projects/)-(?:Users|home)-[A-Za-z0-9]+(?=-|/|\b)"),
]

KINDS = sorted({r.name for r in RULES if not r.name.startswith("home")} | {"name"})
_HOME_TOKEN = "~"
PERSONAL = ("email", "phone")   # what only `privacy(True)` hides, with the listed names. Never a secret or a home path
_PRIVACY = False   # the protocol's default (SPEC 4.3)
_NAMES = None   # the user's protected names, a names.Finder; None when there are none
_CONTRACT = frozenset(("schema", "source_harness", "level", "head_sha", "captured_at", "resets_at"))   # fixed values, never a person's name


def privacy(on: bool) -> None:
    """Set whether every Scrubber in this process redacts personal details. Secrets and home paths always go."""
    global _PRIVACY
    _PRIVACY = on


def privacy_on() -> bool:
    return _PRIVACY


def protect(names: Iterable[str]) -> None:
    """Make every Scrubber in this process redact `names` too. An empty list clears them."""
    global _NAMES
    names = list(names)
    if names:
        from hcp.names import Finder   # not at the top: most runs have no names, and status starts cold in 35 ms
        _NAMES = Finder(names)
    else:
        _NAMES = None


def whole(text: str, at: int, after: bool = False) -> int:
    """`at`, moved out of the phone number or protected name it would cut in two: back to its start, or on to its
    end when `after`.

    Half a name ("Dana Whit…") matches no rule.
    """
    base = max(0, at - 200)
    near = text[base:at + 200]
    spans = _NAMES.spans(near) if _NAMES else []
    for rule in RULES:
        if rule.name == "phone":
            spans += [m.span() for m in rule.pattern.finditer(near) if rule.accept is None or rule.accept(m)]
    cut = [(base + start, base + end) for start, end in spans if base + start < at < base + end]
    return max([at] + [end for _, end in cut]) if after else min([at] + [start for start, _ in cut])


def _redaction(rule: Rule, m: "re.Match[str]") -> str:
    if rule.name == "home":
        return _HOME_TOKEN
    if rule.name == "home_win":
        return _HOME_TOKEN + "/" if m.group(0).endswith(("\\", "/")) else _HOME_TOKEN
    if rule.name == "home_slug":
        return "-" + _HOME_TOKEN
    return "[REDACTED:%s]" % rule.name


def _kept(m: "re.Match[str]") -> int:
    """How much of the start of a match stays: the label before a secret."""
    groups = m.groupdict()
    return len(groups.get("keep") or groups.get("keep2") or "")


def _splice(text: str, edits: list) -> str:
    """`text` with each (start, end, new) put in place. An edit that runs into the one before it keeps only its own text."""
    parts, at = [], 0
    for start, end, new in edits:
        parts += [text[at:max(at, start)], new]
        at = max(at, end)
    return "".join(parts + [text[at:]]) if edits else text


_MAX_PASSES = 6


class Scrubber:
    """`Scrubber(home)(text)` returns scrubbed text; `.count` totals redactions across calls."""

    def __init__(self, home: Optional[str] = None):
        self.count = 0
        self._rules = [r for r in RULES if _PRIVACY or r.name not in PERSONAL]
        home = (home or "").rstrip("/\\")
        if len(home) > 1 and home != "~":
            # git reports real paths, so a symlinked $HOME must match in both spellings, longest first
            spellings = sorted({home, os.path.realpath(home).rstrip("/\\")}, key=len, reverse=True)
            for spelling in reversed(spellings):
                exact = re.compile(r"(?<![A-Za-z0-9_.~-])" + re.escape(spelling) + r"(?![A-Za-z0-9_-])")
                self._rules.insert(0, Rule("home", exact))

    def __call__(self, text: str, names: bool = True) -> str:
        if not text:
            return text
        text = visible(text)   # a zero-width character inside a key would hide it from every rule
        finder = _NAMES if names else None
        for _ in range(_MAX_PASSES):   # one redaction can uncover another, and the result must scrub to itself
            before = self.count
            for rule in self._rules:
                text = self._replace(rule, text, finder)
            if finder:
                spans = finder.spans(text)
                self.count += len(spans)
                text = _splice(text, [(start, end, "[REDACTED:name]") for start, end in spans])
            if self.count == before:
                break
        return text

    def _replace(self, rule: Rule, text: str, finder) -> str:
        edits, spans, i = [], None, 0
        for m in rule.pattern.finditer(text):
            if rule.accept is not None and not rule.accept(m):
                continue
            self.count += 1
            start, end = m.start() + _kept(m), m.end()
            if finder:   # a rule that takes part of a name takes all of it, or the rest would stay
                if spans is None:
                    spans = finder.spans(text)
                while i < len(spans) and spans[i][1] <= start:   # both run left to right
                    i += 1
                if i < len(spans) and spans[i][0] < start:
                    start = spans[i][0]
                j = i
                while j < len(spans) and spans[j][1] <= end:
                    j += 1
                if j < len(spans) and spans[j][0] < end:
                    end = spans[j][1]
            edits.append((start, end, _redaction(rule, m)))
        return _splice(text, edits)

    def walk(self, obj: Any) -> Any:
        """A scrubbed deep copy of a JSON value. Dict keys are left alone."""
        if isinstance(obj, str):
            return self(obj)
        if isinstance(obj, dict):
            return {k: self(v, names=False) if k in _CONTRACT and isinstance(v, str) else self.walk(v) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [self.walk(v) for v in obj]
        return obj
