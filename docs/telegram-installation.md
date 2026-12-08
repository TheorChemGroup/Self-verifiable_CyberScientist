# Telegram installation

Run the interface from a source checkout after `uv sync --group dev`. This preserves access to the protocol files and pinned Lean manifest used by the existing launcher.

```sh
uv run vcs-telegram --help
```

Copy `deploy/telegram.example.json` to a private configuration directory and replace its paths. The configuration selects one operator user ID, a run root reserved for the bot, the existing Lean library checkout, native client executables and a separate bot-token file. Keep the token file readable only by the service account. Native client subscription credentials are distinct from the Telegram token.

Use the client versions supported by the current harness. `codex_binary` can name a separate compatible executable with its `codex-code-mode-host` companion alongside it; there is no need to change the machine-wide client. Check the client version, native subscription login, Docker image and Lean cache before launching a scientific task. A missing Claude subscription login must be restored before selecting Claude.

Install the provided user service template with `ExecStart` pointing to the checkout's `.venv/bin/vcs-telegram --config /absolute/path/config.json`. It needs the existing account's Docker and user-systemd access. Long protocol invocations use user-scoped transient services; restarting the Telegram interface does not restart a scientific task.

```sh
install -Dm644 deploy/vcs-telegram.service ~/.config/systemd/user/vcs-telegram.service
```

Edit `~/.config/systemd/user/vcs-telegram.service` to set the actual checkout/configuration paths in `ExecStart`. The template's `~/.local/bin` default applies only if an editable tool installation has placed the executable there.

Before enabling polling, read the newly created bot's identity with Telegram `getMe` using its private token. Confirm that it is the intended new bot and that another consumer/webhook is not already handling it. Start only this bot's service. The operator opens its private chat and sends `/start`, then uses `/new codex <scientific question>` or `/new claude <scientific question>`.

After those identity and configuration checks:

```sh
systemctl --user daemon-reload
systemctl --user enable --now vcs-telegram.service
systemctl --user status vcs-telegram.service
journalctl --user -u vcs-telegram.service -n 50
```

Individual scientific job logs use `journalctl --user -u vcs-telegram-run-RUN_ID.service`. A missing protocol checkpoint cannot be resumed; resolve the launch prerequisite and submit a fresh `/new` task. Investigate an interrupted running checkpoint on the host before taking further action.

`/status` reports the checkpoint. `/files` supplies the scientific review material. Acceptance and rejection refer to the packet already delivered to that conversation. `/answer` records requested information with a source; `/resume` explicitly launches the next cycle. The host retains the existing proof, checking and decision records.

## Qualification

```sh
uv run --group dev pytest -q tests/test_telegram.py
VCS_TEST_LIBRARY_ROOT=/path/to/lean-cache uv run --group dev pytest -q 'tests/test_protocol.py::test_real_lean_controls[valid-proved]'
```

The adapter tests drive the Telegram-facing caller through a local HTTP Bot API stand-in and exercise the real protocol CLI with synthetic review/input records. The independent Lean control checks a synthetic proof using Docker and the supplied cache. Neither test launches a scientist model. A successful local control does not replace checking the real bot identity, private `/start` delivery and the installed service's logs.

Telegram method contracts: [Bot API](https://core.telegram.org/bots/api). The scientific workflow remains in [PROTOCOL.md](../PROTOCOL.md).
