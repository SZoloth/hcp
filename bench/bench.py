"""Latency of hcp on synthetic Claude Code transcripts of 1, 10 and 50 MB.

Usage: python3 bench/bench.py [--sizes 1,10,50] [--runs 7] [--json] [--breakdown] [--src DIR]

Four transcript profiles, each written once per size into a temp store:
  long      a realistic loop of turns: a user ask, an assistant reply, a shell call with a
            2-20 KB result, and an edit. The scan stops when it has as much of the user's text as a checkpoint can carry.
  bloated   the same conversation, then 30% of the file in attachment-like lines at EOF,
            a quarter of them over 1 MiB (skipped unparsed).
  sparse    the worst case: one user ask at the start, then only tool traffic. The scan
            cannot fill its window and reads to the 32 MiB budget.
  few       one user ask at the start, then the loop of `long` without the asks: what an agent left to
            work alone writes. The scan soon has the agent's messages and reads on for the user's.

For each it reports, as median [min-max] over --runs:
  status_ms       in-process adapter load with want={} (what `hcp status` does per session)
  checkpoint_ms   in-process load + envelope build (what `hcp checkpoint` does)
  cli_status_ms   wall clock of `python3 -m hcp status --json` (includes interpreter start)
  cli_cp_ms       wall clock of `python3 -m hcp checkpoint claude_code`
  scanned_mb      bytes the checkpoint scan read

--breakdown adds, for the first size's `long` profile, where a checkpoint and a cold `hcp status`
spend their time:
  scan_ms         adapter load (the transcript read)
  git_ms          gitinfo.snapshot of the working directory
  build_fit_ms    envelope.build with the git snapshot held fixed (assemble, scrub, fit)
  fit_ms          the share of build_fit_ms spent in the token-budget fit alone
  python_ms       `python3 -c pass`, the floor for any CLI
  import_ms       `python3 -c "import hcp.cli"` (interpreter start included)
  cli_status_ms   a cold `python3 -m hcp status --json`, one fresh process per run

--src DIR measures the hcp package under DIR instead of this checkout's src (for before/after runs).
"""
from __future__ import annotations

import argparse
import json
import os
import random
import statistics
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")
if "--src" in sys.argv:
    SRC = os.path.abspath(sys.argv[sys.argv.index("--src") + 1])
sys.path.insert(0, SRC)

from hcp import envelope, gitinfo  # noqa: E402
from hcp.adapters import claude_code  # noqa: E402

CWD = ""  # set in main(): a real git repo in the temp dir, so git and path work are measured as in use
SID = "0b8f2c1e-5d1a-4c3e-9f7a-2b6d8e4f1a90"
MB = 1 << 20


def make_repo(path: str) -> None:
    os.makedirs(path)
    env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_AUTHOR_NAME="a",
               GIT_AUTHOR_EMAIL="a@example.com", GIT_COMMITTER_NAME="a", GIT_COMMITTER_EMAIL="a@example.com")
    git = lambda *a: subprocess.run(["git", "-C", path, *a], env=env, check=True, capture_output=True)  # noqa: E731
    git("init", "-q", "-b", "main")
    with open(os.path.join(path, "app.py"), "w") as f:
        f.write("x = 1\n")
    git("add", "app.py")
    git("-c", "commit.gpgsign=false", "commit", "-q", "-m", "init")
    with open(os.path.join(path, "app.py"), "w") as f:
        f.write("x = 2\n")


