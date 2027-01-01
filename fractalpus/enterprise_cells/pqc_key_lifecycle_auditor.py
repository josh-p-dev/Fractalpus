"""Post-Quantum Key Lifecycle & Rotation Schedule Auditor (FH-1 / #8945).

Pure Python 3.10+ standard library implementation providing:
- Validation of PQC signing algorithms (``ML-DSA-87``, ``SLH-DSA`` including
  FIPS 205 parameter variants such as ``SLH-DSA-SHA2-256s``) and digest
  algorithms (``SHA-384``, ``SHA-512``) with boundary-safe matching
- Fail-closed rejection of deprecated classical / weak algorithms and malformed
  records or invalid ISO-8601 timestamps
- Key lifecycle classification into ``healthy``, ``rotation_due``, and
  ``expired`` based on ``expires_at`` / ``not_after``, ``next_rotation_at``,
  ``grace_period_days``, ``warning_lead_days``, and ``rotation_cadence_days``
  anchor fallback
- Atomic audit receipt persistence via :mod:`fractalpus.fs_atomic`
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fractalpus.enterprise_cells.pqc_deprecation_auditor import (
    PQCDeprecationAuditReport,
    audit_pqc_algorithm_deprecation,
)
from fractalpus.fs_atomic import atomic_write_json

PQC_KEY_LIFECYCLE_SCHEMA_VERSION = "fractalpus.pqc.key_lifecycle_audit.v1"

APPROVED_PQC_SIGNING_ALGORITHMS: tuple[str, ...] = (
    "ml-dsa-87",
    "slh-dsa",
)

APPROVED_PQC_DIGEST_ALGORITHMS: tuple[str, ...] = (
    "sha-384",
    "sha-512",
)

DEPRECATED_CLASSICAL_ALGORITHMS: tuple[str, ...] = (
    "ed25519",
    "p-256",
    "ecdsa-p256",
    "ecdsa_p256",
    "sha1",
    "sha-1",
    "md5",
    "rsa-1024",
    "rsa-2048",
    "rsa-3072",
    "rsa-4096",
)

__all__ = [
    "APPROVED_PQC_DIGEST_ALGORITHMS",
    "APPROVED_PQC_SIGNING_ALGORITHMS",
    "DEPRECATED_CLASSICAL_ALGORITHMS",
    "PQC_KEY_LIFECYCLE_SCHEMA_VERSION",
    "KeyLifecycleAuditReport",
    "PQCKeyRecord",
    "audit_key_records_deprecation",
    "audit_pqc_algorithm_deprecation",
    "audit_pqc_key_lifecycle",
    "persist_key_lifecycle_receipt",
]


@dataclass(frozen=True)
class PQCKeyRecord:
    """Lifecycle metadata for a single post-quantum signing key."""

    key_id: str
    algorithm: str
    digest_algorithm: str | None = "SHA-384"
    created_at: str | None = None
    not_before: str | None = None
    expires_at: str | None = None
    last_rotated_at: str | None = None
    next_rotation_at: str | None = None
    rotation_cadence_days: int = 90
    warning_lead_days: int = 14
    grace_period_days: int = 0
    role: str | None = None

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> PQCKeyRecord:
        """Construct a :class:`PQCKeyRecord` from a mapping.

        Handles ``not_after`` as an alias for ``expires_at`` when ``expires_at``
        is absent or ``None``.
        """
        if not isinstance(data, Mapping):
            raise TypeError("key record must be a mapping")
        key_id = data.get("key_id")
        if not isinstance(key_id, str) or not key_id.strip():
            raise ValueError("key_id must be a non-empty string")
        algorithm = data.get("algorithm")
        if not isinstance(algorithm, str) or not algorithm.strip():
            raise ValueError("algorithm must be a non-empty string")

        expires_at = data.get("expires_at")
        if expires_at is None and "not_after" in data:
            expires_at = data.get("not_after")

        digest_algorithm = data.get("digest_algorithm", "SHA-384")
        rotation_cadence_days = data.get("rotation_cadence_days", 90)
        warning_lead_days = data.get("warning_lead_days", 14)
        grace_period_days = data.get("grace_period_days", 0)

        for field_name, val in (
            ("rotation_cadence_days", rotation_cadence_days),
            ("warning_lead_days", warning_lead_days),
            ("grace_period_days", grace_period_days),
        ):
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                raise ValueError(f"{field_name} must be a non-negative integer")

        return cls(
            key_id=key_id.strip(),
            algorithm=algorithm.strip(),
            digest_algorithm=digest_algorithm.strip() if isinstance(digest_algorithm, str) else digest_algorithm,
            created_at=data.get("created_at"),
            not_before=data.get("not_before"),
            expires_at=expires_at,
            last_rotated_at=data.get("last_rotated_at"),
            next_rotation_at=data.get("next_rotation_at"),
            rotation_cadence_days=rotation_cadence_days,
            warning_lead_days=warning_lead_days,
            grace_period_days=grace_period_days,
            role=data.get("role"),
        )


@dataclass(frozen=True)
class KeyLifecycleAuditReport:
    """Immutable audit receipt produced by :func:`audit_pqc_key_lifecycle`."""

    schema_version: str
    compliant: bool
    checked_at: str
    healthy_keys: list[str]
    rotation_due_keys: list[str]
    expired_keys: list[str]
    rejected_keys: list[str]
    key_statuses: dict[str, str]
    findings: list[str]
    summary: str
    receipt_sha256: str
    receipt_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "compliant": self.compliant,
            "checked_at": self.checked_at,
            "healthy_keys": list(self.healthy_keys),
            "rotation_due_keys": list(self.rotation_due_keys),
            "expired_keys": list(self.expired_keys),
            "rejected_keys": list(self.rejected_keys),
            "key_statuses": dict(self.key_statuses),
            "findings": list(self.findings),
            "summary": self.summary,
            "receipt_sha256": self.receipt_sha256,
            "receipt_path": self.receipt_path,
        }


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _parse_iso_datetime(value: str) -> datetime:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _compile_patterns(algorithms: tuple[str, ...]) -> list[tuple[str, re.Pattern[str]]]:
    patterns: list[tuple[str, re.Pattern[str]]] = []
    for raw_alg in algorithms:
        norm = raw_alg.strip().lower()
        if not norm:
            continue
        pattern = re.compile(rf"(?<![A-Za-z0-9]){re.escape(norm)}(?![A-Za-z0-9])", re.IGNORECASE)
        patterns.append((norm, pattern))
    return patterns


_APPROVED_SIGNING_PATTERNS = _compile_patterns(APPROVED_PQC_SIGNING_ALGORITHMS)
_APPROVED_DIGEST_PATTERNS = _compile_patterns(APPROVED_PQC_DIGEST_ALGORITHMS)
_DEPRECATED_PATTERNS = _compile_patterns(DEPRECATED_CLASSICAL_ALGORITHMS)


def _compute_receipt_sha256(core_payload: Mapping[str, Any]) -> str:
    canonical = json.dumps(core_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    return hashlib.sha256(canonical).hexdigest()


def _match_first(text: str, patterns: list[tuple[str, re.Pattern[str]]]) -> str | None:
    for name, pattern in patterns:
        if pattern.search(text):
            return name
    return None


def _is_approved_signing_algorithm(algorithm: str) -> bool:
    return _match_first(algorithm, _APPROVED_SIGNING_PATTERNS) is not None


def _is_approved_digest_algorithm(digest_algorithm: str) -> bool:
    return _match_first(digest_algorithm, _APPROVED_DIGEST_PATTERNS) is not None


def _find_deprecated_algorithm(text: str) -> str | None:
    return _match_first(text, _DEPRECATED_PATTERNS)


def persist_key_lifecycle_receipt(report: KeyLifecycleAuditReport, receipt_path: Path | str) -> Path:
    """Persist a key lifecycle audit report atomically via :func:`fractalpus.fs_atomic.atomic_write_json`."""
    target = Path(receipt_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(target, report.to_dict())
    return target


def audit_key_records_deprecation(
    records: Sequence[PQCKeyRecord | Mapping[str, Any]],
    *,
    now: datetime | None = None,
    require_digest: bool = True,
    receipt_path: Path | str | None = None,
) -> PQCDeprecationAuditReport:
    """Audit key lifecycle records for deprecated classical/weak algorithms via :mod:`pqc_deprecation_auditor`."""
    usage_records: list[dict[str, Any]] = []
    for entry in records:
        if isinstance(entry, PQCKeyRecord):
            usage_records.append(
                {
                    "component_id": entry.key_id,
                    "algorithm": entry.algorithm,
                    "digest_algorithm": entry.digest_algorithm,
                    "usage_context": entry.role,
                }
            )
        elif isinstance(entry, Mapping):
            usage_records.append(
                {
                    "component_id": entry.get("key_id", entry.get("component_id")),
                    "algorithm": entry.get("algorithm"),
                    "digest_algorithm": entry.get("digest_algorithm", "SHA-384"),
                    "usage_context": entry.get("role"),
                }
            )
        else:
            usage_records.append(entry)  # type: ignore[arg-type]
    return audit_pqc_algorithm_deprecation(
        usage_records,
        now=now,
        require_digest=require_digest,
        receipt_path=receipt_path,
    )


def _parse_optional_timestamp(
    value: Any,
    *,
    field_name: str,
    key_id: str,
    findings: list[str],
) -> tuple[datetime | None, bool]:
    if value is None:
        return None, True
    if not isinstance(value, str) or not value.strip():
        findings.append(f"key_timestamp_invalid:{key_id}:{field_name}")
        return None, False
    try:
        return _parse_iso_datetime(value), True
    except ValueError:
        findings.append(f"key_timestamp_invalid:{key_id}:{field_name}")
        return None, False


def _extract_fallback_key_id(entry: Any, idx: int) -> str:
    if isinstance(entry, Mapping):
        raw = entry.get("key_id")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return f"record[{idx}]"


def audit_pqc_key_lifecycle(
    records: Sequence[PQCKeyRecord | Mapping[str, Any]],
    *,
    now: datetime | None = None,
    require_digest: bool = True,
    receipt_path: Path | str | None = None,
) -> KeyLifecycleAuditReport:
    """Audit PQC signing key lifecycle records for algorithm hygiene and rotation freshness.

    Fails closed on malformed records, invalid timestamps, deprecated classical
    or weak algorithms, and expired/overdue keys. Keys within ``warning_lead_days``
    of expiry or next rotation are classified as ``rotation_due`` without failing
    compliance on their own.
    """
    current = _utc_now(now)
    checked_at = current.isoformat()

    healthy_keys: list[str] = []
    rotation_due_keys: list[str] = []
    expired_keys: list[str] = []
    rejected_keys: list[str] = []
    key_statuses: dict[str, str] = {}
    findings: list[str] = []

    if not isinstance(records, (list, tuple)):
        findings.append("records_invalid")
        rejected_keys.append("records")
    else:
        for idx, entry in enumerate(records):
            if isinstance(entry, PQCKeyRecord):
                record = entry
            elif isinstance(entry, Mapping):
                try:
                    record = PQCKeyRecord.from_mapping(entry)
                except (TypeError, ValueError):
                    bad_id = _extract_fallback_key_id(entry, idx)
                    rejected_keys.append(bad_id)
                    findings.append(f"key_record_invalid:{bad_id}")
                    continue
            else:
                bad_id = f"record[{idx}]"
                rejected_keys.append(bad_id)
                findings.append(f"key_record_invalid:{bad_id}")
                continue

            key_id = record.key_id.strip() if isinstance(record.key_id, str) else ""
            if not key_id:
                bad_id = f"record[{idx}]"
                rejected_keys.append(bad_id)
                findings.append(f"key_record_invalid:{bad_id}")
                continue

            # Validate signing algorithm
            alg = record.algorithm.strip() if isinstance(record.algorithm, str) else ""
            if not alg:
                rejected_keys.append(key_id)
                findings.append(f"key_algorithm_invalid:{key_id}")
                continue
            deprecated_alg = _find_deprecated_algorithm(alg)
            if deprecated_alg is not None:
                rejected_keys.append(key_id)
                findings.append(f"key_algorithm_deprecated:{key_id}:{deprecated_alg}")
                continue
            if not _is_approved_signing_algorithm(alg):
                rejected_keys.append(key_id)
                findings.append(f"key_algorithm_unapproved:{key_id}:{alg}")
                continue

            # Validate digest algorithm
            digest_alg = record.digest_algorithm
            if digest_alg is None or (isinstance(digest_alg, str) and not digest_alg.strip()):
                if require_digest:
                    rejected_keys.append(key_id)
                    findings.append(f"key_digest_missing:{key_id}")
                    continue
            elif not isinstance(digest_alg, str):
                rejected_keys.append(key_id)
                findings.append(f"key_digest_invalid:{key_id}")
                continue
            else:
                norm_digest = digest_alg.strip()
                deprecated_digest = _find_deprecated_algorithm(norm_digest)
                if deprecated_digest is not None:
                    rejected_keys.append(key_id)
                    findings.append(f"key_digest_deprecated:{key_id}:{deprecated_digest}")
                    continue
                if not _is_approved_digest_algorithm(norm_digest):
                    rejected_keys.append(key_id)
                    findings.append(f"key_digest_unapproved:{key_id}:{norm_digest}")
                    continue

            # Validate timestamps
            created_dt, ok_created = _parse_optional_timestamp(
                record.created_at, field_name="created_at", key_id=key_id, findings=findings
            )
            not_before_dt, ok_nb = _parse_optional_timestamp(
                record.not_before, field_name="not_before", key_id=key_id, findings=findings
            )
            expires_dt, ok_exp = _parse_optional_timestamp(
                record.expires_at, field_name="expires_at", key_id=key_id, findings=findings
            )
            last_rotated_dt, ok_lr = _parse_optional_timestamp(
                record.last_rotated_at, field_name="last_rotated_at", key_id=key_id, findings=findings
            )
            next_rotation_dt, ok_nr = _parse_optional_timestamp(
                record.next_rotation_at, field_name="next_rotation_at", key_id=key_id, findings=findings
            )
            if not (ok_created and ok_nb and ok_exp and ok_lr and ok_nr):
                rejected_keys.append(key_id)
                continue

            if not_before_dt is not None and current < not_before_dt:
                findings.append(f"key_not_yet_valid:{key_id}")

            # Determine effective deadlines
            deadlines: list[datetime] = []
            grace_delta = timedelta(days=record.grace_period_days) if record.grace_period_days > 0 else timedelta(0)
            if expires_dt is not None:
                deadlines.append(expires_dt + grace_delta)
            if next_rotation_dt is not None:
                deadlines.append(next_rotation_dt + grace_delta)
            if not deadlines:
                anchor = last_rotated_dt or created_dt or not_before_dt
                if anchor is not None and record.rotation_cadence_days > 0:
                    deadlines.append(anchor + timedelta(days=record.rotation_cadence_days) + grace_delta)

            if not deadlines:
                status = "healthy"
            else:
                earliest_deadline = min(deadlines)
                warning_delta = timedelta(days=record.warning_lead_days)
                if current > earliest_deadline:
                    status = "expired"
                elif current >= earliest_deadline - warning_delta:
                    status = "rotation_due"
                else:
                    status = "healthy"

            key_statuses[key_id] = status
            if status == "expired":
                expired_keys.append(key_id)
                findings.append(f"key_expired:{key_id}")
            elif status == "rotation_due":
                rotation_due_keys.append(key_id)
                findings.append(f"key_rotation_due:{key_id}")
            else:
                healthy_keys.append(key_id)

    compliant = len(expired_keys) == 0 and len(rejected_keys) == 0 and "records_invalid" not in findings
    if not compliant:
        summary = (
            f"FAIL: {len(expired_keys)} expired, {len(rejected_keys)} rejected, "
            f"{len(rotation_due_keys)} rotation_due, {len(healthy_keys)} healthy"
        )
    elif rotation_due_keys:
        summary = (
            f"PASS (rotation_due): {len(rotation_due_keys)} rotation_due, {len(healthy_keys)} healthy"
        )
    else:
        summary = f"PASS: {len(healthy_keys)} healthy PQC key(s)"

    core_payload = {
        "schema_version": PQC_KEY_LIFECYCLE_SCHEMA_VERSION,
        "compliant": compliant,
        "checked_at": checked_at,
        "healthy_keys": healthy_keys,
        "rotation_due_keys": rotation_due_keys,
        "expired_keys": expired_keys,
        "rejected_keys": rejected_keys,
        "key_statuses": key_statuses,
        "findings": findings,
        "summary": summary,
    }
    digest = _compute_receipt_sha256(core_payload)
    report = KeyLifecycleAuditReport(
        schema_version=PQC_KEY_LIFECYCLE_SCHEMA_VERSION,
        compliant=compliant,
        checked_at=checked_at,
        healthy_keys=healthy_keys,
        rotation_due_keys=rotation_due_keys,
        expired_keys=expired_keys,
        rejected_keys=rejected_keys,
        key_statuses=key_statuses,
        findings=findings,
        summary=summary,
        receipt_sha256=digest,
        receipt_path=str(receipt_path) if receipt_path is not None else None,
    )
    if receipt_path is not None:
        persist_key_lifecycle_receipt(report, receipt_path)
    return report
