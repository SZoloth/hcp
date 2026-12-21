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
MAX_NOTE = 400
MAX_TEXT = 8000      # characters of one text read; the work per text stays bounded on hostile input
MAX_SENTENCE = 600   # characters of one sentence the patterns see
SHORT = 40    # a note shorter than this ("That didn't work.") borrows the sentence before it

# Spans that are someone else's words or code, hidden from the patterns.
_FENCE = re.compile(r"```.*?(?:```|\Z)", re.S)
_CODE = re.compile(r"`[^`]*`")
_QUOTED = re.compile(r"(?<!\w)\"[^\"\n]{0,400}\"|“[^”]{0,400}”|(?<![A-Za-z])'[^']{0,400}'(?![A-Za-z])")
# A code comment or a quoted line runs to the end of its sentence.
_COMMENT = re.compile(r"(?:^|\s)(?:#|//|--|>)\s.*?(?=[.!?](?:\s|$)|$)")
_SENTENCE = re.compile(r"(?<=[.!?;])\s+|\s+(?:-|\*|•|\d+\.)\s+(?=[A-Z])|\n+")

_HYPOTHETICAL = re.compile(
    r"^\s*(?:if|when|whenever|unless|in case|suppose|assuming|should|what happens|what if|whether|once|before)\b"
    r"|\b(?:would|could|might|may|will|won'?t|can|cannot|can'?t)\s+(?:\w+\s+){0,2}"
    r"(?:fail|break|revert|roll back|not work|be a dead end)\b"
    r"|\bin case\b|\botherwise\b|\bmake sure\b"
    r"|(?:^|[,;:]\s*|\b(?:and|so|should|must|please|to|you)\s+)(?:don'?t|do not|never|avoid)\b",
    re.I)
_REPORTED = re.compile(r"\b(?:says|said|states|reads|docs?|documentation|readme|comment|changelog|the guide)\b", re.I)

FAILED = (r"(?:fail(?:ed|s)?\b|didn'?t (?:work|help|fix\b)|did not (?:work|help|fix\b)|doesn'?t work|does not work|"
           r"broke\b|made (?:it|things) worse|no luck|had no effect|still (?:fails|failing|broken)|"
           r"(?:was|is) a dead end|went nowhere)")
UNDO = r"(?:reverted|rolled (?:it |that |this )?back|backed (?:it |that |this )?out|undid|abandoned|gave up on)"
_DEAD_PATTERNS = [
    # "I tried X, reverted because Y" / "we tried X but it failed"
    re.compile(r"\b(?:i|we)(?:'ve| have)?\s+(?:already\s+|also\s+|first\s+)?(?:tried|attempted)\b.*\b(?:" + UNDO + "|" + FAILED + r")", re.I),
    # "that approach failed due to Z" / "the first fix didn't work"
    re.compile(r"\b(?:that|this|the|my|our|previous|first|second|earlier|last|original)\s+(?:[\w-]+\s+){0,2}"
               r"(?:approach|attempt|fix|change|idea|workaround|patch|strategy|migration|refactor|plan|option|solution|hack)s?\s+"
               r"(?:also\s+|just\s+|still\s+)?" + FAILED, re.I),
    # "Reverted the cache change because it deadlocked" / "we rolled back the migration since ..."
    re.compile(r"(?:^|\b(?:i|we)(?:'ve| have)?\s+)" + UNDO + r"\b.*\b(?:because|since|due to|after|when)\b", re.I),
    # "Tried X but it failed" / "That didn't work." (a short one borrows the sentence before it)
    re.compile(r"^(?:tried|attempted)\b.*\b(?:" + UNDO + "|" + FAILED + r")", re.I),
    re.compile(r"^(?:that|this|it)\s+(?:also\s+|still\s+|just\s+)?" + FAILED, re.I),
    re.compile(r"\bdead[- ]end\b", re.I),
    # A verdict on something tried: it changed nothing, made things worse, or cannot be used
    re.compile(r"\bmade no (?:\w+ )?difference\b|\bmade (?:it|things|that|this) (?:\w+ )?worse\b|\bhad no (?:\w+ )?effect\b"
               r"|\b(?:did not|didn'?t) (?:help|change anything|make (?:a|any) (?:\w+ )?difference)\b"
               r"|(?<!/)\bno-go\b|\boff the table\b|\b(?:not|isn'?t|wasn'?t) (?:viable|workable|feasible|an option)\b"
               r"|\bwas the wrong (?:choice|approach|call|move|fix)\b|\bwhat (?:did not|didn'?t) work\b", re.I),
    re.compile(r"\b(?:that|this|the)\s+(?:approach|idea|route|option|change|path|plan)\s+is\s+(?:out|gone|dead|off)\b", re.I),
]
# The agent took its own change back. The sentence before usually says what the change was.
_TOOK_BACK = re.compile(
    r"\b(?:i|we)(?:['’]ve| have)?\s+(?:since\s+|then\s+)?(?:(?:undone|undid|scrapped|ditched|abandoned)\b"
    r"|(?:backed|took|taken|pulled)\s+(?:\w+\s+){1,3}?(?:back\s+)?out\b|(?:removed|dropped)\s+(?:it|that|them)\s+again\b"
    r"|(?:restored|went back to|put back)\s+the\s+(?:old|original|previous)\b)"
    r"|\bso\s+(?:i|we)(?:['’]ve| have)?\s+(?:reverted|rolled)\b", re.I)
