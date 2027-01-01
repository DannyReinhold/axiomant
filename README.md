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

**Settings → Tool rounds per message** controls the tool budget (default 200,
`[llm] max_tool_rounds` in config.toml). Explicit values take precedence.
At the limit, one answer-only request summarizes progress. The web chat then
asks whether to continue with a fresh budget or finish. It never automatically
starts another batch. The choice survives a reload.

Paste images into the composer or use **+ → Attach files** to attach up to five
files (20 MiB total). Upload starts on Send. PNG, JPEG, GIF, WebP and BMP
images are sent to the selected vision chat model for that turn only. Other
files are referenced by server path; inspecting them requires suitable tools.
The web server checks `~/axiomant/tmp/uploads` on startup and hourly and
removes its own uploads older than 24 hours. This does not erase chat text,
tool output or any copies already sent to providers.

The sidebar lists unread web replies first, then chats grouped by project. Click
a project to collapse it, or its **+** to start a chat there. **New chat** uses the
current project; pick another one below the greeting, and text you have already
typed stays. Use **⋯** next to a chat to rename or delete it, or click the title
in the header to rename the open chat. Web reminders leave a persistent in-app
alert until opened or dismissed. Read status and dismissals are shared across
browsers. These aren't OS notifications; reconnect to see missed reminders.

Search and resume chats, start a new one, or reconnect to a running answer
from another device. Different web chats run concurrently, with one turn at a
time per chat. Closing the tab does not cancel a turn. Provider limits and
server resources still apply; concurrent tools may edit the same files. Chats are shared with the terminal **using the same server account
and chat directory**, not synced across separate installations. Run without
`--no-shell` or `--no-mcp` to enable those configured tools. Web mode asks before each shell command and MCP tool call by default, even
with `--yes`. **Settings > Shell commands** and **Settings > MCP tools** set
independent global defaults. The shield beside Send shows effective permissions:
green means no automatic approvals, amber **AUTO** means one category is automatic,
and red **AUTO** means both. Tap the shield to manage permissions or require
approval for all unlocked categories in the selected scope. Override either in the chat's **...** menu, or
choose **Allow for this chat** on a prompt to approve that category in this
chat. These choices persist across devices and restarts. Select **Ask every
time** to revoke, or **Use global default** to remove a chat override.

**Always allow** on a prompt approves that category for all web chats. Test
screenshots, creating, listing and cancelling reminders, and saving or
forgetting memories have separate settings under the shield. The screenshot
setting covers only images directly inside `~/axiomant/test-screenshots`
(no links or subfolders); other image paths still ask every time.

MCP auto-approval covers **all tools on all current and future connectors**,
including tools that can send or delete data. Shell auto-approval allows
arbitrary commands as the server account. Use only for trusted work. Changes
apply to future requests, not pending prompts. `axiomant web --confirm` forces
approval regardless of saved choices. Web reminder turns use the creating
chat's saved permissions, including when they run in a newly-created chat.
Screenshot reads, memory changes and reminder operations retain their separate
approval settings. Unanswered requests expire after two minutes. Paths are on
the server.

The browser supports both panels and slash commands:

- Type `/` or open **+ → Commands** for command completion. Use arrow keys and
  Tab or tap a command, add arguments and send. `/help` opens the command
  guide. Commands are not added to chat history or forwarded as prompts;
  `/compact` explicitly asks the model to summarize existing messages. Unknown
  commands are rejected. Start with `//` to send a literal leading slash.
  `/export md` and `/export json` download files to the browser, `/quit` locks
  this tab. `/config get` and `/config set` use the web settings allowlist.
