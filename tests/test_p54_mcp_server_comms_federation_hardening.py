"""Behavioral hardening tests for MCP server discovery, comms tools, and federation tools."""

from __future__ import annotations

from pathlib import Path

import pytest

from fractalpus.mcp_server.comms_tools import (
    call_comms_tool,
    list_comms_tools,
    register_comms_tools,
)
from fractalpus.mcp_server.discovery import (
    Gen3OrganCell,
    discover_gen3_organs,
    discover_tool_modules,
)
from fractalpus.mcp_server.federation_tools import (
    call_federation_tool,
    list_federation_tools,
    register_federation_tools,
)
from fractalpus.mcp_server.tools import MCPToolError

# ---------------------------------------------------------------------------
# discovery.py hardening
# ---------------------------------------------------------------------------


def test_discover_tool_modules_handles_invalid_and_missing_paths(tmp_path: Path) -> None:
    errors: list[dict[str, str]] = []
    missing = tmp_path / "does_not_exist"
    assert discover_tool_modules(missing, record_errors=errors) == []
    assert errors

    bad_type_errors: list[dict[str, str]] = []
    assert discover_tool_modules(12345, record_errors=bad_type_errors) == []  # type: ignore[arg-type]
    assert bad_type_errors

    null_errors: list[dict[str, str]] = []
    assert discover_tool_modules("bad\x00path", record_errors=null_errors) == []  # type: ignore[arg-type]
    assert null_errors


def test_discover_tool_modules_skips_broken_module_fail_open(tmp_path: Path) -> None:
    (tmp_path / "broken_mod.py").write_text("raise RuntimeError('boom')\n", encoding="utf-8")
    (tmp_path / "valid_mod.py").write_text(
        "MCP_AUTO_REGISTER = True\ndef register_demo_tools():\n    return ['demo']\n",
        encoding="utf-8",
    )
    errors: list[dict[str, str]] = []
    registered = discover_tool_modules(tmp_path, record_errors=errors)
    assert "valid_mod" in registered
    assert any(e.get("module") == "broken_mod" for e in errors)


def test_discover_gen3_organs_handles_invalid_paths_and_broken_organs(tmp_path: Path) -> None:
    errors: list[dict[str, str]] = []
    assert discover_gen3_organs(12345, record_errors=errors) == []  # type: ignore[arg-type]
    assert errors

    (tmp_path / "bad_organ.py").write_text("1 / 0\n", encoding="utf-8")
    (tmp_path / "good_organ.py").write_text(
        "ORGAN_META = {'name': 'demo_organ', 'description': 'ok', 'priority': 'bad_int'}\n"
        "def handle(args, repo_root):\n"
        "    return {'ok': True}\n",
        encoding="utf-8",
    )
    scan_errors: list[dict[str, str]] = []
    organs = discover_gen3_organs(tmp_path, record_errors=scan_errors)
    assert any(o["name"] == "demo_organ" and o["priority"] == 100 for o in organs)
    assert any(e.get("module") == "bad_organ" for e in scan_errors)


def test_gen3_organ_cell_invalid_priority_falls_back_to_default(tmp_path: Path) -> None:
    class BadPriorityCell(Gen3OrganCell):
        organ_name = "bad_priority_cell"
        priority = "not-a-number"  # type: ignore[assignment]

    cell = BadPriorityCell()
    assert cell._meta["priority"] == 100
    resp = cell.handle({}, tmp_path)
    assert resp["ok"] is False
    assert resp["status"] == "unimplemented"


# ---------------------------------------------------------------------------
# comms_tools.py hardening
# ---------------------------------------------------------------------------


def test_comms_tools_end_to_end_directory_send_and_inbox(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)

    registered = register_comms_tools()
    assert "bus_send" in registered
    assert "bus_directory" in registered
    assert "bus_inbox" in registered
    assert len(list_comms_tools()) >= 3

    reg = call_comms_tool(
        "bus_directory",
        {
            "action": "register",
            "role_key": "l2:demo",
            "conversation_id": "cid-demo-1",
            "slot": "s1",
            "role": "builder",
            "level": "L2",
        },
        repo_root=tmp_path,
    )
    assert reg["action"] == "register"

    listing = call_comms_tool("bus_directory", {"action": "list"}, repo_root=tmp_path)
    assert listing["action"] == "list"

    sent = call_comms_tool(
        "bus_send",
        {
            "to": "l2:demo",
            "kind": "PROGRESS",
            "message": "hello",
            "ttl_s": 60,
        },
        repo_root=tmp_path,
    )
    assert isinstance(sent, dict)

    inbox = call_comms_tool(
        "bus_inbox",
        {"action": "list", "recipient": "cid-demo-1"},
        repo_root=tmp_path,
    )
    assert inbox["action"] == "list"


