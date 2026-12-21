# hcp: Harness Continuity Protocol

Your coding agent hit its limit mid-task. `hcp` reads that session from the harness's own files and gives the next harness a checkpoint of at most 500 tokens: what you asked for, where the agent stopped, what failed or was abandoned, what it suspected, and the git state. It spends zero LLM tokens and needs no hook or wrapper, so it works on a session that has already ended.

Run it in the repo you were working in, with nothing to install:

```sh
uvx --from git+https://github.com/SZoloth/hcp hcp status
uvx --from git+https://github.com/SZoloth/hcp hcp handoff claude_code --to codex --format cmd
```

The second command prints the exact `codex "…"` line that continues your newest Claude Code session.

| To | Run |
|---|---|
| install the `hcp` command | `pipx install git+https://github.com/SZoloth/hcp` or `uv tool install git+https://github.com/SZoloth/hcp` |
| run it from a clone | `uvx --from . hcp status`, or `PYTHONPATH=src python3 -m hcp status` without uv |
| use PyPI (**not published yet**; these work from the first release) | `pipx install harness-continuity` or `uvx --from harness-continuity hcp status` |

It runs on Python 3.9+ with the standard library only. It reads Claude Code, Codex CLI, Gemini CLI, OpenCode, and Cursor stores, and [SPEC.md](SPEC.md) defines the protocol (v0.3).

> **Name clash.** HashiCorp's cloud CLI also installs as `hcp`. `uvx --from … hcp` always runs this one, because uvx takes the command from the package's own environment, not from `PATH`. So does `python3 -m hcp`.

## Zero tokens, no hooks

