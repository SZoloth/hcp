# Benchmarks

Two kinds of numbers live here: how fast `hcp` is (latency) and how much of a session's continuity a checkpoint keeps (the continuity eval). Both were measured on 2026-12-21 on an Apple M4 running macOS with Python 3.15.3, with a load average of about 2.5 from other work.

## Latency

Each cell is the median of 7 runs in milliseconds, v0.1 (`21b906d`) → v0.2, both measured in the same session with `bench.py --src` pointing at each source tree. Reproduce with:

```sh
python3 bench/bench.py               # table
python3 bench/bench.py --json        # raw numbers
python3 bench/bench.py --breakdown   # per-step times and cold CLI start
python3 bench/bench.py --src DIR     # measure another checkout's src/ (for before and after)
```

`bench/bench.py` writes synthetic Claude Code transcripts into a temp store, with a real git repo as the session's working directory. In-process time is the adapter read alone (`status`) or the read plus the envelope build (`checkpoint`). CLI time is the wall clock of `python3 -m hcp status --json` and `python3 -m hcp checkpoint <id>`, interpreter start included.

| Transcript | Profile | Scanned (MB) | status, in-process | checkpoint, in-process | `hcp status` CLI | `hcp checkpoint` CLI |
|---|---|---|---|---|---|---|
| 1 MB | long | 0.12 | 0.1 → 0.1 | 19.8 → **9.8** | 45.0 → 37.1 | 67.1 → 51.1 |
| 1 MB | bloated | 0.56 | 0.9 → 0.9 | 20.9 → **10.7** | 46.7 → 36.7 | 68.5 → 50.1 |
| 1 MB | sparse | 1.0 | 0.1 → 0.1 | 22.1 → **10.7** | 45.7 → 34.8 | 70.6 → 49.2 |
| 10 MB | long | 0.12 | 0.1 → 0.1 | 21.2 → **9.3** | 45.3 → 34.1 | 67.8 → 47.5 |
| 10 MB | bloated | 4.06 | 8.1 → 8.1 | 28.2 → **17.5** | 55.1 → 43.4 | 77.3 → 56.5 |
| 10 MB | sparse | 10.01 | 0.1 → 0.1 | 44.0 → **32.8** | 45.2 → 35.5 | 94.9 → 75.1 |
| 50 MB | long | 0.12 | 0.0 → 0.1 | 21.6 → **9.3** | 45.8 → 35.3 | 68.8 → 48.3 |
| 50 MB | bloated | 15.94 | 36.0 → 36.8 | 57.2 → **46.4** | 82.9 → 73.2 | 105.8 → 87.9 |
| 50 MB | sparse | 32.0 | 0.0 → 0.1 | 98.3 → **88.8** | 46.1 → 36.1 | 153.7 → 134.9 |

The three profiles:

- **long:** a realistic loop of turns. Each turn has a user ask, an assistant reply, a shell call with a 2 to 20 KB result, and an edit.
- **bloated:** the same conversation followed by attachment-like records at the end of the file that make up 30% of it. A quarter of those records are over 1 MiB.
- **sparse:** the worst case. One user ask at the top of the file, then only tool traffic.

### Where the time went

Per step on the 1 MB `long` transcript, median [min–max] of 15 runs (`bench.py --breakdown`):

| Step | v0.1 | v0.2 |
|---|---|---|
| Transcript scan (`claude_code.load`) | 0.3 [0.3–0.5] | 0.4 [0.3–0.6] |
| Git snapshot | 15.4 [14.6–17.9] | 7.1 [6.8–7.6] |
| Envelope build, scrub, fit and refill | 3.9 [3.9–4.1] | 2.1 [2.1–2.4] |
| of which the token-budget fit | 3.5 [3.5–3.6] | 0.7 [0.7–0.8] |
| Checkpoint, in-process | 19.6 [18.8–22.2] | 9.6 [9.2–10.5] |
| `python3 -c pass` | 13.0 [12.5–13.9] | 14.7 [14.1–15.8] |
| `python3 -c "import hcp.cli"` | 44.3 [43.5–46.3] | 28.0 [27.5–28.7] |
| Cold `hcp status --json` | 46.1 [44.7–48.5] | 36.2 [35.6–37.4] |