_TRIED = re.compile(r"\b(?:tried|attempted)\b", re.I)
_POINTS_BACK = re.compile(r"^(?:that|this|it|not|neither|no|which|so|but|and|same)\b|^the \w+ (?:may|might|could)\b", re.I)
_WHY = re.compile(r"\b(?:because|since|due to)\b", re.I)
_SUSPECT_PATTERNS = [
    re.compile(r"\b(?:i|we)\s+(?:strongly\s+|now\s+|still\s+)?suspect\b", re.I),
    re.compile(r"\b(?:my|our|the|current|working|leading|main)\s+(?:hypothesis|suspicion|theory|hunch|guess)\s+(?:is|was)\b", re.I),
    re.compile(r"\b(?:i|we)\s+(?:think|believe)\s+(?:the\s+)?(?:root\s+cause|cause|culprit|bug|issue|failure|problem|crash|flake|this|it)"
               r"\s+(?:is|'s|was|comes from|lies in)\s+(?:probably\s+|likely\s+)?(?:caused by|due to|in|from|a|an|the)\b", re.I),
    re.compile(r"\b(?:looks|seems|smells)\s+like\s+(?:a|an)\s+(?:[\w-]+\s+)?(?:race|deadlock|leak|regression|off-by-one|"
               r"stale cache|timing issue|ordering issue|encoding issue|permissions issue)\b", re.I),
]
# A hedged statement about how things are. A hedge about a plan or a taste ("might be worth", "I think we should")
# is no suspicion, and neither is one that says things now work.
_HEDGED = re.compile(
    r"\b(?:best|working) guess\b|\b(?:likely|probable|possible) (?:culprit|cause|reason|explanation)\b"
    r"|\b(?:is|are|was|were|that['’]s|it['’]s)\s+(?:most\s+|very\s+)?(?:likely|probably|presumably)\b"
    r"|\b(?:probably|likely|presumably) (?:because|due to|caused by|why)\b"
    r"|\b(?:looks|seems|appears) (?:like|as if|as though)\b"
    r"|\bi (?:think|believe)\b|\bi['’]?a?m (?:fairly|pretty|almost|reasonably|not entirely) (?:sure|certain|confident)\b"
    r"|^(?:it|this|that|the [\w -]{1,40}?) (?:might|may|could) (?:well |also |just |only |still )?(?:be|have|exist)\b", re.I)
_NOT_A_CAUSE = re.compile(
    r"\b(?:worth|nicer?|better|useful|good|great|fine|simpler|easier|cleaner|enough|ready|done|pass(?:es|ing)?|works|working|"
    r"fixed|resolved|should|would|we (?:can|could)|option|prefer|let me know)\b", re.I)
_CHECK_PATTERNS = [
    re.compile(r"\b(?:next,?\s+)?(?:i['’]ll|i will|we['’]ll|we will|i need to|we need to|i still need to|next(?: step)?(?: is)? to)\s+"
               r"(?:\w+\s+){0,2}(?:check|verify|confirm|test|find out|figure out|see)\s+(?:whether|if)\b", re.I),
]
_RESOLVED = re.compile(r"\b(?:confirmed|fixed|resolved|ruled out|not the cause|wasn'?t the cause|was not the cause|"
                       r"turn(?:s|ed) out|that was it|verified|disproved|root cause was|the cause was|now passes|all green|tests pass)\b", re.I)
_NOT_RESOLVED = re.compile(r"\b(?:if|once|until|partly|partially)\b|(?:\bnot|n['’]t)\s+(?:been\s+|yet\s+|fully\s+)*(?:confirmed|proven|fixed|"
                           r"resolved|verified)\b", re.I)
_WORD = re.compile(r"[a-z][a-z0-9_]{3,}")
_STOP = frozenset("that this with from have been were what when then than into because since after about there "
                  "their they them which while also just still some more only does didn work fails failed tried "
                  "approach suspect think believe cause root issue problem probably likely".split())


_HIDDEN = "\u00aa"   # one word character per hidden one, so a match in the masked text has the same offsets in the original


def _hide(m: "re.Match") -> str:
    return _HIDDEN * len(m.group())


