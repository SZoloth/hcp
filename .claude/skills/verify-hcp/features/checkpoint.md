# Checkpoint

`hcp checkpoint` turns the newest session for a repo into a scrubbed `hcp.checkpoint.v1` envelope under a token budget, as JSON or Markdown. `hcp inspect` validates one and prints its token breakdown.

## Sub-features

- `cp-json` emits the envelope as JSON.
- `cp-md` emits the Markdown handoff.
- `cp-scrub` removes planted secrets and home paths and counts them.
- `cp-inspect` validates and prints the budget.

## How to get to it (user POV)

- Run `hcp checkpoint [harness|session-id] [--format json|md] [--out FILE]`.
- Run `hcp inspect FILE`.

## Driving it with evidence.sh

Preconditions:

- Sandbox env loaded, cwd `$SANDBOX/repo`.

- **JSON.** Run `evidence.sh cp -- hcpx checkpoint claude_code --format json --out "$SANDBOX/evidence/cp.json"`. Exit `0`; the file exists.
- **Inspect.** Run `evidence.sh inspect -- hcpx inspect "$SANDBOX/evidence/cp.json"`. Exit `0`; total tokens ≤ 2000.
- **Scrub.** Run `grep -c -e sk-ant- -e ghp_ -e AKIA -e /Users/alice "$SANDBOX/evidence/cp.json"`. Prints `0`; `redactions_applied` > 0.
- **Calls after the last message.** Append a `Bash` call and its result to the sandbox's Claude transcript, then run `evidence.sh cp-after -- hcpx checkpoint claude_code`. `after_last_message` ends with that call and how it ended. In the Markdown it stands under `## Done after that last message`.
- **Cursor source.** Run `evidence.sh cp-cursor -- hcpx checkpoint cursor --format json`. Exit `0`; `source_harness` is `cursor`; no planted secret.
- **Markdown.** Run `evidence.sh cp-md -- hcpx checkpoint --format md`. Stdout starts with `# Handoff`.
- **Id prefix.** Run `evidence.sh prefix -- hcpx checkpoint 1111`. Exit `0`; `session_id` is the full Claude id `11111111-…`.
- **JSON inspect.** Run `evidence.sh inspect-json -- hcpx inspect "$SANDBOX/evidence/cp.json" --json`. `valid` is true and `tokens.total` ≤ 2000.

## Gotchas

- Without a harness argument, `checkpoint` picks the most recently active session in the repo.