- **MCP servers** (`/mcp` or `/config mcp`) adds, enables, disables, reconnects
  and removes connectors. Start without `--no-mcp`. Use a Streamable HTTP
  URL (HTTPS, or HTTP on loopback). Paste just the token in **API key** to
  send `Authorization: Bearer <token>`. Leave it blank for public servers or
  other authentication schemes. **Custom HTTP headers** accepts one `NAME=value`
  per line, e.g. `X-Api-Key=${AXIOMANT_MCP_TOKEN}`. You can combine a bearer
  token with extra headers, but not a second Authorization header. Both fields
  support server environment references set before startup. References must start
  with `AXIOMANT_MCP_`; literal values are written to the server config.
  Save starts discovery asynchronously. Check **Available tools** or `/tools`
  after connection. A failed connection stays registered for retry. Changes
  apply between turns and are persisted in the server's config file.
- To allow registering and launching local stdio programs from the web panel,
  start `axiomant web --allow-stdio-mcp`. Enter the executable separately and
  one argument per line (no shell quoting). Only do this on a trusted private
  instance: **anyone with the web token can then run programs as the server
  account**, even with `--no-shell`. Existing enabled connectors from the
  server config still start normally. Starting a connector itself can
  have side effects regardless of the tool approval setting.

- **Reminders** schedules one-off or repeating instructions, lists statuses,
  links to the latest web result and cancels pending reminders. Pick a time
  in your device's time zone and choose an existing chat (including its
  project) or a new, unscoped chat. Repeats are fixed intervals, not local
  wall-clock schedules. The server runs turns while all browsers are closed,
  catches up on startup and waits for the current turn to finish. The reminder
  dialog can choose which chat's permissions are inherited. Results are saved
  in chats, not sent as push notifications. Tool requests still
  time out if nobody approves them. Use `axiomant web --no-reminders` to
  disable the web scheduler and its model tools. If a terminal is running
  against the same store it can also claim reminders under its own tool
  policy; use `axiomant chat --no-reminders` for web-only dispatch.
- The **model button in the header** chooses the model for one prompt. Once
  you send, that model becomes the chat's default on all devices. `/model`
  or `Alt+M` opens the picker; `/model <selector>` stages a catalog choice without
  changing the global default. Switching providers sends the chat context to
  the selected provider. New responses show the model that generated them.
- Use `/models` or the header button to search by name, ID, provider or type.
  Use **i** for capabilities and pricing where available. Stars and the four
  most recently used catalog IDs are saved in this browser. Each catalog
  entry has a **globe** button that sets it as the global default: new chats
  and restarts use that model, and the choice is saved on the server.
  Reminders targeting an existing chat use its model. If a stored model is no
  longer available, select a replacement in the header model picker before
  continuing.
- **Settings** edits display, generation, compaction, reminder interval and
  other runtime options and saves them to the server config. Manage API
  keys, model endpoint URLs and tool permissions on the server. Chat titles
  can name the topic instead of quoting the first message; they are set under
  **Titles**: pick the model that writes them (each chat's own model or
  a specific one) and when they change (never, after the first message, or every
  N messages). Manual renames stay.
- **Projects** creates a new directory on the server or links an existing one,
  then opens an empty chat in it. Choose **No project** for unscoped chats.
  Deleting a chat does not cancel its reminders. The shield in the header and
  the composer opens tool permissions.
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
model = "deepseek/deepseek-v4.1-flash-1214"

