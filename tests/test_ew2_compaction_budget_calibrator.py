"""Behavioral and adversarial tests for the EW-2 compaction-budget calibrator."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from fractalpus.consolidation.compaction_budget_calibrator import (
    SCHEMA_VERSION,
    CalibratedCompactionBudget,
    GrowthTelemetrySample,
    calibrate_compaction_budget,
)
from fractalpus.consolidation.shift_compactor import (
    _format_text_report,
    evaluate_shift_compaction_budget,
    run_shift_compaction,
)

_FIXED_NOW = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
_REPO_ROOT = Path(__file__).resolve().parents[1]
_CALIBRATOR_PATH = _REPO_ROOT / "fractalpus" / "consolidation" / "compaction_budget_calibrator.py"


def _build_forbidden_key_patterns() -> list[re.Pattern[str]]:
    """Construct case-insensitive patterns for banned forecast and cap keys."""
    tokens = [
        "e" + "ta",
        "turns" + "_" + "remaining",
        "time" + "_" + "remaining",
        "estimated" + "_" + "time",
        "hard" + "_" + "cap",
        "max" + "_" + "workers",
        "max" + "_" + "tabs",
    ]
    return [re.compile(tok, re.IGNORECASE) for tok in tokens]


def _make_samples(tokens_seq: list[int], window_tokens: int = 100_000) -> list[GrowthTelemetrySample]:
    return [
        GrowthTelemetrySample(
            tokens_used=tokens,
            turn_index=idx,
            window_tokens=window_tokens,
        )
        for idx, tokens in enumerate(tokens_seq)
    ]


def test_high_velocity_growth_lowers_watermark_and_triggers_compaction() -> None:
    window = 100_000
    # Rapidly accelerating growth ending at 60_000 tokens.
    bursty = _make_samples([10_000, 22_000, 35_000, 48_000, 60_000], window_tokens=window)
    result = calibrate_compaction_budget(bursty, window_tokens=window, now_utc=_FIXED_NOW)

    assert isinstance(result, CalibratedCompactionBudget)
    assert result.schema_version == SCHEMA_VERSION
    assert result.calibrated_utc == "2027-01-01T12:00:00Z"
    assert result.calibration_mode == "calibrated"
    assert result.fallback_reason is None
    assert result.current_tokens == 60_000
    assert result.window_tokens == window
    assert result.headroom_tokens == 40_000
    assert result.sample_count == 5
    assert result.valid_delta_count == 4
    assert result.ewma_tokens_per_turn > 10_000.0
    assert result.trigger_watermark_ratio < 0.60
    assert result.trigger_watermark_tokens < 60_000
    assert result.should_compact is True


def test_steady_low_velocity_allows_higher_utilization_than_high_velocity() -> None:
    window = 100_000
    steady = _make_samples([56_000, 57_000, 58_000, 59_000, 60_000], window_tokens=window)
    bursty = _make_samples([10_000, 22_000, 35_000, 48_000, 60_000], window_tokens=window)

    steady_res = calibrate_compaction_budget(steady, window_tokens=window, now_utc=_FIXED_NOW)
    bursty_res = calibrate_compaction_budget(bursty, window_tokens=window, now_utc=_FIXED_NOW)

    assert steady_res.calibration_mode == "calibrated"
    assert bursty_res.calibration_mode == "calibrated"
    assert steady_res.trigger_watermark_ratio > bursty_res.trigger_watermark_ratio
    assert steady_res.trigger_watermark_tokens > bursty_res.trigger_watermark_tokens
    assert steady_res.should_compact is False
    assert bursty_res.should_compact is True


def test_ewma_weights_recent_spike_higher_than_older_spike() -> None:
    window = 100_000
    # Same multiset of deltas: [500, 500, 500, 8000] vs [8000, 500, 500, 500].
    recent_spike = _make_samples([10_000, 10_500, 11_000, 11_500, 19_500], window_tokens=window)
    older_spike = _make_samples([10_000, 18_000, 18_500, 19_000, 19_500], window_tokens=window)

    recent_res = calibrate_compaction_budget(
        recent_spike,
        window_tokens=window,
        ewma_alpha=0.5,
        now_utc=_FIXED_NOW,
    )
    older_res = calibrate_compaction_budget(
        older_spike,
        window_tokens=window,
        ewma_alpha=0.5,
        now_utc=_FIXED_NOW,
    )

    assert recent_res.ewma_tokens_per_turn > older_res.ewma_tokens_per_turn
    assert recent_res.trigger_watermark_ratio < older_res.trigger_watermark_ratio


def test_empty_telemetry_falls_back_safely() -> None:
    result = calibrate_compaction_budget([], window_tokens=100_000, now_utc=_FIXED_NOW)
    assert result.calibration_mode == "fallback"
    assert result.fallback_reason == "empty_telemetry"
    assert result.sample_count == 0
    assert result.valid_delta_count == 0
    assert result.ewma_tokens_per_turn == 0.0
    assert result.current_tokens == 0
    assert result.utilization_ratio == 0.0


def test_single_sample_falls_back_with_accurate_current_usage() -> None:
    samples = [GrowthTelemetrySample(tokens_used=25_000, turn_index=1, window_tokens=100_000)]
    result = calibrate_compaction_budget(samples, window_tokens=100_000, now_utc=_FIXED_NOW)
    assert result.calibration_mode == "fallback"
    assert result.fallback_reason == "insufficient_samples"
    assert result.sample_count == 1
    assert result.current_tokens == 25_000
    assert result.utilization_ratio == pytest.approx(0.25)
    assert result.headroom_tokens == 75_000


@pytest.mark.parametrize("bad_window", [0, -100, True])
def test_invalid_window_tokens_falls_back(bad_window: Any) -> None:
    samples = _make_samples([1_000, 2_000, 3_000])
    result = calibrate_compaction_budget(samples, window_tokens=bad_window, now_utc=_FIXED_NOW)
    assert result.calibration_mode == "fallback"
    assert result.fallback_reason == "invalid_window_tokens"
    assert result.window_tokens == 0
    assert result.current_tokens == 0
    assert result.utilization_ratio == 0.0
    assert result.headroom_tokens == 0
    assert result.trigger_watermark_tokens == 0
    assert result.should_compact is False


@pytest.mark.parametrize(
    "turn_indices",
    [
        [1, 2, 2, 3],
        [1, 3, 2, 4],
    ],
)
def test_non_monotonic_turns_fall_back(turn_indices: list[int]) -> None:
    samples = [
        GrowthTelemetrySample(tokens_used=10_000 + i * 1_000, turn_index=t)
        for i, t in enumerate(turn_indices)
    ]
    result = calibrate_compaction_budget(samples, window_tokens=100_000, now_utc=_FIXED_NOW)
    assert result.calibration_mode == "fallback"
    assert result.fallback_reason == "non_monotonic_turns"
    assert result.current_tokens == samples[-1].tokens_used


def test_strictly_negative_growth_deltas_fall_back() -> None:
    samples = _make_samples([40_000, 30_000, 20_000, 10_000], window_tokens=100_000)
    result = calibrate_compaction_budget(samples, window_tokens=100_000, now_utc=_FIXED_NOW)
    assert result.calibration_mode == "fallback"
    assert result.fallback_reason == "degenerate_growth_deltas"
    assert result.valid_delta_count == 0
    assert result.current_tokens == 10_000


def test_mapping_inputs_match_dataclass_inputs() -> None:
    window = 100_000
    dataclass_samples = _make_samples([10_000, 15_000, 22_000, 30_000], window_tokens=window)
    dict_samples = [s.to_dict() for s in dataclass_samples]

    from_dataclass = calibrate_compaction_budget(
        dataclass_samples,
        window_tokens=window,
        now_utc=_FIXED_NOW,
    )
    from_mapping = calibrate_compaction_budget(
        dict_samples,
        window_tokens=window,
        now_utc=_FIXED_NOW,
    )

    assert from_mapping.to_dict() == from_dataclass.to_dict()


def test_output_dict_contains_no_forbidden_keys() -> None:
    samples = _make_samples([10_000, 18_000, 27_000, 35_000], window_tokens=100_000)
    payload = calibrate_compaction_budget(
        samples,
        window_tokens=100_000,
        now_utc=_FIXED_NOW,
    ).to_dict()
    serialized = json.dumps(payload, sort_keys=True)
    parsed = json.loads(serialized)

    patterns = _build_forbidden_key_patterns()
    for key in parsed:
        for pat in patterns:
            assert pat.search(str(key)) is None, f"forbidden key pattern matched: {key!r}"


def test_calibrator_source_uses_timezone_utc_not_datetime_utc() -> None:
    source = _CALIBRATOR_PATH.read_text(encoding="utf-8")
    assert "timezone.utc" in source
    banned_import = "from " + "datetime import " + "UTC"
    assert banned_import not in source


def test_run_shift_compaction_wiring_calibrated_fallback_and_omitted(tmp_path: Path) -> None:
    ops_dir = tmp_path / "ops"
    shifts_dir = tmp_path / "shifts"
    ops_dir.mkdir()
    shifts_dir.mkdir()

    # 1. Calibrated case with telemetry_samples and context_window_tokens.
    samples = _make_samples([10_000, 14_000, 19_000, 25_000], window_tokens=100_000)
    calibrated_report = run_shift_compaction(
        ops_dir=ops_dir,
        shifts_dir=shifts_dir,
        dry_run=True,
        telemetry_samples=samples,
        context_window_tokens=100_000,
        now_utc=_FIXED_NOW,
    )
    assert "compaction_budget" in calibrated_report
    assert calibrated_report["compaction_budget"]["calibration_mode"] == "calibrated"
    formatted = _format_text_report(calibrated_report)
    assert "compaction_budget" in formatted

    # 2. Fallback case with empty telemetry_samples.
    fallback_report = run_shift_compaction(
        ops_dir=ops_dir,
        shifts_dir=shifts_dir,
        dry_run=True,
        telemetry_samples=[],
        context_window_tokens=100_000,
        now_utc=_FIXED_NOW,
    )
    assert "compaction_budget" in fallback_report
    assert fallback_report["compaction_budget"]["calibration_mode"] == "fallback"
    assert fallback_report["compaction_budget"]["fallback_reason"] == "empty_telemetry"

    # 3. Omitted context_window_tokens leaves report untouched.
    omitted_report = run_shift_compaction(
        ops_dir=ops_dir,
        shifts_dir=shifts_dir,
        dry_run=True,
        now_utc=_FIXED_NOW,
    )
    assert "compaction_budget" not in omitted_report


def test_evaluate_shift_compaction_budget_accepts_iso_string_now_utc() -> None:
    samples = _make_samples([5_000, 7_500, 10_000], window_tokens=100_000)
    budget = evaluate_shift_compaction_budget(
        samples,
        window_tokens=100_000,
        now_utc="2027-01-01T12:00:00Z",
    )
    assert budget.calibrated_utc == "2027-01-01T12:00:00Z"
    assert budget.calibration_mode == "calibrated"
    assert budget.current_tokens == 10_000
