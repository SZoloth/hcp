# Working in this repo

`hcp` is the reference implementation of the Harness Continuity Protocol: a Python 3.9+ CLI and library with zero third-party runtime dependencies. Read `SPEC.md` before changing anything an adapter emits.

## Build and run

No build step. Run from a checkout:

```sh
PYTHONPATH=src python3 -m hcp --help
```

Or install the console script in an isolated env: `uvx --from . hcp --help` (or `pipx install .`).

## Test

```sh
python3 -m unittest discover -s tests -t . -q     # unit, integration, chaos (~20 s)
python3 bench/bench.py                            # latency on 1/10/50 MB synthetic transcripts
python3 bench/eval_continuity.py                  # continuity recall on the 25 main cases (floors for all four case files in tests/test_eval_continuity.py)
PYTHONPATH=src python3 -m hcp schema | diff - schemas/checkpoint.v1.json   # schema file has not drifted
python3 examples/regen.py && git diff --exit-code examples/ README.md   # samples are current CLI output
```

CI (`.github/workflows/ci.yml`) runs the tests on Python 3.9 and 3.13, the eval, and a package build. All five must pass before a commit. A change to what a checkpoint carries must not lower the continuity eval. Do not read `tests/data/continuity_holdout.json` or its per-case notes; look at its totals only, because it is the one set that still measures unseen text. Tests never read the real `~/.claude`, `~/.codex`, `~/.gemini` or any other harness's store: each test points the adapter env vars (`STORE_ENV` in `tests/fixtures/__init__.py`) and `HOME` at a temp dir.

`.primitive.json` declares the CLI contract (help, wrong-call exit 2, clean and finding cases, failure edges) for contract checkers.

## Rules

- Standard library only. No network calls, no LLM calls, no writes to any harness store.
- What hcp can do with each target (read, launch, paste) lives in `src/hcp/capabilities.py`; `examples/regen.py` writes the README table from it. A new adapter goes in `MODULES`, and in `FIXTURE_ONLY` until it has read a live store.
- Hot paths read transcripts from the end with bounded seeks (`src/hcp/tail.py`), plus one bounded head read for the session's first ask. Never `read()` a whole transcript. sqlite reads go by key or key range with a size bound and a `LIMIT`, never `LIKE`.
- Every string that leaves the process passes through `src/hcp/scrub.py` first.
- Exit codes: 0 ok, 1 finding (pressure, invalid checkpoint, no session), 2 bad usage, 3 a store or dependency failed.
- Verify behavior through the CLI with the `verify-hcp` skill in `.claude/skills/verify-hcp/`.

## Release

The version lives in `src/hcp/__init__.py`. Pushing a `v<version>` tag runs `.github/workflows/publish.yml`, which uploads to PyPI through Trusted Publishing. Only the maintainer pushes tags.
