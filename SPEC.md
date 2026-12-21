# Harness Continuity Protocol (HCP) v0.3

Status: draft for review. Protocol version `0.3`. Envelope schema id `hcp.checkpoint.v1`.

HCP lets a coding session continue in a different harness, or in a fresh session of the same harness, after a quota limit, a full context window, or a deliberate switch. It has two hard constraints:

1. **Zero extra LLM tokens.** Nothing in the protocol asks a model to summarize, index, or take notes. Every field is extracted from records the harness already wrote.
2. **No hooks, wrappers, or daemons.** A producer reads the harness's native session store after the fact. It works on a session that hit its limit an hour ago and was never configured for HCP.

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
- **Producer:** a program that reads stores and emits HCP data. `hcp` is the reference producer.
- **Consumer:** a person, harness, or script that reads an envelope and continues the work.
- **Slice:** the bounded, normalized list of recent events that a producer extracts from one session.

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

A located session is a `Ref`: `harness`, `session_id`, `path`, `cwd`, and `mtime`. A session SHOULD be found from either spelling of a symlinked directory. The reference adapters try the spelling given and its real path. `codex`, `opencode` and `cursor` also resolve the directories the store recorded. Discovery MUST NOT parse transcripts beyond a bounded head read. It SHOULD skip sub-agent and headless sessions when the store marks them.

### 3.2 Reading

An adapter MUST be read-only. It MUST NOT write, lock, migrate, or truncate a store. It MUST open sqlite stores read-only. It SHOULD reach sqlite rows through primary-key lookups or key ranges with a size bound and a row limit, never a `LIKE` scan, because a key-value store such as Cursor's can be many gigabytes.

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

The thresholds are producer options. The defaults are 75 and 90.

Pressure is actionable only for a live session, one written within a producer-chosen window (the reference default is 24 hours). A rate limit or quota reading expires at `resets_at` when the store gives one, and otherwise after 7 days idle, the longest plan window in use today. A producer SHOULD still show an older session, marked stale, but MUST NOT act on its pressure.

### 3.4 Session slice

A slice is a chronological list of events. A producer MUST keep at most the newest N events of each kind. The reference limits follow.

| Kind | Keeps | Content |
|---|---|---|
| `user` | 6 | What the human typed. Tool results, harness-injected blocks (system reminders, `<command-...>` wrappers, `Caveat:` lines, continuation summaries, AGENTS.md echoes), and meta records are removed. A slash command with arguments counts. |
| `assistant` | 3 | The visible text of a model turn. Reasoning and thinking blocks are excluded. |
| `command` | 12 | A shell command with `ok` (`true`, `false`, or `null` when no result was seen) and the first error line when it failed. |
| `edit` | 20 | A path the agent wrote with a write, edit, or patch tool. |
| `error` | 4 | An API or tool error that is not tied to a shell command. |