def _mask(text: str) -> str:
    """`text` with inline code, quotes and code comments hidden, character for character."""
    text = _QUOTED.sub(_hide, _CODE.sub(_hide, text))
    return _COMMENT.sub(lambda m: " " + _HIDDEN * (len(m.group()) - 1), text)


def _kind(sentence: str) -> str:
    if sentence.rstrip().endswith("?") or _REPORTED.search(sentence):
        return ""
    if not _HYPOTHETICAL.search(sentence) and (_TOOK_BACK.search(sentence) or any(p.search(sentence) for p in _DEAD_PATTERNS)):
        return DEAD_END
    # "I suspect ..." and "I'll check whether ..." are the agent's own statement, so only what comes before
    # them can make them hypothetical. What follows describes the bug ("so the job never runs").
    for kind, patterns in ((SUSPECT, _SUSPECT_PATTERNS), (CHECK, _CHECK_PATTERNS)):
        for p in patterns:
            m = p.search(sentence)
            if m and not _HYPOTHETICAL.search(sentence[:m.end()]):
                return kind
    m = _HEDGED.search(sentence)
    if m and not _HYPOTHETICAL.search(sentence[:m.end()]) and not _NOT_A_CAUSE.search(sentence[m.start():m.end() + 40]):
        return SUSPECT
    return ""


_HSPACE = re.compile(r"[^\S\n]+")
_VSPACE = re.compile(r"\s*\n\s*")
_BOLD = re.compile(r"(`[^`\n]*`)|\*\*")
_LIST_ITEM = re.compile(r"(?:[-*•+]|\d{1,2}[.)])\s+")


def lines(text: str) -> List[Tuple[bool, str]]:
    """(is a list item, line) for each line of `text` outside fenced code, without list markers and bold marks.
    A heading keeps its "#", which reads as a comment."""
    # One space or one newline per whitespace run, so splitting stays linear in the length of the text.
    flat = _VSPACE.sub("\n", _HSPACE.sub(" ", _FENCE.sub("\n", (text or "")[:MAX_TEXT]))).strip()
    out = []
    for line in _BOLD.sub(lambda m: m.group(1) or "", flat).split("\n"):
        m = _LIST_ITEM.match(line)
        line = fold(line[m.end():] if m else line)
        if line:
            out.append((m is not None, line))
    return out


def sentences(text: str) -> List[Tuple[str, str]]:
    """(kind, sentence) for every sentence of `text` in order; kind is "" for a sentence that is no note.
    A later plain sentence can still resolve an earlier suspicion ("Confirmed: the cache race was it.").
    The patterns see inline code and quotes masked; the sentence returned has them, because the name of
    what failed is often in backticks. A dead end that points back ("Not viable; I restored the old
    value.") is returned with the sentences of its paragraph that say what was tried."""
    out: List[Tuple[str, str]] = []
    for _, line in lines(text):
        masked = _mask(line)
        first = len(out)   # where this paragraph starts
        start = 0
        for end, following in [m.span() for m in _SENTENCE.finditer(masked)] + [(len(line), len(line))]:
            sentence, seen, start = fold(line[start:end]), masked[start:end].strip()[:MAX_SENTENCE], following
            if not sentence:
                continue
            kind = _kind(seen)
            took_back = kind == DEAD_END and _TOOK_BACK.search(seen) is not None
            if took_back and len(out) > first and out[-1][0] == DEAD_END and _TOOK_BACK.match(seen) and not _WHY.search(seen):
                continue   # "I've undone that." after a stated dead end adds nothing the label does not say
            clause = len(out) > first and out[-1][1].endswith(";")
            points_back = bool(kind) and not _TRIED.search(seen) and (took_back or clause or _POINTS_BACK.search(seen) is not None)
            if points_back or kind and len(sentence) < SHORT:
                while len(out) > first and len(out[-1][1]) + len(sentence) < MAX_NOTE:
                    before, said = out[-1]
                    if before not in ("", kind):
                        break
                    out.pop()
                    sentence = said + " " + sentence
                    if before or not took_back and kind != DEAD_END or not points_back or _TRIED.search(said):
                        break
            out.append((kind, fold(sentence, MAX_NOTE)))
    return out


def notes(text: str) -> List[Tuple[str, str]]:
    """(kind, sentence) for each dead end, suspicion or pending check stated in `text`, in order."""
    return [(k, s) for k, s in sentences(text) if k]


def keywords(text: str) -> frozenset:
    """Content words of `text`, for matching a later resolution to an earlier note."""
    return frozenset(w for w in _WORD.findall(text.lower()) if w not in _STOP)


def resolves(later: str, note: str) -> bool:
    """`later` (a newer sentence) says the cause in `note` was confirmed, fixed or ruled out."""
    if not _RESOLVED.search(later) or _NOT_RESOLVED.search(later):
        return False
    shared = keywords(later) & keywords(note)
    return len(shared) >= 2
