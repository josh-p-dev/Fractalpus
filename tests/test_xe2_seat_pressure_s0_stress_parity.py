"""Stress, burst, 100+ seat, boundary, and u64 parity tests for seat_pressure_s0."""

from __future__ import annotations

import pytest

from fractalpus.desktop_pool.native_seat_pressure_bridge import (
    ENGINE_NAME,
    evaluate_seat_pressure,
    evaluate_seat_pressure_python,
    find_seat_pressure_binary,
)

BURST_SEAT_COUNTS = (100, 128, 256, 512, 1024, 10_000)
U64_MAX = (1 << 64) - 1
LARGE_U64_VALUES = (
    1_000_000,
    (1 << 31) - 1,
    1 << 32,
    (1 << 53) - 1,
    U64_MAX // 2,
    U64_MAX - 1,
    U64_MAX,
)

PARITY_KEYS = (
    "ok",
    "engine",
    "decision",
    "reason",
    "requested_seats",
    "admitted_seats",
    "recommended_delay_ms",
)


def _assert_optional_native_parity(py_res: dict[str, object], **kwargs: object) -> None:
    binary = find_seat_pressure_binary()
    if binary is None:
        return
    native_res = evaluate_seat_pressure(binary_path=binary, **kwargs)  # type: ignore[arg-type]
    assert native_res["backend"] != py_res["backend"] or native_res["backend"] == "blood"
    for key in PARITY_KEYS:
        assert native_res[key] == py_res[key], f"parity mismatch on {key}: {kwargs}"


@pytest.mark.parametrize("requested_seats", BURST_SEAT_COUNTS)
def test_burst_pressure_curves_100_plus_seats(requested_seats: int) -> None:
    scenarios: list[tuple[str, dict[str, object], str, str, int]] = [
        (
            "healthy",
            {"requested_seats": requested_seats, "ram_used_pct": 35.0, "cpu_used_pct": 25.0},
            "admit",
            "healthy",
            requested_seats,
        ),
        (
            "ram_pressure",
            {"requested_seats": requested_seats, "ram_used_pct": 88.0, "cpu_used_pct": 30.0},
            "throttle",
            "ram_pressure",
            requested_seats // 2,
        ),
        (
            "cpu_pressure",
            {"requested_seats": requested_seats, "ram_used_pct": 40.0, "cpu_used_pct": 90.0},
            "throttle",
            "cpu_pressure",
            requested_seats // 2,
        ),
        (
            "ram_and_cpu_pressure",
            {"requested_seats": requested_seats, "ram_used_pct": 88.0, "cpu_used_pct": 90.0},
            "throttle",
            "ram_and_cpu_pressure",
            requested_seats // 2,
        ),
        (
            "critical_ram",
            {"requested_seats": requested_seats, "ram_used_pct": 95.0, "cpu_used_pct": 20.0},
            "throttle",
            "ram_pressure",
            0,
        ),
        (
            "critical_cpu",
            {"requested_seats": requested_seats, "ram_used_pct": 20.0, "cpu_used_pct": 95.0},
            "throttle",
            "cpu_pressure",
            0,
        ),
        (
            "critical_both",
            {"requested_seats": requested_seats, "ram_used_pct": 97.5, "cpu_used_pct": 96.0},
            "throttle",
            "ram_and_cpu_pressure",
            0,
        ),
        (
            "backoff_429",
            {
                "requested_seats": requested_seats,
                "ram_used_pct": 20.0,
                "cpu_used_pct": 15.0,
                "retry_after_ms": 2500,
                "rate_limited": True,
            },
            "backoff",
            "rate_limited_429",
            0,
        ),
    ]

    for label, kwargs, expected_decision, expected_reason, expected_admitted in scenarios:
        res = evaluate_seat_pressure_python(**kwargs)  # type: ignore[arg-type]
        assert res["ok"] is True, label
        assert res["engine"] == ENGINE_NAME, label
        assert res["decision"] == expected_decision, label
        assert res["reason"] == expected_reason, label
        assert res["requested_seats"] == requested_seats, label
        assert res["admitted_seats"] == expected_admitted, label
        if expected_decision == "admit":
            assert res["recommended_delay_ms"] == 0, label
        elif expected_decision == "backoff":
            assert res["recommended_delay_ms"] == 2500, label
        else:
            assert res["recommended_delay_ms"] > 0, label
        _assert_optional_native_parity(res, **kwargs)


@pytest.mark.parametrize(
    ("ram_pct", "cpu_pct", "expected_decision", "expected_reason", "expected_admitted"),
    [
        (84.99, 84.99, "admit", "healthy", 100),
        (85.0, 20.0, "throttle", "ram_pressure", 50),
        (85.01, 20.0, "throttle", "ram_pressure", 50),
        (20.0, 85.0, "throttle", "cpu_pressure", 50),
        (20.0, 85.01, "throttle", "cpu_pressure", 50),
        (94.99, 20.0, "throttle", "ram_pressure", 50),
        (95.0, 20.0, "throttle", "ram_pressure", 0),
        (20.0, 94.99, "throttle", "cpu_pressure", 50),
        (20.0, 95.0, "throttle", "cpu_pressure", 0),
        (94.99, 94.99, "throttle", "ram_and_cpu_pressure", 50),
        (95.0, 95.0, "throttle", "ram_and_cpu_pressure", 0),
    ],
)
def test_exact_threshold_boundaries(
    ram_pct: float,
    cpu_pct: float,
    expected_decision: str,
    expected_reason: str,
    expected_admitted: int,
) -> None:
    kwargs: dict[str, object] = {
        "requested_seats": 100,
        "ram_used_pct": ram_pct,
        "cpu_used_pct": cpu_pct,
    }
    res = evaluate_seat_pressure_python(**kwargs)  # type: ignore[arg-type]
    assert res["ok"] is True
    assert res["decision"] == expected_decision
    assert res["reason"] == expected_reason
    assert res["admitted_seats"] == expected_admitted
    _assert_optional_native_parity(res, **kwargs)


