# hcp verification map

The maintained source for verifying what a user of `hcp` sees. Read this index, then use the matching feature file as the recipe.

## Baseline preconditions

- Create a sandbox with `.claude/skills/verify-hcp/sandbox.sh` and `. "$SANDBOX/env.sh"`.
- Work from `$SANDBOX/repo`, a git repo with one dirty file.
- The sandbox seeds one session per harness (`claude_code`, `codex`, `gemini`, `opencode`, `cursor`) whose cwd is `$SANDBOX/repo`. The Claude transcript sits at 82% context fill and ends in a rate-limit record; the others sit below 50%.
- Never run a drive without the sandbox env loaded: `hcp` would read the real stores in `$HOME`.

## Driving conventions

- Run each command through `hcpx` (this checkout) and record it with `evidence.sh`.
- Treat every command as literal.

## Proof and skip reporting

- CLI proof is the command, stdout, stderr and exit code.
- File proof is a second read of the written file.
- Scrub proof is `grep -c` of each planted secret returning 0.
- Report a skipped entry point as skipped, never as verified through another path.

## Features

- [Status](./status.md): pressure levels across harnesses.
- [Checkpoint](./checkpoint.md): scrubbed, budgeted envelope in JSON and Markdown; `inspect`.
- [Handoff](./handoff.md): resume prompt and target command for any harness pair.
- [Providers](./providers.md): the six adapters whose stores the sandbox does not seed by default, and the capability of every target.
- [Watch](./watch.md): writes `.hcp/latest.json` and `.hcp/HANDOFF.md` under pressure.
