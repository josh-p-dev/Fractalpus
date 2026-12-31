"""Parity, CLI JSON contract, and latency tests for Pure-Blood freshness_decay_s0."""

from __future__ import annotations

import json
import math
import subprocess
import sys
import time
from typing import Any

import pytest

from fractalpus.world_fabric.native_freshness_decay_bridge import (
    _find_native_binary,
    score_freshness_decay_stdlib,
)

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0


def _base_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "base_confidence": 1.0,
        "source_weight": 1.0,
        "elapsed_seconds": 0.0,
        "half_life_seconds": 30.0,
        "pixel_delta_magnitude": 0.0,
        "pixel_decay_rate": 2.0,
        "focus_transitions": 0,
        "focus_decay_rate": 0.35,
        "input_mutations": 0,
        "input_decay_rate": 0.55,
        "fresh_threshold": 0.78,
        "verify_threshold": 0.42,
        "pixel_evict_threshold": 0.45,
        "pixel_verify_threshold": 0.02,
        "focus_evict_threshold": 3,
        "input_evict_threshold": 2,
    }
    payload.update(overrides)
    return payload


_PARITY_CASES: list[tuple[str, dict[str, Any]]] = [
    ("hit_fresh_zero_age", _base_payload(base_confidence=0.98)),
    ("half_life_exact", _base_payload(elapsed_seconds=30.0)),
    ("two_half_lives_evict", _base_payload(elapsed_seconds=60.0)),
    ("pixel_verify_threshold", _base_payload(pixel_delta_magnitude=0.02)),
    ("pixel_evict_threshold", _base_payload(pixel_delta_magnitude=0.45)),
    ("focus_verify_one", _base_payload(focus_transitions=1)),
    ("focus_evict_three", _base_payload(focus_transitions=3)),
    ("input_verify_one", _base_payload(input_mutations=1)),
    ("input_evict_two", _base_payload(input_mutations=2)),
    ("clamped_over_one", _base_payload(base_confidence=1.4, source_weight=1.2)),
    ("huge_elapsed_evict", _base_payload(elapsed_seconds=1e9)),
]


@pytest.mark.parametrize(("name", "payload"), _PARITY_CASES)
def test_stdlib_reference_contract_and_bounds(name: str, payload: dict[str, Any]) -> None:
    res = score_freshness_decay_stdlib(payload)
    assert res["ok"] is True, f"{name}: {res}"
    assert res["decision"] in {"hit_fresh", "verify_gear1", "evict_stale"}
    assert 0.0 <= res["effective_confidence"] <= 1.0
    assert 0.0 <= res["age_factor"] <= 1.0
    assert math.isfinite(res["effective_confidence"])


def test_stdlib_reference_fail_closed_invalid_inputs() -> None:
    assert score_freshness_decay_stdlib(_base_payload(half_life_seconds=0.0))["ok"] is False
    assert score_freshness_decay_stdlib(_base_payload(elapsed_seconds=-1.0))["ok"] is False
    assert (
        score_freshness_decay_stdlib(
            _base_payload(fresh_threshold=0.3, verify_threshold=0.5)
        )["ok"]
        is False
    )
    assert (
        score_freshness_decay_stdlib(
            _base_payload(pixel_evict_threshold=0.01, pixel_verify_threshold=0.05)
        )["ok"]
        is False
    )
    assert (
        score_freshness_decay_stdlib(_base_payload(base_confidence=float("nan")))["ok"]
        is False
    )


def test_native_cli_health_and_parity_receipt() -> None:
    native_bin = _find_native_binary()
    if native_bin is None:
        pytest.skip(
            "freshness_decay_s0 native binary not built on this host "
            "(checked PATH, FRACTALPUS_FRESHNESS_DECAY_S0_BIN, and "
            "fractalpus-native/freshness_decay_s0/build/)"
        )

    health = subprocess.run(
        [native_bin, "health"],
        capture_output=True,
        text=True,
        check=False,
        creationflags=_CREATE_NO_WINDOW,
    )
    assert health.returncode == 0
    health_data = json.loads(health.stdout)
    assert health_data["ok"] is True
    assert health_data["package"] == "freshness_decay_s0"
    assert health_data["unsafe_used"] is False

    unknown = subprocess.run(
        [native_bin, "bogus-cmd"],
        capture_output=True,
        text=True,
        check=False,
        creationflags=_CREATE_NO_WINDOW,
    )
    assert unknown.returncode == 2

    native_ns = 0
    py_ns = 0
    for name, payload in _PARITY_CASES:
        t0 = time.perf_counter_ns()
        expected = score_freshness_decay_stdlib(payload)
        py_ns += time.perf_counter_ns() - t0

        t1 = time.perf_counter_ns()
        proc = subprocess.run(
            [native_bin, "eval", json.dumps(payload)],
            capture_output=True,
            text=True,
            check=False,
            creationflags=_CREATE_NO_WINDOW,
        )
        native_ns += time.perf_counter_ns() - t1

        assert proc.returncode == 0, f"{name}: {proc.stderr}"
        actual = json.loads(proc.stdout)
        assert actual["ok"] is True
        assert actual["backend"] == "blood_s0"
        assert actual["decision"] == expected["decision"], name
        assert actual["reason"] == expected["reason"], name
        assert math.isclose(
            actual["effective_confidence"],
            expected["effective_confidence"],
            rel_tol=1e-9,
            abs_tol=1e-9,
        ), name
        assert math.isclose(
            actual["age_factor"], expected["age_factor"], rel_tol=1e-9, abs_tol=1e-9
        ), name

    assert py_ns >= 0 and native_ns >= 0
