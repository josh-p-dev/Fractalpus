"""Behavioral tests for Gap #1B MCP server tool, Gen-3 organ, GitHub bot & replay card wiring."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fractalpus.mcp_server.discovery import (
    discover_gen3_organs,
    discover_tool_modules,
    last_discovery_errors,
)
from fractalpus.mcp_server.server import MCPServer
from fractalpus.mcp_server.tools import call_tool, list_tools


def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / ".ops").mkdir(parents=True, exist_ok=True)
    (repo / ".git").mkdir(exist_ok=True)
    return repo


def _mcp_call_tool(server: MCPServer, tool_name: str, arguments: dict[str, Any], req_id: int = 1) -> dict[str, Any]:
    resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        }
    )
    assert resp is not None
    assert "error" not in resp, f"Unexpected JSON-RPC error: {resp}"
    result = resp["result"]
    payload = json.loads(result["content"][0]["text"])
    assert isinstance(payload, dict)
    return payload


def test_builtin_tool_modules_registered_and_exposed_via_mcp_server(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    registered = discover_tool_modules()
    errors = last_discovery_errors()
    assert errors == [], f"Unexpected MCP tool discovery errors: {errors}"
    for stem in ("comms_tools", "federation_tools", "ghost_hands_tools", "octopus_unified_tools"):
        assert stem in registered

    tool_names = {t["name"] for t in list_tools(repo_root=repo)}
    expected_tools = {
        "bus_send",
        "bus_directory",
        "bus_inbox",
        "federation_registry",
        "federation_publish",
        "federation_status",
        "ghost_hands_status",
        "ghost_hands_run_goal",
        "ghost_hands_observe",
        "ghost_hands_act",
        "ghost_hands_watch",
        "ghost_hands_handoff",
        "octopus_brain",
        "octopus_quality",
        "octopus_mesh",
        "octopus_census",
        "wave_compile",
        "blood_bench",
        "astra_sniper",
        "epistemic_tablets",
        "reopen_radar",
        "fractalpus_do",
    }
    assert expected_tools.issubset(tool_names)

    server = MCPServer(repo_root=repo)
    list_resp = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
    assert list_resp is not None
    server_tools = {t["name"] for t in list_resp["result"]["tools"]}
    assert expected_tools.issubset(server_tools)


def test_wired_mcp_tools_execute_live_roundtrips(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    server = MCPServer(repo_root=repo)

    # comms_tools
    comms_dir = _mcp_call_tool(server, "bus_directory", {"action": "list"}, req_id=1)
    assert comms_dir["action"] == "list"
    assert isinstance(comms_dir["directory"], dict)

    # federation_tools
    fed_status = _mcp_call_tool(server, "federation_status", {}, req_id=2)
    assert isinstance(fed_status, dict)

    # ghost_hands_tools
    gh_handoff = _mcp_call_tool(server, "ghost_hands_handoff", {"action": "list"}, req_id=3)
    assert gh_handoff["ok"] is True
    assert gh_handoff["handoffs"] == []

    # octopus_unified_tools -> octopus_brain_tools
    brain_res = _mcp_call_tool(
        server,
        "octopus_brain",
        {"action": "profile", "params": {"emit_ledger": False}},
        req_id=4,
    )
    assert "profile" in brain_res
    assert "ledger_summary" in brain_res

    # octopus_unified_tools -> octopus_quality_tools
    quality_res = _mcp_call_tool(
        server,
        "octopus_quality",
        {"action": "reflex", "params": {"mode": "fast", "changed_files": []}},
        req_id=5,
    )
    assert quality_res["mode"] == "fast"
    assert "ledger_summary" in quality_res


def test_all_gen3_organs_discovered_and_dispatched_via_fractalpus_do(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    errors: list[dict[str, str]] = []
    organs = discover_gen3_organs(record_errors=errors)
    assert errors == [], f"Unexpected Gen-3 organ discovery errors: {errors}"
    organ_names = {o["name"] for o in organs}
    expected_organs = {
        "do",
        "cone_context",
        "rsi_cockpit",
        "truth_check",
        "handoff_capsule",
        "speculative_race",
        "cerebellum_status",
        "depot_explain",
        "github_bot",
        "replay_cards",
    }
    assert expected_organs.issubset(organ_names)

    listed = call_tool("fractalpus_do", {"intent": "enumerate organs", "organ": "list"}, repo_root=repo)
    assert listed["ok"] is True
    listed_names = {item["name"] for item in listed["organs"]}
    assert expected_organs.issubset(listed_names)

    for organ_name in sorted(expected_organs):
        res = call_tool(
            "fractalpus_do",
            {"intent": f"status for {organ_name}", "organ": organ_name, "dry_run": True},
            repo_root=repo,
        )
        assert isinstance(res, dict), f"Expected dict result from organ {organ_name}"
        if organ_name != "do":
            assert res.get("organ") == organ_name


def test_github_bot_organ_behavioral_gating_and_validation(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    server = MCPServer(repo_root=repo)

    status = _mcp_call_tool(
        server,
        "fractalpus_do",
        {"intent": "github bot status", "organ": "github_bot", "organ_params": {"action": "status"}},
        req_id=10,
    )
    assert status["ok"] is True
    assert "review" in status["valid_commands"]
    assert "OWNER" in status["trusted_associations"]

    allowed = _mcp_call_tool(
        server,
        "fractalpus_do",
        {
            "intent": "parse trusted PR comment",
            "organ": "github_bot",
            "organ_params": {
                "action": "parse_comment",
                "body": "@fractalpus smartscript nightly-audit",
                "author_association": "OWNER",
            },
        },
        req_id=11,
    )
    assert allowed["ok"] is True
    assert allowed["decision"]["action"] == "smartscript"
    assert allowed["decision"]["args"]["smartscript_id"] == "nightly-audit"

    denied = _mcp_call_tool(
        server,
        "fractalpus_do",
        {
            "intent": "reject untrusted PR comment",
            "organ": "github_bot",
            "organ_params": {
                "action": "parse_comment",
                "body": "@fractalpus review",
                "author_association": "NONE",
                "is_fork": True,
            },
        },
        req_id=12,
    )
    assert denied["ok"] is False
    assert denied["decision"]["action"] == "reject"
    assert denied["decision"]["trust_tier"] == "untrusted"

    bad_id = _mcp_call_tool(
        server,
        "fractalpus_do",
        {
            "intent": "reject path traversal smartscript id",
            "organ": "github_bot",
            "organ_params": {"action": "validate_smartscript_id", "smartscript_id": "../escape"},
        },
        req_id=13,
    )
    assert bad_id["ok"] is False
    assert bad_id["valid"] is False


def test_replay_cards_organ_render_generate_and_path_guard(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    metrics_path = repo / ".ops" / "metrics.json"
    metrics_path.write_text(
        json.dumps(
            {
                "title": "Gap1B Replay",
                "wave_topology": {"levels": 3, "lanes": 2, "workers": 4},
                "prs_merged": 2,
                "ci_latency_seconds": 19.5,
                "test_delta": {"passed": 50, "added": 5, "failed": 0},
                "cost_arbitrage": {"estimated_usd": 1.0, "baseline_usd": 4.0},
            }
        ),
        encoding="utf-8",
    )
    server = MCPServer(repo_root=repo)

    rendered = _mcp_call_tool(
        server,
        "fractalpus_do",
        {
            "intent": "render replay card",
            "organ": "replay_cards",
            "organ_params": {"action": "render", "format": "md", "input_path": ".ops/metrics.json"},
        },
        req_id=20,
    )
    assert rendered["ok"] is True
    assert rendered["format"] == "md"
    assert "Gap1B Replay" in rendered["content"]
    assert "75.0% saved" in rendered["content"]

    dry_gen = _mcp_call_tool(
        server,
        "fractalpus_do",
        {
            "intent": "dry-run generate replay card",
            "organ": "replay_cards",
            "dry_run": True,
            "organ_params": {
                "action": "generate",
                "input_path": ".ops/metrics.json",
                "out_path": ".ops/card.svg",
            },
        },
        req_id=21,
    )
    assert dry_gen["ok"] is True
    assert dry_gen["dry_run"] is True
    assert not (repo / ".ops" / "card.svg").exists()

    gen = _mcp_call_tool(
        server,
        "fractalpus_do",
        {
            "intent": "generate replay card",
            "organ": "replay_cards",
            "dry_run": False,
            "organ_params": {
                "action": "generate",
                "input_path": ".ops/metrics.json",
                "out_path": ".ops/card.svg",
            },
        },
        req_id=22,
    )
    assert gen["ok"] is True
    assert gen["format"] == "svg"
    out_file = repo / ".ops" / "card.svg"
    assert out_file.is_file()
    assert "<svg" in out_file.read_text(encoding="utf-8")

    traversal = _mcp_call_tool(
        server,
        "fractalpus_do",
        {
            "intent": "reject escaping out_path",
            "organ": "replay_cards",
            "organ_params": {"action": "generate", "out_path": "../escape.svg"},
        },
        req_id=23,
    )
    assert traversal["ok"] is False
    assert "escapes" in traversal["error"].lower()
