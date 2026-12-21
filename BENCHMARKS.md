# Benchmarks

Measured on 2026-12-21 on an Apple M4 running macOS, Python 3.15.3, with a load average of about 3 (other work was running). Each cell is the median of 7 runs, with the minimum and maximum in brackets, in milliseconds. Reproduce with:

```sh
python3 bench/bench.py            # table
python3 bench/bench.py --json     # raw numbers
```

`bench/bench.py` writes synthetic Claude Code transcripts into a temp store, with a real git repo as the session's working directory. It measures two things. In-process time is the adapter read alone (`status`) or the read plus the envelope build (`checkpoint`). CLI time is the wall clock of `python3 -m hcp status --json` and `python3 -m hcp checkpoint <id>`, interpreter start included.

## Results

| Transcript | Profile | Scanned (MB) | status, in-process | checkpoint, in-process | `hcp status` CLI | `hcp checkpoint` CLI |
|---|---|---|---|---|---|---|
| 1 MB | long | 0.12 | 0.1 [0.0–1.6] | 20.3 [20.0–22.8] | 42.5 [42.0–44.4] | 65.2 [64.5–65.7] |
| 1 MB | bloated | 0.56 | 0.9 [0.8–1.1] | 21.5 [21.2–22.7] | 43.4 [43.3–44.6] | 65.6 [64.9–69.6] |
| 1 MB | sparse | 1.0 | 0.0 [0.0–0.1] | 22.2 [21.8–23.1] | 43.1 [42.6–45.1] | 66.8 [65.9–67.6] |
| 10 MB | long | 0.12 | 0.1 [0.0–0.1] | 20.6 [20.5–22.1] | 43.3 [41.9–49.2] | 64.8 [63.8–69.7] |
| 10 MB | bloated | 4.06 | 8.1 [8.1–8.3] | 28.8 [28.1–30.3] | 51.7 [51.0–52.9] | 73.9 [72.4–74.4] |
| 10 MB | sparse | 10.01 | 0.1 [0.0–0.1] | 44.4 [43.7–46.3] | 43.1 [41.8–43.6] | 92.0 [91.0–93.2] |
| 50 MB | long | 0.12 | 0.0 [0.0–0.1] | 24.2 [22.1–25.3] | 45.1 [43.0–45.6] | 67.7 [67.3–73.1] |
| 50 MB | bloated | 15.94 | 36.8 [35.9–37.0] | 57.0 [56.7–59.5] | 82.2 [80.8–87.4] | 109.1 [107.6–116.5] |
| 50 MB | sparse | 32.0 | 0.1 [0.1–0.1] | 101.6 [101.3–120.4] | 45.1 [44.2–51.2] | 154.2 [151.3–160.4] |

The three profiles:

- **long:** a realistic loop of turns. Each turn has a user ask, an assistant reply, a shell call with a 2 to 20 KB result, and an edit.
- **bloated:** the same conversation followed by attachment-like records at the end of the file that make up 30% of it. A quarter of those records are over 1 MiB.
- **sparse:** the worst case. One user ask at the top of the file, then only tool traffic.

## What limits each number

- **Transcript size does not set the cost.** A checkpoint reads from the end of the file and stops at the sixth-newest user ask, so a 50 MB `long` transcript scans the same 0.12 MB as a 1 MB one.
- **In-process checkpoint (about 21 ms) is mostly git.** A breakdown on the 1 MB `long` transcript, with medians of 15 runs:

  | Step | Time |
  |---|---|
  | Transcript scan (`claude_code.load`) | 0.24 ms |
  | Git snapshot (three `git` processes: `rev-parse`, `status`, `diff --shortstat`) | 15.9 ms |
  | Envelope build, scrub, and fit (27 serializations) | 3.8 ms |

- **CLI time is mostly Python.** `python3 -c pass` takes 13 ms on this machine. Importing `hcp.cli` takes about 24 ms, of which 6.5 ms is the standard library's `_colorize` module pulled in by `argparse`. The store read for `hcp status` costs 0.1 ms of its 43 ms.
- **bloated reads every byte of the bloat.** Lines over 1 MiB are skipped without parsing, but the reader still has to find their line breaks, and lines under 1 MiB that mention a user turn are parsed. At 50 MB, that means 16 MB read in 37 ms for `status`.
- **sparse hits the byte budget.** The scan never finds a sixth user ask, so it reads the 32 MiB budget and stops. The envelope then has `provenance.truncated: true`, and the single user ask at the top of the file is lost. That is the cost of a bounded read.

## Token budget calibration

The 500-token ceiling has to hold on the densest tokenizer an envelope is likely to meet. `tests/data/token_calibration.json` holds 94 text samples from this repo and its example envelopes, with real counts from three tokenizers:

- Claude, from Anthropic's `count_tokens` API with model `claude-opus-5-5`. A one-character message's count is subtracted to remove message overhead.
- `o200k_base` and `cl100k_base`, from `tiktoken`.

`bench/calibrate_tokens.py` rebuilds the file. It needs network access, `tiktoken`, and an API key.

| Ratio on the corpus | Value |
|---|---|
| Claude ÷ `o200k_base`, mean over all samples | 1.55 |
| HCP estimate ÷ max(Claude, `o200k_base`, `cl100k_base`), lowest sample | 1.03 |
| HCP estimate ÷ the same max, mean | 1.31 |
| HCP estimate ÷ Claude, mean over envelope samples | 1.23 |

So no sample is under-counted, and a 450-token envelope by the HCP count is about 365 Claude tokens. The older Claude tokenizer (Claude Sonnet 4.6) counted the example envelope within 2% of the uncorrected estimator. The current tokenizer is what forces the 1.65 factor. `tests/test_token_calibration.py` fails if any sample is under-counted, or if the envelope mean drifts above 1.35.
