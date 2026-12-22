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

FAILED = (r"(?:fail(?:ed|s)?\b(?!\s+(?:fast|closed|open|over|safe)\b)|didn['’]?t (?:work|help|fix\b|pan out|hold up)|did not (?:work|help|fix\b|pan out|hold up)|"
           r"doesn['’]?t (?:work|help)|does not (?:work|help)|did nothing\b|"
           r"(?<!nothing )broke\b|made (?:it|things) worse|no luck|no dice|had no effect|still (?:fails|failing|broken|hangs|crashes|leaks|times out|reproduces)|"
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
    re.compile(r"\b(?:that|this|the)\s+(?:approach|idea|route|option|change|path|plan)\s+is\s+(?:out|gone|dead|off)\s*(?:[.,;!)—–]|$)", re.I),
    # "I switched to a pool but the workers deadlocked": something done, then what it broke
    re.compile(r"^(?:(?:i|we)(?:['’]ve| have)?\s+)?(?:also\s+|first\s+|then\s+)?(?:tried|tested|attempted|switched|swapped|moved|bumped|replaced|pinned|raised|"
               r"lowered|disabled|enabled|wrapped)\b.*(?:\bbut\b|\bonly to\b|[,;]\s*(?:which\b(?!.*,)|and (?:it|that|then)\b))(?!.*\b(?:never|no longer|without)\b).*"
               r"\b(?:lost|loses|wrong|slower|worse|regress\w*|crash\w*|deadlock\w*|hangs?|hung|leak\w*|times? out|timed out|too (?:slow|big|much|many|late)|"
               r"corrupt\w*|duplicat\w*|ran out|out of memory|breaks?|broke|broken)\b", re.I),
    # "Gave up on the worker pool." / "Dropping the regex approach."
    re.compile(r"^(?:(?:i|we)(?:['’]ve|['’]m|['’]re| have| am| are)?\s+)?(?:gave up|given up|giving up)\s+on\b", re.I),
    re.compile(r"^(?:(?:i|we)(?:['’]ve|['’]m|['’]re| have| am| are)?\s+)?(?:dropp(?:ed|ing)|abandon(?:ed|ing)|scrapp(?:ed|ing)|ditch(?:ed|ing)|discard(?:ed|ing))\s+"
               r"(?:the|that|this|my|our)\s+(?:[\w./-]+\s+){0,4}(?:approach|idea|plan|attempt|route|option|workaround|experiment|rewrite)\b", re.I),
    re.compile(r"\b(?:should\s?n['’]?t|should not|not going|no point in|not worth)\s+(?:to\s+)?(?:go|going)\s+back\s+to\b", re.I),
    # A verdict in a fragment: "No effect." "Doesn't work." "Still crashes." "..., so no."
    re.compile(r"^(?:no (?:change|difference)\s*(?:[.!]|$)|no (?:effect|luck|dice|good)\b|(?:doesn|didn|won)['’]?t (?:work|help)\b)(?!.*\bneeded\b)|\bso no\s*[.!]?$", re.I),
]
_SUCCESS = re.compile(r"\b(?:now (?:works|passes|green)|is fixed|fixed (?:it|that|the)|(?:all|tests?) (?:pass|green)|resolved|went away|is gone now)\b", re.I)
# The agent took its own change back. The sentence before usually says what the change was.
_TOOK_BACK = re.compile(
    r"\b(?:i|we)(?:['’]ve| have)?\s+(?:since\s+|then\s+)?(?:(?:undone|undid|scrapped|ditched|abandoned)\b"
    r"|(?:backed|took|taken|pulled)\s+(?:\w+\s+){1,3}?(?:back\s+)?out\b|(?:removed|dropped)\s+(?:it|that|them)\s+again\b"
    r"|(?:restored|went back to|put back)\s+the\s+(?:old|original|previous)\b)"
    r"|\bso\s+(?:i|we)(?:['’]ve| have)?\s+(?:reverted|rolled)\b"
    r"|(?:^|[,;—–-]\s*|\b(?:and|then|so|but)\s+)(?:(?:took|pulled|ripped|backed) (?:it|that|them|this) (?:back |right )?out"
    r"|(?:reverted|undid|scrapped) (?:it|that|them|this)|removed (?:it|that|them|this) again|rolled (?:it|that|them|this) back)\b"
    r"|^(?:reverted|rolled back|backed out)\s*[.!]?$", re.I)
