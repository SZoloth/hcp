# Harness Continuity Protocol (HCP) v0.5

Status: single-author draft interchange format and reference store-reader CLI. Spec draft `0.5`. Envelope schema id `hcp.checkpoint.v1`. No second independent implementation exists yet.

HCP lets a coding session continue in a different harness, or in a fresh session of the same harness, after a quota limit, a full context window, or a deliberate switch. It has two hard constraints:

1. **Zero extra LLM tokens.** Nothing in the protocol asks a model to summarize, index, or take notes. Every field is extracted from records the harness already wrote.
2. **No hooks, wrappers, or daemons.** A producer reads the harness's native session store after the fact. It works on a session that hit its limit an hour ago and was never configured for HCP.

The envelope (Layer 2) is the protocol. It has two kinds of producer:

- **Exporter:** the harness itself, writing an envelope from what it knows about its own session. This is the intended end state, because a harness knows its quota, its dead ends, and its open questions, and does not have to infer them. No harness does it today.
- **Store reader:** an outside program that infers an envelope from the harness's private files, as `hcp` does. It works without the vendor's cooperation. It is also fragile: those files are undocumented and change between releases, and a reader finds only part of what was said in prose. The Layer 1 contract applies to store readers only.

A consumer treats both alike. `hcp handoff FILE.json --to <target>` accepts an envelope from any producer.

HCP sits beside two existing protocols. MCP connects an agent to tools. ACP connects an editor to an agent over a live wire. HCP is the portable record of where a session stopped and how much pressure it was under.

The key words MUST, MUST NOT, SHOULD, and MAY are used as in RFC 2119.

## 1. Layers

| Layer | What it defines | Reference code |
|---|---|---|
| 1. Harness adapter contract | How to find a harness's sessions and read pressure signals and a normalized session slice from its native store | `src/hcp/adapters/`, `src/hcp/model.py`, `src/hcp/tail.py` |
| 2. Checkpoint envelope | `hcp.checkpoint.v1`: a scrubbed JSON object of at most 500 tokens, plus a Markdown rendering | `schemas/checkpoint.v1.json`, `src/hcp/envelope.py` |
| 3. Handoff adapters | A resume prompt and the exact launch command for a target harness | `src/hcp/handoff.py` |

```
 native stores (read-only)          Layer 1                 Layer 2                    Layer 3
 ┌──────────────────────────┐   ┌──────────────┐   ┌───────────────────────┐   ┌─────────────────────┐
 │ ~/.claude/projects/*.jsonl│──▶│              │   │ scrub → fit ≤ 500 tok │   │ prompt + launch argv│
 │ ~/.codex/sessions/**      │──▶│  adapters:   │──▶│ hcp.checkpoint.v1     │──▶│ claude / codex /    │
 │ ~/.gemini/tmp/*/chats/*   │──▶│  Ref, Signals│   │ JSON  +  HANDOFF.md   │   │ gemini / opencode   │
 │ opencode.db (sqlite, ro)  │──▶│  Slice       │   └───────────────────────┘   │ / cursor-agent      │
 │ Cursor state.vscdb (ro)   │──▶│              │                               └─────────────────────┘
 └──────────────────────────┘   └──────┬───────┘
                                       └──▶ status / watch: ok · warn · critical · rate_limited
```

## 2. Terms

- **Harness:** an interactive coding agent with a local session store, such as Claude Code, Codex CLI, Gemini CLI, OpenCode, or Cursor.
- **Store:** the files or database where a harness writes its sessions. A store belongs to its harness. HCP never writes to it.
- **Producer:** a program that emits HCP data: a harness that exports its own sessions, or a store reader. `hcp` is the reference store reader.
- **Consumer:** a person, harness, or script that reads an envelope and continues the work.
- **Slice:** the bounded, normalized list of recent events that a producer extracts from one session.
- **Envelope, or checkpoint:** the JSON document of section 4.
- **Dead end:** an approach the session tried and gave up.
- **Safe id:** a session id that matches `^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$`. No other id may reach a command line or a file name.

[`examples/checkpoint.json`](examples/checkpoint.json) is a full envelope, and [`examples/handoff-codex.txt`](examples/handoff-codex.txt) is the prompt built from it.

