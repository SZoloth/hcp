"""Ground-truth eval: how much of what a resuming agent cannot get from git survives in the envelope.

Usage: python3 bench/eval_continuity.py [--json] [--case ID] [--cases FILE]

Each case in tests/data/continuity_eval.json is a list of harness-neutral turns plus what a resuming agent
should learn from the envelope: the session's original ask (goal), its dead ends, its open blockers and
suspicions, and the next action. For each case this script builds a sandbox HOME with that
harness's store and a small git repo, renders the turns natively (tests/fixtures/transcript.py),
then runs the real pipeline in-process: adapter discover, adapter load, envelope.build with the default
stop.

An expected item is found when every one of its keywords is somewhere in the rendered checkpoint, whichever
field carries it. The score of a file is its recall: items found over items expected. It says nothing about what else
the checkpoint holds, so it cannot show that a resolved failure reads as an open one.

tests/data also holds continuity_dev.json (15 cases), continuity_blind.json (20) and continuity_holdout.json (20).
Look at the totals of the last one only.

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
from typing import Callable, Dict, Iterator, List, Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from hcp import adapters, envelope, schema, tokens  # noqa: E402
from tests.fixtures import ENV_PREFIXES, _git, sandbox_env  # noqa: E402
from tests.fixtures import transcript  # noqa: E402

CASES = ROOT / "tests" / "data" / "continuity_eval.json"
MAX_TOKENS = schema.MAX_TOKENS
MTIME = 1767607800.0          # 2026-01-05T10:10:00Z, so every store and path is the same on every run
FIELDS = ("goal", "dead_ends", "open_blockers", "next_action")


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
            if key.startswith(ENV_PREFIXES):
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


def with_ref(case: dict, run: Callable):
    """Run a presenter against a native fixture in its sandbox."""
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
        return run(adapter, refs[0], str(repo))


def checkpoint(case: dict) -> dict:
    """The envelope the real pipeline builds for `case`."""
    return with_ref(case, lambda adapter, ref, repo: envelope.build(adapter.load(ref), repo, max_tokens=MAX_TOKENS))


# ---- scoring -----------------------------------------------------------------------------------

def matches(text: str, keywords: List[str]) -> bool:
    low = text.lower()
    return all(k.lower() in low for k in keywords)


def score(case: dict, cp: dict) -> dict:
    """Items found and expected per field, and one note per miss, for one envelope."""
    return score_text(case, envelope.render_md(cp))


def score_text(case: dict, text: str) -> dict:
    counts, notes = {}, []
    for field in FIELDS:
        want = case["expect"][field]
        items = want if field in ("dead_ends", "open_blockers") else [want] if want else []
        missed = [item for item in items if not matches(text, item)]
        counts[field] = {"found": len(items) - len(missed), "expected": len(items)}
        notes += ["%s missed %s" % (field, item) for item in missed]
    return {"counts": counts, "notes": notes}


def recall(c: dict) -> dict:
    return dict(c, recall=round(c["found"] / c["expected"], 4) if c["expected"] else 1.0)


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
    totals = {f: {k: sum(r["counts"][f][k] for r in results if "counts" in r) for k in ("found", "expected")} for f in FIELDS}
    overall = {k: sum(totals[f][k] for f in FIELDS) for k in ("found", "expected")}
    scored = [r for r in results if "crash" not in r]
    return {
        "fields": {f: recall(totals[f]) for f in FIELDS},
        "overall": recall(overall),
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
    out = ["%-14s %6s %9s %7s" % ("field", "found", "expected", "recall")]
    for name, m in list(res["fields"].items()) + [("overall", res["overall"])]:
        out.append("%-14s %6d %9d %7.3f" % (name, m["found"], m["expected"], m["recall"]))
    out.append("")
    out.append("cases run %d, passed %d, skipped %d, crashed %d; max tokens %d (budget %d); %.2f s"
               % (res["cases_run"], res["cases_passed"], len(res["skipped"]), len(res["crashes"]),
                  res["max_tokens"], MAX_TOKENS, res["wall_s"]))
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
