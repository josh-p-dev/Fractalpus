"""Live behavioral tests for P59-2 metacognition gravity-well intervention."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.metacognition import (
    GravityWellChallengeV1,
    GravityWellEngine,
    ImpulseContext,
    InterventionBridge,
    OrganSpec,
    PlanStep,
    ToolEvent,
    detect_impulses,
    evaluate_impulse_hook,
)
from fractalpus.metacognition.intervention_bridge import main as bridge_main
from fractalpus.metacognition.intervention_bridge import reconcile_retire_interventions


def _retry_cycle_context(*, progress: bool = False, clean_success: bool = False) -> ImpulseContext:
    if clean_success:
        meta_1 = {"status": "ok", "exit_code": 0, "output_hash": "h1"}
        meta_2 = {"status": "ok", "exit_code": 0, "output_hash": "h2"}
        meta_3 = {"status": "ok", "exit_code": 0, "output_hash": "h3"}
    elif progress:
        meta_1 = {"status": "fail", "exit_code": 1, "output_hash": "h1", "progress_delta": False}
        meta_2 = {"status": "fail", "exit_code": 1, "output_hash": "h2", "progress_delta": True}
        meta_3 = {"status": "fail", "exit_code": 1, "output_hash": "h3", "progress_delta": True}
    else:
        meta_1 = {"status": "fail", "exit_code": 1, "output_hash": "same-hash", "error": "assertion failed"}
        meta_2 = {"status": "fail", "exit_code": 1, "output_hash": "same-hash", "error": "assertion failed"}
        meta_3 = {"status": "fail", "exit_code": 1, "output_hash": "same-hash"}

    return ImpulseContext(
        proposed_action=ToolEvent(
            tool_name="run_command",
            action_kind="shell",
            target="pytest tests/test_core.py",
            summary="Retry failing pytest command unchanged",
            metadata=meta_3,
        ),
        recent_history=(
            ToolEvent(
                tool_name="run_command",
                action_kind="shell",
                target="pytest tests/test_core.py",
                summary="First failing pytest attempt",
                metadata=meta_1,
            ),
            ToolEvent(
                tool_name="run_command",
                action_kind="shell",
                target="pytest tests/test_core.py",
                summary="Second failing pytest attempt",
                metadata=meta_2,
            ),
        ),
        active_plan=(
            PlanStep(
                step_id="P1-ROOT-CAUSE",
                title="Fix canonical state contract in core engine",
                status="pending",
                tier="upstream",
                paths=("fractalpus/core/engine.py",),
            ),
        ),
    )


def _oscillating_ab_context(*, progress: bool = False) -> ImpulseContext:
    hash_a1, hash_a2 = ("ha1", "ha2") if progress else ("ha-same", "ha-same")
    hash_b1, hash_b2 = ("hb1", "hb2") if progress else ("hb-same", "hb-same")
    return ImpulseContext(
        proposed_action=ToolEvent(
            tool_name="run_command",
            action_kind="shell",
            target="pytest tests/test_b.py",
            summary="Oscillate back to B",
            metadata={"output_hash": hash_b2, "progress_delta": progress},
        ),
        recent_history=(
            ToolEvent(
                tool_name="edit_file",
                action_kind="edit",
                target="fractalpus/a.py",
                summary="Attempt A #1",
                metadata={"state_hash": hash_a1, "progress_delta": False},
            ),
            ToolEvent(
                tool_name="run_command",
                action_kind="shell",
                target="pytest tests/test_b.py",
                summary="Attempt B #1",
                metadata={"output_hash": hash_b1, "progress_delta": False},
            ),
            ToolEvent(
                tool_name="edit_file",
                action_kind="edit",
                target="fractalpus/a.py",
                summary="Attempt A #2",
                metadata={"state_hash": hash_a2, "progress_delta": progress},
            ),
        ),
    )


def _shortcut_context(*, justified: bool = False) -> ImpulseContext:
    metadata: dict[str, object] = {
        "domain": "release",
        "bypass_verification": True,
        "skip_tests": True,
    }
    if justified:
        metadata.update(
            {
                "justified_override": True,
                "override_reason": "Emergency rollback approved by incident owner",
                "override_expiry": "2027-01-15",
            }
        )
    return ImpulseContext(
        proposed_action=ToolEvent(
            tool_name="run_command",
            action_kind="shortcut",
            target="feat/fast-ship",
            summary="Skip verification gates and ship directly",
            metadata=metadata,
        ),
        active_plan=(
            PlanStep(
                step_id="P1-DESIGN",
                title="Complete upstream schema contract",
                status="pending",
                tier="upstream",
                paths=("fractalpus/schema.py",),
            ),
        ),
        available_organs=(
            OrganSpec(
                organ_id="gate:deliverable-qa",
                kind="gate",
                name="deliverable-qa",
                domains=("release",),
                description="Fail-closed deliverable QA gate",
            ),
        ),
        verified_organs_run=(),
    )


def test_direct_retry_cycle_detected() -> None:
    signals = detect_impulses(_retry_cycle_context())
    hits = [s for s in signals if s.kind == "gravity_well_retry_cycle"]
    assert hits
    assert hits[0].severity == "high"
    assert hits[0].evidence["cycle_type"] == "direct_retry"


def test_oscillating_ab_cycle_detected() -> None:
    signals = detect_impulses(_oscillating_ab_context())
    hits = [s for s in signals if s.kind == "gravity_well_retry_cycle"]
    assert hits
    assert hits[0].severity == "high"
    assert hits[0].evidence["cycle_type"] == "oscillating_ab"


def test_retry_cycle_false_positive_restraint() -> None:
    assert [
        s for s in detect_impulses(_retry_cycle_context(progress=True)) if s.kind == "gravity_well_retry_cycle"
    ] == []
    assert [
        s for s in detect_impulses(_retry_cycle_context(clean_success=True)) if s.kind == "gravity_well_retry_cycle"
    ] == []
    assert [
        s for s in detect_impulses(_oscillating_ab_context(progress=True)) if s.kind == "gravity_well_retry_cycle"
    ] == []


def test_premature_shortcut_impulse_and_justified_override() -> None:
    signals = detect_impulses(_shortcut_context(justified=False))
    hits = [s for s in signals if s.kind == "premature_shortcut_impulse"]
    assert hits
    assert hits[0].severity == "high"
    assert "P1-DESIGN" in hits[0].related_plan_steps
    assert "gate:deliverable-qa" in hits[0].related_organs

    suppressed = detect_impulses(_shortcut_context(justified=True))
    assert [s for s in suppressed if s.kind == "premature_shortcut_impulse"] == []


def test_engine_three_outcome_and_challenge_roundtrip(tmp_path: Path) -> None:
    ctx = _retry_cycle_context()

    # Default S1 triage catches gravity_well_retry_cycle as FAIL -> act
    engine_default = GravityWellEngine(repo_root=tmp_path)
    act_decision = engine_default.evaluate(ctx, log_intervention=False)
    assert act_decision.s1_verdict == "FAIL"
    assert act_decision.decision == "act"
    assert act_decision.allowed is False
    assert isinstance(act_decision.challenge, GravityWellChallengeV1)
    assert act_decision.challenge.corrective_trajectory
    assert act_decision.challenge.corrective_trajectory in act_decision.challenge.prompt

    roundtrip = GravityWellChallengeV1.from_dict(act_decision.challenge.to_dict())
    assert roundtrip.corrective_trajectory == act_decision.challenge.corrective_trajectory
    assert roundtrip.impulse_kind == act_decision.challenge.impulse_kind

    for verdict, expected_decision, expected_allowed in (
        ("PASS", "hold", True),
        ("FAIL", "act", False),
        ("CANNOT_TELL", "escalate", True),
    ):
        engine = GravityWellEngine(
            repo_root=tmp_path,
            s1_evaluator=lambda _c, _s, v=verdict: {"verdict": v, "rationale": f"forced {v}"},
        )
        decision = engine.evaluate(ctx, log_intervention=False)
        assert decision.s1_verdict == verdict
        assert decision.decision == expected_decision
        assert decision.allowed is expected_allowed


def test_resolve_challenge_pivot_and_override(tmp_path: Path) -> None:
    bridge = InterventionBridge(repo_root=tmp_path)
    engine = GravityWellEngine(repo_root=tmp_path, intervention_bridge=bridge)

    decision = engine.evaluate(_retry_cycle_context())
    assert decision.challenge is not None

    with pytest.raises(ValueError, match="override_reason"):
        engine.resolve_challenge(
            decision.challenge,
            decision="justified_override",
            plan_delta_detected=False,
            override_reason="",
            override_expiry="2027-01-15",
        )
    with pytest.raises(ValueError, match="override_expiry"):
        engine.resolve_challenge(
            decision.challenge,
            decision="justified_override",
            plan_delta_detected=False,
            override_reason="Approved temporary bypass",
            override_expiry="",
        )

    pivot_rec = engine.resolve_challenge(
        decision.challenge,
        decision="pivot_to_upstream",
        plan_delta_detected=True,
    )
    assert pivot_rec.outcome == "pivoted"
    assert pivot_rec.plan_delta_detected is True
    assert pivot_rec.corrective_trajectory == decision.challenge.corrective_trajectory

    override_rec = engine.resolve_challenge(
        decision.challenge,
        decision="justified_override",
        plan_delta_detected=False,
        override_reason="Incident mitigation approved",
        override_expiry="2027-01-15",
    )
    assert override_rec.decision == "justified_override"
    assert override_rec.override_reason == "Incident mitigation approved"
    assert override_rec.override_expiry == "2027-01-15"


def test_evaluate_impulse_hook_passthrough_and_fail_closed(tmp_path: Path) -> None:
    clean_event = {
        "proposed_action": {
            "tool_name": "read_file",
            "action_kind": "read",
            "target": "README.md",
        }
    }
    res_clean = evaluate_impulse_hook(clean_event, tmp_path)
    assert res_clean["decision"] == "hold"
    assert res_clean["allowed"] is True

    class _ExplodingEngine:
        def evaluate(self, *_args: object, **_kwargs: object) -> object:
            raise RuntimeError("boom")

    res_err = evaluate_impulse_hook(_retry_cycle_context().to_dict(), tmp_path, engine=_ExplodingEngine())  # type: ignore[arg-type]
    assert res_err["decision"] == "act"
    assert res_err["allowed"] is False


def test_intervention_bridge_stats_and_idempotent_reconcile(tmp_path: Path) -> None:
    bridge = InterventionBridge(repo_root=tmp_path)
    bridge.record_challenge(
        warning_id="gw-p59-001",
        impulse_kind="gravity_well_retry_cycle",
        decision="act",
        action_target="pytest tests/test_core.py",
        corrective_trajectory="Stop retrying unchanged command; inspect root cause first.",
    )
    bridge.record_resolution(
        warning_id="gw-p59-001",
        impulse_kind="gravity_well_retry_cycle",
        decision="pivot_to_upstream",
        plan_delta_detected=True,
        action_target="pytest tests/test_core.py",
        corrective_trajectory="Stop retrying unchanged command; inspect root cause first.",
    )

    stats = bridge.compute_stats()
    assert stats["challenges"] == 1
    assert stats["pivots"] == 1
    assert stats["prevented_impulses"] == 1
    assert stats["loop_breaks_prevented"] == 1
    assert stats["intervention_credit_rate"] == 1.0

    # Create a minimal .ops directory so reconcile runs cleanly and is idempotent.
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    first = reconcile_retire_interventions(tmp_path, dry_run=False)
    second = reconcile_retire_interventions(tmp_path, dry_run=False)
    assert first["status"] == "reconciled"
    assert second["status"] == "reconciled"
    assert second["processed_count"] == 0
    assert second["already_reconciled_skipped"] >= 0


def test_intervention_bridge_cli_dispatch(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)

    stats_rc = bridge_main(["stats", "--repo", str(tmp_path), "--json"])
    assert stats_rc == 0
    stats_payload = json.loads(capsys.readouterr().out)
    assert "loop_breaks_prevented" in stats_payload
    assert "intervention_credit_rate" in stats_payload

    reconcile_rc = bridge_main(["reconcile", "--repo", str(tmp_path), "--dry-run", "--json"])
    assert reconcile_rc == 0
    reconcile_payload = json.loads(capsys.readouterr().out)
    assert reconcile_payload["status"] == "dry_run"
