# ⬢ Axiomant

**Axiomant** is a rich terminal AI assistant for any OpenAI-compatible LLM
endpoint. It gives you multi-turn chat history, clearly separated *thinking*
and *answer* panels, and lets the model drive your machine through a built-in
**shell tool** (PowerShell on Windows, bash on macOS/Linux) — plus any number of **MCP servers**.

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

## Autocompaction

Long conversations eventually fill the model's context window. Axiomant
summarizes older history automatically so chats can keep going:

- Before each turn (and between tool rounds), the prompt size is estimated
  (endpoint-reported `prompt_tokens` when available - plus the tool output
  appended since that request - else a characters-per-token heuristic) and
  compared against the usable context (`context - reserved output tokens`).
- At `compaction.threshold` (default **0.8**) of the usable window, the
  conversation is compacted: the oldest messages are replaced by a single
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
- Reminders persist as one JSON file each under `~/.axiomant/reminders/` -
  the same convention as chats, no database. Fields: `id`, `trigger_at`
  (UTC ISO-8601), `prompt`, `status` (`PENDING`/`FIRED`/`CANCELLED`/`FAILED`),
  `target_session_id` (optional; omit for a new chat), `recurrence`
  (optional simple interval like `30m`, `2h`, `1d`, `1w`; cron is not
  supported), `created_at`.
- A lightweight in-process scheduler polls every `poll_interval` seconds
  (default 20). Due reminders are atomically marked `FIRED` (or rescheduled
  to their next occurrence) *before* the turn runs, so a reminder can never
  fire twice. Reminders only fire while an Axiomant session is running;
  ones that came due while it was closed fire on the next start, and the
  injected message shows both the scheduled and the actual current time so
  the model can tell it is running late.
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
- default timeout 120 s (per-call override in the tool schema, or `[shell].timeout`)
- stdout/stderr captured and fed back to the model (truncated to `[shell].max_output_chars`)
- **confirmation**: set `[shell].confirm = true` (or `--confirm`) to approve
  each command interactively (`y` / `n` / `a` for always / `q`), or use `--yes`
  to skip prompts entirely
- Windows PowerShell 5.1 and PowerShell 7 (`command = "pwsh"`) are both
  supported; on macOS/Linux a `powershell` setting is routed to `pwsh`
- the old `[powershell]` config section is still accepted; `[shell]` wins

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

Axiomant connects at startup (in parallel, on a dedicated background thread so
the UI never blocks), lists each server's tools, and exposes them to the model
as `mcp_<server>_<tool>` functions alongside the shell tool. Tool failures and
server disconnects are reported to the model instead of crashing the turn.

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
| `/export [file]` | export to JSON or Markdown |
| `/system [text]` | show or replace the system prompt |
| `/model <id\|name\|#>` | switch model (becomes the default) |
| `/models` | show the model catalog |
| `/thinking [on\|off]` | toggle thinking display |
| `/tools` | list available tools |
| `/config [sub]` | show/change settings + MCP servers (saved to file) |
| `/clear` `/quit` | housekeeping |

Chats are stored as JSON in `~/.axiomant/chats/` — inspect, back up or edit
them with anything. `axiomant` accepts `--chat <id|title>` / `-c` to resume,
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
pip install -e .
pytest            # unit tests for storage/config/tools (no LLM required)
```

Layout:

```
axiomant/
  cli.py              argument parsing + subcommands
  ui.py               interactive loop, streaming renderer, panels
  agent.py            tool-calling loop (LLM <-> tools)
  llm.py              OpenAI-compatible streaming client (reasoning-aware)
  shell_tool.py       built-in shell tool (PowerShell on Windows, bash elsewhere)
  powershell_tool.py  backwards-compatible wrapper around the shell tool
  mcp_manager.py      MCP server connections (stdio + HTTP), tool registry
  config.py           TOML config with CLI/env/file precedence
  storage.py          chat persistence (JSON), resolution, markdown export
```

## License

MIT