class Writer:
    def __init__(self, f):
        self.f, self.n, self.size = f, 0, 0

    def rec(self, kind: str, message: dict, **extra) -> None:
        self.n += 1
        r = {"type": kind, "sessionId": SID, "cwd": CWD, "gitBranch": "main", "uuid": "u%d" % self.n,
             "timestamp": "2026-01-05T10:%02d:%02d.000Z" % (self.n // 60 % 60, self.n % 60), "message": message}
        r.update(extra)
        data = (json.dumps(r, separators=(",", ":")) + "\n").encode()
        self.f.write(data)
        self.size += len(data)

    def user(self, text: str) -> None:
        self.rec("user", {"role": "user", "content": text})

    def assistant(self, blocks: list, tokens: int = 90_000) -> None:
        self.rec("assistant", {"role": "assistant", "model": "claude-sonnet-4-5", "content": blocks,
                               "usage": {"input_tokens": 12, "cache_read_input_tokens": tokens,
                                         "cache_creation_input_tokens": 800, "output_tokens": 400}})

    def tool(self, rng: random.Random, i: int) -> None:
        tid = "toolu_%06d" % i
        self.assistant([{"type": "tool_use", "id": tid, "name": "Bash", "input": {"command": "pytest -q tests/test_%d.py" % i}}])
        out = ("collected %d items\n" % i) + ("." * rng.randint(2_000, 20_000))
        failed = i % 7 == 0
        self.rec("user", {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tid,
                                                       "content": ("Exit code 1\n" if failed else "") + out,
                                                       "is_error": failed}]})

    def edit(self, i: int) -> None:
        tid = "toolu_e%06d" % i
        self.assistant([{"type": "tool_use", "id": tid, "name": "Edit",
                         "input": {"file_path": CWD + "/src/mod_%d.py" % (i % 40), "old_string": "a", "new_string": "b"}}])
        self.rec("user", {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tid, "content": "ok"}]})


def write_profile(path: str, profile: str, size: int) -> None:
    rng = random.Random(size)
    with open(path, "wb") as f:
        w = Writer(f)
        target = int(size * 0.7) if profile == "bloated" else size
        i = 0
        if profile in ("sparse", "few"):
            w.user("Migrate every module to the new logging API and keep the tests green.")
        while w.size < target:
            i += 1
            if profile != "sparse":
                if profile != "few":
                    w.user("Step %d: fix the failing test in tests/test_%d.py and explain the root cause." % (i, i))
                w.assistant([{"type": "text", "text": "Looking at test %d. Next I'll run the suite." % i}])
            w.tool(rng, i)
            w.edit(i)
        if profile == "bloated":
            while w.size < size:
                n = 1_100_000 if rng.random() < 0.25 else rng.randint(50_000, 400_000)
                w.rec("attachment", {"role": "user", "content": "x" * n})


def timed(fn, runs: int):
    out = []
    result = None
    for _ in range(runs):
        t = time.perf_counter()
        result = fn()
        out.append((time.perf_counter() - t) * 1000)
    return out, result


def summary(samples):
    return {"median": round(statistics.median(samples), 1), "min": round(min(samples), 1), "max": round(max(samples), 1)}


