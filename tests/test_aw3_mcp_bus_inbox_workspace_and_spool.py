"""Behavioral tests for AW-3 (#8092): MCP bus_inbox explicit workspace & Windows spool tolerance."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.mcp_server.comms_tools import (
    call_comms_tool,
    get_comms_tool,
)
from fractalpus.mcp_server.tools import MCPToolError


def _write_spool(inbox_dir: Path, name: str, content: str) -> Path:
    inbox_dir.mkdir(parents=True, exist_ok=True)
    path = inbox_dir / name
    path.write_text(content, encoding="utf-8")
    return path


def _make_record(seq: int, recipient: str, msg: str, idem: str) -> dict[str, object]:
    return {
        "seq": seq,
        "recipient_key": recipient,
        "idempotency_key": idem,
        "reason": "offline_or_mid_rotation",
        "spooled_at_utc": "2027-01-01T00:00:00Z",
        "envelope": {
            "schema_version": "1.0",
            "envelope_id": f"env-{seq}",
            "kind": "PROGRESS",
            "priority": "NORMAL",
            "to": recipient,
            "message": msg,
            "idempotency_key": idem,
        },
    }


def test_bus_inbox_schema_declares_workspace_property() -> None:
    spec = get_comms_tool("bus_inbox")
    assert spec is not None
    props = spec.input_schema["properties"]
    assert "workspace" in props
    assert props["workspace"]["type"] == "string"


def test_bus_inbox_explicit_workspace_reads_external_repo_inbox(tmp_path: Path) -> None:
    caller_repo = tmp_path / "caller_repo"
    (caller_repo / ".ops").mkdir(parents=True)

    external_repo = tmp_path / "external_repo"
    external_inbox = external_repo / ".ops" / "bus_inbox"
    rec = _make_record(1, "cid-ext-1", "hello from external workspace", "idem-ext-1")
    _write_spool(external_inbox, "cid-ext-1.jsonl", json.dumps(rec) + "\n")

    # Even when repo_root points to caller_repo (which has no messages),
    # explicit `workspace` resolves to external_repo and returns its inbox.
    listed = call_comms_tool(
        "bus_inbox",
        {
            "action": "list",
            "recipient": "cid-ext-1",
            "workspace": str(external_repo),
        },
        repo_root=caller_repo,
    )
    assert listed["action"] == "list"
    assert len(listed["messages"]) == 1
    assert listed["messages"][0]["idempotency_key"] == "idem-ext-1"
    assert listed["messages"][0]["envelope"]["message"] == "hello from external workspace"

    # Also verify relative ops_dir is validated against explicit workspace, not caller_repo.
    drained = call_comms_tool(
        "bus_inbox",
        {
            "action": "drain",
            "recipient": "cid-ext-1",
            "workspace": str(external_repo),
            "ops_dir": ".ops",
            "ack": True,
        },
        repo_root=caller_repo,
    )
    assert drained["action"] == "drain"
    assert len(drained["messages"]) == 1
    assert drained["messages"][0]["idempotency_key"] == "idem-ext-1"


def test_bus_inbox_explicit_workspace_file_uri(tmp_path: Path) -> None:
    external_repo = tmp_path / "uri_repo"
    external_inbox = external_repo / ".ops" / "bus_inbox"
    rec = _make_record(1, "cid-uri-1", "uri workspace message", "idem-uri-1")
    _write_spool(external_inbox, "cid-uri-1.jsonl", json.dumps(rec) + "\n")

    listed = call_comms_tool(
        "bus_inbox",
        {
            "action": "list",
            "recipient": "cid-uri-1",
            "workspace": external_repo.as_uri(),
        },
    )
    assert listed["action"] == "list"
    assert len(listed["messages"]) == 1
    assert listed["messages"][0]["idempotency_key"] == "idem-uri-1"


def test_bus_inbox_tolerates_blank_lines_crlf_cursor_and_zero_byte_lock(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    inbox_dir = ops_dir / "bus_inbox"
    inbox_dir.mkdir(parents=True)

    rec1 = _make_record(1, "cid-win-1", "first message", "idem-win-1")
    rec2 = _make_record(2, "cid-win-1", "second message", "idem-win-2")

    # UTF-8 BOM + CRLF + blank lines + trailing newline (Windows spool pattern).
    spool_bytes = (
        "\ufeff\r\n"
        + json.dumps(rec1)
        + "\r\n   \r\n\r\n"
        + json.dumps(rec2)
        + "\r\n\r\n"
    ).encode("utf-8")
    (inbox_dir / "cid-win-1.jsonl").write_bytes(spool_bytes)

    # .cursor.json sidecar, 0-byte .lock file, and stray .tmp sidecar must all be tolerated.
    (inbox_dir / "cid-win-1.cursor.json").write_text(
        json.dumps({"recipient_key": "cid-win-1", "last_seq": 2, "acked_idempotency_keys": []}),
        encoding="utf-8",
    )
    (inbox_dir / ".cid-win-1.jsonl.lock").write_bytes(b"")
    (inbox_dir / "cid-win-1.jsonl.lock").write_bytes(b"")
    (inbox_dir / ".cid-win-1.jsonl.tmp").write_text("{partial", encoding="utf-8")

    listed = call_comms_tool(
        "bus_inbox",
        {
            "action": "list",
            "recipient": "cid-win-1",
            "workspace": str(tmp_path),
        },
    )
    assert listed["action"] == "list"
    assert [m["idempotency_key"] for m in listed["messages"]] == ["idem-win-1", "idem-win-2"]


def test_bus_inbox_corrupt_spool_reports_filename_line_and_snippet(tmp_path: Path) -> None:
    inbox_dir = tmp_path / ".ops" / "bus_inbox"
    rec1 = _make_record(1, "cid-bad-1", "valid line 1", "idem-bad-1")
    _write_spool(
        inbox_dir,
        "cid-bad-1.jsonl",
        json.dumps(rec1) + "\n\n{not-valid-json-here\n",
    )

    with pytest.raises(MCPToolError) as exc_info:
        call_comms_tool(
            "bus_inbox",
            {
                "action": "list",
                "recipient": "cid-bad-1",
                "workspace": str(tmp_path),
            },
        )
    msg = str(exc_info.value)
    assert "spool_corrupt" in msg
    assert "cid-bad-1.jsonl" in msg
    assert "line 3" in msg
    assert "{not-valid-json-here" in msg


def test_bus_inbox_non_object_spool_line_reports_diagnostics(tmp_path: Path) -> None:
    inbox_dir = tmp_path / ".ops" / "bus_inbox"
    _write_spool(inbox_dir, "cid-arr-1.jsonl", "[1, 2, 3]\n")

    with pytest.raises(MCPToolError) as exc_info:
        call_comms_tool(
            "bus_inbox",
            {
                "action": "drain",
                "recipient": "cid-arr-1",
                "workspace": str(tmp_path),
            },
        )
    msg = str(exc_info.value)
    assert "spool_corrupt" in msg
    assert "cid-arr-1.jsonl" in msg
    assert "line 1" in msg
    assert "[1, 2, 3]" in msg


def test_bus_inbox_rejects_invalid_and_plugin_workspaces(tmp_path: Path) -> None:
    with pytest.raises(MCPToolError, match="does not exist"):
        call_comms_tool(
            "bus_inbox",
            {
                "action": "list",
                "recipient": "cid-x",
                "workspace": str(tmp_path / "missing_dir"),
            },
        )

    plugin_dir = tmp_path / "fake_plugin"
    (plugin_dir / "_plugin_root").mkdir(parents=True)
    with pytest.raises(MCPToolError, match="plugin installation"):
        call_comms_tool(
            "bus_inbox",
            {
                "action": "list",
                "recipient": "cid-x",
                "workspace": str(plugin_dir),
            },
        )

    with pytest.raises(MCPToolError, match="empty"):
        call_comms_tool(
            "bus_inbox",
            {
                "action": "list",
                "recipient": "cid-x",
                "workspace": "   ",
            },
        )

    with pytest.raises(MCPToolError, match="Hard Privacy Rail"):
        call_comms_tool(
            "bus_inbox",
            {
                "action": "list",
                "recipient": "cid-x",
                "workspace": str(tmp_path / ".ssh"),
            },
        )
