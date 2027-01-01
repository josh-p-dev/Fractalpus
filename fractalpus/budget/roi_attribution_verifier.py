"""Fail-closed verifier for ROI attribution ledgers using exact Decimal math."""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

ROI_ATTRIBUTION_ERROR_CODE = "ROI_ATTRIBUTION_INVALID"

_ZERO = Decimal(0)

_VERIFIED_STATUSES = frozenset({"verified", "confirmed", "attested"})

_PLACEHOLDER_PROVENANCE_IDS = frozenset(
    {
        "",
        "none",
        "null",
        "n/a",
        "na",
        "unknown",
        "tbd",
        "todo",
        "placeholder",
        "fake",
        "fabricated",
        "unverified",
        "mock",
        "dummy",
        "temp",
        "synthetic",
        "example",
        "test",
        "-",
        "?",
    }
)

_ETA_KEYS = frozenset(
    {
        "eta",
        "eta_seconds",
        "eta_display",
        "estimated_time_remaining",
        "eta_minutes",
        "eta_hours",
        "eta_ms",
    }
)

_ETA_VALUE_RE = re.compile(r"\bETA\b", re.IGNORECASE)

_TIMESTAMP_FIELDS = ("timestamp", "recorded_at", "created_at", "verified_at", "ts")

__all__ = [
    "ROI_ATTRIBUTION_ERROR_CODE",
    "RoiAttributionResult",
    "RoiAttributionViolation",
    "verify_roi_attribution_ledger",
]


@dataclass(frozen=True)
class RoiAttributionViolation:
    """Single fail-closed validation violation in an ROI attribution row."""

    row_index: int
    field: str
    code: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "row_index": self.row_index,
            "field": self.field,
            "code": self.code,
            "message": self.message,
        }


@dataclass(frozen=True)
class RoiAttributionResult:
    """Result of verifying an ROI attribution ledger."""

    ok: bool
    error_code: str | None
    violations: tuple[RoiAttributionViolation, ...]
    total_actual_cost: Decimal
    total_verified_savings: Decimal
    net_roi: Decimal
    row_count: int
    verified_at: datetime

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "error_code": self.error_code,
            "violations": [v.to_dict() for v in self.violations],
            "total_actual_cost": str(self.total_actual_cost),
            "total_verified_savings": str(self.total_verified_savings),
            "net_roi": str(self.net_roi),
            "row_count": self.row_count,
            "verified_at": self.verified_at.isoformat(),
        }