# OpenAI
[llm]
base_url = "https://api.openai.com/v1"
api_key = "sk-…"
model = "gpt-6.3-astra"
```

`extra_body` merges arbitrary extra fields into the completion request —
handy for provider-specific knobs such as `reasoning_effort`, `top_p`, or
Ollama's `options`.

## Model catalog

Axiomant ships with a catalog of models in `axiomant/models.toml` — your
local server plus direct OpenAI and OpenRouter models. Each entry records provider,
model id, endpoint, context window, tool/thinking support, tags and (for
OpenRouter) typical prices. The `context` field feeds autocompaction:
it decides when history gets summarized (see [Autocompaction](#autocompaction)).

Set `tool_profile = "compact"` on a small-model catalog entry to send only a
core set of built-in tools initially and omit MCP schemas. The compact profile
also omits topic catalogs and memory previews from the system prompt. Additional
built-in and MCP tools can be loaded on demand with the discovery helpers during
the turn. New catalog entries default to `auto` (deferred discovery); an
explicit `full` profile retains the complete tool set.

### Deferred tool discovery

Axiomant can keep full function schemas out of most model requests. In discovery
mode the agent initially receives core built-in tools plus four discovery helpers:

- `search_tools(query, server?, limit?, offset?)` returns bounded, compact metadata:
  tool ID, server, title/description, parameter names/types and MCP annotations.
- `load_tools(names)` exposes the selected full schemas in the next model request.
  Its result is only a compact acknowledgement; the schema is not duplicated in
  chat history.
- `unload_tools(names)` removes optional schemas to make room for others.
- `load_tool(name?)` remains a backward-compatible alias for loading one tool or
  browsing compact metadata when called without a name.

Search uses lexical ranking over names, titles, descriptions, servers and
parameter metadata. Empty queries browse compact metadata. Results are paginated
and never include the full JSON parameter schema. MCP `tools/list` pagination is
followed during connection and health refreshes, with repeated-cursor protection.

The general policy lives in `[tool_discovery]`:

```toml
[tool_discovery]
mode = "auto"                    # auto | compact | full
enabled = true
max_loaded_tools = 12            # optional schemas per request
max_schema_tokens = 4096         # estimated optional-schema token budget
search_limit = 8
max_search_results = 50
# server_filter = "github, filesystem"  # optional MCP server allowlist
```

`auto` follows the selected model's `tool_profile`; `compact` always uses
discovery; `full` is the explicit escape hatch for sending every schema. Core and
discovery schemas are never evicted. Optional schemas are evicted oldest-first
when the count or token budget is exceeded.

An optional small-model router can rerank compact search candidates:

```toml
[tool_discovery]
router_enabled = true
router_model = "your-small-model"
# router_base_url = ""             # empty = current LLM endpoint
# router_api_key_env = "SMALL_MODEL_KEY"
# router_timeout = 30
# router_max_tokens = 256
```

The router receives only compact metadata and returns IDs from the supplied
candidate set. It cannot execute tools or grant permissions. Invalid responses
and endpoint failures fall back to lexical ranking. Any OpenAI-compatible local
or hosted endpoint can be used, including CPU inference.

Browse and switch interactively:

```text
/models                  # show the catalog (* marks the current model)
/model 3                 # switch by number
/model qwen4-max            # switch by id, short id, name or tag
/model list              # same as /models
```

Tab completion works after `/model ` — it completes model ids and names, so
`/model cla<Tab>` picks `anthropic/claude-sonnet-5.6` or
`anthropic/claude-opus-5.6`.

Switching activates the model immediately. For text models, if the endpoint is reachable and
the required API key is set, the choice is saved to `~/.axiomant/state.toml`
and becomes the default for future sessions. Unreachable endpoints or missing
keys are rejected with a hint instead of silently becoming your default.

From the CLI:

```bash
axiomant models             # list the catalog (* marks the current default)
axiomant models --endpoint  # list what the endpoint actually serves
axiomant model              # show the current default
axiomant model qwen4-max        # set a new default (probes reachability first)
```

To customize, copy the catalog to `~/.axiomant/models.toml` (or point
`AXIOMANT_MODELS` at a file). Your entries override/extend the bundled ones
(same `id` wins). Fields per entry: `id`, `provider`, `name`, `base_url`,
`api_key` / `api_key_env`, `context`, `max_output`, `supports_tools`,
`tool_profile` (`auto` by default, or `compact`/`full`),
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

### OpenRouter and direct OpenAI

Set `OPENROUTER_API_KEY` and `OPENAI_API_KEY` in the environment of the
running process. For OpenRouter, use the full provider-qualified ID, e.g.
`/model openai/gpt-6.3-astra`. The bare `/model gpt-6.3-astra` selects direct
OpenAI. The same distinction applies to `openai/gpt-image-2` vs `gpt-image-2`.
The web picker labels the provider separately. No automatic provider fallback.

The curated OpenRouter snapshot uses the public [chat](https://openrouter.ai/api/v1/models),
[image](https://openrouter.ai/api/v1/images/models), [video](https://openrouter.ai/api/v1/videos/models)
and [speech](https://openrouter.ai/api/v1/audio/speech/models) catalogs. Check
current pricing and availability before use. The bundled list does not modify
your user catalog. If a saved model was removed, select a replacement; old
chat messages and files remain on disk.

## Generated images, video, speech and music

`axiomant models` and the header model picker distinguish inputs from
outputs. `text+image -> text` means image understanding, **not** image creation.
Capabilities describe the implemented adapter, not every feature offered by
that provider. Older custom entries without `output` default to text chat.

| Choose this model | Output | Required server environment variable |
|---|---|---|
| `gpt-image-2` | 1024 x 1024 PNG | `OPENAI_API_KEY` |
| `gpt-4o-mini-tts` | Speech, MP3 (alloy voice) | `OPENAI_API_KEY` |
| `openai/gpt-image-2`, `openai/gpt-image-2.6-flare`, `google/gemini-nano-banana-3`, `meta/muse-image-2`, `qwen/qwen-image-3-pro`, `black-forest-labs/flux-3-1-image` | Image (PNG, JPEG or WebP) | `OPENROUTER_API_KEY` |
| `meta/muse-video-2`, `x-ai/grok-imagine-video-1.5`, `bytedance/seedance-2.6-flash`, `google/veo-3.1-lite` | 4-second 720p MP4 | `OPENROUTER_API_KEY` |
| `qwen/qwen-audio-3.1-tts-flash`, `elevenlabs/eleven-v4`, `mistralai/voxtral-mini-tts-3-1` | Speech, MP3 | `OPENROUTER_API_KEY` |
| `google/lyria-4`, `google/lyria-3-clip-preview` | Music, full song or short clip | `OPENROUTER_API_KEY` |
| `grok-imagine-video-1.5` | 5 second MP4 | `XAI_API_KEY` |
| `music_v1` | 30 second MP3 | `ELEVENLABS_API_KEY` |
| `voxtral-mini-tts-3-1` (direct Mistral) | Speech, MP3; optional voice cloning | `MISTRAL_API_KEY` |

Set the relevant variable in the environment of the **server process** and
restart it. Media generation uses the provider URL and key declared in the
catalog, not the current chat endpoint. These services require account access
and can incur charges. Model selection does not test a paid generation.

Choose the model in the header model picker and describe the desired result. For speech,
type the exact words to read aloud. The media request sends only this prompt and explicitly selected media inputs,
not the previous conversation, tools or system instructions. As with
text models, the selection sticks to this chat, so switch back to a text
model when finished. Prior prompts and filenames are still part of chat history
when you resume text chat. Web results have embedded viewers or players and
a download link. The browser loads each visible file through the authenticated
API before playback. The server limits individual provider responses to 128 MiB.

### Web media controls

**+** (`Alt+A`) opens attachments, photos, camera on touch devices, the
reference library, media presets and commands. A media model adds a compact
settings row to the composer. Input mode is shown for models that accept files.
The running time indicates how long the current turn has been observed in this view.

Select a speech model in the header model picker, then click the voice settings button.
Search or browse the included voices, choose one and edit the sample text
(up to 160 characters). OpenAI and Qwen also offer speed and delivery
instructions. **Preview voice** sends the sample to the selected provider
and may incur a charge. It never submits the chat draft, creates a chat or
saves a file. The tab caches the last 12 samples for replay. Select **Apply to
chat** to use those settings for the actual prompt.

Voxtral Mini TTS 3.1 is available in two provider variants. The OpenRouter
entry (`mistralai/voxtral-mini-tts-3-1`) offers the preset voices listed by
OpenRouter and an optional saved Mistral voice ID. OpenRouter's Voxtral
endpoint does **not** accept `input_references`, so an audio file cannot be
used for cloning through that entry. The direct Mistral entry
(`voxtral-mini-tts-3-1`) requires `MISTRAL_API_KEY` and accepts either a saved
`voice_id` or one MP3/WAV/OGG reference clip of up to 30 seconds. Choose **Own
voice (MP3/WAV/OGG)** in the media input menu to use zero-shot cloning. OGG is
converted on the server to mono 24 kHz PCM WAV with `ffmpeg`; install it on the
server or set `AXIOMANT_FFMPEG` to its executable path. Conversion happens
immediately before the Mistral request, and a conversion failure prevents that
request. This uses a short recording; it does not fine-tune the model weights. Use a quiet
single-speaker recording with permission to reproduce the voice.

Image and video models expose a settings button for supported parameters
such as aspect ratio, quality, resolution and duration. Direct Eleven Music
also offers duration and instrumental mode. Lyria uses prompt instructions.
Settings are separate per chat and model in the current browser tab, and
reset on reload. They do not change the global catalog or scheduled turns.

### Voice chat (web)

Choose a text model, then tap the microphone beside Send. Speak normally; a
short pause sends the message. Axiomant transcribes it, answers with the
selected chat model, reads the reply aloud and listens again. **Send now**,
**Stop** and **Interrupt** control the current step. Marin is the default
voice; Cedar, Coral and Verse are available. The browser needs microphone
permission and HTTPS (or localhost).

Transcription and speech use OpenAI directly and require `OPENAI_API_KEY`
with available credits, even if the chat model uses another provider. Audio is
sent only after speech is detected and is not stored by Axiomant. Transcripts
and replies are normal chat messages. Tools are disabled for spoken turns.
Very long replies are read only in part; the full text is in the chat.

### Reference library and media inputs (web)

Choose **+ → Reference library → + New profile** to save a person, object or place.
Give each subject a short, distinct name (aliases work). Add 1–12 still JPEG,
PNG or WebP photos (up to 24 megapixels each; 5 photos / 20 MiB per save).
Use **Edit** to rename the profile, add photos, click a photo to remove or
restore it before saving, or delete the entire profile. Editing invalidates
previous selections for that profile; reselect photos after changes.

For a video with two people, choose **Muse Video 2** in the header model picker.
Open **+ → Reference library**, select one clear photo from each profile, and click
**Apply**. Check the numbered thumbnails and refer to both names in your
prompt. In **Reference photos** mode, the provider receives the selected
images in order and the prompt includes an index-to-profile-name mapping.
These are visual hints, not identity guarantees. Provider restrictions on
people, input dimensions, duration and number of photos may still apply.

- Use **+ → Choose photos**, drag and drop or paste for one-off photos. Mixing those
  with library photos is supported. A turn is capped at 5 inputs / 20 MiB
  after processing; Qwen Image 3 Pro is limited to 3 references.
- Image generators use the same picker. OpenRouter Grok Video, Seedance Flash
  and Veo Lite instead use a start image or ordered start/end frames (use
  **Swap** to reverse them). Direct Grok Video takes a start image only.
- For Muse Video 2, **Edit video** and **Extend video** take one MP4 instead
  of photos. Choose the mode before attaching the file. Select **Text only**
  to remove all inputs. Draft selections are per chat and media model, not
  part of presets, and cleared on successful submission or page reload.

**Privacy:** Everyone with the workspace token can view and manage the same
library. The server stores re-encoded pictures and thumbnails in a local,
unencrypted SQLite file at `files_dir/.references/library.sqlite3`. Protect
this directory and any backups. The normal temporary upload rules apply to
original files. Saving a profile never contacts a generator. On **Send**, the
selected inputs go to the provider. Chat history keeps labels (including
profile names or upload filenames), not the input bytes; these labels are
not replayed to chat models. Deleting a profile does not retract prior sends,
remove history, or delete outputs or backups. Only use photos with permission.

### Shared media presets

Select **+ → Media presets** or type `/presets` in the browser.
Choose **Use** to stage a model and its settings without submitting your draft.
The starter library includes German narrator, Audiobook, Desktop wallpaper,
Smartphone wallpaper, Short video and Cinematic video. **Customize** lets you
preview a voice or adjust settings, then save a personal copy.

To create your own, select a model in the library and choose **Create preset**,
or enter a name in the model's settings dialog and choose **Save preset**.
Use **Edit** to change settings or rename a preset, **Save as copy** to make a
variant with a new name, and **Delete** to remove it on all devices. The server
stores named presets in the workspace SQLite database, separately from chats.
They contain the model ID and generation settings (including delivery instructions),
not your chat draft, preview text, audio or API keys. Reopen the library to see
changes from another device. Applying a preset copies its settings into this tab;
it does not modify other chats, global defaults or scheduled turns.

One-shot terminal examples (do not change your default):

```bash
axiomant ask --model gpt-image-2 "An ink drawing of a lighthouse at dawn"
axiomant ask --model gpt-4o-mini-tts "Welcome to the workshop."
axiomant ask --model x-ai/grok-imagine-video-1.5 "A paper boat gliding down a stream"
axiomant ask --model google/lyria-4 "Gentle instrumental piano with a slow waltz rhythm"
```

In interactive terminal mode use `/model <id>`, then send the prompt. `/files`
lists generated outputs in the current transcript. `/open` launches the newest
one; `/open 2` opens item 2 with the Windows, macOS or Linux default application.
This runs on the terminal host, **not** your SSH client. On a headless VPS use
the web player or download the file instead.

The default directory is `~/axiomant/files` under the running account. To
change it, add this section to `config.toml` and restart:

```toml
[media]
files_dir = "/srv/axiomant/files"
```

Use a private directory. Only filenames are stored in chat messages. Moving
the directory requires moving the files too. Chat deletion or compaction does
not delete files from disk. Monitor disk usage on an always-on VPS.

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
  target_session_id?, future_permissions?, recurrence?)`,
  `list_reminders(status?)` and `cancel_reminder(id)`. It never touches OS cron
  jobs or systemd timers. `future_permissions` announces categories the reminder
  is expected to need; it is only a request, not a grant. The ordinary tool
  confirmation flow must approve them before scheduling. Only the explicitly
  approved subset is stored in `approved_permissions` and applies to that
  reminder alone; it does not change the chat's saved policy.
  The system prompt carries the current date, weekday, local time, timezone
  name and UTC offset (rebuilt every turn), so relative expressions resolve
  to an exact ISO-8601 timestamp.
