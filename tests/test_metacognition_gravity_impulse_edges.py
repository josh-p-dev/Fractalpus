"""Fail-closed edge-case tests for metacognition gravity_well & impulse_sensor (#6777)."""

from __future__ import annotations

import math

import pytest

from fractalpus.metacognition.gravity_well import (
    VALID_PIVOT_DECISIONS,
    GravityWellChallengeV1,
    GravityWellDecision,
    GravityWellEngine,
    _normalize_s1_verdict,
    evaluate_impulse_hook,
)
from fractalpus.metacognition.impulse_sensor import (
    ImpulseContext,
    ImpulseSignal,
    OrganSpec,
    PlanStep,
    StandingOrder,
    ToolEvent,
    _as_str_tuple,
    _event_indicates_failure,
    detect_impulses,
)


class TestNonFiniteLatencySanitization:
    @pytest.mark.parametrize("bad_latency", [float("nan"), float("inf"), float("-inf"), -1.5, True, "fast"])
    def test_impulse_signal_to_dict_sanitizes_latency(self, bad_latency: object) -> None:
        sig = ImpulseSignal(
            signal_id="imp-0001",
            kind="repeated_symptom_edit",
            severity="high",
            latency_ms=bad_latency,  # type: ignore[arg-type]
        )
        data = sig.to_dict()
        assert data["latency_ms"] == 0.0
        assert math.isfinite(data["latency_ms"])

    @pytest.mark.parametrize("bad_latency", [float("nan"), float("inf"), float("-inf"), -2.0, False, None])
    def test_gravity_well_decision_to_dict_sanitizes_latency(self, bad_latency: object) -> None:
        dec = GravityWellDecision(
            decision="hold",
            s1_verdict="PASS",
            allowed=True,
            latency_ms=bad_latency,  # type: ignore[arg-type]
        )
        data = dec.to_dict()
        assert data["latency_ms"] == 0.0
        assert math.isfinite(data["latency_ms"])


class TestEmptyAndWhitespaceBoundaries:
    def test_empty_context_returns_no_signals(self) -> None:
        ctx = ImpulseContext(proposed_action=ToolEvent(tool_name="read_file", target="   "))
        assert detect_impulses(ctx) == []

    def test_whitespace_only_fields_normalize_safely(self) -> None:
        evt = ToolEvent.from_mapping({"tool_name": "   ", "target": "  ", "action_kind": "  ", "summary": None})
        assert evt.tool_name == "unknown"
        assert evt.target == ""
        assert evt.action_kind == "generic"
        assert evt.summary == ""

        order = StandingOrder.from_mapping({"order_id": "  ", "domain": "  ", "statement": None})
        assert order.order_id == ""
        assert order.domain == ""
        assert order.statement == ""

        step = PlanStep.from_mapping({"step_id": "  ", "title": None, "status": "  ", "tier": "  "})
        assert step.step_id == ""
        assert step.title == ""
        assert step.status == "pending"
        assert step.tier == "upstream"

        organ = OrganSpec.from_mapping({"organ_id": "  ", "kind": "  ", "name": "  ", "description": None})
        assert organ.organ_id == ""
        assert organ.kind == "smartscript"
        assert organ.name == ""
        assert organ.description == ""


class TestMalformedImpulsePayloads:
    def test_as_str_tuple_edge_cases(self) -> None:
        assert _as_str_tuple(None) == ()
        assert _as_str_tuple(b"bytes") == ()
        assert _as_str_tuple("  ") == ()
        assert _as_str_tuple("  alpha  ") == ("alpha",)
        assert _as_str_tuple(["a", None, "  ", "b"]) == ("a", "b")
        assert _as_str_tuple(42) == ()

    def test_event_indicates_failure_bool_and_non_string(self) -> None:
        assert _event_indicates_failure(ToolEvent(tool_name="run", metadata={"exit_code": True})) is False
        assert _event_indicates_failure(ToolEvent(tool_name="run", metadata={"exit_code": False})) is False
        assert _event_indicates_failure(ToolEvent(tool_name="run", metadata={"exit_code": 0})) is False
        assert _event_indicates_failure(ToolEvent(tool_name="run", metadata={"exit_code": 2})) is True
        assert _event_indicates_failure(ToolEvent(tool_name="run", metadata={"status": 500})) is False
        assert _event_indicates_failure(ToolEvent(tool_name="run", metadata={"outcome": "FAILED"})) is True

    def test_context_from_mapping_skips_non_mapping_entries(self) -> None:
        ctx = ImpulseContext.from_mapping(
            {
                "proposed_action": {"tool_name": "edit_file", "target": "src/a.py", "action_kind": "edit"},
                "standing_orders": ["bad", None, {"order_id": "SO-1", "domain": "sec", "statement": "Keep safe"}],
                "active_plan": [123, {"step_id": "P-1", "title": "Design"}],
                "recent_history": "not-a-list",
                "available_organs": [None, {"organ_id": "O-1", "kind": "verifier", "name": "pytest"}],
            }
        )
        assert len(ctx.standing_orders) == 1
        assert len(ctx.active_plan) == 1
        assert ctx.recent_history == ()
        assert len(ctx.available_organs) == 1

    def test_from_mapping_rejects_non_mapping(self) -> None:
        for cls in (ToolEvent, StandingOrder, PlanStep, OrganSpec, ImpulseContext):
            with pytest.raises(TypeError):
                cls.from_mapping("not-a-mapping")  # type: ignore[arg-type]


class TestGravityWellFailClosed:
    @pytest.mark.parametrize(
        "raw",
        [
            None,
            123,
            {},
            {"verdict": 123, "rationale": ["bad"]},
            {"verdict": "nonsense_value"},
            "",
        ],
    )
    def test_normalize_s1_verdict_fails_to_cannot_tell(self, raw: object) -> None:
        verdict, _ = _normalize_s1_verdict(raw)  # type: ignore[arg-type]
        assert verdict == "CANNOT_TELL"

    def test_challenge_from_dict_handles_malformed_sequences(self) -> None:
        ch = GravityWellChallengeV1.from_dict(
            {
                "warning_id": "gw-1",
                "impulse_kind": "standing_order_tension",
                "action_target": "src/a.py",
                "violated_standing_orders": "SO-1",
                "untouched_upstream_steps": None,
                "suggested_organs": 99,
                "required_decisions": "not-a-sequence",
            }
        )
        assert ch.violated_standing_orders == ("SO-1",)
        assert ch.untouched_upstream_steps == ()
        assert ch.suggested_organs == ()
        assert ch.required_decisions == VALID_PIVOT_DECISIONS

    @pytest.mark.parametrize("bad_event", [None, "bad", ["list"], 42])
    def test_evaluate_impulse_hook_fails_closed_on_non_mapping(self, bad_event: object) -> None:
        res = evaluate_impulse_hook(bad_event)  # type: ignore[arg-type]
        assert res["decision"] == "act"
        assert res["allowed"] is False
        assert res["s1_verdict"] == "FAIL"

    def test_valid_clear_context_still_allows(self, tmp_path: object) -> None:
        ctx = ImpulseContext(proposed_action=ToolEvent(tool_name="read_file", target="README.md", action_kind="read"))
        gw = GravityWellEngine(repo_root=str(tmp_path))
        dec = gw.evaluate(ctx, log_intervention=False)
        assert dec.decision == "hold"
        assert dec.allowed is True
        assert dec.s1_verdict == "PASS"
