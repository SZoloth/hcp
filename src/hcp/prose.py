"""Zero-token extraction of dead ends and open suspicions from what the agent wrote.

A dead end that never ran as a failing command ("tried X, reverted because Y") and a cause the agent
suspects but has not confirmed ("I suspect a race in the session cache") exist only in assistant prose.
`notes` finds them with fixed patterns, so the same text always gives the same notes.

The patterns favor precision over recall. A sentence counts only when the agent states, in its own
voice and in the past or present tense, that something failed or that it suspects a cause. Questions,
conditionals ("if the build fails, revert"), modal guesses ("this might fail"), quoted text, inline
code, fenced code and code comments never count, because a resuming agent told to avoid a dead end
that never happened loses a working path.
"""
from __future__ import annotations

import re
from typing import List, Tuple

from hcp.model import fold

DEAD_END = "dead_end"
SUSPECT = "suspect"
CHECK = "check"     # an open question the agent said it would check next
MAX_NOTE = 220
MAX_TEXT = 8000      # characters of one text read; the work per text stays bounded on hostile input
MAX_SENTENCE = 600   # characters of one sentence the patterns see
SHORT = 40    # a note shorter than this ("That didn't work.") borrows the sentence before it

# Spans that are someone else's words or code, removed before matching.
_FENCE = re.compile(r"```.*?(?:```|\Z)", re.S)
_CODE = re.compile(r"`[^`]*`")
_QUOTED = re.compile(r"\"[^\"]{0,400}\"|“[^”]{0,400}”|(?<![A-Za-z])'[^']{0,400}'(?![A-Za-z])")
# A code comment or a quoted line runs to the end of its sentence.
_COMMENT = re.compile(r"(?:^|\s)(?:#|//|--|>)\s.*?(?=[.!?](?:\s|$)|$)")
_SENTENCE = re.compile(r"(?<=[.!?;])\s+|\s+(?:-|\*|•|\d+\.)\s+(?=[A-Z])|\n+")

_HYPOTHETICAL = re.compile(
    r"^\s*(?:if|when|whenever|unless|in case|suppose|assuming|should|what happens|what if|whether|once|before)\b"
    r"|\b(?:would|could|might|may|will|won'?t|can|cannot|can'?t)\s+(?:\w+\s+){0,2}"
    r"(?:fail|break|revert|roll back|not work|be a dead end)\b"
    r"|\bin case\b|\botherwise\b|\bmake sure\b|\bdon'?t\b|\bdo not\b|\bnever\b|\bavoid\b",
    re.I)
_REPORTED = re.compile(r"\b(?:says|said|states|reads|docs?|documentation|readme|comment|changelog|the guide)\b", re.I)

_FAILED = (r"(?:fail(?:ed|s)?\b|didn'?t (?:work|help|fix\b)|did not (?:work|help|fix\b)|doesn'?t work|does not work|"
           r"broke\b|made (?:it|things) worse|no luck|had no effect|still (?:fails|failing|broken)|"
           r"(?:was|is) a dead end|went nowhere)")
