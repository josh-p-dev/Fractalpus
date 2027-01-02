"""Behavioral tests for BH-6A (#9487) MCP cellular dispatch decomposition."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from fractalpus.mcp_server import octopus_unified_tools, server, tool_dispatch_cells
from fractalpus.mcp_server.tools import MCPToolError

EXPECTED_TOOL_NAMES = {
    "astra_sniper",
    "blood_bench",
    "epistemic_tablets",
    "octopus_brain",
    "octopus_census",
    "octopus_mesh",
    "octopus_quality",
    "reopen_radar",
    "wave_compile",
}


def test_lazy_backend_loading_on_import_and_schema_list() -> None:
    """Importing unified tools & listing schemas must not eagerly load heavy backends."""
    probe = (
        "import json, sys; "
        "import fractalpus.mcp_server.octopus_unified_tools as out; "
        "import fractalpus.mcp_server.server as srv; "
        "schemas = out.list_octopus_unified_tools(); "
        "heavy = ["
        "'fractalpus.smartscripts.s2_providers.claude_code', "
        "'fractalpus.astra_pool', "
        "'fractalpus.claude_pool', "
        "'fractalpus.native_blood_runner', "
        "'fractalpus.octopus_ledger.census'"
        "]; "
        "loaded = [m for m in heavy if m in sys.modules]; "
        "print(json.dumps({'count': len(schemas), 'loaded': loaded}))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout.strip())
    assert payload["count"] == 9
    assert payload["loaded"] == [], f"Eagerly loaded heavy backends: {payload['loaded']}"


def test_tool_schema_backwards_compatibility() -> None:
    """All 9 unified Octopus MCP tools preserve names, schema types, and registration API."""
    schemas = octopus_unified_tools.list_octopus_unified_tools()
    by_name = {s["name"]: s for s in schemas}
    assert set(by_name) == EXPECTED_TOOL_NAMES

    for name, spec in by_name.items():
        schema = spec["inputSchema"]
        assert schema["type"] == "object", f"{name} schema type must be object"
        assert schema["additionalProperties"] is False
        assert isinstance(schema["properties"], dict)

    assert by_name["octopus_brain"]["inputSchema"]["properties"]["action"]["enum"] == sorted(
        tool_dispatch_cells.BRAIN_ACTIONS
    )
    assert by_name["octopus_quality"]["inputSchema"]["properties"]["action"]["enum"] == sorted(
        tool_dispatch_cells.QUALITY_ACTIONS
    )
    assert by_name["octopus_mesh"]["inputSchema"]["properties"]["action"]["enum"] == sorted(
        tool_dispatch_cells.MESH_ACTIONS
    )
    assert by_name["wave_compile"]["inputSchema"]["properties"]["tasks"]["items"][
        "required"
    ] == ["files"]

    registered = octopus_unified_tools.register_octopus_unified_tools()
    assert set(registered) == EXPECTED_TOOL_NAMES
    removed = octopus_unified_tools.unregister_octopus_unified_tools()
    assert set(removed) == EXPECTED_TOOL_NAMES


def test_facade_symbol_compatibility() -> None:
    """Thin facade modules preserve legacy helper symbols and JSON-RPC constants."""
    for sym in (
        "OCTOPUS_UNIFIED_TOOL_SPECS",
        "list_octopus_unified_tools",
        "register_octopus_unified_tools",
        "unregister_octopus_unified_tools",
        "_BRAIN_ACTIONS",
        "_QUALITY_ACTIONS",
        "_MESH_ACTIONS",
        "_safe_dict",
        "_read_repo_json",
        "_load_peer_sniper_flags",
        "_handle_octopus_census",
        "_handle_wave_compile",
        "_handle_blood_bench",
        "_handle_octopus_brain",
        "_handle_octopus_quality",
        "_handle_octopus_mesh",
        "_handle_astra_sniper",
        "_handle_epistemic_tablets",
        "_handle_reopen_radar",
        "_try_optional_organ",
        "_has_explicit_override_module",
    ):
        assert hasattr(octopus_unified_tools, sym), f"Missing facade symbol: {sym}"

    assert server.JSONRPC_PARSE_ERROR == tool_dispatch_cells.JSONRPC_PARSE_ERROR
    assert server.JSONRPC_INVALID_PARAMS == tool_dispatch_cells.JSONRPC_INVALID_PARAMS
    assert server.JSONRPC_METHOD_NOT_FOUND == tool_dispatch_cells.JSONRPC_METHOD_NOT_FOUND


def test_dispatch_latency_under_200ms(tmp_path: Path) -> None:
    """Core/lightweight MCP dispatch paths complete well under 200ms."""
    srv = server.MCPServer(repo_root=tmp_path)

    t0 = time.perf_counter()
    ping_resp = srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "ping"})
    init_resp = srv.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "initialize",
            "params": {"protocolVersion": "2025-03-26"},
        }
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert ping_resp is not None and ping_resp["result"] == {}
    assert init_resp is not None and init_resp["result"]["protocolVersion"] == "2025-03-26"
    assert elapsed_ms < 200.0, f"Core dispatch took {elapsed_ms:.2f}ms (>= 200ms)"

    t1 = time.perf_counter()
    wave_res = tool_dispatch_cells.dispatch_unified_tool(
        "wave_compile",
        {
            "mode": "plan",
            "dry_run": True,
            "tasks": [
                {"task_id": "a", "files": ["src/a.py"]},
                {"task_id": "b", "files": ["src/b.py"]},
            ],
        },
        tmp_path,
    )
    wave_ms = (time.perf_counter() - t1) * 1000.0
    assert wave_res["ok"] is True
    assert wave_res["disjoint"] is True
    assert wave_ms < 200.0, f"wave_compile dispatch took {wave_ms:.2f}ms (>= 200ms)"


def test_cell_dispatch_error_handling(tmp_path: Path) -> None:
    """Dispatch cells reject unknown tools, invalid actions, and malformed params cleanly."""
    with pytest.raises(MCPToolError, match="Unknown unified MCP tool"):
        tool_dispatch_cells.dispatch_unified_tool("nonexistent_tool", {}, tmp_path)

    with pytest.raises(MCPToolError, match="Invalid octopus_brain action"):
        tool_dispatch_cells.dispatch_unified_tool(
            "octopus_brain", {"action": "bogus"}, tmp_path
        )

    with pytest.raises(MCPToolError, match="Field 'params' must be a JSON object"):
        tool_dispatch_cells.dispatch_unified_tool(
            "octopus_quality", {"action": "reflex", "params": "not-a-dict"}, tmp_path
        )

    srv = server.MCPServer(repo_root=tmp_path)
    unknown = srv.handle_message({"jsonrpc": "2.0", "id": 9, "method": "no/such"})
    assert unknown is not None
    assert unknown["error"]["code"] == server.JSONRPC_METHOD_NOT_FOUND

    bad_call = srv.handle_message(
        {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": "bad"}
    )
    assert bad_call is not None
    assert bad_call["error"]["code"] == server.JSONRPC_INVALID_PARAMS
