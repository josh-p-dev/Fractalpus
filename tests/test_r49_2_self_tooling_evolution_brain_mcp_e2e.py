"""Rev 49 Octopus-2 MCP Tool Registry & End-to-End Integration Tests.

Part A: Always-run MCP tool registration, schema, metadata, fail-closed
security/validation, Hard Privacy Rail, and dispatch-wiring tests.
Part B: Live end-to-end Rev 49 behavioral test across all 6 organs.
"""

from __future__ import annotations

import hmac
import importlib
import json
import secrets
import subprocess
import sys
import types
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from fractalpus.mcp_server.server import MCPServer
from fractalpus.mcp_server.tools import _TOOL_REGISTRY, MCPToolError, unregister_mcp_tool

EXPECTED_TOOL_NAMES: tuple[str, ...] = (
    "octopus_brain_cycle",
    "octopus_brain_profile",
    "octopus_brain_rollback",
    "octopus_autophagy_report",
    "octopus_approve_tier_b",
)

READ_ONLY_TOOLS = frozenset({"octopus_brain_profile", "octopus_autophagy_report"})
MUTATING_TOOLS = frozenset(
    {"octopus_brain_cycle", "octopus_brain_rollback", "octopus_approve_tier_b"}
)

ALL_SIX_ORGANS: tuple[str, ...] = (
    "cognitive_profiler",
    "library_compressor",
    "invention_synthesizer",
    "map_elites",
    "evolution",
    "autophagy",
)


def _unregister_all() -> None:
    for name in EXPECTED_TOOL_NAMES:
        unregister_mcp_tool(name)


@pytest.fixture()
def registered_octopus_tools() -> tuple[str, ...]:
    """Explicitly register octopus brain MCP tools and clean up on teardown."""
    from fractalpus.mcp_server.octopus_brain_tools import register_octopus_brain_tools

    _unregister_all()
    names = register_octopus_brain_tools()
    try:
        yield names
    finally:
        _unregister_all()


def _parse_tool_call_response(response: dict[str, Any] | None) -> tuple[bool, dict[str, Any]]:
    assert response is not None
    assert response["jsonrpc"] == "2.0"
    assert "result" in response, f"Unexpected JSON-RPC error: {response}"
    result = response["result"]
    assert isinstance(result.get("isError"), bool)
    content = result.get("content")
    assert isinstance(content, list) and len(content) >= 1
    assert content[0]["type"] == "text"
    payload = json.loads(content[0]["text"])
    assert isinstance(payload, dict)
    return result["isError"], payload


# ---------------------------------------------------------------------------
# Part A — Always-run MCP Tool & Security Tests
# ---------------------------------------------------------------------------


def test_zero_import_time_side_effects_and_registration() -> None:
    """Importing octopus_brain_tools must NOT mutate _TOOL_REGISTRY at import time."""
    _unregister_all()
    sys.modules.pop("fractalpus.mcp_server.octopus_brain_tools", None)

    try:
        mod = importlib.import_module("fractalpus.mcp_server.octopus_brain_tools")
        for name in EXPECTED_TOOL_NAMES:
            assert name not in _TOOL_REGISTRY, f"Import-time side effect registered {name}"

        assert mod.OCTOPUS_BRAIN_TOOL_NAMES == EXPECTED_TOOL_NAMES
        registered = mod.register_octopus_brain_tools()
        assert isinstance(registered, tuple)
        assert registered == EXPECTED_TOOL_NAMES
        for name in EXPECTED_TOOL_NAMES:
            assert name in _TOOL_REGISTRY

        listed = mod.list_octopus_brain_tools()
        assert isinstance(listed, list)
        listed_names = [entry["name"] for entry in listed]
        assert set(listed_names) == set(EXPECTED_TOOL_NAMES)

        for name in EXPECTED_TOOL_NAMES:
            spec = mod.get_octopus_brain_tool(name)
            assert spec is not None
            assert spec.name == name
        assert mod.get_octopus_brain_tool("nonexistent_octopus_tool") is None
    finally:
        _unregister_all()


