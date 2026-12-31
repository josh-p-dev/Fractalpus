"""Parity, fail-closed, and fallback tests for freshness_decay_s0 bridge."""

from __future__ import annotations

import math
from typing import Any

import pytest

from fractalpus.world_fabric.freshness_decay import (
    DECISION_EVICT_STALE,
    DECISION_HIT_FRESH,
    DECISION_VERIFY_GEAR1,
    CachedGroundingEntry,
    FreshnessPolicy,
    FreshnessSignals,
)
from fractalpus.world_fabric.native_freshness_decay_bridge import (
    _find_native_binary,
    evaluate_entry_freshness,
    score_freshness_decay,
    score_freshness_decay_stdlib,
)


def _base_payload(**overrides: Any) -> dict[str, Any]:
    policy = FreshnessPolicy()
    payload: dict[str, Any] = {
        "base_confidence": 0.96,
        "source_weight": 1.0,
        "elapsed_seconds": 0.0,
        "half_life_seconds": policy.half_life_seconds,
        "pixel_delta_magnitude": 0.0,
        "pixel_decay_rate": policy.pixel_decay_rate,
        "focus_transitions": 0,
        "focus_decay_rate": policy.focus_decay_rate,
        "input_mutations": 0,
        "input_decay_rate": policy.input_decay_rate,
        "fresh_threshold": policy.fresh_threshold,
        "verify_threshold": policy.verify_threshold,
        "pixel_evict_threshold": policy.pixel_evict_threshold,
        "pixel_verify_threshold": policy.pixel_verify_threshold,
        "focus_evict_threshold": policy.focus_evict_threshold,
        "input_evict_threshold": policy.input_evict_threshold,
    }
    payload.update(overrides)
    return payload


def _assert_matches_decision(result: dict[str, Any], expected: Any) -> None:
    assert result["ok"] is True
    assert result["error"] == ""
    assert result["decision"] == expected.decision
    assert result["reason"] == expected.reason
    for key in (
        "effective_confidence",
        "base_confidence",
        "source_weight",
        "age_factor",
        "pixel_penalty",
        "focus_penalty",
        "input_penalty",
        "elapsed_seconds",
    ):
        assert math.isclose(
            result[key],
            getattr(expected, key),
            rel_tol=1e-9,
            abs_tol=1e-9,
        ), f"Mismatch on {key}: got {result[key]!r}, expected {getattr(expected, key)!r}"


class TestStdlibParity:
    def test_hit_fresh_stable(self) -> None:
        policy = FreshnessPolicy()
        entry = CachedGroundingEntry("e1", "Submit", 0.98, source="jev", cached_at=10.0)
        signals = FreshnessSignals(elapsed_seconds=1.0)
        expected = policy.evaluate(entry, signals)
        assert expected.decision == DECISION_HIT_FRESH

        res_eval = evaluate_entry_freshness(entry, signals, policy=policy, prefer_native=False)
        assert res_eval["backend"] == "python_stdlib_fallback"
        _assert_matches_decision(res_eval, expected)

        res_score = score_freshness_decay_stdlib(
            _base_payload(base_confidence=0.98, source_weight=1.0, elapsed_seconds=1.0)
        )
        _assert_matches_decision(res_score, expected)

    @pytest.mark.parametrize(
        ("signals", "expected_reason_part"),
        [
            (FreshnessSignals(pixel_delta_magnitude=0.05, elapsed_seconds=1.0), "pixel_perturbation"),
            (FreshnessSignals(focus_transitions=1, elapsed_seconds=1.0), "focus_transition"),
            (FreshnessSignals(input_mutations=1, elapsed_seconds=1.0), "input_mutation"),
            (FreshnessSignals(elapsed_seconds=12.0), "below_fresh_threshold"),
        ],
    )
    def test_verify_gear1_cases(
        self,
        signals: FreshnessSignals,
        expected_reason_part: str,
    ) -> None:
        policy = FreshnessPolicy()
        entry = CachedGroundingEntry("e2", "OK", 0.95, source="jev", cached_at=0.0)
        expected = policy.evaluate(entry, signals)
        assert expected.decision == DECISION_VERIFY_GEAR1
        assert expected_reason_part in expected.reason

        res = evaluate_entry_freshness(entry, signals, policy=policy, prefer_native=False)
        _assert_matches_decision(res, expected)

    @pytest.mark.parametrize(
        ("base_confidence", "signals", "expected_reason_part"),
        [
            (0.99, FreshnessSignals(pixel_delta_magnitude=0.45), "pixel_delta_evict_threshold"),
            (0.99, FreshnessSignals(focus_transitions=3), "focus_evict_threshold"),
            (0.99, FreshnessSignals(input_mutations=2), "input_evict_threshold"),
            (0.40, FreshnessSignals(elapsed_seconds=0.0), "below_verify_threshold"),
        ],
    )
    def test_evict_stale_cases(
        self,
        base_confidence: float,
        signals: FreshnessSignals,
        expected_reason_part: str,
    ) -> None:
        policy = FreshnessPolicy()
        entry = CachedGroundingEntry("e3", "Cancel", base_confidence, source="jev", cached_at=0.0)
        expected = policy.evaluate(entry, signals)
        assert expected.decision == DECISION_EVICT_STALE
        assert expected_reason_part in expected.reason

        res = evaluate_entry_freshness(entry, signals, policy=policy, prefer_native=False)
        _assert_matches_decision(res, expected)

    @pytest.mark.parametrize("source", ["jev", "uia", "som", "unknown_source"])
    def test_source_weights_parity(self, source: str) -> None:
        policy = FreshnessPolicy()
        entry = CachedGroundingEntry("e4", "Field", 0.95, source=source, cached_at=0.0)
        signals = FreshnessSignals(elapsed_seconds=2.5)
        expected = policy.evaluate(entry, signals)

        res = evaluate_entry_freshness(entry, signals, policy=policy, prefer_native=False)
        _assert_matches_decision(res, expected)

    def test_now_ts_elapsed_computation(self) -> None:
        policy = FreshnessPolicy()
        entry = CachedGroundingEntry("e5", "Link", 0.96, source="uia", cached_at=100.0)
        expected = policy.evaluate(entry, now_ts=115.5)
        assert math.isclose(expected.elapsed_seconds, 15.5, abs_tol=1e-9)

        res = evaluate_entry_freshness(entry, policy=policy, now_ts=115.5, prefer_native=False)
        _assert_matches_decision(res, expected)


