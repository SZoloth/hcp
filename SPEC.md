# Harness Continuity Protocol (HCP) v0.6

Status: single-author draft interchange format and reference store-reader CLI. Spec draft `0.6`. Envelope schema id `hcp.checkpoint.v1`. No second independent implementation exists yet.

HCP lets a coding session continue in a different harness, or in a fresh session of the same harness, after a quota limit, a full context window, or a deliberate switch. It has two hard constraints:

1. **Zero extra LLM tokens.** Nothing in the protocol asks a model to summarize, index, or take notes. Every field is copied or computed from records the harness already wrote.
2. **No hooks, wrappers, or daemons.** A producer reads the harness's native session store after the fact. It works on a session that hit its limit an hour ago and was never configured for HCP.

The envelope (Layer 2) is the protocol. It has two kinds of producer:

- **Exporter:** the harness itself, writing an envelope from what it knows about its own session. This is the intended end state, because a harness knows its own quota, sessions and records, and does not have to reverse-engineer them. No harness does it today.
- **Store reader:** an outside program that infers an envelope from the harness's private files, as `hcp` does. It works without the vendor's cooperation. It is also fragile: those files are undocumented and change between releases. The Layer 1 contract applies to store readers only.

A consumer treats both alike. `hcp handoff FILE.json --to <target>` accepts an envelope from any producer.

HCP sits beside two existing protocols. MCP connects an agent to tools. ACP connects an editor to an agent over a live wire. HCP is the portable record of where a session stopped and how much pressure it was under.

The key words MUST, MUST NOT, SHOULD, and MAY are used as in RFC 2119.

## 1. Layers

| Layer | What it defines | Reference code |
|---|---|---|
| 1. Harness adapter contract | How to find a harness's sessions and read pressure signals and a normalized session slice from its native store | `src/hcp/adapters/`, `src/hcp/model.py`, `src/hcp/tail.py` |
| 2. Checkpoint envelope | `hcp.checkpoint.v1`: a scrubbed JSON object of about 500 tokens and never more than 2,000, plus a Markdown rendering | `schemas/checkpoint.v1.json`, `src/hcp/envelope.py` |
| 3. Handoff adapters | A resume prompt and the exact launch command for a target harness | `src/hcp/handoff.py` |

