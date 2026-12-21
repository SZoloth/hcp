"""Ground-truth eval: how much of what a resuming agent cannot get from git survives in the envelope.

Usage: python3 bench/eval_continuity.py [--json] [--case ID] [--cases FILE]

Each case in tests/data/continuity_eval.json is a list of harness-neutral turns plus what the
envelope should carry: the session's original ask (goal), its dead ends, its open blockers and
suspicions, and the next action. For each case this script builds a sandbox HOME with that
harness's store and a small git repo, renders the turns natively (tests/fixtures/transcript.py),
then runs the real pipeline in-process: adapter discover, adapter load, envelope.build at 450
tokens. Scoring is keyword based and strict:

  goal          TP when every keyword is in the goal text, else FN (plus FP when a goal was emitted)
  dead_ends     each expected item must match its own `open_blockers` entry (TP) or it is FN
  open_blockers the same, matched after dead_ends; every emitted entry left unmatched is an FP,
                and also a forbid hit when it matches a `forbid` item
  next_action   TP when every keyword matches; else FN, plus FP when a next action was emitted

tests/data also holds continuity_dev.json (15 cases) and continuity_blind.json (20 cases), written by agents
that had not seen the extractor. BENCHMARKS.md says which rules were tuned on which file.

Cursor cases are skipped (and reported) until hcp.adapters.cursor and tests/fixtures/cursor.py exist.
The score depends only on the store contents, so it is the same on every run. Exit 1 when a case
crashes or an envelope exceeds the token budget, else 0.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Dict, Iterator, List, Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from hcp import adapters, envelope, tokens  # noqa: E402
from tests.fixtures import _git, sandbox_env  # noqa: E402
from tests.fixtures import transcript  # noqa: E402

CASES = ROOT / "tests" / "data" / "continuity_eval.json"
MAX_TOKENS = 450
MTIME = 1767607800.0          # 2026-01-05T10:10:00Z, so every store and path is the same on every run
FIELDS = ("goal", "dead_ends", "open_blockers", "next_action")
ENV_PREFIXES = ("HCP_", "CLAUDE_", "CODEX_", "GEMINI_", "OPENCODE_", "CURSOR_")


def load_cases(path: Path = CASES) -> List[dict]:
    return json.loads(Path(path).read_text(encoding="utf-8"))["cases"]


def session_id(case: dict) -> str:
    u = uuid.uuid5(uuid.NAMESPACE_URL, "hcp-eval/" + case["id"])
    return "ses_" + u.hex[:26] if case["harness"] == "opencode" else str(u)


def cursor_ready() -> bool:
    return transcript.cursor_writer() is not None and adapters.get("cursor") is not None


@contextlib.contextmanager
def sandbox(directory: str) -> Iterator[Dict[str, str]]:
    """os.environ pointed at a sandbox HOME and store roots for the duration, then restored."""
    saved = dict(os.environ)
    env = sandbox_env(directory)
    env.setdefault("CURSOR_DATA_DIR", str(Path(env["HOME"]) / ".cursor"))
    try:
        for key in list(os.environ):
            if key.startswith(ENV_PREFIXES) or key == "XDG_DATA_HOME":
                del os.environ[key]
        os.environ.update(env)
        yield env
    finally:
        os.environ.clear()
        os.environ.update(saved)


def make_repo(repo: Path, home: Path, dirty: List[str]) -> None:
    """A one-commit repo holding every `dirty` file, each then modified in the working tree."""
    repo.mkdir(parents=True)
    (repo / "README.md").write_text("# app\n")
    for rel in dirty:
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text("original %s\n" % rel)
    _git(repo, home, "init", "-q", "-b", "main")
    _git(repo, home, "add", "-A")
    _git(repo, home, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "initial commit")
    for rel in dirty:
        with open(repo / rel, "a") as f:
            f.write("changed\n")


def checkpoint(case: dict) -> dict:
    """The envelope the real pipeline builds for `case`."""
    with tempfile.TemporaryDirectory(prefix="hcp-eval-") as d, sandbox(d) as env:
        home = Path(env["HOME"])
        repo = home / "code" / "app"
        make_repo(repo, home, case.get("dirty", []))
        sid = session_id(case)
        transcript.render(case["harness"], home, str(repo), sid, case["turns"], MTIME)
        adapter = adapters.get(case["harness"])
        refs = [r for r in adapter.discover(str(repo), limit=10) if r.session_id == sid]
        if not refs:
            raise RuntimeError("the adapter did not discover the rendered session")
        session = adapter.load(refs[0])
        return envelope.build(session, str(repo), max_tokens=MAX_TOKENS)


# ---- scoring -----------------------------------------------------------------------------------

def matches(text: str, keywords: List[str]) -> bool:
    low = text.lower()
    return all(k.lower() in low for k in keywords)


def score(case: dict, cp: dict) -> dict:
    """Per-field TP/FP/FN counts, forbid hits and one note per miss, for one envelope."""
    exp = case["expect"]
    counts = {f: {"tp": 0, "fp": 0, "fn": 0} for f in FIELDS}
    notes: List[str] = []

    goal = cp.get("goal") or (cp.get("recent_intents") or [""])[0]
    if matches(goal, exp["goal"]):
        counts["goal"]["tp"] += 1
    else:
        counts["goal"]["fn"] += 1
        if goal:
            counts["goal"]["fp"] += 1
        notes.append("goal %s %s" % ("wrong, got %r" % goal[:80] if goal else "missing", exp["goal"]))

    blockers = list(cp.get("open_blockers") or [])
    used = [False] * len(blockers)
    for field in ("dead_ends", "open_blockers"):
        for item in exp[field]:
            hit = next((i for i, b in enumerate(blockers) if not used[i] and matches(b, item)), None)
            if hit is None:
                counts[field]["fn"] += 1
                notes.append("%s missed %s" % (field, item))
            else:
                used[hit] = True
                counts[field]["tp"] += 1
    forbid_hits = 0
    for b, u in zip(blockers, used):
        if u:
            continue
        counts["open_blockers"]["fp"] += 1
        forbidden = any(matches(b, item) for item in exp["forbid"])
        forbid_hits += forbidden
        notes.append("%s blocker %r" % ("forbidden" if forbidden else "extra", b[:90]))

    want = exp["next_action"]
    if want:
        nxt = cp.get("next_action") or ""
        if matches(nxt, want):
            counts["next_action"]["tp"] += 1
        else:
            counts["next_action"]["fn"] += 1
            if nxt:
                counts["next_action"]["fp"] += 1
            notes.append("next_action %s %s" % ("wrong, got %r" % nxt[:80] if nxt else "missing", want))
    return {"counts": counts, "forbid_hits": forbid_hits, "notes": notes}


def prf(c: dict) -> dict:
    p = c["tp"] / (c["tp"] + c["fp"]) if c["tp"] + c["fp"] else 1.0
    r = c["tp"] / (c["tp"] + c["fn"]) if c["tp"] + c["fn"] else 1.0
    f1 = 2 * p * r / (p + r) if p + r else 0.0
    return dict(c, precision=round(p, 4), recall=round(r, 4), f1=round(f1, 4))


def evaluate(cases: Optional[List[dict]] = None) -> dict:
    """Run every case and aggregate. Cursor cases are skipped, and listed, until Cursor support exists."""
    start = time.perf_counter()
    cases = load_cases() if cases is None else cases
    has_cursor = cursor_ready()
    results, skipped = [], []
    for case in cases:
        if case["harness"] == "cursor" and not has_cursor:
            skipped.append({"id": case["id"], "reason": "cursor adapter or fixture missing"})
            continue
        row = {"id": case["id"], "harness": case["harness"]}
        try:
            cp = checkpoint(case)
        except Exception as e:  # a crash is a result to report, not a reason to stop the run
            row.update(crash="%s: %s" % (type(e).__name__, e))
            results.append(row)
            continue
        row.update(tokens=tokens.count_json(cp), **score(case, cp))
        row["pass"] = not row["notes"]
        results.append(row)
    totals = {f: {"tp": 0, "fp": 0, "fn": 0} for f in FIELDS}
    for row in results:
        for f in FIELDS:
            for k in ("tp", "fp", "fn"):
                totals[f][k] += row.get("counts", {}).get(f, {}).get(k, 0)
    overall = {k: sum(totals[f][k] for f in FIELDS) for k in ("tp", "fp", "fn")}
    scored = [r for r in results if "crash" not in r]
    return {
        "fields": {f: prf(totals[f]) for f in FIELDS},
        "overall": prf(overall),
        "forbid_hits": sum(r["forbid_hits"] for r in scored),
        "cases_run": len(results),
        "cases_passed": sum(r["pass"] for r in scored),
        "crashes": [r["id"] for r in results if "crash" in r],
        "max_tokens": max((r["tokens"] for r in scored), default=0),
        "over_budget": [r["id"] for r in scored if r["tokens"] > MAX_TOKENS],
        "skipped": skipped,
        "cases": results,
        "wall_s": round(time.perf_counter() - start, 2),
    }


def table(res: dict) -> str:
    out = ["%-14s %5s %5s %5s %9s %7s %6s" % ("field", "TP", "FP", "FN", "precision", "recall", "F1")]
    for name, m in list(res["fields"].items()) + [("overall", res["overall"])]:
        out.append("%-14s %5d %5d %5d %9.3f %7.3f %6.3f" % (name, m["tp"], m["fp"], m["fn"], m["precision"],
                                                            m["recall"], m["f1"]))
    out.append("")
    out.append("cases run %d, passed %d, skipped %d, crashed %d; forbid hits %d; max tokens %d (budget %d); %.2f s"
               % (res["cases_run"], res["cases_passed"], len(res["skipped"]), len(res["crashes"]),
                  res["forbid_hits"], res["max_tokens"], MAX_TOKENS, res["wall_s"]))
    out.append("")
    for r in res["cases"]:
        if "crash" in r:
            out.append("%-36s CRASH %s" % (r["id"], r["crash"]))
            continue
        out.append("%-36s %s %3d tok" % (r["id"], "pass" if r["pass"] else "FAIL", r["tokens"]))
        out += ["    - " + n for n in r["notes"]]
    for s in res["skipped"]:
        out.append("%-36s skip  %s" % (s["id"], s["reason"]))
    return "\n".join(out)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--json", action="store_true", help="print machine-readable results")
    ap.add_argument("--case", help="run only the case with this id")
    ap.add_argument("--cases", default=CASES, metavar="FILE", help="another case file (tests/data/continuity_*.json)")
    args = ap.parse_args(argv)
    cases = load_cases(args.cases)
    if args.case:
        cases = [c for c in cases if c["id"] == args.case]
        if not cases:
            ap.error("no case %r" % args.case)
    res = evaluate(cases)
    sys.stdout.write((json.dumps(res, indent=2) if args.json else table(res)) + "\n")
    return 1 if res["crashes"] or res["over_budget"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