_TRIED = re.compile(r"\b(?:tried|attempted)\b", re.I)
_POINTS_BACK = re.compile(r"^(?:that|this|it|not|neither|no|which|so|but|and|same|doesn['’]?t|didn['’]?t|still|reverted|rolled back|backed out)\b|^the \w+ (?:may|might|could)\b", re.I)
_WHY = re.compile(r"\b(?:because|since|due to)\b", re.I)
_SUSPECT_PATTERNS = [
    re.compile(r"\b(?:i|we)\s+(?:strongly\s+|now\s+|still\s+)?suspect\b", re.I),
    re.compile(r"\b(?:my|our|the|current|working|leading|main)\s+(?:hypothesis|suspicion|theory|hunch|guess)\s+(?:is|was)\b", re.I),
    re.compile(r"\b(?:i|we)\s+(?:think|believe)\s+(?:the\s+)?(?:root\s+cause|cause|culprit|bug|issue|failure|problem|crash|flake|this|it)"
               r"\s+(?:is|'s|was|comes from|lies in)\s+(?:probably\s+|likely\s+)?(?:caused by|due to|in|from|a|an|the)\b", re.I),
    re.compile(r"\b(?:looks|seems|smells)\s+like\s+(?:a|an)\s+(?:[\w-]+\s+)?(?:race|deadlock|leak|regression|off-by-one|"
               r"stale cache|timing issue|ordering issue|encoding issue|permissions issue)\b", re.I),
    re.compile(r"\b(?:nags? at me|nagging (?:at )?me|bothers me|bugs me|smells? (?:off|wrong|fishy|funny)|(?:is|looks|seems|feels) (?:\w+ )?(?:suspicious|suspect|fishy)|(?:looks|seems|feels) (?:\w+ )?(?:off|wrong)(?: to me)?(?! by\b))\b"
               r"|\b(?:my (?:money|bet) is on|i['’]?d bet|i have a (?:feeling|hunch)|i(?:['’]m| am) (?:still )?not (?:\w+ )?convinced)\b", re.I),
    re.compile(r"\b(?:may|might|could)\b.*\b(?:not (?:yet )?(?:confirmed|proven|verified)|unconfirmed|unproven|haven['’]?t (?:confirmed|proven|verified))\b", re.I),
]
# A hedged statement about how things are. A hedge about a plan or a taste ("might be worth", "I think we should")
# is no suspicion, and neither is one that says things now work.
_HEDGED = re.compile(
    r"\b(?:best|working) guess\b|\b(?:likely|probable|possible) (?:culprit|cause|reason|explanation)\b"
    r"|\b(?:is|are|was|were|that['’]s|it['’]s)\s+(?:most\s+|very\s+)?(?:likely|probably|presumably)\b"
    r"|\b(?:probably|likely|presumably) (?:because|due to|caused by|why)\b"
    r"|\b(?:looks|seems|appears) (?:like|as if|as though)\b"
    r"|(?<!before )(?<!until )\bi (?:think|believe)\b|\bi['’]?a?m (?:fairly|pretty|almost|reasonably|not entirely) (?:sure|certain|confident)\b"
    r"|^(?:it|this|that|the [\w -]{1,40}?) (?:might|may|could) (?:well |also |just |only |still )?(?:be|have|exist)\b", re.I)
_NOT_A_CAUSE = re.compile(
    r"\b(?:worth|nicer?|better|useful|good|great|fine|simpler|easier|cleaner|enough|ready|done|pass(?:es|ing)?|works|working|"
    r"fixed|resolved|should|would|we (?:can|could)|option|prefer|let me know)\b", re.I)