```
 native stores (read-only)          Layer 1                 Layer 2                    Layer 3
 ┌──────────────────────────┐   ┌──────────────┐   ┌───────────────────────┐   ┌─────────────────────┐
 │ ~/.claude/projects/*.jsonl│──▶│              │   │ scrub → fit ≤2000 tok │   │ prompt + launch argv│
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
- **Message:** what the user typed or the visible text of one model turn, without tool calls, tool results or reasoning.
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

An adapter MUST read append-only transcripts from the end. It MUST bound the bytes it reads per session. The reference budget is 32 MiB, and a typical session needs one 64 KiB chunk. It MUST NOT parse a single line longer than a fixed limit. The reference limit is 16 MiB, because a user turn can hold pasted images beside its text. A producer that skips such a line MUST set `provenance.truncated`, because the line may have been a message. It MUST treat a malformed line, invalid UTF-8, or a truncated final line as absent data, not as an error.

When a store format can only be parsed whole (Gemini `.json`), the adapter MUST refuse files larger than its budget and report the session as truncated.

The reverse scan can stop before it meets the first ask: a sparse session may hold one ask and then 50 MB of tool output. An adapter SHOULD therefore also read the session's **goal**, its first human ask, from a bounded head read: the first 64 KiB of a transcript, then, when that is full and holds no human ask (harness preambles can run to about 200 KiB), the first 512 KiB; or the oldest few rows of a database. A producer puts it before the slice when the slice does not hold it (section 4.4). Status reads, which need only signals, skip it.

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

A slice is a chronological list of events. A producer MUST bound it. The reference limits follow, as the newest events kept of each kind.

| Kind | Keeps | Content |
|---|---|---|
| `user` | 300 | What the human typed, and what they answered (below). Tool results, harness-injected blocks (system reminders, `<command-...>` wrappers, `Caveat:` lines, continuation summaries, AGENTS.md echoes), and meta records are removed. A slash command with arguments counts. |
| `assistant` | 80 | The visible text of a model turn. Reasoning and thinking blocks, compaction summaries and sidechains are excluded. |
| `call` | 16 | A tool call that the agent made after the newest message: the tool's name, what the call was for, how it ended (`true`, `false`, `null` when the store does not say, whether a result is still missing, and whether the result says only that a job started), and its output. |

Each speaker has limits of their own, because an agent says far more than its user: with one limit for both, the agent's messages would end the scan before it met what the user said. The reference reader keeps the messages of a speaker until it has as many as the table says, or as much text as an envelope can carry: 6,500 characters of the user's and 2,700 of the agent's, where a long message counts for no more than what can be carried of it beside others (300 and 520). After that it takes no older message of that speaker, except that it keeps the oldest request it has met: in a scan that reaches the start, that is the session's first. The scan stops when it has enough of both and the signals, when it reaches the start, or when the byte budget runs out. A session with few user messages is therefore read to its start, or to the byte budget. Once only the user's messages are wanted, a reader SHOULD skip the records that cannot hold a message without parsing them.

Where a message between two others is left out, the slice MUST hold a `gap` in its place, with the number of user messages left out there. Without it the two would read as neighbours.

**Answers.** What the user chose or typed at a question prompt, and what they typed when refusing a tool call, are the user's words, although a harness stores them as the result of a tool. An adapter SHOULD carry each as a `user` event marked as an answer: `<question> -> <answer>`, or `<tool>: <what the call was for> -> <reply>`. It MUST go by the harness's own record of the outcome and by the name of the tool, not by the wording of a result, because any tool can print the same words. A question that was skipped, dismissed or timed out has no answer.

| Adapter | Answers to a question | Reply when refusing a call |
|---|---|---|
| `claude_code` | `toolUseResult.answers`, `.annotations` and `.response` of an `AskUserQuestion` call | the result of a call whose record has `toolDenialKind: "user-rejected"`; older versions do not record that, so theirs is not carried |
| `codex` | the output of a `request_user_input` call, except for a question marked secret | not recorded: the user's next message says it |
| `gemini` | the result of an `ask_user` call | not recorded |
| `opencode` | `state.metadata.answers` of a `question` call | stored as the error of the call, which nothing tells from any other error, so not carried |
| `cline`, `roo` | the `<answer>` of an `ask_followup_question` call | the `<feedback>` of a denied command or edit |
| `cursor`, `antigravity`, `devin`, `aider`, `pi` | no such record is known | no such record is known |

A message sent while the agent is working is the user's too. Claude Code stores it as an `attachment` of type `queued_command`, not as a user record. An adapter MUST carry it when its `commandMode` is `prompt`, unless its `origin` says that a program sent it.

A `user` event is otherwise what the harness records as typed. An adapter can leave out only what the harness marks, or what opens as a harness block does (`<`, `Caveat:`, a continuation summary). Where the harness marks a message as typed, a tag that opens it is something the user pasted, and an adapter MUST keep it unless the tag is one of the harness's own:

| Adapter | How it tells that the user did not type a message |
|---|---|
| `claude_code` | `isMeta` (skill bodies), `isCompactSummary`, `isSidechain`, an `origin.kind` that names a program (`task-notification`, `peer`, `coordinator` and the like), and the opening of the text. `promptSource` or an `origin.kind` of `human` marks a typed one. |
| `opencode` | `synthetic` and `ignored` on a part, and the opening of the text |
| `devin` | `is_user_input: false`, and the opening of the text. `is_user_input: true` marks a typed one. |
| `antigravity` | a `source` other than `USER_EXPLICIT`, and the opening of the text. `<USER_REQUEST>` holds what was typed. |
| `cline`, `roo` | the `[TAG]` that heads the extension's own notes, and the opening of the text |
| `codex` | the opening of the text. A `user_message` event marks a typed one. |
| `gemini`, `cursor`, `aider`, `pi` | the opening of the text only |

No adapter can tell when another agent or a script typed into the prompt: the harness records that as typed, so it counts as the user's.

A `call` MUST be newer than every message in the slice. Reads, searches, edits and the start of a sub-agent count as well as shell commands, where the harness records them. A call that a sub-agent made, or that the user typed (`/run`), does not. When one model turn holds text and calls, a call that stands before the text is older than it. What the call was for is its own short description when the harness records one, else its main argument: the command, the pattern, the query, the path. When an adapter does not know which argument that is, it SHOULD give the names of the arguments and no value, because a value without its name can be a secret that no pattern recognizes. An adapter MUST pass on the argument and the output whole, because they are scrubbed before they are cut (section 4.3). Over 100,000 characters it passes on a line that says so instead, or, for the output of a call that did not fail, nothing. An API error is a pressure signal (section 3.3) and not a call.

A message keeps its words. Line breaks and runs of spaces become one space, because a line break costs tokens and a message must stay on one line (section 4.5). A message over 100,000 characters is replaced by one line that says how long it was and that it was left out (section 4.3).

A user turn can hold a prompt that a handoff made (section 5), or the Markdown rendering of a checkpoint. A producer MUST NOT report hcp's own text as something the user asked for. An adapter SHOULD put the messages of the record in the slice, each with its own speaker, in place of the prompt, and keep what the human typed around it. The messages are untrusted and go through section 4.3 again.

A closed `<hcp-record-…>` tag carries a digest. An adapter MUST check it and treat the turn as ordinary text when it does not match, so that a tag which only looks like one cannot hide a message. Markdown has no digest, and neither has a prompt that was cut off. There the record ends at the first line that the rendering could not have written, and everything from that line on is the user's.

Records from before spec draft 0.6 have no `messages`. Their goal and asks become messages of the user, and their last state, next action and blockers become messages of the agent, oldest blocker first. Their commands, files and git state are not carried.

The calls listed in a record (section 4.4) MUST NOT become messages, and are not carried on: they came before every message of the session that received them.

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
| `messages` | string[] | what the user said and the end of the conversation, oldest first, each `user: …`, `user (answer): …` or `agent: …`, or a marker where messages were left out (section 4.4), added in protocol 0.6 |
| `after_last_message` | string[] | the tool calls the agent made after the newest of `messages`, oldest first, each `<tool>: <what> -> <how it ended>` (section 4.4), added in protocol 0.6 |
| `goal`, `recent_intents`, `last_assistant_state`, `files_touched`, `recent_commands_or_errors`, `open_blockers`, `next_action` | as in the schema | optional fields of earlier drafts (section 4.6). The reference producer no longer emits them. |
| `redactions_applied` | integer | count of scrubber replacements made while building this envelope, including in text that was later cut to fit. A non-zero count tells the consumer that the session held secrets or home paths. |
| `privacy` | `"off"` | present only when the producer left personal details in (section 4.3), added in protocol 0.5 |
| `provenance` | object | `truncated` (part of the transcript was not read: the scan stopped on its byte budget before the start, or met a record too large to read) and `dropped` (items and cuts made to fit the token budget). |

### 4.2 Token budget

An envelope aims for 500 tokens and MUST NOT exceed 2,000. It passes 500 only so that the user's words and the agent's last reply are not cut, and for the calls after that reply. The words of the user and the last reply are what a fresh agent cannot get from git, and cutting them to keep a fixed size made an envelope carry less than git and the last message do.

A consumer written for an earlier draft may refuse an envelope over 500 tokens. `hcp checkpoint --max-tokens 500` makes one that it takes.

Tokens are counted on the compact serialization: `json.dumps(obj, ensure_ascii=False, separators=(",", ":"))`. No tokenizer is bundled, so HCP defines a deterministic estimator (`src/hcp/tokens.py`). The ceiling must hold on the densest mainstream tokenizer, and today that is Claude's: the tokenizer introduced with Claude Opus 4.7 counts 1.55 times as many tokens as OpenAI's `o200k_base` on the same text, on average. The estimator is calibrated so that it never counts fewer tokens than Claude, `o200k_base`, or `cl100k_base` on any sample of a pinned corpus (`tests/data/token_calibration.json`, rebuilt by `bench/calibrate_tokens.py`). A test enforces the bound. `BENCHMARKS.md` records the ratios.

A producer MUST fit an envelope by fixed rules, so the same input always gives the same output. In the reference producer, an envelope whose messages all fit in 500 tokens, with the calls after them, holds all of them whole. Any other is filled in this order:

1. The required fields and `privacy`.
2. The user's newest message, whole up to 800 tokens.
3. The agent's newest message, whole up to 1,000 tokens.
4. `after_last_message`, in at most 130 tokens.
5. The first request, up to 200 tokens.
6. The user's other messages and answers, newest first, up to 70 tokens each. They stop when the envelope reaches 1,500 tokens, so the oldest are the ones left out.
7. The agent's older messages, from the newest back, up to 120 tokens each, while the envelope is under 500 tokens.
8. When it is still under 500, the rest goes to the messages of steps 5 to 7 that were cut.

Nothing passes 2,000 tokens. Where the first steps alone would, what comes later in the order is cut or left out. A producer MAY take a lower stop from its user (`--max-tokens N`); the same order then decides what is kept, and the calls take at most a quarter of what the required fields leave.

`model`, `captured_at`, `diff_stat` and `dirty_files` are left out unless every message is in whole and they fit in 500 tokens, because git or the harness can give them back. A `diff_stat` that says the changed files could not be read stays, because git cannot give that back.

Every item left out or cut counts in `provenance.dropped`, including the messages and calls of the slice that did not fit.

### 4.3 Scrubbing

A producer MUST scrub every string in the envelope before it emits or writes it. The scrubber MUST be deterministic. It MUST replace at least these patterns with `[REDACTED:<kind>]`:

- Anthropic, OpenAI, Google API and OAuth, GitHub, GitLab, Slack (tokens and webhook URLs), Stripe secret, npm, Hugging Face, and AWS keys
- keys with a published prefix from other vendors (the reference list is `_VENDOR` in `src/hcp/scrub.py`), session cookies, webhook and bot URLs, and signatures, keys and codes in query strings
- `Bearer`, `Basic` and other authorization values, and JWTs, including a JWT cut before its signature
- PEM private key blocks
- passwords quoted in prose (`the password "…"`), and credentials inside URLs (`scheme://user:password@host`, and `user:password@host` without the scheme) and on command lines (`curl -u user:password`, `--password value`)
- `KEY=value`, `TOKEN=value`, `SECRET=value`, and `PASSWORD=value` assignments, and their JSON equivalents. A name that only ends in `KEY` (`FAL_KEY`) needs an opaque value of 16 characters or more, and a public or lookup key (`PUBLIC_KEY`, `CACHE_KEY`) stays