def test_comms_tools_reject_malformed_inputs(tmp_path: Path) -> None:
    with pytest.raises(MCPToolError):
        call_comms_tool(["unhashable"], {}, repo_root=tmp_path)  # type: ignore[arg-type]

    with pytest.raises(MCPToolError):
        call_comms_tool(
            "bus_send",
            {"to": "l2:demo", "kind": "PROGRESS", "message": 12345},
            repo_root=tmp_path,
        )

    with pytest.raises(MCPToolError):
        call_comms_tool(
            "bus_send",
            {"to": "l2:demo", "kind": "PROGRESS", "ttl_s": 0},
            repo_root=tmp_path,
        )

    with pytest.raises(MCPToolError):
        call_comms_tool(
            "bus_directory",
            {"action": "register", "role_key": "r", "conversation_id": "c", "slot": 99},
            repo_root=tmp_path,
        )

    with pytest.raises(MCPToolError):
        call_comms_tool(
            "bus_inbox",
            {"action": "session_start_drain", "cid": "c1", "role": ["bad"]},
            repo_root=tmp_path,
        )

    with pytest.raises(MCPToolError):
        call_comms_tool(
            "bus_directory",
            {"action": "list", "ops_dir": "../outside"},
            repo_root=tmp_path,
        )


# ---------------------------------------------------------------------------
# federation_tools.py hardening
# ---------------------------------------------------------------------------


def test_federation_tools_end_to_end_registry_publish_status(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    peer_repo = tmp_path / "peer_repo"
    (peer_repo / ".ops").mkdir(parents=True, exist_ok=True)

    registered = register_federation_tools()
    assert "federation_registry" in registered
    assert "federation_publish" in registered
    assert "federation_status" in registered
    assert len(list_federation_tools()) >= 3

    reg = call_federation_tool(
        "federation_registry",
        {
            "action": "register",
            "repo_id": "peer-alpha",
            "repo_root": str(peer_repo),
            "subscribed_topics": ["#release"],
            "transport_mode": "local_inbox",
        },
        repo_root=tmp_path,
    )
    assert reg["action"] == "register"

    pub = call_federation_tool(
        "federation_publish",
        {
            "upstream_repo": "main-repo",
            "topic": "#release",
            "payload": {"version": "1.0.0"},
            "message": "release ready",
        },
        repo_root=tmp_path,
    )
    assert isinstance(pub, dict)

    status = call_federation_tool(
        "federation_status",
        {"recent_limit": 5},
        repo_root=tmp_path,
    )
    assert isinstance(status, dict)


def test_federation_tools_reject_malformed_inputs_and_privacy_violations(tmp_path: Path) -> None:
    with pytest.raises(MCPToolError):
        call_federation_tool({"bad": "name"}, {}, repo_root=tmp_path)  # type: ignore[arg-type]

    with pytest.raises(MCPToolError):
        call_federation_tool(
            "federation_registry",
            {
                "action": "register",
                "repo_id": "peer-stdio",
                "repo_root": str(tmp_path),
                "transport_mode": "mcp_stdio",
                "mcp_command": [],
            },
            repo_root=tmp_path,
        )

    with pytest.raises(MCPToolError):
        call_federation_tool(
            "federation_registry",
            {
                "action": "register",
                "repo_id": "peer-null",
                "repo_root": str(tmp_path),
                "transport_mode": "mcp_stdio",
                "mcp_command": ["python", "bad\x00arg"],
            },
            repo_root=tmp_path,
        )

    with pytest.raises(MCPToolError):
        call_federation_tool(
            "federation_registry",
            {
                "action": "register",
                "repo_id": "peer-secret",
                "repo_root": str(tmp_path / ".ssh" / "id_rsa"),
            },
            repo_root=tmp_path,
        )

    with pytest.raises(MCPToolError):
        call_federation_tool("federation_status", {"recent_limit": 0}, repo_root=tmp_path)
