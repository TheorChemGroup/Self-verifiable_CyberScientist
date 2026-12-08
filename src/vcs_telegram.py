"""Private Telegram operator interface to the existing scientific protocol CLI."""
from __future__ import annotations

from dataclasses import dataclass
import fcntl
from http.client import HTTPException
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from urllib import error, request
import uuid

import click

from vcs_protocol import atomic_write, content_binding, ensure_directory, inside, write_json


LOG = logging.getLogger(__name__)
HELP = """/new codex <question> or /new claude <question> — start a task
/runs — list tasks
/use <run> — select a task
/status — see the selected task's checkpoint and any requests
/files — get the full review packet for the selected task
/accept or /reject <feedback> — decide on the delivered packet
/answer <request-id> <source> — put your answer on the next line
/resume — explicitly launch the next cycle"""
REVIEW_FILES = ("report.txt", "Model.lean", "verification/extracted.lean")
RESUMABLE = {"rejected", "input_received", "check_failed", "scientist_failed", "incomplete"}
REQUEST_ID = re.compile(r"[0-9a-f]{32}")
REQUEST_KINDS = {"literature", "calculation", "experiment", "clarification"}
# Telegram may reset the update sequence after a week without updates. Its queue
# retains updates for at most 24 hours, so an old offset can safely be dropped.
OFFSET_EXPIRY = 6 * 24 * 60 * 60


@dataclass(frozen=True)
class Config:
    owner_id: int
    state_dir: Path
    run_root: Path
    library_root: Path
    codex_binary: Path
    claude_binary: Path
    token_file: Path | None = None
    protocol_binary: Path | None = None
    codex_auth_file: Path | None = None
    claude_auth_file: Path | None = None
    codex_model: str | None = None
    claude_model: str | None = None
    reasoning_effort: str | None = None

    @classmethod
    def load(cls, filename):
        data = json.loads(filename.read_text())
        for field in ("state_dir", "run_root", "library_root", "codex_binary", "claude_binary",
                      "token_file", "protocol_binary", "codex_auth_file", "claude_auth_file"):
            if data.get(field) is not None:
                path = Path(data[field]).expanduser()
                data[field] = (filename.parent / path).resolve()
        config = cls(**data)
        if type(config.owner_id) is not int or config.owner_id <= 0 or config.token_file is None:
            raise ValueError("a positive owner_id and token_file are required")
        if config.state_dir.is_relative_to(config.run_root) or config.token_file.is_relative_to(config.run_root):
            raise ValueError("keep the state and token outside the run root")
        if config.reasoning_effort not in {None, "low", "medium", "high", "xhigh", "max"}:
            raise ValueError("reasoning_effort must be supported by both clients")
        return config


class TransportError(Exception):
    """A Bot API failure safe to log without its request URL or response body."""


class CommandError(Exception):
    """A local operation failed. The operator can consult the host record."""


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class BotAPI:
    def __init__(self, token, base_url="https://api.telegram.org"):
        self._url = f"{base_url.rstrip('/')}/bot{token}"
        self._opener = request.build_opener(NoRedirect())

    def _call(self, method, data, content_type="application/json", length=None):
        headers = {"Content-Type": content_type}
        if length is not None:
            headers["Content-Length"] = str(length)
        req = request.Request(f"{self._url}/{method}", data=data, headers=headers)
        try:
            with self._opener.open(req, timeout=60) as response:
                result = json.load(response)
            if result.get("ok") is True:
                return result["result"]
        except error.HTTPError as exc:
            exc.close()
            raise TransportError(f"{method} failed (HTTP {exc.code})") from None
        except (OSError, HTTPException, ValueError, KeyError, AttributeError):
            pass
        raise TransportError(f"{method} failed") from None

    def _json(self, method, fields):
        return self._call(method, json.dumps(fields).encode())

    def get_updates(self, offset):
        updates = self._json("getUpdates", {"offset": offset, "timeout": 30, "allowed_updates": ["message"]})
        if not isinstance(updates, list) or not all(isinstance(item, dict) for item in updates):
            raise TransportError("getUpdates returned an invalid update list")
        return updates

    def send_text(self, chat, text):
        result = self._json("sendMessage", {"chat_id": chat, "text": text, "link_preview_options": {"is_disabled": True}})
        return self._message_id(result, "sendMessage")

    def send_document(self, chat, name, data):
        boundary = uuid.uuid4().hex
        header = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n{chat}\r\n"
                  f"--{boundary}\r\nContent-Disposition: form-data; name=\"document\"; filename=\"{name}\"\r\n"
                  "Content-Type: application/octet-stream\r\n\r\n").encode()
        parts = (header, data, f"\r\n--{boundary}--\r\n".encode())
        result = self._call("sendDocument", parts, f"multipart/form-data; boundary={boundary}",
                            length=sum(map(len, parts)))
        return self._message_id(result, "sendDocument")

    @staticmethod
    def _message_id(result, method):
        if not isinstance(result, dict) or type(result.get("message_id")) is not int or result["message_id"] <= 0:
            raise TransportError(f"{method} returned no delivered message ID")
        return result["message_id"]


