# Benchmarks

Measured on 2026-12-21 on an Apple M4 running macOS, Python 3.15.3, with a load average of about 3.5 (other work was running). Each cell is the median of 7 runs, with the minimum and maximum in brackets, in milliseconds. Reproduce with:

```sh
python3 bench/bench.py            # table
python3 bench/bench.py --json     # raw numbers
```

`bench/bench.py` writes synthetic Claude Code transcripts into a temp store, with a real git repo as the session's working directory. It measures two things. In-process time is the adapter read alone (`status`) or the read plus the envelope build (`checkpoint`). CLI time is the wall clock of `python3 -m hcp status --json` and `python3 -m hcp checkpoint <id>`, interpreter start included.

## Results

| Transcript | Profile | Scanned (MB) | status, in-process | checkpoint, in-process | `hcp status` CLI | `hcp checkpoint` CLI |
|---|---|---|---|---|---|---|
| 1 MB | long | 0.12 | 0.1 [0.0–1.5] | 21.1 [20.5–23.2] | 46.0 [44.9–49.3] | 67.8 [67.2–68.4] |
| 1 MB | bloated | 0.56 | 0.9 [0.9–0.9] | 22.0 [21.1–22.5] | 47.1 [44.8–48.5] | 70.6 [69.5–72.4] |
| 1 MB | sparse | 1.0 | 0.0 [0.0–0.1] | 24.4 [24.0–26.7] | 46.2 [45.0–47.9] | 70.1 [68.6–70.4] |
| 10 MB | long | 0.12 | 0.1 [0.0–0.1] | 20.2 [19.9–21.3] | 45.6 [44.9–47.0] | 68.9 [67.4–81.4] |
| 10 MB | bloated | 4.06 | 8.1 [8.0–8.3] | 28.6 [28.1–30.2] | 54.8 [53.5–60.4] | 77.2 [76.4–80.4] |
| 10 MB | sparse | 10.01 | 0.1 [0.0–0.1] | 44.2 [43.7–47.3] | 45.6 [44.7–48.4] | 95.9 [94.1–101.1] |
| 50 MB | long | 0.12 | 0.0 [0.0–0.1] | 22.9 [21.8–26.3] | 50.3 [46.2–60.3] | 74.7 [72.4–82.3] |
| 50 MB | bloated | 15.94 | 36.2 [36.0–36.3] | 57.9 [57.4–61.2] | 83.1 [82.2–83.4] | 106.2 [105.7–107.3] |
| 50 MB | sparse | 32.0 | 0.0 [0.0–0.1] | 98.8 [98.3–103.7] | 46.9 [45.6–47.3] | 154.0 [152.6–155.0] |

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

- **CLI time is mostly Python.** `python3 -c pass` takes 13 ms on this machine. Importing `hcp.cli` takes about 24 ms, of which 6.5 ms is the standard library's `_colorize` module pulled in by `argparse`. The store read for `hcp status` costs 0.1 ms of its 46 ms.
- **bloated reads every byte of the bloat.** Lines over 1 MiB are skipped without parsing, but the reader still has to find their line breaks, and lines under 1 MiB that mention a user turn are parsed. At 50 MB, that means 16 MB read in 36 ms for `status`.
- **sparse hits the byte budget.** The scan never finds a sixth user ask, so it reads the 32 MiB budget and stops. The envelope then has `provenance.truncated: true`, and the single user ask at the top of the file is lost. That is the cost of a bounded read.

## Token budget calibration

The 500-token ceiling has to hold on the densest tokenizer an envelope is likely to meet. `tests/data/token_calibration.json` holds 94 text samples from this repo and its example envelopes, with real counts from three tokenizers:

- Claude, from Anthropic's `count_tokens` API with model `claude-opus-5-5`. A one-character message's count is subtracted to remove message overhead.
- `o200k_base` and `cl100k_base`, from `tiktoken`.

`bench/calibrate_tokens.py` rebuilds the file. It needs network access, `tiktoken`, and an API key.

| Ratio on the corpus | Value |
|---|---|
| Claude ÷ `o200k_base`, mean over all samples | 1.55 |
| HCP estimate ÷ max(Claude, `o200k_base`, `cl100k_base`), lowest sample | 1.026 |
| HCP estimate ÷ the same max, mean | 1.30 |
| HCP estimate ÷ Claude, mean over envelope samples | 1.16 (range 1.03 to 1.36) |

So no sample is under-counted, and a 450-token envelope by the HCP count is about 388 Claude tokens. The older Claude tokenizer (Claude Sonnet 4.6) counted the example envelope within 2% of the uncorrected estimator. The current tokenizer is what forces the 1.65 factor. `tests/test_token_calibration.py` fails if any sample is under-counted, or if the envelope mean drifts above 1.35.
