"""Tests for fractalpus.bus_cells.quorum_backpressure_breaker_verifier."""

from __future__ import annotations

import hashlib
import json

import pytest

from fractalpus.bus_cells import budget_circuit_cell
from fractalpus.bus_cells.quorum_backpressure_breaker_verifier import (
    ALLOWED_DISPOSITIONS,
    DISPOSITION_DEFERRED,
    DISPOSITION_DELIVERED,
    DISPOSITION_REJECTED,
    DISPOSITION_REQUEUED,
    PREMATURE_CLOSE_REJECTED,
    QUORUM_RECOVERY_OK,
    SCHEMA_VERSION,
    STATE_TRANSITION_OK,
    ZERO_SILENT_DROPS_OK,
    ManualClock,
    compute_breaker_receipt_digest,
    verify_budget_circuit_cell_integration,
    verify_quorum_backpressure_breaker,
)


def _scenario_by_id(report, scenario_id: str):
    return next(s for s in report.scenarios if s.scenario_id == scenario_id)


def test_full_lifecycle_and_retry_after_backoff() -> None:
    report = verify_quorum_backpressure_breaker(
        failure_threshold=3,
        timeout_s=30.0,
        half_open_max_calls=2,
        success_threshold=2,
        retry_after_s=12.0,
        seed=42,
        verified_at_utc="2027-01-01T00:00:00+00:00",
    )

    assert report.ok is True
    assert report.schema_version == SCHEMA_VERSION
    assert report.violations == ()
    assert {"closed", "open", "half_open"}.issubset(set(report.observed_states))
    assert report.retry_after_observed_s > 0.0
    assert report.retry_after_observed_s <= 12.0

    # Verify the transition sequence includes closed -> open -> half_open -> closed.
    pairs = [(t.from_state, t.to_state) for t in report.transitions]
    assert ("closed", "open") in pairs
    assert ("open", "half_open") in pairs
    assert ("half_open", "closed") in pairs

    scenario = _scenario_by_id(report, STATE_TRANSITION_OK)
    assert scenario.passed is True
    assert scenario.digest_sha384
    assert all(ch in "0123456789abcdef" for ch in scenario.digest_sha384)
    assert len(scenario.digest_sha384) == hashlib.sha384().digest_size * 2


def test_premature_half_open_close_rejected_on_failed_probe() -> None:
    report = verify_quorum_backpressure_breaker(
        verified_at_utc="2027-01-01T00:00:00+00:00",
    )

    assert report.premature_close_rejected is True
    fail_probes = [d for d in report.dispatches if d.phase == "half_open_probe_fail"]
    assert len(fail_probes) == 1
    assert fail_probes[0].state_before == "half_open"
    assert fail_probes[0].state_after == "open"
    assert fail_probes[0].disposition == DISPOSITION_REJECTED

    scenario = _scenario_by_id(report, PREMATURE_CLOSE_REJECTED)
    assert scenario.passed is True


@pytest.mark.parametrize("success_threshold", [2, 3])
def test_quorum_recovery_requires_success_threshold_probes(success_threshold: int) -> None:
    report = verify_quorum_backpressure_breaker(
        half_open_max_calls=success_threshold,
        success_threshold=success_threshold,
        verified_at_utc="2027-01-01T00:00:00+00:00",
    )

    assert report.quorum_recovered is True
    probes = [d for d in report.dispatches if d.phase == "half_open_quorum_recovery"]
    assert len(probes) == success_threshold
    # Earlier probes must remain in half_open; only the final probe closes the circuit.
    for probe in probes[:-1]:
        assert probe.state_after == "half_open"
    assert probes[-1].state_after == "closed"

    scenario = _scenario_by_id(report, QUORUM_RECOVERY_OK)
    assert scenario.passed is True


def test_zero_silent_drops_and_valid_dispositions() -> None:
    report = verify_quorum_backpressure_breaker(
        verified_at_utc="2027-01-01T00:00:00+00:00",
    )

    assert report.silent_drops == 0
    assert report.expected_dispatches == len(report.dispatches)
    assert (
        report.delivered_count
        + report.deferred_count
        + report.requeued_count
        + report.rejected_count
        == report.expected_dispatches
    )
    assert all(d.disposition in ALLOWED_DISPOSITIONS for d in report.dispatches)
    assert {d.disposition for d in report.dispatches} == {
        DISPOSITION_DELIVERED,
        DISPOSITION_DEFERRED,
        DISPOSITION_REQUEUED,
        DISPOSITION_REJECTED,
    }

    scenario = _scenario_by_id(report, ZERO_SILENT_DROPS_OK)
    assert scenario.passed is True


def test_deterministic_sha384_receipt_digest_reproducible() -> None:
    fixed_ts = "2027-01-01T00:00:00+00:00"
    r1 = verify_quorum_backpressure_breaker(seed=99, verified_at_utc=fixed_ts)
    r2 = verify_quorum_backpressure_breaker(seed=99, verified_at_utc=fixed_ts)

    expected_sha384_len = hashlib.sha384().digest_size * 2
    assert r1.digest_sha384 == r2.digest_sha384
    assert len(r1.digest_sha384) == expected_sha384_len
    assert all(ch in "0123456789abcdef" for ch in r1.digest_sha384)
    assert r1.to_dict() == r2.to_dict()

    # Key order must not affect compute_breaker_receipt_digest.
    d1 = compute_breaker_receipt_digest({"a": 1, "b": 2})
    d2 = compute_breaker_receipt_digest({"b": 2, "a": 1})
    expected_canonical = json.dumps({"a": 1, "b": 2}, sort_keys=True, separators=(",", ":"))
    assert d1 == d2
    assert d1 == hashlib.sha384(expected_canonical.encode("utf-8")).hexdigest()


def test_verify_budget_circuit_cell_integration_returns_summary_dict() -> None:
    summary = verify_budget_circuit_cell_integration()

    assert isinstance(summary, dict)
    assert {"available", "name", "state"}.issubset(summary)
    assert isinstance(summary["available"], bool)
    assert isinstance(summary["name"], str)
    assert isinstance(summary["state"], str)
    assert summary["state"] != ""


def test_budget_circuit_cell_live_entrypoint_runs_breaker_verifier() -> None:
    result = budget_circuit_cell.run_quorum_backpressure_breaker_check(
        verified_at_utc="2027-01-01T00:00:00+00:00",
    )

    assert isinstance(result, dict)
    assert result["ok"] is True
    assert result["silent_drops"] == 0
    assert result["premature_close_rejected"] is True
    assert result["quorum_recovered"] is True
    assert {"closed", "open", "half_open"}.issubset(set(result["observed_states"]))
    assert result["digest_sha384"] == verify_quorum_backpressure_breaker(
        verified_at_utc="2027-01-01T00:00:00+00:00",
    ).digest_sha384


def test_manual_clock_rejects_negative_advance() -> None:
    clock = ManualClock(10.0)
    assert clock.now() == 10.0
    assert clock.advance(2.5) == 12.5
    with pytest.raises(ValueError, match="seconds must be >= 0.0"):
        clock.advance(-0.1)
    assert clock.now() == 12.5
