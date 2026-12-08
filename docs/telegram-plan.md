# Telegram adapter implementation plan

Goal: expose the existing protocol through a private Telegram bot, with explicit human review and resumption.

Architecture: a host adapter calls the existing CLI with fixed argv. Telegram state is separate from run evidence. Long scientist invocations run in user-scoped transient systemd units so Telegram remains responsive.

Spec: [telegram-adapter.md](telegram-adapter.md).

## Global constraints

- Existing protocol and scientist isolation remain authoritative. Do not edit `vcs_protocol.py`, `vcs_lean.py` or the scientific instructions for this interface.
- Only a configured operator in a private DM can operate the bot. Token is a private file, never source or stdout.
- No Parrot poller, real Telegram send, scientist inference or historical run resumption during qualification.
- Rejections and external responses are plain text. Review binds the exact delivered attempt internally; acceptance/rejection never silently resumes.
- Duplicate updates, bot restart, stale review and long scientific jobs must not repeat inference or silently change the reviewed attempt.
- Use Python, Click and the standard library unless a concrete dependency is necessary. No new proof-size or task-text cap.

## Review focus

- Duplicate delivery while a scientific job is running.
- A newer attempt replacing the one previously delivered for review.
- Sending an answer while several requests remain pending.
- Telegram delivery failure after the protocol mutation succeeded.
- Bot restart while a user-scoped scientist job remains active.

## Task 1: adapter, launcher and focused integration tests

Files: create `src/vcs_telegram.py`, `tests/test_telegram.py`, `deploy/vcs-telegram.service`, `deploy/telegram.example.json`; add `vcs-telegram` entry point to `pyproject.toml`. README interface section may link the spec. No private local runtime paths in the example.

Consumes: protocol CLI start/status/respond/review/resume, status JSON, frozen attempt report/source/extraction and `candidate.json` declarations. Produces a Click `vcs-telegram --config PATH` service command and an adapter whose transport/launcher can be driven by tests.

- [ ] Step 1: tests fail for owner DM filtering, duplicate updates, fixed command argv, checkpoint report/files, stale reviews, external answers with provenance, explicit resume and restart recovery.
- [ ] Step 2: run the focused failing tests and retain the result.
- [ ] Step 3: implement the specified adapter; keep safe transport error messages free of token URLs. Deliver full review files without truncating proofs to message length. Use chunking for Telegram text limits only.
- [ ] Step 4: run focused tests including a loopback HTTP Bot API control and actual CLI review/respond on synthetic run artifacts. Run the existing suite; no scientist inference.
- [ ] Step 5: commit scoped source, tests and deployment examples. Record learnings to `learnings/learnings-telegram-adapter.md` using the surfacing-subagent-learnings skill if available; otherwise record the concrete lesson directly in the same file for curation.

## Task 2: existing runtime qualification and private installation handoff

Files: private local runtime config and qualification note outside public source; public instructions in `docs/telegram-installation.md` if useful.

Consumes: adapter CLI and service template from Task 1. Produces actual preflight/control result, deployable commit and private installation inputs.

- [ ] Step 1: inspect existing native binary versions, subscription metadata, Docker and Lean cache without inference.
- [ ] Step 2: run independent Lean checking control using the existing cache and a synthetic proof; distinguish it from a scientific run.
- [ ] Step 3: create private configuration with token-file placeholder and known operator ID. Install/start only when the managed token is available and the adapter review is complete; do not touch Parrot.
- [ ] Step 4: report exact remaining installation inputs and qualification evidence to the managing agent. Live getMe/update/reply readback must precede claiming the bot is live.
- [ ] Step 5: commit public installation instructions separately. Record learnings to `learnings/learnings-telegram-installation.md`, then curate both tasks' lessons into README/docstrings or the relevant skill and remove the temporary learning notes.
