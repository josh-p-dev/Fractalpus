"""Real behavioral hardening tests for SmartScript v2 canary & deopt auto-healer."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from fractalpus.smartscripts.canary import (
    compare_shadow_vs_baseline,
    quarantine_on_repeated_divergence,
    validate_canary_pass_gate,
)
from fractalpus.smartscripts.deopt_auto_healer import (
    compute_recommended_timeout_s,
    dedup_pending_pre_invocation_notices,
    record_shadow_failure_and_maybe_quarantine,
)


def test_validate_canary_pass_gate_rejects_non_finite_and_bool() -> None:
    for bad_metrics in (
        None,
        {},
        {"samples": 5, "pass_rate": float("nan")},
        {"samples": 5, "pass_rate": float("inf")},
        {"samples": 5, "error_rate": float("-inf")},
        {"samples": 5, "latency_ms": float("nan")},
        {"samples": True, "pass_rate": 1.0},
        {"samples": 5, "pass_rate": True},
        {"samples": 5, "error_rate": False},
        {"sample_count": False, "pass_rate": 1.0},
    ):
        ok, reason = validate_canary_pass_gate(bad_metrics)
        assert ok is False, f"Expected rejection for {bad_metrics!r}, got ok=True"
        assert reason

    ok, reason = validate_canary_pass_gate(
        {"samples": 3, "pass_rate": 1.0, "error_rate": 0.0}
    )
    assert ok is True
    assert reason == "ok"


def test_compare_shadow_vs_baseline_rejects_non_finite_even_when_equal() -> None:
    inf_receipt = compare_shadow_vs_baseline(
        "skill-inf", {"score": float("inf")}, {"score": float("inf")}
    )
    assert inf_receipt.matched is False
    assert any(d.get("kind") == "non_finite_value" for d in inf_receipt.diffs)

    nan_receipt = compare_shadow_vs_baseline(
        "skill-nan", {"score": float("nan")}, {"score": float("nan")}
    )
    assert nan_receipt.matched is False
    assert any(d.get("kind") == "non_finite_value" for d in nan_receipt.diffs)

    ok_receipt = compare_shadow_vs_baseline(
        "skill-ok", {"score": 1.25}, {"score": 1.25}
    )
    assert ok_receipt.matched is True
    assert ok_receipt.divergence_kind == "none"


def test_quarantine_on_repeated_divergence_validates_threshold_and_corrupt_count(
    tmp_path: Path,
) -> None:
    mismatch = compare_shadow_vs_baseline("sk", {"a": 1}, {"a": 2})

    for bad_threshold in (0, -1, True, False, 1.5, "2"):
        with pytest.raises(ValueError, match="divergence_threshold"):
            quarantine_on_repeated_divergence(
                "sk", mismatch, store_dir=tmp_path, divergence_threshold=bad_threshold  # type: ignore[arg-type]
            )

    sdir = tmp_path / "sk"
    sdir.mkdir(parents=True, exist_ok=True)
    for corrupt in ("abc", True, -2, 1.5):
        (sdir / "health.json").write_text(
            json.dumps({"shadow_divergence_count": corrupt}), encoding="utf-8"
        )
        with pytest.raises(ValueError, match="shadow_divergence_count"):
            quarantine_on_repeated_divergence(
                "sk", mismatch, store_dir=tmp_path, divergence_threshold=2
            )

    (sdir / "health.json").write_text(json.dumps({}), encoding="utf-8")
    r1 = quarantine_on_repeated_divergence(
        "sk", mismatch, store_dir=tmp_path, divergence_threshold=2
    )
    assert r1["quarantined"] is False
    assert r1["divergence_count"] == 1
    r2 = quarantine_on_repeated_divergence(
        "sk", mismatch, store_dir=tmp_path, divergence_threshold=2
    )
    assert r2["quarantined"] is True
    assert r2["divergence_count"] == 2


def test_compute_recommended_timeout_s_rejects_non_finite_and_invalid() -> None:
    for bad_base in (0, -5.0, float("nan"), float("inf"), float("-inf"), True, "15"):
        with pytest.raises(ValueError, match="base_timeout_s"):
            compute_recommended_timeout_s(base_timeout_s=bad_base)  # type: ignore[arg-type]

    for bad_step_t in (0, -1.0, float("nan"), float("inf"), False, "bad"):
        with pytest.raises(ValueError, match="timeout"):
            compute_recommended_timeout_s([{"step_index": 0, "timeout_s": bad_step_t}])

    val = compute_recommended_timeout_s([{"step_index": 0, "timeout_s": 10.0}, {}])
    assert math.isfinite(val)
    assert val == 30.0


def test_dedup_pending_pre_invocation_notices_drops_non_finite_ts() -> None:
    for bad_ttl in (-1.0, float("nan"), float("inf"), True):
        with pytest.raises(ValueError, match="ttl_seconds"):
            dedup_pending_pre_invocation_notices([], ttl_seconds=bad_ttl)  # type: ignore[arg-type]

    for bad_now in (float("nan"), float("inf"), False):
        with pytest.raises(ValueError, match="now_ts"):
            dedup_pending_pre_invocation_notices([], now_ts=bad_now)  # type: ignore[arg-type]

    notices = [
        {"key": "nan", "ts": float("nan")},
        {"key": "inf", "ts": float("inf")},
        {"key": "bool", "ts": True},
        {"key": "old", "ts": 100.0},
        {"key": "fresh", "ts": 950.0},
        {"key": "fresh", "ts": 990.0},
    ]
    kept = dedup_pending_pre_invocation_notices(notices, ttl_seconds=100.0, now_ts=1000.0)
    assert [n["key"] for n in kept] == ["fresh"]


def test_record_shadow_failure_validates_threshold_and_corrupt_count(tmp_path: Path) -> None:
    for bad_threshold in (0, -2, True, 2.5):
        with pytest.raises(ValueError, match="failure_threshold"):
            record_shadow_failure_and_maybe_quarantine(
                tmp_path,
                "sk",
                shadow_details={"error": "boom"},
                failure_threshold=bad_threshold,  # type: ignore[arg-type]
            )

    sdir = tmp_path / "sk"
    sdir.mkdir(parents=True, exist_ok=True)
    for corrupt in ("bad", False, -1):
        (sdir / "health.json").write_text(
            json.dumps({"shadow_failure_count": corrupt}), encoding="utf-8"
        )
        with pytest.raises(ValueError, match="shadow_failure_count"):
            record_shadow_failure_and_maybe_quarantine(
                tmp_path, "sk", shadow_details={"error": "boom"}, failure_threshold=2
            )

    (sdir / "health.json").write_text(json.dumps({}), encoding="utf-8")
    r1 = record_shadow_failure_and_maybe_quarantine(
        tmp_path, "sk", shadow_details={"error": "boom"}, failure_threshold=2
    )
    assert r1["quarantined"] is False
    assert r1["shadow_failure_count"] == 1
    r2 = record_shadow_failure_and_maybe_quarantine(
        tmp_path, "sk", shadow_details={"error": "boom"}, failure_threshold=2
    )
    assert r2["quarantined"] is True
    assert r2["shadow_failure_count"] == 2
