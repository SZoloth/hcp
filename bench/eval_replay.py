"""Blind aggregate keyword recall for turn one, one page, and the full replay window."""
from __future__ import annotations

import argparse
import json
import math
import time

import eval_continuity as baseline
from hcp import envelope, tokens
from hcp.model import REPLAY_WANT
from hcp.replay import PAGE_TOKENS, View, dumps


def measure(adapter, ref, where):
    t0 = time.perf_counter()
    cp = envelope.build(adapter.load(ref), where)
    baseline_ms = (time.perf_counter() - t0) * 1000
    t0 = time.perf_counter()
    view = View(adapter.load(ref, want=REPLAY_WANT))
    manifest = view.manifest(where)
    manifest_ms = (time.perf_counter() - t0) * 1000
    t0 = time.perf_counter()
    # A separate invocation rebuilds the bounded view before pulling.
    pulled = View(adapter.load(ref, want=REPLAY_WANT))
    page = pulled.page(None, None, False, None, where)
    page_ms = (time.perf_counter() - t0) * 1000
    details = pulled.page(None, None, False, None, where, details=True)
    if any(tokens.count(dumps(result)) > PAGE_TOKENS for result in (page, details)):
        raise ValueError("event page exceeds its budget")
    return {
        "main": (envelope.render_md(cp), tokens.count_json(cp), baseline_ms),
        "manifest": (json.dumps(manifest, ensure_ascii=False), tokens.count_json(manifest), manifest_ms),
        "latest_page": (json.dumps([manifest, page], ensure_ascii=False), tokens.count_json([manifest, page]), manifest_ms + page_ms),
        "latest_page_with_details": (
            json.dumps([manifest, details], ensure_ascii=False), tokens.count_json([manifest, details]), None,
        ),
        "all_indexed": (json.dumps([manifest, view.rows], ensure_ascii=False), tokens.count_json([manifest, view.rows]), None),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", default=baseline.CASES)
    args = parser.parse_args()
    totals = {}
    crashes = 0
    for case in baseline.load_cases(args.cases):
        try:
            outputs = baseline.with_ref(case, measure)
        except Exception:
            crashes += 1
            continue
        for name, (text, cost, ms) in outputs.items():
            row = totals.setdefault(name, {"fields": {f: [0, 0] for f in baseline.FIELDS}, "tokens": [], "ms": []})
            row["tokens"].append(cost)
            if ms is not None:
                row["ms"].append(ms)
            for field, counts in baseline.score_text(case, text)["counts"].items():
                row["fields"][field][0] += counts["found"]
                row["fields"][field][1] += counts["expected"]

    def p95(values):
        return round(sorted(values)[math.ceil(len(values) * .95) - 1], 2) if values else None

    for row in totals.values():
        row["overall"] = [sum(pair[i] for pair in row["fields"].values()) for i in range(2)]
        row["p95_ms"] = p95(row.pop("ms"))
        row["max_tokens"] = max(row.pop("tokens"))
    print(json.dumps({"arms": totals, "crashes": crashes}, indent=2))
    return int(bool(crashes or totals.get("manifest", {}).get("max_tokens", 0) > 500))


if __name__ == "__main__":
    raise SystemExit(main())