@pytest.mark.parametrize(
    ("requested_seats", "expected_halved"),
    [
        (101, 50),
        (127, 63),
        (255, 127),
        (1001, 500),
    ],
)
def test_odd_seat_halving_under_pressure(requested_seats: int, expected_halved: int) -> None:
    kwargs: dict[str, object] = {
        "requested_seats": requested_seats,
        "ram_used_pct": 88.0,
        "cpu_used_pct": 30.0,
    }
    res = evaluate_seat_pressure_python(**kwargs)  # type: ignore[arg-type]
    assert res["ok"] is True
    assert res["decision"] == "throttle"
    assert res["admitted_seats"] == expected_halved
    _assert_optional_native_parity(res, **kwargs)


@pytest.mark.parametrize(
    ("requested_seats", "ram_pct", "expected_admitted"),
    [
        (0, 20.0, 0),
        (0, 88.0, 0),
        (1, 20.0, 1),
        (1, 88.0, 1),
        (1, 96.0, 0),
    ],
)
def test_zero_and_one_seat_floor(
    requested_seats: int,
    ram_pct: float,
    expected_admitted: int,
) -> None:
    kwargs: dict[str, object] = {
        "requested_seats": requested_seats,
        "ram_used_pct": ram_pct,
        "cpu_used_pct": 20.0,
    }
    res = evaluate_seat_pressure_python(**kwargs)  # type: ignore[arg-type]
    assert res["ok"] is True
    assert res["requested_seats"] == requested_seats
    assert res["admitted_seats"] == expected_admitted
    _assert_optional_native_parity(res, **kwargs)


def test_custom_throttle_overrides_and_defaults() -> None:
    default_res = evaluate_seat_pressure_python(
        requested_seats=0,
        ram_used_pct=0.0,
        cpu_used_pct=0.0,
    )
    assert default_res["ok"] is True
    assert default_res["decision"] == "admit"
    assert default_res["admitted_seats"] == 0
    assert default_res["recommended_delay_ms"] == 0
    _assert_optional_native_parity(
        default_res,
        requested_seats=0,
        ram_used_pct=0.0,
        cpu_used_pct=0.0,
    )

    custom_kwargs: dict[str, object] = {
        "requested_seats": 200,
        "ram_used_pct": 75.0,
        "cpu_used_pct": 20.0,
        "ram_throttle_pct": 70.0,
        "cpu_throttle_pct": 70.0,
        "throttle_delay_ms": 750,
    }
    custom_res = evaluate_seat_pressure_python(**custom_kwargs)  # type: ignore[arg-type]
    assert custom_res["ok"] is True
    assert custom_res["decision"] == "throttle"
    assert custom_res["reason"] == "ram_pressure"
    assert custom_res["admitted_seats"] == 100
    assert custom_res["recommended_delay_ms"] == 750
    _assert_optional_native_parity(custom_res, **custom_kwargs)


@pytest.mark.parametrize("large_val", LARGE_U64_VALUES)
def test_large_u64_overflow_safety_zero_invented_cap(large_val: int) -> None:
    admit_kwargs: dict[str, object] = {
        "requested_seats": large_val,
        "ram_used_pct": 10.0,
        "cpu_used_pct": 10.0,
    }
    admit_res = evaluate_seat_pressure_python(**admit_kwargs)  # type: ignore[arg-type]
    assert admit_res["ok"] is True
    assert admit_res["decision"] == "admit"
    assert admit_res["requested_seats"] == large_val
    assert admit_res["admitted_seats"] == large_val
    assert admit_res["recommended_delay_ms"] == 0
    _assert_optional_native_parity(admit_res, **admit_kwargs)

    backoff_kwargs: dict[str, object] = {
        "requested_seats": large_val,
        "ram_used_pct": 10.0,
        "cpu_used_pct": 10.0,
        "retry_after_ms": large_val,
        "rate_limited": True,
    }
    backoff_res = evaluate_seat_pressure_python(**backoff_kwargs)  # type: ignore[arg-type]
    assert backoff_res["ok"] is True
    assert backoff_res["decision"] == "backoff"
    assert backoff_res["admitted_seats"] == 0
    assert backoff_res["recommended_delay_ms"] == large_val
    _assert_optional_native_parity(backoff_res, **backoff_kwargs)

    throttle_kwargs: dict[str, object] = {
        "requested_seats": large_val,
        "ram_used_pct": 88.0,
        "cpu_used_pct": 20.0,
        "throttle_delay_ms": large_val,
    }
    throttle_res = evaluate_seat_pressure_python(**throttle_kwargs)  # type: ignore[arg-type]
    assert throttle_res["ok"] is True
    assert throttle_res["decision"] == "throttle"
    assert throttle_res["admitted_seats"] == large_val // 2
    assert throttle_res["recommended_delay_ms"] == large_val
    _assert_optional_native_parity(throttle_res, **throttle_kwargs)
