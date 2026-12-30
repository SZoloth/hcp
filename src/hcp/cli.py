"""The `hcp` command line. Exit codes: 0 ok or nothing found, 1 finding, 2 bad usage, 3 a store or dependency failed."""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from typing import List, Optional, Tuple

from hcp import __version__, adapters, core, schema
from hcp.adapters import _common
from hcp.model import CRITICAL_PCT, WARN_PCT, safe_id
from hcp.scrub import Scrubber, privacy, protect

MIN_TOKENS = 220   # build() fits a 36-character session id from 208 tokens; 12 more for a longer harness name or counts
MAX_STDIN = 1 << 20
MAX_ERRORS_SHOWN = 20
MAX_JSON_ERRORS = 100
MAX_CANDIDATES = 5
CLIPBOARDS = (["pbcopy"], ["wl-copy"], ["xclip", "-selection", "clipboard"])

GUIDE = """\
hcp reads the session stores below, read-only: 0 LLM tokens.

hcp status [--all] [--json]        context %, headroom, quota, level
hcp checkpoint [SOURCE] [--out F]  <= 2000 tokens (--format md); SOURCE = harness|id|auto|FILE.json
hcp handoff [SOURCE] --to TARGET   prompt (--format prompt|json|cmd, --clipboard); targets: hcp handoff --help
hcp watch [--once]                 write .hcp/ on pressure
hcp inspect FILE|-                 validate
hcp schema                         JSON Schema

Stores: claude_code, codex, gemini, opencode, cursor, antigravity, devin, aider, cline, roo, pi.
Also --to: grok, amp, goose, copilot, droid, windsurf, any.
Flags: --cwd, --warn-pct 75, --active-hours 24, --names FILE, --privacy on. Env: HCP_CONTEXT_WINDOW, HCP_NAMES, HCP_PRIVACY.
Exit: 0 ok, 1 pressure or invalid checkpoint, 2 bad usage, 3 store failed.
"""


class NoSession(Exception):
    pass


class InvalidCheckpoint(Exception):
    pass


class StoreFailed(Exception):
    """Something outside the arguments failed: a session store value or an output path. Exit 3."""


class UsageError(Exception):
    pass


def _columns() -> int:
    """The terminal width the way `shutil.get_terminal_size` finds it, without importing shutil (3 ms)."""
    try:
        columns = int(os.environ["COLUMNS"])
    except (KeyError, ValueError):
        columns = 0
    if columns <= 0:
        try:
            columns = os.get_terminal_size(sys.__stdout__.fileno()).columns
        except (AttributeError, ValueError, OSError):
            columns = 0
    return columns if columns > 0 else 80


class _Formatter(argparse.HelpFormatter):
    """argparse builds a formatter for every argument it checks; without a width it imports shutil to ask."""

    def __init__(self, prog, indent_increment=2, max_help_position=24, width=None):
        super().__init__(prog, indent_increment, max_help_position, _columns() - 2 if width is None else width)


class _RawFormatter(_Formatter, argparse.RawDescriptionHelpFormatter):
    pass


class _Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        kwargs.setdefault("formatter_class", _Formatter)
        super().__init__(*args, **kwargs)

    epilog_from = None    # builds the epilog when help is printed; it loads every adapter

    def format_help(self):
        if self.epilog_from:
            self.epilog, self.formatter_class = self.epilog_from(), _RawFormatter
        return super().format_help()

    def error(self, message):
        sys.stderr.write("%s\nhcp: %s\nRun '%s --help' for usage.\n" % (self.format_usage().rstrip(), message, self.prog))
        raise SystemExit(2)


def _targets_help() -> str:
    """Every handoff target, its aliases, and what hcp can do with it."""
    from hcp import capabilities
    out = ["targets:"]
    for row in capabilities.matrix():
        names = ", ".join([row["target"]] + row["aliases"])
        out.append("  %-42s %s%s" % (names, row["capability"], ", answers once and exits" if row["mode"] == "one_shot" else ""))
    return "\n".join(out + ["read: hcp can continue from its sessions. launch: --format cmd prints a command that starts it.",
                            "paste: no such command, so hcp prints a prompt to paste. clipboard also copies it."])