def test_json_schema_and_read_only_metadata(registered_octopus_tools: tuple[str, ...]) -> None:
    from fractalpus.mcp_server.octopus_brain_tools import get_octopus_brain_tool

    assert set(registered_octopus_tools) == set(EXPECTED_TOOL_NAMES)
    for name in EXPECTED_TOOL_NAMES:
        spec = get_octopus_brain_tool(name)
        assert spec is not None
        schema = spec.input_schema
        assert isinstance(schema, dict)
        assert schema.get("type") == "object"
        assert isinstance(schema.get("properties"), dict)
        if name in READ_ONLY_TOOLS:
            assert spec.read_only is True, f"{name} must be read_only=True"
        else:
            assert name in MUTATING_TOOLS
            assert spec.read_only is False, f"{name} must be read_only=False"


def _stdio_requests(root: Path, *requests: dict[str, Any]) -> list[dict[str, Any]]:
    """Launch the opt-in CLI with a clean registry and exchange newline-delimited JSON-RPC."""
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.mcp_server.octopus_brain_tools",
         "--repo-root", str(root)],
        cwd=Path(__file__).resolve().parents[1],
        input="".join(json.dumps(request) + "\n" for request in requests),
        encoding="utf-8",
        capture_output=True,
        check=True,
        timeout=30,
    )
    responses = [json.loads(line) for line in proc.stdout.splitlines()]
    assert [msg["id"] for msg in responses] == [req["id"] for req in requests]
    return responses


def test_mcp_server_tools_list_includes_all_five(tmp_path: Path) -> None:
    init, resp = _stdio_requests(
        tmp_path,
        {"jsonrpc": "2.0", "id": 0, "method": "initialize"},
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert "tools" in init["result"]["capabilities"]
    assert resp is not None
    assert resp["jsonrpc"] == "2.0"
    assert resp["id"] == 1
    tools = resp["result"]["tools"]
    by_name = {t["name"]: t for t in tools}
    approval = by_name["octopus_approve_tier_b"]["inputSchema"]
    assert set(approval["required"]) == {"candidate_id", "approved_by", "approval_token"}
    for name in EXPECTED_TOOL_NAMES:
        assert name in by_name
        assert isinstance(by_name[name]["description"], str) and by_name[name]["description"]
        assert isinstance(by_name[name]["inputSchema"], dict)
        assert by_name[name]["inputSchema"].get("type") == "object"


@pytest.mark.parametrize(
    "bad_path",
    [
        "../outside",
        "../../etc/passwd",
        ".env",
        ".ssh/id_rsa",
        "secrets.json",
        "cert.pem",
    ],
)
def test_path_traversal_and_privacy_rail_rejected(
    tmp_path: Path,
    registered_octopus_tools: tuple[str, ...],
    bad_path: str,
) -> None:
    from fractalpus.mcp_server.octopus_brain_tools import call_octopus_brain_tool

    server = MCPServer(repo_root=tmp_path)
    tool_calls = [
        ("octopus_brain_cycle", {"repo_path": bad_path}),
        ("octopus_brain_profile", {"repo_path": bad_path}),
        ("octopus_brain_rollback", {"candidate_id": "cand-1", "repo_path": bad_path}),
        ("octopus_autophagy_report", {"repo_path": bad_path}),
        (
            "octopus_approve_tier_b",
            {"candidate_id": "cand-1", "approved_by": "founder", "repo_path": bad_path},
        ),
    ]
    for tool_name, args in tool_calls:
        with pytest.raises(MCPToolError):
            call_octopus_brain_tool(tool_name, args, repo_root=tmp_path)

        resp = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": args},
            }
        )
        is_error, payload = _parse_tool_call_response(resp)
        assert is_error is True
        assert "error" in payload


