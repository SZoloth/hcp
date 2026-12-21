"""Codex CLI adapter: <root>/sessions/YYYY/MM/DD/rollout-<timestamp>-<uuid>.jsonl."""
from __future__ import annotations

import json
import os
import re
import shlex
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from hcp import tail
from hcp.model import Collector, Event, Ref, Session, Signals, env_path, fold, home

NAME = "codex"
LABEL = "Codex CLI"
ENV = ("CODEX_HOME",)

DEFAULT_WINDOW = 272_000
MAX_FILES = 500

SHELL_FUNCTIONS = ("shell", "shell_command", "exec_command", "container.exec", "local_shell")
USER_NOISE = ("<", "Caveat:", "This session is being continued", "[Request interrupted", "# AGENTS.md instructions")

_STEM = re.compile(r"^rollout-\d{4}-\d\d-\d\dT\d\d-\d\d-\d\d-(.+)$")
_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_STR = rb'"((?:[^"\\]|\\.)*)"'
_CWD = re.compile(rb'"cwd":' + _STR)
_ORIGINATOR = re.compile(rb'"originator":' + _STR)
_BRANCH = re.compile(rb'"branch":' + _STR)
_SOURCE_OBJ = re.compile(rb'"source":\s*\{')
_EXIT = re.compile(r'(?:Exit code:|Process exited with code|"exit_code":)\s*(-?\d+)')
_BOILERPLATE = re.compile(r"^(?:Exit code|Wall time|Chunk ID|Output:?|Process exited|Process running|Original token count)", re.I)
_PATCH_FILE = re.compile(r"^\*\*\* (?:Update|Add) File: (.+?)\s*$", re.M)
_EXEC_CMD = re.compile(r'''["']?\bcmd["']?\s*:\s*("(?:[^"\\]|\\.)*")''')
_LIMIT_MSG = re.compile(r"usage limit|rate limit", re.I)


def root() -> str:
    return env_path(*ENV) or os.path.join(home(), ".codex")


def _unquote(raw: bytes) -> str:
    try:
        return json.loads('"' + raw.decode("utf-8", errors="replace") + '"')
    except ValueError:
        return ""


def _first(rx: "re.Pattern[bytes]", data: bytes) -> str:
    m = rx.search(data)
    return _unquote(m.group(1)) if m else ""


def _session_id(path: str) -> str:
    stem = os.path.basename(path)[: -len(".jsonl")]
    m = _STEM.match(stem)
    rest = m.group(1) if m else stem
    u = _UUID.search(rest)
    return u.group(0) if u else rest


def _meta(path: str) -> Optional[dict]:
    """cwd/branch from the head of the session_meta line; None for non-interactive or sub-agent sessions."""
    first = tail.head(path).split(b"\n", 1)[0]
    if _first(_ORIGINATOR, first) == "codex_exec" or _SOURCE_OBJ.search(first):
        return None
    return {"cwd": _first(_CWD, first), "branch": _first(_BRANCH, first)}


def _rollouts(sessions: str, cap: int = MAX_FILES) -> List[str]:
    """Rollout file paths newest first by date directory and filename, at most `cap`."""
    def names(d: str, dirs: bool) -> List[str]:
        try:
            with os.scandir(d) as it:
                got = [e.name for e in it if (e.is_dir() if dirs else e.name.startswith("rollout-") and e.name.endswith(".jsonl"))]
        except OSError:
            return []
        return sorted(got, reverse=True)

    out: List[str] = []
    for y in names(sessions, True):
        for m in names(os.path.join(sessions, y), True):
            for d in names(os.path.join(sessions, y, m), True):
                day = os.path.join(sessions, y, m, d)
                out.extend(os.path.join(day, f) for f in names(day, False))
                if len(out) >= cap:
                    return out[:cap]
    return out


def _mtime(path: str) -> float:
    try:
        return os.stat(path).st_mtime
    except OSError:
        return 0.0


def discover(cwd: Optional[str] = None, limit: int = 20) -> List[Ref]:
    wanted = set()
    if cwd:
        p = os.path.abspath(cwd)
        wanted = {p, os.path.realpath(p)}
    refs: List[Ref] = []
    for path in _rollouts(os.path.join(root(), "sessions")):
        if len(refs) >= limit:
            break
        meta = _meta(path)
        if meta is None:
            continue
        if wanted and not (meta["cwd"] and ({meta["cwd"], os.path.realpath(meta["cwd"])} & wanted)):
            continue
        refs.append(Ref(NAME, _session_id(path), path, meta["cwd"], _mtime(path)))
    return refs


