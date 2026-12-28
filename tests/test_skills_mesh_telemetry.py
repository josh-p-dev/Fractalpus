"""Behavioral tests for fractalpus.skills_mesh.mesh_telemetry."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID
from fractalpus.skills_mesh.mesh_telemetry import (
    DEFAULT_TELEMETRY_RELPATH,
    EFFECTIVENESS_STAGES,
    SCHEMA_VERSION,
    EffectivenessSummary,
    SkillsMeshTelemetryLedger,
    TelemetryEvent,
    detect_stuck_capabilities,
    export_autopilot_feedback,
    export_tune_jev_feedback,
    record_dispatch_event,
    record_handoff_event,
    record_stage_transition,
    summarize_mesh_telemetry,
)


def _ledger_path(tmp_path: Path) -> Path:
    return tmp_path / DEFAULT_TELEMETRY_RELPATH


def _handoff_entry(handoff_conversions, source: str, target: str) -> dict:
    """Locate a handoff conversion row regardless of dict-keyed or list layout."""
    edge = f"{source}->{target}"
    if isinstance(handoff_conversions, dict):
        if edge in handoff_conversions:
            return handoff_conversions[edge]
        for value in handoff_conversions.values():
            if (
                isinstance(value, dict)
                and value.get("source_capability") == source
                and value.get("target_capability") == target
            ):
                return value
    elif isinstance(handoff_conversions, list):
        for value in handoff_conversions:
            if not isinstance(value, dict):
                continue
            if value.get("edge") == edge or (
                value.get("source_capability") == source
                and value.get("target_capability") == target
            ):
                return value
    raise AssertionError(
        f"Handoff edge {edge!r} not found in {handoff_conversions!r}"
    )


def _capability_jev_distribution(summary: EffectivenessSummary, capability: str) -> dict:
    """Locate per-capability Jev distribution from EffectivenessSummary."""
    if hasattr(summary, "per_capability"):
        entry = summary.per_capability[capability]
        if isinstance(entry, dict) and "jev_distribution" in entry:
            return entry["jev_distribution"]
    if hasattr(summary, "by_capability"):
        entry = summary.by_capability[capability]
        if isinstance(entry, dict) and "jev_distribution" in entry:
            return entry["jev_distribution"]
    if hasattr(summary, "capabilities"):
        entry = summary.capabilities[capability]
        if isinstance(entry, dict) and "jev_distribution" in entry:
            return entry["jev_distribution"]
    raise AssertionError(f"Could not find jev_distribution for capability {capability!r}")


def _capability_trigger_metrics(summary: EffectivenessSummary, capability: str) -> dict:
    """Locate per-capability trigger precision metrics from EffectivenessSummary."""
    for attr in ("per_capability", "by_capability", "capabilities"):
        container = getattr(summary, attr, None)
        if isinstance(container, dict) and capability in container:
            entry = container[capability]
            if isinstance(entry, dict):
                if "trigger_precision" in entry and isinstance(
                    entry["trigger_precision"], dict
                ):
                    return entry["trigger_precision"]
                if "autonomic_precision" in entry:
                    return entry
    raise AssertionError(f"Could not find trigger metrics for capability {capability!r}")


def test_public_constants_contract() -> None:
    assert DEFAULT_TELEMETRY_RELPATH == ".ops/skills_mesh_telemetry.jsonl"
    assert SCHEMA_VERSION == "SkillsMeshTelemetryV1"
    assert EFFECTIVENESS_STAGES == (
        "attempted",
        "executed",
        "delivered",
        "consumed",
        "outcome_improved",
    )


def test_full_autonomic_chain_handoffs_and_jev_distribution(tmp_path: Path) -> None:
    path = _ledger_path(tmp_path)
    trace_id = "trace-autonomic-chain-1"

    # unhollow: attempted (act), executed (act), delivered (escalate)
    ev1 = record_dispatch_event(
        "unhollow",
        stage="attempted",
        trigger_mode="autonomic",
        jev_outcome="act",
        trace_id=trace_id,
        boundary="wave_start",
        reason="hollow module detected",
        metadata={"files": 2},
        path=path,
    )
    assert isinstance(ev1, TelemetryEvent)
    assert ev1.stage == "attempted"
    assert ev1.trigger_mode == "autonomic"
    assert ev1.jev_outcome == "act"

    record_stage_transition(
        "unhollow",
        "executed",
        trigger_mode="autonomic",
        jev_outcome="act",
        trace_id=trace_id,
        path=path,
    )
    record_handoff_event(
        "unhollow",
        "shatter",
        stage="delivered",
        trigger_mode="autonomic",
        jev_outcome="escalate",
        trace_id=trace_id,
        path=path,
    )

    # shatter: consumed (act), executed (hold), delivered to truth-check (act)
    record_stage_transition(
        "shatter",
        "consumed",
        trigger_mode="autonomic",
        jev_outcome="act",
        trace_id=trace_id,
        source_capability="unhollow",
        path=path,
    )
    record_stage_transition(
        "shatter",
        "executed",
        trigger_mode="autonomic",
        jev_outcome="hold",
        trace_id=trace_id,
        path=path,
    )
    record_handoff_event(
        "shatter",
        "truth-check",
        stage="delivered",
        trigger_mode="autonomic",
        jev_outcome="act",
        trace_id=trace_id,
        path=path,
    )

    # truth-check: consumed (act), outcome_improved (act)
    record_stage_transition(
        "truth-check",
        "consumed",
        trigger_mode="autonomic",
        jev_outcome="act",
        trace_id=trace_id,
        source_capability="shatter",
        path=path,
    )
    record_stage_transition(
        "truth-check",
        "outcome_improved",
        trigger_mode="autonomic",
        jev_outcome="act",
        trace_id=trace_id,
        source_capability="shatter",
        path=path,
    )

    summary = summarize_mesh_telemetry(path=path)
    assert isinstance(summary, EffectivenessSummary)
    assert summary.schema_version == SCHEMA_VERSION
    assert summary.total_events == 8
    assert summary.malformed_line_count == 0
    assert summary.warnings == [] or len(summary.warnings) == 0

    for stage in EFFECTIVENESS_STAGES:
        assert summary.stage_counts[stage] >= 1

    # Global Jev distribution: 6 act, 1 escalate, 1 hold => total 8
    jev = summary.jev_distribution
    assert jev["model"] == HOSTED_JEV_MODEL_ID
    assert jev["counts"]["act"] == 6
    assert jev["counts"]["escalate"] == 1
    assert jev["counts"]["hold"] == 1
    assert jev["ratios"]["act"] == pytest.approx(6 / 8)
    assert jev["ratios"]["escalate"] == pytest.approx(1 / 8)
    assert jev["ratios"]["hold"] == pytest.approx(1 / 8)

    # Per-capability Jev distribution
    unhollow_jev = _capability_jev_distribution(summary, "unhollow")
    assert unhollow_jev["counts"]["act"] == 2
    assert unhollow_jev["counts"]["escalate"] == 1
    assert unhollow_jev["counts"]["hold"] == 0

    shatter_jev = _capability_jev_distribution(summary, "shatter")
    assert shatter_jev["counts"]["act"] == 2
    assert shatter_jev["counts"]["escalate"] == 0
    assert shatter_jev["counts"]["hold"] == 1

    # Cross-organ handoff conversions
    unhollow_to_shatter = _handoff_entry(
        summary.handoff_conversions, "unhollow", "shatter"
    )
    assert unhollow_to_shatter["handed_off"] == 1
    assert unhollow_to_shatter["consumed"] == 1
    assert unhollow_to_shatter["outcome_improved"] == 0
    assert unhollow_to_shatter["consume_rate"] == pytest.approx(1.0)
    assert unhollow_to_shatter["outcome_rate"] == pytest.approx(0.0)

    shatter_to_truth = _handoff_entry(
        summary.handoff_conversions, "shatter", "truth-check"
    )
    assert shatter_to_truth["handed_off"] == 1
    assert shatter_to_truth["consumed"] == 1
    assert shatter_to_truth["outcome_improved"] == 1
    assert shatter_to_truth["consume_rate"] == pytest.approx(1.0)
    assert shatter_to_truth["outcome_rate"] == pytest.approx(1.0)


def test_manual_override_vs_autonomic_precision(tmp_path: Path) -> None:
    path = _ledger_path(tmp_path)

    # cap_alpha: 3 autonomic, 1 manual_override
    for _ in range(3):
        record_dispatch_event(
            "cap_alpha", stage="attempted", trigger_mode="autonomic", path=path
        )
    record_dispatch_event(
        "cap_alpha", stage="attempted", trigger_mode="manual_override", path=path
    )

    # cap_beta: 1 autonomic, 1 manual_override
    record_dispatch_event(
        "cap_beta", stage="attempted", trigger_mode="autonomic", path=path
    )
    record_dispatch_event(
        "cap_beta", stage="attempted", trigger_mode="manual_override", path=path
    )

    summary = summarize_mesh_telemetry(path=path)

    # Global: 4 autonomic / 6 total, 2 manual_override / 6 total
    tp = summary.trigger_precision
    assert tp["autonomic_precision"] == pytest.approx(4 / 6)
    assert tp["override_rate"] == pytest.approx(2 / 6)

    alpha_tp = _capability_trigger_metrics(summary, "cap_alpha")
    assert alpha_tp["autonomic_precision"] == pytest.approx(0.75)
    assert alpha_tp["override_rate"] == pytest.approx(0.25)

    beta_tp = _capability_trigger_metrics(summary, "cap_beta")
    assert beta_tp["autonomic_precision"] == pytest.approx(0.5)
    assert beta_tp["override_rate"] == pytest.approx(0.5)


def test_stuck_capability_detection_and_outcome_verified_alias(tmp_path: Path) -> None:
    path = _ledger_path(tmp_path)

    # Capability A: attempted only, never reaches outcome -> MUST be flagged as stuck.
    record_dispatch_event(
        "cap_stuck",
        stage="attempted",
        trigger_mode="autonomic",
        trace_id="trace-stuck",
        path=path,
    )

    # Capability B: attempted -> "outcome_verified" alias -> MUST normalize to
    # "outcome_improved" and NOT be flagged as stuck.
    record_dispatch_event(
        "cap_resolved",
        stage="attempted",
        trigger_mode="autonomic",
        trace_id="trace-resolved",
        path=path,
    )
    alias_event = record_stage_transition(
        "cap_resolved",
        "outcome_verified",
        trigger_mode="autonomic",
        trace_id="trace-resolved",
        path=path,
    )
    assert alias_event.stage == "outcome_improved"

    summary = summarize_mesh_telemetry(path=path)
    assert summary.stage_counts["outcome_improved"] == 1
    assert summary.stage_counts["attempted"] == 2

    stuck = detect_stuck_capabilities(min_attempts=1, path=path)
    stuck_names = {entry["capability"] for entry in stuck}
    assert "cap_stuck" in stuck_names
    assert "cap_resolved" not in stuck_names


def test_persistence_roundtrip_and_fail_open_malformed_jsonl(tmp_path: Path) -> None:
    path = _ledger_path(tmp_path)
    writer = SkillsMeshTelemetryLedger(path=path)

    writer.record_dispatch(
        "unhollow",
        stage="attempted",
        trigger_mode="autonomic",
        jev_outcome="act",
        trace_id="trace-persist-1",
    )
    writer.record_stage_transition(
        "unhollow",
        "executed",
        trigger_mode="autonomic",
        jev_outcome="act",
        trace_id="trace-persist-1",
    )

    # Inject corrupt JSON, non-dict JSON, and a partial/truncated line directly.
    with path.open("a", encoding="utf-8") as handle:
        handle.write("{not valid json\n")
        handle.write(json.dumps(["a", "list", "not", "a", "dict"]) + "\n")
        handle.write('{"schema_version": "SkillsMeshTelemetryV1", "capability": "trunc')

    reader = SkillsMeshTelemetryLedger(path=path)
    summary = reader.summarize()

    assert summary.total_events == 2
    assert summary.malformed_line_count == 3
    assert len(summary.warnings) > 0
    assert summary.stage_counts["attempted"] == 1
    assert summary.stage_counts["executed"] == 1


def test_feedback_export_payloads(tmp_path: Path) -> None:
    path = _ledger_path(tmp_path)

    record_dispatch_event(
        "unhollow",
        stage="attempted",
        trigger_mode="autonomic",
        jev_outcome="act",
        trace_id="t1",
        path=path,
    )
    record_handoff_event(
        "unhollow",
        "shatter",
        stage="delivered",
        trigger_mode="autonomic",
        jev_outcome="escalate",
        trace_id="t1",
        path=path,
    )
    record_stage_transition(
        "shatter",
        "consumed",
        trigger_mode="manual_override",
        jev_outcome="hold",
        trace_id="t1",
        source_capability="unhollow",
        path=path,
    )

    tune_payload = export_tune_jev_feedback(path=path)
    assert tune_payload["target_skill"] == "tune-jev"
    assert tune_payload["jev_model"] == HOSTED_JEV_MODEL_ID
    assert "global_jev_distribution" in tune_payload
    assert "trigger_precision" in tune_payload
    assert "capability_feedback" in tune_payload
    assert "recommended_adjustments" in tune_payload

    autopilot_payload = export_autopilot_feedback(path=path)
    assert autopilot_payload["target_skill"] == "autopilot-org"
    assert "stage_counts" in autopilot_payload
    assert "trigger_precision" in autopilot_payload
    assert "handoff_conversions" in autopilot_payload
    assert "stuck_capabilities" in autopilot_payload
    assert "capability_health" in autopilot_payload


def test_validation_errors_for_invalid_enums(tmp_path: Path) -> None:
    path = _ledger_path(tmp_path)

    with pytest.raises(ValueError):
        record_dispatch_event("unhollow", stage="bogus_stage", path=path)

    with pytest.raises(ValueError):
        record_dispatch_event("unhollow", trigger_mode="telepathic", path=path)

    with pytest.raises(ValueError):
        record_dispatch_event("unhollow", jev_outcome="maybe_later", path=path)

    with pytest.raises(ValueError):
        record_stage_transition("unhollow", "not_a_real_stage", path=path)


def test_handoff_explicit_source_and_no_over_100_percent_rates(tmp_path: Path) -> None:
    path = _ledger_path(tmp_path)
    ledger = SkillsMeshTelemetryLedger(path=path)

    # Two sources deliver to target C without trace IDs.
    ledger.record_handoff("A", "C", stage="delivered")
    ledger.record_handoff("B", "C", stage="delivered")
    # Explicit source A must only credit A->C, never B->C.
    ledger.record_stage_transition("C", "consumed", source_capability="A")
    # Extra duplicate consume without trace_id must not exceed 100%.
    ledger.record_stage_transition("C", "consumed", source_capability="A")
    ledger.record_stage_transition("C", "consumed", source_capability="A")

    summary = ledger.summarize()
    assert summary.handoff_conversions["A->C"]["handed_off"] == 1
    assert summary.handoff_conversions["A->C"]["consumed"] == 1
    assert summary.handoff_conversions["A->C"]["consume_rate"] == 1.0
    assert summary.handoff_conversions["B->C"]["handed_off"] == 1
    assert summary.handoff_conversions["B->C"]["consumed"] == 0
    assert summary.handoff_conversions["B->C"]["consume_rate"] == 0.0

    # Ambiguous consume (no source, no trace) credits exactly one outstanding edge.
    ledger.record_stage_transition("C", "consumed")
    summary2 = ledger.summarize()
    assert summary2.handoff_conversions["B->C"]["consumed"] == 1
    assert summary2.handoff_conversions["B->C"]["consume_rate"] == 1.0


def test_truncated_tail_and_invalid_utf8_do_not_lose_next_event(tmp_path: Path) -> None:
    path = _ledger_path(tmp_path)
    ledger = SkillsMeshTelemetryLedger(path=path)

    ledger.record_dispatch("alpha", stage="attempted", trace_id="t-1")
    # Append invalid UTF-8 line and an unterminated JSON tail.
    with path.open("ab") as handle:
        handle.write(b"\xff\xfeinvalid-utf8\n")
        handle.write(b'{"schema_version": "SkillsMeshTelemetryV1", "capability": "trunc')

    # Next acknowledged event must be delimited onto a fresh line and recovered cleanly.
    ledger.record_dispatch("beta", stage="attempted", trace_id="t-2")

    summary = ledger.summarize()
    assert summary.total_events == 2
    assert summary.malformed_line_count == 2
    assert set(summary.by_capability) == {"alpha", "beta"}
    assert any("UTF-8" in warning for warning in summary.warnings)


def test_trigger_precision_counts_only_dispatches_and_preserves_jev_model(
    tmp_path: Path,
) -> None:
    path = _ledger_path(tmp_path)
    ledger = SkillsMeshTelemetryLedger(path=path)

    ledger.record_dispatch(
        "unhollow",
        stage="attempted",
        trigger_mode="manual_override",
        jev_outcome="escalate",
        jev_model="custom-eval-model-v1",
        trace_id="t-cal",
    )
    # Ordinary stage transition defaults to autonomic trigger_mode and must NOT
    # inflate autonomic dispatch precision.
    ledger.record_stage_transition(
        "unhollow",
        "executed",
        trigger_mode="autonomic",
        trace_id="t-cal",
    )

    summary = ledger.summarize()
    assert summary.trigger_precision["total"] == 1
    assert summary.trigger_precision["manual_override"] == 1
    assert summary.trigger_precision["autonomic"] == 0
    assert summary.trigger_precision["autonomic_precision"] == 0.0
    assert summary.trigger_precision["override_rate"] == 1.0
    assert summary.jev_distribution["model"] == "custom-eval-model-v1"
    assert summary.jev_distribution["models"] == {"custom-eval-model-v1": 1}

    tune_export = ledger.export_tune_jev_feedback()
    assert tune_export["jev_model"] == "custom-eval-model-v1"
    assert tune_export["jev_models"] == {"custom-eval-model-v1": 1}


def test_cross_trace_and_orphan_consumes_never_fabricate_conversions(
    tmp_path: Path,
) -> None:
    path = _ledger_path(tmp_path)
    ledger = SkillsMeshTelemetryLedger(path=path)

    # Delivery in trace-1, consume in trace-2 must NOT credit trace-1.
    ledger.record_handoff("A", "C", stage="delivered", trace_id="trace-1")
    ledger.record_stage_transition("C", "consumed", source_capability="A", trace_id="trace-2")
    # Two orphan consumes before a delivery must NOT produce 200%.
    ledger.record_stage_transition("D", "consumed", source_capability="X")
    ledger.record_stage_transition("D", "consumed", source_capability="X")
    ledger.record_handoff("X", "D", stage="delivered")

    # Ambiguous same-trace consume must credit at most one distinct source.
    ledger.record_handoff("S1", "T", stage="delivered", trace_id="trace-amb")
    ledger.record_handoff("S2", "T", stage="delivered", trace_id="trace-amb")
    ledger.record_stage_transition("T", "consumed", trace_id="trace-amb")

    summary = ledger.summarize()
    assert summary.handoff_conversions["A->C"]["consumed"] == 0
    assert summary.handoff_conversions["X->D"]["consumed"] == 0
    assert summary.handoff_conversions["X->D"]["consume_rate"] == 0.0
    total_amb = (
        summary.handoff_conversions["S1->T"]["consumed"]
        + summary.handoff_conversions["S2->T"]["consumed"]
    )
    assert total_amb == 1


def test_oversized_json_integer_is_isolated_fail_open(tmp_path: Path) -> None:
    path = _ledger_path(tmp_path)
    ledger = SkillsMeshTelemetryLedger(path=path)
    ledger.record_dispatch("alpha", stage="attempted", trace_id="t-ok")
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"big": ' + ("9" * 5000) + "}\n")

    summary = ledger.summarize()
    assert summary.total_events == 1
    assert summary.malformed_line_count == 1
    assert set(summary.by_capability) == {"alpha"}


def test_outcome_improved_correlates_with_consumed_source_and_ignores_attempted(
    tmp_path: Path,
) -> None:
    path = _ledger_path(tmp_path)
    ledger = SkillsMeshTelemetryLedger(path=path)

    # Same trace: A->T and B->T delivered, B->T explicitly consumed, then T improved.
    ledger.record_handoff("A", "T", stage="delivered", trace_id="t-corr")
    ledger.record_handoff("B", "T", stage="delivered", trace_id="t-corr")
    ledger.record_stage_transition("T", "consumed", source_capability="B", trace_id="t-corr")
    ledger.record_stage_transition("T", "outcome_improved", trace_id="t-corr")

    # Attempted (undelivered) handoff must NOT be credited as consumed.
    ledger.record_handoff("U", "V", stage="attempted", trace_id="t-undeliv")
    ledger.record_stage_transition("V", "consumed", source_capability="U", trace_id="t-undeliv")

    summary = ledger.summarize()
    assert summary.handoff_conversions["A->T"]["consumed"] == 0
    assert summary.handoff_conversions["A->T"]["outcome_improved"] == 0
    assert summary.handoff_conversions["B->T"]["consumed"] == 1
    assert summary.handoff_conversions["B->T"]["outcome_improved"] == 1
    assert summary.handoff_conversions["U->V"]["consumed"] == 0


def test_handoff_attempted_then_delivered_then_consumed_credits_conversion(
    tmp_path: Path,
) -> None:
    path = _ledger_path(tmp_path)
    ledger = SkillsMeshTelemetryLedger(path=path)

    ledger.record_handoff("P", "Q", stage="attempted", trace_id="t-prog")
    ledger.record_stage_transition("Q", "delivered", source_capability="P", trace_id="t-prog")
    ledger.record_stage_transition("Q", "consumed", source_capability="P", trace_id="t-prog")

    summary = ledger.summarize()
    assert summary.handoff_conversions["P->Q"]["handed_off"] == 1
    assert summary.handoff_conversions["P->Q"]["consumed"] == 1
    assert summary.handoff_conversions["P->Q"]["consume_rate"] == 1.0