@pytest.mark.parametrize("bad_id", [None, "", "   ", 123, []])
def test_rollback_invalid_candidate_id_fails_closed(
    tmp_path: Path,
    registered_octopus_tools: tuple[str, ...],
    bad_id: Any,
) -> None:
    from fractalpus.mcp_server.octopus_brain_tools import call_octopus_brain_tool

    args = {} if bad_id is None else {"candidate_id": bad_id}
    with pytest.raises(MCPToolError):
        call_octopus_brain_tool("octopus_brain_rollback", args, repo_root=tmp_path)

    server = MCPServer(repo_root=tmp_path)
    resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "octopus_brain_rollback", "arguments": args},
        }
    )
    is_error, _ = _parse_tool_call_response(resp)
    assert is_error is True


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"candidate_id": ""},
        {"candidate_id": "   "},
        {"candidate_id": "cand-1"},
        {"candidate_id": "cand-1", "approved_by": ""},
        {"candidate_id": "cand-1", "approved_by": "   "},
        {"approved_by": "founder"},
        {"candidate_id": "", "approved_by": "founder"},
        {"candidate_id": "cand-1", "approved_by": 42},
        {"candidate_id": "cand-1", "approved_by": "founder"},
        {"candidate_id": "cand-1", "approved_by": "founder", "approval_token": " "},
        {"candidate_id": "cand-1", "approval_token": "forged"},
    ],
)
def test_approve_tier_b_missing_or_blank_fields_fail_closed(
    tmp_path: Path,
    registered_octopus_tools: tuple[str, ...],
    args: dict[str, Any],
) -> None:
    from fractalpus.mcp_server.octopus_brain_tools import call_octopus_brain_tool

    with pytest.raises(MCPToolError):
        call_octopus_brain_tool("octopus_approve_tier_b", args, repo_root=tmp_path)

    server = MCPServer(repo_root=tmp_path)
    resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "octopus_approve_tier_b", "arguments": args},
        }
    )
    is_error, _ = _parse_tool_call_response(resp)
    assert is_error is True


@pytest.mark.parametrize("bad_waves", [0, -1, True, False, "1", 1.5])
def test_autophagy_report_invalid_min_observation_waves_fails_closed(
    tmp_path: Path,
    registered_octopus_tools: tuple[str, ...],
    bad_waves: Any,
) -> None:
    from fractalpus.mcp_server.octopus_brain_tools import call_octopus_brain_tool

    with pytest.raises(MCPToolError):
        call_octopus_brain_tool(
            "octopus_autophagy_report",
            {"min_observation_waves": bad_waves},
            repo_root=tmp_path,
        )

    server = MCPServer(repo_root=tmp_path)
    resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "octopus_autophagy_report",
                "arguments": {"min_observation_waves": bad_waves},
            },
        }
    )
    is_error, _ = _parse_tool_call_response(resp)
    assert is_error is True


@pytest.mark.parametrize(
    "args",
    [
        {"min_observation_waves": 0},
        {"min_observation_waves": -1},
        {"min_observation_waves": True},
        {"min_observation_waves": "1"},
        {"trajectories": "not-a-list"},
        {"outcomes": {"not": "a-list"}},
        {"extra_candidates": 99},
    ],
)
def test_brain_cycle_invalid_args_fail_closed(
    tmp_path: Path,
    registered_octopus_tools: tuple[str, ...],
    args: dict[str, Any],
) -> None:
    from fractalpus.mcp_server.octopus_brain_tools import call_octopus_brain_tool

    with pytest.raises(MCPToolError):
        call_octopus_brain_tool("octopus_brain_cycle", args, repo_root=tmp_path)

    server = MCPServer(repo_root=tmp_path)
    resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {"name": "octopus_brain_cycle", "arguments": args},
        }
    )
    is_error, _ = _parse_tool_call_response(resp)
    assert is_error is True