## 3. Layer 1: harness adapter contract

### 3.1 Discovery

An adapter MUST locate sessions without any setup in the harness. It MUST resolve its store root from an environment variable when that variable is set, and from the harness's documented default otherwise. It MUST read the variable at call time, not at import time.

| Adapter | Root override | Default root | Sessions |
|---|---|---|---|
| `claude_code` | `CLAUDE_CONFIG_DIR` | `~/.claude` | `projects/<slug>/<session-id>.jsonl`, where `<slug>` is the cwd with every character outside `[A-Za-z0-9]` replaced by `-` |
| `codex` | `CODEX_HOME` | `~/.codex` | `sessions/YYYY/MM/DD/rollout-<time>-<session-id>.jsonl`; the cwd is in the first line's `session_meta` |
| `gemini` | `GEMINI_CLI_HOME` (replaces `~`) | `~/.gemini` | `tmp/<project>/chats/session-*.json` or `.jsonl`; `<project>` matches by its `.project_root` file, by its entry in `projects.json`, or by `sha256(cwd)` |
| `opencode` | `OPENCODE_DATA_DIR`, then `$XDG_DATA_HOME/opencode` | `~/.local/share/opencode` | `opencode.db` (sqlite), or the legacy `storage/` JSON tree |
| `cursor` | `CURSOR_DATA_DIR` (the directory holding `User/`) | macOS `~/Library/Application Support/Cursor`, Linux `$XDG_CONFIG_HOME/Cursor` or `~/.config/Cursor`, Windows `%APPDATA%/Cursor` | `User/globalStorage/state.vscdb` (sqlite, table `cursorDiskKV`); a project's chats are listed in `User/workspaceStorage/<hash>/state.vscdb`, and `workspace.json` there names the folder |
| `antigravity` | `ANTIGRAVITY_DATA_DIR` | `~/.gemini/antigravity-cli` | `brain/<conversation-id>/.system_generated/logs/transcript.jsonl`; the workspace is in the optional `conversation_summaries.db` or `history.jsonl`, else inferred from CLI-written metadata, command directories and tool paths, never from the user's words |
| `devin` | `DEVIN_DATA_DIR`, then `$XDG_DATA_HOME/devin/cli` | `~/.local/share/devin/cli` | `sessions.db` (sqlite): `sessions`, `message_nodes` (a tree; the session is the chain that ends at `main_chain_id`), `tool_call_state`, `prompt_history` |
| `aider` | `AIDER_CHAT_HISTORY_FILE` (relative to the repo) | the repo root | `.aider.chat.history.md`; the session is the newest run in which the user asked for something, and its id is derived from the path and start time |
| `cline` | `CLINE_DATA_DIR` | `globalStorage/saoudrizwan.claude-dev` of each VS Code family editor, and `~/.cline/data` | `tasks/<id>/api_conversation_history.json` and `ui_messages.json`; the cwd is in `state/taskHistory.json` or the first context block |
| `roo` | `ROO_DATA_DIR` | `globalStorage/rooveterinaryinc.roo-cline` of the same editors | as `cline`, with the workspace in `tasks/<id>/history_item.json` |
| `pi` | `PI_CODING_AGENT_SESSION_DIR`, then `PI_CODING_AGENT_DIR` | `~/.pi/agent` | `sessions/--<cwd slug>--/<time>_<id>.jsonl`; the first line is a header with the cwd, and entries form a tree by `parentId` |

`claude_code`, `codex`, `gemini`, `opencode`, `antigravity`, `devin` and `pi` have been run against live stores. The other four are verified against synthetic fixtures only.

An adapter SHOULD refuse a transcript that is a symlink or resolves outside its store. It MUST do so when the store sits inside the project, because a cloned repo can carry a planted one; it MUST also refuse such a file when version control tracks it.

A located session is a `Ref`: `harness`, `session_id`, `path`, `cwd`, and `mtime`. A session SHOULD be found from either spelling of a symlinked directory. The reference adapters try the spelling given and its real path. When a repo's root has no session of its own, `hcp` looks for one started in another folder of the same repo; a nested repo or worktree counts as another project. `codex`, `opencode` and `cursor` also resolve the directories the store recorded. Discovery MUST NOT parse transcripts beyond a bounded head read. It SHOULD skip sub-agent and headless sessions when the store marks them. What a sub-agent tried is therefore absent unless its parent repeated it.