def by_id(session_id: str) -> Optional[Ref]:
    if not session_id or "/" in session_id or os.sep in session_id:
        return None
    for path in _rollouts(os.path.join(root(), "sessions"), cap=1 << 30):
        if _session_id(path) == session_id:
            meta = _meta(path)
            return Ref(NAME, session_id, path, meta["cwd"] if meta else "", _mtime(path))
    return None


def launch(prompt: str) -> List[str]:
    return ["codex", prompt]


def resume(session_id: str) -> List[str]:
    return ["codex", "resume", session_id]


def _output_text(output: object) -> str:
    if isinstance(output, str):
        return output
    if isinstance(output, list):
        return "\n".join(b["text"] for b in output if isinstance(b, dict) and isinstance(b.get("text"), str))
    return ""


def _outcome(output: object) -> Tuple[Optional[bool], str]:
    """(ok, detail) for a tool output: ok is None while a process is still running."""
    text = _output_text(output)
    body = text
    if text.lstrip().startswith("{"):
        try:
            j = json.loads(text)
        except ValueError:
            j = None
        if isinstance(j, dict) and "output" in j:
            body = str(j["output"])
            meta = j.get("metadata")
            if isinstance(meta, dict) and isinstance(meta.get("exit_code"), int):
                text = "Exit code: %d\n%s" % (meta["exit_code"], body)
    m = _EXIT.search(text)
    if not m:
        return (None, "") if "Process running with session" in text else (True, "")
    code = int(m.group(1))
    if code == 0:
        return True, ""
    for ln in body.splitlines():
        if ln.strip() and not _BOILERPLATE.match(ln.strip()):
            return False, fold(ln, 160)
    return False, "exit code %d" % code


def _argv_command(argv: object) -> str:
    if isinstance(argv, str):
        return argv
    if not isinstance(argv, list) or not argv:
        return ""
    parts = [str(a) for a in argv]
    if len(parts) >= 3 and os.path.basename(parts[0]) in ("bash", "sh", "zsh") and parts[1] in ("-c", "-lc"):
        return parts[2]
    return shlex.join(parts)


