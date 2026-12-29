"""Protected names: words the user never wants in hcp's output, loaded from a file at run time.

A names file is text, one name per line with `#` comment lines, or JSON: `{"terms": ["..."]}`.
"""
from __future__ import annotations

import json
import re
import unicodedata
from typing import Dict, Iterable, List, Pattern, Tuple

from hcp.model import visible
from hcp.scrub import KINDS, word_start

MAX_BYTES = 1 << 20
MAX_NAMES = 10000

_MARKER = re.compile(r"\[REDACTED(?::(?:%s)\]|\]|(?::[a-z_]*)?(?=…|$))" % "|".join(KINDS))
_JOIN = r"[\s._-]*"              # "Dana Whitfield" is also dana.whitfield, dana_whitfield and DanaWhitfield
# A name stands at the edges of a word. "_" counts as an edge, so a name inside a snake_case file name is
# found. A name that itself starts or ends with punctuation ("$ecret") needs no edge there,
# nor does one in a script that puts no space between words. The "n" of a literal "\\n" is not part of a word, nor is any other escape.
_UNSPACED = "\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af\U00020000-\U0003ffff"
_STARTS = re.compile(word_start(r"^\W_") + r"\S|[^\w\s]|[%s]" % _UNSPACED)
_END = r"(?![^\W_])"
_END_OR_DIGIT = r"(?![^\W\d_])"   # dana_whitfield2.py. Not for a short name, which could be part of a hex id
_LONG = 5
# Editors and models type curly apostrophes and Unicode hyphens. One character for one, so positions in the text hold.
_PLAIN = str.maketrans(dict.fromkeys("\u2018\u2019\u02bc", "'") | dict.fromkeys("\u2010\u2011\u2012\u2013\u2014\u2015", "-"))

Span = Tuple[int, int]


class NamesError(ValueError):
    """The names file cannot be used. The message says why, and never quotes a name."""


def load(path: str) -> List[str]:
    """The names in the file at `path`. Raises OSError when it cannot be read and NamesError when it makes no sense."""
    with open(path, "rb") as f:
        data = f.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise NamesError("is over %d bytes" % MAX_BYTES)
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise NamesError("is not UTF-8 text") from None
    names = _from_json(text) if path.lower().endswith(".json") or text.lstrip().startswith(("{", "[")) else [
        line for line in text.splitlines() if not line.startswith("#")]
    names = [n for n in (visible(n).strip() for n in names) if n]
    if len(names) > MAX_NAMES:
        raise NamesError("lists more than %d names" % MAX_NAMES)
    if not names:
        raise NamesError("holds no names")
    return names


_KEYS = ("terms", "text_terms", "repo_segments")   # the last lists folders for another tool, not names


def _from_json(text: str) -> List[str]:
    try:
        doc = json.loads(text)
    except (ValueError, RecursionError):
        raise NamesError("is not valid JSON") from None
    if not isinstance(doc, dict):
        raise NamesError('must be a JSON object like {"terms": ["..."]}')
    if any(v and not k.startswith("_") and k not in _KEYS for k, v in doc.items()):
        raise NamesError("has a key hcp does not read, so what it lists would not be protected; put every name under terms")
    out: List[str] = []
    for key in ("terms", "text_terms"):
        values = doc.get(key, [])
        if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
            raise NamesError("must hold a list of strings under %s" % key)
        out += values
    return out


class Finder:
    """Finds every protected name in a text, ignoring case and whatever joins the words of a name."""

    def __init__(self, names: Iterable[str]):
        groups: Dict[str, dict] = {}
        for name in names:
            for form in ("NFC", "NFD"):   # an accent can be one character or two
                spelled = unicodedata.normalize(form, name).translate(_PLAIN)
                words = [w for w in re.split(r"[\s._-]+", spelled) if w] or [spelled]
                last, size = words[-1][-1], sum(map(len, words))
                end = "" if not last.isalnum() or re.match("[%s]" % _UNSPACED, last) else \
                    _END_OR_DIGIT if size >= _LONG and not last.isdigit() else _END
                groups.setdefault(words[0][0].casefold()[0], {})[_JOIN.join(map(re.escape, words)) + end] = size
        # Grouped by first letter, so a long list costs a lookup at each word instead of a try per name.
        # Longest first: "Ana" listed beside "Ana Quillby" must not leave "Quillby" behind.
        self._by_first: Dict[str, Pattern[str]] = {
            first: re.compile("|".join(sorted(alts, key=lambda a: (-alts[a], a))), re.I)
            for first, alts in groups.items()}

    def spans(self, text: str) -> List[Span]:
        """Where names stand, overlapping ones merged. Text inside a redaction marker is never a name."""
        text = text.translate(_PLAIN)
        markers = [m.span() for m in _MARKER.finditer(text)]
        at = 0
        out: List[Span] = []
        for start in _STARTS.finditer(text):
            pattern = self._by_first.get(start.group(0).casefold()[0])
            m = pattern.match(text, start.start()) if pattern else None
            if m is None:
                continue
            while at < len(markers) and markers[at][1] <= m.start():
                at += 1
            if at < len(markers) and markers[at][0] < m.end():
                continue
            if out and m.start() < out[-1][1]:
                out[-1] = (out[-1][0], max(out[-1][1], m.end()))
            else:
                out.append(m.span())
        return out
