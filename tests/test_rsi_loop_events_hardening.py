"""Tests for RSI loop orchestration and event-schema integrity hardening (SC-3 #6390)."""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from fractalpus.rsi.events import emit_event, make_event, read_events
from fractalpus.rsi.loop import (
    MetaRSIConfig,
    MetaRSICycleReport,
    ShadowPRProposalPacket,
)


@pytest.mark.parametrize("bad_value", [math.nan, math.inf, -math.inf])
def test_make_event_rejects_non_finite_top_level_and_nested(bad_value: float) -> None:
    with pytest.raises(ValueError, match="Non-finite"):
        make_event("rsi.test", source="unit", payload={"score": bad_value})

    with pytest.raises(ValueError, match="Non-finite"):
        make_event(
            "rsi.test",
            source="unit",
            payload={"nested": {"items": [1.0, bad_value]}},
        )

    with pytest.raises(ValueError, match="Non-finite"):
        make_event(
            "rsi.test",
            source="unit",
            payload={"tup": (0.5, bad_value)},
        )


@pytest.mark.parametrize("bad_value", [math.nan, math.inf, -math.inf])
def test_emit_event_rejects_non_finite_without_writing(
    tmp_path: Path, bad_value: float
) -> None:
    with pytest.raises(ValueError, match="Non-finite"):
        emit_event(tmp_path, "rsi.bad", source="unit", payload={"x": bad_value})

    assert read_events(tmp_path) == []


def test_make_event_rejects_malformed_schema_fields() -> None:
    with pytest.raises(ValueError, match="event must be a non-empty string"):
        make_event("", source="unit")

    with pytest.raises(ValueError, match="event must be a non-empty string"):
        make_event("   ", source="unit")

    with pytest.raises(ValueError, match="source must be a non-empty string"):
        make_event("rsi.ok", source="")

    with pytest.raises(ValueError, match="source must be a non-empty string"):
        make_event("rsi.ok", source=" \t ")

    with pytest.raises(TypeError, match="payload must be a Mapping"):
        make_event("rsi.ok", source="unit", payload=["not", "a", "mapping"])  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="idempotency_key must be a non-empty string"):
        make_event("rsi.ok", source="unit", idempotency_key="")

    with pytest.raises(ValueError, match="idempotency_key must be a non-empty string"):
        make_event("rsi.ok", source="unit", idempotency_key="   ")


def test_emit_event_and_read_events_idempotency(tmp_path: Path) -> None:
    e1 = emit_event(
        tmp_path,
        "rsi.cycle_completed",
        source="unit",
        payload={"ok": True, "score": 0.9},
        idempotency_key="cycle:snap-1",
    )
    e2 = emit_event(
        tmp_path,
        "rsi.cycle_completed",
        source="unit",
        payload={"ok": True, "score": 0.9},
        idempotency_key="cycle:snap-1",
    )
    assert e1["idempotency_key"] == "cycle:snap-1"
    assert e2["idempotency_key"] == "cycle:snap-1"
    events = read_events(tmp_path, event_filter="rsi.cycle_completed")
    assert len(events) == 1
    assert events[0]["event_id"] == e1["event_id"]


@pytest.mark.parametrize("bad_value", [math.nan, math.inf, -math.inf])
@pytest.mark.parametrize(
    "field_name",
    ["alpha", "fdr_alpha", "min_ess", "max_clipping_rate", "regression_tolerance"],
)
def test_meta_rsi_config_rejects_non_finite(field_name: str, bad_value: float) -> None:
    with pytest.raises(ValueError):
        MetaRSIConfig(**{field_name: bad_value})


@pytest.mark.parametrize("bad_value", [math.nan, math.inf, -math.inf])
def test_meta_rsi_config_rejects_non_finite_value_bounds(bad_value: float) -> None:
    with pytest.raises(ValueError, match="value_bounds"):
        MetaRSIConfig(value_bounds=(bad_value, 2.0))
    with pytest.raises(ValueError, match="value_bounds"):
        MetaRSIConfig(value_bounds=(-2.0, bad_value))