def _build_parser() -> argparse.ArgumentParser:
    p = _Parser(prog="hcp", description="Zero-token pressure signals and portable checkpoints for coding harnesses.")
    p.add_argument("--version", action="version", version="hcp %s" % __version__)
    sub = p.add_subparsers(dest="cmd", metavar="COMMAND", parser_class=_Parser)
    sub.required = True

    def personal(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--privacy", choices=("on", "off"),
                        help="on hides emails, phone numbers and listed names; secrets always go (default: HCP_PRIVACY, else on with a names list, else off)")
        sp.add_argument("--names", metavar="FILE",
                        help='names to redact, one per line or JSON {"terms": []} (default: the file in HCP_NAMES)')

    def add(name: str, help: str, cwd: bool = True) -> argparse.ArgumentParser:
        sp = sub.add_parser(name, help=help, description=help)
        if cwd:
            sp.add_argument("--cwd", metavar="PATH", help="project directory (default: current directory)")
        return sp

    def thresholds(sp: argparse.ArgumentParser, active: bool = True) -> None:
        sp.add_argument("--warn-pct", type=float, default=WARN_PCT, metavar="N", help="warn at N%% context (default 75)")
        sp.add_argument("--critical-pct", type=float, default=CRITICAL_PCT, metavar="N",
                        help="critical at N%% context (default 90)")
        if active:
            sp.add_argument("--active-hours", type=float, default=core.ACTIVE_HOURS, metavar="N",
                            help="only sessions written in the last N hours count as pressure (default 24)")

    sp = add("status", "show context and quota pressure for the sessions of a project")
    thresholds(sp)
    sp.add_argument("--json", action="store_true", help='print {"sessions": [...]} instead of a table')
    sp.add_argument("--harness", metavar="NAME", help="only this harness: " + ", ".join(adapters.ADAPTERS))
    sp.add_argument("--all", action="store_true", help="every project, not only --cwd")
    sp.add_argument("--limit", type=int, default=20, metavar="N", help="show at most N sessions (default 20)")
    personal(sp)

    sp = add("checkpoint", "build a scrubbed checkpoint of a session (about %d tokens, %d at most)" % (schema.TARGET_TOKENS, schema.MAX_TOKENS))
    sp.add_argument("source", nargs="?", metavar="SOURCE", help="harness name, session id, checkpoint FILE.json or auto (default auto)")
    sp.add_argument("--max-tokens", type=int, default=schema.MAX_TOKENS, metavar="N",
                    help="stop at N tokens, %d-%d (default %d)" % (MIN_TOKENS, schema.MAX_TOKENS, schema.MAX_TOKENS))
    sp.add_argument("--format", choices=("json", "md"), default="json")
    sp.add_argument("--out", metavar="FILE", help="write here (atomically) instead of stdout")
    sp.add_argument("--transcript", metavar="FILE", help="read a generic JSONL transcript instead of a harness store")
    thresholds(sp, active=False)
    personal(sp)

    sp = add("manifest", "summarize a session and index its recent events for local replay")
    sp.add_argument("source", metavar="SOURCE", help="harness name, session id, or auto")
    personal(sp)

    sp = add("events", "pull scrubbed events from the same local session store")
    sp.add_argument("source", metavar="SOURCE", help="harness name, session id, or auto")
    selector = sp.add_mutually_exclusive_group()
    selector.add_argument("--range", metavar="A..B", help="inclusive one-based positions in the replay window")
    selector.add_argument("--file", metavar="PATH", help="events mentioning this path")
    selector.add_argument("--failures", action="store_true", help="only tool calls with a recorded failure")
    selector.add_argument("--fragment", metavar="POSITION", type=int, help="page through a single event field")
    sp.add_argument("--field", choices=("text", "detail", "tool"), help="field to read with --fragment")
    sp.add_argument("--offset", metavar="N", type=int, help="start at this character offset with --fragment")
    sp.add_argument("--details", action="store_true", help="include scrubbed tool output in the page")
    sp.add_argument("--snapshot", metavar="ID", help="require this manifest's snapshot id")
    sp.add_argument("--before", metavar="POSITION", type=int, help="only return positions older than this")
    personal(sp)

    sp = add("handoff", "print what continues a session in another harness")
    sp.add_argument("source", nargs="?", default="auto", metavar="SOURCE",
                    help="harness name, session id, checkpoint FILE.json or auto (default auto)")
    sp.add_argument("--to", required=True, metavar="TARGET", dest="target",
                    help="a name or alias from the list below")
    sp.epilog_from = _targets_help
    sp.add_argument("--from-session", metavar="ID", help="a specific session id of SOURCE")
    sp.add_argument("--max-tokens", type=int, default=schema.MAX_TOKENS, metavar="N")
    sp.add_argument("--format", choices=("prompt", "json", "cmd"), default="prompt")
    sp.add_argument("--clipboard", action="store_true", help="copy the prompt (pbcopy, wl-copy or xclip)")
    thresholds(sp, active=False)
    personal(sp)

    sp = add("watch", "write .hcp/latest.json and .hcp/HANDOFF.md while a session is under pressure")
    thresholds(sp)
    mode = sp.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="check once; exit 1 if a session is under pressure")
    mode.add_argument("--interval", type=float, default=5.0, metavar="SECONDS", help="poll period (default 5)")
    sp.add_argument("--for", type=float, dest="duration", metavar="SECONDS", help="stop after this long")
    personal(sp)

    sp = add("inspect", "validate a checkpoint file and show its token cost", cwd=False)
    sp.add_argument("file", metavar="FILE", help="checkpoint JSON, or - for stdin")
    sp.add_argument("--json", action="store_true", help='print {"valid", "errors", "tokens"} instead of text')

    add("schema", "print the checkpoint JSON Schema", cwd=False)
    add("guide", "print a short guide for agents", cwd=False)
    return p


