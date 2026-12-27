"""Comprehensive real behavioral E2E test suite for Octopus Mesh (R49.4).

Exercises ``OctopusMeshRouter`` (``fractalpus.octopus_mesh``) AND all 6 Living
MCP tools (``fractalpus.mcp_server.octopus_mesh_tools``) both directly and via
``MCPServer(repo_root=tmp_path).handle_message(...)`` JSON-RPC ``tools/list``
and ``tools/call`` against real ``tmp_path`` fixtures.

Zero mocks, zero TDD theater: every assertion checks real outputs, real
``!FWP3`` frames, real git-initialized polyglot repos, real workflow files,
real fail-closed validation, and real ``.ops/capability_ledger.jsonl`` rows
across all 22 wired organs.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fractalpus.bridges.gh_actions_bridge import DEFAULT_WORKFLOW_REL_PATH
from fractalpus.live_probes import run_live_probes
from fractalpus.mcp_server.octopus_mesh_tools import (
    OCTOPUS_MESH_TOOL_SPECS,
    call_octopus_mesh_tool,
    get_octopus_mesh_tool,
    list_octopus_mesh_tools,
    register_octopus_mesh_tools,
)
from fractalpus.mcp_server.server import MCPServer
from fractalpus.mcp_server.tools import MCPToolError, _TOOL_REGISTRY, record_mcp_consumption_effect
from fractalpus.octopus_mesh import (
    OctopusMeshRouter,
    WIRED_ORGANS,
    mesh_status,
)
from fractalpus.octopus_mesh.neural_routing import (
    REV48_BANNED_TOKENS,
    REV48_L3_MODELS,
    REV48_L4_WORKER_MODELS,
)

REPO_ROOT = Path(__file__).resolve().parent.parent

ALL_SIX_MCP_TOOLS: tuple[str, ...] = (
    "octopus_arena_eval",
    "octopus_live_probes",
    "octopus_polyglot_onboard",
    "octopus_quorum_decide",
    "octopus_route_task",
    "octopus_wire_dispatch",
)

EXPECTED_22_WIRED_ORGANS: tuple[str, ...] = (
    "octopus_mesh.router",
    "jev_features",
    "jev_triage_reflex",
    "modality_router",
    "topology_router",
    "topology_ledger",
    "outcome_labels",
    "quorum_policy",
    "wire_protocol",
    "wire_fleet_bridge",
    "bridges.gh_actions_bridge",
    "arena",
    "arena_v2",
    "frontier_arena_v2",
    "research_swarm",
    "polyglot_onboard",
    "downstream_transfer_gate",
    "release_train",
    "train_autopilot",
    "train_state",
    "live_probes",
    "self_host_dogfood",
)


@pytest.fixture()
def registered_mcp_server(tmp_path: Path):
    """Restore only mesh tools so lazily bootstrapped defaults survive teardown."""
    snapshot = dict(_TOOL_REGISTRY)
    registered = register_octopus_mesh_tools()
    try:
        assert tuple(registered) == ALL_SIX_MCP_TOOLS
        yield MCPServer(repo_root=tmp_path)
    finally:
        for name in registered:
            if name in snapshot:
                _TOOL_REGISTRY[name] = snapshot[name]
            else:
                _TOOL_REGISTRY.pop(name, None)


def _rpc_call_tool(
    server: MCPServer,
    tool_name: str,
    arguments: dict[str, Any],
    *,
    req_id: int = 1,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Send a JSON-RPC ``tools/call`` message and return ``(result_envelope, decoded_payload)``."""
    resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        }
    )
    assert resp is not None
    assert "result" in resp, f"Expected JSON-RPC result, got: {resp}"
    envelope = resp["result"]
    assert isinstance(envelope, dict)
    content = envelope.get("content")
    assert isinstance(content, list) and len(content) == 1
    assert content[0].get("type") == "text"
    decoded = json.loads(content[0]["text"])
    assert isinstance(decoded, dict)
    return envelope, decoded


def _parse_ledger_stage_counts(repo_root: Path) -> dict[str, dict[str, int]]:
    """Parse ``<repo_root>/.ops/capability_ledger.jsonl`` directly into stage counts."""
    ledger_path = repo_root / ".ops" / "capability_ledger.jsonl"
    assert ledger_path.is_file(), f"Missing capability ledger: {ledger_path}"
    counts: dict[str, dict[str, int]] = {}
    for line in ledger_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        event = json.loads(stripped)
        cap_id = event.get("capability_id")
        stage = event.get("stage")
        if not cap_id or not stage:
            continue
        bucket = counts.setdefault(str(cap_id), {})
        bucket[str(stage)] = bucket.get(str(stage), 0) + 1
    return counts