_CHECK_PATTERNS = [
    re.compile(r"\b(?:next,?\s+)?(?:i['’]ll|i will|we['’]ll|we will|i need to|we need to|i still need to|next(?: step)?(?: is)? to)\s+"
               r"(?:\w+\s+){0,2}(?:check|verify|confirm|test|find out|figure out|see|know|measure)\s+(?:whether|if)\b", re.I),
    # What the agent says it has not looked at
    re.compile(r"\b(?:i|we)\s+(?:have\s+not|haven['’]?t|did\s+not|didn['’]?t)\s+(?:yet\s+|actually\s+|even\s+)?"
               r"(?:check|verif|measur|test|confirm|reproduc|benchmark|profil|look(?:ed)? (?:at|into)|run\b(?!\s+into\b)|try|tried)\w*(?!\s+to\b)", re.I),
    re.compile(r"\b(?:i|we)\s+never\s+(?:actually\s+|even\s+)?(?:checked|verified|measured|tested|confirmed|reproduced|benchmarked|profiled|looked (?:at|into))\b", re.I),
    re.compile(r"\b(?:unclear|unknown|not (?:yet )?(?:clear|known)|(?:do not|don['’]?t) know(?: yet)?|not sure(?: yet)?)\s+(?:whether|if|why|which|what|how|where)\b(?!.*\byou\b)", re.I),
    re.compile(r"\b(?:still |remains? |is |are |was |were |as yet )(?:unverified|untested|unchecked|unmeasured|unexplained|to be (?:checked|verified|confirmed|tested))\b"
               r"|\b(?:has|have) not (?:yet )?been (?:checked|verified|confirmed|tested|measured|run)\b|\bstill needs? (?:checking|verifying|confirming|testing|measuring)\b", re.I),
]
_RESOLVED = re.compile(r"\b(?:confirmed|fixed|resolved|ruled out|not the cause|wasn'?t the cause|was not the cause|"
                       r"turn(?:s|ed) out|that was it|red herring|(?:is|was|were) (?:wrong|unrelated|innocent)|(?:isn|wasn)['’]?t (?:it|related)|verified|disproved|root cause was|the cause was|now passes|all green|tests pass)\b", re.I)
_NOT_RESOLVED = re.compile(r"\b(?:if|once|until|partly|partially)\b|(?:\bnot|n['’]t)\s+(?:been\s+|yet\s+|fully\s+)*(?:confirmed|proven|fixed|"
                           r"resolved|verified)\b", re.I)
_WORD = re.compile(r"[a-z][a-z0-9]{3,}")   # an identifier counts by its parts: session_cache is about the session cache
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