def _out(text: str) -> None:
    try:
        sys.stdout.write(text)
    except UnicodeEncodeError:   # an ASCII or legacy code page; the write failed before any output
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stdout.write(text)


def _scrub(text: str) -> str:
    return Scrubber(home=os.path.expanduser("~"))(text)


def _err(text: str) -> None:
    try:
        sys.stderr.write(_scrub(text) + "\n")
    except Exception:
        pass


def _load_privacy(a: argparse.Namespace) -> None:
    """Apply --privacy and protect the names in --names or HCP_NAMES. A setting that cannot be used stops the run:
    going on would print what the user meant to hide."""
    privacy(True)
    protect(())
    if "names" not in vars(a):   # a command that prints no session text
        return
    listed = a.names is not None or bool(os.environ.get("HCP_NAMES", ""))
    setting = a.privacy or os.environ.get("HCP_PRIVACY", "") or ("on" if listed else "off")   # a list is a request to hide it
    if setting not in ("on", "off"):
        raise UsageError("HCP_PRIVACY: must be on or off")
    if setting == "off":
        if a.names is not None:
            raise UsageError("--names needs privacy on: drop --names, or pass --privacy on")
        privacy(False)
        return
    path = a.names if a.names is not None else os.environ.get("HCP_NAMES", "")
    source = "--names" if a.names is not None else "HCP_NAMES"
    if not path and a.names is None:
        return
    from hcp.names import NamesError, load
    path = os.path.expanduser(path)
    if not os.path.isfile(path):
        raise UsageError("%s: no such file: %s" % (source, path or '""'))
    try:
        protect(load(path))
    except NamesError as e:
        raise UsageError("%s: %s %s" % (source, path, e))
    except OSError as e:
        raise StoreFailed("%s: cannot read %s (%s)" % (source, path, e.strerror or type(e).__name__))


def _cwd(a: argparse.Namespace) -> str:
    """The project directory as an absolute path, symlinks left in. A harness may have stored the session
    under the spelling the user typed; discovery matches that and the resolved path."""
    raw = os.path.expanduser(a.cwd) if a.cwd else os.getcwd()
    cwd = os.path.realpath(raw) if ".." in raw.split(os.sep) else os.path.abspath(raw)   # `link/..` means the target's parent
    if not os.path.isdir(cwd):
        raise UsageError("--cwd %s is not a directory" % a.cwd)
    return cwd