@pytest.mark.parametrize("bad_value", [math.nan, math.inf, -math.inf])
@pytest.mark.parametrize(
    "field_name",
    [
        "expected_delta",
        "e_value",
        "symmetric_e_value",
        "lane_a_pass_rate",
        "lane_b_score",
    ],
)
def test_shadow_pr_proposal_packet_rejects_non_finite(
    field_name: str, bad_value: float
) -> None:
    kwargs: dict[str, object] = {
        "proposal_id": "p-1",
        "cycle_id": "c-1",
        "baseline_sha256": "a" * 64,
        "candidate_id": "cand-1",
        "candidate_policy": {"k": 1},
        "diff_keys": ("k",),
        "expected_delta": 0.1,
        "scientist_verdict": "CONFIRMED",
        "e_value": 25.0,
        "symmetric_e_value": 25.0,
        "lane_a_pass_rate": 0.9,
        "lane_a_backend": "test",
        "lane_b_score": 0.85,
        "lane_b_backend": "test",
    }
    kwargs[field_name] = bad_value
    with pytest.raises(ValueError, match="must be finite"):
        ShadowPRProposalPacket(**kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_value", [math.nan, math.inf, -math.inf])
@pytest.mark.parametrize(
    "field_name",
    ["e_value", "symmetric_e_value", "lane_a_pass_rate", "lane_b_score"],
)
def test_meta_rsi_cycle_report_rejects_non_finite(
    field_name: str, bad_value: float
) -> None:
    kwargs: dict[str, object] = {
        "cycle_id": "c-1",
        "baseline_sha256": "a" * 64,
        "mined_signal_count": 1,
        "mutation_candidate_count": 1,
        "prescreen_used_fallback": False,
        "selected_candidate_id": "cand-1",
        "scientist_verdict": "CONFIRMED",
        "e_value": 25.0,
        "symmetric_e_value": 25.0,
        "lane_a_backend": "test",
        "lane_a_pass_rate": 0.9,
        "lane_b_backend": "test",
        "lane_b_score": 0.85,
    }
    kwargs[field_name] = bad_value
    with pytest.raises(ValueError, match="must be finite"):
        MetaRSICycleReport(**kwargs)  # type: ignore[arg-type]


def test_happy_path_events_and_dataclasses(tmp_path: Path) -> None:
    cfg = MetaRSIConfig(cycle_id="happy-1")
    assert cfg.auto_merge is False

    packet = ShadowPRProposalPacket(
        proposal_id="p-happy",
        cycle_id=cfg.cycle_id,
        baseline_sha256="a" * 64,
        candidate_id="cand-1",
        candidate_policy={"k": 2},
        diff_keys=("k",),
        expected_delta=0.2,
        scientist_verdict="CONFIRMED",
        e_value=30.0,
        symmetric_e_value=30.0,
        lane_a_pass_rate=0.95,
        lane_a_backend="test",
        lane_b_score=0.9,
        lane_b_backend="test",
    )
    report = MetaRSICycleReport(
        cycle_id=cfg.cycle_id,
        baseline_sha256="a" * 64,
        mined_signal_count=2,
        mutation_candidate_count=1,
        prescreen_used_fallback=False,
        selected_candidate_id="cand-1",
        scientist_verdict="CONFIRMED",
        e_value=30.0,
        symmetric_e_value=30.0,
        lane_a_backend="test",
        lane_a_pass_rate=0.95,
        lane_b_backend="test",
        lane_b_score=0.9,
        proposal_packet=packet,
    )
    assert report.auto_merge is False
    assert len(report.provenance_sha256) == 64

    evt = make_event("rsi.happy", source="unit", payload={"delta": 0.2})
    assert evt["schema_version"] == "1.0"
    emit_event(tmp_path, "rsi.happy", source="unit", payload={"delta": 0.2})
    assert len(read_events(tmp_path, event_filter="rsi.happy")) == 1
