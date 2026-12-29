# Unreleased

- Reminder chats now inherit the saved tool permissions of the chat that
  created the reminder instead of starting with unrelated or missing
  permissions. Future tool permissions announced by the model are only
  requests and still require the ordinary user confirmation flow. The explicitly
  approved subset applies only to that reminder; reminder management cannot be
  delegated to a background chat.

- Files can be shared for download: the model may call a new `share_file` tool,
  which copies a file into a managed share folder under an unguessable token.
  The web UI shows a proper download card (name, size, button) instead of a raw
  link; downloads stay behind the chat's bearer authentication and expire after
  seven days. URL manipulation cannot reach any other file. A new "Files" panel
  lists every active share with its download button, so files shared outside a
  chat turn are reachable from the UI too. Downloads always keep the original
  file name with its extension; an optional title is display-only.
- Chat messages carry a quiet timestamp: user messages show a small dim date
  and clock under the bubble, answers fold it into the existing turn-stats
  line. Old chats without timestamps simply render without one. The login
  dialog now shows when the running version was deployed (public `/release`
  endpoint, timestamp + commit prefix only), so a restart during an update is
  visible before entering the token.
- Turn stats: the live strip shows the current round; the saved line under a
  finished answer shows chat-wide averages and totals (tok/s averaged, every
  other value accumulated across the conversation). The mobile overlay strip
  is gone for good.
- Project suggestions appear only inside an existing chat after its first
  finished answer — never before the first prompt — as a single dismissible
  bar that is never stacked by repeated polls; "ignore" is remembered on the
  chat so it never comes back. The suggestion itself is now judged by the
  chat's own text model (or the configured default when that is a text
  model): one call decides whether the conversation matches an existing
  project, deserves a properly named new one — or needs no project at all,
  which is then remembered instead of re-asking. New-project names are no
  longer the raw first line of the prompt. Instant "auto" assignment stays
  deterministic and costs no extra model call.
- Voice chat is a normal chat: spoken turns use the same tools as text chats,
  and tool approvals can be answered right in the voice overlay.
- Project tickets with priorities, statuses, blockers and a time-windowed
  processing queue that works through them automatically; full Tickets & queue
  panel in the web UI.
- Chat titles can name the topic instead of quoting the first message. Settings
  choose the title model and whether they change after the first message or
  every few messages. Manual renames stay.
- Chats are grouped by project in the sidebar, with rename and delete on each
  row, inline renaming and a project picker in empty chats that keeps the draft.
- Code blocks and quotes in the composer are styled in place while typing and
  stay fully editable by mouse and keyboard.
- Accept OGG voice references for direct Mistral Voxtral and convert them to
  bounded mono WAV with optional server-side `ffmpeg` support.
- Add Voxtral Mini TTS 3.1 through OpenRouter and direct Mistral, including
  preset voices, saved Mistral voice IDs and direct zero-shot voice references.
- Publish a local commit or tracked project files through GitHub MCP without copying file bodies through the model.
- Set the global default model directly from the model picker with a globe button; the separate defaults panel is gone.
- Voice chat with pause detection, spoken replies and four voices.
- Persistent approvals for test screenshots, reminders and memory actions, per chat or globally.
- Clear messages for missing credits, rejected keys, rate limits, long chats, outages and restarts.

# 0.2.0

- Versioned SQLite and config upgrades, diagnostics, recovery snapshots and health endpoints.
- Web maintenance panel, live MCP registry refresh and connector diagnostics.
- Compact chat UI, reference profiles, image inputs and media controls since 0.1.0.
- Python 3.10+; before upgrading see README Operations and take an offline backup.