def cli(env: dict, args: list):
    return lambda: subprocess.run([sys.executable, "-m", "hcp"] + args, env=env, cwd=CWD,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def breakdown(ref, env: dict, runs: int) -> dict:
    """Per-step medians (ms) for one transcript: where an in-process checkpoint and a cold `hcp status` go."""
    scan, sess = timed(lambda: claude_code.load(ref), runs)
    git, snap = timed(lambda: gitinfo.snapshot(CWD), runs)
    spent = []
    real_fit, real_snapshot = envelope._fit, gitinfo.snapshot

    def timed_fit(*args):
        t = time.perf_counter()
        try:
            return real_fit(*args)
        finally:
            spent.append((time.perf_counter() - t) * 1000)

    envelope._fit, gitinfo.snapshot = timed_fit, lambda cwd: {k: (list(v) if isinstance(v, list) else v) for k, v in snap.items()}
    try:
        build, _ = timed(lambda: envelope.build(sess, CWD), runs)
    finally:
        envelope._fit, gitinfo.snapshot = real_fit, real_snapshot
    run = lambda *argv: timed(lambda: subprocess.run([sys.executable] + list(argv), env=env, cwd=CWD,  # noqa: E731
                                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL), runs)[0]
    return {"scan_ms": summary(scan), "git_ms": summary(git), "build_fit_ms": summary(build), "fit_ms": summary(spent),
            "checkpoint_ms": summary([x + y + z for x, y, z in zip(scan, git, build)]),
            "python_ms": summary(run("-c", "pass")), "import_ms": summary(run("-c", "import hcp.cli")),
            "cli_status_ms": summary(run("-m", "hcp", "status", "--json", "--cwd", CWD))}


def main() -> int:
    p = argparse.ArgumentParser(description="hcp latency benchmark")
    p.add_argument("--sizes", default="1,10,50")
    p.add_argument("--runs", type=int, default=7)
    p.add_argument("--json", action="store_true")
    p.add_argument("--breakdown", action="store_true", help="also time each step of a checkpoint and a cold `hcp status`")
    p.add_argument("--src", metavar="DIR", help="measure the hcp package under DIR instead of this checkout's src")
    a = p.parse_args()
    global CWD
    rows = []
    with tempfile.TemporaryDirectory() as tmp:
        tmp = os.path.realpath(tmp)
        CWD = os.path.join(tmp, "code", "app")
        make_repo(CWD)
        cfg = os.path.join(tmp, ".claude")
        proj = os.path.join(cfg, "projects", claude_code.slug(CWD))
        os.makedirs(proj)
        os.environ.update({"HOME": tmp, "CLAUDE_CONFIG_DIR": cfg, "CODEX_HOME": os.path.join(tmp, ".codex"),
                           "GEMINI_CLI_HOME": tmp, "OPENCODE_DATA_DIR": os.path.join(tmp, "oc")})
        env = dict(os.environ, PYTHONPATH=SRC)
        steps = None
        for size_mb in [int(s) for s in a.sizes.split(",")]:
            for profile in ("long", "bloated", "sparse", "few"):
                path = os.path.join(proj, SID + ".jsonl")
                write_profile(path, profile, size_mb * MB)
                ref = claude_code.discover(CWD, 1)[0]
                st, _ = timed(lambda: claude_code.load(ref, want={}), a.runs)
                cp, (sess) = timed(lambda: claude_code.load(ref), a.runs)
                build, _ = timed(lambda: envelope.build(sess, CWD), a.runs)
                cps = [x + y for x, y in zip(cp, build)]
                cli_st, _ = timed(cli(env, ["status", "--json", "--cwd", CWD]), a.runs)
                cli_cp, _ = timed(cli(env, ["checkpoint", SID]), a.runs)
                rows.append({"size_mb": size_mb, "profile": profile, "file_mb": round(os.path.getsize(path) / MB, 1),
                             "scanned_mb": round(sess.bytes_scanned / MB, 2), "events": len(sess.events),
                             "status_ms": summary(st), "checkpoint_ms": summary(cps),
                             "cli_status_ms": summary(cli_st), "cli_cp_ms": summary(cli_cp)})
                if a.breakdown and steps is None and profile == "long":
                    steps = breakdown(ref, env, max(a.runs, 15))
                os.remove(path)
    if a.json:
        doc = {"python": sys.version.split()[0], "runs": a.runs, "rows": rows}
        if steps:
            doc["breakdown"] = steps
        print(json.dumps(doc, indent=2))
        return 0
    fmt = "{:>5} {:8} {:>8} {:>8}  {:>22} {:>22} {:>22} {:>22}"
    print("python %s, %d runs, median [min-max] ms" % (sys.version.split()[0], a.runs))
    print(fmt.format("MB", "profile", "scanMB", "events", "status (in-proc)", "checkpoint (in-proc)", "cli status", "cli checkpoint"))
    for r in rows:
        cell = lambda s: "%.1f [%.1f-%.1f]" % (s["median"], s["min"], s["max"])
        print(fmt.format(r["size_mb"], r["profile"], r["scanned_mb"], r["events"], cell(r["status_ms"]),
                         cell(r["checkpoint_ms"]), cell(r["cli_status_ms"]), cell(r["cli_cp_ms"])))
    if steps:
        print("\nbreakdown, first size, long profile, median [min-max] ms over %d runs" % max(a.runs, 15))
        for key, label in (("scan_ms", "transcript scan"), ("git_ms", "git snapshot"), ("build_fit_ms", "envelope build + fit (git held fixed)"),
                           ("fit_ms", "  of which scrubbing and fitting messages"), ("checkpoint_ms", "checkpoint, in-process (scan + git + build)"),
                           ("python_ms", "python3 -c pass"), ("import_ms", "python3 -c 'import hcp.cli'"),
                           ("cli_status_ms", "cold `hcp status --json`")):
            s = steps[key]
            print("  %-46s %6.1f [%.1f-%.1f]" % (label, s["median"], s["min"], s["max"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
