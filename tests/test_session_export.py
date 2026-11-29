import json
from datetime import datetime

from vcs_session_export import export_sessions


def test_date_filter_uses_requested_timezone_and_keeps_tool_edit(tmp_path):
    source = tmp_path / "session.jsonl"
    rows = [
        {"timestamp": "2026-10-31T20:59:00Z", "type": "response_item", "payload": {
            "type": "message", "role": "user", "content": [{"type": "input_text", "text": "Yesterday"}]}},
        {"timestamp": "2026-10-31T21:00:00Z", "type": "response_item", "payload": {
            "type": "message", "role": "user", "content": [{"type": "input_text", "text": "Today"}]}},
        {"timestamp": "2026-10-31T21:01:00Z", "type": "response_item", "payload": {
            "type": "custom_tool_call", "call_id": "edit", "name": "apply_patch", "input": "*** source edit ***"}},
        {"timestamp": "2026-10-31T21:02:00Z", "type": "response_item", "payload": {
            "type": "custom_tool_call_output", "call_id": "edit", "output": "Applied"}},
        {"timestamp": "2026-10-31T21:03:00Z", "type": "response_item", "payload": {
            "type": "reasoning", "summary": "private reasoning"}},
        {"timestamp": "2026-11-01T21:00:00Z", "type": "response_item", "payload": {
            "type": "message", "role": "user", "content": [{"type": "input_text", "text": "Tomorrow"}]}},
    ]
    source.write_text("\n".join(json.dumps(r) for r in rows)+"\n")
    output = tmp_path / "export"
    result = export_sessions([source], datetime(2026, 11, 1), "Europe/Moscow", output)
    assert result["sessions"] == 1 and result["messages"] == 3
    exported = json.loads((output / "session-01.json").read_text())
    assert exported["messages"][0]["timestamp"].startswith("2026-11-01T00:00:00")
    assert exported["messages"][1]["input"] == "*** source edit ***"
    assert exported["messages"][2]["content"] == "Applied"
    for filename in ["session-01.md", "session-01.json", "session-01.html"]:
        value = (output / filename).read_text()
        assert "Today" in value and "Yesterday" not in value and "Tomorrow" not in value
        assert "private reasoning" not in value
    assert 'href="session-01.html"' in (output / "index.html").read_text()


def test_export_redacts_access_tokens_without_damaging_structured_content(tmp_path):
    token = "sk-proj-" + "test" * 10
    source = tmp_path / "session.jsonl"
    source.write_text(json.dumps({"timestamp": "2026-11-01T12:00:00Z", "type": "user", "message": {
        "content": "Example: " + token}})+"\n")
    output = tmp_path / "export"
    report = export_sessions([source], datetime(2026, 11, 1), "UTC", output)
    assert report["credential_redactions"] == 1
    value = json.loads((output / "session-01.json").read_text())
    assert value["messages"][0]["content"] == "Example: [credential omitted]"