def test_mcp_server_dispatch_wiring(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    registered_octopus_tools: tuple[str, ...],
) -> None:
    """Verify kwargs and JSON-safe envelopes. Approval uses the real gate below."""
    calls: dict[str, list[tuple[tuple[Any, ...], dict[str, Any]]]] = {
        "run_self_tooling_cycle": [],
        "profile_repo_cognitive_state": [],
        "summarize_organ_ledger": [],
        "rollback_promotion": [],
        "score_organ_roi_from_ledger": [],
    }

    @dataclass
    class _FakeProfile:
        blindspots: list[str]
        failure_hotspots: list[str]
        stack_idioms: list[str]
        repo_path: Path

    fake_pkg = types.ModuleType("fractalpus.octopus_brain")
    fake_cycle = types.ModuleType("fractalpus.octopus_brain.cycle")
    fake_ledger = types.ModuleType("fractalpus.octopus_brain.ledger")
    fake_promote_gate = types.ModuleType("fractalpus.octopus_brain.promote_gate")
    fake_profiler = types.ModuleType("fractalpus.cognitive_profiler")
    fake_autophagy = types.ModuleType("fractalpus.autophagy")

    def _fake_run_cycle(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls["run_self_tooling_cycle"].append((args, kwargs))
        return {"ok": True, "promoted_path": tmp_path / ".ops" / "octopus_tools" / "active"}

    def _fake_profile(*args: Any, **kwargs: Any) -> _FakeProfile:
        calls["profile_repo_cognitive_state"].append((args, kwargs))
        return _FakeProfile(
            blindspots=["missing-type-hints"],
            failure_hotspots=["tests/test_flaky.py"],
            stack_idioms=["pytest"],
            repo_path=tmp_path,
        )

    def _fake_summarize(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls["summarize_organ_ledger"].append((args, kwargs))
        return {"organs": {name: {"invoked": 1, "effective": 1} for name in ALL_SIX_ORGANS}}

    def _fake_rollback(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls["rollback_promotion"].append((args, kwargs))
        return {"rolled_back": True, "candidate_id": args[0]}

    def _fake_autophagy(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls["score_organ_roi_from_ledger"].append((args, kwargs))
        return {"eligible_for_pruning": False, "compost_recommendations": []}

    fake_cycle.run_self_tooling_cycle = _fake_run_cycle  # type: ignore[attr-defined]
    fake_profiler.profile_repo_cognitive_state = _fake_profile  # type: ignore[attr-defined]
    fake_ledger.summarize_organ_ledger = _fake_summarize  # type: ignore[attr-defined]
    fake_promote_gate.rollback_promotion = _fake_rollback  # type: ignore[attr-defined]
    fake_autophagy.score_organ_roi_from_ledger = _fake_autophagy  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "fractalpus.octopus_brain", fake_pkg)
    monkeypatch.setitem(sys.modules, "fractalpus.octopus_brain.cycle", fake_cycle)
    monkeypatch.setitem(sys.modules, "fractalpus.octopus_brain.ledger", fake_ledger)
    monkeypatch.setitem(sys.modules, "fractalpus.octopus_brain.promote_gate", fake_promote_gate)
    monkeypatch.setitem(sys.modules, "fractalpus.cognitive_profiler", fake_profiler)
    monkeypatch.setitem(sys.modules, "fractalpus.autophagy", fake_autophagy)

    server = MCPServer(repo_root=tmp_path)
    resolved_root = tmp_path.resolve()

    # 1. octopus_brain_cycle
    trajectories = [{"steps": ["pytest -q", "ruff check"]}]
    outcomes = [{"command": "pytest -q", "ok": True}]
    extra_candidates = [{"id": "tier-b-1", "touches_network": True}]
    is_err, payload = _parse_tool_call_response(
        server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {
                    "name": "octopus_brain_cycle",
                    "arguments": {
                        "trajectories": trajectories,
                        "outcomes": outcomes,
                        "extra_candidates": extra_candidates,
                        "min_observation_waves": 2,
                        "execution_id": "exec-cycle-1",
                    },
                },
            }
        )
    )
    assert is_err is False
    assert payload["ok"] is True
    assert isinstance(payload["promoted_path"], str)
    c_args, c_kwargs = calls["run_self_tooling_cycle"][0]
    assert c_args == (resolved_root,)
    assert c_kwargs == {
        "trajectories": trajectories,
        "outcomes": outcomes,
        "extra_candidates": extra_candidates,
        "min_observation_waves": 2,
        "execution_id": "exec-cycle-1",
    }

    # 2. octopus_brain_profile
    is_err, payload = _parse_tool_call_response(
        server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {
                    "name": "octopus_brain_profile",
                    "arguments": {"execution_id": "exec-prof-1", "emit_ledger": False},
                },
            }
        )
    )
    assert is_err is False
    assert payload["blindspots"] == ["missing-type-hints"]
    assert payload["failure_hotspots"] == ["tests/test_flaky.py"]
    assert payload["stack_idioms"] == ["pytest"]
    assert "ledger_summary" in payload
    p_args, p_kwargs = calls["profile_repo_cognitive_state"][0]
    assert p_args == (resolved_root,)
    assert p_kwargs == {"execution_id": "exec-prof-1", "emit_ledger": False}
    s_args, s_kwargs = calls["summarize_organ_ledger"][0]
    assert s_args == (resolved_root,)
    assert s_kwargs == {}

    # 3. octopus_brain_rollback
    is_err, payload = _parse_tool_call_response(
        server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 12,
                "method": "tools/call",
                "params": {
                    "name": "octopus_brain_rollback",
                    "arguments": {"candidate_id": "cand-alpha"},
                },
            }
        )
    )
    assert is_err is False
    assert payload["rolled_back"] is True
    r_args, r_kwargs = calls["rollback_promotion"][0]
    assert r_args == ("cand-alpha", resolved_root)
    assert r_kwargs == {}

    # 4. octopus_autophagy_report
    is_err, payload = _parse_tool_call_response(
        server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 13,
                "method": "tools/call",
                "params": {
                    "name": "octopus_autophagy_report",
                    "arguments": {
                        "min_observation_waves": 3,
                        "execution_id": "exec-auto-1",
                        "emit_ledger": True,
                    },
                },
            }
        )
    )
    assert is_err is False
    assert payload["eligible_for_pruning"] is False
    assert payload["compost_recommendations"] == []
    a_args, a_kwargs = calls["score_organ_roi_from_ledger"][0]
    assert a_args == (resolved_root,)
    assert a_kwargs == {
        "min_observation_waves": 3,
        "execution_id": "exec-auto-1",
        "emit_ledger": True,
    }


