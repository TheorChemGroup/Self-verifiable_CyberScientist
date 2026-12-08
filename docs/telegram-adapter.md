# Private Telegram interface

The bot presents the existing scientific protocol in a private operator conversation. It delegates to `vcs-protocol` rather than implementing a second checking or review system. The native scientist still runs in its Docker workspace and independent verification still prepares the human review packet.

A small Bot API adapter is preferred over embedding Telegram in the scientist container: the scientist must not receive the bot token or authority to accept its own work. A separate web application would add an unnecessary interface for this use.

## Interaction

- `/new codex <question>` or `/new claude <question>` creates a task and launches the chosen client. `/runs` lists tasks, `/use <run>` selects one, `/status` reports its current checkpoint.
- `/files` delivers the latest scientific report, submitted Lean source and extracted assumptions/definitions/conclusions. `/accept` or `/reject <feedback>` applies to the exact review packet delivered to this conversation. Internal bindings remain internal.
- `/answer <request-id> <source>` followed by a newline and the answer records requested information with provenance. `/resume` explicitly launches the next cycle after a response or rejection. Neither answering nor reviewing starts inference implicitly.
- `/start` and `/help` explain those operations. Unknown commands provide help without invoking a client.

Only the configured operator user in their private DM is admitted. No group, channel, forwarded identity, arbitrary filesystem path or shell command is a launch interface. The configuration names the bot token file, operator user ID, state/run directory, library cache and native client executables. No secrets belong in Git, bot replies or scientist mounts.

Updates and selected runs are persisted. Duplicate Telegram updates must not launch or review twice. Scientific jobs outlive the poll request and their status survives a bot restart; restart must not replay inference. Use user-scoped systemd transient units with fixed argv for long jobs. A bot instance lock prevents two consumers of the same state. Telegram transport failures preserve recorded scientific state and do not silently repeat a launch or review.

Qualification uses a local Bot API HTTP stand-in and the actual protocol CLI against synthetic control artifacts. No real scientific task or other bot poller is started during qualification. Installation of the new bot starts only its own update consumer after its private token is present. Existing native client versions, authentication and Docker/library prerequisites are checked before claiming readiness.
