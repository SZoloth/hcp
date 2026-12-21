"""Deterministic, conservative token estimator (standard library only).

No tokenizer ships with the stdlib, so `count` estimates, and it must never fall below the densest
mainstream tokenizer: the protocol's 500-token ceiling has to hold for Claude, whose tokenizer is
1.55x denser than o200k on average (mean of the 94 samples in
tests/data/token_calibration.json).

`count(text)` is `ceil(base(text) * 1.65)`. `base` splits the text with one regex into letter runs,
digit groups of up to 3, whitespace runs, ASCII punctuation runs and single non-ASCII characters.
Each piece costs:

  letter run        1 + (n - 1) // k tokens, where k is 6 after a single space (BPE fuses " word")
                    or a single "_", 3 after any other single punctuation mark ("/name", ".py",
                    ":word"), and 4 otherwise. A run that mixes cases or is all capitals splits
                    into more pieces: 1 + (n - 1) // 3.
  digit group       1 (so "2024" is "202" + "4" = 2)
  whitespace        a single space costs 0 before a letter run or punctuation and 1 otherwise;
                    a longer run of spaces costs 1; a run holding a newline costs 1, plus 1 for
                    indentation after it that is not a single fused space
  punctuation run   a run of JSON structure characters (" { } [ ] : ,) costs ceil(n / 4), as
                    '":"' and '","' are one token; any other run costs ceil(n / 2). A run of one
                    character directly before a letter run costs 0 (it fuses with the word).
  non-ASCII char    1 for a character of 2 UTF-8 bytes, 2 for longer ones (CJK, emoji)

Calibration: `tests/data/token_calibration.json` pins 94 samples (spec prose and tables, Python,
envelopes and envelope fields, shell, errors, paths, ids, unicode) with real counts. The Claude
counts (`claude_opus_5_5`) come from Anthropic's count_tokens API with the 1-token baseline message
overhead subtracted; o200k_base and cl100k_base come from tiktoken. Against the highest of the three
real counts the estimate's lowest ratio is 1.026 and its mean 1.30; against Claude alone, envelope
samples average 1.16 (range 1.03 to 1.36). `base` alone under-counted Claude on 91 of 94 samples,
worst ratio 0.62, which is why the 1.65 factor exists.
`tests/test_token_calibration.py` enforces both bounds.
"""
from __future__ import annotations

import json
import re
from typing import Any

_PIECE = re.compile(
    r"(?P<w>[A-Za-z]+)|(?P<d>[0-9]{1,3})|(?P<s>[\t\n\v\f\r ]+)"
    r"|(?P<p>[\x21-\x2f\x3a-\x40\x5b-\x60\x7b-\x7e]+)|(?P<u>[^\x00-\x7f]|[\x00-\x08\x0e-\x1f\x7f])"
)
_STRUCTURE = frozenset('"{}[]:,')
SCALE_PERCENT = 165
_WORD_AFTER_SPACE, _WORD_AFTER_UNDERSCORE, _WORD_AFTER_PUNCT, _WORD = 6, 6, 3, 4


def _ceil_div(n: int, k: int) -> int:
    return -(-n // k)


def _word(run: str, prev_kind: str, prev: str) -> int:
    if len(run) > 1 and not (run.islower() or (run[0].isupper() and run[1:].islower())):
        return 1 + (len(run) - 1) // 3
    if prev_kind == "s" and prev == " ":
        k = _WORD_AFTER_SPACE
    elif prev == "_":
        k = _WORD_AFTER_UNDERSCORE
    elif prev_kind == "p" and len(prev) == 1:
        k = _WORD_AFTER_PUNCT
    else:
        k = _WORD
    return 1 + (len(run) - 1) // k


def _indent(spaces: str, next_kind: str) -> int:
    if not spaces:
        return 0
    if len(spaces) == 1:
        return 0 if next_kind in ("w", "p") else 1
    return 1


def _space(run: str, next_kind: str) -> int:
    _, newline, tail = run.rpartition("\n")
    if not newline:
        return _indent(run, next_kind)
    return 1 + _indent(tail, next_kind)


def _punct(run: str, next_kind: str) -> int:
    if len(run) == 1 and next_kind == "w":
        return 0
    return _ceil_div(len(run), 4 if _STRUCTURE.issuperset(run) else 2)


def _base(text: str) -> int:
    pieces = [(m.lastgroup, m.group()) for m in _PIECE.finditer(text)]
    total = 0
    for i, (kind, piece) in enumerate(pieces):
        prev_kind, prev = pieces[i - 1] if i else ("", "")
        next_kind = pieces[i + 1][0] if i + 1 < len(pieces) else ""
        if kind == "w":
            total += _word(piece, prev_kind, prev)
        elif kind == "d":
            total += 1
        elif kind == "s":
            total += _space(piece, next_kind)
        elif kind == "p":
            total += _punct(piece, next_kind)
        else:
            total += 1 if len(piece.encode("utf-8")) <= 2 else 2
    return total


def count(text: str) -> int:
    return -(-_base(text) * SCALE_PERCENT // 100)


def count_json(obj: Any) -> int:
    return count(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))