# ---------------------------------------------------------------------------
# Part B — Full Live End-to-End Rev 49 Behavioral Test (zero mocks)
# ---------------------------------------------------------------------------


def _tool_request(request_id: int, name: str, **arguments: Any) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }


def test_mcp_cannot_self_approve_pending_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.octopus_brain.promote_gate import shadow_verify_and_promote

    key = secrets.token_bytes(32)
    monkeypatch.setenv("FRACTALPUS_OCTOPUS_APPROVAL_KEY_HEX", key.hex())
    candidate = {"candidate_id": "probe", "command": [sys.executable, "--version"]}
    receipt = shadow_verify_and_promote(candidate, tmp_path)
    assert receipt["status"] == "pending_approval"
    tools = tmp_path / ".ops" / "octopus_tools"
    pending = tools / "pending_approval" / "probe.json"
    before = pending.read_bytes()
    responses = _stdio_requests(
        tmp_path,
        _tool_request(1, "octopus_approve_tier_b", candidate_id="probe", approved_by="human"),
        _tool_request(
            2, "octopus_approve_tier_b", candidate_id="probe",
            approved_by="founder", approval_token="0" * 64,
        ),
    )
    for resp in responses:
        is_error, payload = _parse_tool_call_response(resp)
        assert is_error
        assert "operator confirmation required" in payload["error"].lower()
    assert pending.read_bytes() == before
    assert not (tools / "active" / "probe.json").exists()
    assert not (tools / "rollback" / "probe.json").exists()

    # Sign the exact queue entry independently of the server's verifier.
    record = json.loads(before)
    assert record["candidate"] == candidate
    message = [
        "octopus-tier-b-v1", "approve", str(tmp_path.resolve()), "probe",
        record["candidate_sha256"], record["approval_nonce"], "operator", "version check",
    ]
    token = hmac.digest(key, json.dumps(message, separators=(",", ":")).encode(), "sha256").hex()
    (resp,) = _stdio_requests(
        tmp_path,
        _tool_request(
            3, "octopus_approve_tier_b", candidate_id="probe",
            approved_by="operator", reason="version check", approval_token=token,
        ),
    )
    is_error, payload = _parse_tool_call_response(resp)
    assert not is_error, payload
    assert payload["status"] == "promoted"
    assert payload["approved_by"] == "operator"
    assert not pending.exists()
    active = (tools / "active" / "probe.json").read_text(encoding="utf-8")
    assert json.loads(active)["candidate"] == candidate
    assert token not in active


