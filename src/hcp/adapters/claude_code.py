"""Claude Code adapter: <root>/projects/<slug>/<session-uuid>.jsonl, one JSON record per line."""
from __future__ import annotations

import json
import os
import re
import time
from functools import lru_cache
from typing import Dict, List, Optional, Tuple

from hcp import tail
from hcp.adapters._common import (HOSTILE, LARGE_CLAUDE_WINDOW, as_int, context_window_override, error_line,
                                  first_line, head_goal, iso_ms, model_window, session_files, unquote_json, user_text)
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

SHELL_TOOLS = ("Bash",)
EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")

_CWD = re.compile(rb'"cwd"\s*:\s*"((?:[^"\\]|\\.)*)"')
_CMD_NAME = re.compile(r"<command-name>(.*?)</command-name>", re.S)
_CMD_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.S)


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


def _first_error_line(text: str) -> str:
    return error_line(text) or first_line(text)


def _user_text(text: str) -> str:
    t = text.strip()
    name = _CMD_NAME.search(t) if t.startswith("<command-") else None
    if name:
        args = _CMD_ARGS.search(t)
        return fold((name.group(1).strip() + " " + args.group(1)).strip() if args else name.group(1).strip(), 280)
    return user_text(t)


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
    results: Dict[str, Tuple[bool, str]] = {}
    limit_state: Optional[bool] = None   # None: no assistant turn seen yet; True: newest is a rate limit
    have_ctx = compacted = False
    saw_1m = False
    early = False
    try:
        for line in tail.reverse_lines(ref.path, budget, stats):
            if b'"user"' not in line and b'"assistant"' not in line and b'"compact_boundary"' not in line:
                continue
            o = tail.parse(line, stats)
            if o is None or o.get("isSidechain"):
                continue
            try:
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
                        err = str(o.get("error") or "")
                        text = _text(content)
                        if err == "rate_limit":
                            if limit_state is None:
                                limit_state = True
                                sig.rate_limited = True
                                sig.rate_limited_at = o["timestamp"] if isinstance(o.get("timestamp"), str) else None
                                sig.rate_limit_note = fold(text or "rate limit", 160)
                        else:
                            col.add(Event("error", fold(text or err, 200)))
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
                        _assistant_events(col, blocks, results)
                else:
                    if not (o.get("isMeta") or o.get("isCompactSummary")):
                        _user_events(col, content, results)
                if col.full() and have_ctx and (out.model or not compacted) and limit_state is not None:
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
    out.truncated = stats.truncated and not early
    if col.want.get("user"):
        out.goal = head_goal(ref.path, _head_user, b'"user"')
    return out


def _head_user(o: dict) -> str:
    """The human text of one record when it is a real user turn, else ""."""
    if o.get("type") != "user" or o.get("isSidechain") or o.get("isMeta") or o.get("isCompactSummary"):
        return ""
    msg = o.get("message") if isinstance(o.get("message"), dict) else {}
    content = msg.get("content")
    if isinstance(content, str):
        texts = [content]
    else:
        texts = [b["text"] for b in content if isinstance(b, dict) and b.get("type") == "text"
                 and isinstance(b.get("text"), str)] if isinstance(content, list) else []
    return fold(" ".join(c for c in (_user_text(t) for t in texts) if c), 280)


def _user_events(col: Collector, content: object, results: Dict[str, Tuple[bool, str]]) -> None:
    if isinstance(content, str):
        texts = [content]
    else:
        texts = []
        for b in content if isinstance(content, list) else []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_result" and isinstance(b.get("tool_use_id"), str):
                results[b["tool_use_id"]] = (bool(b.get("is_error")), _text(b.get("content")))
            elif b.get("type") == "text" and isinstance(b.get("text"), str):
                texts.append(b["text"])
    cleaned = [c for c in (_user_text(t) for t in texts) if c]
    if cleaned:
        col.add(Event("user", fold(" ".join(cleaned), 280)))


def _assistant_events(col: Collector, blocks: list, results: Dict[str, Tuple[bool, str]]) -> None:
    texts = []
    for b in reversed(blocks):
        if not isinstance(b, dict):
            continue
        if b.get("type") == "text" and isinstance(b.get("text"), str):
            texts.append(b["text"])
        elif b.get("type") == "tool_use":
            _tool_event(col, b, results)
    texts.reverse()
    event = assistant_event("\n".join(texts))
    if event.text and event.text != "(no content)":
        col.add(event)


def _tool_event(col: Collector, b: dict, results: Dict[str, Tuple[bool, str]]) -> None:
    name = b.get("name")
    inp = b.get("input") if isinstance(b.get("input"), dict) else {}
    res = results.get(b.get("id")) if isinstance(b.get("id"), str) else None
    failed = res is not None and res[0]
    kind = "command" if name in SHELL_TOOLS else "error"
    detail = _first_error_line(res[1]) if failed and col.wants(kind) else ""
    if name in SHELL_TOOLS:
        cmd = inp.get("command")
        if isinstance(cmd, str):
            col.add(Event("command", fold(cmd, 200), None if res is None else not failed, detail))
        return
    if failed and (res[1].startswith("[Request interrupted") or "doesn't want to proceed" in res[1]):
        return
    if name in EDIT_TOOLS and not failed:
        path = inp.get("file_path") or inp.get("notebook_path")
        if isinstance(path, str):
            col.add(Event("edit", path))
    elif failed:
        col.add(Event("error", fold("%s: %s" % (name, detail), 200)))