- Reminders persist as one JSON file each under `~/.axiomant/reminders/`.
  Status values are `PENDING`, `CLAIMED`, `RUNNING`, `FIRED`, `CANCELLED` and
  `FAILED`. Claims carry an owner, token and expiring lease; writes and claims
  use inter-process file locks. `last_trigger_at` preserves the actual due
  occurrence separately from the next recurring `trigger_at`. Each reminder
  also records `source_session_id`, the chat whose saved tool permissions it
  inherits. A missing or deleted source does not fall back to another chat's
  permissions or to global auto-approval.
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

In the browser, choose **Projects** or **+** above the chat list, enter a name
and check the displayed destination. In the terminal, `/project add MyApp` does
the same: it creates `~/axiomant/projects/myapp` and activates the project.
`~` is the home of the account running Axiomant, not the browser user.
The base directory is created on first use. To override it, edit the server's
`config.toml` and restart Axiomant:

```toml
[projects]
base_dir = "/srv/axiomant/projects"
```

Relative paths start at the config file's directory. Changing the base does
not move existing projects. A new directory must not already exist. To work
in an existing directory anywhere on the server instead, choose **Use existing
directory** or supply the path in the terminal. For example:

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

Classic mode is the default and keeps terminal scrollback available after exit.
To enable full screen, run `/config set ui.fullscreen true` and restart.