def _resolve_verified_at(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None or now.utcoffset() is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _parse_non_negative_decimal(
    value: Any,
    *,
    row_index: int,
    field: str,
    violations: list[RoiAttributionViolation],
) -> Decimal | None:
    if value is None:
        violations.append(
            RoiAttributionViolation(
                row_index=row_index,
                field=field,
                code="MISSING_AMOUNT",
                message=f"{field} is required and cannot be None.",
            )
        )
        return None
    if isinstance(value, bool):
        violations.append(
            RoiAttributionViolation(
                row_index=row_index,
                field=field,
                code="INVALID_AMOUNT_TYPE",
                message=f"{field} cannot be a boolean.",
            )
        )
        return None
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except (InvalidOperation, ValueError, TypeError):
        violations.append(
            RoiAttributionViolation(
                row_index=row_index,
                field=field,
                code="INVALID_AMOUNT",
                message=f"{field} must be a finite non-negative number.",
            )
        )
        return None
    if not dec.is_finite():
        violations.append(
            RoiAttributionViolation(
                row_index=row_index,
                field=field,
                code="NON_FINITE_AMOUNT",
                message=f"{field} must be finite (got {dec}).",
            )
        )
        return None
    if dec < _ZERO:
        violations.append(
            RoiAttributionViolation(
                row_index=row_index,
                field=field,
                code="NEGATIVE_AMOUNT",
                message=f"{field} cannot be negative (got {dec}).",
            )
        )
        return None
    return dec


def _validate_provenance(
    row: Mapping[str, Any],
    *,
    row_index: int,
    verified_provenance_ids: Collection[str] | None,
    violations: list[RoiAttributionViolation],
) -> None:
    raw_id = row.get("provenance_id")
    if not isinstance(raw_id, str):
        violations.append(
            RoiAttributionViolation(
                row_index=row_index,
                field="provenance_id",
                code="MISSING_PROVENANCE",
                message="provenance_id must be a non-empty string.",
            )
        )
        return

    prov_id = raw_id.strip()
    prov_lower = prov_id.lower()
    if (
        not prov_id
        or prov_lower in _PLACEHOLDER_PROVENANCE_IDS
        or prov_lower.startswith(("fake-", "fabricated-", "placeholder-", "mock-"))
    ):
        violations.append(
            RoiAttributionViolation(
                row_index=row_index,
                field="provenance_id",
                code="INVALID_PROVENANCE",
                message=f"provenance_id {prov_id!r} is blank, placeholder, or fabricated.",
            )
        )
        return

    if (
        verified_provenance_ids is not None
        and prov_id not in verified_provenance_ids
    ):
        violations.append(
            RoiAttributionViolation(
                row_index=row_index,
                field="provenance_id",
                code="PROVENANCE_NOT_ALLOWED",
                message=f"provenance_id {prov_id!r} is not in verified_provenance_ids.",
            )
        )

    for bool_field in ("provenance_verified", "verified"):
        if bool_field in row and row[bool_field] is not True:
            violations.append(
                RoiAttributionViolation(
                    row_index=row_index,
                    field=bool_field,
                    code="PROVENANCE_UNVERIFIED",
                    message=f"{bool_field} must be True when present.",
                )
            )

    for status_field in ("provenance_status", "verification_status"):
        if status_field in row:
            raw_status = row[status_field]
            if (
                not isinstance(raw_status, str)
                or raw_status.strip().lower() not in _VERIFIED_STATUSES
            ):
                violations.append(
                    RoiAttributionViolation(
                        row_index=row_index,
                        field=status_field,
                        code="PROVENANCE_STATUS_UNVERIFIED",
                        message=f"{status_field} must be one of {sorted(_VERIFIED_STATUSES)}.",
                    )
                )


def _is_eta_key(key: str) -> bool:
    lowered = key.strip().lower()
    return lowered in _ETA_KEYS or lowered.startswith("eta_") or lowered.endswith("_eta")


def _validate_no_eta(
    row: Mapping[str, Any],
    *,
    row_index: int,
    violations: list[RoiAttributionViolation],
) -> None:
    for key, value in row.items():
        if isinstance(key, str) and _is_eta_key(key):
            violations.append(
                RoiAttributionViolation(
                    row_index=row_index,
                    field=key,
                    code="ETA_DISPLAY_FORBIDDEN",
                    message=f"ETA display key {key!r} is forbidden in ROI attribution ledger.",
                )
            )
        if isinstance(value, str) and _ETA_VALUE_RE.search(value):
            violations.append(
                RoiAttributionViolation(
                    row_index=row_index,
                    field=str(key),
                    code="ETA_DISPLAY_FORBIDDEN",
                    message=f"ETA display value in {key!r} is forbidden in ROI attribution ledger.",
                )
            )


def _validate_utc_timestamps(
    row: Mapping[str, Any],
    *,
    row_index: int,
    violations: list[RoiAttributionViolation],
) -> None:
    for field in _TIMESTAMP_FIELDS:
        if field not in row:
            continue
        raw_ts = row[field]
        if isinstance(raw_ts, datetime):
            if raw_ts.tzinfo is None or raw_ts.utcoffset() != timedelta(0):
                violations.append(
                    RoiAttributionViolation(
                        row_index=row_index,
                        field=field,
                        code="INVALID_TIMESTAMP",
                        message=f"{field} must be a timezone-aware UTC datetime.",
                    )
                )
            continue
        if isinstance(raw_ts, str):
            text = raw_ts.strip()
            if not text or not (
                text.endswith(("Z", "z", "+00:00", "-00:00"))
            ):
                violations.append(
                    RoiAttributionViolation(
                        row_index=row_index,
                        field=field,
                        code="INVALID_TIMESTAMP",
                        message=f"{field} must be a UTC ISO-8601 timestamp.",
                    )
                )
                continue
            normalized = f"{text[:-1]}+00:00" if text.endswith(("Z", "z")) else text
            try:
                parsed = datetime.fromisoformat(normalized)
            except ValueError:
                violations.append(
                    RoiAttributionViolation(
                        row_index=row_index,
                        field=field,
                        code="INVALID_TIMESTAMP",
                        message=f"{field} is not a valid ISO-8601 timestamp.",
                    )
                )
                continue
            if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
                violations.append(
                    RoiAttributionViolation(
                        row_index=row_index,
                        field=field,
                        code="INVALID_TIMESTAMP",
                        message=f"{field} must have UTC offset +00:00.",
                    )
                )
            continue
        violations.append(
            RoiAttributionViolation(
                row_index=row_index,
                field=field,
                code="INVALID_TIMESTAMP",
                message=f"{field} must be a UTC datetime or ISO-8601 string.",
            )
        )


def verify_roi_attribution_ledger(
    rows: Sequence[Any],
    *,
    verified_provenance_ids: Collection[str] | None = None,
    now: datetime | None = None,
) -> RoiAttributionResult:
    """Verify an ROI attribution ledger fail-closed with exact Decimal totals."""
    verified_at = _resolve_verified_at(now)
    violations: list[RoiAttributionViolation] = []
    total_actual_cost = _ZERO
    total_verified_savings = _ZERO
    allowlist = (
        frozenset(verified_provenance_ids)
        if verified_provenance_ids is not None
        else None
    )

    for idx, row in enumerate(rows):
        if not isinstance(row, Mapping):
            violations.append(
                RoiAttributionViolation(
                    row_index=idx,
                    field="<row>",
                    code="INVALID_ROW_TYPE",
                    message="Ledger row must be a Mapping.",
                )
            )
            continue

        actual = _parse_non_negative_decimal(
            row.get("actual_cost"),
            row_index=idx,
            field="actual_cost",
            violations=violations,
        )
        savings = _parse_non_negative_decimal(
            row.get("verified_savings"),
            row_index=idx,
            field="verified_savings",
            violations=violations,
        )
        _validate_provenance(
            row,
            row_index=idx,
            verified_provenance_ids=allowlist,
            violations=violations,
        )
        _validate_no_eta(row, row_index=idx, violations=violations)
        _validate_utc_timestamps(row, row_index=idx, violations=violations)

        if actual is not None:
            total_actual_cost += actual
        if savings is not None:
            total_verified_savings += savings

    if violations:
        return RoiAttributionResult(
            ok=False,
            error_code=ROI_ATTRIBUTION_ERROR_CODE,
            violations=tuple(violations),
            total_actual_cost=_ZERO,
            total_verified_savings=_ZERO,
            net_roi=_ZERO,
            row_count=len(rows),
            verified_at=verified_at,
        )

    return RoiAttributionResult(
        ok=True,
        error_code=None,
        violations=(),
        total_actual_cost=total_actual_cost,
        total_verified_savings=total_verified_savings,
        net_roi=total_verified_savings - total_actual_cost,
        row_count=len(rows),
        verified_at=verified_at,
    )