- **Git: three spawns became two concurrent ones.** v0.1 ran `rev-parse`, `status`, and `diff --shortstat` one after another, about 5 ms each. v0.2 finds the repo root with a directory walk and runs `status --porcelain=v2 --branch -z` and `diff --shortstat HEAD` at the same time, so the wall time is the slower of the two. One process cannot give both the dirty list and the line counts. The snapshot is byte-identical to v0.1's across about 30 repo states (renames, conflicts, submodules, linked worktrees, quoted names, `GIT_DIR` set).
- **Fit: 24 serializations became 5 to 9.** v0.1 deep-copied the envelope and re-serialized it for every bisection probe. v0.2 applies every shrink step once to a scratch copy, records the state at the end of each step, and searches those states with exact token counts. The result is identical to the stepwise fit, which the tests keep as the reference. The 2.1 ms build also covers the v0.2 work: the goal, the prose notes, and the refill pass.
- **CLI: lazy imports.** Command modules, adapters, `sqlite3`, `tempfile`, and `hashlib` load on first use, so `hcp status --json` no longer imports what only `checkpoint` or `watch` need. argparse's `_colorize` now loads only when help is printed. What remains is the interpreter (about 14 ms), argparse, and the scrubber.
- **Transcript size still does not set the cost.** A checkpoint reads from the end of the file and stops at the sixth-newest user ask, so a 50 MB `long` transcript scans the same 0.12 MB as a 1 MB one.
- **bloated reads every byte of the bloat.** Lines over 1 MiB are skipped without parsing, but the reader still has to find their line breaks. At 50 MB that is 16 MB read in about 36 ms for `status`.
- **sparse still reads its 32 MiB budget, but no longer loses the goal.** The scan never finds a sixth user ask, so it reads the budget and stops with `provenance.truncated: true`. v0.2 also reads the first 64 KiB for the session's first ask, so `goal` survives. An early v0.2 build was slower here (112 ms), because it picked the informative error line of every failed result in the 32 MiB, even after the slice was full. Adapters now build an event only when the slice will keep it.

### v0.3

The table above is v0.2. v0.3 adds extraction rules and a recut pass, so both versions were run back to back on the 1 MB `long` transcript (medians of 15 runs). The machine was busy, with a load average between 6 and 21, so compare the columns, not the absolute times with the table above.

| Step | v0.2 | v0.3 |
|---|---|---|
| Transcript scan | 0.8 | 0.6 |
| Git snapshot | 10.9 | 11.7 |
| Envelope build, scrub, fit and refill | 3.8 | 3.7 |
| of which the token-budget fit | 1.0 | 1.4 |
| Checkpoint, in-process | 15.3 | 16.5 |

The cost of the code itself did not change: the difference is in the git processes. On a quiet machine, a v0.3 build that lacked only iteration 14's rules took 9.0 ms. The final code has not been timed on a quiet machine.

### v0.4

v0.4 keeps up to 24 assistant replies where v0.3 kept 3, without reading further, and has more scrub and extraction rules. Both versions ran one after the other on a shared 4-core Linux container (Python 3.13, 7 runs, medians), so compare the columns only.

| Transcript | Profile | Checkpoint in-process, v0.3 | v0.4 |
|---|---|---|---|
| 1 MB | long | 11.9 | 9.9 |
| 10 MB | long | 12.8 | 14.6 |
| 50 MB | long | 7.9 | 10.3 |
| 50 MB | bloated | 158.0 | 142.5 |
| 50 MB | sparse | 295.3 | 274.6 |

The differences go both ways and are within the run-to-run spread.

## Continuity eval

`bench/eval_continuity.py` measures what a checkpoint keeps of the part of a session that `git` cannot recover. `tests/data/continuity_eval.json` pins 25 cases, five per harness (Claude Code, Codex CLI, Gemini CLI, OpenCode, Cursor). Each case is a messy, realistic session rendered into that harness's native store: prose dead ends that never ran as a failing command, open suspicions, failures later fixed next to ones still failing, the same command failing then passing then failing, dirty working trees, terse tool logs, documentation and code-comment traps that a naive extractor would flag, and two sparse sessions where the only ask is at byte 0 and about 50 MB of tool traffic follows.