In full screen, the prompt stays at the bottom;
you can draft the next message while the agent runs and send it when Ready.
Approvals use a separate field and leave that draft untouched.

| Key | Action |
| --- | --- |
| F6 / F7 | Select previous / next thinking or tool section |
| F8 | Expand or collapse the selection (latest by default) |
| Page Up / Page Down | Scroll the transcript without moving the input cursor |
| Ctrl+End | Resume following new output |
| Enter / Alt+Enter | Send / insert newline |

Use `axiomant --classic` to override full screen for one session, or run
`/config set ui.fullscreen false` and restart to return to classic mode.
Redirected I/O and one-shot commands do not use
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
| `/project add <name> [directory]` | create a project or link an existing directory |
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
pytest            # offline unit + integration tests; no model or network required
ruff check axiomant tests --select F

# Optional real-provider smoke tests (never part of normal CI):
AXIOMANT_TEST_BASE_URL=http://localhost:8081/v1 \
AXIOMANT_TEST_MODEL=your-model \
AXIOMANT_TEST_API_KEY=your-key \
AXIOMANT_RUN_LIVE_TESTS=1 \
pytest tests/test_live_llm.py -v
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

### Offline test guarantee

The default test suite is offline by design. `tests/conftest.py` rejects real
`httpx`/`httpx2` HTTP transports, including loopback provider endpoints, without
patching sockets or asyncio. This keeps Starlette `TestClient` and `socketpair`
working on Windows. Tests use deterministic fake clients or
`httpx.MockTransport`; no CI job needs a real model. Real-provider smoke tests
are isolated in `tests/test_live_llm.py` and only run when explicitly invoked
with `AXIOMANT_TEST_BASE_URL`, `AXIOMANT_TEST_MODEL` and
`AXIOMANT_RUN_LIVE_TESTS=1`.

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

