# Handoff

`hcp handoff <source> --to <target>` emits what you need to continue in another harness: a resume prompt, the checkpoint as JSON, or the exact launch command.

## Sub-features

- `ho-prompt` prints the paste-ready prompt.
- `ho-cmd` prints the target launch command.
- `ho-json` prints the checkpoint plus target metadata.

## How to get to it (user POV)

- Run `hcp handoff claude_code --to codex --format prompt|cmd|json`.

## Driving it with evidence.sh

Preconditions:

- Sandbox env loaded, cwd `$SANDBOX/repo`.

- **Command.** Run `evidence.sh ho-cmd -- hcpx handoff claude_code --to codex --format cmd`. Exit `0`; stdout starts with `codex`.
- **Cursor target.** Run `evidence.sh ho-cursor -- hcpx handoff opencode --to cursor --format cmd`. Exit `0`; stdout starts with `cursor-agent`.
- **Prompt.** Run `evidence.sh ho-prompt -- hcpx handoff claude_code --to gemini`. Stdout carries the branch and the last messages; no planted secret.
- **No session.** Run `evidence.sh ho-none -- hcpx handoff --to codex --cwd /`. Exit `1`; stdout is empty and stderr says that no session was found.
- **Bad target.** Run `evidence.sh ho-bad -- hcpx handoff claude_code --to nope`. Exit `2`; stderr names the valid targets.

## Gotchas

- `--clipboard` needs `pbcopy`, `wl-copy` or `xclip`; without one it exits 3 and still prints to stdout.