def _thresholds(a: argparse.Namespace) -> None:
    if not (0 < a.warn_pct < a.critical_pct <= 100):
        raise UsageError("need 0 < --warn-pct < --critical-pct <= 100 (got %g and %g)" % (a.warn_pct, a.critical_pct))
    if "active_hours" in vars(a) and not a.active_hours > 0:
        raise UsageError("--active-hours must be greater than 0 (got %g)" % a.active_hours)


def _budget(n: int) -> None:
    if not MIN_TOKENS <= n <= schema.MAX_TOKENS:
        raise UsageError("--max-tokens must be between %d and %d (got %d)" % (MIN_TOKENS, schema.MAX_TOKENS, n))


def _human_tokens(n: Optional[int]) -> str:
    if n is None:
        return "-"
    return "%.0fk" % (n / 1000.0) if n >= 10000 else ("%.1fk" % (n / 1000.0) if n >= 1000 else str(n))


def _age(seconds: int) -> str:
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return "%d%s" % (seconds // size, unit)
    return "%ds" % seconds


def _table(rows: List[List[str]]) -> str:
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    return "".join("  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip() + "\n" for r in rows)


def _no_reader(name: str) -> str:
    """Why `name` cannot be read, when hcp can only hand work to it; "" for any other name."""
    from hcp import handoff
    target = handoff.target_name(name)
    if target is None or target == handoff.PASTE or adapters.get(target):
        return ""
    return "hcp has no adapter that reads %s sessions; it can only hand work to it (--to %s)" % (handoff.label(target), target)


def _looked_in() -> str:
    """Each store with whether it exists, so an empty status says where hcp looked."""
    stores = [(mod.NAME, mod.root()) for mod in adapters.ADAPTERS.values()]
    return "".join("  %-12s %s%s\n" % (name, path, "" if os.path.exists(path) else " (not found)") for name, path in stores)


def _project(cwd: str, width: int = 40) -> str:
    """The end of a project's path, which is the part that tells two apart."""
    return (cwd if len(cwd) <= width else "…" + cwd[1 - width:]) or "-"


def cmd_status(a: argparse.Namespace) -> int:
    from hcp import capabilities
    _thresholds(a)
    if a.limit < 1:
        raise UsageError("--limit must be at least 1")
    if a.harness and not adapters.get(a.harness):
        raise UsageError(_no_reader(a.harness) or "unknown harness %r; valid: %s" % (a.harness, ", ".join(adapters.ADAPTERS)))
    cwd = None if a.all else _cwd(a)
    errors: List[str] = []
    refs = core.sessions(cwd, a.harness, a.limit, errors)
    for e in errors:
        _err("hcp: store failed: " + e)
    rows = core.status_rows(refs, a.warn_pct, a.critical_pct, a.active_hours)
    tiers = {name: capabilities.tier(name) for name in {r["harness"] for r in rows}}
    errors += _common.PROBLEMS
    if a.json:
        doc = {"sessions": [dict(r, capability=tiers[r["harness"]]) for r in rows]}
        if errors:
            doc["errors"] = [_scrub(e) for e in errors]
        _out(core.dump_json(doc))
    elif not rows:
        _out(_scrub("no sessions found%s\nlooked in:\n%s" % ("" if a.all else " for %s (try --all)" % cwd, _looked_in())))
    else:
        head = ["HARNESS", "SESSION"] + ["PROJECT"] * a.all + ["AGE", "MODEL", "CONTEXT", "HEADROOM", "QUOTA", "LEVEL", "NOTE"]
        body = [[r["harness"], r["session_id"][:8]] + [_project(r["cwd"])] * a.all + [_age(r["age_s"]), r["model"][:24] or "-",
                 "%.0f%%" % r["context_pct"] if r["context_pct"] is not None else "-",
                 _human_tokens(r["headroom_tokens"]),
                 "%.0f%%" % r["quota_used_pct"] if r["quota_used_pct"] is not None else "-",
                 r["level"] + (" (stale)" if r["stale"] else ""), r["note"][:48]] for r in rows]
        blind = sorted({r["harness"] for r in rows if r["quota_used_pct"] is None and not r["rate_limited"]})
        paste = sorted(name for name, tier in tiers.items() if tier == capabilities.READ_PASTE)
        _out(_table([head] + body) + ("quota unknown for %s: LEVEL covers context only\n" % ", ".join(blind) if blind else "")
             + ("no launch command for %s: a handoff to it is a prompt to paste\n" % ", ".join(paste) if paste else ""))
    if errors and not rows:
        return 3
    return 1 if any(core.is_pressure(r) for r in rows) else 0


def _find_session(source: Optional[str], cwd: str, needed: bool = False, want: Optional[dict] = None):
    """(session, its directory). With none to be found, `auto` gives (None, cwd) for a git-only checkpoint, unless one is `needed`."""
    ref = core.resolve(source, cwd)
    named = adapters.get(source or "")
    unread = [p for p in _common.PROBLEMS if not named or p.startswith(named.NAME + ":")]
    if ref is None:
        if unread:
            raise StoreFailed("no session found, and a store could not be read (%s)" % "; ".join(unread))
        if source and _no_reader(source):
            raise UsageError(_no_reader(source))
        if source and source.lower() != "auto":
            what = "%s session for %s" % (source, cwd) if adapters.get(source) else "session with id %s" % source
            raise NoSession("no %s; run 'hcp status --all' to list sessions" % what)
        if needed:
            raise NoSession("no session found for %s, so there is nothing to hand off; run 'hcp status --all' to list sessions" % cwd)
        if not core.repo_root(cwd):
            raise NoSession("no session and no git repo at %s; run 'hcp status --all' to list sessions" % cwd)
        _err("hcp: no session found for %s; emitting a git-only checkpoint" % cwd)
        return None, os.path.realpath(cwd)
    session = adapters.get(ref.harness).load(ref, want=want)
    unread = [p for p in _common.PROBLEMS if p.startswith(ref.harness + ":")]
    if unread and not session.events:
        raise StoreFailed("cannot read session %s (%s)" % (ref.session_id, "; ".join(unread)))
    session.signals = core.live_signals(session.signals, ref.mtime, time.time())   # same expiry rule as status
    return session, (ref.cwd if ref.cwd and os.path.isdir(ref.cwd) else os.path.realpath(cwd))


def cmd_replay(a: argparse.Namespace) -> int:
    from hcp import replay
    from hcp.model import REPLAY_WANT

    if a.cmd == "events":
        try:
            selection = replay.parse_range(a.range)
            if a.before is not None and (selection or a.before < 1):
                raise ValueError("--before must be positive and cannot be used with --range")
            if a.fragment is None and (a.field is not None or a.offset is not None):
                raise ValueError("--field and --offset require --fragment")
            if a.fragment is not None and (a.fragment < 1 or (a.offset or 0) < 0 or a.before is not None or a.details):
                raise ValueError("--fragment needs a positive position and nonnegative offset, with no --before or --details")
            if a.file is not None and (not a.file.strip() or len(a.file) > 4096):
                raise ValueError("--file must be a nonempty path of at most 4096 characters")
        except ValueError as e:
            raise UsageError(str(e))
    session, where = _find_session(a.source, _cwd(a), needed=True, want=REPLAY_WANT)
    view = replay.View(session)
    if a.cmd == "manifest":
        _out(replay.dumps(view.manifest(where)))
        return 0
    if a.snapshot is not None and a.snapshot != view.snapshot:
        raise NoSession("the replay window or privacy settings changed; refresh the manifest with the same privacy options")
    end = selection[1] if selection else a.fragment
    if end is not None and end > len(view.rows):
        raise NoSession("the request is outside positions 1..%d" % len(view.rows) if view.rows else "the replay window is empty")
    if a.fragment is not None:
        try:
            fragment = view.fragment(a.fragment, a.field or "text", a.offset or 0)
        except ValueError as e:
            raise UsageError(str(e))
        _out(replay.dumps(fragment))
        return 0
    _out(replay.dumps(view.page(selection, a.file, a.failures, a.before, where, a.details)))
    return 0


def _exported(path: str, max_tokens: int) -> dict:
    """The checkpoint in `path` (or stdin for "-"), which a harness or another machine exported."""
    from hcp import envelope, validate
    obj, errs = _read_json(path)
    errs = errs or validate.errors(obj)
    if errs:
        raise InvalidCheckpoint("%s is not a valid checkpoint: %s" % (path, errs[0][:200]))
    try:
        return envelope.adopt(obj, max_tokens)
    except envelope.SkeletonTooLarge as e:
        raise InvalidCheckpoint("%s does not fit %d tokens (%s)" % (path, max_tokens, e))


def _is_exported(source: Optional[str]) -> bool:
    return bool(source and (source == "-" or source.lower().endswith(".json")))


def _checkpoint(a: argparse.Namespace, source: Optional[str], cwd: str, transcript: Optional[str] = None, needed: bool = False) -> dict:
    from hcp import envelope
    from hcp.adapters import generic
    max_tokens = a.max_tokens
    if _is_exported(source):
        return _exported(source, max_tokens)
    if transcript:
        if not os.path.isfile(transcript):
            raise UsageError("--transcript %s is not a file" % transcript)
        session, where = generic.load_file(transcript), os.path.realpath(cwd)
    else:
        session, where = _find_session(source, cwd, needed)
    try:
        return envelope.build(session, where, max_tokens=max_tokens, warn_pct=a.warn_pct, critical_pct=a.critical_pct)
    except envelope.SkeletonTooLarge as e:
        if max_tokens < MIN_TOKENS:
            raise UsageError("--max-tokens %d is too small: %s" % (max_tokens, e))
        raise StoreFailed("the session's own fields do not fit %d tokens (%s); a value in its store is oversized" % (max_tokens, e))


def cmd_checkpoint(a: argparse.Namespace) -> int:
    from hcp import envelope, tokens
    _budget(a.max_tokens)
    _thresholds(a)
    if a.transcript and a.source:
        raise UsageError("give SOURCE or --transcript, not both")
    cp = _checkpoint(a, a.source, _cwd(a), a.transcript)
    text = (core.dump_json(cp) if a.format == "json"
            else envelope.render_md(cp, exported=_is_exported(a.source)).rstrip("\n") + "\n")
    if a.out:
        core.write_atomic(a.out, text)
        _out(_scrub("wrote %s (%d tokens)\n" % (a.out, tokens.count_json(cp))))
    else:
        _out(text)
    return 0


def _copy(text: str) -> bool:
    import shutil
    import subprocess
    for argv in CLIPBOARDS:
        exe = shutil.which(argv[0])
        if exe:
            try:
                return subprocess.run([exe] + argv[1:], input=text.encode("utf-8"), timeout=5,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
            except (OSError, subprocess.SubprocessError):
                return False
    return False


def _check_source(source: str, from_session: str, cwd: str) -> None:
    """With --from-session, SOURCE must be auto, the harness of that session, or that session itself."""
    key = source.strip()
    if key.lower() == "auto":
        return
    ref = core.resolve(from_session, cwd)
    if ref is None:
        return
    mod = adapters.get(key)
    if mod is not None:
        if mod.NAME != ref.harness:
            raise UsageError("--from-session %s is a %s session, not %s" % (from_session, ref.harness, mod.NAME))
        return
    named = core.resolve(key, cwd)
    if named is None:
        raise UsageError("SOURCE %r is not a harness name (%s), a session id or auto" % (source, ", ".join(adapters.ADAPTERS)))
    if (named.harness, named.session_id) != (ref.harness, ref.session_id):
        raise UsageError("--from-session %s is not the session SOURCE %r names" % (from_session, source))


def cmd_handoff(a: argparse.Namespace) -> int:
    from hcp import capabilities, handoff, tokens
    _budget(a.max_tokens)
    target = handoff.target_name(a.target)
    if target is None:
        raise UsageError("unknown target %r; valid targets: %s. For any other tool use --to any, which prints a prompt to paste. "
                         "'hcp handoff --help' lists aliases and what each target can do." % (a.target, ", ".join(handoff.TARGETS)))
    if a.format == "cmd" and not handoff.launch(target, "x"):
        raise UsageError("--to %s has no launch command; use --format prompt and paste it, or name a target that has one: %s"
                         % (a.target, ", ".join(t for t in handoff.TARGETS if handoff.launch(t, "x"))))
    clipboard = a.clipboard or a.target.strip().lower() == "clipboard"
    _thresholds(a)
    cwd = _cwd(a)
    if a.from_session:
        _check_source(a.source, a.from_session, cwd)
    src = a.from_session or a.source
    cp = _checkpoint(a, src, cwd, needed=True)
    text = handoff.prompt(cp, exported=_is_exported(src))
    argv = handoff.launch(target, text)
    if a.format == "prompt":
        out = text + "\n"
    elif a.format == "cmd":
        out = handoff.shell(argv) + "\n"
    else:
        doc = {"checkpoint": cp, "target": target, "capability": capabilities.tier(target), "launch_mode": capabilities.mode(target)}
        doc.update({"argv": argv} if argv else {"prompt": text})
        if cp["source_harness"] == target and adapters.get(target) and safe_id(cp["session_id"]):
            resume = handoff.resume(target, cp["session_id"])
            if resume:
                doc["resume_argv"] = resume
        out = core.dump_json(doc)
    if not clipboard:
        _out(out)
        return 0
    if _copy(text):
        name = "" if target == handoff.PASTE else handoff.label(target) + " "
        _out("copied the %shandoff prompt to the clipboard (%d tokens)\n" % (name, tokens.count(text)))
        return 0
    _out(out)
    _err("hcp: no clipboard tool found (pbcopy, wl-copy or xclip) or it failed; printed to stdout instead")
    return 3


def cmd_watch(a: argparse.Namespace) -> int:
    from hcp import watch
    _thresholds(a)
    if not math.isfinite(a.interval) or not math.isfinite(a.duration or 0):
        raise UsageError("--interval and --for must be finite numbers")
    if a.interval <= 0:
        raise UsageError("--interval must be greater than 0")
    if a.duration is not None and a.duration < 0:
        raise UsageError("--for must be 0 or more")

    def emit(line: str) -> None:
        _out(line + "\n")
        sys.stdout.flush()

    try:
        return watch.run(_cwd(a), a.warn_pct, a.critical_pct, a.once, a.interval, a.duration, emit,
                         active_hours=a.active_hours)
    except core.UnsafePath as e:
        raise StoreFailed("refusing to write: %s" % e)


def _read_stdin() -> Optional[bytes]:
    if sys.stdin is None:
        return None
    try:
        return sys.stdin.buffer.read(MAX_STDIN + 1)
    except (OSError, ValueError):
        return None


def _bad_constant(name: str) -> None:
    raise ValueError("%s is not JSON" % name)


def _finite(text: str) -> float:
    value = float(text)
    return value if math.isfinite(value) else _bad_constant(text)


def _read_json(path: str) -> Tuple[object, List[str]]:
    """(parsed value, errors) of a file, or stdin for "-". One of the two is empty."""
    if path == "-":
        raw = _read_stdin()
        if raw is None:
            raise UsageError("no stdin to read; pass FILE instead of -")
    else:
        try:
            with open(path, "rb") as f:
                raw = f.read(MAX_STDIN + 1)
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
            raise UsageError("%s is not a file; give a checkpoint JSON file or -" % path)
        except OSError as e:
            raise StoreFailed("cannot read %s: %s" % (path, e.strerror or e))
    if len(raw) > MAX_STDIN:
        return None, ["input is larger than %d bytes" % MAX_STDIN]
    try:
        return json.loads(raw.decode("utf-8"), parse_constant=_bad_constant, parse_float=_finite), []
    except (UnicodeDecodeError, ValueError, RecursionError) as e:
        return None, ["not JSON (%s)" % (str(e)[:80] or type(e).__name__)]


def cmd_inspect(a: argparse.Namespace) -> int:
    from hcp import tokens, validate
    obj, errs = _read_json(a.file)
    if errs:
        return _inspect_report(a, errs, 0, [], False, "invalid: " + errs[0])
    errs = validate.errors(obj)
    fields = validate.breakdown(obj) if isinstance(obj, dict) else []
    head = "valid" if not errs else "invalid: %d error%s" % (len(errs), "" if len(errs) == 1 else "s")
    return _inspect_report(a, errs, tokens.count_json(obj), fields, True, head)


def _inspect_report(a: argparse.Namespace, errs: List[str], total: int, fields: List[tuple], parsed: bool, head: str) -> int:
    over = total > schema.MAX_TOKENS
    if a.json:
        doc = {"valid": not errs, "errors": [e[:200] for e in errs[:MAX_JSON_ERRORS]],
               "tokens": {"total": total, "target": schema.TARGET_TOKENS, "limit": schema.MAX_TOKENS, "fields": dict(fields)}}
        _out(core.dump_json(doc))
        return 1 if errs or over else 0
    if not parsed:
        _out(head + "\n")
        return 1
    lines = [head]
    lines += ["  " + e[:200] for e in errs[:MAX_ERRORS_SHOWN]]
    if len(errs) > MAX_ERRORS_SHOWN:
        lines.append("  ... %d more" % (len(errs) - MAX_ERRORS_SHOWN))
    lines += ["%-28s %5d" % (k[:28], n) for k, n in fields]
    lines.append("total %d / %d tokens, aim %d%s" % (total, schema.MAX_TOKENS, schema.TARGET_TOKENS, " (over budget)" if over else ""))
    _out("\n".join(lines) + "\n")
    return 1 if errs or over else 0


def cmd_schema(a: argparse.Namespace) -> int:
    _out(json.dumps(schema.SCHEMA, indent=2) + "\n")
    return 0


def cmd_guide(a: argparse.Namespace) -> int:
    _out(GUIDE)
    return 0


COMMANDS = {"manifest": cmd_replay, "events": cmd_replay, "status": cmd_status, "checkpoint": cmd_checkpoint, "handoff": cmd_handoff, "watch": cmd_watch,
            "inspect": cmd_inspect, "schema": cmd_schema, "guide": cmd_guide}


BARE = """\
hcp hands a coding session to another agent when the first one hits its limit.

  hcp status              which sessions of this project are near a limit
  hcp handoff --to codex  a prompt that continues the newest one in Codex

Run 'hcp --help' for every command.
"""


def _run(argv: Optional[List[str]]) -> int:
    if not (sys.argv[1:] if argv is None else argv):
        sys.stderr.write(BARE)
        return 2
    a = _build_parser().parse_args(argv)
    _common.PROBLEMS.clear()
    try:
        _load_privacy(a)
        code = COMMANDS[a.cmd](a)
        for p in _common.PROBLEMS:
            _err("hcp: cannot read a store: " + p)
        return code
    except UsageError as e:
        _err("hcp %s: %s\nRun 'hcp %s --help' for usage." % (a.cmd, e, a.cmd))
        return 2
    except (NoSession, InvalidCheckpoint) as e:
        _err("hcp %s: %s" % (a.cmd, e))
        return 1
    except core.AmbiguousSession as e:
        shown = "\n".join("  %s %s" % (r.harness, r.session_id) for r in e.candidates[:MAX_CANDIDATES])
        more = "\n  ... %d more" % (len(e.candidates) - MAX_CANDIDATES) if len(e.candidates) > MAX_CANDIDATES else ""
        _err("hcp %s: %s\n%s%s\nGive more of the id." % (a.cmd, e, shown, more))
        return 2
    except StoreFailed as e:
        _err("hcp %s: %s" % (a.cmd, e))
        return 3


def _quiet_stdout() -> None:
    try:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    except Exception:
        pass


def main(argv: Optional[List[str]] = None) -> int:
    try:
        try:
            code = _run(argv)
        except SystemExit as e:
            code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
        if sys.stdout is not None:
            sys.stdout.flush()
        return code
    except BrokenPipeError:
        _quiet_stdout()
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception as e:
        _err("hcp: failed: %s: %s" % (type(e).__name__, e))
        return 3