class Systemd:
    @staticmethod
    def unit(run_id):
        return f"vcs-telegram-run-{run_id}.service"

    def start(self, run_id, argv):
        command = ["systemd-run", "--user", "--quiet", "--collect", "--service-type=exec",
                   "--expand-environment=no", f"--unit={self.unit(run_id)}", "--", *argv]
        try:
            subprocess.run(command, check=True, capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            raise CommandError("Could not confirm the launch. Check /status and the host journal.") from None

    def active(self, run_id):
        command = ["systemctl", "--user", "show", "--property=ActiveState", "--value", self.unit(run_id)]
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            raise CommandError("Could not query the scientist service.") from None
        state = result.stdout.strip()
        if result.returncode == 0 and state in {"inactive", "failed"}:
            return False
        if result.returncode == 0 and state:
            return True
        if state == "inactive":  # systemctl may report an unloaded transient unit this way.
            return False
        raise CommandError("Could not query the scientist service.")


def text_chunks(text):
    """Limit message chunks in UTF-16 units, preserving text and line breaks."""
    start = end = units = 0
    for end, char in enumerate(text, 1):
        width = 2 if ord(char) > 0xFFFF else 1
        if units + width > 4096:
            yield text[start:end - 1]
            start, units = end - 1, 0
        units += width
    if start < end:
        yield text[start:end]


class Adapter:
    def __init__(self, config, transport, launcher, protocol_command):
        self.config = config
        self.transport = transport
        self.launcher = launcher
        self.command = list(protocol_command)
        self.state_path = config.state_dir / "updates.json"
        ensure_directory(config.state_dir)
        ensure_directory(config.run_root)
        ensure_directory(config.state_dir / "inputs")
        self.state = json.loads(self.state_path.read_text()) if self.state_path.exists() else {
            "last_update": None, "last_update_time": 0, "processing": None,
            "selected": None, "runs": {}, "delivered": {}, "pending_notices": [],
        }
        review_messages = self.state.setdefault("review_messages", {})
        for run_id, delivery in self.state["delivered"].items():
            for message_id in delivery["messages"]:
                review_messages.setdefault(str(message_id), run_id)

    def _save(self):
        write_json(self.state_path, self.state)

    def _reply(self, text, *, review_run=None):
        messages = []
        for chunk in text_chunks(text):
            message_id = self.transport.send_text(self.config.owner_id, chunk)
            if review_run is not None:
                self._record_review_message(review_run, message_id)
            messages.append(message_id)
        return messages

    def _record_review_message(self, run_id, message_id):
        self.state["review_messages"][str(message_id)] = run_id
        self._save()

    def _operator_message(self, message):
        if not isinstance(message, dict) or not isinstance(message.get("text"), str):
            return False
        chat = message.get("chat", {})
        sender = message.get("from", {})
        forwarded = {"forward_origin", "forward_from", "forward_from_chat", "forward_sender_name",
                     "forward_date", "is_automatic_forward", "sender_chat", "via_bot"}
        return (chat.get("type") == "private" and chat.get("id") == self.config.owner_id
                and sender.get("id") == self.config.owner_id and not sender.get("is_bot")
                and type(message.get("message_id")) is int and not forwarded.intersection(message))

    def offset(self):
        last = self.state["last_update"]
        if last is None or time.time() - self.state["last_update_time"] >= OFFSET_EXPIRY:
            return 0
        return last + 1

    def recover(self):
        if self.state["processing"] is not None:
            self.state["processing"] = None
            self._save()
            self._reply("The bot stopped while handling your last command. Check /status or /runs for the recorded result.")

    def handle(self, update):
        update_id = update.get("update_id")
        if type(update_id) is not int or update_id < self.offset():
            return
        message = update.get("message")
        admitted = self._operator_message(message)
        self.state.update(last_update=update_id, last_update_time=time.time(),
                          processing=update_id if admitted else None)
        # Claim before any side effect. A crash can leave an ambiguous command,
        # but the update will never resubmit a job or reapply a human decision.
        self._save()
        if not admitted:
            return
        parts = message["text"].split(maxsplit=1)
        is_start = bool(parts) and parts[0].lower() == "/start"
        if is_start:
            LOG.info("Telegram /start received (message_id=%s)", message["message_id"])
        try:
            try:
                reply_ids = self._dispatch(message)
            except CommandError as exc:
                self._reply(str(exc))
            else:
                if is_start:
                    LOG.info("Telegram /start delivered (message_id=%s, reply_message_ids=%s)",
                             message["message_id"], reply_ids)
        except TransportError as exc:
            LOG.warning("Reply to update %s failed: %s", update_id, exc)
        self.state["processing"] = None
        self._save()

    def _cli(self, *args):
        try:
            result = subprocess.run([*self.command, *args], capture_output=True, text=True)
        except (OSError, subprocess.SubprocessError):
            raise CommandError("Could not complete the protocol command. Check /status and the host record.") from None
        if result.returncode:
            LOG.warning("Protocol command %s exited %s", args[0], result.returncode)
            raise CommandError("The protocol could not complete that command. Check /status and the host record.")
        return result.stdout.strip()

    def _status(self, run_id):
        if self.launcher.active(run_id):
            return {"status": "running"}
        return self._checkpoint(run_id)

    def _checkpoint(self, run_id):
        run = self.config.run_root / run_id
        if not (run / "control/state.json").is_file():
            return {"status": "no checkpoint recorded"}
        try:
            result = json.loads(self._cli("status", str(run)))
        except ValueError:
            raise CommandError("The protocol returned an unreadable checkpoint. Check the host record.") from None
        if not isinstance(result, dict) or not isinstance(result.get("status"), str):
            raise CommandError("The protocol returned an unreadable checkpoint. Check the host record.")
        requests = result.get("requests", [])
        if not isinstance(requests, list):
            raise CommandError("The protocol returned unreadable requests. Check the run's work/requests directory on the host.")
        result["requests"], result["malformed_requests"] = self._validate_requests(run, requests)
        if result["status"] == "running":
            result["status"] = "scientist stopped before recording a checkpoint"
        return result

    @staticmethod
    def _validate_requests(run, requests):
        valid, malformed = [], []
        seen_ids = set()
        for item in requests:
            if not isinstance(item, dict):
                malformed.append("Expected a request object.")
                continue
            request_id, kind, question = (item.get(key) for key in ("id", "kind", "question"))
            problems = []
            if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
                problems.append("missing or invalid request ID")
            elif request_id in seen_ids:
                problems.append("duplicate request ID")
            else:
                try:
                    source = inside(run / "work", f"requests/{request_id}.json")
                    matches = json.loads(source.read_bytes()) == item
                except (OSError, ValueError):
                    matches = False
                if not matches:
                    problems.append("request ID does not match its pending file")
            if not isinstance(kind, str) or kind not in REQUEST_KINDS:
                problems.append("missing or invalid request kind")
            if not isinstance(question, str) or not question.strip():
                problems.append("missing or invalid question")
            if problems:
                detail = ", ".join(problems)
                malformed.append(f"{question}\n{detail}" if isinstance(question, str) and question.strip() else detail)
            else:
                valid.append(item)
                seen_ids.add(request_id)
        return valid, malformed

    def _dispatch(self, message):
        parts = message["text"].split(maxsplit=1)
        if not parts:
            return self._reply(HELP)
        command = parts[0].lower()
        args = parts[1] if len(parts) == 2 else ""
        if command in {"/start", "/help"}:
            return self._reply(HELP)
        if command == "/new":
            return self._new(args)
        if command == "/runs":
            selected = self.state["selected"]
            lines = [f"{run_id}  {agent}{'  (selected)' if run_id == selected else ''}"
                     for run_id, agent in reversed(list(self.state["runs"].items()))]
            return self._reply("\n".join(lines) or "No runs. Start one with /new.")
        if command == "/use":
            run_id = args.strip()
            if run_id not in self.state["runs"]:
                return self._reply("Unknown run. See /runs.")
            self.state["selected"] = run_id
            self._save()
            return self._reply(f"Selected {run_id}.")
        if command not in {"/status", "/files", "/accept", "/reject", "/answer", "/resume"}:
            return self._reply(HELP)
        run_id = self.state["selected"]
        if not run_id:
            return self._reply("No run selected. See /runs or start one with /new.")
        run = self.config.run_root / run_id
        status = self._status(run_id)
        if command == "/status":
            return self._show_status(run_id, status)
        if command == "/files":
            return self._files(run_id, run, status)
        if command in {"/accept", "/reject"}:
            return self._review(run_id, run, status, command, args, message)
        if command == "/answer":
            return self._answer(run, status, args)
        if args.strip():
            return self._reply("Use /resume without arguments to launch the next cycle.")
        if status["status"] not in RESUMABLE:
            return self._reply("This checkpoint cannot resume. See /status.")
        self._launch(run_id, [*self.command, "resume", str(run)])
        return self._reply(f"Resuming {run_id}. Use /status to check progress.")

    def _new(self, args):
        parts = args.split(maxsplit=1)
        if len(parts) != 2 or parts[0] not in {"codex", "claude"} or not parts[1].strip():
            return self._reply("Use /new codex <question> or /new claude <question>.")
        agent, question = parts
        run_id = uuid.uuid4().hex
        run = self.config.run_root / run_id
        task_file = self.config.state_dir / "inputs" / (run_id + ".txt")
        atomic_write(task_file, question.encode())
        self.state["runs"][run_id] = agent
        self.state["selected"] = run_id
        self._save()
        binary = getattr(self.config, f"{agent}_binary")
        argv = [*self.command, "start", "--run-dir", str(run), "--library-root", str(self.config.library_root),
                "--agent", agent, f"--{agent}-binary", str(binary), "--task-file", str(task_file)]
        auth = getattr(self.config, f"{agent}_auth_file")
        model = getattr(self.config, f"{agent}_model")
        if auth:
            argv += ["--auth-file", str(auth)]
        if model:
            argv += ["--model", model]
        if self.config.reasoning_effort:
            argv += ["--reasoning-effort", self.config.reasoning_effort]
        self._launch(run_id, argv)
        return self._reply(f"Started {run_id} with {agent}. Use /status to check progress.")

    def _launch(self, run_id, argv):
        if run_id not in self.state["pending_notices"]:
            self.state["pending_notices"].append(run_id)
            self._save()
        self.launcher.start(run_id, argv)

    def _show_status(self, run_id, status, *, notice=False):
        checkpoint = status["status"]
        lines = [f"{run_id} — {checkpoint.replace('_', ' ')}"]
        if notice and run_id != self.state["selected"]:
            lines.append(f"Use /use {run_id} to select this run.")
        if checkpoint in {"no checkpoint recorded", "scientist stopped before recording a checkpoint"}:
            journal = f"journalctl --user -u {Systemd.unit(run_id)}"
            lines.append(f"Inspect the run service on the host\n{journal}")
            if checkpoint == "no checkpoint recorded":
                lines.append("There is no resumable checkpoint. Fix the launch problem, then start a fresh run with /new.")
            else:
                lines.append("Inspect the recorded run and its control directory on the host before taking further action. /resume is unavailable at this checkpoint.")
        if status.get("failure_kind") in {"authentication", "quota"}:
            lines.append(f"Native client reported {status['failure_kind']} failure.")
        if checkpoint == "awaiting_review":
            lines.append("Use /files to inspect the review packet before deciding.")
        for item in status.get("requests", []):
            lines.append(f"{item['id']} ({item['kind']})\n{item['question']}")
        if status.get("malformed_requests"):
            lines.append("Malformed scientific requests need repair in the run's work/requests directory on the host.\n"
                         + "\n\n".join(status["malformed_requests"]))
        if checkpoint == "awaiting_input" and status.get("requests"):
            lines.append("Use /answer <request-id> <source> and put the answer on the next line.")
        if checkpoint in RESUMABLE:
            lines.append("Use /resume when ready for the next cycle.")
        return self._reply("\n\n".join(lines))

    def _notify_finished_jobs(self):
        for run_id in list(self.state["pending_notices"]):
            try:
                if self.launcher.active(run_id):
                    continue
            except CommandError as exc:
                LOG.warning("Could not check scientist service %s: %s", run_id, exc)
                continue
            try:
                try:
                    status = self._checkpoint(run_id)
                except CommandError:
                    status = {"status": "could not read the checkpoint; check the host record"}
                self._show_status(run_id, status, notice=True)
            except TransportError as exc:
                LOG.warning("Checkpoint notice for %s failed: %s", run_id, exc)
                continue
            self.state["pending_notices"].remove(run_id)
            self._save()

    def _files(self, run_id, run, status):
        if status["status"] == "running" or not status.get("attempt"):
            return self._reply("No available review packet. See /status.")
        entry = status["attempt"]
        # Invalidate the old delivery before sending any part of a packet.
        self.state["delivered"].pop(run_id, None)
        self._save()
        try:
            attempt = inside(run, str(Path(entry["path"]) / "packet.json")).parent
            binding = entry["binding"]
            if content_binding(attempt) != binding:
                raise ValueError("review packet changed")
            documents = [(Path(relative).name, inside(attempt, relative).read_bytes()) for relative in REVIEW_FILES]
            candidate = json.loads(inside(attempt, "candidate.json").read_bytes())
            verification = json.loads((attempt / "packet.json").read_bytes())["verification"]
            if content_binding(attempt) != binding:
                raise ValueError("review packet changed during snapshot")
        except (OSError, ValueError, KeyError):
            raise CommandError("Could not load a complete, unchanged review packet. Check /status and the host record.") from None
        verdict = {"proved": "Lean checks passed", "proved_if": "Lean checks passed with assumptions or gaps"}
        result = "No completed proof verdict"
        if verification.get("check_complete") is True:
            result = verdict.get(verification.get("verdict"), result)
        lines = [f"Review packet for {run_id}, {attempt.name}.",
                 result,
                 f"Proof scope\n{candidate['proof_scope']}"]
        additions = []
        for item in verification.get("added_assumptions", []):
            label = f"Gap in {item['in']}" if item["kind"] == "gap" else f"Axiom {item['name']}"
            use = "used" if item["used"] else "unused"
            additions.append(f"{label} ({use})\n{item['statement']}")
        for heading, items in (
            ("Supplied facts", candidate["user_facts"]),
            ("Model choices", candidate["model_choices"]),
            ("Sources", candidate["sources"]),
            ("Conclusions", [f"{label} ({name})" for label, name in candidate["conclusions"].items()]),
            ("Verifier's added assumptions and gaps", additions),
            ("Conditional dependencies", verification.get("conditional_on", [])),
        ):
            if items:
                lines.append(heading + "\n" + "\n".join(f"• {item}" for item in items))
        messages = self._reply("\n\n".join(lines), review_run=run_id)
        for name, data in documents:
            message_id = self.transport.send_document(self.config.owner_id, name, data)
            self._record_review_message(run_id, message_id)
            messages.append(message_id)
        if status["status"] == "awaiting_review":
            messages.extend(self._reply("After inspecting the files, use /accept or /reject <feedback>.", review_run=run_id))
            self.state["delivered"][run_id] = {"binding": binding, "messages": messages}
            self._save()

    def _review(self, run_id, run, status, command, args, message):
        if status["status"] != "awaiting_review":
            return self._reply("No packet awaiting review. See /status.")
        delivery = self.state["delivered"].get(run_id)
        if delivery is None or delivery["binding"] != status["attempt"]["binding"]:
            return self._reply("Use /files to inspect the current packet before reviewing it.")
        reply = message.get("reply_to_message")
        reply_id = reply.get("message_id", 0) if reply is not None else None
        first_delivery = min(delivery["messages"])
        last_delivery = max(delivery["messages"])
        if (message["message_id"] <= last_delivery
                or (reply_id is not None and reply_id < first_delivery)):
            return self._reply("Send your decision after the current packet arrives. If replying to a message, choose one from the current delivery or later.")
        reply_run = self.state["review_messages"].get(str(reply_id))
        if reply_run is not None and reply_run != run_id:
            return self._reply("That review message belongs to another run. Select its run or review the selected run's packet.")
        reason = args.strip()
        if command == "/reject" and not reason:
            return self._reply("Use /reject <feedback> with the scientific issue to revise.")
        decision = command[1:]
        reason = reason or "Operator accepted the scientific review packet in the private Telegram conversation."
        self._cli("review", str(run), "--decision", decision, "--binding", delivery["binding"], f"--reason={reason}")
        del self.state["delivered"][run_id]
        self._save()
        suffix = " Use /resume when ready for revision." if decision == "reject" else ""
        return self._reply(f"Review recorded for {run_id}.{suffix}")

    def _answer(self, run, status, args):
        header, _, answer = args.partition("\n")
        parts = header.split(maxsplit=1)
        if len(parts) != 2 or not REQUEST_ID.fullmatch(parts[0]) or not parts[1].strip() or not answer.strip():
            return self._reply("Use /answer <request-id> <source> and put the answer on the next line.")
        request_id, source = parts
        if status["status"] != "awaiting_input" or not any(item["id"] == request_id for item in status["requests"]):
            return self._reply("That request is not pending for this run. See /status.")
        response_file = self.config.state_dir / "inputs" / f"response-{uuid.uuid4().hex}.txt"
        atomic_write(response_file, answer.encode())
        try:
            checkpoint = self._cli("respond", str(run), "--request-id", request_id,
                                   "--response-file", str(response_file), f"--source={source.strip()}")
        finally:
            response_file.unlink()
        if checkpoint == "awaiting_input":
            return self._reply("Answer recorded. See /status for the remaining requests.")
        return self._reply("Answer recorded. Use /resume when ready for the next cycle.")

    def poll_once(self):
        self.recover()
        self._notify_finished_jobs()
        for update in self.transport.get_updates(self.offset()):
            self.handle(update)


@click.command()
@click.option("--config", "config_path", required=True, type=click.Path(exists=True, dir_okay=False, path_type=Path))
def main(config_path):
    """Poll a private operator's Telegram conversation."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        config = Config.load(config_path.absolute())
        token = config.token_file.read_text().strip()
        if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
            raise ValueError("invalid token format")
        ensure_directory(config.state_dir)
    except (OSError, TypeError, ValueError):
        raise click.ClickException("Could not load the adapter config or bot token file.") from None
    lock_path = config.state_dir / "instance.lock"
    protocol = config.protocol_binary or Path(sys.argv[0]).absolute().with_name("vcs-protocol")
    with os.fdopen(os.open(lock_path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600), "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise click.ClickException("An adapter already owns this state directory.") from None
        adapter = Adapter(config, BotAPI(token), Systemd(), [str(protocol)])
        while True:
            try:
                adapter.poll_once()
            except TransportError as exc:
                LOG.warning("Polling failed: %s", exc)
                time.sleep(3)