These 25 cases are the tuning set: every rule was developed against them. Two more files measure what that hides. `continuity_dev.json` (15 cases) and `continuity_blind.json` (20 cases) were written by agents that had not seen the extractor, in the looser phrasing real sessions use. A fourth, `continuity_holdout.json` (20 cases), was written the same way before v0.4 changed any rule, and stays unread. [Tuned and unseen cases](#tuned-and-unseen-cases) compares all four.

The eval runs the real adapter and `envelope.build` at the default 450-token budget and scores four fields with micro precision, recall, and F1:

- **goal:** the session's original ask.
- **dead_ends:** approaches and commands that failed and must not be repeated blindly; each must match a distinct `open_blockers` entry, with its reason.
- **open_blockers:** suspected causes and pending checks still open.
- **next_action:** what the session was about to do.

A resolved failure, a typo, or a transient model-API error that shows up as a blocker is a false positive. Every run is deterministic and uses 0 LLM tokens; the largest envelope is 449 tokens.

```sh
python3 bench/eval_continuity.py          # table and per-case notes
python3 bench/eval_continuity.py --json   # raw results
python3 bench/eval_continuity.py --cases tests/data/continuity_blind.json
```

### Iterations

Each change was kept only when it raised overall F1 without breaking the 450-token ceiling or the tests. Rows 0 to 5 ran on the 20 non-Cursor cases, because v0.1 had no Cursor adapter; from row 6 on, all 25 run.

| # | Change | Cases | Overall F1 |
|---|---|---|---|
| 0 | v0.1 baseline | 20 | 0.383 |
| 1 | Head and tail anchor: read the first 64 KiB for the session's first ask and emit it as `goal` | 20 | 0.553 |
| 2 | An open failure is listed once, in `open_blockers`, not again in `recent_commands_or_errors` | 20 | 0.625 |
| 3 | Zero-token prose extractor for stated dead ends and suspicions | 20 | 0.642 |
| 4 | Resolution rules: transient API errors are not blockers, respelled and runner-prefixed commands resolve a failure, an empty failure borrows an earlier error; pick the informative error line | 20 | 0.672 |
| 5 | `next_action`: `Answer` only when nothing happened after the ask, a stale reply is ignored, more forward markers, a short forward sentence keeps the one before it; pending checks become notes | 20 | 0.746 |
| 6 | Cursor adapter lands; all 25 cases run | 25 | 0.754 |
| 7 | Fit by priority: detail strings, then context, then core; a blocker line gives up its command before its reason | 25 | 0.828 |
| 8 | Goals and prose notes lose their middle, not their end, cutting on word boundaries | 25 | 0.833 |
| 9 | Refill pass: spend the budget a whole-item drop left unused on cut versions of what was dropped | 25 | 0.847 |
| 10 | Adapter fixes from an audit of live stores, including the Cursor goal (v0.2) | 25 | 0.866 |
| 11 | "never" inside a suspected cause no longer hides it; notes keep inline code; a vague error line takes its detail or measurement; the last reply does not repeat other fields | 25 | 0.925 |
| 12 | A cut dead end keeps its approach and its reason; the last reply goes before core strings are cut below 130 characters | 25 | 0.960 |
| 13 | Core strings are recut from their originals at the longest shared limit that fits; a cut failure drops directories first | 25 | 0.983 |
| 14 | Verdicts ("made no difference", "not viable"), taken-back changes, hedged causes, step lists, and offers accepted with "yes"; tuned on the dev cases | 25 | **0.983** |

Two variants were measured and dropped: a middle cut that could split a word (0.821, below the head-only cut's 0.828), and keeping the newest ask past the second-to-last blocker (0.842, below 0.847).

### Final scores

On the 25 tuned cases:

| Field | Precision | Recall | F1 | v0.2 F1 | v0.1 F1 |
|---|---|---|---|---|---|
| goal | 1.000 | 1.000 | 1.000 | 0.960 | 0.432 |
| dead_ends | 1.000 | 0.964 | 0.982 | 0.808 | 0.231 |
| open_blockers | 0.818 | 1.000 | 0.900 | 0.538 | 0.000 |
| next_action | 1.000 | 1.000 | 1.000 | 1.000 | 0.632 |
| **overall** | 0.977 | 0.988 | **0.983** | 0.866 | 0.383 |

No forbidden blocker appears, and 23 of 25 cases pass outright (v0.2: 17).

### Tuned and unseen cases

The tuned score overstates how well the rules generalize. After iteration 13, the 15 dev cases scored 0.574 overall, exactly what v0.2 scores on them. Iteration 14 fixed the general patterns behind those misses, which used up the dev cases as an unseen test. The 20 blind cases were then written without sight of the extractor and scored.

| Overall F1 | Cases | v0.2 | v0.3 | `open_blockers` F1, v0.2 → v0.3 |
|---|---|---|---|---|
| Tuned (`continuity_eval.json`) | 25 | 0.866 | 0.983 | 0.538 → 0.900 |
| Dev (`continuity_dev.json`), tuned on in iteration 14 | 15 | 0.574 | 0.873 | 0.000 → 0.643 |
| Blind (`continuity_blind.json`), first run | 20 | 0.704 | **0.765** | 0.000 → 0.400 |
| Blind, after one fix to `next_action` it exposed | 20 | 0.704 | 0.809 | 0.000 → 0.400 |

**v0.4.** The rules of v0.4 were written after reading what v0.3 missed on the blind cases. That makes the blind set a tuning set from here on, and its 0.919 shows fit, not generalization. The holdout set replaces it: its author had not seen the extractor, the spec or the other cases, and only its totals were looked at while the rules changed.

| Overall F1 | v0.3 | v0.4 | dead ends found, v0.3 → v0.4 | open questions found, v0.3 → v0.4 |
|---|---|---|---|---|
| Tuned (25) | 0.983 | 0.983 | 27 → 27 of 28 | 9 → 9 of 9 |
| Dev (15) | 0.873 | 0.873 | 16 → 16 of 22 | 9 → 9 of 10 |
| Blind (20), read before v0.4 | 0.809 | 0.919 | 14 → 22 of 26 | 4 → 10 of 11 |
| **Holdout (20), unread** | 0.567 | **0.633** | 3 → 4 of 26 | 1 → 5 of 15 |

The holdout row is the number to expect on new sessions: precision 0.746, recall 0.550, 3 resolved items wrongly listed, and no case passes outright. Of the 22 dead ends it misses, 15 were stated in one or two sentences whose wording no rule matches, 5 appear only in tool output or the user's words, and 2 were found and then cut to fit. A further round of phrase patterns moved no score on any set and was removed. More patterns are not the way to close this gap; a harness that exports its own dead ends is.

The rest of this section describes v0.3 on the blind cases. Goals and next actions carry over well (1.000 and 0.944). About half of stated dead ends (recall 0.538) and a third of open suspicions (0.364) are found. The common misses are dead ends listed under a heading ("## Abandoned") or in fragments ("blurred the thumbnails, so no"), suspicions in unusual words, and a failure fixed by a differently written command, which stays listed. Across the dev and blind cases, three resolved items are wrongly listed.

`tests/test_eval_continuity.py` pins floors for all four files, so a rule that helps the tuned cases and hurts the others fails the tests.

## Token budget calibration

The 500-token ceiling has to hold on the densest tokenizer an envelope is likely to meet. `tests/data/token_calibration.json` holds 94 text samples from this repo and its example envelopes, with real counts from three tokenizers:

- Claude, from Anthropic's `count_tokens` API with model `claude-opus-5-6`. All 94 counts equal the ones Claude Opus 5.5 gave. A one-character message's count is subtracted to remove message overhead.
- `o200k_base` and `cl100k_base`, from `tiktoken`.

`bench/calibrate_tokens.py` rebuilds the file. It needs network access, `tiktoken`, and an API key.

| Ratio on the corpus | Value |
|---|---|
| Claude ÷ `o200k_base`, mean over all samples | 1.55 |
| HCP estimate ÷ max(Claude, `o200k_base`, `cl100k_base`), lowest sample | 1.026 |
| HCP estimate ÷ the same max, mean | 1.30 |
| HCP estimate ÷ Claude, mean over envelope samples | 1.16 (range 1.03 to 1.36) |

So no sample is under-counted, and a 450-token envelope by the HCP count is about 388 Claude tokens. The older Claude tokenizer (Claude Sonnet 4.6) counted the example envelope within 2% of the uncorrected estimator. The current tokenizer is what forces the 1.65 factor. `tests/test_token_calibration.py` fails if any sample is under-counted, or if the envelope mean drifts above 1.35.
