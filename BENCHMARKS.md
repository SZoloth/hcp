# Benchmarks

Two kinds of numbers live here: how fast `hcp` is (latency) and how much of a made-up session's continuity a checkpoint keeps (the continuity eval). The latency tables name the version they measured. The continuity numbers are for the code on `main`, which is not yet in a release.

## Latency

Measured on 2026-12-21 on an Apple M4 running macOS with Python 3.15.3, with a load average of about 2.5 from other work.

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

### Copying the end of the conversation

Measured on 2026-12-28 on the same M4 with a load average near 3: 0.8.1 (`5f473d5`) and then this design (`e92fb55`), 7 runs, medians in milliseconds.

| Transcript | Profile | Scanned (MB), before → after | Checkpoint in-process, before → after | `hcp checkpoint` CLI, before → after |
|---|---|---|---|---|
| 1 MB | long | 0.12 → 1.0 | 20.0 → 29.4 | 123.8 → 121.5 |
| 1 MB | bloated | 0.56 → 1.19 | 21.7 → 28.0 | 128.6 → 119.6 |
| 1 MB | sparse | 1.0 → 1.0 | 23.0 → 24.1 | 131.3 → 114.8 |
| 10 MB | long | 0.12 → 1.06 | 20.1 → 29.6 | 126.2 → 120.6 |
| 10 MB | bloated | 4.06 → 5.0 | 35.9 → 39.6 | 139.2 → 132.1 |
| 10 MB | sparse | 10.01 → 10.01 | 69.5 → 85.5 | 178.5 → 177.6 |
| 50 MB | long | 0.12 → 1.0 | 20.0 → 30.5 | 127.6 → 121.2 |
| 50 MB | bloated | 15.94 → 16.81 | 89.9 → 70.3 | 194.4 → 163.3 |
| 50 MB | sparse | 32.0 → 32.0 | 185.6 → 239.2 | 313.3 → 332.5 |

An ordinary checkpoint takes about 10 ms longer to build, because the scan reads back through 1 MB of conversation and not to the sixth ask, and the scrubber does more. The command as a whole takes about the same time. `hcp status` starts cold in about 97 ms, against 93 to 96 for 0.8.1. Both are slower than the 36 ms measured for v0.2 on 2026-12-21; what changed since has not been traced.

### Reading on for what the user said, and envelopes past 500 tokens

Measured on 2026-12-29 on the same M4: `main` (`2a6db47`) and this version, in turn, twice. The machine was busy (load average 6 to 16), so these are processor times and not wall times: adapter read plus envelope build, in milliseconds, the lower of two medians of 9 runs. `few` is a new profile: one request at the top of the file, then a long loop of agent messages, commands and edits.

| Transcript | Profile | Scanned (MB), before → after | Checkpoint in-process, before → after |
|---|---|---|---|
| 1 MB | long | 1.0 → 1.01 | 20 → 36 |
| 1 MB | bloated | 1.19 → 1.19 | 20 → 34 |
| 1 MB | sparse | 1.0 → 1.0 | 15 → 41 |
| 1 MB | few | 1.0 → 1.01 | 20 → 19 |
| 10 MB | long | 1.06 → 1.19 | 20 → 37 |
| 10 MB | bloated | 5.0 → 5.12 | 31 → 46 |
| 10 MB | sparse | 10.01 → 10.01 | 77 → 76 |
| 10 MB | few | 1.12 → 10.0 | 74 → 105 |
| 50 MB | long | 1.0 → 1.06 | 21 → 35 |
| 50 MB | bloated | 16.81 → 16.94 | 59 → 73 |
| 50 MB | sparse | 32.0 → 32.0 | 227 → 224 |
| 50 MB | few | 1.12 → 32.0 | 20 → 131 |

- **`long` and `bloated`** cost about 15 ms more. Their many short requests are now carried up to 1,500 tokens, and each one is scrubbed and counted.
- **`few`** is read to its start or to the 32 MiB budget, to find what else the user said. Once the scan has the agent's messages, the Claude Code and Codex adapters skip tool calls and their results without parsing them.
- **`sparse` at 1 MB** costs more because the calls after the last message now have their whole 130 tokens. That lets in one more call, a failed one, and its whole output of about 20 KB is scrubbed.
- `hcp status` does not read messages and costs the same.

## Continuity eval

`bench/eval_continuity.py` measures how much of what a resuming agent needs, and `git` cannot give back, a checkpoint carries. `tests/data/continuity_eval.json` pins 25 cases, five per harness (Claude Code, Codex CLI, Gemini CLI, OpenCode, Cursor). Each case is a messy synthetic session rendered into that harness's native store: abandoned approaches told in prose, open suspicions, failures later fixed next to ones still failing, terse tool logs, and two sparse sessions where the only ask is at byte 0 and about 50 MB of tool traffic follows.

