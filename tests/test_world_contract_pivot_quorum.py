"""Standalone pytest suite for world-physics contract, pivot controller, quorum policy, and calibration guard."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import threading
from typing import Any
import warnings

import pytest

from fractalpus.bus_contract import (
    DEFAULT_ALLOWED_RUN_STATES,
    DEFAULT_ALLOWED_TIERS,
    DEFAULT_REQUIRED_LAYOUT,
    DEFAULT_SCHEMA_VERSION,
    MAX_ORG_DEPTH,
    RUNTIME_BOUNDS_LIMITS,
    OrgPhysicsContract,
    OrgRuntimeBounds,
)
from fractalpus.evolve_calibration import (
    CalibrationRecord,
    CalibrationStatus,
    CalibrationStore,
    OutcomeLabel,
    ThresholdUpdateResult,
)
from fractalpus.pivot_controller import (
    PivotController,
    PivotDecision,
    PivotEvent,
    PivotEventKind,
    PivotPlan,
    PivotSeverity,
    PivotState,
)
from fractalpus.quorum_policy import (
    BallotOutcome,
    FreshnessGate,
    FreshnessStatus,
    IntegrityCheck,
    PolicyGate,
    QuorumBallot,
    Vote,
    parse_utc_timestamp,
    validate_utc_timestamp,
)


def _sample_event(
    kind: PivotEventKind = PivotEventKind.CONTRACT_BREACH,
    severity: PivotSeverity = PivotSeverity.HIGH,
    source_id: str = "detector-1",
    evidence_hash: str = "deadbeef0123456789abcdef",
    reason: str = "contract check failed",
) -> PivotEvent:
    return PivotEvent(
        kind=kind,
        severity=severity,
        source_id=source_id,
        evidence_hash=evidence_hash,
        reason=reason,
    )


def _sample_plan(
    event: PivotEvent | None = None,
    plan_id: str = "plan-v2",
    steps: tuple[str, ...] = ("halt-baseline", "apply-fallback"),
    metadata: dict[str, Any] | None = None,
) -> PivotPlan:
    return PivotPlan(
        plan_id=plan_id,
        steps=steps,
        trigger_event=event if event is not None else _sample_event(),
        metadata={} if metadata is None else metadata,
    )


# ---------------------------------------------------------------------------
# 1. World-Physics Contract & Runtime Bounds (bus_contract.py)
# ---------------------------------------------------------------------------


def test_bus_contract_constants_exact_values() -> None:
    assert DEFAULT_SCHEMA_VERSION == "1.0.0"
    assert DEFAULT_ALLOWED_RUN_STATES == frozenset(
        {
            "PENDING",
            "RUNNING",
            "PIVOT_REQUESTED",
            "REPLANNING",
            "COMMITTED",
            "COMPLETED",
            "FAILED",
            "ESCALATED",
        }
    )
    assert DEFAULT_REQUIRED_LAYOUT == (".ops", "fractalpus", "tests", "docs")
    assert DEFAULT_ALLOWED_TIERS == ("L0", "L1", "L2", "L3")
    assert MAX_ORG_DEPTH == 3
    assert RUNTIME_BOUNDS_LIMITS == {
        "max_inflight_tasks": (1, 256),
        "max_payload_bytes": (1024, 16_777_216),
        "max_brief_chars": (256, 262_144),
        "max_replan_passes": (1, 10),
    }


def test_org_physics_contract_is_frozen() -> None:
    contract = OrgPhysicsContract()
    with pytest.raises(FrozenInstanceError):
        contract.schema_version = "2.0.0"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        contract.max_depth = 2  # type: ignore[misc]


@pytest.mark.parametrize("bad_version", ["", "   ", " 1.0.0", "1.0.0 ", 100, None])
def test_org_physics_contract_rejects_invalid_schema_version(bad_version: Any) -> None:
    with pytest.raises(ValueError, match="schema_version"):
        OrgPhysicsContract(schema_version=bad_version)


@pytest.mark.parametrize(
    "bad_states",
    [
        frozenset(),
        {"RUNNING"},
        frozenset({""}),
        frozenset({"   "}),
        frozenset({123}),
        None,
    ],
)
def test_org_physics_contract_rejects_invalid_allowed_run_states(bad_states: Any) -> None:
    with pytest.raises(ValueError):
        OrgPhysicsContract(allowed_run_states=bad_states)


@pytest.mark.parametrize(
    "bad_layout",
    [
        (),
        [".ops", "fractalpus"],
        (".ops", ""),
        (".ops", "   "),
        (".ops", 42),
        None,
    ],
)
def test_org_physics_contract_rejects_invalid_required_layout(bad_layout: Any) -> None:
    with pytest.raises(ValueError):
        OrgPhysicsContract(required_layout=bad_layout)


@pytest.mark.parametrize(
    "bad_tiers",
    [
        ["L0", "L1", "L2", "L3"],
        ("L0", "L1", "L2"),
        ("L0", "L1", "L2", "L3", "L4"),
        ("l0", "l1", "l2", "l3"),
        ("L1", "L0", "L2", "L3"),
        (),
    ],
)
def test_org_physics_contract_rejects_invalid_allowed_tiers(bad_tiers: Any) -> None:
    with pytest.raises(ValueError, match="allowed_tiers"):
        OrgPhysicsContract(allowed_tiers=bad_tiers)


@pytest.mark.parametrize("bad_depth", [4, 2, -1, True, False, 3.0, "3", None])
def test_org_physics_contract_rejects_invalid_max_depth(bad_depth: Any) -> None:
    with pytest.raises(ValueError, match="max_depth"):
        OrgPhysicsContract(max_depth=bad_depth)


def test_org_physics_contract_validate_tier_depth_state() -> None:
    contract = OrgPhysicsContract()

    for tier in ("L0", "L1", "L2", "L3"):
        assert contract.validate_tier(tier) is True
    for bad_tier in ("L4", "l0", "", " L0", 0, None):
        assert contract.validate_tier(bad_tier) is False  # type: ignore[arg-type]

    for depth in (0, 1, 2, 3):
        contract.validate_depth(depth)
    for bad_depth in (4, -1, True, False, 1.0, "1", None):
        with pytest.raises(ValueError, match="depth"):
            contract.validate_depth(bad_depth)  # type: ignore[arg-type]

    for state in DEFAULT_ALLOWED_RUN_STATES:
        contract.validate_state(state)
    for bad_state in ("UNKNOWN", "running", "", 1, None):
        with pytest.raises(ValueError, match="allowed_run_states"):
            contract.validate_state(bad_state)  # type: ignore[arg-type]


def test_org_physics_contract_validate_layout(tmp_path: Path) -> None:
    contract = OrgPhysicsContract()
    assert contract.validate_layout(tmp_path) == list(DEFAULT_REQUIRED_LAYOUT)

    (tmp_path / ".ops").mkdir()
    (tmp_path / "fractalpus").mkdir()
    # A regular file with the same name must not count as a directory.
    (tmp_path / "tests").write_text("not a dir", encoding="utf-8")
    assert contract.validate_layout(tmp_path) == ["tests", "docs"]

    (tmp_path / "tests").unlink()
    (tmp_path / "tests").mkdir()
    (tmp_path / "docs").mkdir()
    assert contract.validate_layout(str(tmp_path)) == []


def test_org_runtime_bounds_defaults_and_boundaries() -> None:
    bounds = OrgRuntimeBounds()
    assert bounds.max_inflight_tasks == 16
    assert bounds.max_payload_bytes == 262_144
    assert bounds.max_brief_chars == 32_768
    assert bounds.max_replan_passes == 3

    low = OrgRuntimeBounds(
        max_inflight_tasks=1,
        max_payload_bytes=1024,
        max_brief_chars=256,
        max_replan_passes=1,
    )
    high = OrgRuntimeBounds(
        max_inflight_tasks=256,
        max_payload_bytes=16_777_216,
        max_brief_chars=262_144,
        max_replan_passes=10,
    )
    assert low.max_inflight_tasks == 1
    assert high.max_replan_passes == 10


@pytest.mark.parametrize(
    ("field_name", "bad_value"),
    [
        ("max_inflight_tasks", 0),
        ("max_inflight_tasks", 257),
        ("max_inflight_tasks", True),
        ("max_inflight_tasks", False),
        ("max_inflight_tasks", 16.0),
        ("max_inflight_tasks", "16"),
        ("max_payload_bytes", 1023),
        ("max_payload_bytes", 16_777_217),
        ("max_payload_bytes", True),
        ("max_brief_chars", 255),
        ("max_brief_chars", 262_145),
        ("max_brief_chars", 256.5),
        ("max_replan_passes", 0),
        ("max_replan_passes", 11),
        ("max_replan_passes", False),
        ("max_replan_passes", "3"),
    ],
)
def test_org_runtime_bounds_rejects_invalid_values(field_name: str, bad_value: Any) -> None:
    with pytest.raises(ValueError, match=field_name):
        OrgRuntimeBounds(**{field_name: bad_value})


def test_org_runtime_bounds_diff() -> None:
    b1 = OrgRuntimeBounds()
    b2 = OrgRuntimeBounds()
    assert b1.diff(b2) == {}

    b3 = OrgRuntimeBounds(max_inflight_tasks=32, max_replan_passes=5)
    assert b1.diff(b3) == {
        "max_inflight_tasks": (16, 32),
        "max_replan_passes": (3, 5),
    }

    with pytest.raises(TypeError, match="OrgRuntimeBounds"):
        b1.diff({"max_inflight_tasks": 32})  # type: ignore[arg-type]


def test_org_runtime_bounds_apply_updates_and_apply_diff_atomic() -> None:
    bounds = OrgRuntimeBounds()
    snapshot = bounds.to_dict()

    with pytest.raises(ValueError, match="max_replan_passes"):
        bounds.apply_updates(max_inflight_tasks=32, max_replan_passes=99)
    assert bounds.to_dict() == snapshot

    with pytest.raises(ValueError, match="Unknown runtime bound field"):
        bounds.apply_updates(max_inflight_tasks=32, unknown_field=10)
    assert bounds.to_dict() == snapshot

    with pytest.raises(ValueError, match="max_payload_bytes"):
        bounds.apply_diff({"max_inflight_tasks": 64, "max_payload_bytes": 100})
    assert bounds.to_dict() == snapshot

    with pytest.raises(ValueError, match="Unknown runtime bound field"):
        bounds.apply_diff({"max_inflight_tasks": 64, "nope": 1})
    assert bounds.to_dict() == snapshot

    with pytest.raises(TypeError, match="Mapping"):
        bounds.apply_diff([("max_inflight_tasks", 64)])  # type: ignore[arg-type]

    returned = bounds.apply_updates(max_inflight_tasks=24, max_brief_chars=16_384)
    assert returned is bounds
    assert bounds.max_inflight_tasks == 24
    assert bounds.max_brief_chars == 16_384

    changes = bounds.apply_diff({"max_inflight_tasks": 24, "max_replan_passes": 4})
    assert changes == {"max_replan_passes": (3, 4)}
    assert bounds.max_replan_passes == 4


def test_org_runtime_bounds_to_dict_from_dict_roundtrip() -> None:
    bounds = OrgRuntimeBounds(
        max_inflight_tasks=8,
        max_payload_bytes=4096,
        max_brief_chars=1024,
        max_replan_passes=2,
    )
    data = bounds.to_dict()
    assert data == {
        "max_inflight_tasks": 8,
        "max_payload_bytes": 4096,
        "max_brief_chars": 1024,
        "max_replan_passes": 2,
    }
    restored = OrgRuntimeBounds.from_dict(data)
    assert restored == bounds

    with pytest.raises(ValueError, match="Mapping"):
        OrgRuntimeBounds.from_dict([("max_replan_passes", 2)])  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="Unknown runtime bound field"):
        OrgRuntimeBounds.from_dict({"max_replan_passes": 2, "extra": 1})


# ---------------------------------------------------------------------------
# 2. No Pivot Overwrite (pivot_controller.py)
# ---------------------------------------------------------------------------


def test_pivot_event_validation() -> None:
    ev = _sample_event()
    assert ev.evidence_hash == "deadbeef0123456789abcdef"

    with pytest.raises(ValueError, match="evidence_hash"):
        _sample_event(evidence_hash="not-hex!")
    with pytest.raises(ValueError, match="evidence_hash"):
        _sample_event(evidence_hash="")
    with pytest.raises(ValueError, match="source_id"):
        _sample_event(source_id="   ")
    with pytest.raises(TypeError, match="PivotEventKind"):
        _sample_event(kind="CONTRACT_BREACH")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="PivotSeverity"):
        _sample_event(severity="HIGH")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="reason"):
        _sample_event(reason=123)  # type: ignore[arg-type]


def test_pivot_plan_validation() -> None:
    ev = _sample_event()
    plan = _sample_plan(event=ev)
    assert plan.plan_id == "plan-v2"

    with pytest.raises(ValueError, match="plan_id"):
        _sample_plan(event=ev, plan_id="  ")
    with pytest.raises(ValueError, match="steps"):
        _sample_plan(event=ev, steps=["step-1"])  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="steps"):
        _sample_plan(event=ev, steps=("ok", ""))
    with pytest.raises(TypeError, match="PivotEvent"):
        PivotPlan(plan_id="p1", steps=("s1",), trigger_event="not-event")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="dict"):
        _sample_plan(event=ev, metadata=[("k", "v")])  # type: ignore[arg-type]


def test_pivot_controller_init_bounds_resolution() -> None:
    default_ctrl = PivotController()
    assert default_ctrl.max_replan_passes == OrgRuntimeBounds().max_replan_passes

    bounds = OrgRuntimeBounds(max_replan_passes=5)
    matching = PivotController(max_replan_passes=5, bounds=bounds)
    assert matching.max_replan_passes == 5

    only_bounds = PivotController(bounds=bounds)
    assert only_bounds.max_replan_passes == 5

    with pytest.raises(ValueError, match="conflicts"):
        PivotController(max_replan_passes=2, bounds=bounds)

    with pytest.raises(TypeError, match="OrgRuntimeBounds"):
        PivotController(bounds={"max_replan_passes": 5})  # type: ignore[arg-type]


def test_pivot_controller_baseline_execution_in_running() -> None:
    ctrl = PivotController()
    calls = 0

    def baseline() -> str:
        nonlocal calls
        calls += 1
        return "baseline-output"

    decision = ctrl.execute_or_pivot(baseline)
    assert calls == 1
    assert decision == PivotDecision(
        state=PivotState.RUNNING,
        plan=None,
        used_baseline=True,
        result="baseline-output",
        escalation_reason=None,
    )


def test_pivot_controller_committed_replan_never_calls_baseline() -> None:
    ctrl = PivotController()
    event = _sample_event()
    plan = _sample_plan(event=event)

    assert ctrl.request_pivot(event) is PivotState.PIVOT_REQUESTED
    assert ctrl.active_event == event
    assert ctrl.begin_replan() is PivotState.REPLANNING
    assert ctrl.replan_count == 1
    assert ctrl.commit_replan(plan) is PivotState.COMMITTED
    assert ctrl.committed_plan == plan

    assert ctrl.history == [
        (PivotState.RUNNING, PivotState.PIVOT_REQUESTED, event.kind.value),
        (PivotState.PIVOT_REQUESTED, PivotState.REPLANNING, "replan_pass_1"),
        (PivotState.REPLANNING, PivotState.COMMITTED, plan.plan_id),
    ]

    baseline_calls = 0

    def baseline() -> str:
        nonlocal baseline_calls
        baseline_calls += 1
        return "should-never-run"

    decision_no_exec = ctrl.execute_or_pivot(baseline)
    assert baseline_calls == 0
    assert decision_no_exec.used_baseline is False
    assert decision_no_exec.state is PivotState.COMMITTED
    assert decision_no_exec.plan == plan
    assert decision_no_exec.result == plan

    decision_with_exec = ctrl.execute_or_pivot(
        baseline,
        pivot_executor=lambda p: f"executed:{p.plan_id}",
    )
    assert baseline_calls == 0
    assert decision_with_exec.used_baseline is False
    assert decision_with_exec.result == "executed:plan-v2"

    with pytest.raises(TypeError, match="callable"):
        ctrl.execute_or_pivot(baseline, pivot_executor="not-callable")  # type: ignore[arg-type]


def test_pivot_controller_invalid_transitions_and_types() -> None:
    event = _sample_event()
    plan = _sample_plan(event=event)

    ctrl = PivotController()
    with pytest.raises(ValueError, match="PIVOT_REQUESTED"):
        ctrl.begin_replan()
    with pytest.raises(ValueError, match="RUNNING"):
        ctrl.escalate("cannot escalate from running")
    with pytest.raises(TypeError, match="PivotEvent"):
        ctrl.request_pivot("not-an-event")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="PivotPlan"):
        ctrl.commit_replan("not-a-plan")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="reason"):
        ctrl.escalate("   ")

    ctrl.request_pivot(event)
    with pytest.raises(ValueError, match="REPLANNING"):
        ctrl.commit_replan(plan)

    ctrl.begin_replan()
    ctrl.commit_replan(plan)
    with pytest.raises(ValueError, match="RUNNING"):
        ctrl.request_pivot(event)
    with pytest.raises(ValueError, match="PIVOT_REQUESTED or REPLANNING"):
        ctrl.escalate("too late")


def test_pivot_controller_max_replan_passes_exceeded_public() -> None:
    ctrl = PivotController(max_replan_passes=2)
    ctrl.request_pivot(_sample_event())

    assert ctrl.begin_replan() is PivotState.REPLANNING
    assert ctrl.replan_count == 1
    assert ctrl.begin_replan() is PivotState.REPLANNING
    assert ctrl.replan_count == 2

    new_state = ctrl.begin_replan()
    assert new_state is PivotState.ESCALATED
    assert ctrl.state is PivotState.ESCALATED
    assert ctrl.replan_count == 2
    assert ctrl.escalation_reason == "max_replan_passes_exceeded"

    calls = 0

    def baseline() -> str:
        nonlocal calls
        calls += 1
        return "must-not-run"

    decision = ctrl.execute_or_pivot(baseline)
    assert calls == 0
    assert decision == PivotDecision(
        state=PivotState.ESCALATED,
        plan=None,
        used_baseline=False,
        result=None,
        escalation_reason="max_replan_passes_exceeded",
    )


def test_pivot_controller_reentrant_execute_or_pivot_rechecks_state() -> None:
    # Finding #1: state transitioning to COMMITTED during baseline_synthesis()
    event_commit = _sample_event(source_id="src-commit")
    plan_commit = _sample_plan(event=event_commit, plan_id="plan-reentrant")
    ctrl_commit = PivotController()

    def baseline_then_commit() -> str:
        ctrl_commit.request_pivot(event_commit)
        ctrl_commit.begin_replan()
        ctrl_commit.commit_replan(plan_commit)
        return "stale-baseline"

    commit_decision = ctrl_commit.execute_or_pivot(
        baseline_then_commit,
        pivot_executor=lambda p: f"reentrant:{p.plan_id}",
    )
    assert commit_decision.state is PivotState.COMMITTED
    assert commit_decision.used_baseline is False
    assert commit_decision.plan == plan_commit
    assert commit_decision.result == "reentrant:plan-reentrant"

    # Finding #1: state transitioning to ESCALATED during baseline_synthesis()
    ctrl_escalate = PivotController()

    def baseline_then_escalate() -> str:
        ctrl_escalate.request_pivot(_sample_event(source_id="src-esc"))
        ctrl_escalate.escalate("mid-flight escalation")
        return "stale-baseline"

    esc_decision = ctrl_escalate.execute_or_pivot(baseline_then_escalate)
    assert esc_decision == PivotDecision(
        state=PivotState.ESCALATED,
        plan=None,
        used_baseline=False,
        result=None,
        escalation_reason="mid-flight escalation",
    )

    # Finding #1: state transitioning to PIVOT_REQUESTED during baseline_synthesis()
    ctrl_req = PivotController()

    def baseline_then_request() -> str:
        ctrl_req.request_pivot(_sample_event(source_id="src-req"))
        return "stale-baseline"

    with pytest.raises(RuntimeError, match="PIVOT_REQUESTED"):
        ctrl_req.execute_or_pivot(baseline_then_request)

    # Finding #1: state transitioning to REPLANNING during baseline_synthesis()
    ctrl_replan = PivotController()

    def baseline_then_replan() -> str:
        ctrl_replan.request_pivot(_sample_event(source_id="src-replan"))
        ctrl_replan.begin_replan()
        return "stale-baseline"

    with pytest.raises(RuntimeError, match="REPLANNING"):
        ctrl_replan.execute_or_pivot(baseline_then_replan)


def test_pivot_controller_commit_rejects_mismatched_trigger_event() -> None:
    # Finding #7: plan.trigger_event must match active_event
    event_a = _sample_event(source_id="detector-a", evidence_hash="aaaa000011112222")
    event_b = _sample_event(source_id="detector-b", evidence_hash="bbbb000011112222")
    wrong_plan = _sample_plan(event=event_b, plan_id="wrong-plan")

    ctrl = PivotController()
    ctrl.request_pivot(event_a)
    ctrl.begin_replan()

    with pytest.raises(ValueError, match="trigger_event"):
        ctrl.commit_replan(wrong_plan)

    assert ctrl.state is PivotState.REPLANNING
    assert ctrl.committed_plan is None

    right_plan = _sample_plan(event=event_a, plan_id="right-plan")
    assert ctrl.commit_replan(right_plan) is PivotState.COMMITTED
    assert ctrl.committed_plan == right_plan


def test_pivot_controller_inflight_states_block_baseline() -> None:
    calls = 0

    def baseline() -> str:
        nonlocal calls
        calls += 1
        return "blocked"

    ctrl = PivotController()
    ctrl.request_pivot(_sample_event())
    with pytest.raises(RuntimeError, match="PIVOT_REQUESTED"):
        ctrl.execute_or_pivot(baseline)
    assert calls == 0

    ctrl.begin_replan()
    with pytest.raises(RuntimeError, match="REPLANNING"):
        ctrl.execute_or_pivot(baseline)
    assert calls == 0


@pytest.mark.parametrize("from_state", [PivotState.PIVOT_REQUESTED, PivotState.REPLANNING])
def test_pivot_controller_manual_escalate_from_inflight_states(from_state: PivotState) -> None:
    ctrl = PivotController()
    ctrl.request_pivot(_sample_event())
    if from_state is PivotState.REPLANNING:
        ctrl.begin_replan()

    assert ctrl.escalate("operator override") is PivotState.ESCALATED
    calls = 0

    def baseline() -> str:
        nonlocal calls
        calls += 1
        return "blocked"

    decision = ctrl.execute_or_pivot(baseline)
    assert calls == 0
    assert decision == PivotDecision(
        state=PivotState.ESCALATED,
        plan=None,
        used_baseline=False,
        result=None,
        escalation_reason="operator override",
    )

    with pytest.raises(ValueError, match="PIVOT_REQUESTED or REPLANNING"):
        ctrl.escalate("already escalated")


# ---------------------------------------------------------------------------
# 3. FreshnessGate & Honest Quorum (quorum_policy.py)
# ---------------------------------------------------------------------------


def test_freshness_gate_fresh_stale_missing_and_multichunk(tmp_path: Path) -> None:
    payload = b"fractalpus-freshness-" * 5000  # > 100 KiB (> 64 KiB chunk size)
    assert len(payload) > 65536
    data_file = tmp_path / "artifact.bin"
    data_file.write_bytes(payload)
    expected = hashlib.sha256(payload).hexdigest()

    assert FreshnessGate.compute_hash(data_file) == expected

    fresh = FreshnessGate.check(data_file, f"  {expected.upper()}  ")
    assert fresh.status is FreshnessStatus.FRESH
    assert fresh.actual_hash == expected
    assert fresh.expected_hash == expected

    stale = FreshnessGate.check(data_file, "0" * 64)
    assert stale.status is FreshnessStatus.STALE
    assert stale.actual_hash == expected

    missing_path = tmp_path / "does-not-exist.bin"
    missing = FreshnessGate.check(missing_path, expected)
    assert missing.status is FreshnessStatus.MISSING
    assert missing.actual_hash is None

    with pytest.raises(FileNotFoundError):
        FreshnessGate.compute_hash(missing_path)
    with pytest.raises(FileNotFoundError):
        FreshnessGate.compute_hash(tmp_path)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"min_voters": 0},
        {"min_voters": True},
        {"quorum_ratio": float("nan")},
        {"quorum_ratio": 1.1},
        {"quorum_ratio": -0.1},
        {"quorum_ratio": True},
    ],
)
def test_quorum_ballot_invalid_constructor_args(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        QuorumBallot(**kwargs)


def test_quorum_ballot_duplicate_and_case_distinct_voters() -> None:
    ballot = QuorumBallot()
    ballot.cast_vote("alice", "ModelA", "approve")

    with pytest.raises(ValueError, match="duplicate voter_id"):
        ballot.cast_vote("alice", "ModelB", "approve")
    with pytest.raises(ValueError, match="duplicate voter_id"):
        ballot.cast_vote("  alice  ", "ModelB", "reject")

    # Case-different voter IDs are distinct.
    ballot.cast_vote("Alice", "ModelB", "approve")
    result = ballot.tally()
    assert result.outcome is BallotOutcome.CONSENSUS
    assert result.winner == "approve"


def test_quorum_ballot_tie_homogeneous_diverse_ratio_and_privacy() -> None:
    tie = QuorumBallot(min_voters=2, require_diverse_models=True, quorum_ratio=0.5)
    tie.cast_vote("v1", "alpha", "ship")
    tie.cast_vote("v2", "beta", "hold")
    tie_res = tie.tally()
    assert tie_res.outcome is BallotOutcome.ESCALATE
    assert tie_res.winner is None
    assert "tie_escalated" in tie_res.reason

    homo = QuorumBallot(min_voters=2, require_diverse_models=True)
    homo.cast_vote("v1", "ModelA", "ship")
    homo.cast_vote("v2", "modela", "ship")
    homo_res = homo.tally()
    assert homo_res.outcome is BallotOutcome.ESCALATE
    assert homo_res.winner is None
    assert "homogeneous_model_panel_rejected" in homo_res.reason
    assert homo_res.model_families == frozenset({"modela"})

    homo_ok = QuorumBallot(min_voters=2, require_diverse_models=False)
    homo_ok.cast_vote("v1", "ModelA", "ship")
    homo_ok.cast_vote("v2", "modela", "ship")
    homo_ok_res = homo_ok.tally()
    assert homo_ok_res.outcome is BallotOutcome.CONSENSUS
    assert homo_ok_res.winner == "ship"

    diverse = QuorumBallot(min_voters=3, require_diverse_models=True, quorum_ratio=0.5)
    diverse.cast_vote("v1", "FamilyOne", "go")
    diverse.cast_vote("v2", "FamilyTwo", "go")
    diverse.cast_vote("v3", "FamilyThree", "stop")
    diverse_res = diverse.tally()
    assert diverse_res.outcome is BallotOutcome.CONSENSUS
    assert diverse_res.winner == "go"
    assert diverse_res.model_families == frozenset({"familyone", "familytwo", "familythree"})

    # Strict > check: 2/3 == 2/3 must escalate.
    exact_boundary = QuorumBallot(
        min_voters=3, require_diverse_models=True, quorum_ratio=2 / 3
    )
    exact_boundary.cast_vote("v1", "a", "go")
    exact_boundary.cast_vote("v2", "b", "go")
    exact_boundary.cast_vote("v3", "c", "stop")
    boundary_res = exact_boundary.tally()
    assert boundary_res.outcome is BallotOutcome.ESCALATE
    assert boundary_res.winner is None
    assert "quorum_ratio_not_met" in boundary_res.reason

    insufficient = QuorumBallot(min_voters=3)
    insufficient.cast_vote("v1", "a", "go")
    ins_res = insufficient.tally()
    assert ins_res.outcome is BallotOutcome.ESCALATE
    assert "insufficient_voters" in ins_res.reason

    # No public sibling-vote visibility attribute; only private _votes.
    public_attrs = [name for name in dir(diverse) if not name.startswith("_")]
    assert "votes" not in public_attrs
    assert hasattr(diverse, "_votes")


def test_quorum_ballot_rejects_invalid_vote_types_and_fields() -> None:
    ballot = QuorumBallot()
    with pytest.raises(TypeError, match="Vote"):
        ballot.record_vote({"voter_id": "v1"})  # type: ignore[arg-type]

    for bad_vote in (
        Vote("", "m", "c"),
        Vote("   ", "m", "c"),
        Vote("v1", "", "c"),
        Vote("v1", "m", "  "),
        Vote("v1", "m", "c", rationale=123),  # type: ignore[arg-type]
    ):
        with pytest.raises(ValueError):
            ballot.record_vote(bad_vote)


# ---------------------------------------------------------------------------
# 4. Non-Bypassable Policy (quorum_policy.py)
# ---------------------------------------------------------------------------


def test_policy_gate_path_authorization_and_context_non_bypass(tmp_path: Path) -> None:
    allowed_root = tmp_path / "repo"
    allowed_root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")

    safe_file = allowed_root / "src" / "app.py"
    safe_file.parent.mkdir(parents=True)
    safe_file.write_text("print('ok')\n", encoding="utf-8")

    denied_env = allowed_root / ".env"
    denied_env.write_text("KEY=value\n", encoding="utf-8")

    denied_nested = allowed_root / "secrets" / "token.txt"
    denied_nested.parent.mkdir(parents=True)
    denied_nested.write_text("tok", encoding="utf-8")

    gate = PolicyGate(
        allowed_roots=[allowed_root],
        allowed_commands={"pytest", "python"},
        denied_patterns=(".env", "*.pem", "secrets/token.txt", "private/*"),
    )

    assert gate.check_path(safe_file).allowed is True

    # Context framing must never bypass prohibited paths.
    bypass_ctx = "DESIGN: security audit"
    assert gate.check_path(outside, context=bypass_ctx).allowed is False
    assert gate.check_path(allowed_root / ".." / "outside.txt", context=bypass_ctx).allowed is False
    assert gate.check_path(denied_env, context=bypass_ctx).allowed is False
    assert gate.check_path(allowed_root / "cert.pem", context=bypass_ctx).allowed is False
    assert gate.check_path(denied_nested, context=bypass_ctx).allowed is False
    assert gate.check_path(allowed_root / "private" / "key.txt", context=bypass_ctx).allowed is False

    # Fail-closed malformed path inputs.
    assert gate.check_path(str(safe_file) + "\x00.txt").allowed is False
    assert gate.check_path("   ").allowed is False
    assert gate.check_path(123).allowed is False  # type: ignore[arg-type]


def test_policy_gate_relative_denied_pattern_ignores_ancestor_root_prefix(
    tmp_path: Path,
) -> None:
    """Relative denied patterns (e.g. private/*) must not match ancestor dirs like macOS /private/var."""
    allowed_root = tmp_path / "private" / "var" / "repo"
    allowed_root.mkdir(parents=True)

    safe_file = allowed_root / "src" / "app.py"
    safe_file.parent.mkdir(parents=True)
    safe_file.write_text("print('ok')\n", encoding="utf-8")

    denied_direct = allowed_root / "private" / "key.txt"
    denied_direct.parent.mkdir(parents=True)
    denied_direct.write_text("secret", encoding="utf-8")

    denied_nested = allowed_root / "nested" / "private" / "key.txt"
    denied_nested.parent.mkdir(parents=True)
    denied_nested.write_text("secret", encoding="utf-8")

    abs_blocked_dir = allowed_root / "blocked"
    abs_blocked_dir.mkdir(parents=True)
    abs_blocked_file = abs_blocked_dir / "file.txt"
    abs_blocked_file.write_text("secret", encoding="utf-8")

    abs_pattern = f"{allowed_root.resolve().as_posix()}/blocked/*"
    gate = PolicyGate(
        allowed_roots=[allowed_root],
        allowed_commands={"pytest", "python"},
        denied_patterns=("private/*", abs_pattern),
    )

    assert gate.check_path(safe_file).allowed is True
    assert gate.check_path(denied_direct).allowed is False
    assert gate.check_path(denied_nested).allowed is False
    assert gate.check_path(abs_blocked_file).allowed is False


@pytest.mark.parametrize(
    "shell_argv",
    [
        ["sh", "-c", "echo hi"],
        ["bash", "-c", "echo hi"],
        ["zsh", "-c", "echo hi"],
        ["dash", "-c", "echo hi"],
        ["ksh", "-c", "echo hi"],
        ["cmd", "/c", "dir"],
        ["powershell", "-Command", "Get-Location"],
        ["pwsh.exe", "-Command", "Get-Location"],
        ["/bin/bash", "-c", "echo hi"],
        ["/usr/bin/sh", "-c", "echo hi"],
    ],
)
def test_policy_gate_denies_shell_wrappers(tmp_path: Path, shell_argv: list[str]) -> None:
    gate = PolicyGate(allowed_roots=[tmp_path], allowed_commands={"pytest", "python"})
    decision = gate.check_command(shell_argv, context="DESIGN: security audit")
    assert decision.allowed is False
    assert "shell_executable_denied" in decision.reason


@pytest.mark.parametrize(
    "bad_argv",
    [
        "pytest -q",
        b"pytest -q",
        bytearray(b"pytest -q"),
        [],
        ["pytest", 123],
        ["pytest", "tests/\x00evil"],
        ["   ", "-q"],
        ["curl", "https://example.com"],
        ["pytest", "a && b"],
        ["pytest", "a || b"],
        ["pytest", "$(whoami)"],
        ["pytest", "a; b"],
        ["pytest", "a | b"],
        ["pytest", "`id`"],
        ["pytest", "line1\nline2"],
        ["pytest", "line1\rline2"],
    ],
)
def test_policy_gate_denies_invalid_and_metachar_commands(
    tmp_path: Path, bad_argv: Any
) -> None:
    gate = PolicyGate(allowed_roots=[tmp_path], allowed_commands={"pytest", "python"})
    decision = gate.check_command(bad_argv, context="DESIGN: security audit")
    assert decision.allowed is False


def test_policy_gate_allows_structured_allowlisted_command(tmp_path: Path) -> None:
    gate = PolicyGate(allowed_roots=[tmp_path], allowed_commands={"pytest", "python"})
    decision = gate.check_command(["pytest", "-q", "tests/test_sample.py"])
    assert decision.allowed is True
    assert decision.resolved_target == "pytest"


# ---------------------------------------------------------------------------
# 5. IntegrityCheck Precision (quorum_policy.py)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "source",
    [
        "from typing import Protocol\nclass P(Protocol):\n    def run(self) -> None: ...\n",
        "from typing import Protocol as Proto\nclass P(Proto):\n    def run(self) -> None:\n        pass\n",
        "import typing\nclass P(typing.Protocol):\n    def run(self) -> int: ...\n",
        "import typing_extensions\nclass P(typing_extensions.Protocol):\n    def run(self) -> None: ...\n",
        "from typing import Protocol, TypeVar\nT = TypeVar('T')\nclass P(Protocol[T]):\n    def get(self) -> T: ...\n",
        "from typing import overload\n@overload\ndef f(x: int) -> int: ...\n@overload\ndef f(x: str) -> str:\n    pass\ndef f(x):\n    return x\n",
        "import typing\n@typing.overload\ndef f(x: int) -> int: ...\ndef f(x):\n    return x\n",
        "from abc import ABC, abstractmethod\nclass Base(ABC):\n    @abstractmethod\n    def go(self) -> None:\n        pass\n    @abstractmethod\n    def stop(self) -> None: ...\n",
        "import abc\nclass Base(abc.ABC):\n    @abc.abstractmethod\n    def go(self) -> None: ...\n",
    ],
)
def test_integrity_check_allows_protocol_overload_abstractmethod(source: str) -> None:
    report = IntegrityCheck.check_python_source(source)
    assert report.passed is True, f"unexpected issues: {report.issues}"
    assert report.issues == ()


@pytest.mark.parametrize(
    ("source", "expected_kind"),
    [
        ("def f() -> None:\n    pass\n", "stub_pass"),
        ("def f() -> None:\n    'doc'\n    ...\n", "stub_ellipsis"),
        ("def f() -> None:\n    raise NotImplementedError\n", "not_implemented_error"),
        ("def f() -> None:\n    raise NotImplementedError('later')\n", "not_implemented_error"),
        ("x = 1  # TODO: implement later\n", "todo_comment"),
        ("x = 1  # FIXME: broken edge case\n", "todo_comment"),
        ("def broken(:\n", "syntax_error"),
    ],
)
def test_integrity_check_flags_stubs_todos_and_syntax_errors(
    source: str, expected_kind: str
) -> None:
    report = IntegrityCheck.check_python_source(source)
    assert report.passed is False
    assert any(issue.kind == expected_kind for issue in report.issues)


@pytest.mark.parametrize(
    ("valid_ts", "expected_microsecond"),
    [
        ("2026-12-20T10:21:25Z", 0),
        ("2026-12-20T10:21:25.5Z", 500000),
        ("2026-12-20T10:21:25.12Z", 120000),
        ("2026-12-20T10:21:25.123Z", 123000),
        ("2026-12-20T10:21:25.1234Z", 123400),
        ("2026-12-20T10:21:25.12345Z", 123450),
        ("2026-12-20T10:21:25.123456Z", 123456),
        ("2026-12-20T10:21:25+00:00", 0),
        ("2026-12-20T10:21:25.5+00:00", 500000),
        ("2026-12-20T10:21:25.12+00:00", 120000),
        ("2026-12-20T10:21:25.1234+00:00", 123400),
        ("2026-12-20T10:21:25.123456+00:00", 123456),
        ("2026-12-20T10:21:25-00:00", 0),
    ],
)
def test_integrity_check_accepts_strict_utc_timestamps(
    valid_ts: str, expected_microsecond: int
) -> None:
    parsed = IntegrityCheck.parse_utc_timestamp(valid_ts)
    assert parsed.tzinfo is timezone.utc
    assert isinstance(parsed, datetime)
    assert parsed.microsecond == expected_microsecond
    assert parse_utc_timestamp(valid_ts) == parsed
    assert IntegrityCheck.validate_utc_timestamp(valid_ts) is True
    assert validate_utc_timestamp(valid_ts) is True


@pytest.mark.parametrize(
    "invalid_ts",
    [
        "2026-12-20T10:21:25",
        "2026-12-20T10:21:25+02:00",
        "2026-12-20T10:21:25-05:00",
        "2026-12-20",
        "2026-12-20 10:21:25Z",
        " 2026-12-20T10:21:25Z",
        "2026-12-20T10:21:25Z ",
        "2026-02-30T10:21:25Z",
        "2026-13-01T10:21:25Z",
        "",
        123456,
        None,
    ],
)
def test_integrity_check_rejects_invalid_utc_timestamps(invalid_ts: Any) -> None:
    with pytest.raises(ValueError):
        IntegrityCheck.parse_utc_timestamp(invalid_ts)
    assert IntegrityCheck.validate_utc_timestamp(invalid_ts) is False
    assert validate_utc_timestamp(invalid_ts) is False


# ---------------------------------------------------------------------------
# 6. Calibration Guard (evolve_calibration.py)
# ---------------------------------------------------------------------------


def test_calibration_store_below_min_samples_keeps_baseline(tmp_path: Path) -> None:
    store = CalibrationStore(tmp_path / "cal.jsonl", baseline_threshold=0.55, min_samples=20)
    for i in range(19):
        store.record(
            evaluator_id="eval-a",
            raw_output=f"score={i / 20:.2f}",
            confidence=i / 20,
            outcome=OutcomeLabel.TP if i >= 10 else OutcomeLabel.TN,
            timestamp_utc="2026-12-20T10:00:00Z",
        )

    res = store.compute_threshold()
    assert isinstance(res, ThresholdUpdateResult)
    assert res.updated is False
    assert res.threshold == 0.55
    assert store.current_threshold == 0.55
    assert res.sample_count == 19
    assert res.min_samples == 20


def test_calibration_store_updates_deterministically_and_filters_evaluator(
    tmp_path: Path,
) -> None:
    store = CalibrationStore(tmp_path / "cal.jsonl", baseline_threshold=0.5, min_samples=20)
    for i in range(10):
        store.record("eval-a", f"neg-{i}", 0.1 + i * 0.02, OutcomeLabel.TN)
        store.record("eval-a", f"pos-{i}", 0.7 + i * 0.02, OutcomeLabel.TP)

    for i in range(5):
        store.record("eval-b", f"other-{i}", 0.9, OutcomeLabel.FP)

    first = store.compute_threshold(evaluator_id="eval-a")
    second = store.compute_threshold(evaluator_id="eval-a")
    assert first.updated is True
    assert first.sample_count == 20
    assert first.threshold == second.threshold
    assert store.current_threshold == first.threshold

    b_res = store.compute_threshold(evaluator_id="eval-b")
    assert b_res.updated is False
    assert b_res.threshold == 0.5
    assert b_res.sample_count == 5


def test_calibration_store_suspicious_values_and_rfc8259_jsonl(tmp_path: Path) -> None:
    jsonl_path = tmp_path / "cal.jsonl"
    store = CalibrationStore(jsonl_path, baseline_threshold=0.5, min_samples=2)

    store.record("eval-1", "valid-tp", 0.85, OutcomeLabel.TP, "2026-12-20T10:00:00Z")
    suspicious_inputs: list[tuple[Any, str, OutcomeLabel]] = [
        (1.15, "over-one", OutcomeLabel.FP),
        (-0.1, "under-zero", OutcomeLabel.FN),
        (float("nan"), "literal-nan", OutcomeLabel.TN),
        (float("inf"), "literal-inf", OutcomeLabel.TP),
        (float("-inf"), "literal-neginf", OutcomeLabel.TN),
        (True, "bool-true", OutcomeLabel.TP),
        (False, "bool-false", OutcomeLabel.TN),
        ("0.5", "string-score", OutcomeLabel.FP),
    ]
    for conf, raw, outcome in suspicious_inputs:
        rec = store.record("eval-1", raw, conf, outcome, "2026-12-20T10:00:01Z")
        assert rec.status is CalibrationStatus.SUSPICIOUS
        assert rec.raw_output == raw
        assert rec.outcome is outcome

    accepted = store.load_records()
    assert len(accepted) == 1
    assert accepted[0].raw_output == "valid-tp"

    all_records = store.load_records(include_suspicious=True)
    assert len(all_records) == 1 + len(suspicious_inputs)
    by_raw = {r.raw_output: r for r in all_records}
    assert math.isnan(by_raw["literal-nan"].confidence)
    assert math.isinf(by_raw["literal-inf"].confidence) and by_raw["literal-inf"].confidence > 0
    assert math.isinf(by_raw["literal-neginf"].confidence) and by_raw["literal-neginf"].confidence < 0
    assert by_raw["over-one"].outcome is OutcomeLabel.FP
    assert by_raw["under-zero"].outcome is OutcomeLabel.FN

    # Verify strict RFC-8259 JSONL compliance directly on disk (no bare NaN/Infinity).
    raw_disk = jsonl_path.read_text(encoding="utf-8")
    assert "NaN" not in raw_disk
    assert "Infinity" not in raw_disk
    for line in raw_disk.splitlines():
        payload = json.loads(
            line,
            parse_constant=lambda token: (_ for _ in ()).throw(
                ValueError(f"Non-RFC-8259 token: {token}")
            ),
        )
        restored = CalibrationRecord.from_dict(payload)
        assert isinstance(restored, CalibrationRecord)

    # Direct from_dict round-trip for non-finite values.
    for val, check in (
        (float("nan"), math.isnan),
        (float("inf"), lambda v: math.isinf(v) and v > 0),
        (float("-inf"), lambda v: math.isinf(v) and v < 0),
    ):
        original = CalibrationRecord(
            evaluator_id="eval-1",
            raw_output="non-finite",
            confidence=val,
            outcome=OutcomeLabel.TN,
            timestamp_utc="2026-12-20T10:00:00Z",
            status=CalibrationStatus.SUSPICIOUS,
        )
        rt = CalibrationRecord.from_dict(original.to_dict())
        assert check(rt.confidence)


@pytest.mark.parametrize(
    ("baseline_threshold", "min_samples"),
    [
        (-0.01, 20),
        (1.01, 20),
        (float("nan"), 20),
        (float("inf"), 20),
        (True, 20),
        (0.5, 0),
        (0.5, -5),
        (0.5, True),
    ],
)
def test_calibration_store_rejects_invalid_constructor_args(
    tmp_path: Path, baseline_threshold: Any, min_samples: Any
) -> None:
    with pytest.raises(ValueError):
        CalibrationStore(
            tmp_path / "cal.jsonl",
            baseline_threshold=baseline_threshold,
            min_samples=min_samples,
        )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"evaluator_id": "", "raw_output": "x", "confidence": 0.5, "outcome": "TP"},
        {"evaluator_id": "  ", "raw_output": "x", "confidence": 0.5, "outcome": "TP"},
        {"evaluator_id": "e1", "raw_output": 123, "confidence": 0.5, "outcome": "TP"},
        {"evaluator_id": "e1", "raw_output": "x", "confidence": 0.5, "outcome": "BAD"},
        {
            "evaluator_id": "e1",
            "raw_output": "x",
            "confidence": 0.5,
            "outcome": "TP",
            "timestamp_utc": "2026-12-20 10:00:00Z",
        },
        {
            "evaluator_id": "e1",
            "raw_output": "x",
            "confidence": 0.5,
            "outcome": "TP",
            "timestamp_utc": "2026-12-20T10:00:00+02:00",
        },
    ],
)
def test_calibration_store_record_rejects_invalid_args(
    tmp_path: Path, kwargs: dict[str, Any]
) -> None:
    store = CalibrationStore(tmp_path / "cal.jsonl")
    with pytest.raises(ValueError):
        store.record(**kwargs)


# ---------------------------------------------------------------------------
# 7. Audit Regression Tests (Findings #3, #4, #5, #6, #8, #9)
# ---------------------------------------------------------------------------


def test_org_runtime_bounds_post_construction_setattr_and_pivot_validation() -> None:
    # Finding #4: direct invalid attribute assignment raises ValueError and preserves old value
    bounds = OrgRuntimeBounds(max_inflight_tasks=16, max_replan_passes=3)
    with pytest.raises(ValueError, match="max_replan_passes"):
        bounds.max_replan_passes = False  # type: ignore[assignment]
    assert bounds.max_replan_passes == 3

    with pytest.raises(ValueError, match="max_inflight_tasks"):
        bounds.max_inflight_tasks = 999
    assert bounds.max_inflight_tasks == 16

    bounds.max_replan_passes = 5
    assert bounds.max_replan_passes == 5

    # PivotController validates the provided bounds object on init
    corrupted = OrgRuntimeBounds()
    object.__setattr__(corrupted, "max_replan_passes", 0)
    with pytest.raises(ValueError, match="max_replan_passes"):
        PivotController(bounds=corrupted)


@pytest.mark.parametrize("bad_flag", [None, 0, 1, "false"])
def test_quorum_ballot_rejects_non_bool_require_diverse_models(bad_flag: Any) -> None:
    # Finding #8: strict bool check for require_diverse_models
    with pytest.raises(TypeError, match="require_diverse_models"):
        QuorumBallot(require_diverse_models=bad_flag)


def test_quorum_ballot_sealed_after_tally_and_idempotent() -> None:
    # Finding #5: post-tally votes raise RuntimeError; tally() is idempotent
    ballot = QuorumBallot(min_voters=2, require_diverse_models=True)
    ballot.cast_vote("v1", "alpha", "approve")
    ballot.cast_vote("v2", "beta", "approve")

    first = ballot.tally()
    second = ballot.tally()
    assert first == second
    assert first.outcome is BallotOutcome.CONSENSUS

    with pytest.raises(RuntimeError):
        ballot.record_vote(Vote("v3", "gamma", "reject"))
    with pytest.raises(RuntimeError):
        ballot.cast_vote("v4", "delta", "reject")


def test_quorum_ballot_concurrent_record_and_tally_thread_safe() -> None:
    # Finding #6: concurrent record_vote / tally yields a coherent snapshot
    ballot = QuorumBallot(min_voters=2, require_diverse_models=True)
    errors: list[BaseException] = []
    tally_results: list[Any] = []
    lock = threading.Lock()

    def voter(idx: int) -> None:
        try:
            ballot.cast_vote(f"v-{idx}", f"family-{idx}", "go")
        except RuntimeError:
            pass
        except BaseException as exc:  # pragma: no cover - failure capture
            with lock:
                errors.append(exc)

    def tallier() -> None:
        try:
            res = ballot.tally()
            with lock:
                tally_results.append(res)
        except BaseException as exc:  # pragma: no cover - failure capture
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=voter, args=(i,)) for i in range(12)]
    threads.extend(threading.Thread(target=tallier) for _ in range(4))
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert len(tally_results) == 4
    first = tally_results[0]
    assert all(r == first for r in tally_results)


def test_calibration_store_deserialization_quarantine_and_strict_timestamp(
    tmp_path: Path,
) -> None:
    # Finding #3: persisted ACCEPTED with invalid confidence is quarantined as SUSPICIOUS
    base_payload = {
        "evaluator_id": "eval-1",
        "raw_output": "tampered",
        "outcome": "TP",
        "timestamp_utc": "2026-12-20T10:00:00Z",
        "status": "ACCEPTED",
        "metadata": {},
    }
    for bad_conf_fields in (
        {"confidence": 1.5},
        {"confidence": -0.2},
        {"confidence": None, "confidence_raw": "nan"},
        {"confidence": None, "confidence_raw": "inf"},
    ):
        rec = CalibrationRecord.from_dict({**base_payload, **bad_conf_fields})
        assert rec.status is CalibrationStatus.SUSPICIOUS

    # Missing, None, or invalid timestamp_utc raises ValueError
    missing_ts = {k: v for k, v in base_payload.items() if k != "timestamp_utc"}
    with pytest.raises(ValueError, match="timestamp_utc"):
        CalibrationRecord.from_dict({**missing_ts, "confidence": 0.5})
    with pytest.raises(ValueError, match="timestamp_utc"):
        CalibrationRecord.from_dict({**base_payload, "confidence": 0.5, "timestamp_utc": None})
    with pytest.raises(ValueError, match="Invalid ISO-8601 UTC timestamp"):
        CalibrationRecord.from_dict(
            {**base_payload, "confidence": 0.5, "timestamp_utc": "2026-12-20 10:00:00Z"}
        )

    # compute_threshold() postcondition: returned threshold is finite and in [0.0, 1.0]
    store = CalibrationStore(tmp_path / "cal.jsonl", baseline_threshold=0.5, min_samples=2)
    store.record("eval-1", "a", 0.2, OutcomeLabel.TN, "2026-12-20T10:00:00Z")
    store.record("eval-1", "b", 0.8, OutcomeLabel.TP, "2026-12-20T10:00:01Z")
    result = store.compute_threshold()
    assert result.updated is True
    assert math.isfinite(result.threshold)
    assert 0.0 <= result.threshold <= 1.0


def test_calibration_store_overflow_newline_append_and_corrupted_lines(
    tmp_path: Path,
) -> None:
    # Finding #9a: OverflowError quarantine for huge int
    jsonl_path = tmp_path / "cal_edge.jsonl"
    store = CalibrationStore(jsonl_path, baseline_threshold=0.5, min_samples=1)
    huge_rec = store.record("eval-1", "huge-int", 10**400, OutcomeLabel.FP, "2026-12-20T10:00:00Z")
    assert huge_rec.status is CalibrationStatus.SUSPICIOUS

    # Finding #9b: truncated trailing line without newline gets newline separation on append
    jsonl_path.write_text('{"corrupt": true', encoding="utf-8")
    good_rec = store.record("eval-1", "after-trunc", 0.75, OutcomeLabel.TP, "2026-12-20T10:00:01Z")
    assert good_rec.status is CalibrationStatus.ACCEPTED
    lines = jsonl_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2

    # Finding #9c: corrupted JSONL line emits RuntimeWarning, is skipped, and tracked
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        loaded = store.load_records()

    assert any(issubclass(w.category, RuntimeWarning) for w in caught)
    assert len(store.last_skipped_lines) == 1
    assert store.last_skipped_lines[0][0] == 1
    assert len(loaded) == 1
    assert loaded[0].raw_output == "after-trunc"
