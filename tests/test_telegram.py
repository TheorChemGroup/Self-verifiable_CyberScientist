"""Private Telegram controls with the real local protocol CLI and synthetic evidence."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
from threading import Thread

import pytest

import vcs_protocol as protocol
from vcs_telegram import Adapter, BotAPI, Config, Systemd, TransportError


OWNER = 10986
REQUEST = "a" * 32
OTHER = "b" * 32


def update(number, text, *, sender=OWNER, kind="private", message_id=None, **extra):
    return {"update_id": number, "message": {
        "message_id": message_id if message_id is not None else number * 100,
        "from": {"id": sender}, "chat": {"id": OWNER, "type": kind}, "text": text, **extra,
    }}


class Transport:
    def __init__(self):
        self.messages = []
        self.files = {}
        self.last_message_id = 0
        self.failed = False
        self.fail_document = None

    def get_updates(self, _offset):
        return []

    def send_text(self, chat, text):
        assert chat == OWNER
        if self.failed:
            raise TransportError("sendMessage failed")
        self.messages.append(text)
        self.last_message_id += 1
        return self.last_message_id

    def send_document(self, chat, name, data):
        assert chat == OWNER
        if name == self.fail_document:
            raise TransportError("sendDocument failed")
        self.files[name] = data
        self.last_message_id += 1
        return self.last_message_id


class Launcher:
    def __init__(self):
        self.calls = []
        self.active_runs = set()

    def start(self, run_id, argv):
        self.calls.append((run_id, argv))
        self.active_runs.add(run_id)

    def active(self, run_id):
        return run_id in self.active_runs


@pytest.fixture
def setup(tmp_path):
    config = Config(owner_id=OWNER, state_dir=tmp_path / "state", run_root=tmp_path / "runs",
                    library_root=tmp_path / "library", codex_binary=tmp_path / "codex",
                    claude_binary=tmp_path / "claude")
    transport, launcher = Transport(), Launcher()
    command = [sys.executable, str(Path(protocol.__file__).resolve())]
    return config, transport, launcher, command


def adapter(setup):
    config, transport, launcher, command = setup
    return Adapter(config, transport, launcher, command)


def begin(setup, update_id=1):
    app = adapter(setup)
    app.handle(update(update_id, "/new codex synthetic question"))
    run_id, _ = setup[2].calls[-1]
    setup[2].active_runs.clear()
    run = setup[0].run_root / run_id
    (run / "work").mkdir(parents=True)
    (run / "control").mkdir()
    return app, run


def put_attempt(run, seq=1):
    path = f"control/attempt-{seq:03}"
    attempt = run / path
    (attempt / "verification").mkdir(parents=True)
    (attempt / "Model.lean").write_bytes(b"-- Full synthetic proof\n" * 800)
    (attempt / "report.txt").write_text(f"Scientific report {seq}")
    (attempt / "verification/extracted.lean").write_text("-- Independent extraction")
    protocol.write_json(attempt / "candidate.json", {"user_facts": ["Observed fact"], "model_choices": ["Model choice"],
                        "conclusions": {"Claim": "result"}, "sources": [], "proof_scope": "A synthetic claim"})
    protocol.write_json(attempt / "verification/extracted.json", {"ok": True})
    protocol.write_json(attempt / "packet.json", {"attempt": seq, "verification": {
        "reviewable": True, "check_complete": True, "verdict": "proved"}})
    return {"path": path, "binding": protocol.content_binding(attempt), "status": "awaiting_review"}


def checkpoint(run, status, attempts=()):
    protocol.write_json(run / "control/state.json", {"status": status, "attempts": list(attempts), "responses": []})


def test_start_journal_receipts_are_owner_only_and_confirm_delivery(setup, caplog):
    app = adapter(setup)
    transport = setup[1]
    caplog.set_level("INFO", logger="vcs_telegram")
    app.handle(update(1, "/start unauthorized-marker", sender=12))
    app.handle(update(2, "/start group-marker", kind="supergroup"))
    app.handle(update(3, "/help help-marker"))
    assert caplog.messages == []

    app.handle(update(4, "/start private-marker"))
    reply_id = transport.last_message_id
    assert caplog.messages == [
        "Telegram /start received (message_id=400)",
        f"Telegram /start delivered (message_id=400, reply_message_ids=[{reply_id}])",
    ]
    caplog.clear()
    transport.failed = True
    app.handle(update(5, "/start failed-marker"))
    assert caplog.messages == ["Telegram /start received (message_id=500)",
                               "Reply to update 5 failed: sendMessage failed"]


def test_filters_and_submits_fixed_argv(setup):
    config, transport, launcher, command = setup
    app = adapter(setup)
    app.handle(update(1, "/new codex denied", sender=12))
    app.handle(update(2, "/new codex denied", kind="supergroup"))
    app.handle(update(3, "/new codex denied", forward_origin={"type": "hidden_user"}))
    app.handle(update(4, "/new other denied"))
    assert not launcher.calls
    question = "--agent claude; $(never-run)\nObserve $PATH."
    app.handle(update(5, f"/new codex {question}"))
    app.handle(update(5, f"/new codex {question}"))
    run_id, argv = launcher.calls[0]
    assert argv[:-1] == command + ["start", "--run-dir", str(config.run_root / run_id),
                                   "--library-root", str(config.library_root), "--agent", "codex",
                                   "--codex-binary", str(config.codex_binary), "--task-file"]
    assert Path(argv[-1]).read_text() == question
    assert len(launcher.calls) == 1
    restarted = adapter(setup)
    restarted.handle(update(5, f"/new codex {question}"))
    restarted.handle(update(6, "/status"))
    restarted.handle(update(7, "/resume"))
    assert "running" in transport.messages[-2].lower()
    assert len(launcher.calls) == 1


def test_real_review_uses_only_delivered_attempt(setup):
    app, run = begin(setup)
    first = put_attempt(run)
    checkpoint(run, "awaiting_review", [first])
    app.handle(update(2, "/accept"))
    assert protocol.load_state(run)["status"] == "awaiting_review"
    app.handle(update(3, "/status"))
    assert "awaiting review" in setup[1].messages[-1].lower()
    app.handle(update(4, "/files"))
    assert setup[1].files["Model.lean"] == (run / first["path"] / "Model.lean").read_bytes()
    assert set(setup[1].files) == {"report.txt", "Model.lean", "extracted.lean"}
    review_text = "\n".join(setup[1].messages)
    assert all(value in review_text for value in ("Observed fact", "Model choice", "Claim (result)"))
    second = put_attempt(run, 2)
    checkpoint(run, "awaiting_review", [first, second])
    app = adapter(setup)
    app.handle(update(5, "/accept"))
    assert protocol.load_state(run)["status"] == "awaiting_review"
    app.handle(update(6, "/files"))
    app.handle(update(7, "/reject --reason is operator text"))
    assert protocol.load_state(run)["status"] == "rejected"
    decision = protocol.read_json(run / second["path"] / "decision.json")
    assert decision["reason"] == "--reason is operator text"
    assert decision["binding"] == second["binding"]
    assert second["binding"] not in " ".join(setup[1].messages)
    assert len(setup[2].calls) == 1
    app.handle(update(8, "/resume"))
    assert setup[2].calls[-1][1] == setup[3] + ["resume", str(run)]


def test_partial_files_and_old_message_cannot_arm_review(setup):
    app, run = begin(setup)
    attempt = put_attempt(run)
    checkpoint(run, "awaiting_review", [attempt])
    transport = setup[1]
    transport.fail_document = "extracted.lean"
    app.handle(update(2, "/files"))
    app.handle(update(3, "/accept"))
    assert protocol.load_state(run)["status"] == "awaiting_review"
    transport.fail_document = None
    app.handle(update(4, "/files"))
    app.handle(update(5, "/accept", message_id=1))
    app.handle(update(6, "/accept", reply_to_message={"message_id": 1}))
    assert protocol.load_state(run)["status"] == "awaiting_review"
    app.handle(update(7, "/accept"))
    assert protocol.load_state(run)["status"] == "accepted"


@pytest.mark.parametrize("followup", ["/status", "/help"])
def test_review_can_reply_to_a_message_newer_than_packet_delivery(setup, followup):
    app, run = begin(setup)
    attempt = put_attempt(run)
    checkpoint(run, "awaiting_review", [attempt])
    transport = setup[1]
    app.handle(update(2, "/files"))
    app.handle(update(3, followup))
    followup_message_id = transport.last_message_id
    app.handle(update(4, "/accept", reply_to_message={"message_id": followup_message_id}))
    assert protocol.load_state(run)["status"] == "accepted"
    decision = protocol.read_json(run / attempt["path"] / "decision.json")
    assert decision["binding"] == attempt["binding"]


@pytest.mark.parametrize("other_reviewed", [False, True])
def test_review_reply_to_another_runs_packet_is_rejected_after_restart(setup, other_reviewed):
    app, first = begin(setup)
    first_attempt = put_attempt(first)
    checkpoint(first, "awaiting_review", [first_attempt])
    app.handle(update(2, "/files"))
    app, other = begin(setup, update_id=3)
    other_attempt = put_attempt(other)
    checkpoint(other, "awaiting_review", [other_attempt])
    app.handle(update(4, "/files"))
    other_prompt = {"message_id": setup[1].last_message_id}
    if other_reviewed:
        app.handle(update(5, "/accept", reply_to_message=other_prompt))
        assert protocol.load_state(other)["status"] == "accepted"

    app = adapter(setup)
    app.handle(update(6, f"/use {first.name}"))
    app.handle(update(7, "/accept", reply_to_message=other_prompt))
    assert protocol.load_state(first)["status"] == "awaiting_review"
    assert "belongs to another run" in setup[1].messages[-1]
    app.handle(update(8, "/status"))
    app.handle(update(9, "/accept", reply_to_message={"message_id": setup[1].last_message_id}))
    decision = protocol.read_json(first / first_attempt["path"] / "decision.json")
    assert decision["binding"] == first_attempt["binding"]


def test_real_responses_provenance_and_delivery_failure_are_restart_safe(setup):
    app, run = begin(setup)
    checkpoint(run, "awaiting_input")
    requests = run / "work/requests"
    requests.mkdir()
    for key in [REQUEST, OTHER]:
        protocol.write_json(requests / (key + ".json"), {"id": key, "kind": "experiment", "question": f"Measure {key[0]}"})
    app.handle(update(2, "/status"))
    assert REQUEST in setup[1].messages[-1] and OTHER in setup[1].messages[-1]
    setup[1].failed = True
    response = f"/answer {REQUEST} -source with spaces\nMeasured 7 μM.\nReplicate: 7 μM."
    app.handle(update(3, response))
    setup[1].failed = False
    app = adapter(setup)
    app.handle(update(3, response))
    app.handle(update(4, "/resume"))
    state = protocol.load_state(run)
    assert state["status"] == "awaiting_input"
    assert [r["id"] for r in state["responses"]] == [REQUEST]
    assert state["responses"][0]["source"] == "-source with spaces"
    assert state["responses"][0]["response"] == "Measured 7 μM.\nReplicate: 7 μM."
    assert len(setup[2].calls) == 1
    app.handle(update(5, f"/answer {OTHER} logbook page 2\nMeasured 8 μM."))
    assert protocol.load_state(run)["status"] == "input_received"
    assert len(setup[2].calls) == 1
    app.handle(update(6, "/resume"))
    assert len(setup[2].calls) == 2


def test_restart_does_not_repeat_an_interrupted_launch(setup, monkeypatch):
    app = adapter(setup)
    launcher = setup[2]
    start = launcher.start

    def interrupted(run_id, argv):
        start(run_id, argv)
        raise KeyboardInterrupt

    monkeypatch.setattr(launcher, "start", interrupted)
    launch = update(1, "/new claude interrupted task")
    with pytest.raises(KeyboardInterrupt):
        app.handle(launch)
    app = adapter(setup)
    app.recover()
    app.handle(launch)
    app.handle(update(2, "/status"))
    assert "stopped while handling" in setup[1].messages[-2]
    assert "running" in setup[1].messages[-1]
    assert len(launcher.calls) == 1
    assert "--claude-binary" in launcher.calls[0][1]


def test_systemd_uses_user_transient_exec_units(monkeypatch):
    from subprocess import CompletedProcess

    calls = []

    def execute(argv, **kwargs):
        calls.append((argv, kwargs))
        return CompletedProcess(argv, 0, stdout="active\n")

    monkeypatch.setattr("vcs_telegram.subprocess.run", execute)
    systemd = Systemd()
    argv = ["/protocol/$version", "resume", "/runs/one"]
    systemd.start("one", argv)
    assert systemd.active("one")
    launch, options = calls[0]
    assert launch == ["systemd-run", "--user", "--quiet", "--collect", "--service-type=exec",
                      "--expand-environment=no", "--unit=vcs-telegram-run-one.service", "--", *argv]
    assert "shell" not in options
    assert calls[1][0] == ["systemctl", "--user", "show", "--property=ActiveState", "--value",
                          "vcs-telegram-run-one.service"]


@contextmanager
def bot_server():
    from email.parser import BytesParser
    from email.policy import default

    class BotFixture(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            api = self.server
            prefix, method = self.path.rsplit("/", 1)
            api.paths.append(prefix)
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if method == "sendDocument":
                content_type = self.headers["Content-Type"]
                form = BytesParser(policy=default).parsebytes(f"Content-Type: {content_type}\r\n\r\n".encode() + body)
                chat, document = list(form.iter_parts())
                api.documents.append((int(chat.get_content()), document.get_filename(), document.get_payload(decode=True)))
                result = {"message_id": 100 + len(api.documents)}
            else:
                payload = json.loads(body)
                if method == "getUpdates":
                    api.polls.append(payload)
                    # Intentionally keep sent updates in the fixture, including duplicates.
                    result = api.updates
                elif method == "sendMessage":
                    api.messages.append(payload)
                    result = {"message_id": 100 + len(api.documents) + len(api.messages)}
                    if api.fail_reply:
                        self.send_error(503, self.path)
                        return
                else:
                    self.send_error(404)
                    return
            response = json.dumps({"ok": True, "result": result}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

    with ThreadingHTTPServer(("127.0.0.1", 0), BotFixture) as server:
        server.updates, server.polls, server.messages, server.documents, server.paths = [], [], [], [], []
        server.fail_reply = False
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            yield server
        finally:
            server.shutdown()
            worker.join()


def test_loopback_bot_api_adapter_and_real_review(setup, caplog):
    _, run = begin(setup)
    attempt = put_attempt(run)
    checkpoint(run, "awaiting_review", [attempt])
    config, _, launcher, command = setup
    token = "123:synthetic-secret"
    with bot_server() as api:
        transport = BotAPI(token, f"http://127.0.0.1:{api.server_port}")
        app = Adapter(config, transport, launcher, command)
        api.updates = [update(2, "/files", kind="group"), update(3, "/files"), update(3, "/files")]
        app.poll_once()
        assert api.polls == [{"offset": 2, "timeout": 30, "allowed_updates": ["message"]}]
        assert all(chat == OWNER for chat, _, _ in api.documents)
        assert {name: data for _, name, data in api.documents}["Model.lean"] == (run / attempt["path"] / "Model.lean").read_bytes()
        assert len(api.documents) == 3
        api.updates.append(update(4, "/accept"))
        api.fail_reply = True
        app.poll_once()
        assert protocol.load_state(run)["status"] == "accepted"
        receipt = (run / attempt["path"] / "decision.json").read_bytes()
        api.fail_reply = False
        app = Adapter(config, transport, launcher, command)
        app.poll_once()
        assert api.polls[-1]["offset"] == 5
        assert (run / attempt["path"] / "decision.json").read_bytes() == receipt
        assert len(launcher.calls) == 1
        assert set(api.paths) == {f"/bot{token}"}
        assert "sendMessage failed (HTTP 503)" in caplog.text
        assert token not in caplog.text


def test_text_chunking_preserves_non_bmp_characters():
    from vcs_telegram import text_chunks

    message = "🍂" * 5000 + "\nQuestions\n"
    chunks = list(text_chunks(message))
    assert "".join(chunks) == message
    assert all(len(piece.encode("utf-16-le")) <= 2 * 4096 for piece in chunks)


def test_cursor_expires_before_telegram_resets_its_sequence(setup, monkeypatch):
    from vcs_telegram import OFFSET_EXPIRY

    monkeypatch.setattr("vcs_telegram.time.time", lambda: 10_000)
    app = adapter(setup)
    app.handle(update(100, "/help"))
    assert app.offset() == 101
    monkeypatch.setattr("vcs_telegram.time.time", lambda: 10_000 + OFFSET_EXPIRY)
    app = adapter(setup)
    assert app.offset() == 0
    app.handle(update(2, "/help"))
    assert app.offset() == 3


def test_cli_refuses_second_consumer(setup):
    from click.testing import CliRunner
    import fcntl

    from vcs_telegram import main

    config = setup[0]
    token = config.state_dir.parent / "token"
    token.write_text("123:synthetic-secret\n")
    token.chmod(0o600)
    filename = config.state_dir.parent / "config.json"
    filename.write_text(json.dumps({
        "owner_id": OWNER, "state_dir": str(config.state_dir), "run_root": str(config.run_root),
        "library_root": str(config.library_root), "codex_binary": str(config.codex_binary),
        "claude_binary": str(config.claude_binary), "token_file": token.name,
    }))
    config.state_dir.mkdir()
    with (config.state_dir / "instance.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = CliRunner().invoke(main, ["--config", str(filename)])
    assert result.exit_code == 1
    assert "already owns this state directory" in result.output
    assert token.read_text().strip() not in result.output


@pytest.mark.parametrize("status", ["awaiting_input", "awaiting_review", "scientist_failed"])
def test_job_completion_notifies_only_once_after_restart(setup, status):
    app, run = begin(setup)
    transport, launcher = setup[1:3]
    launcher.active_runs.add(run.name)
    app.poll_once()
    assert len(transport.messages) == 1
    launcher.active_runs.clear()
    if status == "awaiting_input":
        request = run / "work" / "requests" / (REQUEST + ".json")
        request.parent.mkdir()
        protocol.write_json(request, {"id": REQUEST, "kind": "experiment", "question": "Measure the sample."})
    attempts = [put_attempt(run)] if status == "awaiting_review" else []
    checkpoint(run, status, attempts)
    transport.failed = True
    app.poll_once()
    assert len(transport.messages) == 1
    transport.failed = False
    app = adapter(setup)
    app.poll_once()
    assert len(transport.messages) == 2
    notice = transport.messages[-1]
    assert status.replace("_", " ") in notice and run.name in notice
    if status == "awaiting_input":
        assert REQUEST in notice and "Measure the sample." in notice
    if status == "awaiting_review":
        assert "/files" in notice and not transport.files
    adapter(setup).poll_once()
    assert len(transport.messages) == 2
    assert len(launcher.calls) == 1


def test_invalid_scientific_requests_do_not_block_polling_or_valid_answers(setup, monkeypatch):
    app, run = begin(setup)
    checkpoint(run, "awaiting_input")
    requests = run / "work/requests"
    requests.mkdir()
    protocol.write_json(requests / "draft.json", {"question": "Measure temperature"})
    protocol.write_json(requests / "invalid-id.json", {"id": "invalid-id", "kind": "experiment", "question": "Measure salinity"})
    protocol.write_json(requests / "misnamed.json", {"id": OTHER, "kind": "experiment", "question": "Measure conductivity"})
    protocol.write_json(requests / "scalar.json", None)
    protocol.write_json(requests / (REQUEST + ".json"), {"id": REQUEST, "kind": "experiment", "question": "Measure pH"})
    transport = setup[1]
    app.handle(update(2, "/new claude another run"))
    other = setup[2].calls[-1][0]
    monkeypatch.setattr(transport, "get_updates", lambda _: [update(3, "/status")])
    adapter(setup).poll_once()
    messages = "\n".join(transport.messages)
    assert "Measure temperature" in messages and "Measure salinity" in messages
    assert "Measure conductivity" in messages and "does not match its pending file" in messages
    assert OTHER not in messages
    assert "malformed" in messages.lower() and "work/requests" in messages
    assert REQUEST in messages and "Measure pH" in messages
    assert other in transport.messages[-1] and "running" in transport.messages[-1]
    monkeypatch.setattr(transport, "get_updates", lambda _: [update(4, f"/use {run.name}"),
                        update(5, f"/answer {REQUEST} instrument log\nMeasured pH 7.")])
    adapter(setup).poll_once()
    assert [entry["id"] for entry in protocol.load_state(run)["responses"]] == [REQUEST]
    assert protocol.load_state(run)["status"] == "awaiting_input"
    assert len(setup[2].calls) == 2


@pytest.mark.parametrize("complete", [True, False])
def test_conditional_review_explains_the_independent_audit(setup, complete):
    app, run = begin(setup)
    attempt = put_attempt(run)
    path = run / attempt["path"]
    used_statement = "Complete gap statement " + "α" * 4500
    protocol.write_json(path / "packet.json", {"verification": {
        "verdict": "proved_if", "reviewable": complete, "check_complete": complete,
        "added_assumptions": [
            {"kind": "gap", "in": "forecast", "used": True, "statement": used_statement},
            {"kind": "axiom", "name": "unused_fact", "used": False, "statement": "B (n + 1)"},
        ],
        "conditional_on": ["sorryAx", "extra_dependency"],
    }})
    attempt["binding"] = protocol.content_binding(path)
    checkpoint(run, "awaiting_review" if complete else "check_failed", [attempt])
    start = len(setup[1].messages)
    app.handle(update(2, "/files"))
    text = "".join(setup[1].messages[start:])
    assert ("Lean checks passed" in text) == complete
    assert "Gap in forecast (used)" in text and used_statement in text
    assert "Axiom unused_fact (unused)" in text and "B (n + 1)" in text
    assert "Conditional dependencies" in text and "sorryAx" in text and "extra_dependency" in text
    assert attempt["binding"] not in text
    assert set(setup[1].files) == {"report.txt", "Model.lean", "extracted.lean"}


@pytest.mark.parametrize("has_state", [False, True])
def test_stopped_launch_gives_per_run_recovery(setup, has_state):
    app, run = begin(setup)
    if has_state:
        checkpoint(run, "running")
    app.poll_once()
    notice = setup[1].messages[-1]
    assert f"journalctl --user -u vcs-telegram-run-{run.name}.service" in notice
    if has_state:
        assert "/resume is unavailable" in notice and "control directory" in notice
    else:
        assert "no resumable checkpoint" in notice and "fresh run with /new" in notice
    app.handle(update(2, "/resume"))
    assert len(setup[2].calls) == 1
