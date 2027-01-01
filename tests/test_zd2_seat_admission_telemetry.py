"""Behavioral tests for seat admission telemetry and native bridge wiring."""

from __future__ import annotations

import json
import math
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any

import pytest

from fractalpus.desktop_pool.native_seat_sched_bridge import (
    score_and_admit_seat,
    score_and_admit_seat_python,
    score_and_admit_seat_with_telemetry,
)
from fractalpus.desktop_pool.seat_admission_telemetry import (
    SeatAdmissionReceipt,
    SeatAdmissionTelemetry,
    evaluate_pressure_signal,
)

_EXPECTED_BRIDGE_KEYS = {
    "ok",
    "backend",
    "engine",
    "desktop_1_protected",
    "priority_score",
    "wait_age_seconds",
    "ram_used_pct",
    "cpu_used_pct",
    "retry_after_ms",
    "rate_limited",
    "decision",
    "reason",
    "admitted",
    "allocated_desktop_index",
    "admitted_seats",
    "recommended_delay_ms",
}


def _make_receipt_kwargs(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "timestamp": "2027-01-01T00:00:00+00:00",
        "decision": "admit",
        "reason": "healthy",
        "backend": "python_fallback",
        "admitted": True,
        "active_seats": 1,
        "requested_seats": 2,
        "admitted_seats": 2,
        "allocated_desktop_index": 3,
        "ram_used_pct": 42.5,
        "cpu_used_pct": 18.0,
        "retry_after_ms": 0,
        "rate_limited": False,
        "recommended_delay_ms": 0,
        "latency_ms": 1.25,
        "desktop_1_protected": True,
        "wait_age_seconds": 0.5,
    }
    base.update(overrides)
    return base


def test_empty_snapshot_defaults() -> None:
    telemetry = SeatAdmissionTelemetry()
    snap = telemetry.snapshot()

    assert snap["total_evaluations"] == 0
    assert snap["decisions"] == {}
    assert snap["reasons"] == {}
    assert snap["backends"] == {}
    assert snap["admit_rate"] == 0.0
    assert snap["latency"] == {"p50_ms": 0.0, "p95_ms": 0.0, "max_ms": 0.0}
    assert snap["peak_ram_used_pct"] == 0.0
    assert snap["peak_cpu_used_pct"] == 0.0
    assert snap["max_retry_after_ms"] == 0
    assert snap["desktop_1_rejections"] == 0
    assert snap["default_profile_rejections"] == 0
    assert snap["pressure_backoff_events"] == 0
    assert snap["rate_limit_events"] == 0
    assert snap["has_invented_cap"] is False
    assert telemetry.receipts() == ()


def test_receipt_frozen_and_to_dict_roundtrip_all_decisions() -> None:
    telemetry = SeatAdmissionTelemetry()
    cases = [
        ("admit", "healthy", True, 2, 2, 0),
        ("throttle", "ram_pressure", True, 2, 1, 250),
        ("backoff", "rate_limited_429", False, 2, 0, 1500),
        ("reject", "desktop_1_forbidden", False, 1, 0, 0),
    ]
    recorded: list[SeatAdmissionReceipt] = []
    for decision, reason, admitted, req, adm, delay in cases:
        receipt = telemetry.record(
            **_make_receipt_kwargs(
                decision=decision,
                reason=reason,
                admitted=admitted,
                requested_seats=req,
                admitted_seats=adm,
                recommended_delay_ms=delay,
                allocated_desktop_index=2 if admitted else 0,
                rate_limited=(reason == "rate_limited_429"),
                retry_after_ms=delay if reason == "rate_limited_429" else 0,
            )
        )
        assert isinstance(receipt, SeatAdmissionReceipt)
        recorded.append(receipt)

    with pytest.raises(FrozenInstanceError):
        recorded[0].decision = "reject"  # type: ignore[misc]

    for receipt in recorded:
        as_dict = receipt.to_dict()
        assert as_dict["decision"] == receipt.decision
        assert as_dict["reason"] == receipt.reason
        assert as_dict["backend"] == receipt.backend
        assert as_dict["admitted"] is receipt.admitted
        assert as_dict["active_seats"] == receipt.active_seats
        assert as_dict["requested_seats"] == receipt.requested_seats
        assert as_dict["admitted_seats"] == receipt.admitted_seats
        assert as_dict["allocated_desktop_index"] == receipt.allocated_desktop_index
        assert as_dict["ram_used_pct"] == receipt.ram_used_pct
        assert as_dict["cpu_used_pct"] == receipt.cpu_used_pct
        assert as_dict["retry_after_ms"] == receipt.retry_after_ms
        assert as_dict["rate_limited"] is receipt.rate_limited
        assert as_dict["recommended_delay_ms"] == receipt.recommended_delay_ms
        assert as_dict["latency_ms"] == receipt.latency_ms
        assert as_dict["desktop_1_protected"] is receipt.desktop_1_protected
        assert as_dict["wait_age_seconds"] == receipt.wait_age_seconds
        assert as_dict["timestamp"] == receipt.timestamp
        assert SeatAdmissionReceipt(**as_dict) == receipt

    snap = telemetry.snapshot()
    assert snap["total_evaluations"] == 4
    assert snap["decisions"] == {"admit": 1, "throttle": 1, "backoff": 1, "reject": 1}
    assert snap["admit_rate"] == pytest.approx(0.5)
    assert len(telemetry.receipts()) == 4


