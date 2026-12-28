"""Real end-to-end behavioral tests for [W1-B] bus launch/retire convergence (#3406)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import pytest

from fractalpus.bus.launch import (
    _bind_pre_dispatch_context,
    _discover_dynamic_roles,
    _enforce_plan_contract_gate,
)
from fractalpus.bus.retire import (
    _classify_five_state_outcome,
    _emit_critical_resynthesis_envelope_if_needed,
    _emit_retire_ss31_reopen_witness_hooks,
    _record_active_bai_and_specialist_memory_on_retire,
)
from fractalpus.bus_cells.routing_telemetry_cell import (
    _discover_allowed_roles,
    _record_launch_specialization,
)
from fractalpus.bus_cells.slim_membrane_pipeline_cell import (
    MAX_CAUSAL_SCARS,
    MAX_MEMBRANE_BYTES,
    SlimMembraneBusPipeline,
)
from fractalpus.planner_council.contract import (
    default_contract_path,
    seal_plan_contract,
)
from fractalpus.specialization.bai_racing import NormalMixtureBAIRacer
from fractalpus.specialization.selector import select_specialist
from fractalpus.specialization.specialist_memory import (
    SpecialistDeltaV1,
    append_specialist_delta,
)
from fractalpus.specialization.store import SpecializationStore


class _StubOrgBus:
    pcp_engine = None


def _future_iso(days: int = 7) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat().replace("+00:00", "Z")


def test_pre_dispatch_squad_deleted_and_unreferenced_in_launch() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    assert not (repo_root / "fractalpus" / "intel" / "pre_dispatch_squad.py").exists()
    launch_src = (repo_root / "fractalpus" / "bus" / "launch.py").read_text(encoding="utf-8")
    assert "pre_dispatch_squad" not in launch_src


def test_dynamic_roles_derived_from_pcp_roles() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    expected = {p.stem.lower() for p in (repo_root / "pcp" / "roles").glob("*.md")}
    assert expected
    discovered_launch = set(_discover_dynamic_roles(repo_root))
    discovered_cell = set(_discover_allowed_roles(repo_root))
    assert expected <= discovered_launch
    assert expected <= discovered_cell


def test_plan_contract_gate_blocks_and_allows_real_cases(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)

    # 1. Blocks multi-lane launch without contract
    with pytest.raises(RuntimeError, match="PLAN_CONTRACT_REQUIRED"):
        _enforce_plan_contract_gate(
            repo_root=tmp_path,
            ops_dir=ops_dir,
            work_id="w1b-multi",
            target_paths=["src/a.py", "src/b.py"],
            planned_globs=["src/a.py", "src/b.py"],
            lane_count=2,
        )

    # 2. Blocks >20-file launch without contract
    twenty_one_files = [f"src/mod_{i}.py" for i in range(21)]
    with pytest.raises(RuntimeError, match="PLAN_CONTRACT_REQUIRED"):
        _enforce_plan_contract_gate(
            repo_root=tmp_path,
            ops_dir=ops_dir,
            work_id="w1b-twenty-one",
            target_paths=twenty_one_files,
            planned_globs=twenty_one_files,
            lane_count=1,
        )

    # 3. Blocks architectural/new-organ launch without contract
    with pytest.raises(RuntimeError, match="PLAN_CONTRACT_REQUIRED"):
        _enforce_plan_contract_gate(
            repo_root=tmp_path,
            ops_dir=ops_dir,
            work_id="w1b-arch",
            target_paths=["src/new_organ.py"],
            planned_globs=["src/new_organ.py"],
            lane_count=1,
            touches_architecture=True,
        )

    # 4. Allows read-only scout
    res_scout = _enforce_plan_contract_gate(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        work_id="w1b-scout",
        target_paths=twenty_one_files,
        planned_globs=twenty_one_files,
        lane_count=1,
        role="researcher",
    )
    assert res_scout["ok"] is True
    assert res_scout["reason"] == "read_only_scout"

    # 5. Allows single-module <=20-file fix
    res_fix = _enforce_plan_contract_gate(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        work_id="w1b-fix",
        target_paths=["src/a.py", "src/b.py"],
        planned_globs=["src/a.py", "src/b.py"],
        lane_count=1,
        role="builder",
    )
    assert res_fix["ok"] is True
    assert res_fix["reason"] == "fast_path_within_threshold"

    # 6. Allows RED shift handoff
    res_red = _enforce_plan_contract_gate(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        work_id="w1b-red",
        target_paths=twenty_one_files,
        planned_globs=twenty_one_files,
        lane_count=2,
        red_handoff=True,
    )
    assert res_red["ok"] is True
    assert res_red["reason"] == "red_shift_handoff"

    # 7. Allows multi-lane launch WITH a valid sealed PlanContractV1
    contract = seal_plan_contract(
        work_id="w1b-sealed",
        repo="josh-p-dev/Fractalpus",
        base_sha="e5814998",
        owned_globs=["src/a.py", "src/b.py"],
        intent="Converge bus launch/retire",
        alternatives_rejected=["skip verification"],
        invariants=["fail closed before budget reserve"],
        verification=["pytest tests/test_w1b_bus_launch_retire_convergence.py"],
        consumer_wiring_proof={
            "producer_paths": ["fractalpus/bus/launch.py"],
            "runtime_callers": ["cmd_launch"],
            "autonomic_trigger": "bus launch",
        },
        council_seats=["a1_proposer", "a2_skeptic"],
        independent_verifier="codex",
        a2_skeptic_verdict="SEALED",
        expiry=_future_iso(14),
    )
    cpath = default_contract_path(tmp_path, "w1b-sealed")
    cpath.parent.mkdir(parents=True, exist_ok=True)
    cpath.write_text(json.dumps(contract.to_dict(), indent=2), encoding="utf-8")

    res_ok = _enforce_plan_contract_gate(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        work_id="w1b-sealed",
        target_paths=["src/a.py", "src/b.py"],
        planned_globs=["src/a.py", "src/b.py"],
        lane_count=2,
    )
    assert res_ok["ok"] is True
    assert res_ok["skipped"] is False
    assert res_ok["contract_sha256"]


def test_selector_defaults_to_auto_and_falls_back_honestly_unkeyed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "fractalpus.specialization.selector.resolve_jev_api_key",
        lambda: ("", ""),
    )
    rcpt = select_specialist(
        task_text="Fix bus launch PlanContractV1 gate",
        task_family="bus_launch",
        candidates=[{"role": "builder", "task_families": ["bus_launch"]}],
    )
    assert rcpt.scorer_backend == "local_fallback"
    assert rcpt.fallback_reason == "jev_unkeyed"


def test_record_launch_specialization_loads_overlays_and_specialist_memory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "fractalpus.specialization.selector.resolve_jev_api_key",
        lambda: ("", ""),
    )
    ops_dir = tmp_path / ".ops"
    spec_dir = ops_dir / "specialization"
    spec_dir.mkdir(parents=True, exist_ok=True)
    store = SpecializationStore(spec_dir)
    store.overlays_path.write_text(
        json.dumps({
            "overlay_id": "ov_bus_launch_v1",
            "base_role": "builder",
            "state": "ACTIVE",
            "applicability_task_families": ["bus_launch"],
            "keywords": ["plancontractv1", "launch", "bus"],
        }) + "\n",
        encoding="utf-8",
    )
    append_specialist_delta(
        SpecialistDeltaV1(
            specialist_id="builder:ov_bus_launch_v1",
            base_role="builder",
            status="ACTIVE",
            why=("PlanContractV1 gate must run before budget_reserve_launch.",),
            how=("Invoke _enforce_plan_contract_gate outside enrichment.",),
            applicability={
                "globs": ["fractalpus/bus/launch.py"],
                "terms": ["launch", "plancontractv1"],
            },
            evidence_refs=({"commit_sha": "e5814998"},),
            measured_delta=0.25,
        ),
        ops_dir=ops_dir,
    )

    info = _record_launch_specialization(
        ops_dir=ops_dir,
        conversation_id="cid-w1b-test",
        task_text="Fix bus launch PlanContractV1 gate",
        task_family="bus_launch",
        level="L2",
        role="builder",
        tags=("bus", "launch"),
        owned_globs=("fractalpus/bus/launch.py",),
        repo_root=tmp_path,
        hat_ids=("hat_security",),
        squad_id="squad_w1b",
    )
    assert info["overlays_loaded_count"] == 1
    assert "ov_bus_launch_v1" in info["overlay_ids"]
    assert info["specialist_id"] == "builder:ov_bus_launch_v1"
    assert info["squad_id"] == "squad_w1b"
    assert info["hat_ids"] == ["hat_security"]
    assert "budget_reserve_launch" in info.get("specialist_memory_projection", "")


def test_membrane_uncorked_and_wired_into_pre_dispatch_and_slim_pipeline(tmp_path: Path) -> None:
    assert MAX_MEMBRANE_BYTES == 16384
    assert MAX_CAUSAL_SCARS == 12

    scars = [f"scar-{i}: preserve invariant #{i}" for i in range(10)]
    slim = SlimMembraneBusPipeline().prepare(
        brief_text="Converge bus launch and retire onto PlanContractV1",
        task_header="W1-B",
        causal_scars=scars,
        emit_telemetry=False,
    )
    assert slim.membrane_summary["max_bytes"] == 16384
    assert slim.membrane_summary["max_scars"] == 12
    assert "consumer_membrane" in slim.membrane_summary
    assert "decision" in slim.membrane_summary["consumer_membrane"]

    bound, meta, _ov, _ov_id = _bind_pre_dispatch_context(
        _StubOrgBus(),
        prompt_text="Implement PlanContractV1 gate",
        slot="w1-b",
        level="L2",
        role="builder",
        norm_bus_lvl="l2",
        task_family="bus_launch",
        tags=["bus"],
        title="W1-B",
        owned_globs=["fractalpus/bus/launch.py"],
        resolved_cwd=tmp_path,
        ops_dir=tmp_path / ".ops",
        specialist_memory_projection="WHY: verify before reserve. HOW: call gate first.",
        selected_overlay_ids=["ov_bus_launch_v1"],
    )
    assert "Specialist Memory (WHY/HOW)" in bound
    assert meta["specialist_memory_injected"] is True
    assert meta["selected_overlay_ids"] == ["ov_bus_launch_v1"]
    assert "membrane_decision" in meta
    assert meta["membrane_projected_bytes"] >= 0


def test_retire_five_state_bai_active_memory_hooks_and_critical_resynthesis(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)

    # 5-state classification
    assert _classify_five_state_outcome({"outcome_verified": True, "verified_pass": True}, rolled_back=False) == "VERIFIED_PASS"
    assert _classify_five_state_outcome({"outcome_verified": True, "verified_pass": False}, rolled_back=False) == "VERIFIED_FAIL"
    assert _classify_five_state_outcome({"outcome_verified": True, "verified_pass": False}, rolled_back=True) == "ROLLED_BACK"
    assert _classify_five_state_outcome({"outcome_verified": True, "verifier_verdict": "CONTESTED"}, rolled_back=False) == "CONTESTED_OR_INCONCLUSIVE"
    assert _classify_five_state_outcome({"outcome_verified": False}, rolled_back=False) == "UNVERIFIED_RETIREMENT_ONLY"

    # Active NormalMixtureBAIRacer (zero SHADOW_EVAL) + specialist_memory
    bai_res = _record_active_bai_and_specialist_memory_on_retire(
        target_ops=ops_dir,
        cid="cid-ret-1",
        role_val="builder",
        gear_val="cruise",
        task_family="bus_launch",
        overlay_ids=["ov_bus_launch_v1"],
        squad_id="squad_w1b",
        hat_ids=["hat_security"],
        specialist_id="builder:ov_bus_launch_v1",
        evidence={"outcome_verified": True, "verified_pass": True, "reward_scalar": 1.0},
        five_state="VERIFIED_PASS",
    )
    assert bai_res["bai_racer_mode"] == "ACTIVE"
    assert bai_res["bai_racer_updated"] is True
    assert bai_res["specialist_memory_recorded"] is True
    loaded = NormalMixtureBAIRacer.load(ops_dir / "specialization" / "bai_racer_state.json")
    assert loaded.arm_stats(bai_res["bai_arm_id"])["n"] == 1

    # SS-31, reopen_radar, blind_witness hooks
    hooks = _emit_retire_ss31_reopen_witness_hooks(
        target_ops=ops_dir,
        repo_root=tmp_path,
        cid="cid-ret-1",
        five_state="CONTESTED_OR_INCONCLUSIVE",
        task_family="bus_launch",
        card={
            "warnings": [{"warning_id": "scar-w1b-1", "warning_source": "hook", "plan_delta_detected": True}],
            "reopen_candidates": [{"claim": "Re-evaluate overlay threshold under load", "domain_tags": ["bus_launch"]}],
            "blind_witness_requested": True,
        },
        ctx={},
        evidence={"pr_number": 3421, "candidate_sha": "abc1234", "verifier_verdict": "CONTESTED"},
    )
    assert hooks["ss31_recorded_count"] == 1
    assert hooks["reopen_radar_registered"] == 1
    assert hooks["blind_witness_requested"] is True
    assert (ops_dir / "blind_witness_requests.jsonl").is_file()

    # CRITICAL_RESYNTHESIS_REQUIRED at L2/L3 (never spawns L4+)
    env_l3 = _emit_critical_resynthesis_envelope_if_needed(
        target_ops=ops_dir,
        cid="cid-l3",
        level_val="L3",
        card={"parent_conversation_id": "cid-l2"},
        ctx={},
        done_data={
            "critical_discovery": {
                "severity": "P0",
                "kind": "security_bypass",
                "summary": "Unsealed manifest bypassed pre-RPC check",
                "resolved": False,
            }
        },
    )
    assert env_l3 is not None
    assert env_l3["envelope_type"] == "CRITICAL_RESYNTHESIS_REQUIRED"
    assert env_l3["spawn_l4_forbidden"] is True
    assert (ops_dir / "critical_resynthesis_envelopes.jsonl").is_file()

    # Must NOT fire at L1
    assert (
        _emit_critical_resynthesis_envelope_if_needed(
            target_ops=ops_dir,
            cid="cid-l1",
            level_val="L1",
            card={},
            ctx={},
            done_data={"critical_discovery": {"severity": "P0", "resolved": False}},
        )
        is None
    )
