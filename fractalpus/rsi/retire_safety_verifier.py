# cli-only-intentional: reason=hv3-standalone-retire-verifier-cli-exposed expiry=2027-06-30
"""Standalone deterministic verifier for RSI retire safety & active-lease guards.

Rejects premature retire calls referencing:
- Active, non-expired, or un-released lease records (including invalid/missing
  lease expiry timestamps or active lease holders).
- Missing, malformed, or invalid tombstones (missing required fields such as
  target/reason/timestamp/digest, invalid timestamps, or mismatched target).

Produces deterministic, canonical JSON verification reports with machine-readable
violation codes, canonical SHA-256 digest, and pass/fail verdict. Supports both
single-candidate and batch verification.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ._io import sha256_canonical_json

SCHEMA_VERSION = "1.0"

REQUIRED_TOMBSTONE_FIELDS: tuple[str, ...] = (
    "target",
    "reason",
    "timestamp",
    "digest",
)

_RELEASED_LEASE_STATUSES: frozenset[str] = frozenset(
    {"released", "expired", "revoked", "closed", "inactive", "terminated"}
)
_ACTIVE_LEASE_STATUSES: frozenset[str] = frozenset(
    {"active", "held", "locked", "pending", "renewed"}
)


def _is_finite_number(val: Any) -> bool:
    """Return True iff val is a real int/float (not bool) and finite."""
    return (
        isinstance(val, (int, float))
        and not isinstance(val, bool)
        and math.isfinite(float(val))
    )


def _parse_utc_timestamp(raw: Any) -> datetime | None:
    """Parse an ISO-8601 string or finite POSIX epoch number into UTC datetime."""
    if raw is None or isinstance(raw, bool):
        return None
    if _is_finite_number(raw):
        try:
            return datetime.fromtimestamp(float(raw), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _normalize_target(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    return raw.strip()


def _make_violation(code: str, message: str, *, field: str = "", detail: Any = None) -> dict[str, Any]:
    item: dict[str, Any] = {
        "code": code,
        "message": message,
    }
    if field:
        item["field"] = field
    if detail is not None:
        item["detail"] = detail
    return item


def _check_lease(
    lease: Mapping[str, Any],
    *,
    index: int,
    now_dt: datetime,
    target: str,
) -> list[dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    prefix = f"leases[{index}]"

    if not isinstance(lease, Mapping):
        violations.append(
            _make_violation(
                "lease_malformed",
                f"Lease record at index {index} must be a mapping.",
                field=prefix,
            )
        )
        return violations

    lease_target = _normalize_target(lease.get("target"))
    if lease_target and target and lease_target != target:
        return violations

    status = str(lease.get("status") or "").strip().lower()
    released_flag = lease.get("released")
    released_at = lease.get("released_at") or lease.get("released_utc")
    holder = str(lease.get("holder") or lease.get("owner") or "").strip()

    if released_flag is True or (isinstance(released_at, str) and released_at.strip()):
        return violations
    if status in _RELEASED_LEASE_STATUSES:
        return violations

    expiry_raw = (
        lease.get("expires_at")
        or lease.get("expires_utc")
        or lease.get("expiry")
        or lease.get("lease_expires_at")
    )
    expiry_dt = _parse_utc_timestamp(expiry_raw)

    if status in _ACTIVE_LEASE_STATUSES:
        if expiry_dt is not None and expiry_dt <= now_dt:
            # Explicit active status even past expiry still requires release or expired status.
            violations.append(
                _make_violation(
                    "active_lease_status",
                    f"Lease {prefix} is still marked '{status}' without release marker.",
                    field=f"{prefix}.status",
                    detail={"status": status, "holder": holder},
                )
            )
            return violations
        violations.append(
            _make_violation(
                "active_lease",
                f"Lease {prefix} is active (holder={holder or 'unknown'}).",
                field=prefix,
                detail={"status": status, "holder": holder},
            )
        )
        return violations

    if expiry_raw is None:
        violations.append(
            _make_violation(
                "lease_expiry_missing",
                f"Lease {prefix} is missing expiry timestamp and release marker.",
                field=f"{prefix}.expires_at",
                detail={"holder": holder},
            )
        )
        return violations

    if expiry_dt is None:
        violations.append(
            _make_violation(
                "lease_expiry_invalid",
                f"Lease {prefix} has invalid expiry timestamp: {expiry_raw!r}.",
                field=f"{prefix}.expires_at",
                detail={"raw": repr(expiry_raw)},
            )
        )
        return violations

    if expiry_dt > now_dt:
        violations.append(
            _make_violation(
                "active_lease_unexpired",
                f"Lease {prefix} has not expired yet (expires_at={expiry_dt.isoformat()}).",
                field=f"{prefix}.expires_at",
                detail={
                    "expires_at": expiry_dt.isoformat(),
                    "now_utc": now_dt.isoformat(),
                    "holder": holder,
                },
            )
        )
        return violations

    # Expired lease without explicit active status is safe.
    return violations


def _load_tombstone(
    tombstone: Mapping[str, Any] | Path | str | None,
) -> tuple[Mapping[str, Any] | None, list[dict[str, Any]]]:
    if tombstone is None:
        return None, [
            _make_violation(
                "tombstone_missing",
                "Tombstone record or path is missing.",
                field="tombstone",
            )
        ]
    if isinstance(tombstone, Mapping):
        return tombstone, []
    if isinstance(tombstone, (Path, str)):
        p = Path(tombstone)
        if not p.is_file():
            return None, [
                _make_violation(
                    "tombstone_file_missing",
                    f"Tombstone file does not exist: {p.as_posix()}.",
                    field="tombstone",
                )
            ]
        try:
            loaded = json.loads(p.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError, TypeError) as exc:
            return None, [
                _make_violation(
                    "tombstone_malformed",
                    f"Failed to parse tombstone JSON: {exc}.",
                    field="tombstone",
                )
            ]
        if not isinstance(loaded, Mapping):
            return None, [
                _make_violation(
                    "tombstone_malformed",
                    "Tombstone JSON must be an object.",
                    field="tombstone",
                )
            ]
        return loaded, []
    return None, [
        _make_violation(
            "tombstone_malformed",
            f"Unsupported tombstone type: {type(tombstone).__name__}.",
            field="tombstone",
        )
    ]


def _check_tombstone(
    tombstone: Mapping[str, Any] | Path | str | None,
    *,
    target: str,
) -> list[dict[str, Any]]:
    data, load_violations = _load_tombstone(tombstone)
    if load_violations or data is None:
        return load_violations

    violations: list[dict[str, Any]] = []
    for req in REQUIRED_TOMBSTONE_FIELDS:
        val = data.get(req)
        if val is None or (isinstance(val, str) and not val.strip()):
            violations.append(
                _make_violation(
                    "tombstone_field_missing",
                    f"Tombstone is missing required field '{req}'.",
                    field=f"tombstone.{req}",
                )
            )

    tomb_target = _normalize_target(data.get("target"))
    if target and tomb_target and tomb_target != target:
        violations.append(
            _make_violation(
                "tombstone_target_mismatch",
                f"Tombstone target '{tomb_target}' does not match candidate target '{target}'.",
                field="tombstone.target",
                detail={"expected": target, "actual": tomb_target},
            )
        )

    ts_raw = data.get("timestamp")
    if (
        ts_raw is not None
        and not (isinstance(ts_raw, str) and not ts_raw.strip())
        and _parse_utc_timestamp(ts_raw) is None
    ):
        violations.append(
            _make_violation(
                "tombstone_timestamp_invalid",
                f"Tombstone timestamp is invalid: {ts_raw!r}.",
                field="tombstone.timestamp",
            )
        )

    return violations


def verify_retire_candidate(
    *,
    target: str,
    leases: Sequence[Mapping[str, Any]] = (),
    tombstone: Mapping[str, Any] | Path | str | None = None,
    now_utc: str | datetime | float | None = None,
    candidate_id: str = "",
) -> dict[str, Any]:
    """Deterministically verify whether a single candidate is safe to retire."""
    norm_target = _normalize_target(target)
    if now_utc is None:
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
    else:
        parsed_now = (
            now_utc.astimezone(timezone.utc)
            if isinstance(now_utc, datetime) and now_utc.tzinfo is not None
            else (
                now_utc.replace(tzinfo=timezone.utc)
                if isinstance(now_utc, datetime)
                else _parse_utc_timestamp(now_utc)
            )
        )
        if parsed_now is None:
            violations = [
                _make_violation(
                    "invalid_now_utc",
                    f"Invalid now_utc reference timestamp: {now_utc!r}.",
                    field="now_utc",
                )
            ]
            body = {
                "schema_version": SCHEMA_VERSION,
                "candidate_id": str(candidate_id or ""),
                "target": norm_target,
                "passed": False,
                "now_utc": repr(now_utc),
                "violations": violations,
                "violation_codes": [v["code"] for v in violations],
                "lease_count": len(leases),
            }
            body["digest"] = sha256_canonical_json(body)
            return body
        now_dt = parsed_now
        now_iso = now_dt.isoformat()

    violations: list[dict[str, Any]] = []
    if not norm_target:
        violations.append(
            _make_violation(
                "target_missing",
                "Candidate target must be a non-empty string.",
                field="target",
            )
        )

    for idx, lease in enumerate(leases):
        violations.extend(
            _check_lease(lease, index=idx, now_dt=now_dt, target=norm_target)
        )

    violations.extend(_check_tombstone(tombstone, target=norm_target))

    passed = len(violations) == 0
    body = {
        "schema_version": SCHEMA_VERSION,
        "candidate_id": str(candidate_id or ""),
        "target": norm_target,
        "passed": passed,
        "now_utc": now_iso,
        "violations": violations,
        "violation_codes": sorted({v["code"] for v in violations}),
        "lease_count": len(leases),
    }
    body["digest"] = sha256_canonical_json(body)
    return body


def verify_retire_batch(
    candidates: Sequence[Mapping[str, Any]],
    *,
    now_utc: str | datetime | float | None = None,
) -> dict[str, Any]:
    """Deterministically verify a batch of retire candidates."""
    results: list[dict[str, Any]] = []
    for idx, cand in enumerate(candidates):
        if not isinstance(cand, Mapping):
            v = _make_violation(
                "candidate_malformed",
                f"Candidate at index {idx} must be a mapping.",
                field=f"candidates[{idx}]",
            )
            body: dict[str, Any] = {
                "schema_version": SCHEMA_VERSION,
                "candidate_id": "",
                "target": "",
                "passed": False,
                "now_utc": str(now_utc or ""),
                "violations": [v],
                "violation_codes": [v["code"]],
                "lease_count": 0,
            }
            body["digest"] = sha256_canonical_json(body)
            results.append(body)
            continue
        results.append(
            verify_retire_candidate(
                target=str(cand.get("target") or ""),
                leases=cand.get("leases") or (),
                tombstone=cand.get("tombstone"),
                now_utc=cand.get("now_utc", now_utc),
                candidate_id=str(cand.get("candidate_id") or ""),
            )
        )

    passed_count = sum(1 for r in results if r["passed"])
    failed_count = len(results) - passed_count
    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "total": len(results),
        "passed_count": passed_count,
        "failed_count": failed_count,
        "passed": failed_count == 0,
        "results": results,
    }
    report["digest"] = sha256_canonical_json(report)
    return report