## Operations (0.2.0)

Use `axiomant version --json` (set `AXIOMANT_BUILD` to the installed Git SHA),
`axiomant doctor --json`, `axiomant db status`, `db history`, `db check`,
`db migrate --dry-run`, and `db migrate` before switching releases. Back up
first and stop all writers. Opening a database also upgrades it automatically.
Legacy schema 0 is adopted without deleting data. Each SQLite file is migrated
in a transaction with a backup under `.pre-migration` for existing databases.
A newer schema is rejected by version-aware clients. Old clients before 0.2
lack this guard. Do not run a previous build on an incompatible schema.

`axiomant config validate`, `config diff` (schema delta) and `config migrate
--dry-run` inspect the TOML. `config migrate` opts into a version header.
The editor validates TOML, preserves comments and saves `.previous` before
replacing configuration. Keep these files private. The web service offers
`/health/live`, `/health/ready` (503 unavailable, 200 ready or degraded),
and bearer-protected `POST /maintenance/drain` (409 if busy, otherwise block
new turns for 60 seconds). Settings → System & maintenance shows diagnostics,
migrations and backups. With `AXIOMANT_WEB_TOKEN` set, `axiomant mcp status`,
`mcp diagnose` and `mcp reconnect NAME` query the loopback web service.

```
axiomant backup create [--include-media | --full] [--root DIRECTORY]
axiomant backup list
axiomant backup verify DIRECTORY
axiomant backup restore DIRECTORY --dry-run
axiomant backup restore DIRECTORY --to NEW_DIRECTORY
```

