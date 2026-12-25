# Unreleased

- Turn stats: the live strip shows the current round; the saved line under a
  finished answer shows chat-wide averages and totals (tok/s averaged, every
  other value accumulated across the conversation). The mobile overlay strip
  is gone for good.
- Project suggestions stay a single dismissible bar: never stacked by
  repeated polls, no suggestion for content-less chats, and "ignore" is
  remembered on the chat so it never comes back.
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