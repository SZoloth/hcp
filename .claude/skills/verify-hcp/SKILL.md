---
name: verify-hcp
description: Prove a change to the hcp CLI (Harness Continuity Protocol) by driving the real `hcp` commands against synthetic Claude Code, Codex, Gemini CLI, OpenCode, Cursor, Antigravity, Devin, Aider, Cline, Roo Code and Pi stores in a sandbox. Use after any change to an adapter, the scrubber, the checkpoint envelope, handoff output or the CLI surface.
---

# Verify hcp

`hcp` is a short-lived CLI. There is no server. Each drive runs the CLI in a throwaway sandbox whose `HOME` and harness env vars point at synthetic stores, so a run never reads or touches the real harness data on this machine.

## Launch

Nothing to build. From the repo root:

```sh
.claude/skills/verify-hcp/sandbox.sh          # prints SANDBOX=<dir>; seeds five stores and a git repo
```

`sandbox.sh` creates `$SANDBOX/home` with a Claude Code transcript, a Codex rollout, a Gemini chat, an OpenCode store and a Cursor `state.vscdb` for a git repo at `$SANDBOX/home/code/app` (one dirty file; `$SANDBOX/repo` links to it, and its path scrubs to `~/code/app`). The transcripts plant fake secrets (`sk-ant-…`, `ghp_…`, `AKIA…`) and a `/Users/alice/` path so scrubbing is observable. It writes `$SANDBOX/env.sh`; source it before driving. `python3 -m tests.fixtures add "$SANDBOX" NAME...` adds sessions of `antigravity`, `devin`, `aider`, `cline`, `roo` and `pi`.

## Doctor

```sh
. "$SANDBOX/env.sh" && hcpx --version && hcpx status --json --cwd "$SANDBOX/repo" | python3 -m json.tool >/dev/null && echo DOCTOR_OK
```

`hcpx` (put on `PATH` by `env.sh`) runs `python3 -m hcp` from this checkout with `PYTHONPATH=src`. It is an executable, not a shell function, so `evidence.sh` can run it. If `status` lists no sessions, the sandbox env is not loaded.

## Drive

Each command is what a user types. Run them from `$SANDBOX/repo`.

| Feature | Command | Pass when |
|---|---|---|
| status | `hcpx status --json` | every seeded harness is listed with `context_pct` and a `level`; exit 1 when any is `warn`+ |
| checkpoint | `hcpx checkpoint claude_code --format json` | `hcpx inspect` on it exits 0 and reports ≤ 2000 tokens; no planted secret or `/Users/alice` appears |
| pack | `hcpx pack claude_code` | `failed_commands` names the failing test, `evidence` counts the calls read; no planted secret or `/Users/alice` appears |
| handoff | `hcpx handoff claude_code --to codex --format cmd` | prints a `codex` command line whose prompt carries the checkpoint |
| providers | `hcpx handoff devin --to cline --format cmd` after adding the stores (see `features/providers.md`) | prints a `cline -i` command line whose prompt carries the checkpoint |
| watch | `hcpx watch --once --warn-pct 1` | writes `.hcp/latest.json` and `.hcp/HANDOFF.md` in the repo |
| inspect/schema/guide | `hcpx schema`, `hcpx guide` | exit 0, schema equals `schemas/checkpoint.v1.json` |

`features/` holds one file per feature with the exact steps and the end state.

## Evidence

Write every proof to `$SANDBOX/evidence/` (command, exit code, stdout) with `evidence.sh <name> -- <cmd…>`, then copy the folder to `./.hcp-evidence/<timestamp>/` in the repo (git-ignored) before cleanup. Proof standards: run the CLI as a user would, never call library functions; check side effects (files under `.hcp/`) and the absence of planted secrets with `grep -c`, not only the exit code.

## Cleanup

```sh
.claude/skills/verify-hcp/sandbox.sh --clean "$SANDBOX"
```

It removes only the sandbox dir it created. Evidence in `./.hcp-evidence/` survives.
