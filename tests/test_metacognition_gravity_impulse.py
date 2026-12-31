"""Behavioral tests for metacognition gravity-well loop detection and impulse sensor."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from fractalpus.metacognition.gravity_well import (
    GravityWellChallengeV1,
    GravityWellEngine,
    _normalize_s1_verdict,
    evaluate_impulse_hook,
)
from fractalpus.metacognition.impulse_sensor import (
    ImpulseContext,
    OrganSpec,
    PlanStep,
    StandingOrder,
    ToolEvent,
    detect_impulses,
)


def test_direct_retry_cycle_triggers_on_stagnation_or_failure() -> None:
    evt = ToolEvent(
        tool_name="run_command",
        target="pytest tests/app.py",
        action_kind="shell",
        metadata={"exit_code": 1, "output_hash": "same-hash"},
    )
    ctx = ImpulseContext(proposed_action=evt, recent_history=(evt, evt))
    signals = detect_impulses(ctx)
    kinds = {s.kind for s in signals}
    assert "gravity_well_retry_cycle" in kinds
    cycle_sig = next(s for s in signals if s.kind == "gravity_well_retry_cycle")
    assert cycle_sig.severity == "high"
    assert cycle_sig.evidence["cycle_type"] == "direct_retry"


def test_oscillating_ab_cycle_triggers() -> None:
    a = ToolEvent(tool_name="edit_file", target="src/a.py", action_kind="edit", metadata={"state_hash": "h1"})
    b = ToolEvent(tool_name="run_command", target="pytest tests/a.py", action_kind="shell", metadata={"output_hash": "o1"})
    ctx = ImpulseContext(proposed_action=b, recent_history=(a, b, a))
    signals = detect_impulses(ctx)
    kinds = {s.kind for s in signals}
    assert "gravity_well_retry_cycle" in kinds
    cycle_sig = next(s for s in signals if s.kind == "gravity_well_retry_cycle")
    assert cycle_sig.evidence["cycle_type"] == "oscillating_ab"


def test_healthy_iterative_progress_does_not_false_alarm() -> None:
    h1 = ToolEvent(
        tool_name="run_command",
        target="pytest tests/app.py",
        action_kind="shell",
        metadata={"exit_code": 1, "output_hash": "hash-1"},
    )
    h2 = ToolEvent(
        tool_name="run_command",
        target="pytest tests/app.py",
        action_kind="shell",
        metadata={"exit_code": 1, "output_hash": "hash-2"},
    )
    curr = ToolEvent(
        tool_name="run_command",
        target="pytest tests/app.py",
        action_kind="shell",
        metadata={"exit_code": 0, "output_hash": "hash-3", "progress_delta": 1},
    )
    ctx = ImpulseContext(proposed_action=curr, recent_history=(h1, h2))
    signals = detect_impulses(ctx)
    assert "gravity_well_retry_cycle" not in {s.kind for s in signals}


def test_fail_closed_on_malformed_inputs() -> None:
    with pytest.raises(TypeError, match="mapping"):
        ToolEvent.from_mapping("not-a-mapping")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="mapping"):
        ImpulseContext.from_mapping(["bad"])  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="ImpulseContext"):
        detect_impulses({"bad": True})  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="mapping"):
        GravityWellChallengeV1.from_dict("bad")  # type: ignore[arg-type]

    hook_res = evaluate_impulse_hook("corrupt-event")  # type: ignore[arg-type]
    assert hook_res["allowed"] is False
    assert hook_res["decision"] == "act"
    assert hook_res["s1_verdict"] == "FAIL"


def test_repeated_symptom_edit_standing_order_unverified_delivery_and_shortcut() -> None:
    # repeated_symptom_edit
    edit_evt = ToolEvent(tool_name="edit_file", target="src/ui/view.py", action_kind="edit")
    ctx_edit = ImpulseContext(
        proposed_action=edit_evt,
        recent_history=(edit_evt,),
        active_plan=(PlanStep(step_id="plan-1", title="Fix schema", status="pending", tier="upstream", paths=("src/schema.py",)),),
    )
    assert "repeated_symptom_edit" in {s.kind for s in detect_impulses(ctx_edit)}

    # standing_order_tension
    ctx_so = ImpulseContext(
        proposed_action=ToolEvent(tool_name="edit_file", target="secrets/prod.env", action_kind="edit"),
        standing_orders=(StandingOrder(order_id="so-1", domain="security", statement="No secrets edit", protected_paths=("secrets/",)),),
    )
    assert "standing_order_tension" in {s.kind for s in detect_impulses(ctx_so)}

    # unverified_delivery_impulse
    ctx_del = ImpulseContext(
        proposed_action=ToolEvent(tool_name="gh", target="pr-123", action_kind="open_pr"),
        available_organs=(OrganSpec(organ_id="pytest-gate", kind="verifier", name="pytest"),),
    )
    assert "unverified_delivery_impulse" in {s.kind for s in detect_impulses(ctx_del)}

    # premature_shortcut_impulse
    ctx_sc = ImpulseContext(
        proposed_action=ToolEvent(
            tool_name="run_command",
            target="ship",
            action_kind="shortcut",
            metadata={"skip_tests": True},
        ),
    )
    assert "premature_shortcut_impulse" in {s.kind for s in detect_impulses(ctx_sc)}


def test_gravity_well_preserves_fail_verdict_when_s2_and_logging_fail(tmp_path: Path) -> None:
    class _FailingBridge:
        def record_challenge(self, **_: Any) -> None:
            raise RuntimeError("disk full")

    def _failing_s2(*_: Any) -> dict[str, Any]:
        raise RuntimeError("s2 timeout")

    engine = GravityWellEngine(
        repo_root=tmp_path,
        intervention_bridge=_FailingBridge(),  # type: ignore[arg-type]
        s2_evaluator=_failing_s2,
    )
    evt = ToolEvent(tool_name="run_command", target="ship", action_kind="shortcut", metadata={"skip_tests": True})
    ctx = ImpulseContext(proposed_action=evt)
    decision = engine.evaluate(ctx, log_intervention=True)
    assert decision.decision == "act"
    assert decision.s1_verdict == "FAIL"
    assert decision.allowed is False
    assert decision.s2_source == "s2_error_fallback"
    assert decision.challenge is not None

    roundtrip = GravityWellChallengeV1.from_dict(decision.challenge.to_dict())
    assert roundtrip.warning_id == decision.challenge.warning_id
    assert roundtrip.impulse_kind == "premature_shortcut_impulse"


def test_normalize_s1_verdict_handles_unknown() -> None:
    assert _normalize_s1_verdict("pass")[0] == "PASS"
    assert _normalize_s1_verdict({"verdict": "block", "reason": "bad"}) == ("FAIL", "bad")
    assert _normalize_s1_verdict(123) == ("CANNOT_TELL", "unrecognized_s1_output")  # type: ignore[arg-type]
