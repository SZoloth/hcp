# Providers

Six adapters (`antigravity`, `devin`, `aider`, `cline`, `roo`, `pi`) read stores that the sandbox does not seed by default. Every target has a capability: `read+launch`, `read+paste`, `launch-only` or `paste-only`.

## Driving it with evidence.sh

Preconditions:

- Sandbox env loaded, cwd `$SANDBOX/repo`.
- From the checkout: `PYTHONPATH=src:. python3 -m tests.fixtures add "$SANDBOX" antigravity devin aider cline roo pi`.

- **Status.** Run `evidence.sh pv-status -- hcpx status --json`. All eleven harnesses are listed; `capability` is `read+paste` for `roo` and `read+launch` for the rest.
- **Checkpoint.** For each of the six, run `evidence.sh pv-cp-NAME -- hcpx checkpoint NAME`. Exit `0`; `hcpx inspect` on the output exits `0`; the last of `messages` names `test_token`; no planted secret (`sk-ant-`, `ghp_`, `AKIA`, `eyJhbGci`) and no `SECRET-THOUGHT`.
- **Command.** Run `evidence.sh pv-cmd -- hcpx handoff devin --to agy --format cmd`. Exit `0`; stdout starts with `agy -i`.
- **Paste target.** Run `evidence.sh pv-paste -- hcpx handoff pi --to roo --format cmd`. Exit `2`; stderr says it has no launch command. With `--format json`, exit `0` and `prompt` in place of `argv`.
- **No reader.** Run `evidence.sh pv-noread -- hcpx checkpoint grok`. Exit `2`; stderr says there is no adapter.
- **Refused log.** Run `git add -f .aider.chat.history.md`, then `evidence.sh pv-tracked -- hcpx checkpoint aider`. Exit `3`; stderr says it is committed to git.

## Gotchas

- These stores are synthetic. A pass here says nothing about a live install of the harness.
