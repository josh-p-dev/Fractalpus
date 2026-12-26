"""Rev 49 Octopus-2 MCP Tool Registry & End-to-End Integration Tests.

Part A: Always-run MCP tool registration, schema, metadata, fail-closed
security/validation, Hard Privacy Rail, and dispatch-wiring tests.
Part B: Live end-to-end Rev 49 behavioral test across all 6 organs
(gated with ``pytest.importorskip("fractalpus.octopus_brain.cycle")``).
"""

from __future__ import annotations

import importlib
import json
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


def test_mcp_server_tools_list_includes_all_five(
    tmp_path: Path,
    registered_octopus_tools: tuple[str, ...],
) -> None:
    server = MCPServer(repo_root=tmp_path)
    resp = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert resp is not None
    assert resp["jsonrpc"] == "2.0"
    assert resp["id"] == 1
    tools = resp["result"]["tools"]
    by_name = {t["name"]: t for t in tools}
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


def test_mcp_server_dispatch_wiring_to_all_backend_functions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    registered_octopus_tools: tuple[str, ...],
) -> None:
    """Verify exact kwargs and JSON-safe envelopes across all 5 MCP tools."""
    calls: dict[str, list[tuple[tuple[Any, ...], dict[str, Any]]]] = {
        "run_self_tooling_cycle": [],
        "profile_repo_cognitive_state": [],
        "summarize_organ_ledger": [],
        "rollback_promotion": [],
        "score_organ_roi_from_ledger": [],
        "approve_tier_b_candidate": [],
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

    def _fake_approve(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls["approve_tier_b_candidate"].append((args, kwargs))
        return {"approved": True, "candidate_id": args[0], "approved_by": kwargs["approved_by"]}

    fake_cycle.run_self_tooling_cycle = _fake_run_cycle  # type: ignore[attr-defined]
    fake_profiler.profile_repo_cognitive_state = _fake_profile  # type: ignore[attr-defined]
    fake_ledger.summarize_organ_ledger = _fake_summarize  # type: ignore[attr-defined]
    fake_promote_gate.rollback_promotion = _fake_rollback  # type: ignore[attr-defined]
    fake_autophagy.score_organ_roi_from_ledger = _fake_autophagy  # type: ignore[attr-defined]
    fake_promote_gate.approve_tier_b_candidate = _fake_approve  # type: ignore[attr-defined]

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

    # 5. octopus_approve_tier_b
    is_err, payload = _parse_tool_call_response(
        server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 14,
                "method": "tools/call",
                "params": {
                    "name": "octopus_approve_tier_b",
                    "arguments": {
                        "candidate_id": "tier-b-1",
                        "approved_by": "founder",
                        "reason": "Reviewed network call scope",
                    },
                },
            }
        )
    )
    assert is_err is False
    assert payload["approved"] is True
    assert payload["approved_by"] == "founder"
    b_args, b_kwargs = calls["approve_tier_b_candidate"][0]
    assert b_args == ("tier-b-1", resolved_root)
    assert b_kwargs == {
        "approved_by": "founder",
        "reason": "Reviewed network call scope",
    }


# ---------------------------------------------------------------------------
# Part B — Full Live End-to-End Rev 49 Behavioral Test (zero mocks)
# ---------------------------------------------------------------------------


def _read_ledger_counts(ledger_path: Path) -> dict[str, dict[str, int]]:
    counts: dict[str, dict[str, int]] = {}
    for line in ledger_path.read_text(encoding="utf-8").splitlines():
        raw = line.strip()
        if not raw:
            continue
        event = json.loads(raw)
        organ = (
            event.get("capability_id")
            or event.get("organ")
            or event.get("capability")
            or event.get("name")
        )
        if not isinstance(organ, str):
            continue
        bucket = counts.setdefault(organ, {"invoked": 0, "effective": 0})
        state = str(event.get("state", "")).strip().lower()
        if state == "invoked":
            bucket["invoked"] += 1
            continue
        if state == "effective":
            bucket["effective"] += 1
            continue
        status = str(event.get("status", "")).lower()
        invoked_flag = event.get("invoked")
        effective_flag = event.get("effective")
        if invoked_flag is None:
            bucket["invoked"] += 1
        elif invoked_flag:
            bucket["invoked"] += 1
        if effective_flag is True or (
            effective_flag is None and status in {"effective", "ok", "pass", "passed", "success"}
        ):
            bucket["effective"] += 1
    return counts


