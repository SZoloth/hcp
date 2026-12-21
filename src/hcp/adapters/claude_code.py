"""Claude Code adapter: <root>/projects/<slug>/<session-uuid>.jsonl, one JSON record per line."""
from __future__ import annotations

import json
import os
import re
from typing import Dict, List, Optional, Tuple

from hcp import tail
from hcp.model import Collector, Event, Ref, Session, Signals, env_path, fold, home

NAME = "claude_code"
LABEL = "Claude Code"
ENV = ("CLAUDE_CONFIG_DIR",)

DEFAULT_WINDOW = 200_000
LARGE_WINDOW = 1_000_000

SHELL_TOOLS = ("Bash",)
EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
USER_NOISE = ("<", "Caveat:", "This session is being continued", "[Request interrupted", "# AGENTS.md instructions")

_CWD = re.compile(rb'"cwd":"((?:[^"\\]|\\.)*)"')
_CMD_NAME = re.compile(r"<command-name>(.*?)</command-name>", re.S)
_CMD_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.S)
_EXIT_LINE = re.compile(r"^Exit code \d+$")
_SAFE_ID = re.compile(r"^[A-Za-z0-9._-]+$")


def root() -> str:
    return env_path(*ENV) or os.path.join(home(), ".claude")


def slug(cwd: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", cwd)


def _head_cwd(path: str) -> str:
    m = _CWD.search(tail.head(path))
    if not m:
        return ""
    try:
        return json.loads('"' + m.group(1).decode("utf-8", errors="replace") + '"')
    except ValueError:
        return ""


def _cwd_variants(cwd: str) -> set:
    p = os.path.abspath(cwd)
    return {p, os.path.realpath(p)}


def _ref(path: str, mtime: float, cwd: str = "") -> Ref:
    return Ref(NAME, os.path.basename(path)[: -len(".jsonl")], path, _head_cwd(path) or cwd, mtime)


def _jsonl_files(directory: str) -> List[Tuple[float, str]]:
    out: List[Tuple[float, str]] = []
    try:
        with os.scandir(directory) as it:
            for e in it:
                if e.name.endswith(".jsonl") and e.is_file():
                    try:
                        out.append((e.stat().st_mtime, e.path))
                    except OSError:
                        continue
    except OSError:
        pass
    return out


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
        files.extend(_jsonl_files(d))
    files.sort(key=lambda f: (f[0], f[1]), reverse=True)
    refs: List[Ref] = []
    for mtime, path in files:
        if len(refs) >= limit:
            break
        ref = _ref(path, mtime, os.path.abspath(cwd) if cwd else "")
        if cwd and ref.cwd and not (_cwd_variants(ref.cwd) & wanted):
            continue
        refs.append(ref)
    return refs


def by_id(session_id: str) -> Optional[Ref]:
    if not session_id or not _SAFE_ID.match(session_id) or session_id.startswith("."):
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
            best = _ref(path, mtime)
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
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    for ln in lines:
        if not _EXIT_LINE.match(ln):
            return fold(ln, 160)
    return fold(lines[0], 160) if lines else ""


def _user_text(text: str) -> str:
    t = text.strip()
    if t.startswith("<command-") and _CMD_NAME.search(t):
        name = _CMD_NAME.search(t).group(1).strip()
        args = _CMD_ARGS.search(t)
        return fold((name + " " + args.group(1)).strip() if args else name, 280)
    if not t or t.startswith(USER_NOISE):
        return ""
    return fold(t, 280)


def _int(v: object) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) else 0


def _window_override() -> Optional[int]:
    raw = env_path("HCP_CONTEXT_WINDOW")
    try:
        n = int(raw) if raw else 0
    except ValueError:
        return None
    return n if n > 0 else None


def load(ref: Ref, budget: int = tail.DEFAULT_BUDGET, want: Optional[dict] = None) -> Session:
    col = Collector(want)
    stats = tail.TailStats()
    sig = Signals()
    out = Session(ref=ref, signals=sig)
    results: Dict[str, Tuple[bool, str]] = {}
    limit_state: Optional[bool] = None   # None: no assistant turn seen yet; True: newest is a rate limit
    have_ctx = False
    saw_1m = False
    early = False
    try:
        for line in tail.reverse_lines(ref.path, budget, stats):
            if b'"user"' not in line and b'"assistant"' not in line:
                continue
            o = tail.parse(line, stats)
            if o is None or o.get("isSidechain"):
                continue
            kind = o.get("type")
            msg = o.get("message") if isinstance(o.get("message"), dict) else {}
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
                            sig.rate_limit_note = fold(text or "rate limit", 160)
                    else:
                        col.add(Event("error", fold(text or err, 200)))
                elif model != "<synthetic>":
                    if limit_state is None:
                        limit_state = False
                    usage = msg.get("usage")
                    if not have_ctx and isinstance(usage, dict):
                        total = (_int(usage.get("input_tokens")) + _int(usage.get("cache_read_input_tokens"))
                                 + _int(usage.get("cache_creation_input_tokens")) + _int(usage.get("output_tokens")))
                        if total:
                            sig.context_tokens, have_ctx = total, True
                            out.model = model
                    _assistant_events(col, blocks, results)
            else:
                if not (o.get("isMeta") or o.get("isCompactSummary")):
                    _user_events(col, content, results)
            if col.full() and have_ctx and limit_state is not None:
                early = True
                break
    except OSError:
        pass
    if have_ctx:
        window = _window_override()
        if window is None:
            window = LARGE_WINDOW if saw_1m or (sig.context_tokens or 0) > DEFAULT_WINDOW else DEFAULT_WINDOW
        sig.context_window = window
    out.events = col.events()
    out.bytes_scanned = stats.bytes_read
    out.truncated = stats.truncated and not early
    return out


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
    visible = fold(" ".join(texts), 280)
    if visible and visible != "(no content)":
        col.add(Event("assistant", visible))


def _tool_event(col: Collector, b: dict, results: Dict[str, Tuple[bool, str]]) -> None:
    name = b.get("name")
    inp = b.get("input") if isinstance(b.get("input"), dict) else {}
    res = results.get(b.get("id"))
    failed = res is not None and res[0]
    detail = _first_error_line(res[1]) if failed else ""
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