HCP answers [Muratcan Koylan's call](https://x.com/muratcan/status/2134717862870909358) for an open, MCP-like standard for quota management and session continuity across coding harnesses. The request came with two conditions.

1. **Pay no extra tokens to manage continuity.** Every field comes from records the harness already wrote: user turns, tool calls and their exit codes, usage counters, rate-limit errors, and `git`. No model summarizes anything. `hcp` makes no network call at all.
2. **No hook, wrapper, or note-taking orchestrator.** `hcp` installs nothing into your harness. It reads the native stores after the fact, read-only, so it works on a session that was never set up for it, including one that has already hit its limit.

## What you get

`hcp status` shows how much pressure each session in the current repo is under:

<!-- BEGIN STATUS -->
```text
$ hcp status
HARNESS      SESSION   AGE  MODEL              CONTEXT  HEADROOM  LEVEL         NOTE
claude_code  11111111  30s  claude-sonnet-4-5  82%      36k       rate_limited  You've hit your session limit · resets 5pm (UTC)
codex        22222222  2m   gpt-5.1-codex      41%      160k      ok
gemini       33333333  5m   gemini-2.5-pro     33%      703k      ok
opencode     ses_4444  10m  claude-sonnet-4-5  45%      110k      ok
cursor       55555555  15m  claude-4.5-sonnet  52%      96k       ok
```
<!-- END STATUS -->

`hcp checkpoint` turns the newest session into a scrubbed envelope. This one is the real output for the test sandbox's Claude Code session, which hit its session limit at 82% context:

<!-- BEGIN CHECKPOINT -->
```json
{
  "schema": "hcp.checkpoint.v1",
  "source_harness": "claude_code",
  "session_id": "11111111-1111-4111-8111-111111111111",
  "repo_root": "~/code/app",
  "branch": "main",
  "head_sha": "34319638",
  "pressure": {
    "level": "rate_limited",
    "context_pct": 82.0,
    "note": "You've hit your session limit · resets 5pm (UTC)"
  },
  "goal": "/review the auth module",
  "recent_intents": [
    "Also add a regression test please",
    "Why did the header say Bearer [REDACTED:bearer] earlier? Do not leak it.",
    "Rerun the login test, then run the linter."
  ],
  "last_assistant_state": "Lint passes, but test_login still fails on the token expiry assertion.",
  "open_blockers": [
    "pytest -x tests/test_login.py failed: tests/test_login.py::test_login - AssertionError: assert 1767607200 > 1767607200 (token expires_at is not after now)"
  ],
  "next_action": "Next I'll check the token expiry comparison in x.py.",
  "redactions_applied": 8,
  "provenance": {
    "dropped": 14
  }
}
```
<!-- END CHECKPOINT -->

`hcp inspect` validates it against [`schemas/checkpoint.v1.json`](schemas/checkpoint.v1.json) and shows what each field costs:

<!-- BEGIN INSPECT -->
```text
$ hcp inspect checkpoint.json
valid
schema                          19
source_harness                  16
session_id                      41
repo_root                       16
branch                          10
head_sha                        16
pressure                        64
goal                            17
recent_intents                  79
last_assistant_state            37
open_blockers                   90
next_action                     31
redactions_applied              14
provenance                      19
total 436 / 500 tokens
```
<!-- END INSPECT -->

`hcp handoff claude_code --to codex` wraps it as a resume prompt for the target harness (`--format prompt`), its exact launch command (`--format cmd`), or both as JSON. `hcp checkpoint --format md` gives the Markdown below, which pastes into any harness:

<!-- BEGIN HANDOFF -->
```markdown
# Handoff: app @ main

claude_code, session 11111111-1111-4111-8111-111111111111 | pressure rate_limited, context 82.0%, You've hit your session limit · resets 5pm (UTC)

## Goal
- /review the auth module
- Also add a regression test please
- Why did the header say Bearer [REDACTED:bearer] earlier? Do not leak it.
- Rerun the login test, then run the linter.

## Where it stopped
Lint passes, but test_login still fails on the token expiry assertion.

## Next action
Next I'll check the token expiry comparison in x.py.

## Blockers / dead ends (do not repeat)
- pytest -x tests/test_login.py failed: tests/test_login.py::test_login - AssertionError: assert 1767607200 > 1767607200 (token expires_at is not after now)

## Git state
- head: `34319638`
```
<!-- END HANDOFF -->

## Commands

| Command | What it does | Exit codes |
|---|---|---|
| `hcp status [--all] [--json] [--harness NAME] [--active-hours 24]` | Context fill, plan quota, and rate-limit state per session | 0 calm, 1 a live session is at `warn` or worse |
| `hcp checkpoint [SOURCE] [--format json\|md] [--out FILE] [--max-tokens N]` | Scrubbed envelope for a harness, a session id or id prefix, or the newest session (`auto`) | 0, or 1 when the SOURCE you named has no session |
| `hcp handoff SOURCE --to TARGET [--format prompt\|cmd\|json] [--clipboard]` | Resume prompt and launch command for any harness pair | 0, 2 for an unknown target |
| `hcp watch [--once \| --interval 5] [--warn-pct 75] [--active-hours 24]` | Writes `.hcp/latest.json` and `.hcp/HANDOFF.md` for the newest live session at `warn` or worse | `--once`: 1 when it wrote |
| `hcp inspect FILE [--json]` | Validates an envelope and prints its token cost per field | 0 valid, 1 invalid or over 500 |
| `hcp schema`, `hcp guide` | The JSON Schema, and a short guide for agents | 0 |

A SOURCE can be the first 4 or more characters of a session id, as `hcp status` prints them. A prefix that matches more than one session exits 2 and lists the candidates.

Pressure is acted on only for live sessions, meaning sessions written within `--active-hours`. A rate limit expires at its reset time, or after 7 days idle (the longest plan window). Older sessions still show in `status`, marked `stale`.

Exit code 2 means a wrong call, and stderr names the fix. Exit code 3 means a store failed, a checkpoint could not fit, or `.hcp` is a symlink, which `hcp` refuses to write through. `hcp watch` is optional: nothing else needs it running. If you leave `hcp watch --interval 5` in a spare terminal, `.hcp/HANDOFF.md` is already written when a limit hits, and any harness can read it without `hcp` installed.

## How it works

```
 native stores (read-only)           Layer 1                 Layer 2                    Layer 3
 ┌───────────────────────────┐   ┌──────────────┐   ┌───────────────────────┐   ┌─────────────────────┐
 │ ~/.claude/projects/*.jsonl│──▶│              │   │ scrub → fit ≤ 500 tok │   │ prompt + launch argv│
 │ ~/.codex/sessions/**      │──▶│  adapters:   │──▶│ hcp.checkpoint.v1     │──▶│ claude / codex /    │
 │ ~/.gemini/tmp/*/chats/*   │──▶│  Ref, Signals│   │ JSON  +  HANDOFF.md   │   │ gemini / opencode   │
 │ opencode.db (sqlite, ro)  │──▶│  Slice       │   └───────────────────────┘   │ / cursor-agent      │
 │ Cursor state.vscdb (ro)   │──▶│              │                               └─────────────────────┘
 └───────────────────────────┘   └──────┬───────┘
                                        └──▶ status / watch: ok · warn · critical · rate_limited
```

- **Layer 1, adapters.** Each adapter finds sessions for a directory and reads one bounded slice from the end of the transcript, never the whole file. Lines over 1 MiB, such as pasted attachments, are skipped without parsing. The scan stops at the sixth-newest thing you typed, because older detail is stale. A second bounded read of the head (64 KiB, or 512 KiB when a harness preamble fills that) finds the ask that started the session, so a long or sparse session keeps its goal.
- **Layer 2, envelope.** The slice and `git status` become `hcp.checkpoint.v1`. Every string passes through a deterministic scrubber that removes API keys, tokens, JWTs, private keys, URL credentials, and emails, and rewrites home paths to `~`. A fixed, ordered list of shrink steps then fits the envelope to the budget, so the same session always gives the same bytes. Empty fields are omitted, so the budget goes to content.
- **Layer 3, handoff.** The envelope becomes a prompt and an argv for the target harness.

`open_blockers` holds what the next agent must check before retrying, which is the part of a session you cannot recover from `git diff`. It lists commands that failed and were not later fixed, plus the dead ends (`dead end: tried X, reverted because Y`), suspected causes (`suspect: …`), and pending checks (`to check: …`) that the session stated in its own words. Fixed patterns extract them with zero tokens, and they skip questions, conditionals, quoted docs, and code comments. Rate-limit, overload, and dropped-stream errors are left out, because they block the old harness's model API, not the work.

## Adapters

| Harness | Store | Root override | Context signal | Limit signal | Resume |
|---|---|---|---|---|---|
| Claude Code | `projects/<cwd-slug>/<id>.jsonl` | `CLAUDE_CONFIG_DIR` | `usage` on the newest assistant turn; 200k window, or 1M for `[1m]` models and Claude 4.6 and later (Opus 5.6 included). After a compaction with no reply yet, the compacted size | `"error":"rate_limit"` records with the reset text | `claude --resume <id>` |
| Codex CLI | `sessions/YYYY/MM/DD/rollout-*.jsonl` | `CODEX_HOME` | `token_count` events with `model_context_window` | `rate_limits.primary` and `.secondary` `used_percent` and `resets_at` | `codex resume <id>` |
| Gemini CLI | `tmp/<project>/chats/session-*.json[l]`, the project found by `.project_root`, `projects.json`, or the cwd hash | `GEMINI_CLI_HOME` | `tokens` (`total`, else input + output + thoughts + tool) on the newest model turn; 1,048,576 window | `429`, `RESOURCE_EXHAUSTED`, and quota errors | `gemini --resume <id>` |
| OpenCode | `opencode.db` (both schema generations) or `storage/` JSON | `OPENCODE_DATA_DIR`, `XDG_DATA_HOME` | assistant `tokens`; window by model family | `429` and rate-limit errors | `opencode --session <id>` |
| Cursor | `User/globalStorage/state.vscdb` (`cursorDiskKV`), indexed per folder in `User/workspaceStorage/` | `CURSOR_DATA_DIR` | bubble `tokenCount`; window by model family | `429` and rate-limit errors on the newest bubble | `cursor-agent --resume <id>` (CLI chats only) |
| any JSONL chat | `--transcript FILE` | n/a | n/a | n/a | n/a |

`HCP_CONTEXT_WINDOW` overrides the context window for every adapter. With no session in the directory, `hcp checkpoint` still emits a git-only envelope.

## Guarantees and their evidence

| Claim | How it is checked |
|---|---|
| ≤ 500 tokens on Claude, `o200k_base`, and `cl100k_base` | The estimator never counts fewer tokens than any of the three on a pinned 94-sample corpus with real counts (`tests/test_token_calibration.py`). Claude's current tokenizer counts 1.55 times as many tokens as `o200k_base` on average, so the bound is set by Claude. |
| Fast on large transcripts | [BENCHMARKS.md](BENCHMARKS.md): 1, 10, and 50 MB transcripts, including the worst case. A checkpoint takes about 9 ms in-process, and `hcp status` starts cold in about 35 ms. |
| Keeps what git cannot recover | [BENCHMARKS.md](BENCHMARKS.md): a continuity eval across all five harnesses scores goal, dead ends, open blockers, and next action at 450 tokens and 0 LLM tokens. Overall F1 is 0.983 on the 25 cases the rules were tuned on and 0.765 on 20 blind cases (v0.2: 0.866 and 0.704). `tests/test_eval_continuity.py` pins the floors |
| No leaked secrets | Synthetic leaks of every pattern in every field must not appear in the output (`tests/test_scrub.py`, `tests/test_envelope.py`, and the cross-harness test in `tests/test_chaos.py`) |
| Clean failure edges | Closed pipes, closed stdin, invalid UTF-8, malformed and truncated lines, and multi-MB lines (`tests/test_chaos.py`, `tests/test_tail.py`) |
| Read-only | sqlite opens with `mode=ro` and reads by key or key range, never a `LIKE` scan; no code path writes outside `--out` and `.hcp/` |

Run them with `python3 -m unittest discover -s tests -t .`, `python3 bench/bench.py`, and `python3 bench/eval_continuity.py`.

## Limits

- Extraction is heuristic. `hcp` picks fields from records by rule. A dead end the session never stated plainly, in a failing command or in its own words, is not listed. The patterns are English only.
- Expect the blind score, not the tuned one, on your own sessions: about half of stated dead ends and a third of open suspicions carry over. Goals and next steps nearly always do. All eval cases are synthetic.
- The token estimator is calibrated, not exact. It over-counts Claude by about 16% on envelopes, so a 450-token envelope is about 388 real Claude tokens.
- A session that typed one request and then ran 30 MB of tools keeps that request as `goal`, but its middle is unread: the scan stops at its 32 MiB budget and says so in `provenance.truncated`.
- Cursor support is built from the documented store layout and synthetic fixtures; it has not yet run against a live Cursor install. `cursor-agent --resume` works only for chats the CLI started, not IDE chats.
- Harness stores are undocumented and change between releases. Each adapter is a single file with fixtures that mirror the record shapes it reads.

## Related work

Several tools convert or hand off sessions between harnesses, including `continues`, `nexthop`, `resume-from`, and `agent-handoff`. The Agent Client Protocol (ACP) connects editors to agents, and MCP connects agents to tools. HCP is a small, versioned envelope and a pressure signal that any of them could read or write. It is not a session converter.

## License

MIT. See [LICENSE](LICENSE).