def _init_polyglot_git_repo(repo_dir: Path) -> Path:
    """Create a real git-initialized Python + TypeScript repo inside ``repo_dir``."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "pyproject.toml").write_text(
        '[project]\nname = "mesh-e2e-polyglot"\nversion = "0.1.0"\n'
        'requires-python = ">=3.10"\n',
        encoding="utf-8",
    )
    (repo_dir / "src").mkdir(exist_ok=True)
    (repo_dir / "src" / "calc.py").write_text(
        "def mul(a: int, b: int) -> int:\n    return a * b\n",
        encoding="utf-8",
    )
    (repo_dir / "package.json").write_text(
        json.dumps(
            {
                "name": "mesh-e2e-web",
                "version": "0.1.0",
                "scripts": {"test": "node -e \"console.log('ok')\""},
                "devDependencies": {"typescript": "^5.0.0"},
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (repo_dir / "tsconfig.json").write_text(
        json.dumps({"compilerOptions": {"target": "ES2022", "strict": True}}, indent=2) + "\n",
        encoding="utf-8",
    )
    (repo_dir / "web").mkdir(exist_ok=True)
    (repo_dir / "web" / "hello.ts").write_text(
        "export const hi = (name: string): string => `hi ${name}`;\n",
        encoding="utf-8",
    )

    subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "config", "user.email", "e2e@example.com"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "E2E Runner"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "commit", "-m", "initial polyglot fixture"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
        text=True,
    )
    return repo_dir


def _build_arena_eval_spec(state_dir: Path) -> dict[str, Any]:
    return {
        "state_dir": str(state_dir),
        "mutant_candidate": {
            "mutant_id": "increment",
            "proposal_id": "review-increment",
            "target_path": "src/calc.py",
            "before_source": "def inc(x): return x\n",
            "after_source": "def inc(x): return x + 1\n",
            "release_tag": "0.1.0",
        },
        "sample_prompt": {"task": "parity_check", "witness_solution": "hidden_witness"},
        "specialist_tokens": 1100,
        "generalist_tokens": 1150,
        "wins": 8,
        "total_trials": 10,
        "pareto_candidates": [
            {
                "candidate_id": "base_0",
                "holdout_pass_rate": 0.72,
                "median_latency_ms": 140.0,
                "est_cost_usd": 0.022,
                "anti_fossilization_score": 0.65,
            },
            {
                "candidate_id": "cand_1",
                "parent_id": "base_0",
                "holdout_pass_rate": 0.90,
                "median_latency_ms": 95.0,
                "est_cost_usd": 0.012,
                "anti_fossilization_score": 0.85,
            },
        ],
        "paired_metrics": [
            (
                {
                    "quality": 0.72,
                    "latency": 140.0,
                    "cost_per_task": 0.022,
                    "anti_fossilization": 0.65,
                    "visual_grounding": 0.70,
                },
                {
                    "quality": 0.90,
                    "latency": 95.0,
                    "cost_per_task": 0.012,
                    "anti_fossilization": 0.85,
                    "visual_grounding": 0.88,
                },
            )
        ],
        "suite_id": "r49_4_mesh_e2e_suite",
        "domain": "math_eval",
        "frontier_tasks": [
            {"task_id": "t_add", "difficulty": 0.25, "prompt_or_ast": {"expr": "2+3"}, "witness_solution": 5},
        ],
        "frontier_outcomes": [
            {
                "arm_id": "baseline",
                "task_id": "t_add",
                "passed": True,
                "cost_usd": 0.01,
                "latency_ms": 120.0,
                "model_family": "gemini",
                "input_tokens": 100,
                "output_tokens": 40,
            },
            {
                "arm_id": "candidate",
                "task_id": "t_add",
                "passed": True,
                "cost_usd": 0.006,
                "latency_ms": 80.0,
                "model_family": "gemini",
                "input_tokens": 90,
                "output_tokens": 30,
            },
        ],
    }


def _populate_offline_board_cache(ops_dir: Path) -> None:
    ops_dir.mkdir(parents=True, exist_ok=True)
    cache_payload = {
        "generated_at": "2026-12-26T00:00:00Z",
        "milestones": [{"number": 49, "title": "Rev 49", "state": "open"}],
        "issues": [{"number": 2409, "title": "Octopus Mesh E2E", "state": "open"}],
    }
    (ops_dir / "board_audit_cache.json").write_text(
        json.dumps(cache_payload), encoding="utf-8"
    )


# ---------------------------------------------------------------------------
# 1. MCP registration, tools/list, and WIRED_ORGANS contract
# ---------------------------------------------------------------------------


def test_wiring_probe_distinguishes_imports_from_registration(tmp_path: Path) -> None:
    report = run_live_probes(repo_root=tmp_path, probe_ids=["octopus.mesh_wiring"])
    assert report["probes"][0]["status"] == "PRESENT_ONLY"
    assert report["probes"][0]["failure_code"] == "OCTOPUS_NOT_REGISTERED"
    assert not (tmp_path / ".ops").exists()


def test_registered_wire_probe_uses_isolated_ledger(registered_mcp_server: MCPServer) -> None:
    root = registered_mcp_server.repo_root
    report = run_live_probes(repo_root=root, probe_ids=["octopus.mesh_wiring"])
    assert report["probes"][0]["status"] == "LIVE_VERIFIED"
    assert not (root / ".ops" / "capability_ledger.jsonl").exists()


def test_mcp_tool_specs_and_jsonrpc_tools_list(registered_mcp_server: MCPServer) -> None:
    assert WIRED_ORGANS == EXPECTED_22_WIRED_ORGANS
    assert len(OCTOPUS_MESH_TOOL_SPECS) >= 6

    listed = list_octopus_mesh_tools()
    listed_names = [t["name"] for t in listed]
    assert listed_names == list(ALL_SIX_MCP_TOOLS)

    for name in ALL_SIX_MCP_TOOLS:
        assert get_octopus_mesh_tool(name) is not None
    assert get_octopus_mesh_tool("does_not_exist") is None

    resp = registered_mcp_server.handle_message(
        {"jsonrpc": "2.0", "id": 10, "method": "tools/list", "params": {}}
    )
    assert resp is not None
    tools = resp["result"]["tools"]
    tool_names = {t["name"] for t in tools}
    assert set(ALL_SIX_MCP_TOOLS).issubset(tool_names)


# ---------------------------------------------------------------------------
# 2. !FWP3 wire roundtrip via octopus_wire_dispatch & OctopusMeshRouter.wire_dispatch
# ---------------------------------------------------------------------------


def test_fwp3_wire_roundtrip_with_ci_bridge_via_mcp_and_router(
    registered_mcp_server: MCPServer,
    tmp_path: Path,
) -> None:
    event_spec = {
        "msg_type": "STATUS_UPDATE",
        "entity_id": "issue:2409",
        "state_delta": {"status": "verifying", "lane": "e2e", "count": 2},
        "expected_action": "notify_reviewer_and_sync_board",
        "event_eliminable": True,
        "bridge": "gh_actions",
        "ci_event": {"write": True},
    }

    envelope, mcp_payload = _rpc_call_tool(
        registered_mcp_server,
        "octopus_wire_dispatch",
        {"event_spec": event_spec},
        req_id=20,
    )
    assert envelope["isError"] is False
    assert mcp_payload["ok"] is True
    assert mcp_payload["roundtrip_verified"] is True
    assert mcp_payload["errors"] == []
    assert mcp_payload["wire_frame"].startswith("!FWP3|STATUS_UPDATE @issue:2409 \u03941")
    assert mcp_payload["gh_bridge_result"]["ok"] is True
    assert mcp_payload["gh_bridge_result"]["validation"]["valid"] is True

    wf_path = tmp_path / DEFAULT_WORKFLOW_REL_PATH
    assert wf_path.is_file()
    wf_text = wf_path.read_text(encoding="utf-8")
    assert "jobs:" in wf_text
    assert "fractalpus-guard:" in wf_text

    # Also exercise OctopusMeshRouter.wire_dispatch directly on the same fixture
    router = OctopusMeshRouter(repo_root=tmp_path)
    router_res = router.wire_dispatch(
        {
            "msg_type": "STATUS_UPDATE",
            "entity_id": "issue:2409",
            "state_delta": {"status": "ready", "step": 3},
        }
    )
    assert router_res["ok"] is True
    assert router_res["roundtrip_verified"] is True
    assert router_res["wire_frame"].startswith("!FWP3|STATUS_UPDATE @issue:2409 \u03941")
    decoded = router_res["decoded"]
    decoded_state = decoded.get("payload", decoded).get("state", {})
    assert decoded_state["status"] == "ready"
    assert decoded_state["step"] == 3


# ---------------------------------------------------------------------------
# 3. Byzantine quorum voting via octopus_quorum_decide
# ---------------------------------------------------------------------------


def test_quorum_rpc_denies_self_approval_and_does_not_echo_credentials(
    registered_mcp_server: MCPServer, tmp_path: Path,
) -> None:
    proposal = {
        "proposal_id": "publish", "proposer_id": "me", "tier": "B",
        "min_voters": 1, "require_diverse_models": False,
    }
    votes = [{"voter_id": "me", "model_family": "jev", "choice": "APPROVE"}]
    envelope, result = _rpc_call_tool(
        registered_mcp_server, "octopus_quorum_decide", {"proposal": proposal, "votes": votes},
    )
    assert envelope["isError"] is True
    assert result["ok"] is False
    assert result["approved"] is False
    assert result["quorum_result"]["outcome"] == "ESCALATE"
    assert mesh_status(tmp_path)["total_effective"] == 0

    secret_id = "publish-token=" + "x" * 32
    envelope, _ = _rpc_call_tool(
        registered_mcp_server, "octopus_quorum_decide",
        {"proposal": {**proposal, "proposal_id": secret_id}, "votes": votes},
    )
    assert envelope["isError"] is True
    assert secret_id not in json.dumps(envelope)
    ledger = tmp_path / ".ops" / "capability_ledger.jsonl"
    assert secret_id not in ledger.read_text(encoding="utf-8")


def test_byzantine_quorum_consensus_and_fail_closed_rejections(
    registered_mcp_server: MCPServer,
) -> None:
    proposal = {
        "proposal_id": "mesh-e2e-q1",
        "min_voters": 2,
        "require_diverse_models": True,
        "quorum_ratio": 0.5,
    }
    diverse_votes = [
        {"voter_id": "v1", "model_family": "gemini", "choice": "APPROVE", "rationale": "ok"},
        {"voter_id": "v2", "model_family": "jev", "choice": "APPROVE", "rationale": "verified"},
    ]

    env_ok, ok_payload = _rpc_call_tool(
        registered_mcp_server,
        "octopus_quorum_decide",
        {"proposal": proposal, "votes": diverse_votes},
        req_id=30,
    )
    assert env_ok["isError"] is False
    assert ok_payload["ok"] is True
    assert ok_payload["approved"] is True
    assert ok_payload["outcome_label"] == "SOUND"
    assert ok_payload["quorum_result"]["outcome"] == "CONSENSUS"
    assert ok_payload["quorum_result"]["winner"] == "APPROVE"
    assert ok_payload["quorum_result"]["rejected_votes"] == []

    # Duplicate voter_id must fail closed with UNSOUND
    dup_votes = [
        {"voter_id": "v1", "model_family": "gemini", "choice": "APPROVE"},
        {"voter_id": "v1", "model_family": "jev", "choice": "APPROVE"},
    ]
    env_dup, dup_payload = _rpc_call_tool(
        registered_mcp_server,
        "octopus_quorum_decide",
        {"proposal": {**proposal, "proposal_id": "mesh-e2e-q-dup"}, "votes": dup_votes},
        req_id=31,
    )
    assert env_dup["isError"] is True
    assert dup_payload["ok"] is False
    assert dup_payload["approved"] is False
    assert dup_payload["outcome_label"] == "UNSOUND"
    assert len(dup_payload["quorum_result"]["rejected_votes"]) == 1

    # Malformed non-object vote must fail closed at MCP boundary (isError=True)
    env_bad, bad_payload = _rpc_call_tool(
        registered_mcp_server,
        "octopus_quorum_decide",
        {
            "proposal": {**proposal, "proposal_id": "mesh-e2e-q-bad"},
            "votes": [{"voter_id": "v1", "model_family": "gemini", "choice": "APPROVE"}, "bad-vote"],
        },
        req_id=32,
    )
    assert env_bad["isError"] is True
    assert "error" in bad_payload

    # Direct router call with malformed vote must also fail closed with UNSOUND
    router = OctopusMeshRouter(repo_root=registered_mcp_server.repo_root)
    router_bad = router.quorum_decide(
        {**proposal, "proposal_id": "mesh-e2e-q-router-bad"},
        [{"voter_id": "v1", "model_family": "gemini", "choice": "APPROVE"}, "not-a-dict"],
    )
    assert router_bad["ok"] is False
    assert router_bad["approved"] is False
    assert router_bad["outcome_label"] == "UNSOUND"
    assert len(router_bad["quorum_result"]["rejected_votes"]) == 1


# ---------------------------------------------------------------------------
# 4. Rev-48 neural routing + Hosted-Jev honesty + propagate_wire=True
# ---------------------------------------------------------------------------


def test_octopus_route_task_rev48_jev_honesty_and_wire_propagation(
    registered_mcp_server: MCPServer,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)

    # Create a real file inside tmp_path so path validation passes cleanly
    target_file = tmp_path / "fractalpus" / "sample_mod.py"
    target_file.parent.mkdir(parents=True, exist_ok=True)
    target_file.write_text("VALUE = 1\n", encoding="utf-8")

    env, payload = _rpc_call_tool(
        registered_mcp_server,
        "octopus_route_task",
        {
            "task_spec": {
                "task_id": "r49-4-e2e-route",
                "title": "Route cross-module feature with wire propagation",
                "description": "High-risk change touching routing, wire, and ledger.",
                "files": ["fractalpus/sample_mod.py"],
                "risk": "high",
                "offline": True,
                "l3_model": "claude-opus-4",
                "worker_model": "gemini-flash-lite",
                "propagate_wire": True,
            }
        },
        req_id=40,
    )
    assert env["isError"] is False
    assert payload["ok"] is True

    # Hosted-Jev honesty in offline mode
    jev_receipt = payload["jev_receipt"]
    assert jev_receipt["jev_mode"] == "deterministic_local_fallback"
    assert jev_receipt["live_verified"] is False
    assert jev_receipt["cost_provenance"] == "deterministic_rule"

    # Rev-48 gearing & zero banned models
    gearing = payload["gearing"]
    assert gearing["l3"] in REV48_L3_MODELS
    assert gearing["l4"] in REV48_L4_WORKER_MODELS
    assert gearing["worker"] in REV48_L4_WORKER_MODELS
    for tier_key in ("l0", "l1", "l2", "l3", "l4", "worker"):
        model_val = str(gearing[tier_key]).lower()
        assert model_val
        for banned in REV48_BANNED_TOKENS:
            assert banned not in model_val

    # propagate_wire=True must attach a verified !FWP3 wire_propagation block
    wire_prop = payload["wire_propagation"]
    assert isinstance(wire_prop, dict)
    assert wire_prop["ok"] is True
    assert wire_prop["roundtrip_verified"] is True
    assert wire_prop["wire_frame"].startswith("!FWP3|")

    # Router receipt & ledger summary attached
    assert payload["router_receipt"]["capability_id"] == "octopus_mesh.router"
    assert isinstance(payload["ledger_summary"], dict)


# ---------------------------------------------------------------------------
# 5. Arena / arena_v2 / frontier_arena_v2 / research_swarm via octopus_arena_eval
# ---------------------------------------------------------------------------


def test_octopus_arena_eval_via_mcp(
    registered_mcp_server: MCPServer,
    tmp_path: Path,
) -> None:
    eval_spec = _build_arena_eval_spec(tmp_path / "arena_state")
    env, payload = _rpc_call_tool(
        registered_mcp_server,
        "octopus_arena_eval",
        {"eval_spec": eval_spec},
        req_id=50,
    )
    assert env["isError"] is True
    assert payload["ok"] is False
    assert payload["outcome_label"] == "UNSOUND"
    assert payload["arena_v2_result"]["evalue_gate_v2"]["decision"] == "CONTINUE"
    assert payload["arena_v2_result"]["eval_firewall"]["verdict"] == "REJECT"
    assert set(payload["organs_invoked"]) == {
        "arena",
        "arena_v2",
        "frontier_arena_v2",
        "research_swarm",
    }
    assert payload["arena_result"]["eval_core"]["witness_stripped"] is True
    assert payload["arena_v2_result"]["signed_leaderboard"]["chain_ok"] is True
    assert payload["frontier_result"]["ok"] is True
    assert payload["research_swarm_result"]["mode"] == "headroom_only"
    assert not (tmp_path / "arena_state" / "pareto_leaderboard.jsonl").exists()


# ---------------------------------------------------------------------------
# 6. Polyglot onboard, transfer gate, release intelligence, & live probes
# ---------------------------------------------------------------------------


def test_polyglot_onboard_transfer_gate_and_live_probes_via_mcp_and_router(
    registered_mcp_server: MCPServer,
    tmp_path: Path,
) -> None:
    polyglot_target = _init_polyglot_git_repo(tmp_path / "polyglot_repo")

    env_onboard, onboard_payload = _rpc_call_tool(
        registered_mcp_server,
        "octopus_polyglot_onboard",
        {"target_repo": "polyglot_repo", "options": {"apply": False}},
        req_id=60,
    )
    assert env_onboard["isError"] is False
    assert onboard_payload["ok"] is True
    assert onboard_payload["outcome_label"] == "SOUND"
    assert onboard_payload["onboard_result"]["mode"] == "preview"
    assert onboard_payload["onboard_result"]["stacks"]
    assert not (polyglot_target / ".ops" / "fractalpus.json").exists()

    router = OctopusMeshRouter(repo_root=tmp_path)
    gate_res = router.transfer_gate(REPO_ROOT)
    assert gate_res["ok"] is True
    assert gate_res["outcome_label"] == "SOUND"
    assert gate_res["organs_invoked"] == ["downstream_transfer_gate"]

    ops_dir = tmp_path / ".ops"
    _populate_offline_board_cache(ops_dir)
    rel_res = router.release_intelligence(
        {
            "version": "1.0.0",
            "ops_dir": str(ops_dir),
            "prs": [{"number": 2409, "title": "feat: octopus mesh", "files": ["a.py"]}],
            "exercise_lock": True,
            "live_gh": False,
        }
    )
    assert rel_res["ok"] is True
    assert rel_res["outcome_label"] == "SOUND"
    assert rel_res["train_state_result"]["lock_exercise"] == {
        "acquired": True,
        "released": True,
    }

    env_probes, probes_payload = _rpc_call_tool(
        registered_mcp_server,
        "octopus_live_probes",
        {
            "probe_spec": {
                "probe_ids": ["core.bus_contract", "core.config_loader", "core.capability_discovery", "core.bus_roundtrip"],
                "include_network": False,
                "skip_live": False,
                "lightweight": True,
                "ops_dir": str(tmp_path / "dogfood_ops"),
                "global_budget_ms": 60000,
            }
        },
        req_id=61,
    )
    assert env_probes["isError"] is False
    assert probes_payload["ok"] is True
    assert probes_payload["live_probes_result"]["ok"] is True
    assert probes_payload["self_host_dogfood_result"]["ok"] is True
    assert probes_payload["self_host_dogfood_result"]["mode"] == "lightweight"


# ---------------------------------------------------------------------------
# 7. Fail-closed path traversal & Hard-Privacy-Rail secret-file rejection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tool_name,bad_args",
    [
        # Path traversal
        ("octopus_route_task", {"out_path": "../../outside.json"}),
        ("octopus_route_task", {"files": ["../../outside.py"]}),
        ("octopus_route_task", {"task_spec": {"files": ["../../outside.py"]}}),
        ("octopus_wire_dispatch", {"ci_event": {"out_path": "../../escape.yml"}}),
        ("octopus_polyglot_onboard", {"target_repo": "../../outside"}),
        ("octopus_arena_eval", {"state_dir": "../../outside_state"}),
        ("octopus_live_probes", {"ops_dir": "../../outside_ops"}),
        # Hard Privacy Rail secret paths
        ("octopus_route_task", {"files": [".env"]}),
        ("octopus_route_task", {"task_spec": {"files": [".ssh/id_rsa"]}}),
        ("octopus_route_task", {"out_path": "secrets.json"}),
        ("octopus_wire_dispatch", {"out_path": ".env"}),
        ("octopus_wire_dispatch", {"ci_event": {"out_path": "secrets.json"}}),
        ("octopus_polyglot_onboard", {"target_repo": ".ssh/id_rsa"}),
        ("octopus_arena_eval", {"out_path": ".env"}),
        ("octopus_live_probes", {"ops_dir": "secrets.json"}),
    ],
)
def test_fail_closed_traversal_and_secret_rejection(
    registered_mcp_server: MCPServer,
    tmp_path: Path,
    tool_name: str,
    bad_args: dict[str, Any],
) -> None:
    with pytest.raises(MCPToolError):
        call_octopus_mesh_tool(tool_name, bad_args, repo_root=tmp_path)

    envelope, payload = _rpc_call_tool(
        registered_mcp_server,
        tool_name,
        bad_args,
        req_id=70,
    )
    assert envelope["isError"] is True
    assert "error" in payload


# ---------------------------------------------------------------------------
# 8. Full 22-organ ledger verification + mesh_status summary accuracy
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("choice", "expect_write"), [("APPROVE", True), ("REJECT", False)])
def test_all_22_wired_organs_ledger_and_mesh_status(
    registered_mcp_server: MCPServer,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    choice: str,
    expect_write: bool,
) -> None:
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)

    # 1) Route task with propagate_wire=True (router, neural organs, wire_protocol, wire_fleet_bridge)
    sample = tmp_path / "src" / "feature.py"
    sample.parent.mkdir(parents=True, exist_ok=True)
    sample.write_text("X = 42\n", encoding="utf-8")
    env_r, res_r = _rpc_call_tool(
        registered_mcp_server,
        "octopus_route_task",
        {
            "task_spec": {
                "task_id": "all-22-route",
                "title": "Full 22-organ mesh E2E",
                "files": ["src/feature.py"],
                "risk": "low",
                "offline": True,
                "propagate_wire": True,
            }
        },
        req_id=80,
    )
    assert env_r["isError"] is False and res_r["ok"] is True
    assert res_r["wire_propagation"]["roundtrip_verified"] is True
    topology = tmp_path / ".ops" / "topology_eval_ledger.jsonl"
    assert json.loads(topology.read_text(encoding="utf-8"))["execution_id"] == res_r["execution_id"]

    # 2) Wire dispatch with gh_actions bridge (bridges.gh_actions_bridge)
    env_w, res_w = _rpc_call_tool(
        registered_mcp_server,
        "octopus_wire_dispatch",
        {
            "event_spec": {
                "msg_type": "STATUS_UPDATE",
                "entity_id": "issue:2409",
                "state_delta": {"status": "merged"},
                "bridge": "gh_actions",
                "ci_event": {"write": True},
            }
        },
        req_id=81,
    )
    assert env_w["isError"] is False and res_w["ok"] is True
    assert (tmp_path / DEFAULT_WORKFLOW_REL_PATH).read_text(encoding="utf-8") == res_w["gh_bridge_result"]["workflow_yaml"]

    # 3) Diverse quorum consensus (quorum_policy)
    env_q, res_q = _rpc_call_tool(
        registered_mcp_server,
        "octopus_quorum_decide",
        {
            "proposal": {
                "proposal_id": "all-22-quorum",
                "min_voters": 2,
                "require_diverse_models": True,
            },
            "votes": [
                {"voter_id": "v1", "model_family": "gemini", "choice": choice},
                {"voter_id": "v2", "model_family": "jev", "choice": choice},
            ],
        },
        req_id=82,
    )
    assert env_q["isError"] is False and res_q["approved"] is expect_write
    assert res_q["quorum_result"]["winner"] == choice
    ledger_path = tmp_path / ".ops" / "capability_ledger.jsonl"
    (quorum_invocation,) = (
        row for row in map(json.loads, ledger_path.read_text(encoding="utf-8").splitlines())
        if row.get("tool_name") == "octopus_quorum_decide"
    )
    assert quorum_invocation["stage"] == "invoked"

    # 4) Arena eval (arena, arena_v2, frontier_arena_v2, research_swarm)
    env_a, res_a = _rpc_call_tool(
        registered_mcp_server,
        "octopus_arena_eval",
        {"eval_spec": _build_arena_eval_spec(tmp_path / "arena_all22")},
        req_id=83,
    )
    assert env_a["isError"] is True and res_a["ok"] is False
    assert res_a["arena_v2_result"]["eval_firewall"]["verdict"] == "REJECT"
    assert res_a["research_swarm_result"]["mode"] == "headroom_only"

    # 5) Polyglot onboard (polyglot_onboard) + transfer gate (downstream_transfer_gate)
    target = _init_polyglot_git_repo(tmp_path / "polyglot_all22")
    config_path = target / ".ops" / "fractalpus.json"
    assert not config_path.exists()
    env_p, res_p = _rpc_call_tool(
        registered_mcp_server,
        "octopus_polyglot_onboard",
        {"target_repo": "polyglot_all22", "options": {"apply": res_q["approved"]}},
        req_id=84,
    )
    assert env_p["isError"] is False and res_p["ok"] is True
    onboard = res_p["onboard_result"]
    wrote_config = config_path.is_file()
    assert wrote_config is expect_write
    if wrote_config:
        assert onboard["mode"] == "apply"
        assert Path(onboard["applied_config_path"]) == config_path
        config = json.loads(config_path.read_text(encoding="utf-8"))
        # Preview and apply time their stack scans independently.
        for payload in (config, onboard["ops_config"]):
            assert payload["stack_profile"].pop("elapsed_ms") >= 0
        assert config == onboard["ops_config"]
        assert config["schema_version"] == 1
        assert config["polyglot"]["languages"] == ["python", "typescript"]
    else:
        assert onboard["mode"] == "preview"
        assert onboard["applied_config_path"] is None
        assert not config_path.exists()

    # A valid REJECT tally earns no downstream credit for a preview.
    assert record_mcp_consumption_effect(
        tmp_path,
        "octopus_quorum_decide",
        execution_id=quorum_invocation["execution_id"],
        parent_event_id=quorum_invocation["event_id"],
        consumer="octopus_polyglot_onboard",
        behavioral_delta={"applied_config_path": onboard["applied_config_path"]},
        verified_consumption=wrote_config,
    ) is expect_write

    router = OctopusMeshRouter(repo_root=tmp_path)
    gate_res = router.transfer_gate(REPO_ROOT)
    assert gate_res["ok"] is True

    # 6) Release intelligence (release_train, train_autopilot, train_state)
    ops_dir = tmp_path / ".ops"
    _populate_offline_board_cache(ops_dir)
    rel_res = router.release_intelligence(
        {
            "version": "1.2.0",
            "ops_dir": str(ops_dir),
            "prs": [{"number": 2409, "title": "feat: all 22 organs", "files": ["a.py"]}],
            "exercise_lock": True,
            "live_gh": False,
        }
    )
    assert rel_res["ok"] is True

    # 7) Live probes + dogfood (live_probes, self_host_dogfood)
    env_lp, res_lp = _rpc_call_tool(
        registered_mcp_server,
        "octopus_live_probes",
        {
            "probe_spec": {
                "probe_ids": ["core.bus_contract", "core.config_loader", "core.capability_discovery", "core.bus_roundtrip"],
                "include_network": False,
                "skip_live": False,
                "lightweight": True,
                "ops_dir": str(tmp_path / "dogfood_all22"),
                "global_budget_ms": 60000,
            }
        },
        req_id=85,
    )
    assert env_lp["isError"] is False and res_lp["ok"] is True
    assert res_lp["live_probes_result"]["report"]["summary"]["LIVE_VERIFIED"] > 0
    assert res_lp["self_host_dogfood_result"]["downstream_defaults"]["status"] == "ok"

    # Verify raw .ops/capability_ledger.jsonl directly for ALL 22 wired organs
    effective_tools = set()
    for line in ledger_path.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        if row["stage"] != "effective":
            continue
        if row.get("kind") == "mcp_tool":
            assert row["provenance"] == "live_execution"
            assert row["detail"]["effective"] is True
            assert row["organ_id"] == "mcp:" + row["detail"]["tool"]
            if row["detail"]["tool"] == "octopus_quorum_decide":
                assert row["parent_event_id"] == quorum_invocation["event_id"]
                assert row["execution_id"] == quorum_invocation["execution_id"]
            effective_tools.add(row["detail"]["tool"])
        else:
            assert row["provenance"] == "live_execution"
            assert row["detail"]["outcome_label"] == "SOUND"
            assert row["detail"]["evidence"]
    assert ("octopus_quorum_decide" in effective_tools) is expect_write
    assert "octopus_arena_eval" not in effective_tools
    counts = _parse_ledger_stage_counts(tmp_path)
    for organ in EXPECTED_22_WIRED_ORGANS:
        assert organ in counts, f"Organ {organ!r} missing from capability_ledger.jsonl"
        assert counts[organ].get("invoked", 0) > 0, f"Organ {organ!r} invoked == 0"
    for organ in ("research_swarm", "arena_v2", "release_train"):
        assert counts[organ].get("effective", 0) == 0
    assert counts["polyglot_onboard"].get("effective", 0) == int(expect_write)
    for organ in ("topology_ledger", "bridges.gh_actions_bridge", "quorum_policy",
                  "live_probes", "self_host_dogfood"):
        assert counts[organ]["effective"] == 1

    # Verify mesh_status(tmp_path) accurately summarizes all 22 organs
    status = mesh_status(tmp_path)
    json.dumps(status)
    assert status["ok"] is True
    assert status["wired_organ_count"] == 22
    assert status["wired_invoked_count"] == 22
    assert status["wired_effective_count"] == sum(
        counts[organ].get("effective", 0) > 0 for organ in EXPECTED_22_WIRED_ORGANS
    )
    for organ in EXPECTED_22_WIRED_ORGANS:
        assert status["organs"][organ]["invoked"] == counts[organ]["invoked"]
        assert status["organs"][organ]["effective"] == counts[organ].get("effective", 0)