Snapshots live under `$AXIOMANT_BACKUPS` or `AXIOMANT_HOME/backups`. They are
**not encrypted**. Protect them like tokens. SHA-256 detects corruption, not
malicious replacement. Use only trusted snapshots. Configuration, user catalog,
state, reminders, chat and reference databases are included. `--include-media`
adds generated files, `--full` also includes regular files under the project
base except caches and `.venv`; links are unsupported. External project paths,
service environment, server units and keys outside config must be backed up
separately. Each database snapshot is consistent; stop writers for an aligned
multi-file snapshot. Restore never replaces live data. Inspect the staging
folder, back up the current installation and stop services before moving
`home`, `files`, `projects` to their configured locations. Check absolute paths,
permissions and old SQLite sidecars. Run migrations and doctor before restart.

### Advisory non-Linux CI

The macOS and Windows test jobs are informational: their results remain visible
in GitHub CI, but they do not block a merge or VPS deployment. Ubuntu and the
dependency-floor jobs remain the required release checks. The deployment gate
records the latest macOS result separately; the maintenance panel displays it.
Windows results are likewise informational and never gate the Linux deployment.

### Publishing a project through GitHub MCP

With a Git project selected, shell enabled and the hosted `https://api.githubcopilot.com/mcp/`
connector connected with read/write tools, prefer `github_push_commit` over copying
file contents. Fetch the target branch, create **one** local commit on its tip,
then pass `owner`, `repo`, `branch` and `commit` (`HEAD` or full SHA). Alternatively,
`github_push_local_files` takes `owner`, `repo`, `branch`, `base` (local HEAD SHA),
`message` and `files` (tracked relative paths). Both use the project's GitHub
`origin`, shell and MCP approvals. File bodies go from the local runtime directly
to the connector, not into tool arguments generated by the model.

