# ⬢ Axiomant

**Axiomant is an agent harness with a terminal and an optional [web UI](#private-web-mode)** — not a chatbot
with a shell bolted on. The model acts on your machine directly: shell
commands (PowerShell on Windows, bash on macOS/Linux), any number of **MCP
servers**, and self-scheduled **reminders** that fire as future chat turns.
Axiomant provides the runtime around it: persistent chat sessions, automatic
context compaction, tool-call loops, and a TUI that makes every step visible —
streaming answers, clearly separated *thinking* and *answer* panels, live
token stats.

Model-agnostic and local-first: point it at any OpenAI-compatible endpoint
(LM Studio, llama.cpp, Ollama, vLLM, OpenRouter, …). Axiomant itself was
built entirely with a local `qwen4-35b-a3b` model running on a laptop GPU
with 8 GB VRAM.

```
 ❯ list my network adapters
┌──────────────────────────────────────────────────────────────────────────────┐
│ 🤖 assistant                                                                 │
│ ────────────                                                                │
│ I'll check your adapters.                                                  │
│ …                                                                          │
└──────────────────────────────────────────────────────────────────────────────┘
┌──────────────────────────────────────────────────────────────────────────────┐
│ ⏳ working                                                                    │
│ ⏳ powershell: Get-NetAdapter | Select-Object Name, Status, LinkSpeed      │
└──────────────────────────────────────────────────────────────────────────────┘
┌──────────────────────────────────────────────────────────────────────────────┐
│ ✅ powershell                                                                │
│ $ Get-NetAdapter | Select-Object Name, Status, LinkSpeed                   │
│ Name        Status LinkSpeed                                               │
│ ----        ------ ---------                                               │
│ Ethernet    Up     1 Gbps                                                 │
│ …                                                                          │
└──────────────────────────────────────────────────────────────────────────────┘
```

## Features

- **Any OpenAI-compatible endpoint** — OpenAI, OpenRouter, LM Studio,
  llama.cpp, Ollama, vLLM, and anything that speaks `/v1/chat/completions`.
- **Rich terminal UI** — streaming answers, markdown rendering, syntax-highlighted
  tool panels, and an always-visible status strip while an agent turn runs:
  ⚡ tok/s (estimated live, exact once the endpoint reports usage), ↑ prompt
  tokens, ⏳ prefill time (time to first token), ↓ generated tokens, tool round
  n/m, and ⏱ elapsed. The idle prompt toolbar keeps the last turn's stats too.
- **Thinking is a first-class citizen** — reasoning content streams into its
  own `🧠 thinking` panel, visually distinct (dim italic) from the `🤖
  answer`, and can be stored in history or hidden (`/thinking off`).
- **Shell tool calling** — the model executes shell commands on
  your machine and reads the output; commands run non-interactively with a
  configurable timeout and an optional confirmation prompt.
- **MCP server support** — connect stdio or streamable-HTTP MCP servers, including authenticated
  remote servers via custom ``headers`` and ``${VAR}`` environment expansion;
  their tools are merged with the shell tool and exposed to the model
  automatically.
- **Chat management** — chats persist as JSON under `~/.axiomant/chats/`,
  with create / rename / delete / resume / search / export (JSON or Markdown),
  both interactively (`/chats`, `/use …`) and from the CLI (`axiomant list`,
  `axiomant rename …`).
- **Model catalog** — a built-in catalog of models (your local servers +
  typical OpenRouter models) with context sizes and capabilities. Switch
  with `/model <id|name|#>`; a reachable choice becomes your default.
- **Autocompaction** - when a conversation approaches the model's context
  window, older history is summarized automatically (threshold, keep-window
  and more are configurable; see [Autocompaction](#autocompaction)).
  `/compact` compacts on demand.
- **Reminders** — the model can schedule itself future chat turns ("remind me
  Tuesday at 15:00 to …") via built-in `schedule_reminder` / `list_reminders` /
  `cancel_reminder` tools. An in-process scheduler fires them as chat turns
  while Axiomant runs; overdue ones fire on the next start. Manage them with
  `/reminders` (see [Reminders](#reminders)).

## Install

```bash
# from a checkout
pip install -e .

# or just run it
python -m axiomant --help
```

Requires Python ≥ 3.10 and a shell (PowerShell on Windows, bash/zsh on macOS/Linux). Optional MCP support needs
the `mcp` package — included in the default install above.

## Quick start

```bash
# 1. Point it at your endpoint (any OpenAI-compatible server)
export AXIOMANT_BASE_URL=http://localhost:12345/v1     # or llama.cpp: http://localhost:8081/v1
export AXIOMANT_MODEL=qwen2.5-coder-32b-instruct       # optional if server serves one model
export AXIOMANT_API_KEY=…                              # only needed for hosted endpoints

# 2. Start chatting
axiomant

# or one-shot from a script
axiomant ask "summarise the last 10 git commits in this repo"
```

## Private web mode

`axiomant` still starts the terminal interface. To use a laptop and phone as
clients of **one VPS**, install the web extra on the VPS from this checkout
(in a virtual environment). Configure your model there as usual. The provider
endpoint must be reachable **from the VPS**; `localhost` means the VPS.

```bash
python -m pip install -e '.[web]'
# Generate once. Save the result in your password manager.
python -c 'import secrets; print(secrets.token_urlsafe(32))'
# Paste it at the hidden Bash prompt, not into your shell history.
read -rs -p 'Web token: ' AXIOMANT_WEB_TOKEN; echo
export AXIOMANT_WEB_TOKEN
axiomant web --no-shell --no-mcp
```

The server listens on `127.0.0.1:8765` (`--port` changes the port). It refuses
an empty or short token. Keep it on loopback, run as an unprivileged user,
and **do not open port 8765 in your firewall**. Keep the process alive in a
private tmux session or use a service manager with a protected environment file.

- **Laptop:** run `ssh -N -L 8765:127.0.0.1:8765 user@your-vps` on the laptop,
  then visit `http://127.0.0.1:8765` there.
- **Phone and laptop:** with Tailscale configured on all three devices, run
  `tailscale serve --bg http://127.0.0.1:8765` on the VPS. Open the private
  HTTPS URL it reports. Restrict access to your devices; do not use Funnel.

Enter the same token in each browser. The app keeps it in tab memory, not in
URLs or local storage. Rotate it by restarting with a new token. Anyone with
access and this token can read **all chats** and authorize tools as the server
account. This is not a multi-user service or a sandbox.

Search and resume chats, start a new one, or reconnect to a running answer
from another device. One web turn runs at a time; closing the tab does not
cancel it. Chats are shared with the terminal **using the same server account
and chat directory**, not synced across separate installations. Run without
`--no-shell` or `--no-mcp` to enable those configured tools. Web mode requires
one-time approval for shell, MCP, screenshot reads and memory changes, even
with `--yes`. Unanswered requests are declined after two minutes. Paths and
commands refer to the server. Model-requested reminder operations also need
approval. The browser uses controls instead of terminal slash commands:

- **Reminders** schedules one-off or repeating instructions, lists statuses,
  links to the latest web result and cancels pending reminders. Pick a time
  in your device's time zone and choose an existing chat (including its
  project) or a new, unscoped chat. Repeats are fixed intervals, not local
  wall-clock schedules. The server runs turns while all browsers are closed,
  catches up on startup and waits for the current turn to finish. Results
  are saved in chats, not sent as push notifications. Tool requests still
  time out if nobody approves them. Use `axiomant web --no-reminders` to
  disable the web scheduler and its model tools. If a terminal is running
  against the same store it can also claim reminders under its own tool
  policy; use `axiomant chat --no-reminders` for web-only dispatch.
- Select the **model name** to switch catalog providers (optionally save
  the default) or enter a model ID on the current endpoint. The selection
  affects subsequent web turns, including reminders, on all devices.
- **Settings** edits display, generation, compaction, reminder interval and
  other runtime options and saves them to the server config. Manage API
  keys, endpoint URLs, MCP servers and tool permissions on the server.
- **Projects** registers a directory on the server. The sidebar selector
  filters chats by project and determines the scope of new chats. Choose
  **No project** to return to unscoped chats. Use **...** in a chat header
  to rename or delete it. Deleting a chat does not cancel its reminders.
- Answers support Markdown with tables, lists, links, code and strikethrough.
  HTML is displayed as text and external images are not fetched.

## Configuration

Run `axiomant init` to write a fully commented sample config to
`~/.axiomant/config.toml`, or see [`config.example.toml`](config.example.toml).

Precedence: **CLI flags → environment variables → saved model selection
(``/model``) → config file → defaults**.

| Setting | Env var | CLI flag |
|---|---|---|
| endpoint URL | `AXIOMANT_BASE_URL` | `--base-url` |
| model | `AXIOMANT_MODEL` | `--model` |
| API key | `AXIOMANT_API_KEY` (falls back to `OPENAI_API_KEY`) | `--api-key` |
| system prompt | — | `--system` |
| config file | `AXIOMANT_CONFIG` | `--config` |
| data dir | `AXIOMANT_HOME` | — |

Empty model: if you don't configure one, Axiomant uses the first model the
endpoint reports (`axiomant models --endpoint` lists them).

### Provider examples

```toml
# LM Studio (local)
[llm]
base_url = "http://localhost:12345/v1"

# llama.cpp server
[llm]
base_url = "http://localhost:8081/v1"
extra_body = { reasoning_effort = "high" }

# OpenRouter
[llm]
base_url = "https://openrouter.ai/api/v1"
api_key = "sk-or-…"
model = "deepseek/deepseek-r1"

# OpenAI
[llm]
base_url = "https://api.openai.com/v1"
api_key = "sk-…"
model = "gpt-4o"
```

`extra_body` merges arbitrary extra fields into the completion request —
handy for provider-specific knobs such as `reasoning_effort`, `top_p`, or
Ollama's `options`.

## Model catalog

Axiomant ships with a catalog of models in `axiomant/models.toml` — your
local server plus typical OpenRouter models. Each entry records provider,
model id, endpoint, context window, tool/thinking support, tags and (for
OpenRouter) typical prices. The `context` field feeds autocompaction:
it decides when history gets summarized (see [Autocompaction](#autocompaction)).

Browse and switch interactively:

```text
/models                  # show the catalog (* marks the current model)
/model 3                 # switch by number
/model gpt-4o            # switch by id, short id, name or tag
/model list              # same as /models
```

Tab completion works after `/model ` — it completes model ids and names, so
`/model cla<Tab>` picks `anthropic/claude-3.5-sonnet` or
`anthropic/claude-3.7-sonnet`.

Switching activates the model immediately. If its endpoint is reachable and
the required API key is set, the choice is saved to `~/.axiomant/state.toml`
and becomes the default for future sessions. Unreachable endpoints or missing
keys are rejected with a hint instead of silently becoming your default.

From the CLI:

```bash
axiomant models             # list the catalog (* marks the current default)
axiomant models --endpoint  # list what the endpoint actually serves
axiomant model              # show the current default
axiomant model qwen4        # set a new default (probes reachability first)
```

To customize, copy the catalog to `~/.axiomant/models.toml` (or point
`AXIOMANT_MODELS` at a file). Your entries override/extend the bundled ones
(same `id` wins). Fields per entry: `id`, `provider`, `name`, `base_url`,
`api_key` / `api_key_env`, `context`, `max_output`, `supports_tools`,
`supports_thinking`, `temperature`, `max_tokens`, `extra_body`, `tags`,
`cost_in`/`cost_out`, `notes`.

### Endpoint compatibility retries

Axiomant distinguishes request-shape errors instead of treating every HTTP 400
as a tool failure:

- An explicit unsupported-tools/function-calling error retries once without
  tools and shows a warning. This means the model cannot use local tools for
  that conversation until the endpoint/model is changed.
- If a reasoning model says that function tools conflict with
  `reasoning_effort` and explicitly asks to omit `temperature`, Axiomant
  retries **without `temperature` but with tools and reasoning settings
  intact**.
- If the provider explicitly recommends `/v1/responses` for its
  reasoning/tools conflict (as direct OpenAI `gpt-6.3-astra` does), Axiomant
  retries there instead. It translates function schemas, saved chat history,
  images and streaming events, keeps tools enabled, and remembers the
  compatible transport for the client session. Removing `temperature` alone
  does not fix that model's Chat Completions conflict.
- Other API errors are shown unchanged rather than silently disabling tools.
  Provider error messages are no longer cut off at 300 characters, since the
  remediation is often at the end. The sampling compatibility retry is never
  attempted after streamed output has begun, avoiding duplicated answers or
  tool calls.

## Autocompaction

Long conversations eventually fill the model's context window. Axiomant
summarizes older history automatically so chats can keep going:

- Before each turn (and between tool rounds), the prompt size is estimated
  (endpoint-reported `prompt_tokens` when available - plus the tool output
  appended since that request - else a characters-per-token heuristic) and
  compared against the usable context (`context - reserved output tokens`).
- Before replacing history, an immutable snapshot is written to
  `~/.axiomant/compaction-archive/`. At `compaction.threshold` (default **0.8**)
  of the usable window, the conversation is compacted: the oldest messages are replaced by a single
  LLM-generated summary, while the most recent `keep_recent` messages
  (default **12**) are kept verbatim. The cut lands on a user-message
  boundary when possible; inside a long tool-only stretch (one prompt, many
  tool rounds) it falls back to a tool-safe assistant boundary, so tool
  calls stay valid and compaction still works mid-turn.
- If the endpoint still reports a context overflow, Axiomant compacts and
  retries the request once.
- `/compact` compacts on demand; the summary shows up in the transcript as a
  `[compaction] context summary` panel and in Markdown exports.

The context window is taken from the model catalog's `context` field for the
current model, or from `compaction.context_tokens` when set. Every knob lives
in the `[compaction]` config section and can be changed live:

```toml
[compaction]
enabled = true
threshold = 0.8            # trigger fraction of the usable context
keep_recent = 12           # recent messages kept verbatim
min_messages = 8           # never compact shorter chats
# context_tokens = 0       # 0 = auto (catalog), else fallback_context_tokens
# reserve_tokens = 0       # 0 = auto (llm.max_tokens, else 1024)
# summarize_model = ""     # model used for the summary (empty = current)
```

```text
/config set compaction.threshold 0.7
/config set compaction.keep_recent 20
/compact
```

## Reminders

You can tell the assistant things like "remind me on Tuesday at 15:00 to
water the plants", and Axiomant triggers a chat turn at that time in which
the model sees the stored instruction and acts on it.

- The model uses the built-in tools `schedule_reminder(trigger_at, prompt,
  target_session_id?, recurrence?)`, `list_reminders(status?)` and
  `cancel_reminder(id)`. It never touches OS cron jobs or systemd timers.
  The system prompt carries the current date, weekday, local time, timezone
  name and UTC offset (rebuilt every turn), so relative expressions resolve
  to an exact ISO-8601 timestamp.
- Reminders persist as one JSON file each under `~/.axiomant/reminders/`.
  Status values are `PENDING`, `CLAIMED`, `RUNNING`, `FIRED`, `CANCELLED` and
  `FAILED`. Claims carry an owner, token and expiring lease; writes and claims
  use inter-process file locks. `last_trigger_at` preserves the actual due
  occurrence separately from the next recurring `trigger_at`.
- A lightweight in-process scheduler polls every `poll_interval` seconds
  (default 20). Due reminders move through `CLAIMED` and `RUNNING`; only a
  completed turn becomes `FIRED` (or returns a recurrence to `PENDING`).
  Interactive prompts are interruptible so an idle session can run the turn
  without waiting for the next keystroke. Expired claims are recoverable on
  a later start, and long turns renew their lease. Delivery is therefore
  **at least once**: after a crash a one-shot instruction can be repeated.
  For recurrences, an expired occurrence is retried while its already computed
  following occurrence is preserved in `next_trigger_at` and restored after the
  retry completes. Non-interactive input still
  processes reminders only between input lines. The previous chat is restored
  after a reminder turn.
- `/reminders` lists all reminders, `/reminders cancel <id>` cancels one.
  With `bell = true` the terminal bell rings when a reminder fires.

```toml
[reminders]
enabled = true
poll_interval = 20      # seconds between scheduler ticks
bell = false            # terminal bell when a reminder fires
```

```text
/reminders
/reminders cancel a1b2c3d4e5f6
/config set reminders.bell true
```

## The shell tool

Axiomant adapts to your platform: on Windows the model gets a `powershell`
tool, on macOS/Linux a `bash` tool (configurable to `zsh`, `sh`, `pwsh`, ...).
When `[shell].enabled` is true, the model can execute commands on your machine:

```text
 you:      what's listening on my ports?
 model ->  powershell({"command": "Get-NetTCPConnection -State Listen | Select LocalPort, OwningProcess"})
```

(on macOS/Linux the same question arrives as a `bash` tool call with the
equivalent command, e.g. `lsof -iTCP -sTCP:LISTEN -n -P`.)

Safety & behaviour:

- Windows: commands run as `powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -Command ...`
- macOS/Linux: commands run as `bash -lc ...` (login shell, so your profile's
  PATH is set up); `sh`/`dash` use plain `-c`, and a missing `bash` falls back
  to `sh`
- default timeout 120 s; a per-call override can shorten but not exceed it
- stdout/stderr are drained continuously into bounded buffers; each stream is
  capped at `[shell].max_output_chars` instead of being fully buffered first
- timeouts and Ctrl+C terminate the process tree: process groups on POSIX and
  a kill-on-close Windows Job Object (covered by a real child-process test)
- **confirmation is on by default** for shell, reminder and MCP tools (`y` /
  `n` / `a` for the current turn / `q`). `--yes` explicitly disables prompts;
  non-interactive `ask` denies tool execution unless `--yes` is supplied
- Windows PowerShell 5.1 and PowerShell 7 (`command = "pwsh"`) are both
  supported; on macOS/Linux a `powershell` setting is routed to `pwsh`
- the old `[powershell]` config section is still accepted; `[shell]` wins

## Screenshot input

Vision-capable models can read local images through the built-in
`read_screenshot(path)` tool. When the user pastes an image path, the model can
call this tool to attach a PNG, JPEG, GIF, WebP or BMP as multimodal input.
Images are sent in a separate user message after the tool result; base64 data
is omitted from transcripts and compaction summaries.

The current model must accept images. Catalog entries tagged `vision` enable
this automatically; set `supports_vision = true` explicitly under `[llm]` for
other models, or `false` to disable it. Use `/config set llm.supports_vision
true` after switching to a vision model. Restart Axiomant after installing this
version so the new tool is loaded.

## MCP servers

Add servers under `[[mcp_servers]]` in the config (see
[`config.example.toml`](config.example.toml)). Two flavors:

```toml
[[mcp_servers]]            # stdio: Axiomant launches the server
name = "github"
command = "npx"
args = ["-y", "@modelcontextprotocol/server-github"]
env = { GITHUB_PERSONAL_ACCESS_TOKEN = "…" }

[[mcp_servers]]            # streamable-HTTP
name = "remote-tools"
url = "http://localhost:8000/mcp"
```

Axiomant connects at startup in parallel on a dedicated background thread,
lists each server's tools, and exposes them as `mcp_<server>_<tool>` functions.
Each server has one supervisor that owns its client lifecycle. Health probes use
the productive client's `send_ping()`; failed probes and transport errors trigger
reconnect with exponential backoff, jitter and a configurable cap. The backoff
resets only after `stable_seconds` of healthy connection. Tool registries are
published atomically: unavailable servers' tools are removed during reconnect
and restored only after a successful new connection.

Defaults: HTTP servers reconnect; stdio servers do not unless `reconnect = true`.
`reconnect_initial` defaults to 1 s, `reconnect_max` to 60 s,
`reconnect_max_attempts` to 0 (unlimited), `health_interval` to 30 s,
`health_timeout` to 10 s and `stable_seconds` to 60 s. For stdio, choose a small
attempt limit to avoid crash loops. `mcp.call_timeout` defaults to 120 s.

Tool calls are **never retried automatically** by the supervisor: a timed-out or
disconnected call may already have caused side effects. Its error explicitly says
that the outcome is unknown. Application-level `MCPError` responses do not trigger
reconnect. Shutdown cancels supervisors, backoff and pending calls on the event
loop thread and closes clients. The high-level client API requires **mcp 2.0 or
newer**. Tool failures are returned to the model instead of crashing the turn.

Inspect what you'd get with `axiomant tools`.

## Configuring from a session

Most settings can be changed from inside an interactive session - no config
file editing and no restart needed. Every change is applied live *and*
written back to `~/.axiomant/config.toml` (the comments in your file are
preserved):

```text
/config                        # summary of the effective configuration
/config list                   # every settable key with its current value
/config get llm.temperature    # one value
/config set llm.temperature 0.9
/config set shell.confirm true

/config mcp                    # MCP servers + connection status
/config mcp add                # guided wizard: add, test and save a server
/config mcp remove github      # remove (asks first)
/config mcp off github         # disable without deleting
```

`/config set` validates the value (type, range, URL scheme), activates it
immediately - `llm.*` changes rebuild the LLM client - and saves it. Setting
`llm.model`, `llm.base_url` or `llm.api_key` clears the saved catalog default
(`state.toml`) so your explicit choice wins on the next session.

`/config mcp add` is a guided wizard. It opens with a short explanation of
the two server types and defaults to **http** (the most common case), so
pressing Enter at every prompt gets you through quickly. For http servers you
just paste the URL and, if the provider gave you one, the API key - a bare
key is sent as `Authorization: Bearer <key>` automatically; type `KEY=VAL`
only if the provider wants a custom header name (e.g. `X-Api-Key=...`). The
stdio path asks for command, args and env vars instead. Each wizard run
test-connects before saving - a server that fails the test never reaches the
config file. `${VAR}` references in values are kept as-is, so secrets can
stay in the environment.

## Working on multiple projects

Register an existing directory once. For example:

```text
/project add api D:\dev\api
/memory add test.command python -m pytest -q
/project add web "D:\dev\Web Client"
/memory add test.command npm test
/projects
/project api
/memory show test.command
```

`/projects` marks the active project with `*`. `/project` shows its directory
and chat. `/project <name>` resumes that project's latest saved chat or starts
an empty one. `/new` stays in the same project. `/chats` lists all chats with
their projects; `/use <id>` restores the selected chat's project. `/project off`
returns to unassigned chats and global memory. Each terminal can select a
different project. Project names are case-insensitive and cannot contain spaces.

The built-in shell starts each command in the project directory, overriding
`shell.working_dir`. This is a starting directory, not a filesystem sandbox.
Relative registration paths resolve from the application's launch directory.

`/memory` and the agent's memory tools use only the current project's records,
including when replacing or restoring a key. Agent edits follow the existing
confirmation policy. With memory enabled, each project turn sends a preview of
recent active facts to the model (up to 20 entries, 4096 characters total).
The agent can retrieve additional facts with its memory tools. Do not store
secrets. Global `/context` and topics still apply across projects.

Projects and memory persist in the local SQLite database, not in the checkout.
Existing chats and memories remain unassigned after the automatic upgrade.

## Interactive display

Interactive terminals default to full screen. The prompt stays at the bottom;
you can draft the next message while the agent runs and send it when Ready.
Approvals use a separate field and leave that draft untouched.

| Key | Action |
| --- | --- |
| F6 / F7 | Select previous / next thinking or tool section |
| F8 | Expand or collapse the selection (latest by default) |
| Page Up / Page Down | Scroll the transcript without moving the input cursor |
| Ctrl+End | Resume following new output |
| Enter / Alt+Enter | Send / insert newline |

Use `axiomant --classic` for normal terminal scrollback, including after exit.
For a persistent change, run `/config set ui.fullscreen false` and restart;
use `true` to switch back. Redirected I/O and one-shot commands do not use
full screen. `/clear` clears the display, not the saved chat.

## Readable streaming output

The transient live area is deliberately smaller than the final transcript:

- Thinking and successful tool output now default to one line each during a
  turn. Failed tools keep their panels. The classic live status tracks folded tools
  across rounds. Use `/config set ui.fold_tools false` for full tool panels.
- `/history full` reprints the last turn, expanding saved tool calls, results
  and visible thinking without changing settings. `/history full 20` expands
  the last 20 messages. This cannot recover output already clipped by a tool,
  compacted away, or never stored. `/thinking off` stays respected.
- Reasoning folds automatically as soon as answer text starts, so a long
  reasoning stream cannot push the actual answer off screen.
- `/thinking fold` keeps reasoning compact throughout the turn and in
  `/history`; `/thinking on` restores full reasoning and `/thinking off` hides
  it. These commands affect the current session. For a persistent default use
  `/config set ui.fold_thinking true`.
- The streaming answer shows a bounded live tail (10 lines by default). Set
  `/config set ui.live_answer_lines 20` to change it, or `0` for the old
  unbounded preview. This never truncates the completed answer: `flush()` and
  tool checkpoints commit the full answer to the transcript.
- Reasoning is still stored according to `options.store_thinking`; folding is
  only a display choice. With full display enabled, `/history` shows the stored
  reasoning (subject to the existing display cap).

## Chat management

Interactive commands:

| command | action |
|---|---|
| `/new [title]` | start a new chat |
| `/chats` | list chats |
| `/use <id\|title>` | resume a chat |
| `/rename <title>` | rename current chat |
| `/delete [id]` | delete a chat (asks first) |
| `/history [n]` | print the last n messages |
| `/history full [n]` | expand the last turn or n messages |
| `/export [file]` | export to JSON or Markdown |
| `/system [text]` | show or replace the system prompt |
| `/model <id\|name\|#>` | switch model (becomes the default) |
| `/models` | show the model catalog |
| `/thinking [on\|off\|fold]` | show full, hidden, or compact reasoning |
| `/tools` | list available tools |
| `/projects` | list registered projects |
| `/project [name or off]` | show, switch or leave a project |
| `/project add <name> <directory>` | register and activate a project |
| `/context [text]` | show or set global context included in every chat |
| `/topic [name\|list\|add\|set\|instructions\|remove]` | show, change or manage chat topics |
| `/memory [list\|add\|remove\|show]` | manage durable memories |
| `/config [sub]` | show/change settings + MCP servers (saved to file) |
| `/clear` `/quit` | housekeeping |

Chats, topics and durable memories are stored in SQLite at
`~/.axiomant/chats/axiomant.sqlite3`. Existing JSON chats are migrated once and
preserved under `~/.axiomant/chats/json-backup/`. Use `axiomant context`,
`axiomant topic` and `axiomant memory` to inspect or manage them from the CLI.
`axiomant` accepts `--chat <id|title>` / `-c` to resume,
and every chat has a CLI twin:

```bash
axiomant list
axiomant show 1a2b3c4d
axiomant rename 1a2b3c4d "network debugging"
axiomant export 1a2b3c4d --out audit.md --md
axiomant delete 1a2b3c4d
```

## Keybindings & input

- **Enter** — send; **Alt+Enter** (or a trailing `\`) — newline
- **Ctrl+C** — interrupt the running turn (partial answer is kept)
- **Ctrl+D** — quit
- **arrow up/down** — input history (persisted across sessions)
- **Tab** — completes slash commands

## Development

```bash
pip install -e '.[dev]'
pytest            # unit tests; AXIOMANT_HOME is isolated per test (no LLM required)
ruff check axiomant tests --select F
```

Layout:

```
axiomant/
  cli.py              argument parsing + subcommands
  ui.py               interactive loop and slash-command registry
  rendering.py        streaming renderer, panels and live status
  config_ui.py        interactive /config and MCP wizard
  fileutil.py         locked, atomic cross-platform file writes
  agent.py            tool-calling loop (LLM <-> tools)
  llm.py              OpenAI-compatible streaming client (reasoning-aware)
  shell_tool.py       built-in shell tool (PowerShell on Windows, bash elsewhere)
  powershell_tool.py  backwards-compatible wrapper around the shell tool
  mcp_manager.py      MCP server connections (stdio + HTTP), tool registry
  config.py           TOML config with CLI/env/file precedence
  database.py         SQLite persistence for chats, topics and durable memory
  storage.py          SQLite-backed chat store and migration
  storage_helpers.py  API history projection and Markdown export
  context_tools.py    memory and automatic topic tool schemas/execution
  reminders.py        leased reminder claims, scheduler and tool interface
```

## Reliability notes

- Final answers and exceptional turn exits are saved; interrupted tool batches
  are projected into valid API sequences with explicit error results.
- Chat turns are serialized per chat across processes. SQLite writes are
  transactional with WAL and busy timeouts; revisions reject stale writers.
  Legacy JSON is migrated once and unreadable files are left untouched.
- Memory entries retain source and timestamps. Newer entries supersede older
  entries with the same key; model-initiated memory writes require approval.
- Tool confirmation reduces accidental execution but is not a sandbox. Review
  commands and MCP calls, especially when processing untrusted files or web
  content. Use a dedicated OS account/container for stronger isolation.

## Development and AI assistance

Axiomant is developed with AI assistance. AI-generated changes are intended to
be reviewed by the maintainer; automated checks do not replace that review. An older sentence on the `feature/scheduled-reminders` branch
claimed that Axiomant was built *entirely* by a local `qwen4-35b-a3b` model.
That absolute authorship claim is not verifiable from the repository and is not
carried forward as fact.

For the reliability revision documented in this working tree, **Axiomant (the
AI coding assistant running in this harness)** performed the code analysis,
implemented the fixes and regression tests, refactored the UI, added CI, and
updated this documentation at the maintainer's request. The maintainer supplied
the review findings, direction and acceptance criteria. This is an AI-assisted
contribution, not a claim of sole human or sole model authorship.

## License

MIT
