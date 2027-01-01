"""Tests for GT-1 #9195 Cross-Shift Selective Context Compression-Ratio & Anchor-Retention Drift Verifier."""

from __future__ import annotations

import json
from datetime import datetime

from fractalpus.memory_cells.anchor_priority_fidelity_verifier import (
    CompressionDriftVerdict as ReexportedVerdict,
)
from fractalpus.memory_cells.anchor_priority_fidelity_verifier import (
    CompressionWindowSample as ReexportedSample,
)
from fractalpus.memory_cells.anchor_priority_fidelity_verifier import (
    ShiftPackingSnapshot,
    verify_cross_shift_anchor_fidelity,
)
from fractalpus.memory_cells.anchor_priority_fidelity_verifier import (
    verify_compression_ratio_drift as reexported_verify,
)
from fractalpus.memory_cells.compression_fidelity_scorer import (
    score_compression_fidelity,
)
from fractalpus.memory_cells.compression_ratio_drift_verifier import (
    COMPRESSION_RATIO_DRIFT_SCHEMA_VERSION,
    CompressionDriftVerdict,
    CompressionWindowSample,
    verify_compression_ratio_drift,
)


def _sample(
    shift_index: int,
    *,
    input_bytes: int = 1000,
    compressed_bytes: int = 400,
    mandatory_anchors_total: int = 4,
    mandatory_anchors_retained: int = 4,
    shift_id: str = "",
) -> CompressionWindowSample:
    return CompressionWindowSample(
        shift_index=shift_index,
        input_bytes=input_bytes,
        compressed_bytes=compressed_bytes,
        mandatory_anchors_total=mandatory_anchors_total,
        mandatory_anchors_retained=mandatory_anchors_retained,
        shift_id=shift_id,
    )


def test_stable_bounded_ratios_with_full_anchor_retention_pass() -> None:
    samples = [
        _sample(0, input_bytes=1000, compressed_bytes=400, shift_id="shift-0"),
        _sample(1, input_bytes=1200, compressed_bytes=492, shift_id="shift-1"),
        _sample(2, input_bytes=800, compressed_bytes=320, shift_id="shift-2"),
        _sample(3, input_bytes=1000, compressed_bytes=410, shift_id="shift-3"),
    ]

    verdict = verify_compression_ratio_drift(samples)

    assert verdict.schema_version == COMPRESSION_RATIO_DRIFT_SCHEMA_VERSION
    assert verdict.ok is True
    assert verdict.drift_detected is False
    assert verdict.status == "ok"
    assert verdict.shifts_checked == 4
    assert verdict.failing_shift_index is None
    assert verdict.bloat_shifts == ()
    assert verdict.anchor_drop_shifts == ()
    assert verdict.trend_drift_shifts == ()
    assert verdict.baseline_ratio == 0.4
    assert verdict.final_ratio == 0.41
    assert verdict.peak_ratio == 0.41
    assert verdict.ratio_delta == 0.01
    assert verdict.min_anchor_retention_observed == 1.0
    assert verdict.errors == ()
    assert verdict.rail is False

    parsed_ts = datetime.fromisoformat(verdict.created_at)
    assert parsed_ts.tzinfo is not None
    encoded = json.dumps(verdict.to_dict())
    assert COMPRESSION_RATIO_DRIFT_SCHEMA_VERSION in encoded


def test_ratio_bloat_exceeding_ceiling_fails_closed_with_exact_shift_diagnostics() -> None:
    samples = [
        _sample(0, input_bytes=1000, compressed_bytes=400),
        _sample(1, input_bytes=1000, compressed_bytes=500),
        _sample(2, input_bytes=1000, compressed_bytes=820),
        _sample(3, input_bytes=1000, compressed_bytes=910),
    ]

    verdict = verify_compression_ratio_drift(
        samples,
        ratio_ceiling=0.75,
        ratio_slope_threshold=None,
        baseline_drift_threshold=None,
    )

    assert verdict.ok is False
    assert verdict.drift_detected is True
    assert verdict.status == "ratio_bloat"
    assert verdict.failing_shift_index == 2
    assert verdict.bloat_shifts == (2, 3)
    assert verdict.anchor_drop_shifts == ()
    assert verdict.trend_drift_shifts == ()
    assert verdict.peak_ratio == 0.91
    assert any("Shift 2" in err and "0.8200" in err for err in verdict.errors)
    assert any("Shift 3" in err and "0.9100" in err for err in verdict.errors)


def test_anchor_retention_drop_fails_closed_with_exact_shift_diagnostics() -> None:
    samples = [
        _sample(0, mandatory_anchors_total=5, mandatory_anchors_retained=5),
        _sample(1, mandatory_anchors_total=5, mandatory_anchors_retained=5),
        _sample(2, mandatory_anchors_total=5, mandatory_anchors_retained=4),
        _sample(3, mandatory_anchors_total=5, mandatory_anchors_retained=3),
    ]

    verdict = verify_compression_ratio_drift(samples)

    assert verdict.ok is False
    assert verdict.drift_detected is True
    assert verdict.status == "anchor_retention_drop"
    assert verdict.failing_shift_index == 2
    assert verdict.anchor_drop_shifts == (2, 3)
    assert verdict.bloat_shifts == ()
    assert verdict.min_anchor_retention_observed == 0.6
    assert any("Shift 2" in err and "4/5" in err for err in verdict.errors)
    assert any("Shift 3" in err and "3/5" in err for err in verdict.errors)