Three more files hold cases whose authors had not seen how a checkpoint is made: `continuity_dev.json` (15), `continuity_blind.json` (20) and `continuity_holdout.json` (20). Only the totals of the holdout file have been looked at.

The eval runs the real adapter and `envelope.build` with the default stop. Each case lists what the checkpoint should tell the next agent:

- **goal:** the session's original ask.
- **dead_ends:** approaches and commands that failed, with the reason.
- **open_blockers:** suspected causes and pending checks still open.
- **next_action:** what the session was about to do.

An item is found when all its keywords are somewhere in the rendered checkpoint, whichever field carries them. The score is recall, items found over items expected. It does not measure what else the checkpoint holds. Every run is deterministic and uses 0 LLM tokens.

```sh
python3 bench/eval_continuity.py          # table and per-case notes
python3 bench/eval_continuity.py --json   # raw results
python3 bench/eval_continuity.py --cases tests/data/continuity_blind.json
```

### Word for word replaced rule-picked fields

Up to 0.8.1, rules picked a goal, dead ends, suspicions and a next action out of the session and fitted them to 450 tokens. A checkpoint now copies the end of the conversation word for word, up to 500 tokens. The same scorer over both, before the user's words had a share of their own:

| Items found | Cases | Rule-picked fields (450) | Word for word (500) |
|---|---|---|---|
| Main (`continuity_eval.json`) | 25 | 85 of 86 (0.988) | 68 of 86 (0.791) |
| Dev | 15 | 57 of 62 (0.919) | 47 of 62 (0.758) |
| Blind | 20 | 69 of 75 (0.920) | 63 of 75 (0.840) |
| Holdout | 20 | 50 of 80 (0.625) | 54 of 80 (0.675) |

The copy scores lower on the three files the rules were tuned on, and higher on the one they were not. By kind of item, over all four files:

| Items found | Rule-picked fields | Word for word |
|---|---|---|
| goal | 79 of 80 | 46 of 80 |
| dead_ends | 74 of 102 | 65 of 102 |
| open_blockers | 37 of 45 | 45 of 45 |
| next_action | 71 of 76 | 76 of 76 |

- **What it lost.** The original ask fell off the front when the newest messages filled the budget; the next section is about that. A command that failed before the last message is missing when nobody mentioned it, because the copy holds what was said and not what was run. In the main file, 17 of the 28 dead ends are stated in no single message, and 17 are missed.
- **What it gains.** Every open question and every next action is carried, in the session's own words.
- **What the calls after the last message cost.** The tables above were made before a checkpoint listed them. They take up to 130 tokens from the messages. One item is lost, an original ask in the holdout cases, which now score 53 of 80 (0.663). The other three files score the same. The test floor for the holdout cases went from 0.67 to 0.66 for this. The scorer has no item for what was done after the last message, so it shows this cost and not the gain.
- **What the scorer cannot show.** These cases are short and synthetic. Recall says nothing about whether a line misleads. With the scorer used before, which also counted wrong entries, the rule-picked fields listed 10 false open questions on the holdout cases beside 5 true ones.

### The user's words before the agent's

A copy filled from the newest message back held mostly the agent's words, because an agent says far more than its user. A checkpoint now takes the user's messages first, in up to half of the space, and then the agent's.

| Items found | Cases | Newest messages first | User's words first |
|---|---|---|---|
| Main (`continuity_eval.json`) | 25 | 68 of 86 (0.791) | 69 of 86 (0.802) |
| Dev | 15 | 47 of 62 (0.758) | 52 of 62 (0.839) |
| Blind | 20 | 63 of 75 (0.840) | 73 of 75 (0.973) |
| Holdout | 20 | 53 of 80 (0.663) | 58 of 80 (0.725) |

| Items found | Newest messages first | User's words first |
|---|---|---|
| goal | 45 of 80 | 79 of 80 |
| dead_ends | 65 of 102 | 53 of 102 |
| open_blockers | 45 of 45 | 44 of 45 |
| next_action | 76 of 76 | 76 of 76 |

- **What it costs.** The agent's messages have less room, so 12 dead ends and one open question that only the agent stated are no longer carried. Most of the lost dead ends are in the holdout cases, where the score for them fell from 15 of 26 to 6 of 26 while the total rose.
- **What the scorer cannot show.** It has an item for the original ask and none for what the user added or ruled out later, which the new order also carries.

### Sizes up to 2,000 tokens