def test_mcp_promotes_executes_and_rolls_back_pure_transform(tmp_path: Path) -> None:
    from fractalpus.octopus_brain.promote_gate import execute_promoted_tool

    candidate = {"candidate_id": "shout", "transform": "upper", "side_effects": "pure"}
    (resp,) = _stdio_requests(
        tmp_path,
        _tool_request(1, "octopus_brain_cycle", extra_candidates=[candidate]),
    )
    is_error, cycle = _parse_tool_call_response(resp)
    assert not is_error, cycle
    assert [item["candidate_id"] for item in cycle["promoted"]] == ["shout"]
    result = execute_promoted_tool("shout", tmp_path, inputs={"text": "evidence"})
    assert result["status"] == "ok"
    assert result["output"] == "EVIDENCE"

    (resp,) = _stdio_requests(
        tmp_path, _tool_request(2, "octopus_brain_rollback", candidate_id="shout")
    )
    is_error, rollback = _parse_tool_call_response(resp)
    assert not is_error, rollback
    assert rollback["status"] == "rolled_back"
    assert not (tmp_path / ".ops" / "octopus_tools" / "active" / "shout.json").exists()


def test_rev49_live_end_to_end_self_tooling_evolution_brain(tmp_path: Path) -> None:
    """Exercise the six real organs with no extra candidates, seeded winners or mocks."""
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "r49-e2e-fixture"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    steps = ["echo alpha", "echo beta", "echo done"]
    execution_id = "r49-live-e2e-1"
    responses = _stdio_requests(
        tmp_path,
        _tool_request(
            1, "octopus_brain_cycle",
            trajectories=[{"trace_id": i, "steps": steps} for i in ("t1", "t2", "t3")],
            outcomes=[{"candidate_id": "trial", "fitness": 0.95, "e_value": 50, "ok": True}],
            execution_id=execution_id,
        ),
        _tool_request(2, "octopus_brain_profile", emit_ledger=False),
        _tool_request(3, "octopus_autophagy_report", min_observation_waves=2, emit_ledger=False),
        _tool_request(4, "octopus_autophagy_report", min_observation_waves=1, emit_ledger=False),
    )
    payloads = []
    for response in responses:
        is_error, result = _parse_tool_call_response(response)
        assert not is_error, result
        payloads.append(result)
    cycle, profile, report_two, report_one = payloads
    organs = cycle["organs"]
    assert set(organs) == set(ALL_SIX_ORGANS)
    assert "python:pyproject" in profile["stack_idioms"]
    assert profile["ledger_summary"] == cycle["ledger_summary"]

    # Both the supplied trajectories and the inferred profile must reach synthesis.
    compressor = organs["library_compressor"]
    assert compressor["trajectories_analyzed"] == 3
    (primitive,) = [p for p in compressor["primitives"] if p["steps"] == steps]
    assert primitive["occurrences"] == 3
    candidates = organs["invention_synthesizer"]["candidates"]
    by_source = {row["source_primitive_id"]: row for row in candidates}
    assert any(key.startswith("profile_stack_python") for key in by_source)
    synthesized = by_source[primitive["primitive_id"]]
    assert synthesized["command_template"] == primitive["pattern"]
    assert cycle["promoted"] == []
    assert cycle["rejected"] == []
    assert {row["candidate_id"] for row in cycle["pending_approval"]} == {
        row["candidate_id"] for row in candidates
    }
    ops = tmp_path / ".ops"
    pending = ops / "octopus_tools" / "pending_approval" / f"{synthesized['candidate_id']}.json"
    assert json.loads(pending.read_text(encoding="utf-8"))["candidate"] == synthesized

    # One outcome must reach both organs and be evaluated exactly once.
    assert organs["map_elites"]["inserted"] == 1
    assert organs["map_elites"]["top_elites"][0]["candidate_id"] == "trial"
    evolution = organs["evolution"]
    assert evolution["evaluated"] == 1
    (strategy,) = evolution["promoted_strategies"]
    assert strategy["candidate_id"] == "trial"
    assert strategy["e_value"] == 50

    ledger = (ops / "capability_ledger.jsonl").read_text(encoding="utf-8")
    events = [json.loads(line) for line in ledger.splitlines()]
    assert {event["execution_id"] for event in events} == {execution_id}
    assert len(events) == 2 * len(ALL_SIX_ORGANS)
    for organ in ALL_SIX_ORGANS:
        rows = [event for event in events if event["capability_id"] == organ]
        assert [event["state"] for event in rows] == ["invoked", "effective"], organ
        assert rows[1]["parent_event_id"] == rows[0]["event_id"]
    assert report_two["observation_waves_seen"] == 1
    assert report_two["eligible_for_pruning"] is False
    assert report_two["compost_recommendations"] == []
    assert report_one["eligible_for_pruning"] is True