def test_multi_shift_gradual_bloat_trend_caught_below_ceiling() -> None:
    # Every shift is strictly below ratio_ceiling=0.75, yet ratio climbs steadily.
    samples = [
        _sample(0, input_bytes=1000, compressed_bytes=300),  # 0.30
        _sample(1, input_bytes=1000, compressed_bytes=380),  # 0.38
        _sample(2, input_bytes=1000, compressed_bytes=460),  # 0.46
        _sample(3, input_bytes=1000, compressed_bytes=540),  # 0.54
    ]

    verdict = verify_compression_ratio_drift(
        samples,
        ratio_ceiling=0.75,
        ratio_slope_threshold=0.05,
        baseline_drift_threshold=0.15,
    )

    assert verdict.ok is False
    assert verdict.drift_detected is True
    assert verdict.status == "gradual_ratio_drift"
    assert verdict.bloat_shifts == ()
    assert verdict.anchor_drop_shifts == ()
    assert verdict.trend_drift_shifts == (2, 3)
    assert verdict.failing_shift_index == 2
    assert verdict.peak_ratio == 0.54
    assert verdict.ratio_delta == 0.24
    assert verdict.ratio_slope is not None and verdict.ratio_slope > 0.05
    assert any("gradual compression ratio drift" in err for err in verdict.errors)
    assert any("upward compression ratio slope" in err for err in verdict.errors)


def test_edge_cases_empty_zero_input_and_negative_values() -> None:
    empty = verify_compression_ratio_drift([])
    assert empty.ok is False
    assert empty.drift_detected is True
    assert empty.status == "empty_window"
    assert empty.shifts_checked == 0
    assert empty.failing_shift_index is None

    not_seq = verify_compression_ratio_drift("invalid")  # type: ignore[arg-type]
    assert not_seq.ok is False
    assert not_seq.status == "invalid_input"

    zero_input = verify_compression_ratio_drift([_sample(0, input_bytes=0, compressed_bytes=0)])
    assert zero_input.ok is False
    assert zero_input.drift_detected is True
    assert zero_input.status == "invalid_input"
    assert zero_input.failing_shift_index == 0
    assert any("zero input_bytes" in err for err in zero_input.errors)

    neg_input = verify_compression_ratio_drift([_sample(0, input_bytes=-100, compressed_bytes=50)])
    assert neg_input.ok is False
    assert neg_input.status == "invalid_input"
    assert neg_input.failing_shift_index == 0

    neg_compressed = verify_compression_ratio_drift(
        [_sample(0, input_bytes=100, compressed_bytes=-1)]
    )
    assert neg_compressed.ok is False
    assert neg_compressed.status == "invalid_input"
    assert neg_compressed.failing_shift_index == 0

    retained_gt_total = verify_compression_ratio_drift(
        [_sample(0, mandatory_anchors_total=2, mandatory_anchors_retained=3)]
    )
    assert retained_gt_total.ok is False
    assert retained_gt_total.status == "invalid_input"
    assert retained_gt_total.failing_shift_index == 0


def test_reexport_wiring_and_from_report_integration() -> None:
    assert ReexportedSample is CompressionWindowSample
    assert ReexportedVerdict is CompressionDriftVerdict
    assert reexported_verify is verify_compression_ratio_drift

    report = score_compression_fidelity(
        original_text=(
            "Preserve #9195 and abc1234 in fractalpus/memory_cells/compression_ratio_drift_verifier.py. "
            + ("filler context " * 20)
        ),
        compressed_text=(
            "Preserve #9195 and abc1234 in fractalpus/memory_cells/compression_ratio_drift_verifier.py."
        ),
        source_id="shift-0",
    )
    sample = CompressionWindowSample.from_report(0, report)
    assert sample.shift_id == "shift-0"
    assert sample.mandatory_anchors_total == sample.mandatory_anchors_retained
    verdict = reexported_verify([sample])
    assert verdict.ok is True
    assert verdict.drift_detected is False

    snaps = [
        ShiftPackingSnapshot(
            shift_index=0,
            budget=100,
            total_size=50,
            mandatory_ids=("m1",),
            packed_ids=("m1",),
            priorities={"m1": 10.0},
        ),
        ShiftPackingSnapshot(
            shift_index=1,
            budget=100,
            total_size=60,
            mandatory_ids=("m1",),
            packed_ids=("m1",),
            priorities={"m1": 10.0},
        ),
    ]
    combined_ok = verify_cross_shift_anchor_fidelity(
        snaps,
        compression_samples=[
            _sample(0, input_bytes=1000, compressed_bytes=400),
            _sample(1, input_bytes=1000, compressed_bytes=410),
        ],
    )
    assert combined_ok.fidelity_ok is True
    assert combined_ok.status == "ok"

    combined_fail = verify_cross_shift_anchor_fidelity(
        snaps,
        compression_samples=[
            _sample(0, input_bytes=1000, compressed_bytes=400),
            _sample(1, input_bytes=1000, compressed_bytes=900),
        ],
    )
    assert combined_fail.fidelity_ok is False
    assert combined_fail.status == "compression_drift"
    assert combined_fail.failing_shift_index == 1
    assert any("ratio bloat" in err for err in combined_fail.errors)
