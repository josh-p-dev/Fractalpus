"""Parity tests for Pure-Blood S0 freshness-decay half-life evaluator (BN-3 #8199)."""

from __future__ import annotations

import math

import pytest

from fractalpus.world_fabric.native_freshness_decay_bridge import (
    _find_native_binary,
    evaluate_half_life_decay,
    evaluate_half_life_decay_stdlib,
    score_freshness_decay_stdlib,
)


def _base_payload(**overrides: object) -> dict[str, object]:
    data: dict[str, object] = {
        "base_confidence": 1.0,
        "source_weight": 1.0,
        "elapsed_seconds": 0.0,
        "half_life_seconds": 30.0,
        "fresh_threshold": 0.78,
        "verify_threshold": 0.42,
    }
    data.update(overrides)
    return data


def test_half_life_decay_stdlib_exact_halves() -> None:
    r0 = evaluate_half_life_decay_stdlib(_base_payload(elapsed_seconds=0.0))
    assert r0["ok"] is True
    assert r0["decision"] == "hit_fresh"
    assert r0["reason"] == "fresh_and_stable"
    assert math.isclose(r0["age_factor"], 1.0, abs_tol=1e-9)
    assert math.isclose(r0["half_lives_elapsed"], 0.0, abs_tol=1e-9)

    r1 = evaluate_half_life_decay_stdlib(_base_payload(elapsed_seconds=30.0))
    assert r1["ok"] is True
    assert r1["decision"] == "verify_gear1"
    assert r1["reason"] == "below_fresh_threshold"
    assert math.isclose(r1["age_factor"], 0.5, abs_tol=1e-9)
    assert math.isclose(r1["half_lives_elapsed"], 1.0, abs_tol=1e-9)
    assert math.isclose(r1["effective_confidence"], 0.5, abs_tol=1e-9)

    r2 = evaluate_half_life_decay_stdlib(_base_payload(elapsed_seconds=60.0))
    assert r2["ok"] is True
    assert r2["decision"] == "evict_stale"
    assert r2["reason"] == "below_verify_threshold"
    assert math.isclose(r2["age_factor"], 0.25, abs_tol=1e-9)
    assert math.isclose(r2["half_lives_elapsed"], 2.0, abs_tol=1e-9)


def test_half_life_decay_matches_score_freshness_decay_stdlib() -> None:
    for elapsed in (0.0, 5.0, 15.0, 30.0, 45.0, 90.0):
        payload = _base_payload(
            base_confidence=0.92,
            source_weight=0.95,
            elapsed_seconds=elapsed,
            half_life_seconds=25.0,
        )
        hl = evaluate_half_life_decay_stdlib(payload)
        full = score_freshness_decay_stdlib(
            {
                **payload,
                "pixel_delta_magnitude": 0.0,
                "focus_transitions": 0,
                "input_mutations": 0,
            }
        )
        assert hl["ok"] is True
        assert full["ok"] is True
        assert hl["decision"] == full["decision"]
        assert math.isclose(hl["age_factor"], full["age_factor"], abs_tol=1e-9)
        assert math.isclose(
            hl["effective_confidence"], full["effective_confidence"], abs_tol=1e-9
        )


def test_half_life_decay_invalid_inputs_fail_closed() -> None:
    r_bad_hl = evaluate_half_life_decay_stdlib(_base_payload(half_life_seconds=0.0))
    assert r_bad_hl["ok"] is False
    assert r_bad_hl["error"] == "invalid_half_life"

    r_neg = evaluate_half_life_decay_stdlib(_base_payload(elapsed_seconds=-0.5))
    assert r_neg["ok"] is False
    assert r_neg["error"] == "negative_elapsed_seconds"

    r_thresh = evaluate_half_life_decay_stdlib(
        _base_payload(fresh_threshold=0.3, verify_threshold=0.5)
    )
    assert r_thresh["ok"] is False
    assert r_thresh["error"] == "fresh_below_verify_threshold"

    r_nan = evaluate_half_life_decay_stdlib(_base_payload(elapsed_seconds=float("nan")))
    assert r_nan["ok"] is False
    assert r_nan["error"] == "non_finite_numeric_field"


def test_half_life_decay_native_parity_when_binary_present() -> None:
    if _find_native_binary() is None:
        pytest.skip("freshness_decay_s0 native binary not built in this environment")

    for elapsed in (0.0, 12.5, 30.0, 60.0):
        payload = _base_payload(
            base_confidence=0.95,
            source_weight=0.92,
            elapsed_seconds=elapsed,
            half_life_seconds=30.0,
        )
        native = evaluate_half_life_decay(payload, prefer_native=True)
        stdlib = evaluate_half_life_decay_stdlib(payload)
        assert native["ok"] is True
        assert native["backend"] == "blood_s0"
        assert native["decision"] == stdlib["decision"]
        assert native["reason"] == stdlib["reason"]
        assert math.isclose(native["age_factor"], stdlib["age_factor"], abs_tol=1e-9)
        assert math.isclose(
            native["effective_confidence"],
            stdlib["effective_confidence"],
            abs_tol=1e-9,
        )
