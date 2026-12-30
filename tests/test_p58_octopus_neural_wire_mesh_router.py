"""Live entrypoint tests for P58-4 Octopus Neural & Wire-Mesh Router (#5400)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from fractalpus.octopus_mesh import route_task, wire_dispatch
from fractalpus.octopus_mesh.neural_routing import (
    enforce_no_banned_models,
    route_task_neural,
    select_adaptive_topology,
    validate_model_allowed,
)
from fractalpus.octopus_mesh.wire_mesh import (
    WIRE_MODALITY_TIERS,
    dispatch_wire_frame,
    escalate_wire_modality,
    roundtrip_wire_frame,
)
from scripts.config_loader import MODEL_SLUG_GEMINI_4_NEON_XHIGH

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def test_disjoint_200_file_codemod_remains_sniper_eligible(tmp_path: Path) -> None:
    """Zero file-count cutoffs: 200 disjoint low-coupling files stay sniper-eligible."""
    task = {
        "task_id": "p58-4-codemod-200",
        "title": "Disjoint 200-file mechanical lint codemod",
        "files": [f"pkg/leaf_mod_{i}.py" for i in range(200)],
        "coupling_score": 0.08,
        "shared_contracts": 0,
        "cross_subsystem_dependencies": 0,
        "blast_radius": "low",
        "risk": "low",
        "historical_outcomes": [
            {"topology": "sniper_1hop", "ok": True, "outcome": "SOUND"},
        ],
        "offline": True,
    }
    res = route_task_neural(task, repo_root=tmp_path)

    assert res["ok"] is True
    receipt = res["routing_receipt"]
    assert receipt["topology_choice"] == "sniper_1hop"
    assert receipt["sniper_eligible"] is True
    assert receipt["file_count_cutoff_used"] is False
    assert receipt["banned_models_enforced"] is True
    assert _SHA256_RE.fullmatch(receipt["receipt_sha256"])
    assert receipt["signals"]["shared_contracts"] == 0
    assert receipt["signals"]["cross_subsystem_dependencies"] == 0


@pytest.mark.parametrize(
    "override",
    [
        {"coupling_score": 0.72},
        {"shared_contracts": 2},
        {"cross_subsystem_dependencies": ["bus", "ledger"]},
        {"blast_radius": "high"},
        {"risk_tier_arg": "high"},
        {
            "historical_outcomes": [
                {"topology": "sniper_1hop", "ok": False, "outcome": "UNSOUND"},
            ]
        },
    ],
)
def test_coupled_or_high_risk_or_failing_history_escalates_to_4tier(
    override: dict[str, object],
) -> None:
    """Coupling, contracts, cross-subsystem deps, blast radius, risk, or history escalate."""
    risk_tier = str(override.get("risk_tier_arg", "low"))
    task: dict[str, object] = {
        "task_id": "p58-4-escalate",
        "title": "Single-file high-coupling control-plane change",
        "files": ["fractalpus/control_plane.py"],
        "coupling_score": 0.10,
        "shared_contracts": 0,
        "cross_subsystem_dependencies": 0,
        "blast_radius": "low",
    }
    task.update({k: v for k, v in override.items() if k != "risk_tier_arg"})

    adaptive = select_adaptive_topology(
        task,
        topo_features={"coupling_score": 0.10, "cognitive_depth": 0.30},
        risk_tier=risk_tier,
    )

    assert adaptive["topology_choice"] == "heterogeneous_4tier"
    assert adaptive["sniper_eligible"] is False
    assert adaptive["file_count_cutoff_used"] is False
    assert adaptive["rationale"]


@pytest.mark.parametrize(
    "bad_model",
    [
        "claude-3-opus",
        "anthropic-sonnet",
        "gemini-hydrogen-low",
        "gemini-flash-lite",
        MODEL_SLUG_GEMINI_4_NEON_XHIGH,
    ],
)
def test_neural_routing_rejects_banned_models_fail_closed(
    tmp_path: Path,
    bad_model: str,
) -> None:
    """Banned models are rejected fail-closed across direct validation and route_task_neural."""
    with pytest.raises(ValueError, match="Banned model rejected"):
        validate_model_allowed(bad_model, tier="l3_model")

    with pytest.raises(ValueError, match="Banned model rejected"):
        enforce_no_banned_models({"models": {"worker": bad_model}})

    with pytest.raises(ValueError, match="Banned model rejected"):
        route_task_neural(
            {
                "task_id": "p58-4-banned",
                "title": "Attempt banned model override",
                "files": ["fractalpus/example.py"],
                "l3_model": bad_model,
                "strict_model_policy": True,
                "offline": True,
            },
            repo_root=tmp_path,
        )

    sanitized = route_task_neural(
        {
            "task_id": "p58-4-banned-sanitized",
            "title": "Default route_task_neural rejects banned override into compliant gearing",
            "files": ["fractalpus/example.py"],
            "l3_model": bad_model,
            "offline": True,
        },
        repo_root=tmp_path,
    )
    assert sanitized["routing_receipt"]["banned_models_enforced"] is True
    assert sanitized["routing_receipt"]["rejected_model_overrides"]
    assert sanitized["gearing"]["l3"] != bad_model


def test_wire_mesh_modality_escalation_deterministic_first_and_receipts() -> None:
    """Deterministic-first wire modality escalation emits verifiable SHA-256 receipts."""
    default_res = escalate_wire_modality(
        {
            "msg_type": "MESH_SYNC",
            "entity_id": "mesh:node-1",
            "state_delta": {"status": "ready"},
        },
        repo_root=None,
    )
    assert default_res["ok"] is True
    default_receipt = default_res["escalation_receipt"]
    assert default_receipt["initial_tier"] == WIRE_MODALITY_TIERS[0]
    assert default_receipt["selected_tier"] == "wire_delta_fwp3"
    assert default_receipt["escalated"] is False
    assert default_receipt["banned_models_enforced"] is True
    assert _SHA256_RE.fullmatch(default_receipt["receipt_sha256"])

    dom_res = escalate_wire_modality(
        {
            "msg_type": "UI_SYNC",
            "entity_id": "mesh:ui-1",
            "requires_browser": True,
        },
        repo_root=None,
    )
    assert dom_res["ok"] is True
    dom_receipt = dom_res["escalation_receipt"]
    assert dom_receipt["selected_tier"] == "headless_dom"
    assert dom_receipt["escalated"] is True
    chain_tiers = [step["tier"] for step in dom_receipt["escalation_chain"]]
    assert chain_tiers == ["wire_delta_fwp3", "cli_api", "headless_dom"]

    blocked_res = escalate_wire_modality(
        {
            "msg_type": "COMPLEX_RECOVERY",
            "entity_id": "mesh:sys2-1",
            "requires_system2": True,
            "allow_system2_fallback": False,
        },
        repo_root=None,
    )
    assert blocked_res["ok"] is False
    assert blocked_res["escalation_receipt"]["escalation_chain"][-1]["status"] == "blocked"


def test_wire_mesh_rejects_banned_models_fail_closed_zero_disk_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wire-mesh entrypoints reject banned models fail-closed and write nothing when repo_root=None."""
    monkeypatch.chdir(tmp_path)
    bad_payload = {
        "msg_type": "WIRE_ROUTE",
        "entity_id": "mesh:node-2",
        "state_delta": {"model": "claude-3-sonnet"},
    }

    rt_res = roundtrip_wire_frame(bad_payload, repo_root=None)
    assert rt_res["ok"] is False
    assert rt_res["roundtrip_verified"] is False
    assert rt_res["banned_models_enforced"] is True
    assert any("Banned model rejected" in err for err in rt_res["errors"])

    disp_res = dispatch_wire_frame(bad_payload, repo_root=None)
    assert disp_res["ok"] is False
    assert disp_res["roundtrip_verified"] is False
    assert disp_res["banned_models_enforced"] is True
    assert any("Banned model rejected" in err for err in disp_res["errors"])

    assert not (tmp_path / ".ops").exists()