This creates a **new** GitHub commit, not a native Git object transfer. Fetch and
base subsequent work on the returned remote SHA. The branch must exist; the tip
is checked before writing, but MCP has no atomic expected-head parameter. Avoid
concurrent writers. Blob IDs are checked afterward. On an uncertain result inspect
the branch before retrying. Use native Git for merges, renames, deletions, symlinks,
executable files, binary data or more than 50 files / 2 MiB. Sensitive path and
credential checks are best effort; review the diff before publishing.

### Story Engineering / Novel Workshop

Story Engineering ist jetzt eine projektbezogene Romanwerkstatt für mehrere Romane. Der vorhandene Story-Datenbestand wird durch eine idempotente Migration in einen Standardroman und ein Kapitel „Bestandsszenen“ überführt.

- Romane mit Metadaten, Status, Synopsis und Ziel-Wortzahl
- Kapitel und Szenen in lesbarer Reihenfolge, inklusive Verschieben
- Manuskripttext pro Szene, automatisch zusammengesetzter Roman und Wortzahl
- Welt, Figuren, Orte und Beziehungen strikt innerhalb eines Romans
- Revisionen, Versionierung, Wiederherstellen und Papierkorb
- JSON-Backup mit Import; Manuskript als Markdown, DOCX, EPUB und PDF
- KI-Entwürfe für Briefing, Worldbuilding, Outline, Szenen, Revision und Kontinuität

KI erzeugt zunächst nur einen prüfbaren Entwurf. Das Übernehmen erfordert eine ausdrückliche Bestätigung. Revision- und Kontinuitätsvorschläge werden nicht automatisch in den Manuskripttext geschrieben.

Die Weboberfläche öffnet sich über **Story Engineering** in einem Chat mit aktivem Projekt. Im Terminal stehen zusätzliche KI-Tools wie `novel_list`, `novel_create`, `chapter_create`, `manuscript_get` und `story_export` zur Verfügung. Die bisherigen Story-Tools bleiben für Altprojekte kompatibel.

Exportformate:

- **Markdown**, DOCX und EPUB unterstützen Unicode-Manuskripte.
- **PDF** unterstützt derzeit lateinische/westeuropäische Zeichen; für andere Schriftsysteme Markdown, DOCX oder EPUB verwenden.
