"""Compare `hcp pack` with `hcp checkpoint` on the continuity cases, in totals only.

Usage: python3 bench/eval_pack.py [--json] [--cases FILE]

Each case is rendered once into its harness's store, and both outputs are built from that store. An expected item is
found by the rule of bench/eval_continuity.py. The default file is tests/data/continuity_holdout.json, whose cases nobody
who works on hcp may read, so nothing about a single case is ever printed: no id, no text, no note, and of a crash only
that there was one. Exit 1 when a case crashes or an output is over its budget, else 0.

`stale` counts the items that a case lists under `forbid`, such as a failure that was fixed later, that the output holds.
A verbatim copy of a conversation can hold one for a good reason, so fewer is better and none is not the goal.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from statistics import median
from typing import Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))

import eval_continuity as ev  # noqa: E402
from hcp import envelope, pack, tokens  # noqa: E402

CASES = ev.ROOT / "tests" / "data" / "continuity_holdout.json"
ARMS = ("checkpoint", "messages", "pack")   # "messages": the same pack without its failed commands and reversed edits


def _outputs(case: dict) -> Dict[str, tuple]:
    """(its size, its Markdown) for each arm."""
    with ev.rendered(case) as (adapter, ref, repo):
        session = adapter.load(ref)
        cp = envelope.build(session, repo, max_tokens=ev.MAX_TOKENS)
        packed = pack.build(session, adapter.load(ref, want=pack.WANT), repo, max_tokens=ev.MAX_TOKENS)
    bare = {k: v for k, v in packed.items() if k not in ("failed_commands", "reversed_edits")}
    return {"checkpoint": (tokens.count_json(cp), envelope.render_md(cp)), "messages": (tokens.count_json(bare), pack.render_md(bare)),
            "pack": (tokens.count_json(packed), pack.render_md(packed))}


def _hits(case: dict, text: str) -> List[tuple]:
    """(field, whether the text holds the item) for each expected item, always in the same order."""
    out = []
    for field in ev.FIELDS:
        want = case["expect"][field]
        for item in want if field in ("dead_ends", "open_blockers") else [want] if want else []:
            out.append((field, ev.matches(text, item)))
    return out


def compare(cases: List[dict]) -> dict:
    crashed = gained = lost = expected = 0
    arms = {a: {"found": 0, "fields": dict.fromkeys(ev.FIELDS, 0), "stale": 0, "sizes": []} for a in ARMS}
    fields, stale = dict.fromkeys(ev.FIELDS, 0), 0
    for case in cases:
        try:
            outputs = _outputs(case)
        except Exception:   # its message can hold text of the case
            crashed += 1
            continue
        hits = {a: _hits(case, text) for a, (_, text) in outputs.items()}
        for a, (size, text) in outputs.items():
            arms[a]["sizes"].append(size)
            arms[a]["stale"] += sum(ev.matches(text, item) for item in case["expect"].get("forbid", []))
            for field, hit in hits[a]:
                arms[a]["fields"][field] += hit
                arms[a]["found"] += hit
        for field, _ in hits["pack"]:
            fields[field] += 1
        expected += len(hits["pack"])
        stale += len(case["expect"].get("forbid", []))
        pairs = [(old, new) for (_, old), (_, new) in zip(hits["checkpoint"], hits["pack"])]
        gained += sum(new and not old for old, new in pairs)
        lost += sum(old and not new for old, new in pairs)
    for arm in arms.values():
        sizes = arm.pop("sizes")
        arm.update(recall=round(arm["found"] / expected, 4) if expected else None, median_tokens=median(sizes) if sizes else 0,
                   max_tokens=max(sizes, default=0), over_budget=sum(s > ev.MAX_TOKENS for s in sizes))
    return {"cases": len(cases), "crashed": crashed, "expected": expected, "expected_fields": fields, "expected_stale": stale,
            "arms": arms, "gained": gained, "lost": lost}


def table(res: dict) -> str:
    arms = [res["arms"][a] for a in ARMS]
    rows = [["", "of"] + list(ARMS), ["found", res["expected"]] + [a["found"] for a in arms], ["recall", ""] + [a["recall"] for a in arms]]
    rows += [[f, res["expected_fields"][f]] + [a["fields"][f] for a in arms] for f in ev.FIELDS]
    rows += [["stale", res["expected_stale"]] + [a["stale"] for a in arms]]
    rows += [[k.replace("_", " "), ""] + [a[k] for a in arms] for k in ("median_tokens", "max_tokens", "over_budget")]
    out = ["%-14s %6s %11s %9s %8s" % tuple(row) for row in rows]
    return "\n".join(out + ["", "%d cases, %d crashed; the pack gains %d items and loses %d" % (res["cases"], res["crashed"], res["gained"], res["lost"])])


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--json", action="store_true", help="print the totals as JSON")
    ap.add_argument("--cases", default=CASES, metavar="FILE", help="another case file (default: the holdout cases)")
    args = ap.parse_args(argv)
    res = compare(ev.load_cases(args.cases))
    sys.stdout.write((json.dumps(res, indent=2) if args.json else table(res)) + "\n")
    return 1 if res["crashed"] or any(a["over_budget"] for a in res["arms"].values()) else 0


if __name__ == "__main__":
    raise SystemExit(main())
