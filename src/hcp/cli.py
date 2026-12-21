"""The `hcp` command line. Exit codes: 0 ok or nothing found, 1 finding, 2 bad usage, 3 a store or dependency failed."""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import List, Optional

from hcp import __version__, adapters, core, schema
from hcp.model import CRITICAL_PCT, WARN_PCT
from hcp.scrub import Scrubber

MIN_TOKENS = 220   # build() fits a 36-character session id from 200 tokens; 20 more for a longer harness name or counts
MAX_STDIN = 1 << 20
MAX_ERRORS_SHOWN = 20
MAX_JSON_ERRORS = 100
MAX_CANDIDATES = 5
CLIPBOARDS = (["pbcopy"], ["wl-copy"], ["xclip", "-selection", "clipboard"])

GUIDE = """\
hcp reads Claude Code, Codex, Gemini CLI and OpenCode stores, read-only.
0 LLM tokens, no network, no hooks, no store writes.

hcp status [--all] [--json]        context %, headroom, level per session
hcp checkpoint [SOURCE] [--out F]  scrubbed checkpoint, <= 500 tokens (--format md); SOURCE = harness|id|auto
hcp handoff SOURCE --to TARGET     resume prompt (--format prompt|json|cmd, --clipboard)
hcp watch [--once]                 write .hcp/ handoff files under pressure
hcp inspect FILE|-                 validate a checkpoint, count tokens
hcp schema                         the checkpoint JSON Schema

Harnesses: claude_code, codex, gemini, opencode. Flags: --cwd, --warn-pct 75, --critical-pct 90, --active-hours 24.
Exit: 0 ok, 1 pressure or invalid checkpoint, 2 bad usage, 3 store failed.
Env: CLAUDE_CONFIG_DIR, CODEX_HOME, GEMINI_CLI_HOME, OPENCODE_DATA_DIR, HCP_CONTEXT_WINDOW.
"""


class NoSession(Exception):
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


class _Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        kwargs.setdefault("formatter_class", _Formatter)
        super().__init__(*args, **kwargs)

    def error(self, message):
        sys.stderr.write("%s\nhcp: %s\nRun '%s --help' for usage.\n" % (self.format_usage().rstrip(), message, self.prog))
        raise SystemExit(2)


def _build_parser() -> argparse.ArgumentParser:
    p = _Parser(prog="hcp", description="Zero-token pressure signals and portable checkpoints for coding harnesses.")
    p.add_argument("--version", action="version", version="hcp %s" % __version__)
    sub = p.add_subparsers(dest="cmd", metavar="COMMAND", parser_class=_Parser)
    sub.required = True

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

    sp = add("checkpoint", "build a scrubbed checkpoint of a session (at most 500 tokens)")
    sp.add_argument("source", nargs="?", metavar="SOURCE", help="harness name, session id or auto (default auto)")
    sp.add_argument("--max-tokens", type=int, default=schema.DEFAULT_TOKENS, metavar="N",
                    help="token budget, %d-%d (default %d)" % (MIN_TOKENS, schema.MAX_TOKENS, schema.DEFAULT_TOKENS))
    sp.add_argument("--format", choices=("json", "md"), default="json")
    sp.add_argument("--out", metavar="FILE", help="write here (atomically) instead of stdout")
    sp.add_argument("--transcript", metavar="FILE", help="read a generic JSONL transcript instead of a harness store")
    thresholds(sp, active=False)

    sp = add("handoff", "print what continues a session in another harness")
    sp.add_argument("source", metavar="SOURCE", help="harness name, session id or auto")
    sp.add_argument("--to", required=True, metavar="TARGET", dest="target", help="one of: " + ", ".join(adapters.ADAPTERS))
    sp.add_argument("--from-session", metavar="ID", help="a specific session id of SOURCE")
    sp.add_argument("--max-tokens", type=int, default=schema.DEFAULT_TOKENS, metavar="N")
    sp.add_argument("--format", choices=("prompt", "json", "cmd"), default="prompt")
    sp.add_argument("--clipboard", action="store_true", help="copy the prompt (pbcopy, wl-copy or xclip)")
    thresholds(sp, active=False)

    sp = add("watch", "write .hcp/latest.json and .hcp/HANDOFF.md while a session is under pressure")
    thresholds(sp)
    mode = sp.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="check once; exit 1 if a session is under pressure")
    mode.add_argument("--interval", type=float, default=5.0, metavar="SECONDS", help="poll period (default 5)")
    sp.add_argument("--for", type=float, dest="duration", metavar="SECONDS", help="stop after this long")

    sp = add("inspect", "validate a checkpoint file and show its token cost", cwd=False)
    sp.add_argument("file", metavar="FILE", help="checkpoint JSON, or - for stdin")
    sp.add_argument("--json", action="store_true", help='print {"valid", "errors", "tokens"} instead of text')

    add("schema", "print the checkpoint JSON Schema", cwd=False)
    add("guide", "print a short guide for agents", cwd=False)
    return p


def _out(text: str) -> None:
    sys.stdout.write(text)


def _scrub(text: str) -> str:
    return Scrubber(home=os.path.expanduser("~"))(text)


def _err(text: str) -> None:
    try:
        sys.stderr.write(_scrub(text) + "\n")
    except Exception:
        pass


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