def _iso(epoch: object) -> Optional[str]:
    if isinstance(epoch, bool) or not isinstance(epoch, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return None


def _quota(rl: dict, sig: Signals, may_limit: bool) -> None:
    windows = [(n, rl.get(n)) for n in ("primary", "secondary") if isinstance(rl.get(n), dict)]
    pcts = [w.get("used_percent") for _, w in windows if isinstance(w.get("used_percent"), (int, float))]
    if pcts:
        sig.quota_used_pct = float(max(pcts))
    reached = rl.get("rate_limit_reached_type")
    exhausted = [(n, w) for n, w in windows if isinstance(w.get("used_percent"), (int, float)) and w["used_percent"] >= 100]
    if reached and not exhausted:
        named = [(n, w) for n, w in windows if n in str(reached)]
        exhausted = named or sorted(windows, key=lambda nw: nw[1].get("used_percent") or 0)[-1:]
    if not exhausted or not may_limit:
        return
    sig.rate_limited = True
    notes = []
    for n, w in exhausted:
        pct = w.get("used_percent")
        shown = "%g" % pct if isinstance(pct, (int, float)) else "?"
        mins = w.get("window_minutes")
        notes.append("%s limit %s%% used%s" % (n, shown, " (%s min window)" % mins if mins else ""))
    sig.rate_limit_note = fold("; ".join(notes), 160)
    resets = [w.get("resets_at") for _, w in exhausted if isinstance(w.get("resets_at"), (int, float))]
    sig.resets_at = _iso(max(resets)) if resets else None


def _window_override() -> Optional[int]:
    raw = env_path("HCP_CONTEXT_WINDOW")
    try:
        n = int(raw) if raw else 0
    except ValueError:
        return None
    return n if n > 0 else None


def _user_text(parts: List[str]) -> str:
    kept = [t.strip() for t in parts if t.strip() and not t.strip().startswith(USER_NOISE)]
    return fold(" ".join(kept), 280)


def load(ref: Ref, budget: int = tail.DEFAULT_BUDGET, want: Optional[dict] = None) -> Session:
    col = Collector(want)
    stats = tail.TailStats()
    sig = Signals()
    out = Session(ref=ref, signals=sig)
    outputs: Dict[str, object] = {}
    complete_texts = set()
    assistant_seen = False
    quota_done = False
    have_ctx = False
    window: Optional[int] = None
    early = False
    meta = _meta(ref.path)
    if meta:
        out.branch = meta["branch"]
    try:
        for line in tail.reverse_lines(ref.path, budget, stats):
            if b'"payload"' not in line:
                continue
            o = tail.parse(line, stats)
            p = o.get("payload") if o else None
            if not isinstance(p, dict):
                continue
            if not out.last_active and isinstance(o.get("timestamp"), str):
                out.last_active = o["timestamp"]
            kind, ptype = o.get("type"), p.get("type")
            if kind == "event_msg":
                if ptype == "token_count":
                    info = p.get("info") if isinstance(p.get("info"), dict) else None
                    rl = p.get("rate_limits") if isinstance(p.get("rate_limits"), dict) else None
                    if rl and not quota_done:
                        quota_done = True
                        _quota(rl, sig, may_limit=not assistant_seen)
                    if info and not have_ctx:
                        last = info.get("last_token_usage")
                        total = last.get("total_tokens") if isinstance(last, dict) else None
                        if isinstance(total, int) and not isinstance(total, bool):
                            sig.context_tokens, have_ctx = total, True
                            w = info.get("model_context_window")
                            window = w if isinstance(w, int) and w > 0 else None
                elif ptype == "task_complete":
                    msg = p.get("last_agent_message")
                    if isinstance(msg, str) and fold(msg, 280):
                        complete_texts.add(fold(msg, 280))
                        col.add(Event("assistant", fold(msg, 280)))
                elif ptype == "error" and isinstance(p.get("message"), str):
                    text = fold(p["message"], 200)
                    col.add(Event("error", text))
                    if not assistant_seen and not sig.rate_limited and _LIMIT_MSG.search(text):
                        sig.rate_limited, sig.rate_limit_note = True, fold(text, 160)
            elif kind == "turn_context":
                if not out.model and isinstance(p.get("model"), str):
                    out.model = p["model"]
            elif kind == "response_item":
                _item(col, p, ptype, outputs, complete_texts)
                if ptype == "message" and p.get("role") == "assistant":
                    assistant_seen = True
            if col.full() and have_ctx:
                early = True
                break
    except OSError:
        pass
    if have_ctx:
        sig.context_window = _window_override() or window or DEFAULT_WINDOW
    out.events = col.events()
    out.bytes_scanned = stats.bytes_read
    out.truncated = stats.truncated and not early
    return out


def _item(col: Collector, p: dict, ptype: object, outputs: Dict[str, object], complete_texts: set) -> None:
    cid = p.get("call_id")
    if ptype == "message":
        parts = [c["text"] for c in p.get("content") or [] if isinstance(c, dict) and isinstance(c.get("text"), str)]
        if p.get("role") == "user":
            text = _user_text(parts)
            if text:
                col.add(Event("user", text))
        elif p.get("role") == "assistant":
            text = fold(" ".join(parts), 280)
            if text and text not in complete_texts:
                col.add(Event("assistant", text))
    elif ptype in ("function_call_output", "custom_tool_call_output"):
        if isinstance(cid, str):
            outputs[cid] = p.get("output")
    elif ptype == "function_call" and p.get("name") in SHELL_FUNCTIONS:
        try:
            args = json.loads(p.get("arguments") or "{}")
        except ValueError:
            return
        if isinstance(args, dict):
            cmd = _argv_command(args.get("command") if args.get("command") is not None else args.get("cmd"))
            if cmd:
                _command(col, cmd, outputs.get(cid))
    elif ptype == "custom_tool_call":
        text = p.get("input") if isinstance(p.get("input"), str) else ""
        if p.get("name") == "apply_patch":
            ok, detail = _outcome(outputs[cid]) if cid in outputs else (True, "")
            paths = _PATCH_FILE.findall(text)
            if ok is False or (cid in outputs and "verification failed" in _output_text(outputs[cid])):
                col.add(Event("error", fold("apply_patch: %s" % (detail or "failed"), 200)))
            else:
                for path in reversed(paths):
                    col.add(Event("edit", path))
        elif p.get("name") == "exec":
            for lit in reversed(_EXEC_CMD.findall(text)):
                cmd = _unquote(lit[1:-1].encode("utf-8"))
                if cmd:
                    _command(col, cmd, outputs.get(cid))


def _command(col: Collector, cmd: str, output: object) -> None:
    ok, detail = _outcome(output) if output is not None else (None, "")
    col.add(Event("command", fold(cmd, 200), ok, detail))