class TestFailClosedValidation:
    @pytest.mark.parametrize(
        "field_name",
        [
            "base_confidence",
            "source_weight",
            "elapsed_seconds",
            "half_life_seconds",
            "pixel_delta_magnitude",
            "pixel_decay_rate",
            "focus_decay_rate",
            "input_decay_rate",
            "fresh_threshold",
            "verify_threshold",
            "pixel_evict_threshold",
            "pixel_verify_threshold",
        ],
    )
    @pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf")])
    def test_rejects_non_finite_values(self, field_name: str, bad_value: float) -> None:
        res = score_freshness_decay_stdlib(_base_payload(**{field_name: bad_value}))
        assert res["ok"] is False
        assert res["error"]

    @pytest.mark.parametrize("half_life", [0.0, -1.0, -100.5])
    def test_rejects_non_positive_half_life(self, half_life: float) -> None:
        res = score_freshness_decay_stdlib(_base_payload(half_life_seconds=half_life))
        assert res["ok"] is False
        assert res["error"]

    @pytest.mark.parametrize(
        "field_name",
        [
            "elapsed_seconds",
            "pixel_decay_rate",
            "focus_decay_rate",
            "input_decay_rate",
        ],
    )
    def test_rejects_negative_elapsed_or_rates(self, field_name: str) -> None:
        res = score_freshness_decay_stdlib(_base_payload(**{field_name: -0.01}))
        assert res["ok"] is False
        assert res["error"]

    def test_rejects_inverted_confidence_thresholds(self) -> None:
        res = score_freshness_decay_stdlib(
            _base_payload(fresh_threshold=0.3, verify_threshold=0.5)
        )
        assert res["ok"] is False
        assert res["error"]

    def test_rejects_inverted_pixel_thresholds(self) -> None:
        res = score_freshness_decay_stdlib(
            _base_payload(pixel_evict_threshold=0.05, pixel_verify_threshold=0.2)
        )
        assert res["ok"] is False
        assert res["error"]


class TestNativeBackendFallback:
    def test_unset_env_falls_back_when_no_binary(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("FRACTALPUS_FRESHNESS_DECAY_S0_BIN", raising=False)
        res = score_freshness_decay(_base_payload(), prefer_native=True)
        assert res["ok"] is True
        if _find_native_binary() is None:
            assert res["backend"] == "python_stdlib_fallback"
        else:
            stdlib = score_freshness_decay_stdlib(_base_payload())
            assert res["decision"] == stdlib["decision"]
            assert math.isclose(
                res["effective_confidence"],
                stdlib["effective_confidence"],
                rel_tol=1e-9,
                abs_tol=1e-9,
            )

    def test_nonexistent_env_path_falls_back(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(
            "FRACTALPUS_FRESHNESS_DECAY_S0_BIN",
            "does_not_exist_freshness_decay_s0_binary",
        )
        res = score_freshness_decay(_base_payload(), prefer_native=True)
        assert res["ok"] is True
        assert res["backend"] == "python_stdlib_fallback"

    def test_native_binary_matches_stdlib_if_present(self) -> None:
        binary = _find_native_binary()
        if binary is None:
            pytest.skip("native freshness_decay_s0 binary not built in this environment")
        payload = _base_payload(
            base_confidence=0.92,
            source_weight=0.92,
            elapsed_seconds=5.0,
            pixel_delta_magnitude=0.04,
            focus_transitions=1,
        )
        native_res = score_freshness_decay(payload, prefer_native=True)
        stdlib_res = score_freshness_decay_stdlib(payload)
        assert native_res["ok"] is True
        assert native_res["decision"] == stdlib_res["decision"]
        assert math.isclose(
            native_res["effective_confidence"],
            stdlib_res["effective_confidence"],
            rel_tol=1e-9,
            abs_tol=1e-9,
        )


def test_evaluate_entry_freshness_native_live_entrypoint() -> None:
    """Verify the live freshness_decay.py wrapper delegates cleanly."""
    from fractalpus.world_fabric.freshness_decay import evaluate_entry_freshness_native

    entry = CachedGroundingEntry(
        entry_id="live-wrap-1",
        label="Save",
        base_confidence=0.95,
        source="jev",
    )
    signals = FreshnessSignals(
        pixel_delta_magnitude=0.0,
        focus_transitions=0,
        input_mutations=0,
        elapsed_seconds=5.0,
    )
    policy = FreshnessPolicy()
    expected = policy.evaluate(entry, signals)
    actual = evaluate_entry_freshness_native(
        entry, signals, policy=policy, prefer_native=False
    )
    assert actual["ok"] is True
    assert actual["backend"] == "python_stdlib_fallback"
    assert actual["decision"] == expected.decision
    assert math.isclose(
        actual["effective_confidence"],
        expected.effective_confidence,
        rel_tol=1e-9,
        abs_tol=1e-9,
    )