def test_live_octopus_mesh_entrypoints_dispatch_and_emit_receipts(tmp_path: Path) -> None:
    """Live octopus_mesh.route_task and octopus_mesh.wire_dispatch emit verifiable receipts."""
    routed = route_task(
        {
            "task_id": "p58-4-live-route",
            "title": "Live octopus mesh route check",
            "files": ["fractalpus/octopus_mesh/neural_routing.py"],
            "coupling_score": 0.12,
            "shared_contracts": 0,
            "cross_subsystem_dependencies": 0,
            "blast_radius": "low",
            "offline": True,
        },
        repo_root=tmp_path,
    )
    assert routed["ok"] is True
    assert routed["routing_receipt"]["topology_choice"] == "sniper_1hop"
    assert _SHA256_RE.fullmatch(routed["routing_receipt"]["receipt_sha256"])

    dispatched = wire_dispatch(
        {
            "msg_type": "MESH_PULSE",
            "entity_id": "mesh:pulse-1",
            "state_delta": {"phase": "p58-4", "healthy": True},
            "requires_cli": True,
        },
        repo_root=tmp_path,
    )
    assert dispatched["ok"] is True
    assert dispatched["roundtrip_verified"] is True
    assert dispatched["escalation_receipt"]["selected_tier"] == "cli_api"
    assert dispatched["escalation_receipt"]["escalated"] is True
    assert _SHA256_RE.fullmatch(dispatched["escalation_receipt"]["receipt_sha256"])
