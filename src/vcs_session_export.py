"""Export selected native development conversations using the shared trace reader."""
from __future__ import annotations

from datetime import datetime, time, timedelta
import html
import json
from pathlib import Path
import re
import tempfile
from zoneinfo import ZoneInfo

import click

from vcs_trace_export import SECRET_PATTERNS, details, page, parse_trace


def text(value):
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)


def fenced(value):
    content = text(value)
    width = max([2, *[len(m[0]) for m in re.finditer(r"`+", content)]]) + 1
    fence = "`" * width
    return fence + "\n" + content + "\n" + fence


def read_session(source: Path, day: datetime, timezone: str) -> dict:
    zone = ZoneInfo(timezone)
    start = datetime.combine(day.date(), time(), zone)
    stop = start + timedelta(days=1)
    models = set()
    with tempfile.TemporaryDirectory(prefix="vcs-session-") as scratch:
        selected = Path(scratch) / "selected.jsonl"
        with source.open() as incoming, selected.open("w") as output:
            for line in incoming:
                row = json.loads(line)
                stamp = row.get("timestamp")
                if not isinstance(stamp, str):
                    continue
                at = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                if at.tzinfo is None:
                    raise ValueError("session timestamp has no timezone")
                if start <= at < stop:
                    output.write(line)
                    model = row.get("message", {}).get("model")
                    if row.get("type") == "turn_context":
                        model = row.get("payload", {}).get("model", model)
                    if isinstance(model, str) and not model.startswith("<"):
                        models.add(model)
        events = parse_trace(selected, label="session")
    messages = []
    tools = {e["call_id"]: e.get("name", "tool") for e in events if e["type"] == "tool_call"}
    for event in events:
        if event.get("role") not in {"user", "assistant", "tool"}:
            continue
        record = {k: v for k, v in event.items() if k not in {"source", "source_line", "native_id"}}
        if record.get("timestamp"):
            record["timestamp"] = datetime.fromisoformat(record["timestamp"].replace("Z", "+00:00")).astimezone(zone).isoformat()
        if record["type"] == "tool_result":
            record["name"] = tools.get(record["call_id"], "tool")
        messages.append(record)
    harness = "Claude Code" if ".claude" in source.parts else "Codex"
    return {"harness": harness, "models": sorted(models), "date": day.date().isoformat(), "timezone": timezone, "messages": messages}


def export_sessions(sources, day, timezone, output):
    sessions = [read_session(Path(source), day, timezone) for source in sources]
    sessions = [s for s in sessions if s["messages"]]
    sessions.sort(key=lambda s: s["messages"][0].get("timestamp", ""))
    output.mkdir(parents=True, exist_ok=True)
    links, redactions = [], 0
    private_key = re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----.*?(?:-----END (?:RSA |EC |OPENSSH )?PRIVATE KEY-----|\Z)", re.S)
    for index, session in enumerate(sessions, 1):
        # Redact parsed strings so credential patterns cannot break JSON syntax.
        def clean(value):
            nonlocal redactions
            if isinstance(value, str):
                for pattern in [private_key, *SECRET_PATTERNS]:
                    value, count = pattern.subn("[credential omitted]", value)
                    redactions += count
                return value
            if isinstance(value, list):
                return [clean(v) for v in value]
            if isinstance(value, dict):
                return {k: clean(v) for k, v in value.items()}
            return value
        session = clean(session)
        stem = f"session-{index:02}"
        title = f"{session['harness']} — {session['date']}"
        markdown = ["# " + title, "Times: " + timezone, ""]
        body = f'<nav><a href="index.html">Sessions</a></nav><h1>{html.escape(title)}</h1>'
        body += f'<p>{html.escape(timezone)} · <a href="{stem}.json">JSON</a> · <a href="{stem}.md">Markdown</a></p>'
        for event in session["messages"]:
            label = event.get("timestamp", "")[11:19] + " "
            label += event.get("role", "") if event["type"] == "message" else event["type"].replace("_", " ") + " — " + event.get("name", "tool")
            content = event.get("input") if event["type"] == "tool_call" else event.get("content", "")
            markdown += ["## " + label, "", fenced(content), ""]
            body += details(label, text(content), opened=event["type"] == "message")
        (output / (stem + ".json")).write_text(json.dumps(session, ensure_ascii=False, indent=2)+"\n")
        (output / (stem + ".md")).write_text("\n".join(markdown))
        (output / (stem + ".html")).write_text(page(title, body))
        links.append(f'<li><a href="{stem}.html">{html.escape(title)} · session {index}</a></li>')
    (output / "index.html").write_text(page("Session transcripts", "<h1>Session transcripts</h1><ul>"+"".join(links)+"</ul>"))
    return {"sessions": len(sessions), "messages": sum(len(s["messages"]) for s in sessions), "credential_redactions": redactions}


@click.command()
@click.option("--source", type=click.Path(exists=True, dir_okay=False, path_type=Path), multiple=True, required=True)
@click.option("--date", "day", type=click.DateTime(formats=["%Y-%m-%d"]), required=True)
@click.option("--timezone", default="UTC", show_default=True)
@click.option("--output", type=click.Path(file_okay=False, path_type=Path), required=True)
def main(source, day, timezone, output):
    """Export one calendar day's messages, code edits, tool calls and results."""
    click.echo(json.dumps(export_sessions(source, day, timezone, output)))


if __name__ == "__main__":
    main()