def test_pressure_and_rate_limit_rollups() -> None:
    telemetry = SeatAdmissionTelemetry()
    telemetry.record(**_make_receipt_kwargs(ram_used_pct=50.0, cpu_used_pct=30.0))
    telemetry.record(
        **_make_receipt_kwargs(
            decision="throttle",
            reason="ram_pressure",
            ram_used_pct=88.5,
            cpu_used_pct=70.0,
            recommended_delay_ms=250,
        )
    )
    telemetry.record(
        **_make_receipt_kwargs(
            decision="backoff",
            reason="cpu_pressure",
            admitted=False,
            admitted_seats=0,
            allocated_desktop_index=0,
            ram_used_pct=60.0,
            cpu_used_pct=96.2,
            recommended_delay_ms=500,
        )
    )
    telemetry.record(
        **_make_receipt_kwargs(
            decision="backoff",
            reason="rate_limited_429",
            admitted=False,
            admitted_seats=0,
            allocated_desktop_index=0,
            ram_used_pct=40.0,
            cpu_used_pct=20.0,
            retry_after_ms=3200,
            rate_limited=True,
            recommended_delay_ms=3200,
        )
    )

    snap = telemetry.snapshot()
    assert snap["peak_ram_used_pct"] == pytest.approx(88.5)
    assert snap["peak_cpu_used_pct"] == pytest.approx(96.2)
    assert snap["max_retry_after_ms"] == 3200
    assert snap["pressure_backoff_events"] == 1
    assert snap["rate_limit_events"] == 1
    assert snap["has_invented_cap"] is False


def test_desktop_1_and_default_profile_rejection_accounting() -> None:
    telemetry = SeatAdmissionTelemetry()
    telemetry.record(
        **_make_receipt_kwargs(
            decision="reject",
            reason="desktop_1_forbidden",
            admitted=False,
            admitted_seats=0,
            allocated_desktop_index=0,
        )
    )
    telemetry.record(
        **_make_receipt_kwargs(
            decision="reject",
            reason="default_chrome_profile_forbidden",
            admitted=False,
            admitted_seats=0,
            allocated_desktop_index=0,
        )
    )
    telemetry.record(
        **_make_receipt_kwargs(
            decision="reject",
            reason="desktop_1_forbidden",
            admitted=False,
            admitted_seats=0,
            allocated_desktop_index=0,
        )
    )

    snap = telemetry.snapshot()
    assert snap["desktop_1_rejections"] == 2
    assert snap["default_profile_rejections"] == 1
    assert snap["decisions"]["reject"] == 3
    assert snap["admit_rate"] == 0.0


def test_huge_unbounded_requested_seats_admitted_without_cap() -> None:
    telemetry = SeatAdmissionTelemetry()
    result = score_and_admit_seat_with_telemetry(
        telemetry,
        active_seats=0,
        requested_seats=1000,
        ram_used_pct=20.0,
        cpu_used_pct=15.0,
        force_python=True,
    )

    assert result["decision"] == "admit"
    assert result["admitted"] is True
    assert result["admitted_seats"] == 1000
    snap = telemetry.snapshot()
    assert snap["total_evaluations"] == 1
    assert snap["has_invented_cap"] is False
    assert telemetry.receipts()[0].admitted_seats == 1000
    assert telemetry.receipts()[0].requested_seats == 1000


def test_latency_percentiles_ordered_accurately() -> None:
    telemetry = SeatAdmissionTelemetry()
    samples = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 100.0]
    for latency in samples:
        telemetry.record(**_make_receipt_kwargs(latency_ms=latency))

    lat = telemetry.snapshot()["latency"]
    assert lat["p50_ms"] <= lat["p95_ms"] <= lat["max_ms"]
    assert lat["max_ms"] == pytest.approx(100.0)
    assert lat["p50_ms"] >= 5.0
    assert lat["p95_ms"] >= 9.0