# Headings and labels under which an agent lists what it gave up on, suspects or has not checked. "Ruled out" is
# left alone: it names causes that were cleared, which is a settled question and nothing to avoid.
_NEGATED = r"(?:did|does|do|could)(?:n['’]?t| not) (?:work|help|pan out|hold up)"
_HEADS = (
    (DEAD_END, re.compile(r"(?:(?:things?|approaches|approach|attempts?|ideas?|options?|paths?|what|stuff)\s+)?(?:(?:that|which|i|we|i['’]ve|we['’]ve|have|has|was|were|already|previously|tried)\s+){0,4}"
                          r"(?:dead[- ]ends?|abandoned|rejected|reverted|discarded|scrapped|dropped(?=\s+(?:approach|attempt|idea|option|path))|gave up on|given up on|failed|" + _NEGATED + r"|not viable|"
                          r"tried(?:,?\s+(?:and|but|then)\s+(?:failed|rejected|reverted|abandoned|dropped|discarded|" + _NEGATED + r")|\s+without (?:luck|success)|\s+already)|"
                          r"(?:do not|don['’]?t) (?:retry|repeat|try again)|not to (?:retry|repeat))"
                          r"(?:\s+(?:approach(?:es)?|attempts?|ideas?|options?|fix(?:es)?|paths?|experiments?|so far|along the way|and why|already|again|(?:do not|don['’]?t) (?:retry|repeat)))*", re.I)),
    (SUSPECT, re.compile(r"(?:(?:current|open|working|main|leading|remaining|my|our)\s+){0,2}(?:suspicions?|suspects?|suspected(?: causes?| culprits?)?|hypothes[ie]s|theor(?:y|ies)|"
                         r"(?:possible|likely|probable) (?:causes?|culprits?)|hunch(?:es)?|what i suspect)(?:\s+so far)?", re.I)),
    (CHECK, re.compile(r"(?:(?:still|things?|what|is|are|i|we|have|haven['’]?t)\s+){0,4}(?:unchecked|unverified|untested|unknowns?|unclear|unanswered(?: questions?)?|unresolved(?: questions?)?|"
                       r"(?:not|never) (?:yet )?(?:verified|checked|tested|confirmed|measured|run)(?: yet)?|(?:verified|checked|tested) yet|open questions?|"
                       r"(?:left )?to (?:check|verify|confirm))(?:\s+(?:yet|so far))?", re.I)),
)
_LABEL = re.compile(r"(?P<label>[^:.!?;—–]{3,60}?)\s*(?:\([^)]{0,60}\)\s*)?(?::|\s[—–-])\s+(?P<said>\S.*)")
_ALONE = re.compile(r"abandoned|rejected|reverted|scrapped|discarded|dead-ends?|suspicions?|suspects?|suspected|unverified|untested|unchecked", re.I)
_NOTHING = re.compile(r"(?:none|nothing|n/?a|no|nil|-+)\b.{0,30}", re.I)


def _head_kind(text: str) -> str:
    """The kind of note a heading or label announces, "" for any other."""
    text = re.sub(r"\([^)]*\)", "", text).strip(" #:*_.").strip()
    return next((kind for kind, head in _HEADS if head.fullmatch(text)), "")


def _label_kind(text: str, said: str) -> str:
    """The kind a label inside a line announces. One word such as "Failed" or "Unknown" also labels test tallies,
    release notes and packages, so alone only the ones that speak of an approach or a cause count."""
    alone = " " not in text.strip(" *_-") and not _ALONE.fullmatch(text.strip(" *_-"))
    return "" if alone or said[:1].isdigit() or re.search(r"\bnow\b", said) else _head_kind(text)


def _listed(kind: str, line: str) -> bool:
    """`line`, found under a heading of `kind`, is a note: it says something, and no dead end that now works."""
    return not _NOTHING.fullmatch(line) and not (kind == DEAD_END and _SUCCESS.search(line)) and not line.startswith((">", "#"))


def _kind(sentence: str) -> str:
    if sentence.rstrip().endswith("?") or _REPORTED.search(sentence):
        return ""
    if not _HYPOTHETICAL.search(sentence) and not _SUCCESS.search(sentence) and (_TOOK_BACK.search(sentence) or any(p.search(sentence) for p in _DEAD_PATTERNS)):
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
    under, whole = "", False   # the kind the heading above announces, and whether it covers more than its list
    parsed = lines(text)
    for n, (item, line) in enumerate(parsed):
        opens = line.startswith("#") or line.endswith(":") or not item and n + 1 < len(parsed) and parsed[n + 1][0]
        if opens:
            under, whole = _head_kind(line) if len(line) < 80 else "", line.startswith("#")
            if under:
                continue
        elif under and not item and not whole:
            under = ""
        whole = whole and not item   # once a section turns into a list, the plain line after it is a new thought
        label = None if under else _LABEL.match(line)
        kind = under or (_label_kind(label.group("label"), label.group("said")) if label else "")
        if kind:
            said = label.group("said") if label else line
            out.append((kind if _listed(kind, said) else "", fold(said, MAX_NOTE)))
            continue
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