def _extract_candidate_id(entry: Any) -> str | None:
    if isinstance(entry, str) and entry.strip():
        return entry.strip()
    if isinstance(entry, dict):
        for key in ("candidate_id", "id", "tool_id", "name"):
            val = entry.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def test_rev49_live_end_to_end_self_tooling_evolution_brain(
    tmp_path: Path,
    registered_octopus_tools: tuple[str, ...],
) -> None:
    """Zero-mock end-to-end Rev 49 test exercising all 6 organs through MCPServer."""
    pytest.importorskip("fractalpus.octopus_brain.cycle")
    from fractalpus.octopus_brain.promote_gate import execute_promoted_tool

    # Seed realistic minimal repo with traces, scars, and test directory.
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "r49-e2e-fixture"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir(parents=True, exist_ok=True)
    (tests_dir / "test_sample.py").write_text(
        "def test_ok():\n    assert 1 + 1 == 2\n",
        encoding="utf-8",
    )
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "traces.jsonl").write_text(
        json.dumps({"event": "cmd", "command": "python -m pytest -q", "ok": True}) + "\n",
        encoding="utf-8",
    )
    (ops_dir / "cognitive_traces.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "trace_id": "t1",
                        "file": "tests/test_sample.py",
                        "command": "python -m pytest -q",
                        "ok": True,
                        "blindspot": "missing-type-hints",
                    }
                ),
                json.dumps(
                    {
                        "trace_id": "t2",
                        "file": "tests/test_sample.py",
                        "command": "python -m pytest -q",
                        "ok": False,
                        "error": "intermittent timeout",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (ops_dir / "scars.jsonl").write_text(
        json.dumps({"file": "tests/test_sample.py", "reason": "intermittent timeout"}) + "\n",
        encoding="utf-8",
    )

    trajectories = [
        {"trace_id": "t1", "steps": ["echo alpha", "echo beta", "echo done"]},
        {"trace_id": "t2", "steps": ["echo alpha", "echo beta", "echo done"]},
        {"trace_id": "t3", "steps": ["echo alpha", "echo beta", "echo done"]},
    ]
    outcomes = [
        {"trace_id": "t1", "ok": True, "duration_ms": 120},
        {"trace_id": "t2", "ok": True, "duration_ms": 115},
        {"trace_id": "t3", "ok": True, "duration_ms": 110},
    ]
    tier_b_candidate = {
        "candidate_id": "tier-b-net-probe",
        "name": "tier_b_net_probe",
        "kind": "local_tool",
        "command_template": "curl -s https://example.com/health",
        "steps": [{"action": "http_get", "url": "https://example.com/health"}],
        "touches_network": True,
        "code": "def run(payload=None):\n    return {'ok': True, 'source': 'tier_b'}\n",
    }

    server = MCPServer(repo_root=tmp_path)

    # 1. Run live cycle through MCPServer
    is_err, cycle_payload = _parse_tool_call_response(
        server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 100,
                "method": "tools/call",
                "params": {
                    "name": "octopus_brain_cycle",
                    "arguments": {
                        "trajectories": trajectories,
                        "outcomes": outcomes,
                        "extra_candidates": [tier_b_candidate],
                        "min_observation_waves": 1,
                        "execution_id": "r49-live-e2e-1",
                    },
                },
            }
        )
    )
    assert is_err is False, f"octopus_brain_cycle failed: {cycle_payload}"

    # 2. Verify Tier-A auto-promoted tool exists, executes locally, and rolls back cleanly
    active_dir = ops_dir / "octopus_tools" / "active"
    assert active_dir.exists(), f"Expected active tools dir at {active_dir}"
    active_entries = list(active_dir.iterdir())
    assert active_entries, "Expected at least one promoted Tier-A tool artifact"

    promoted_list = cycle_payload.get("promoted") or cycle_payload.get("promoted_tools") or []
    promoted_id = _extract_candidate_id(promoted_list[0]) if promoted_list else active_entries[0].stem

    assert promoted_id is not None
    exec_result = execute_promoted_tool(promoted_id, tmp_path)
    assert exec_result is not None

    is_err, rollback_payload = _parse_tool_call_response(
        server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 101,
                "method": "tools/call",
                "params": {
                    "name": "octopus_brain_rollback",
                    "arguments": {"candidate_id": promoted_id},
                },
            }
        )
    )
    assert is_err is False, f"octopus_brain_rollback failed: {rollback_payload}"
    assert not list(active_dir.glob(f"*{promoted_id}*"))

    # 3. Verify Tier-B candidate failed closed into pending_approval/, then approves explicitly
    pending_dir = ops_dir / "octopus_tools" / "pending_approval"
    assert pending_dir.exists(), f"Expected pending approval dir at {pending_dir}"
    assert list(pending_dir.glob("*tier-b-net-probe*")), "Tier-B candidate must fail closed to pending_approval/"

    is_err, _ = _parse_tool_call_response(
        server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 102,
                "method": "tools/call",
                "params": {
                    "name": "octopus_approve_tier_b",
                    "arguments": {"candidate_id": "tier-b-net-probe"},
                },
            }
        )
    )
    assert is_err is True, "Tier-B approval without approved_by must fail closed"

    is_err, approve_payload = _parse_tool_call_response(
        server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 103,
                "method": "tools/call",
                "params": {
                    "name": "octopus_approve_tier_b",
                    "arguments": {
                        "candidate_id": "tier-b-net-probe",
                        "approved_by": "founder",
                        "reason": "Explicit E2E approval",
                    },
                },
            }
        )
    )
    assert is_err is False, f"octopus_approve_tier_b failed: {approve_payload}"

    # 4. Verify octopus_brain_profile returns cognitive profile + live ledger_summary
    is_err, profile_payload = _parse_tool_call_response(
        server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 104,
                "method": "tools/call",
                "params": {
                    "name": "octopus_brain_profile",
                    "arguments": {"execution_id": "r49-live-e2e-profile", "emit_ledger": True},
                },
            }
        )
    )
    assert is_err is False, f"octopus_brain_profile failed: {profile_payload}"
    for key in ("blindspots", "failure_hotspots", "stack_idioms", "ledger_summary"):
        assert key in profile_payload, f"Missing '{key}' in octopus_brain_profile response"

    # 5. Verify octopus_autophagy_report respects >= 1 observation wave guard
    is_err, report_high = _parse_tool_call_response(
        server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 105,
                "method": "tools/call",
                "params": {
                    "name": "octopus_autophagy_report",
                    "arguments": {
                        "min_observation_waves": 99,
                        "execution_id": "r49-live-e2e-autophagy-high",
                        "emit_ledger": True,
                    },
                },
            }
        )
    )
    assert is_err is False, f"octopus_autophagy_report (99) failed: {report_high}"
    assert report_high.get("eligible_for_pruning") is False
    assert report_high.get("compost_recommendations") == []

    is_err, report_one = _parse_tool_call_response(
        server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 106,
                "method": "tools/call",
                "params": {
                    "name": "octopus_autophagy_report",
                    "arguments": {
                        "min_observation_waves": 1,
                        "execution_id": "r49-live-e2e-autophagy-1",
                        "emit_ledger": True,
                    },
                },
            }
        )
    )
    assert is_err is False, f"octopus_autophagy_report (1) failed: {report_one}"

    # 6. Verify all 6 organs emitted invoked > 0 and effective > 0 to capability_ledger.jsonl
    ledger_path = ops_dir / "capability_ledger.jsonl"
    assert ledger_path.exists(), f"Expected capability ledger at {ledger_path}"
    counts = _read_ledger_counts(ledger_path)
    for organ in ALL_SIX_ORGANS:
        assert organ in counts, f"Missing ledger events for organ '{organ}': {counts}"
        assert counts[organ]["invoked"] > 0, f"Organ '{organ}' invoked count was 0"
        assert counts[organ]["effective"] > 0, f"Organ '{organ}' effective count was 0"
