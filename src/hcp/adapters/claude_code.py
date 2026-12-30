"""Claude Code adapter: <root>/projects/<slug>/<session-uuid>.jsonl, one JSON record per line."""
from __future__ import annotations

import json
import os
import re
import time
from functools import lru_cache
from typing import Dict, List, NamedTuple, Optional, Tuple

from hcp import tail
from hcp.adapters._common import (HOSTILE, LARGE_CLAUDE_WINDOW, answer, as_int, context_window_override, head_goal,
                                  iso_ms, model_window, refusal, session_files, tool_call, unquote_json, user_text)
from hcp.model import Collector, Event, Ref, Session, Signals, assistant_event, env_path, epoch, fold, home, safe_id

NAME = "claude_code"
LABEL = "Claude Code"
ENV = ("CLAUDE_CONFIG_DIR",)

DEFAULT_WINDOW = 200_000
LARGE_WINDOW = LARGE_CLAUDE_WINDOW
USAGE_FILE_LIMIT = 16 << 20
USAGE_VALUE_LIMIT = 64 << 10
USAGE_FRESH_S = 3600    # older than this, the saved usage says nothing about now
CWD_SCAN = 256 << 10    # the second, wider head read for a transcript whose first records are large

SHELL_TOOLS = ("Bash", "PowerShell")
ASK = "AskUserQuestion"
SAID_NO = "the user said:\n"    # ends Claude Code's own words in the result of a call that the user refused with a reply
NO_ANSWER = "[No preference]"
TYPED = ("typed", "queued", "suggestion_accepted")   # the `promptSource` of what came from the prompt box
# The `origin.kind` of a user record that a program wrote: another agent, or Claude Code itself.
NOT_TYPED = ("task-notification", "peer", "coordinator", "observer", "observer-activity", "auto-continuation")
LAUNCHED = ("async_launched", "remote_launched")   # the `status` of an agent that was sent off and not waited for

# A line that holds a text, an answer, a refusal or a queued message has one of these. One pattern, because each search reads a long line to its end.
_SAYS = re.compile(rb'"(?:text|answers|toolDenialKind|queued_command)"')
_EXIT = re.compile(r"Exit code \d+(?:\n|\Z)")   # opens the result of a command that failed, and not of one that was blocked or refused
_CWD = re.compile(rb'"cwd"\s*:\s*"((?:[^"\\]|\\.)*)"')
_CMD_NAME = re.compile(r"<command-name>(.*?)</command-name>", re.S)
_CMD_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.S)


class Result(NamedTuple):
    failed: bool
    text: str
    started: Optional[bool]   # `_only_started`
    ran: bool = False         # the store says that the command ran to an end: it passed, or it failed with an exit code


def root() -> str:
    return env_path(*ENV) or os.path.join(home(), ".claude")