_UNDO = r"(?:reverted|rolled (?:it |that |this )?back|backed (?:it |that |this )?out|undid|abandoned|gave up on)"
_DEAD_PATTERNS = [
    # "I tried X, reverted because Y" / "we tried X but it failed"
    re.compile(r"\b(?:i|we)(?:'ve| have)?\s+(?:already\s+|also\s+|first\s+)?(?:tried|attempted)\b.*\b(?:" + _UNDO + "|" + _FAILED + r")", re.I),
    # "that approach failed due to Z" / "the first fix didn't work"
    re.compile(r"\b(?:that|this|the|my|our|previous|first|second|earlier|last|original)\s+(?:[\w-]+\s+){0,2}"
               r"(?:approach|attempt|fix|change|idea|workaround|patch|strategy|migration|refactor|plan|option|solution|hack)s?\s+"
               r"(?:also\s+|just\s+|still\s+)?" + _FAILED, re.I),
    # "Reverted the cache change because it deadlocked" / "we rolled back the migration since ..."
    re.compile(r"(?:^|\b(?:i|we)(?:'ve| have)?\s+)" + _UNDO + r"\b.*\b(?:because|since|due to|after|when)\b", re.I),
    # "Tried X but it failed" / "That didn't work." (a short one borrows the sentence before it)
    re.compile(r"^(?:tried|attempted)\b.*\b(?:" + _UNDO + "|" + _FAILED + r")", re.I),
    re.compile(r"^(?:that|this|it)\s+(?:also\s+|still\s+|just\s+)?" + _FAILED, re.I),
    re.compile(r"\bdead[- ]end\b", re.I),
]
_SUSPECT_PATTERNS = [
    re.compile(r"\b(?:i|we)\s+(?:strongly\s+|now\s+|still\s+)?suspect\b", re.I),
    re.compile(r"\b(?:my|our|the|current|working|leading|main)\s+(?:hypothesis|suspicion|theory|hunch|guess)\s+(?:is|was)\b", re.I),
    re.compile(r"\b(?:i|we)\s+(?:think|believe)\s+(?:the\s+)?(?:root\s+cause|cause|culprit|bug|issue|failure|problem|crash|flake|this|it)"
               r"\s+(?:is|'s|was|comes from|lies in)\s+(?:probably\s+|likely\s+)?(?:caused by|due to|in|from|a|an|the)\b", re.I),
    re.compile(r"\b(?:looks|seems|smells)\s+like\s+(?:a|an)\s+(?:[\w-]+\s+)?(?:race|deadlock|leak|regression|off-by-one|"
               r"stale cache|timing issue|ordering issue|encoding issue|permissions issue)\b", re.I),
]
_CHECK_PATTERNS = [
    re.compile(r"\b(?:next,?\s+)?(?:i['’]ll|i will|we['’]ll|we will|i need to|we need to|i still need to|next(?: step)?(?: is)? to)\s+"
               r"(?:\w+\s+){0,2}(?:check|verify|confirm|test|find out|figure out|see)\s+(?:whether|if)\b", re.I),
]
_RESOLVED = re.compile(r"\b(?:confirmed|fixed|resolved|ruled out|not the cause|wasn'?t the cause|was not the cause|"
                       r"turned out|root cause was|the cause was|now passes|all green|tests pass)\b", re.I)
_WORD = re.compile(r"[a-z][a-z0-9_]{3,}")
_STOP = frozenset("that this with from have been were what when then than into because since after about there "
                  "their they them which while also just still some more only does didn work fails failed tried "
                  "approach suspect think believe cause root issue problem probably likely".split())


def _clean(text: str) -> str:
    text = _FENCE.sub(" ", text)
    text = _CODE.sub(" ", text)
    text = _QUOTED.sub(" ", text)
    return _COMMENT.sub(" ", text)


def _kind(sentence: str) -> str:
    if sentence.rstrip().endswith("?") or _HYPOTHETICAL.search(sentence) or _REPORTED.search(sentence):
        return ""
    if any(p.search(sentence) for p in _DEAD_PATTERNS):
        return DEAD_END
    if any(p.search(sentence) for p in _SUSPECT_PATTERNS):
        return SUSPECT
    if any(p.search(sentence) for p in _CHECK_PATTERNS):
        return CHECK
    return ""


_HSPACE = re.compile(r"[^\S\n]+")
_VSPACE = re.compile(r"\s*\n\s*")


def sentences(text: str) -> List[Tuple[str, str]]:
    """(kind, sentence) for every sentence of `text` in order; kind is "" for a sentence that is no note.
    A later plain sentence can still resolve an earlier suspicion ("Confirmed: the cache race was it.")."""
    out: List[Tuple[str, str]] = []
    prev = ""
    # One space or one newline per whitespace run, so splitting stays linear in the length of the text.
    flat = _VSPACE.sub("\n", _HSPACE.sub(" ", _clean((text or "")[:MAX_TEXT])))
    for raw in _SENTENCE.split(flat):
        sentence = fold(raw)
        if not sentence:
            continue
        kind = _kind(sentence[:MAX_SENTENCE])
        if kind and len(sentence) < SHORT and prev and not _kind(prev[:MAX_SENTENCE]):
            sentence = prev + " " + sentence
        out.append((kind, fold(sentence, MAX_NOTE)))
        prev = sentence
    return out


def notes(text: str) -> List[Tuple[str, str]]:
    """(kind, sentence) for each dead end, suspicion or pending check stated in `text`, in order."""
    return [(k, s) for k, s in sentences(text) if k]


def keywords(text: str) -> frozenset:
    """Content words of `text`, for matching a later resolution to an earlier note."""
    return frozenset(w for w in _WORD.findall(text.lower()) if w not in _STOP)


def resolves(later: str, note: str) -> bool:
    """`later` (a newer sentence) says the cause in `note` was confirmed, fixed or ruled out."""
    if not _RESOLVED.search(later):
        return False
    shared = keywords(later) & keywords(note)
    return len(shared) >= 2