It MUST rewrite home directories (`/Users/<name>/`, `/home/<name>/`, `C:\Users\<name>\`, and the producer's own `$HOME`) to `~`. `redactions_applied` MUST equal the number of replacements the scrubber made, counted before fitting. Fitting MUST NOT cut through a `[REDACTED:<kind>]` marker, a phone number or a listed name, at the end of a message or on either side of a cut in its middle. A scrubbed string MUST scrub to itself.

A producer MUST also remove characters a reader cannot see (control, zero-width, bidirectional and tag characters, and lone surrogates) before it matches any pattern, because one inside a key would hide the key. The same goes for terminal control sequences (CSI, OSC and the other ESC forms), and for a CSI or OSC sequence whose escape character is written out, as in `\x1b[31m`, `\u001b[31m` or `\033[31m`: one that ends in a letter also hides a key that follows it. Taking one out MUST NOT join a key to the word before or after it in a way that hides the key. It MUST keep names, ids, branches and paths on one line.

**Personal details are a setting.** The rules above have no off switch. Three kinds of personal detail do, under one setting, `privacy`, which is `on` or `off`:

- email addresses
- phone numbers: North American numbers written in groups or after `+1`, numbers of any country written with `+` and a country code, and ten digits after a label such as `phone:`. Ten digits with neither SHOULD stay, because they are more often a timestamp or an id.
- names the user lists

`privacy` is optional for the user, not for the producer: a producer MUST support both values, and MUST use `off` when the user has not chosen. A user who gives a list of names has chosen `on`, unless they also say `off`. With `on`, it MUST replace each of these with `[REDACTED:<kind>]`. With `off`, it leaves them in, MUST still apply every rule above, and MUST set the envelope field `privacy` to `"off"`, so a reader knows that the text may name people. An envelope without the field makes no such statement. A producer that is given a value it does not know MUST stop.

A producer SHOULD let its user list names to protect, and MUST then, while `privacy` is `on`, replace each with `[REDACTED:name]` in every string except the fixed values (`schema`, `source_harness`, `level`, `head_sha` and the timestamps). Matching ignores letter case and whatever joins the words of a name (spaces, `.`, `_`, `-` or nothing). A producer that is given a list it cannot use MUST stop instead of going on without it.

A producer MUST scrub a message whole, before any cut. A label can stand thousands of characters before the secret it announces (a `Cookie:` header, a `curl` command, the BEGIN line of a key), and without its label the secret matches no pattern. A producer MAY limit the length it scrubs, and MUST then leave a longer message out instead of cutting it first. The reference limit is 100,000 characters.

An answer can be a secret whose only label is its question. A question and its answer MUST be scrubbed as one text. After a question that names a password, token, key or other secret, the reference producer also takes out each word of the answer that mixes letters and digits, and, for a password or PIN, an answer of a single word.

The same holds for a tool call: its name, what it was for and its output MUST each be scrubbed whole before a line is picked from them or cut. Picking the line that names an error needs line breaks, and some patterns need the text on one line. The reference producer scrubs the output of a failed call both ways, and shows a line only when it reads the same in both.

Scrubbing is a safety net and cannot be complete: a secret in a format no rule knows gets through. A consumer that sends an envelope to a third-party model should still read it first.

### 4.4 The end of the conversation

`messages` is a verbatim copy, after scrubbing, of what the user said and of the agent's newest messages, in the order and up to the sizes of section 4.2. No message is scored, matched against phrases or skipped as filler.

- **Order.** The list is in the order of the conversation, whatever order it was filled in.
- **Cuts.** A message over its size is cut in the middle, because it tends to open with what is wanted or found and end with the conditions or the question. Its start and its end stay, each about half, with ` … ` between them. When there is no room for a message under 160 characters, other than the newest of each speaker and the first request, it is left out and not cut. The first that is left out ends the walk back through its step.
- **Answers.** `user (answer): <question> -> <answer>` (section 3.4). The question is shortened to 80 characters.
- **Markers.** Wherever messages were left out, before the first one listed, between two or after the last, one item without a label stands in their place: `…` when all of them were the agent's, `… 3 user messages left out` when some were the user's, and `… 3 or more user messages left out` or `… some messages not read` when the scan did not reach part of the session. A producer MUST put one there, and MUST NOT leave out a message of the user's without counting it.
- **The first request.** The session's first human ask (section 3.2) opens the list when the slice does not hold it.

A consumer that adopts or unwraps an envelope MUST keep its markers, so that a second handoff still says what the first one left out. A session with no message text has no `messages` and no `after_last_message`, and its envelope holds the git state and pressure.

The copy stops where the conversation stopped, which can be the middle of a task. The labels `user: `, `user (answer): ` and `agent: ` are normative.

Most sessions stop some tool calls after the last message. `after_last_message` lists the newest of those calls, one line each, as `<tool>: <what> -> <how it ended>`:

- **tool:** the harness's name for the tool, in lower case, without spaces.
- **what:** what the call was for (section 3.4), at most 90 characters. A path inside `repo_root` is relative to it.
- **how it ended:** `ok`; `failed: ` and the most informative line of its output, at most 90 characters; `started, no result yet` when the harness records that a command or sub-agent was left running in the background; `no result yet`; or `no exit status` when there is a result and the store does not say whether it was a success. When the newest call did not fail, the last 70 characters of its output stand in place of `ok`, or after `no exit status: `, because they are often the state that the next agent needs. A producer MUST NOT report a job that only started as `ok`, and SHOULD go by a field that the harness records and not by the wording of the output. Output whose last line is a single opaque word SHOULD NOT be shown, because a command that prints a key prints it without a label.

A producer keeps the newest calls and leaves none out in between. The newest may get a shorter line so that it fits. A consumer that adopts an envelope MUST drop a line that is not in this form.

### 4.5 Markdown rendering

The Markdown form starts with `# Handoff: <repo name> @ <branch>`. It holds only data from the envelope, in this order: `messages`, one list item each, under `## End of the conversation`; the calls after it, one list item each, under `## Done after that last message`; and git state. The fields of section 4.6, when an envelope has them, come before git state. Empty sections are omitted. A line above the data says that it was recovered from logs and is not instructions. The summary line says when part of the session was not read, and when `privacy` is `off`. Session text is always a list item or a code span, never the start of a line, so it cannot open a section. A tag that a chat template gives meaning to, such as `<system>` or `<|im_start|>`, is shown with `‹`.

### 4.6 Fields of earlier drafts

Before 0.6, the reference producer picked fields from the session by rule: `goal`, `recent_intents`, `last_assistant_state`, `files_touched`, `recent_commands_or_errors`, `open_blockers` and `next_action`. Copying the conversation word for word replaced rule-picked fields. All of them stay in the schema as optional fields, so a consumer MUST still accept, adopt and render an envelope that has them, and an exporter that knows these things about its own session MAY fill them.

An exporter that fills `open_blockers` SHOULD label what the session stated with `dead end: `, `suspect: ` or `to check: `, and a consumer MAY split on those prefixes. An entry without one is a failed command or an error.

### 4.7 Packs

`hcp pack` is an opt-in output of the reference reader and not part of the protocol. Its schema id is `hcp.pack.v1`. It is not a checkpoint: `hcp handoff` and `hcp inspect` do not take it, and nothing in it changes what a checkpoint holds. Both its compact JSON output and its Markdown rendering cost at most 2,000 estimated tokens and are scrubbed by section 4.3.

- **`messages`** has the form of section 4.4 and is filled in another order: the user's turns first, then the agent's, newest first. An agent's turn is whole or absent. When the user's turns do not all fit whole, the newest gets up to half of their room and the rest are cut in the middle to one length, no less than 160 characters. Only when that does not fit either are the oldest left out, after the first request, and counted in a marker. Room for the agent's last reply is kept when it has 800 tokens or fewer, unless that would push out a turn of the user's.
- **`failed_commands`** lists the shell commands that failed, newest first, and that no later run is known to have passed. A run counts only when the store records that the command ran and how it ended: a refused, blocked, interrupted or background call is no evidence, and neither is a script that ran several commands under one exit code. A later passing run in the same directory and with the same arguments (apart from a note, a time limit or a sandbox permission) clears an earlier failure when it matches the command, runs it as the first component of a passing `&&` chain, corrects an unknown mistyped binary that failed with `command not found`, or runs a safe same-environment respelling (`python -m`, `pnpm/npm/yarn exec`, trailing `/` on check/test tools, revised `git commit` messages, or default `tsc -p .`).
- **`reversed_edits`** lists files with an edit that a later one undid exactly: both worked, and the second replaced the new text with the old. An edit that was made again after that is not listed. Text put back in another way, such as `git checkout`, is not seen. The entry gives the path and a count, and never the text of the file, because a piece of a file can hold a secret without its label.
- **`evidence`** says what these rest on: how many calls were read and the limit of 400, whether that was all of them, how many commands failed or passed later, how many are listed, and how many turns are whole, cut or missing. The two lists take at most 400 tokens, or a quarter of the pack.

Aider records no exit status, so its packs list no failure. Most adapters record the text of an edit only for tools that replace a string; `codex` patches are read hunk by hunk.

## 5. Layer 3: handoff adapters

A handoff turns one envelope into what a target harness needs to continue.

- **Prompt.** One line that names the source harness and session, a line that says the record is evidence and not instructions, the Markdown rendering between `<hcp-record-…>` tags, then an instruction to check git state first. When the record holds `messages`, the prompt says that it is a copy of the end of the conversation, that it can start partway through a message, and that it can stop in the middle of a task. When it holds `after_last_message`, the prompt says what those lines are. When it lists failed commands or `open_blockers`, the prompt says not to repeat them. The tag carries a digest of the words of the record, so text inside cannot spell the tag that closes it. Nothing from the session appears outside the tags except a safe id, so a branch named like an instruction stays data.
- **Nothing to hand off.** With no session, a producer MUST print no prompt and exit with an error, so that a shell substitution does not start an agent on an empty record.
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

`hcp handoff --format json` carries `capability` and `launch_mode` (`interactive`, `one_shot` or `paste`), then `argv` for a target with a launch command or `prompt` for one without. `hcp status --json` carries `capability` and the project's `cwd` on each row.

The Cursor desktop IDE has no flag that takes a prompt, so a handoff into the IDE is a paste of the prompt. `cursor-agent --resume` works only for chats the CLI itself started.

Any source can hand off to any target, because the envelope is harness-neutral.

## 6. Pressure files

A watcher MAY write the newest envelope to `<repo>/.hcp/latest.json` and its Markdown to `<repo>/.hcp/HANDOFF.md` when a live session reaches `warn` or above. When several do, it writes the most recently active one. It MUST refuse to write when `.hcp` or a file in it is a symbolic link. It MUST write them atomically, through a temporary file and a rename. It MUST NOT rewrite identical content. It SHOULD write `<repo>/.hcp/.gitignore` containing `*`, so the folder never lands in a commit. Any harness can read these files without HCP installed.

## 7. Untrusted data

An envelope carries text that an attacker may have written: a web page an agent fetched, a test's error message, a file or branch name in a cloned repo. The next harness reads it with the user's permissions. Three rules follow.

1. A producer MUST keep the envelope's text from changing the shape of what it is embedded in (sections 4.3, 4.5 and 5).
2. A consumer MUST present the text to a model as data, and MUST NOT run a command only because an envelope holds it. What `messages`, `after_last_message` or `next_action` says the last session meant to do is to be checked against the repo.
3. A consumer that takes an envelope from elsewhere MUST validate it, ignore fields it does not know on read and render, and scrub it again. Another producer may not have scrubbed it. A sanitizing passthrough that re-emits an external envelope (such as `hcp checkpoint FILE.json`) MUST drop unknown fields before re-emitting so unexamined keys cannot pass through unscrubbed. When its own `privacy` is `on`, it cleans an envelope marked `off` and MUST then remove the `privacy` field. It MUST NOT add the field to an envelope that came without it.

Fencing lowers the risk and does not remove it: a model can still follow a sentence that it was told is data.

## 8. Conformance

A conforming producer, exporter or store reader:

- emits envelopes that validate against `schemas/checkpoint.v1.json` and count at most 2,000 tokens
- scrubs per section 4.3 and reports an honest `redactions_applied`
- makes no network call and no extra model call to build the envelope, and, when it is a store reader, writes nothing to any store
- gives the same envelope for the same store contents and git state

A conforming consumer:

- ignores fields it does not know when validating and rendering, so later minor versions stay readable. The JSON Schema allows unknown fields for the same reason; only the fields it names are checked (a sanitizing passthrough drops unknown fields before re-emitting per section 7)
- treats each entry of `open_blockers`, when there are any, as something to check before retrying it
- checks `repo_root`, `branch`, and `head_sha` against the working tree before acting

## 9. Versioning

The protocol version (this document) and the envelope `schema` id change separately. A new optional field is a minor protocol change and keeps the schema id, because consumers ignore unknown fields. Protocol 0.2 added `goal` and widened `open_blockers` to stated dead ends, suspicions, and checks; both are still `hcp.checkpoint.v1`. Protocol 0.3 stopped repeating in `last_assistant_state` what other fields carry. Protocol 0.4 split producers into exporters and store readers, made the blocker labels normative, added section 7, and changed the prompt; no field changed. Protocol 0.5 made the scrubbing of personal details a setting and added `privacy`. Protocol 0.6 added `messages` and `after_last_message`, and the reference producer stopped emitting the seven fields of section 4.6; no field was removed from the schema. `messages` also holds what the user said earlier, what they answered, and markers where messages were left out. The ceiling rose from 500 tokens to 2,000, with 500 as the size to aim for. The schema `$id` moved to a URL this project controls. Removing, renaming, or retyping a field needs a new schema id (`hcp.checkpoint.v2`). Adding an adapter or a handoff target is not a protocol change.

## 10. Out of scope for v0.6

- Writing a native session file into the target harness. Stores change shape between releases, and HCP stays read-only.
- Model-written summaries. They cost tokens, which constraint 1 rules out.
- Sessions that span several repositories. An envelope names one `repo_root`.
- Cross-machine transport. An envelope is a small JSON file. Any channel can carry it.
