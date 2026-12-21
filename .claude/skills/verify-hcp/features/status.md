# Status

`hcp status` lists recent sessions for the current repo across every harness with context fill, token headroom and rate-limit state, and exits 1 when any session is under pressure.

## Sub-features

- `status-table` prints one line per session.
- `status-json` emits the same data as JSON.
- `status-filter` limits output to one harness.

## How to get to it (user POV)

- Run `hcp status` inside a repo.
- Run `hcp status --json` or `hcp status --harness codex`.

## Driving it with evidence.sh

Preconditions:

- Sandbox env loaded, cwd `$SANDBOX/repo`.

- **Table.** Run `evidence.sh status -- hcpx status`. Exit `1`; the `claude_code` line shows `rate_limited`.
- **JSON.** Run `evidence.sh status-json -- hcpx status --json`. Stdout parses; each of the five harnesses appears with `context_pct` and `level`.
- **Filter.** Run `evidence.sh status-codex -- hcpx status --harness codex --json`. Only `codex` sessions appear; exit `0`.

## Gotchas

- Exit 1 means pressure was found, not a crash. A crash is exit 3.