A fixed 500 tokens cut the user's newest message or the agent's last reply when they were long. An envelope now aims for 500 and passes it only for the user's words, the agent's last reply and the calls after it, up to 2,000 ([SPEC.md](SPEC.md#42-token-budget)).

| Items found | Cases | User's words first, 500 at most | Aims for 500, 2,000 at most |
|---|---|---|---|
| Main (`continuity_eval.json`) | 25 | 69 of 86 (0.802) | 69 of 86 (0.802) |
| Dev | 15 | 52 of 62 (0.839) | 51 of 62 (0.823) |
| Blind | 20 | 73 of 75 (0.973) | 73 of 75 (0.973) |
| Holdout | 20 | 58 of 80 (0.725) | 65 of 80 (0.813) |

| Items found | User's words first, 500 at most | Aims for 500, 2,000 at most |
|---|---|---|
| goal | 79 of 80 | 80 of 80 |
| dead_ends | 53 of 102 | 57 of 102 |
| open_blockers | 44 of 45 | 45 of 45 |
| next_action | 76 of 76 | 76 of 76 |

- **What it costs.** Over the 80 cases the median envelope is 492 tokens, nine in ten are at most 520, and the largest is 626. 13 of the 80 pass 500. These sessions are short; one with many requests or a long last reply comes out larger.
- **What moved.** One dead end in the dev cases is lost: an older reply is now cut in the middle and not at its start.

`tests/test_eval_continuity.py` pins floors for all four files.

### Packs

`python3 bench/eval_pack.py [--cases FILE]` builds a checkpoint and a pack ([SPEC.md](SPEC.md#47-packs)) from the same stores and prints totals only, so it can run on the holdout cases. "Messages only" is the same pack without its failed commands and reversed edits. Only the totals of the holdout cases were read. The fill order changed once after the first reading, because of a unit test, and the totals stayed the same.

| Items found | Cases | Checkpoint | Pack, messages only | Pack |
|---|---|---|---|---|
| Main | 25 | 69 of 86 (0.802) | 69 of 86 (0.802) | 85 of 86 (0.988) |
| Dev | 15 | 51 of 62 (0.823) | 53 of 62 (0.855) | 59 of 62 (0.952) |
| Blind | 20 | 73 of 75 (0.973) | 75 of 75 (1.000) | 75 of 75 (1.000) |
| Holdout | 20 | 65 of 80 (0.813) | 75 of 80 (0.938) | 78 of 80 (0.975) |

| Holdout | Checkpoint | Pack, messages only | Pack |
|---|---|---|---|
| dead_ends, of 26 | 11 | 21 | 24 |
| stale items, of 35 | 9 | 16 | 21 |
| median tokens | 500 | 801 | 858 |
| largest | 603 | 964 | 1,028 |

- **What it costs.** On the holdout cases a pack is 1.7 times the size of a checkpoint, and 10 of the 13 items it gains there come from carrying more of the conversation, not from the failed commands. Both compact JSON stdout and Markdown stdout obey the hard 2,000-token ceiling.
- **Stale items.** A pack holds more of what a case says is settled (21 against 9: 16 from wider verbatim conversation and 5 from failed commands that were fixed without a matching rerun). First components of passing `&&` chains, corrected unknown binary typos, and safe same-environment respellings in the same directory are cleared deterministically.
- **What this cannot show.** No case fills 2,000 tokens, so it does not test what a pack leaves out of a long session. No case has a reversed edit. It counts what a pack holds, not what the next agent does with it.

## Token budget calibration

The ceiling has to hold on the densest tokenizer an envelope is likely to meet. `tests/data/token_calibration.json` holds 94 text samples from this repo and its example envelopes, with real counts from three tokenizers:

- Claude, from Anthropic's `count_tokens` API with model `claude-opus-5-6`. All 94 counts equal the ones Claude Opus 5.5 gave. A one-character message's count is subtracted to remove message overhead.
- `o200k_base` and `cl100k_base`, from `tiktoken`.

`bench/calibrate_tokens.py` rebuilds the file. It needs network access, `tiktoken`, and an API key.

| Ratio on the corpus | Value |
|---|---|
| Claude ÷ `o200k_base`, mean over all samples | 1.55 |
| HCP estimate ÷ max(Claude, `o200k_base`, `cl100k_base`), lowest sample | 1.026 |
| HCP estimate ÷ the same max, mean | 1.30 |
| HCP estimate ÷ Claude, mean over envelope samples | 1.16 (range 1.03 to 1.36) |

So no sample is under-counted, and 500 tokens by the HCP count are about 430 Claude tokens. The older Claude tokenizer (Claude Sonnet 4.6) counted the example envelope within 2% of the uncorrected estimator. The current tokenizer is what forces the 1.65 factor. `tests/test_token_calibration.py` fails if any sample is under-counted, or if the envelope mean drifts above 1.35.