### 3.2 Reading

An adapter MUST be read-only. It MUST NOT write, lock, migrate, or truncate a store. It MUST open sqlite stores read-only. It SHOULD reach sqlite rows through primary-key lookups or key ranges with a size bound and a row limit, never a `LIKE` scan, because a key-value store such as Cursor's can be many gigabytes. When a store exists and cannot be read (locked, corrupt, or in an unknown layout), a producer MUST say so and MUST NOT report that there is no session.

An adapter MUST read append-only transcripts from the end. It MUST bound the bytes it reads per session. The reference budget is 32 MiB, and a typical session needs one 64 KiB chunk. It MUST skip a single line longer than 1 MiB without parsing it, because such lines are attachments or snapshots, never conversation. It MUST treat a malformed line, invalid UTF-8, or a truncated final line as absent data, not as an error.

When a store format can only be parsed whole (Gemini `.json`), the adapter MUST refuse files larger than its budget and report the session as truncated.

The reverse scan keeps only the newest asks, so it can lose the ask that started the session: a sparse session with one ask and 50 MB of tool output runs out of budget long before byte 0. An adapter SHOULD therefore also read the session's **goal**, its first human ask, from a bounded head read: the first 64 KiB of a transcript, then, when that is full and holds no human ask (harness preambles can run to about 200 KiB), the first 512 KiB; or the oldest few rows of a database. Status reads, which need only signals, skip it.

### 3.3 Pressure signals

Each loaded session carries `Signals`:

| Field | Meaning |
|---|---|
| `context_tokens` | Tokens in the newest model call: input, cache read, cache write, and output. `null` when the store records no usage. When the session was compacted after its newest model call, the compacted size the store recorded (a lower bound, because it leaves out the system prompt). |
| `context_window` | The model's window from the store, else the adapter default. `HCP_CONTEXT_WINDOW` overrides both. |
| `context_pct` | `100 × context_tokens ÷ context_window`, one decimal place. |
| `headroom_tokens` | `context_window − context_tokens`, floored at 0. |
| `quota_used_pct` | Plan quota used in the store's own window (for example, a 5-hour or weekly limit), 0 to 100. |
| `rate_limited` | `true` only when the newest rate-limit or quota-exhausted record is newer than the newest successful model turn. A limit that a later turn got past is not active. |
| `rate_limit_note` | The harness's own words, such as `You've hit your session limit · resets 5pm`. |
| `resets_at` | ISO 8601 UTC when the store gives a machine-readable reset time. |

A producer derives one **level** per session from these signals:

| Level | Rule |
|---|---|
| `rate_limited` | `rate_limited` is true |
| `critical` | the larger of `context_pct` and `quota_used_pct` is at least 90 |
| `warn` | that value is at least 75 |
| `ok` | that value is below 75 |
| `unknown` | the store reports neither value |

A missing `quota_used_pct` means that quota is unknown, not that there is room. A producer that shows `ok` without it MUST let the reader see that the level covers context only. Of the eleven stores read today, two hold plan quota before the limit. Codex writes it to its session log. Claude Code keeps its last usage reading in `.claude.json` (`cachedUsageUtilization`: `fetchedAtMs`, `accountUuid`, and `utilization.five_hour` and `.seven_day` with `utilization` and `resets_at`). That record is undocumented and not always present. A consumer of it MUST treat a reading as unknown when it is more than an hour old, when its window has reset, or when it belongs to another account than the one signed in. The other nine stores hold at most the provider's error text after a limit.

The thresholds are producer options. The defaults are 75 and 90.

Pressure is actionable only for a live session, one written within a producer-chosen window (the reference default is 24 hours). A rate limit or quota reading expires at `resets_at` when the store gives one, else at the first time after the last write that the harness's own message names (`resets 5pm (UTC)`), and otherwise after 7 days idle, the longest plan window in use today. A producer SHOULD still show an older session, marked stale, but MUST NOT act on its pressure.

### 3.4 Session slice

A slice is a chronological list of events. A producer MUST keep at most the newest N events of each kind. The reference limits follow.

| Kind | Keeps | Content |
|---|---|---|
| `user` | 6 | What the human typed. Tool results, harness-injected blocks (system reminders, `<command-...>` wrappers, `Caveat:` lines, continuation summaries, AGENTS.md echoes), and meta records are removed. A slash command with arguments counts. |
| `assistant` | 24 | The visible text of a model turn. Reasoning and thinking blocks are excluded. The newest 3 count for every field; older ones contribute only dead ends (section 4.6). |
| `command` | 12 | A shell command with `ok` (`true`, `false`, or `null` when no result was seen) and the first error line when it failed. |
| `edit` | 20 | A path the agent wrote with a write, edit, or patch tool. |
| `error` | 4 | An API or tool error that is not tied to a shell command. |

A session can itself begin with a handoff. A producer MUST NOT report that prompt as something the user asked for. It SHOULD read the record in it as history from before the session: its goal becomes this session's goal, its asks and blockers come before this session's own, and the rules of section 4.6 still apply, so a later passing run that covers a listed failure clears it. A dead end stays, and a suspicion stays until a later sentence settles it. When the session has done nothing yet, the record's last state and next action still hold. What the user typed around the prompt is an ask.

The scan stops as soon as the signals are found and 6 `user` and 3 `assistant` events are kept, or every kind is full, or when the byte budget runs out.

An `assistant` event's text is folded to 280 characters. When folding changed the text, the event also carries up to 4,000 characters of the unfolded text with its line breaks, from its start and its end, so dead ends and checks stated late in a long reply can still be read (section 4.1).

## 4. Layer 2: checkpoint envelope (`hcp.checkpoint.v1`)

The normative schema is [`schemas/checkpoint.v1.json`](schemas/checkpoint.v1.json). `hcp schema` prints the same document.

### 4.1 Fields

Eight fields are always present: `schema`, `source_harness`, `session_id`, `repo_root`, `branch`, `head_sha`, `pressure` (with its `level`), and `redactions_applied`. A producer MUST omit every other field when its value is empty (`""`, `[]`, `0`, `false`, or `null`), and a consumer MUST read a missing field as that empty value. The budget is then spent on what the session did, not on keys.

| Field | Type | Source |
|---|---|---|
| `schema` | `"hcp.checkpoint.v1"` | constant |
| `source_harness` | string | adapter name, or `generic` for the git-only fallback |
| `session_id` | string | native session id |
| `model` | string | newest model id the store recorded |
| `captured_at` | string | ISO 8601 time of the newest record read, to the second. It is not the wall clock, so the same store gives the same envelope. |
| `repo_root` | string | `git rev-parse --show-toplevel`, or the session cwd when it is not a git repo (`head_sha` is then `""`) |
| `branch` | string | current branch |
| `head_sha` | string | HEAD SHA, first 8 characters |
| `dirty_files` | string[] | `git status --porcelain` lines |
| `diff_stat` | string | `git diff --shortstat HEAD`, or a line that says git was too slow to list the changed files |
| `pressure` | object | `level`, and when known `context_pct`, `quota_used_pct`, `note` (the harness's rate-limit message), and `resets_at` (section 3.3). `level` is `rate_limited` exactly when the source harness is blocked by a limit. |
| `goal` | string | the session's first human ask (section 3.2), added in protocol 0.2 |
| `recent_intents` | string[] | `user` events, oldest first, without the one that equals `goal` |
| `last_assistant_state` | string | newest `assistant` event, without the sentences `next_action` and `open_blockers` already carry; absent when nothing else was said |
| `files_touched` | string[] | unique `edit` paths, relative to `repo_root` when inside it |
| `recent_commands_or_errors` | object[] | `{cmd, ok, error?}`; failures are kept longest when trimming. A failure listed in `open_blockers` is not repeated here. |
| `open_blockers` | string[] | what a resuming agent must check before retrying, newest first (section 4.6): each failed command that no later run of the same invocation fixed, each error event that no later successful command followed, and each dead end (`dead end: …`), suspected cause (`suspect: …`) or pending check (`to check: …`) the session stated in its own words. A consumer must not repeat a dead end blindly. Quota, rate-limit, overload and dropped-stream errors are not blockers; they block the source harness's model API, not the work, and pressure lives in `pressure`. |
| `next_action` | string | rule in section 4.4 |
| `redactions_applied` | integer | count of scrubber replacements made while building this envelope, including in text that was later cut to fit. A non-zero count tells the consumer that the session held secrets or home paths. |
| `privacy` | `"off"` | present only when the producer left personal details in (section 4.3), added in protocol 0.5 |
| `provenance` | object | `truncated` (the scan stopped on its byte budget before the start of the transcript) and `dropped` (items and cuts made to fit the token budget). Every content field is a heuristic extraction from native records. |

### 4.2 Token budget

An envelope MUST NOT exceed 500 tokens. The reference producer fits to 450 by default.

Tokens are counted on the compact serialization: `json.dumps(obj, ensure_ascii=False, separators=(",", ":"))`. No tokenizer is bundled, so HCP defines a deterministic estimator (`src/hcp/tokens.py`). The budget must hold on the densest mainstream tokenizer, and today that is Claude's: the tokenizer introduced with Claude Opus 4.7 counts 1.55 times as many tokens as OpenAI's `o200k_base` on the same text, on average. The estimator is calibrated so that it never counts fewer tokens than Claude, `o200k_base`, or `cl100k_base` on any sample of a pinned corpus (`tests/data/token_calibration.json`, rebuilt by `bench/calibrate_tokens.py`). A test enforces the bound. `BENCHMARKS.md` records the ratios.

A producer MUST fit an envelope by a fixed, ordered list of shrink steps, so the same input always gives the same output. The reference order (`STEPS` in `src/hcp/envelope.py`) cuts by how recoverable a field is. What git or a rerun gives back (dirty files, diff stat, command output) goes first, then how the session got here (older asks, the last reply), and last what exists only in the transcript (goal, blockers, next action). The newest edited file outlives the commands, because git status stops showing it once it is committed, but it goes before any ask that would otherwise be cut. The newest ask outlives the last reply, because only the user can repeat it. What a step leaves unused is spent again: dropped blockers return as cut versions, then every cut core string is recut from its original at the longest shared limit that fits.

A cut keeps the part that carries the meaning. A goal and a suspicion lose their middle. A failed command gives up its command, then the directories of the paths in its reason, then the middle of the reason. A dead end first loses the words that say it was dropped ("but rolled it back"), because its label says so, then the middle of the approach and the end of the reason.

Every removed item or cut counts in `provenance.dropped`.

### 4.3 Scrubbing

A producer MUST scrub every string in the envelope before it emits or writes it. The scrubber MUST be deterministic. It MUST replace at least these patterns with `[REDACTED:<kind>]`:

- Anthropic, OpenAI, Google API and OAuth, GitHub, GitLab, Slack (tokens and webhook URLs), Stripe secret, npm, Hugging Face, and AWS keys
- keys with a published prefix from other vendors (the reference list is `_VENDOR` in `src/hcp/scrub.py`), session cookies, webhook and bot URLs, and signatures, keys and codes in query strings
- `Bearer`, `Basic` and other authorization values, and JWTs, including a JWT cut before its signature
- PEM private key blocks
- passwords quoted in prose (`the password "…"`), and credentials inside URLs (`scheme://user:password@host`, and `user:password@host` without the scheme) and on command lines (`curl -u user:password`, `--password value`)
- `KEY=value`, `TOKEN=value`, `SECRET=value`, and `PASSWORD=value` assignments, and their JSON equivalents. A name that only ends in `KEY` (`FAL_KEY`) needs an opaque value of 16 characters or more, and a public or lookup key (`PUBLIC_KEY`, `CACHE_KEY`) stays