def slug(cwd: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", cwd)


def _head_cwd(path: str) -> str:
    """The cwd recorded near the top of a transcript: the 64 KiB head, else a bounded wider read, since
    some sessions open with request blobs that push the first `cwd` past 64 KiB."""
    data = tail.head(path)
    m = _CWD.search(data)
    if m is None and len(data) >= tail.HEAD_BYTES:
        m = _CWD.search(tail.head(path, CWD_SCAN))
    return unquote_json(m.group(1)) if m else ""


def _cwd_variants(cwd: str) -> set:
    p = os.path.abspath(cwd)
    return {p, os.path.realpath(p)}


def _ref(path: str, mtime: float, cwd: str = "") -> Optional[Ref]:
    sid = os.path.basename(path)[: -len(".jsonl")]
    if not safe_id(sid):
        return None
    return Ref(NAME, sid, path, _head_cwd(path) or cwd, mtime)


def discover(cwd: Optional[str] = None, limit: int = 20) -> List[Ref]:
    projects = os.path.join(root(), "projects")
    wanted = _cwd_variants(cwd) if cwd else set()
    if cwd:
        dirs = sorted({os.path.join(projects, slug(c)) for c in wanted})
    else:
        try:
            with os.scandir(projects) as it:
                dirs = [e.path for e in it if e.is_dir()]
        except OSError:
            return []
    files: List[Tuple[float, str]] = []
    for d in dirs:
        files.extend(session_files(d))
    files.sort(key=lambda f: (f[0], f[1]), reverse=True)
    refs: List[Ref] = []
    for mtime, path in files:
        if len(refs) >= limit:
            break
        ref = _ref(path, mtime, os.path.abspath(cwd) if cwd else "")
        if ref is None:
            continue
        if cwd and ref.cwd and not (_cwd_variants(ref.cwd) & wanted):
            continue
        refs.append(ref)
    return refs


def by_id(session_id: str) -> Optional[Ref]:
    if not safe_id(session_id):
        return None
    projects = os.path.join(root(), "projects")
    try:
        with os.scandir(projects) as it:
            dirs = [e.path for e in it if e.is_dir()]
    except OSError:
        return None
    best: Optional[Ref] = None
    for d in dirs:
        path = os.path.join(d, session_id + ".jsonl")
        try:
            mtime = os.stat(path).st_mtime
        except OSError:
            continue
        if best is None or mtime > best.mtime:
            best = _ref(path, mtime) or best
    return best


def launch(prompt: str) -> List[str]:
    return ["claude", prompt]


def resume(session_id: str) -> List[str]:
    return ["claude", "--resume", session_id]


def _text(content: object) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = []
    for b in content:
        if isinstance(b, str):
            parts.append(b)
        elif isinstance(b, dict) and isinstance(b.get("text"), str):
            parts.append(b["text"])
    return "\n".join(parts)


def _user_text(text: str, typed: bool = False) -> str:
    t = text.strip()
    name = _CMD_NAME.search(t) if t.startswith("<command-") else None
    if name:
        args = _CMD_ARGS.search(t)
        return fold(name.group(1) + " " + (args.group(1) if args else ""))
    return user_text(t, typed)


def _saved(data: bytes, key: bytes) -> dict:
    """The object stored under `key` in Claude Code's settings file. Only that value is parsed: the rest of
    the file is settings and account details that hcp has no use for."""
    m = re.search(rb'"%s"\s*:\s*' % key, data)
    if m is None:
        return {}
    try:
        value, _ = json.JSONDecoder().raw_decode(data[m.end():m.end() + USAGE_VALUE_LIMIT].decode("utf-8", errors="replace"))
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


@lru_cache(maxsize=1)
def _read_usage(path: str, mtime_ns: int, size: int) -> dict:
    """The plan usage Claude Code last saved, or {} unless it belongs to the account signed in now."""
    if size > USAGE_FILE_LIMIT:
        return {}
    data = tail.head(path, USAGE_FILE_LIMIT)
    usage = _saved(data, b"cachedUsageUtilization")
    owner, current = usage.get("accountUuid"), _saved(data, b"oauthAccount").get("accountUuid")
    return usage if owner and owner == current else {}


def _quota(sig: Signals) -> None:
    """Set the quota of the fuller plan window (5-hour or 7-day), from the copy of its own usage reading that
    Claude Code keeps in `.claude.json`. The file is undocumented, so anything unexpected means unknown."""
    path = os.path.join(env_path(*ENV) or home(), ".claude.json")
    try:
        st = os.stat(path)
    except OSError:
        return
    usage, now = _read_usage(path, st.st_mtime_ns, st.st_size), time.time()
    if abs(now - as_int(usage.get("fetchedAtMs")) / 1000) > USAGE_FRESH_S:
        return
    windows = usage.get("utilization")
    for name in ("five_hour", "seven_day"):
        w = windows.get(name) if isinstance(windows, dict) else None
        pct = w.get("utilization") if isinstance(w, dict) else None
        if isinstance(pct, bool) or not isinstance(pct, (int, float)) or not 0 <= pct <= 200:   # over 100 is overage
            continue
        resets = w.get("resets_at") if isinstance(w.get("resets_at"), str) else None
        ends = epoch(resets)
        if ends is not None and ends <= now:   # the window has started over since the reading
            continue
        pct = min(float(pct), 100.0)
        if sig.quota_used_pct is None or pct >= sig.quota_used_pct:   # on a tie, the longer window is the later reset
            sig.quota_used_pct, sig.quota_current = pct, True
            if not sig.rate_limited:   # a limit already hit names its own reset, in its note
                sig.resets_at = (iso_ms(ends * 1000) or None) if ends is not None else None


def load(ref: Ref, budget: int = tail.DEFAULT_BUDGET, want: Optional[dict] = None) -> Session:
    col = Collector(want)
    stats = tail.TailStats()
    sig = Signals()
    out = Session(ref=ref, signals=sig)
    results: Dict[str, Result] = {}
    replies: Dict[str, object] = {}     # `_reply` by the id of a call that the scan has yet to meet
    limit_state: Optional[bool] = None   # None: no assistant turn seen yet; True: newest is a rate limit
    have_ctx = compacted = False
    saw_1m = False
    early = settled = False   # settled: only messages matter now, the user's for their words and the agent's for the gap they leave
    try:
        for line in tail.reverse_lines(ref.path, budget, stats):
            if b'"user"' not in line and b'"assistant"' not in line and b'"compact_boundary"' not in line and b'"queued_command"' not in line:
                continue
            if (settled and (b'"user"' not in line or b'"tool_use_id"' in line) and not _SAYS.search(line)   # a call, or its result
                    and not any(i.encode("utf-8", "replace") in line for i in replies)):
                continue
            o = tail.parse(line, stats)
            if o is None or o.get("isSidechain"):
                continue
            try:
                o = _queued(o)
                kind = o.get("type")
                msg = o.get("message") if isinstance(o.get("message"), dict) else {}
                if kind == "system" and o.get("subtype") == "compact_boundary" and not have_ctx:
                    # Compacted, and no reply since: the usage above this record is the context that was dropped.
                    meta = o.get("compactMetadata")
                    after = as_int(meta.get("postTokens")) if isinstance(meta, dict) else 0
                    if after > 0:
                        sig.context_tokens, have_ctx, compacted = after, True, True
                if kind not in ("user", "assistant"):
                    continue
                if not out.last_active and isinstance(o.get("timestamp"), str):
                    out.last_active = o["timestamp"]
                if not out.branch and isinstance(o.get("gitBranch"), str):
                    out.branch = o["gitBranch"]
                content = msg.get("content")
                blocks = content if isinstance(content, list) else []
                if kind == "assistant":
                    model = msg.get("model") if isinstance(msg.get("model"), str) else ""
                    if model and "[1m]" in model.lower():
                        saw_1m = True
                    if o.get("isApiErrorMessage"):
                        if o.get("error") == "rate_limit" and limit_state is None:
                            limit_state = True
                            sig.rate_limited = True
                            sig.rate_limited_at = o["timestamp"] if isinstance(o.get("timestamp"), str) else None
                            sig.rate_limit_note = fold(_text(content) or "rate limit", 160)
                    elif model != "<synthetic>":
                        if limit_state is None:
                            limit_state = False
                        usage = msg.get("usage")
                        if not have_ctx and isinstance(usage, dict):
                            total = (as_int(usage.get("input_tokens")) + as_int(usage.get("cache_read_input_tokens"))
                                     + as_int(usage.get("cache_creation_input_tokens")) + as_int(usage.get("output_tokens")))
                            if total:
                                sig.context_tokens, have_ctx = total, True
                        if have_ctx and not out.model:
                            out.model = model
                        _assistant_events(col, blocks, results, replies, o["cwd"] if isinstance(o.get("cwd"), str) else "")
                else:
                    if not _injected(o):
                        _user_events(col, o, content, results, replies)
                settled = have_ctx and bool(out.model or not compacted) and limit_state is not None and not (col.wants("assistant") or col.wants("call"))
                if settled and col.full():
                    early = True
                    break
            except HOSTILE:
                stats.bad_json += 1
    except OSError:
        pass
    if have_ctx:
        window = context_window_override()
        if window is None:
            native = model_window(out.model) == LARGE_WINDOW
            window = LARGE_WINDOW if saw_1m or native or (sig.context_tokens or 0) > DEFAULT_WINDOW else DEFAULT_WINDOW
        sig.context_window = window
    _quota(sig)
    out.events = col.events()
    out.bytes_scanned = stats.bytes_read
    out.truncated, out.start_unread = stats.unread(early), stats.start_unread(early)
    if col.want.get("user"):
        out.goal = head_goal(ref.path, _head_user, b'"user"')
    return out


def _queued(o: dict) -> dict:
    """A message typed while the agent was working is stored as an attachment. It becomes the user record it would have been."""
    a = o.get("attachment")
    if o.get("type") != "attachment" or not isinstance(a, dict) or a.get("type") != "queued_command" or a.get("commandMode") != "prompt":
        return o
    return {"type": "user", "timestamp": o.get("timestamp"), "gitBranch": o.get("gitBranch"), "isMeta": a.get("isMeta"), "origin": a.get("origin"),
            "message": {"content": a.get("prompt")}}


def _injected(o: dict) -> bool:
    """Whether Claude Code says that a program wrote this user record: a skill's text, a summary, the news that a sub-agent ended, or
    another agent's message. What a program typed into the prompt is recorded as typed, so it cannot be told from the user's own words."""
    return bool(o.get("isMeta") or o.get("isCompactSummary") or _origin(o) in NOT_TYPED)


def _origin(o: dict) -> object:
    return o["origin"].get("kind") if isinstance(o.get("origin"), dict) else None


def _typed(o: dict) -> bool:
    return o.get("promptSource") in TYPED or _origin(o) == "human"


def _head_user(o: dict) -> str:
    """The human text of one record when it is a real user turn, else ""."""
    if o.get("type") != "user" or o.get("isSidechain") or _injected(o):
        return ""
    msg = o.get("message") if isinstance(o.get("message"), dict) else {}
    content = msg.get("content")
    if isinstance(content, str):
        texts = [content]
    else:
        texts = [b["text"] for b in content if isinstance(b, dict) and b.get("type") == "text"
                 and isinstance(b.get("text"), str)] if isinstance(content, list) else []
    return " ".join(c for c in (_user_text(t, _typed(o)) for t in texts) if c)


def _reply(o: dict, block: dict) -> object:
    """What the user said in the result of a call, by Claude Code's own record of it: the outcome of a question prompt, or the words
    typed when refusing the call. None when it holds neither. Whether the call was a question shows only once the scan meets it."""
    told = o.get("toolUseResult")
    if isinstance(told, dict) and isinstance(told.get("answers"), dict):
        return told
    if block.get("is_error") and o.get("toolDenialKind") == "user-rejected":
        return _text(block.get("content")).partition(SAID_NO)[2].strip() or None
    return None


def _answers(told: dict) -> List[Event]:
    """The answers of one question prompt, in order. A question that was skipped, or that timed out, has none."""
    if told.get("afkTimeoutMs"):
        return []
    notes = told.get("annotations") if isinstance(told.get("annotations"), dict) else {}
    out = []
    for question, chosen in told["answers"].items():
        note = notes.get(question) if isinstance(notes.get(question), dict) else {}
        words = [chosen] if isinstance(chosen, str) and chosen != NO_ANSWER and not note.get("unanswered") else []
        words += [note["notes"]] if isinstance(note.get("notes"), str) else []
        out.append(answer(question, " ".join(words)))
    if isinstance(told.get("response"), str):
        asked = told["questions"] if isinstance(told.get("questions"), list) else []
        out.append(answer(" ".join(q["question"] for q in asked if isinstance(q, dict) and isinstance(q.get("question"), str)), told["response"]))
    return out


def _only_started(told: object) -> Optional[bool]:
    """Whether Claude Code's own record of a result (`toolUseResult`) says that the job was left running. None when it does not say."""
    if not isinstance(told, dict):
        return None
    if told.get("backgroundTaskId") or told.get("status") in LAUNCHED:
        return True
    return False if told.get("status") == "completed" else None


def _result(o: dict, block: dict) -> Result:
    text, failed, told = _text(block.get("content")), bool(block.get("is_error")), o.get("toolUseResult")
    stopped = bool(o.get("toolDenialKind")) or isinstance(told, dict) and bool(told.get("interrupted"))
    return Result(failed, text, _only_started(told), not stopped and (not failed or _EXIT.match(text) is not None))


def _user_events(col: Collector, o: dict, content: object, results: Dict[str, Result], replies: Dict[str, object]) -> None:
    if isinstance(content, str):
        texts = [content]
    else:
        texts = []
        for b in content if isinstance(content, list) else []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_result" and isinstance(b.get("tool_use_id"), str):
                said = _reply(o, b)
                if said:
                    replies[b["tool_use_id"]] = said
                if col.wants("call"):
                    results[b["tool_use_id"]] = _result(o, b)
            elif b.get("type") == "text" and isinstance(b.get("text"), str):
                texts.append(b["text"])
    col.add(Event("user", " ".join(c for c in (_user_text(t, _typed(o)) for t in texts) if c)))


def _assistant_events(col: Collector, blocks: list, results: Dict[str, Result], replies: Dict[str, object],
                      cwd: str = "") -> None:
    texts = []
    for b in reversed(blocks):
        if not isinstance(b, dict):
            continue
        if b.get("type") == "text" and isinstance(b.get("text"), str):
            texts.append(b["text"])
        elif b.get("type") == "tool_use":
            cid, inp = b.get("id") if isinstance(b.get("id"), str) else "", b["input"] if isinstance(b.get("input"), dict) else {}
            reply = replies.pop(cid, None)
            if isinstance(reply, str):
                col.add(refusal(b.get("name"), inp, reply))
            elif isinstance(reply, dict) and b.get("name") == ASK:   # any other tool can return an object with "answers"
                for event in reversed(_answers(reply)):
                    col.add(event)
            if not col.calls_only and any(t.strip() for t in texts):   # what stands before a text was not done after it
                continue
            res = results.get(cid)
            col.add(tool_call(b.get("name"), inp, None if res is None else not res.failed,
                              res.text if res else "", pending=res is None, started=res.started if res else None,
                              ran=b.get("name") in SHELL_TOOLS and res is not None and res.ran, where=cwd))
    texts.reverse()
    event = assistant_event("\n".join(texts))
    if event.text and event.text != "(no content)":
        col.add(event)
