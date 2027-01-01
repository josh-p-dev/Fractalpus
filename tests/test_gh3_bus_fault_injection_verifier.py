"""Behavioral & adversarial falsification tests for GH-3 (#9114) bus fault-injection verifier."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.bus_cells.bus_fault_injection_verifier import (
    BusFaultInjectionSuiteReport,
    run_bus_fault_injection_suite,
)
from fractalpus.bus_cells.role_routing_cell import verify_bus_fault_injection


def _by_id(report: BusFaultInjectionSuiteReport) -> dict[str, Any]:
    return {s.scenario_id: s for s in report.scenarios}


def test_default_suite_passes_all_four_scenarios() -> None:
    report = run_bus_fault_injection_suite()
    assert report.all_passed is True
    assert report.total_scenarios == 4
    assert report.passed_scenarios == 4
    assert report.failed_scenarios == 0
    assert report.unhandled_exceptions == 0

    by_id = _by_id(report)
    expected_ids = {
        "malformed_json_envelope",
        "missing_required_fields",
        "unreachable_endpoint",
        "stale_route_recovery",
    }
    assert set(by_id) == expected_ids

    for scenario in report.scenarios:
        assert scenario.passed is True
        assert scenario.fail_closed is True
        assert scenario.routed is False
        assert scenario.unhandled_exceptions == 0
        parsed_dt = datetime.fromisoformat(scenario.timestamp_utc)
        assert parsed_dt.tzinfo is not None
        assert parsed_dt.utcoffset() == timezone.utc.utcoffset(parsed_dt)


def test_wired_into_role_routing_cell() -> None:
    report = verify_bus_fault_injection()
    assert isinstance(report, BusFaultInjectionSuiteReport)
    assert report.all_passed is True
    assert report.unhandled_exceptions == 0
    payload = report.to_dict()
    assert payload["all_passed"] is True
    assert len(payload["scenarios"]) == 4


def test_fails_closed_if_malformed_envelope_is_erroneously_routed() -> None:
    def leaky_router(_payload: Any) -> dict[str, Any]:
        return {"routed": True, "error_code": ""}

    report = run_bus_fault_injection_suite(route_fn=leaky_router)
    assert report.all_passed is False
    by_id = _by_id(report)
    malformed = by_id["malformed_json_envelope"]
    assert malformed.passed is False
    assert malformed.fail_closed is False
    assert malformed.routed is True
    missing = by_id["missing_required_fields"]
    assert missing.passed is False
    assert missing.routed is True


def test_unhandled_exception_captured_and_fails_closed() -> None:
    def crashing_router(_payload: Any) -> dict[str, Any]:
        raise RuntimeError("simulated bus crash")

    report = run_bus_fault_injection_suite(route_fn=crashing_router)
    assert report.all_passed is False
    assert report.unhandled_exceptions > 0
    for scenario in report.scenarios:
        assert scenario.passed is False
        assert scenario.fail_closed is False


def test_stale_route_recovery_is_deterministic() -> None:
    for _ in range(3):
        report = run_bus_fault_injection_suite()
        stale = _by_id(report)["stale_route_recovery"]
        assert stale.passed is True
        assert stale.fail_closed is True
        assert stale.routed is False
        assert stale.error_code == "stale_route_rebound"
        assert stale.unhandled_exceptions == 0


def test_uses_timezone_utc_not_utc_import() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    verifier_src = (
        repo_root / "fractalpus" / "bus_cells" / "bus_fault_injection_verifier.py"
    ).read_text(encoding="utf-8")
    assert "from datetime import UTC" not in verifier_src
    assert "datetime.timezone.utc" in verifier_src or "timezone.utc" in verifier_src
