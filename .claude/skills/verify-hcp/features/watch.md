# Watch

`hcp watch` polls the repo's sessions and, when one crosses `--warn-pct` or hits a rate limit, writes `.hcp/latest.json` and `.hcp/HANDOFF.md` so the next harness can pick up.

## Sub-features

- `watch-once` checks once and exits.
- `watch-loop` polls every `--interval` seconds.

## How to get to it (user POV)

- Run `hcp watch --once` or `hcp watch --interval 5`.

## Driving it with evidence.sh

Preconditions:

- Sandbox env loaded, cwd `$SANDBOX/repo`; no `.hcp/` folder yet.

- **Once.** Run `evidence.sh watch -- hcpx watch --once --warn-pct 75`. Exit `1` (pressure found).
- **Files.** Run `python3 -m json.tool .hcp/latest.json` and `head -1 .hcp/HANDOFF.md`. JSON parses; Markdown starts with `# Handoff`.
- **Symlink refusal.** Replace `.hcp` with a symlink (`rm -rf .hcp && ln -s "$SANDBOX/evidence" .hcp`), run `evidence.sh watch-symlink -- hcpx watch --once`. Exit `3`; stderr says it refuses to write through the symlink; nothing new appears in the link target. Remove the link afterwards.

## Gotchas

- Below the threshold, `watch --once` writes nothing and exits 0.