The scan stops as soon as every kind is full and the signals are found, or when the byte budget runs out.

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
| `diff_stat` | string | `git diff --shortstat HEAD` |
| `pressure` | object | `level`, and when known `context_pct`, `quota_used_pct`, `note` (the harness's rate-limit message), and `resets_at` (section 3.3). `level` is `rate_limited` exactly when the source harness is blocked by a limit. |
| `goal` | string | the session's first human ask (section 3.2), added in protocol 0.2 |
| `recent_intents` | string[] | `user` events, oldest first, without the one that equals `goal` |
| `last_assistant_state` | string | newest `assistant` event, without the sentences `next_action` and `open_blockers` already carry; absent when nothing else was said |
| `files_touched` | string[] | unique `edit` paths, relative to `repo_root` when inside it |
| `recent_commands_or_errors` | object[] | `{cmd, ok, error?}`; failures are kept longest when trimming. A failure listed in `open_blockers` is not repeated here. |
| `open_blockers` | string[] | what a resuming agent must check before retrying, newest first (section 4.6): each failed command that no later run of the same invocation fixed, each error event that no later successful command followed, and each dead end (`dead end: …`), suspected cause (`suspect: …`) or pending check (`to check: …`) the session stated in its own words. A consumer must not repeat a dead end blindly. Quota, rate-limit, overload and dropped-stream errors are not blockers; they block the source harness's model API, not the work, and pressure lives in `pressure`. |
| `next_action` | string | rule in section 4.4 |
| `redactions_applied` | integer | count of scrubber replacements made while building this envelope, including in text that was later cut to fit. A non-zero count tells the consumer that the session held secrets or home paths. |
| `provenance` | object | `truncated` (the scan stopped on its byte budget before the start of the transcript) and `dropped` (items and cuts made to fit the token budget). Every content field is a heuristic extraction from native records. |

### 4.2 Token budget

An envelope MUST NOT exceed 500 tokens. The reference producer fits to 450 by default.

Tokens are counted on the compact serialization: `json.dumps(obj, ensure_ascii=False, separators=(",", ":"))`. No tokenizer is bundled, so HCP defines a deterministic estimator (`src/hcp/tokens.py`). The budget must hold on the densest mainstream tokenizer, and today that is Claude's: the tokenizer introduced with Claude Opus 4.7 counts 1.55 times as many tokens as OpenAI's `o200k_base` on the same text, on average. The estimator is calibrated so that it never counts fewer tokens than Claude, `o200k_base`, or `cl100k_base` on any sample of a pinned corpus (`tests/data/token_calibration.json`, rebuilt by `bench/calibrate_tokens.py`). A test enforces the bound. `BENCHMARKS.md` records the ratios.

A producer MUST fit an envelope by a fixed, ordered list of shrink steps, so the same input always gives the same output. The reference order (`STEPS` in `src/hcp/envelope.py`) cuts by how recoverable a field is. What git or a rerun gives back (dirty files, diff stat, command output) goes first, then how the session got here (older asks, the last reply), and last what exists only in the transcript (goal, blockers, next action). What a step leaves unused is spent again: dropped blockers return as cut versions, then every cut core string is recut from its original at the longest shared limit that fits.

A cut keeps the part that carries the meaning. A goal and a suspicion lose their middle. A failed command gives up its command, then the directories of the paths in its reason, then the middle of the reason. A dead end first loses the words that say it was dropped ("but rolled it back"), because its label says so, then the middle of the approach and the end of the reason.

Every removed item or cut counts in `provenance.dropped`.

### 4.3 Scrubbing

A producer MUST scrub every string in the envelope before it emits or writes it. The scrubber MUST be deterministic. It MUST replace at least these patterns with `[REDACTED:<kind>]`:

- Anthropic, OpenAI, Google API and OAuth, GitHub, GitLab, Slack (tokens and webhook URLs), Stripe secret, npm, Hugging Face, and AWS keys
- `Bearer` and `Basic` authorization values, and JWTs, including a JWT cut before its signature
- PEM private key blocks
- passwords quoted in prose (`the password "…"`), and credentials inside URLs (`scheme://user:password@host`) and on command lines (`curl -u user:password`, `--password value`)
- `KEY=value`, `TOKEN=value`, `SECRET=value`, and `PASSWORD=value` assignments, and their JSON equivalents
- email addresses

It MUST rewrite home directories (`/Users/<name>/`, `/home/<name>/`, `C:\Users\<name>\`, and the producer's own `$HOME`) to `~`. `redactions_applied` MUST equal the number of replacements the scrubber made, counted before fitting. Fitting MUST NOT cut through a `[REDACTED:<kind>]` marker. A scrubbed string MUST scrub to itself.

Scrubbing is a safety net, not a guarantee. A consumer that sends an envelope to a third-party model should still read it first.

### 4.4 Next action

`next_action` comes from the first rule that matches:

1. Nothing happened after the newest user ask, no reply and no command, edit or error: `Answer: <ask>`. When the ask is a bare assent ("yes please", "go ahead") and the reply before it holds an offer or a next step: `Do: <that sentence>`.
2. The newest assistant text, written after the newest ask, has a forward-looking sentence (`next`, `then I'll`, `I will`, `I'm going to`, `let me`, `need to`, `TODO`, `remaining`, `still need`) or a question to the user: the last such sentence. A list of steps opened by a line or heading such as `Next steps:` counts as one sentence with that line. A sentence shorter than 40 characters keeps the sentence before it, which says what it refers to.
3. A dead end exists: `Fix: <command>` for the newest one. Its error text is already in `open_blockers`.
4. A user ask exists: `Continue: <newest ask>`.
5. Otherwise: `""`.

### 4.5 Markdown rendering

The Markdown form starts with `# Handoff: <repo name> @ <branch>`. It holds only data from the envelope, in this order: goal (`goal`, then `recent_intents`), where it stopped, next action, blockers and dead ends, commands, files touched, and git state. Empty sections are omitted.

### 4.6 Dead ends and open questions

A failed command is resolved by a later successful run of the same invocation. Two spellings are the same invocation when they differ only in a module or package runner prefix (`python -m`, `npx`, `uv run`, `bundle exec`, and similar), in quoted arguments (a commit message), or in trailing slashes. A successful `a && b` is a success of `a` and of `b`. A command that failed because its program was not found is also resolved when the respelled command later succeeds (`pnmp lint`, then `pnpm lint`). When a failure printed nothing useful, its line borrows the error of an earlier failed run of the same invocation.

A failed tool's error is the most informative line of its output: the tool's own failure marker first (`E   AssertionError`, `FAILED`, `error[E0308]:`, `fatal:`), then the first line with an error word. Progress dots, banners, and exit-code lines never count. A line that only announces a reason (`Testing failed:`) takes the indented line under it. A line that names nothing specific (`error: timed out waiting for the condition`) takes a measurement from the line above it.

Prose notes come from fixed patterns over user and assistant text (`src/hcp/prose.py`). A sentence counts only when the session states, in its own voice, that an approach failed, was reverted or cannot be used, that it suspects a cause (hedges such as "my best guess" and "likely culprit" included), or that it will check something next. Questions, conditionals, modal guesses, quoted text, inline code, fenced code, and code comments never count as evidence, but a sentence that does count keeps its inline code and quotes. In "I suspect …" and "I'll check whether …", only the words before the statement can make it hypothetical. A suspicion or check is dropped once a later sentence says it was confirmed, fixed, or ruled out and shares at least two content words with it.

## 5. Layer 3: handoff adapters

A handoff turns one envelope into what a target harness needs to continue.

- **Prompt.** One line that names the source harness, session, repo, and branch, then the Markdown rendering, then an instruction to check git state first and not repeat the listed dead ends.
- **Launch command.** An argv that starts the target interactively with the prompt as its first message.
- **Resume command.** When the source and target are the same harness, the argv that resumes the original session.

| Target | Launch | Resume |
|---|---|---|
| `claude_code` | `claude <prompt>` | `claude --resume <id>` |
| `codex` | `codex <prompt>` | `codex resume <id>` |
| `gemini` | `gemini -i <prompt>` | `gemini --resume <id>` |
| `opencode` | `opencode --prompt <prompt>` | `opencode --session <id>` |
| `cursor` | `cursor-agent <prompt>` | `cursor-agent --resume <id>` |

The Cursor desktop IDE has no flag that takes a prompt, so a handoff into the IDE is a paste of the prompt. `cursor-agent --resume` works only for chats the CLI itself started.

Any source can hand off to any target, because the envelope is harness-neutral.

## 6. Pressure files

A watcher MAY write the newest envelope to `<repo>/.hcp/latest.json` and its Markdown to `<repo>/.hcp/HANDOFF.md` when a live session reaches `warn` or above. When several do, it writes the most recently active one. It MUST refuse to write when `.hcp` or a file in it is a symbolic link. It MUST write them atomically, through a temporary file and a rename. It MUST NOT rewrite identical content. It SHOULD write `<repo>/.hcp/.gitignore` containing `*`, so the folder never lands in a commit. Any harness can read these files without HCP installed.

## 7. Conformance

A conforming producer:

- emits envelopes that validate against `schemas/checkpoint.v1.json` and count at most 500 tokens
- scrubs per section 4.3 and reports an honest `redactions_applied`
- makes no network call and no model call, and writes nothing to any store
- gives the same envelope for the same store contents and git state

A conforming consumer:

- ignores fields it does not know, so later minor versions stay readable. The JSON Schema allows unknown fields for the same reason; only the fields it names are checked
- treats `open_blockers` as dead ends to check before retrying
- checks `repo_root`, `branch`, and `head_sha` against the working tree before acting

## 8. Versioning

The protocol version (this document) and the envelope `schema` id change separately. A new optional field is a minor protocol change and keeps the schema id, because consumers ignore unknown fields. Protocol 0.2 added `goal` and widened `open_blockers` to stated dead ends, suspicions, and checks; both are still `hcp.checkpoint.v1`. Protocol 0.3 stopped repeating in `last_assistant_state` what other fields carry. Removing, renaming, or retyping a field needs a new schema id (`hcp.checkpoint.v2`). Adding an adapter or a handoff target is not a protocol change.

## 9. Out of scope for v0.3

- Writing a native session file into the target harness. Stores change shape between releases, and HCP stays read-only.
- Model-written summaries. They cost tokens, which constraint 1 rules out.
- Cross-machine transport. An envelope is a small JSON file. Any channel can carry it.
