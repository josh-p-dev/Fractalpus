"""Tests for FU-3 #9031 ROI attribution verifier and ledger_rollup_cell wiring."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from fractalpus.budget import ledger_rollup_cell
from fractalpus.budget.roi_attribution_verifier import (
    ROI_ATTRIBUTION_ERROR_CODE,
    RoiAttributionResult,
    RoiAttributionViolation,
    verify_roi_attribution_ledger,
)

FIXED_NOW = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


def _valid_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "actual_cost": "0.10",
        "verified_savings": "0.35",
        "provenance_id": "prov-receipt-001",
        "provenance_verified": True,
        "provenance_status": "verified",
        "timestamp": "2027-01-01T11:55:00Z",
    }
    row.update(overrides)
    return row


def test_valid_ledger_exact_decimal_totals_and_serialization() -> None:
    rows = [
        _valid_row(actual_cost="0.10", verified_savings="0.20", provenance_id="prov-1"),
        _valid_row(actual_cost="0.20", verified_savings="0.50", provenance_id="prov-2"),
    ]
    result = verify_roi_attribution_ledger(
        rows,
        verified_provenance_ids={"prov-1", "prov-2"},
        now=FIXED_NOW,
    )
    assert result.ok is True
    assert result.error_code is None
    assert result.violations == ()
    assert result.total_actual_cost == Decimal("0.30")
    assert result.total_verified_savings == Decimal("0.70")
    assert result.net_roi == Decimal("0.40")
    assert result.row_count == 2
    assert result.verified_at == FIXED_NOW

    payload = result.to_dict()
    assert payload["ok"] is True
    assert payload["error_code"] is None
    assert payload["total_actual_cost"] == "0.30"
    assert payload["total_verified_savings"] == "0.70"
    assert payload["net_roi"] == "0.40"
    assert payload["verified_at"] == FIXED_NOW.isoformat()


def test_non_mapping_row_fails_closed() -> None:
    result = verify_roi_attribution_ledger(["not-a-mapping"], now=FIXED_NOW)
    assert result.ok is False
    assert result.error_code == ROI_ATTRIBUTION_ERROR_CODE
    assert result.total_actual_cost == Decimal(0)
    assert result.total_verified_savings == Decimal(0)
    assert result.net_roi == Decimal(0)
    assert any(v.code == "INVALID_ROW_TYPE" for v in result.violations)


@pytest.mark.parametrize("field", ["actual_cost", "verified_savings"])
@pytest.mark.parametrize(
    "bad_value",
    [None, True, False, "NaN", "Inf", "-Inf", float("nan"), float("inf"), "abc", "-0.01"],
)
def test_invalid_amounts_fail_closed_without_clamping(
    field: str,
    bad_value: object,
) -> None:
    result = verify_roi_attribution_ledger([_valid_row(**{field: bad_value})], now=FIXED_NOW)
    assert result.ok is False
    assert result.error_code == ROI_ATTRIBUTION_ERROR_CODE
    assert result.total_actual_cost == Decimal(0)
    assert result.total_verified_savings == Decimal(0)
    assert result.net_roi == Decimal(0)
    assert any(v.field == field for v in result.violations)


@pytest.mark.parametrize(
    "bad_id",
    [None, "", "   ", "unknown", "placeholder", "fake-123", "fabricated-999", 42],
)
def test_invalid_provenance_id_fails_closed(bad_id: object) -> None:
    result = verify_roi_attribution_ledger(
        [_valid_row(provenance_id=bad_id)],
        now=FIXED_NOW,
    )
    assert result.ok is False
    assert result.error_code == ROI_ATTRIBUTION_ERROR_CODE
    assert any(v.field == "provenance_id" for v in result.violations)


def test_provenance_unverified_and_allowlist_fail_closed() -> None:
    r1 = verify_roi_attribution_ledger(
        [_valid_row(provenance_verified=False)],
        now=FIXED_NOW,
    )
    assert r1.ok is False
    assert any(v.field == "provenance_verified" for v in r1.violations)

    r2 = verify_roi_attribution_ledger(
        [_valid_row(verified=False)],
        now=FIXED_NOW,
    )
    assert r2.ok is False
    assert any(v.field == "verified" for v in r2.violations)

    r3 = verify_roi_attribution_ledger(
        [_valid_row(provenance_status="pending")],
        now=FIXED_NOW,
    )
    assert r3.ok is False
    assert any(v.field == "provenance_status" for v in r3.violations)

    r4 = verify_roi_attribution_ledger(
        [_valid_row(verification_status="draft")],
        now=FIXED_NOW,
    )
    assert r4.ok is False
    assert any(v.field == "verification_status" for v in r4.violations)

    r5 = verify_roi_attribution_ledger(
        [_valid_row(provenance_id="prov-other")],
        verified_provenance_ids={"prov-allowed"},
        now=FIXED_NOW,
    )
    assert r5.ok is False
    assert any(v.code == "PROVENANCE_NOT_ALLOWED" for v in r5.violations)


@pytest.mark.parametrize(
    "eta_key",
    [
        "eta",
        "eta_seconds",
        "eta_display",
        "estimated_time_remaining",
        "eta_minutes",
        "eta_hours",
        "eta_ms",
        "eta_custom",
        "build_eta",
    ],
)
def test_eta_display_keys_fail_closed(eta_key: str) -> None:
    result = verify_roi_attribution_ledger(
        [_valid_row(**{eta_key: 120})],
        now=FIXED_NOW,
    )
    assert result.ok is False
    assert result.error_code == ROI_ATTRIBUTION_ERROR_CODE
    assert any(v.code == "ETA_DISPLAY_FORBIDDEN" and v.field == eta_key for v in result.violations)


def test_eta_display_string_value_fails_closed() -> None:
    result = verify_roi_attribution_ledger(
        [_valid_row(note="Completion ETA 5m")],
        now=FIXED_NOW,
    )
    assert result.ok is False
    assert any(v.code == "ETA_DISPLAY_FORBIDDEN" and v.field == "note" for v in result.violations)


@pytest.mark.parametrize("ts_field", ["timestamp", "recorded_at", "created_at", "verified_at", "ts"])
@pytest.mark.parametrize(
    "bad_ts",
    [
        "2027-01-01T12:00:00",
        "2027-01-01T12:00:00+02:00",
        "not-a-timestamp",
        datetime(2027, 1, 1, 12, 0, 0),
        datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone(timedelta(hours=2))),
        1234567890,
    ],
)
def test_invalid_timestamps_fail_closed(ts_field: str, bad_ts: object) -> None:
    row = _valid_row()
    row.pop("timestamp", None)
    row[ts_field] = bad_ts
    result = verify_roi_attribution_ledger([row], now=FIXED_NOW)
    assert result.ok is False
    assert any(v.code == "INVALID_TIMESTAMP" and v.field == ts_field for v in result.violations)


def test_valid_utc_timestamp_formats_accepted() -> None:
    rows = [
        _valid_row(timestamp="2027-01-01T11:55:00Z"),
        _valid_row(timestamp="2027-01-01T11:55:00+00:00"),
        _valid_row(timestamp="2027-01-01T11:55:00-00:00"),
        _valid_row(timestamp=FIXED_NOW),
    ]
    result = verify_roi_attribution_ledger(rows, now=FIXED_NOW)
    assert result.ok is True
    assert result.row_count == 4


def test_ledger_rollup_cell_exports_and_wrapper() -> None:
    assert ledger_rollup_cell.RoiAttributionResult is RoiAttributionResult
    assert ledger_rollup_cell.RoiAttributionViolation is RoiAttributionViolation
    assert ledger_rollup_cell.verify_roi_attribution_ledger is verify_roi_attribution_ledger
    assert "verify_workspace_roi_attribution" in ledger_rollup_cell.__all__

    result = ledger_rollup_cell.verify_workspace_roi_attribution(
        [_valid_row(actual_cost="1.25", verified_savings="2.75")],
        now=FIXED_NOW,
    )
    assert result.ok is True
    assert result.net_roi == Decimal("1.50")