def test_jsonl_sink_persistence_creates_parent_and_roundtrips(tmp_path: Path) -> None:
    sink = tmp_path / "nested" / "dir" / "seat_admission.jsonl"
    assert not sink.parent.exists()

    telemetry = SeatAdmissionTelemetry(sink_path=sink)
    r1 = telemetry.record(**_make_receipt_kwargs(latency_ms=2.5))
    r2 = telemetry.record(
        **_make_receipt_kwargs(
            decision="backoff",
            reason="rate_limited_429",
            admitted=False,
            admitted_seats=0,
            allocated_desktop_index=0,
            retry_after_ms=1200,
            rate_limited=True,
            recommended_delay_ms=1200,
            latency_ms=4.0,
        )
    )

    assert sink.is_file()
    lines = [line for line in sink.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 2
    assert json.loads(lines[0]) == r1.to_dict()
    assert json.loads(lines[1]) == r2.to_dict()


@pytest.mark.parametrize(
    "bad_kwargs",
    [
        {"decision": "unknown_decision"},
        {"reason": ""},
        {"reason": "   "},
        {"backend": ""},
        {"backend": "   "},
        {"ram_used_pct": math.nan},
        {"cpu_used_pct": math.inf},
        {"latency_ms": -0.1},
        {"wait_age_seconds": -1.0},
        {"timestamp": ""},
        {"timestamp": 1700000000.0},
        {"active_seats": -1},
        {"requested_seats": -2},
        {"admitted_seats": -3},
        {"allocated_desktop_index": -1},
        {"retry_after_ms": -10},
        {"recommended_delay_ms": -5},
        {"active_seats": True},
        {"requested_seats": False},
        {"retry_after_ms": True},
    ],
)
def test_fail_closed_validation_on_record(bad_kwargs: dict[str, Any]) -> None:
    telemetry = SeatAdmissionTelemetry()
    with pytest.raises((ValueError, TypeError)):
        telemetry.record(**_make_receipt_kwargs(**bad_kwargs))
    assert telemetry.snapshot()["total_evaluations"] == 0


def test_fail_closed_record_decision_rejects_non_mapping() -> None:
    telemetry = SeatAdmissionTelemetry()
    with pytest.raises((ValueError, TypeError)):
        telemetry.record_decision("not-a-mapping")  # type: ignore[arg-type]
    with pytest.raises((ValueError, TypeError)):
        telemetry.record_decision(["admit"])  # type: ignore[arg-type]
    assert telemetry.snapshot()["total_evaluations"] == 0


def test_evaluate_pressure_signal_classifications() -> None:
    healthy = evaluate_pressure_signal(
        ram_used_pct=30.0,
        cpu_used_pct=20.0,
        latency_ms=10.0,
        retry_after_ms=0,
        rate_limited=False,
    )
    assert healthy["level"] == "healthy"
    assert healthy["decision"] == "admit"
    assert healthy["recommended_delay_ms"] == 0
    assert healthy["has_invented_cap"] is False

    elevated_ram = evaluate_pressure_signal(ram_used_pct=88.0, cpu_used_pct=10.0)
    assert elevated_ram["decision"] == "throttle"
    assert elevated_ram["has_invented_cap"] is False
    assert elevated_ram["recommended_delay_ms"] > 0

    elevated_cpu = evaluate_pressure_signal(ram_used_pct=10.0, cpu_used_pct=90.0)
    assert elevated_cpu["decision"] == "throttle"
    assert elevated_cpu["has_invented_cap"] is False

    elevated_latency = evaluate_pressure_signal(latency_ms=300.0)
    assert elevated_latency["decision"] in {"throttle", "backoff"}
    assert elevated_latency["has_invented_cap"] is False

    critical = evaluate_pressure_signal(ram_used_pct=96.0, cpu_used_pct=20.0)
    assert critical["level"] == "critical"
    assert critical["decision"] == "backoff"
    assert critical["has_invented_cap"] is False

    limited = evaluate_pressure_signal(rate_limited=True, retry_after_ms=2500)
    assert limited["decision"] == "backoff"
    assert limited["rate_limited"] is True
    assert limited["retry_after_ms"] == 2500
    assert limited["recommended_delay_ms"] >= 2500
    assert limited["has_invented_cap"] is False


def test_native_bridge_telemetry_wiring_and_schema_parity() -> None:
    baseline = score_and_admit_seat_python(active_seats=0, requested_seats=3, ram_used_pct=25.0)
    no_tel = score_and_admit_seat(
        active_seats=0,
        requested_seats=3,
        ram_used_pct=25.0,
        force_python=True,
    )
    assert _EXPECTED_BRIDGE_KEYS.issubset(baseline.keys())
    assert no_tel == baseline

    telemetry = SeatAdmissionTelemetry()
    with_tel = score_and_admit_seat(
        active_seats=0,
        requested_seats=3,
        ram_used_pct=25.0,
        force_python=True,
        telemetry=telemetry,
    )
    assert with_tel == baseline
    assert len(telemetry.receipts()) == 1
    assert telemetry.receipts()[0].latency_ms >= 0.0
    assert telemetry.receipts()[0].decision == "admit"

    helper_res = score_and_admit_seat_with_telemetry(
        telemetry,
        requested_desktop_index=1,
        active_seats=0,
        requested_seats=1,
        force_python=True,
    )
    assert _EXPECTED_BRIDGE_KEYS.issubset(helper_res.keys())
    assert helper_res["decision"] == "reject"
    assert helper_res["reason"] == "desktop_1_forbidden"
    snap = telemetry.snapshot()
    assert snap["total_evaluations"] == 2
    assert snap["desktop_1_rejections"] == 1