def cmd_status(a: argparse.Namespace) -> int:
    _thresholds(a)
    if a.limit < 1:
        raise UsageError("--limit must be at least 1")
    if a.harness and not adapters.get(a.harness):
        raise UsageError("unknown harness %r; valid: %s" % (a.harness, ", ".join(adapters.ADAPTERS)))
    cwd = None if a.all else _cwd(a)
    errors: List[str] = []
    refs = core.sessions(cwd, a.harness, a.limit, errors)
    for e in errors:
        _err("hcp: store failed: " + e)
    rows = core.status_rows(refs, a.warn_pct, a.critical_pct, a.active_hours)
    if a.json:
        _out(core.dump_json({"sessions": rows}))
    elif not rows:
        _out(_scrub("no sessions found%s\n" % ("" if a.all else " for %s (try --all)" % cwd)))
    else:
        head = ["HARNESS", "SESSION", "AGE", "MODEL", "CONTEXT", "HEADROOM", "LEVEL", "NOTE"]
        body = [[r["harness"], r["session_id"][:8], _age(r["age_s"]), r["model"][:24] or "-",
                 "%.0f%%" % r["context_pct"] if r["context_pct"] is not None else "-",
                 _human_tokens(r["headroom_tokens"]),
                 r["level"] + (" (stale)" if r["stale"] else ""), r["note"][:48]] for r in rows]
        _out(_table([head] + body))
    if errors and not rows:
        return 3
    return 1 if any(core.is_pressure(r) for r in rows) else 0


def _find_session(source: Optional[str], cwd: str):
    ref = core.resolve(source, cwd)
    if ref is None:
        if source and source.lower() != "auto":
            what = "%s session for %s" % (source, cwd) if adapters.get(source) else "session with id %s" % source
            raise NoSession("no %s; run 'hcp status --all' to list sessions" % what)
        _err("hcp: no session found for %s; emitting a git-only checkpoint" % cwd)
        return None, os.path.realpath(cwd)
    session = adapters.get(ref.harness).load(ref)
    session.signals = core.live_signals(session.signals, ref.mtime, time.time())   # same expiry rule as status
    return session, (ref.cwd if ref.cwd and os.path.isdir(ref.cwd) else os.path.realpath(cwd))


def _checkpoint(a: argparse.Namespace, source: Optional[str], cwd: str, transcript: Optional[str] = None) -> dict:
    from hcp import envelope
    from hcp.adapters import generic
    max_tokens = a.max_tokens
    if transcript:
        if not os.path.isfile(transcript):
            raise UsageError("--transcript %s is not a file" % transcript)
        session, where = generic.load_file(transcript), os.path.realpath(cwd)
    else:
        session, where = _find_session(source, cwd)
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
    text = core.dump_json(cp) if a.format == "json" else envelope.render_md(cp).rstrip("\n") + "\n"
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
    from hcp import handoff, tokens
    _budget(a.max_tokens)
    target = handoff.target_name(a.target)
    if target is None:
        raise UsageError("unknown target %r; valid targets: %s" % (a.target, ", ".join(adapters.ADAPTERS)))
    _thresholds(a)
    cwd = _cwd(a)
    if a.from_session:
        _check_source(a.source, a.from_session, cwd)
    cp = _checkpoint(a, a.from_session or a.source, cwd)
    text = handoff.prompt(cp)
    argv = handoff.launch(target, text)
    if a.format == "prompt":
        out = text + "\n"
    elif a.format == "cmd":
        out = handoff.shell(argv) + "\n"
    else:
        doc = {"checkpoint": cp, "target": target, "argv": argv}
        if cp["source_harness"] == target and cp["session_id"]:
            doc["resume_argv"] = handoff.resume(target, cp["session_id"])
        out = core.dump_json(doc)
    if not a.clipboard:
        _out(out)
        return 0
    if _copy(text):
        _out("copied the %s handoff prompt to the clipboard (%d tokens)\n" % (handoff.label(target), tokens.count(text)))
        return 0
    _out(out)
    _err("hcp: no clipboard tool found (pbcopy, wl-copy or xclip) or it failed; printed to stdout instead")
    return 3


def cmd_watch(a: argparse.Namespace) -> int:
    from hcp import watch
    _thresholds(a)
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


def cmd_inspect(a: argparse.Namespace) -> int:
    from hcp import tokens, validate
    if a.file == "-":
        raw = _read_stdin()
        if raw is None:
            raise UsageError("no stdin to read; pass FILE instead of -")
    else:
        try:
            with open(a.file, "rb") as f:
                raw = f.read(MAX_STDIN + 1)
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
            raise UsageError("%s is not a file; usage: hcp inspect FILE|-" % a.file)
        except OSError as e:
            _err("hcp: cannot read %s: %s" % (a.file, e.strerror or e))
            return 3
    obj: object = None
    errs: List[str] = []
    if len(raw) > MAX_STDIN:
        errs = ["input is larger than %d bytes" % MAX_STDIN]
    else:
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError) as e:
            errs = ["not JSON (%s)" % (str(e)[:80] or type(e).__name__)]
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
               "tokens": {"total": total, "limit": schema.MAX_TOKENS, "fields": dict(fields)}}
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
    lines.append("total %d / %d tokens%s" % (total, schema.MAX_TOKENS, " (over budget)" if over else ""))
    _out("\n".join(lines) + "\n")
    return 1 if errs or over else 0


def cmd_schema(a: argparse.Namespace) -> int:
    _out(json.dumps(schema.SCHEMA, indent=2) + "\n")
    return 0


def cmd_guide(a: argparse.Namespace) -> int:
    _out(GUIDE)
    return 0


COMMANDS = {"status": cmd_status, "checkpoint": cmd_checkpoint, "handoff": cmd_handoff, "watch": cmd_watch,
            "inspect": cmd_inspect, "schema": cmd_schema, "guide": cmd_guide}


def _run(argv: Optional[List[str]]) -> int:
    a = _build_parser().parse_args(argv)
    try:
        return COMMANDS[a.cmd](a)
    except UsageError as e:
        _err("hcp %s: %s\nRun 'hcp %s --help' for usage." % (a.cmd, e, a.cmd))
        return 2
    except NoSession as e:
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