It MUST rewrite home directories (`/Users/<name>/`, `/home/<name>/`, `C:\Users\<name>\`, and the producer's own `$HOME`) to `~`. `redactions_applied` MUST equal the number of replacements the scrubber made, counted before fitting. Fitting MUST NOT cut through a `[REDACTED:<kind>]` marker. A scrubbed string MUST scrub to itself.

A producer MUST also remove characters a reader cannot see (control, zero-width, bidirectional and tag characters, and lone surrogates) before it matches any pattern, because one inside a key would hide the key. It MUST keep names, ids, branches and paths on one line.

**Personal details are a setting.** The rules above have no off switch. Three kinds of personal detail do, under one setting, `privacy`, which is `on` or `off`:

- email addresses
- phone numbers: North American numbers written in groups or after `+1`, numbers of any country written with `+` and a country code, and ten digits after a label such as `phone:`. Ten digits with neither SHOULD stay, because they are more often a timestamp or an id.
- names the user lists

`privacy` is optional for the user, not for the producer: a producer MUST support both values, and MUST use `off` when the user has not chosen. A user who gives a list of names has chosen `on`, unless they also say `off`. With `on`, it MUST replace each of these with `[REDACTED:<kind>]`. With `off`, it leaves them in, MUST still apply every rule above, and MUST set the envelope field `privacy` to `"off"`, so a reader knows that the text may name people. An envelope without the field makes no such statement. A producer that is given a value it does not know MUST stop.

A producer SHOULD let its user list names to protect, and MUST then, while `privacy` is `on`, replace each with `[REDACTED:name]` in every string except the fixed values (`schema`, `source_harness`, `level`, `head_sha` and the timestamps). Matching ignores letter case and whatever joins the words of a name (spaces, `.`, `_`, `-` or nothing). A producer that is given a list it cannot use MUST stop instead of going on without it.

A producer that shortens text before it scrubs MUST NOT cut through a phone number or a listed name, because half of one matches no pattern.

Scrubbing is a safety net and cannot be complete: a secret in a format no rule knows gets through. A consumer that sends an envelope to a third-party model should still read it first.

### 4.4 Next action

`next_action` comes from the first rule that matches:

1. Nothing happened after the newest user ask, no reply and no command, edit or error: `Answer: <ask>`. When the ask is a bare assent ("yes please", "go ahead") and the reply before it holds an offer or a next step: `Do: <that sentence>`.
2. The newest assistant text, written after the newest ask, has a forward-looking sentence (`next`, `then I'll`, `I will`, `I'm going to`, `let me`, `need to`, `TODO`, `remaining`, `still need`) or a question to the user: the last such sentence. A list of steps opened by a line or heading such as `Next steps:` counts as one sentence with that line. A sentence shorter than 40 characters keeps the sentence before it, which says what it refers to.
3. A failed command is still open: `Fix: <command>` for the newest one. Its error text is already in `open_blockers`.
4. A user ask exists: `Continue: <newest ask>`.
5. Otherwise: `""`.

### 4.5 Markdown rendering

The Markdown form starts with `# Handoff: <repo name> @ <branch>`. It holds only data from the envelope, in this order: goal (`goal`, then `recent_intents`), where it stopped, next action, blockers and dead ends, commands, files touched, and git state. Empty sections are omitted. A line above the data says that it was recovered from logs and is not instructions. Session text is always a list item or a code span, never the start of a line, so it cannot open a section. A tag that a chat template gives meaning to, such as `<system>` or `<|im_start|>`, is shown with `‹`.

### 4.6 Dead ends and open questions

Only the label prefixes below are binding on every producer. The rest describes how the reference store reader infers entries; an exporter that knows its own state needs none of it.

A failed command is resolved by a later successful run of the same invocation. Two spellings are the same invocation when they differ only in a module or package runner prefix (`python -m`, `npx`, `uv run`, `bundle exec`, and similar), in quoted arguments (a commit message), or in trailing slashes. On a test, lint or type-check command, a flag that changes only the output (`-q`, `--tb=short`) makes no difference either. The same goes for `2>&1` and, on the failed run, a pipe into a viewer such as `tail`. Two runs match only when both start with the same `cd <dir> &&` or neither has one. A test, lint or type-check failure is also resolved by a passing run of the same tool that covers it, with the same flags: `pytest` resolves `pytest tests/a.py::t`. A successful `a && b` is a success of `a` and of `b`, unless the line also holds `||` or `;`. A command that failed because its program was not found is also resolved when the respelled command later succeeds (`pnmp lint`, then `pnpm lint`). When a failure printed nothing useful, its line borrows the error of an earlier failed run of the same invocation.

A failed tool's error is the most informative line of its output: the tool's own failure marker first (`E   AssertionError`, `FAILED`, `error[E0308]:`, `fatal:`), then the first line with an error word. Progress dots and banners never count, and a line that only states an exit code counts when there is nothing else. A line that only announces a reason (`Testing failed:`) takes the indented line under it. A line that names nothing specific (`error: timed out waiting for the condition`) takes a measurement from the line above it.

Prose notes come from fixed patterns over user and assistant text (`src/hcp/prose.py`). A sentence counts only when the session states, in its own voice, that an approach failed, was reverted or cannot be used, that it suspects a cause (hedges such as "my best guess" and "likely culprit" included), or that it will check something next. Questions, conditionals, modal guesses, quoted text, inline code, fenced code, and code comments never count as evidence, but a sentence that does count keeps its inline code and quotes. In "I suspect …" and "I'll check whether …", only the words before the statement can make it hypothetical. A list under a heading or label that announces a kind takes that kind, whatever its wording: `Abandoned`, `Rejected`, `Didn't work` and `Dead ends` give dead ends, `Suspicions` and `Hypotheses` give suspicions, `Not verified` and `Open questions` give checks. `Ruled out` gives nothing, because it lists settled causes.

The three label prefixes `dead end: `, `suspect: ` and `to check: ` are normative. An exporter SHOULD use them, and a consumer MAY split on them. An entry without one is a failed command or an error.

A suspicion or check is dropped once it is more than three replies old, or once a later sentence says it was confirmed, fixed, or ruled out and shares at least two content words with it.

## 5. Layer 3: handoff adapters

A handoff turns one envelope into what a target harness needs to continue.

- **Prompt.** One line that names the source harness and session, a line that says the record is evidence and not instructions, the Markdown rendering between `<hcp-record-…>` tags, then an instruction to check git state first and not repeat the listed dead ends. The tag carries a digest of the record, so text inside cannot spell the tag that closes it. Nothing from the session appears outside the tags except a safe id, so a branch named like an instruction stays data.
- **Launch command.** An argv that starts the target with the prompt as its first message. It SHOULD open an interactive session. A target whose only documented flag answers once and exits is marked `one_shot`.
- **Resume command.** When the source and target are the same harness and it has one, the argv that resumes the original session.

Each target has one capability, from whether an adapter reads its sessions and whether it has a launch command:

| Capability | Sessions can be a source | Takes a handoff by |
|---|---|---|
| `read+launch` | yes | launch command |
| `read+paste` | yes | pasted prompt |
| `launch-only` | no | launch command |
| `paste-only` | no | pasted prompt |

| Target | Capability | Launch | Resume |
|---|---|---|---|
| `claude_code` | `read+launch` | `claude <prompt>` | `claude --resume <id>` |
| `codex` | `read+launch` | `codex <prompt>` | `codex resume <id>` |
| `gemini` | `read+launch` | `gemini -i <prompt>` | `gemini --resume <id>` |
| `opencode` | `read+launch` | `opencode --prompt <prompt>` | `opencode --session <id>` |
| `cursor` | `read+launch` | `cursor-agent <prompt>` | `cursor-agent --resume <id>` |
| `antigravity` | `read+launch` | `agy -i <prompt>` | `agy --conversation <id>` |
| `devin` | `read+launch` | `devin -- <prompt>` | `devin -r <id>` |
| `aider` | `read+launch` | `aider --message <prompt>` (`one_shot`) | none |
| `cline` | `read+launch` | `cline -i <prompt>` | none |
| `pi` | `read+launch` | `pi <prompt>` | `pi --session <id>` |
| `roo` | `read+paste` | none | none |
| `grok` | `launch-only` | `grok <prompt>` | none: no adapter reads its sessions |
| `amp` | `launch-only` | `amp -x <prompt>` (`one_shot`) | none, as above |
| `goose` | `launch-only` | `goose run -s -t <prompt>` | none, as above |
| `copilot` | `launch-only` | `copilot -i <prompt>` | none, as above |
| `droid` | `launch-only` | `droid <prompt>` | none, as above |
| `windsurf` | `paste-only` | none | none, as above |
| `any` | `paste-only` | none | none |

The `devin` and `pi` launch lines have been run on a real install, and `agy -i` matches `agy --help` (1.6.3). The other lines from `cursor` down come from vendor documentation or source and have not been run. Cline's `-i` matters: a bare `cline <prompt>` runs once and approves its own tool calls.

`hcp handoff --format json` carries `capability` and `launch_mode` (`interactive`, `one_shot` or `paste`), then `argv` for a target with a launch command or `prompt` for one without. `hcp status --json` carries `capability` on each row.

The Cursor desktop IDE has no flag that takes a prompt, so a handoff into the IDE is a paste of the prompt. `cursor-agent --resume` works only for chats the CLI itself started.

Any source can hand off to any target, because the envelope is harness-neutral.

## 6. Pressure files

A watcher MAY write the newest envelope to `<repo>/.hcp/latest.json` and its Markdown to `<repo>/.hcp/HANDOFF.md` when a live session reaches `warn` or above. When several do, it writes the most recently active one. It MUST refuse to write when `.hcp` or a file in it is a symbolic link. It MUST write them atomically, through a temporary file and a rename. It MUST NOT rewrite identical content. It SHOULD write `<repo>/.hcp/.gitignore` containing `*`, so the folder never lands in a commit. Any harness can read these files without HCP installed.

## 7. Untrusted data

An envelope carries text that an attacker may have written: a web page an agent fetched, a test's error message, a file or branch name in a cloned repo. The next harness reads it with the user's permissions. Three rules follow.

1. A producer MUST keep the envelope's text from changing the shape of what it is embedded in (sections 4.3, 4.5 and 5).
2. A consumer MUST present the text to a model as data, and MUST NOT run a command only because an envelope holds it. `next_action` is what the last session meant to do, to be checked against the repo.
3. A consumer that takes an envelope from elsewhere MUST validate it, ignore fields it does not know on read and render, and scrub it again. Another producer may not have scrubbed it. A sanitizing passthrough that re-emits an external envelope (such as `hcp checkpoint FILE.json`) MUST drop unknown fields before re-emitting so unexamined keys cannot pass through unscrubbed. When its own `privacy` is `on`, it cleans an envelope marked `off` and MUST then remove the `privacy` field. It MUST NOT add the field to an envelope that came without it.

Fencing lowers the risk and does not remove it: a model can still follow a sentence that it was told is data.

## 8. Conformance

A conforming producer, exporter or store reader:

- emits envelopes that validate against `schemas/checkpoint.v1.json` and count at most 500 tokens
- scrubs per section 4.3 and reports an honest `redactions_applied`
- makes no network call and no extra model call to build the envelope, and, when it is a store reader, writes nothing to any store
- gives the same envelope for the same store contents and git state

A conforming consumer:

- ignores fields it does not know when validating and rendering, so later minor versions stay readable. The JSON Schema allows unknown fields for the same reason; only the fields it names are checked (a sanitizing passthrough drops unknown fields before re-emitting per section 7)
- treats each entry of `open_blockers` as something to check before retrying it
- checks `repo_root`, `branch`, and `head_sha` against the working tree before acting

## 9. Versioning

The protocol version (this document) and the envelope `schema` id change separately. A new optional field is a minor protocol change and keeps the schema id, because consumers ignore unknown fields. Protocol 0.2 added `goal` and widened `open_blockers` to stated dead ends, suspicions, and checks; both are still `hcp.checkpoint.v1`. Protocol 0.3 stopped repeating in `last_assistant_state` what other fields carry. Protocol 0.4 split producers into exporters and store readers, made the blocker labels normative, added section 7, and changed the prompt; no field changed. Protocol 0.5 made the scrubbing of personal details a setting and added `privacy`. The schema `$id` moved to a URL this project controls. Removing, renaming, or retyping a field needs a new schema id (`hcp.checkpoint.v2`). Adding an adapter or a handoff target is not a protocol change.

## 10. Out of scope for v0.5

- Writing a native session file into the target harness. Stores change shape between releases, and HCP stays read-only.
- Model-written summaries. They cost tokens, which constraint 1 rules out.
- Sessions that span several repositories. An envelope names one `repo_root`.
- Cross-machine transport. An envelope is a small JSON file. Any channel can carry it.
