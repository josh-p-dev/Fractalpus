"""Stage-3 1M-DAU zero-intervention autonomy certification gate (EE-3 #8733)."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0"
STAGE_NAME = "stage3_1m_dau"
STAGE3_DAU_TARGET = 1_000_000


def _canonical_json(payload: Any) -> str:
    """Serialize payload into deterministic canonical JSON."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str)


def _sha256_hex(payload: Any) -> str:
    """Compute SHA-256 hex digest of canonical JSON representation."""
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _utc_now_iso() -> str:
    """Return current timezone.utc timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


def _is_strict_int(value: Any) -> bool:
    """Return True iff value is an int and not a bool."""
    return isinstance(value, int) and not isinstance(value, bool)


@dataclass(frozen=True)
class AutonomyEvidenceBundle:
    """Evidence bundle evaluated by the Stage-3 zero-intervention certifier."""

    founder_interventions_per_shift: int | None = None
    lock_errors: int | None = None
    bom_files: int | None = None
    pqc_strict: bool | None = None
    census_ok: bool | None = None
    shift_id: str | None = None
    evaluated_at_utc: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AutonomyEvidenceBundle:
        """Build an evidence bundle from a mapping, keeping missing fields as None."""
        raw_metadata = data.get("metadata")
        metadata = dict(raw_metadata) if isinstance(raw_metadata, Mapping) else {}
        shift_id = data.get("shift_id")
        evaluated_at_utc = data.get("evaluated_at_utc")
        return cls(
            founder_interventions_per_shift=data.get("founder_interventions_per_shift"),
            lock_errors=data.get("lock_errors"),
            bom_files=data.get("bom_files"),
            pqc_strict=data.get("pqc_strict"),
            census_ok=data.get("census_ok"),
            shift_id=shift_id if isinstance(shift_id, str) else None,
            evaluated_at_utc=evaluated_at_utc if isinstance(evaluated_at_utc, str) else None,
            metadata=metadata,
        )

    def to_evidence_dict(self) -> dict[str, Any]:
        """Return canonical dictionary of evidence fields for hashing."""
        return {
            "founder_interventions_per_shift": self.founder_interventions_per_shift,
            "lock_errors": self.lock_errors,
            "bom_files": self.bom_files,
            "pqc_strict": self.pqc_strict,
            "census_ok": self.census_ok,
            "shift_id": self.shift_id,
            "evaluated_at_utc": self.evaluated_at_utc,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class AutonomyCheckDiagnostic:
    """Result of a single Stage-3 zero-intervention SLO check."""

    check_name: str
    passed: bool
    actual: Any
    expected: Any
    reason: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize diagnostic to a JSON-compatible dict."""
        return {
            "check_name": self.check_name,
            "passed": self.passed,
            "actual": self.actual,
            "expected": self.expected,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ZeroInterventionCertificationReceipt:
    """Deterministic signed-by-digest receipt for Stage-3 zero-intervention certification."""

    schema_version: str
    stage: str
    dau_target: int
    certified: bool
    shift_id: str | None
    evaluated_at_utc: str
    checks: tuple[AutonomyCheckDiagnostic, ...]
    failing_checks: tuple[str, ...]
    evidence_digest_sha256: str
    receipt_digest_sha256: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize receipt to a JSON-compatible dict."""
        return {
            "schema_version": self.schema_version,
            "stage": self.stage,
            "dau_target": self.dau_target,
            "certified": self.certified,
            "shift_id": self.shift_id,
            "evaluated_at_utc": self.evaluated_at_utc,
            "checks": [check.to_dict() for check in self.checks],
            "failing_checks": list(self.failing_checks),
            "evidence_digest_sha256": self.evidence_digest_sha256,
            "receipt_digest_sha256": self.receipt_digest_sha256,
        }

    def to_json(self, indent: int | None = 2) -> str:
        """Serialize receipt to UTF-8-safe JSON string."""
        return json.dumps(self.to_dict(), indent=indent, sort_keys=True, ensure_ascii=True)

    def write_receipt(self, path: str | Path) -> Path:
        """Atomically write receipt JSON as UTF-8 without BOM."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = self.to_json(indent=2) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{target.name}.",
            suffix=".tmp",
            dir=str(target.parent),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            Path(tmp_name).replace(target)
        except Exception:
            Path(tmp_name).unlink(missing_ok=True)
            raise
        return target


def _check_zero_int(check_name: str, value: Any) -> AutonomyCheckDiagnostic:
    """Validate that value is strictly integer 0 (rejecting None, bool, non-int, negative, nonzero)."""
    if value is None:
        return AutonomyCheckDiagnostic(
            check_name=check_name,
            passed=False,
            actual=None,
            expected=0,
            reason=f"{check_name} is missing",
        )
    if not _is_strict_int(value):
        return AutonomyCheckDiagnostic(
            check_name=check_name,
            passed=False,
            actual=value,
            expected=0,
            reason=f"{check_name} must be an int (got {type(value).__name__})",
        )
    if value < 0:
        return AutonomyCheckDiagnostic(
            check_name=check_name,
            passed=False,
            actual=value,
            expected=0,
            reason=f"{check_name} must be non-negative (got {value})",
        )
    if value != 0:
        return AutonomyCheckDiagnostic(
            check_name=check_name,
            passed=False,
            actual=value,
            expected=0,
            reason=f"{check_name} expected 0, got {value}",
        )
    return AutonomyCheckDiagnostic(
        check_name=check_name,
        passed=True,
        actual=value,
        expected=0,
        reason="ok",
    )


def _check_strict_true(check_name: str, value: Any) -> AutonomyCheckDiagnostic:
    """Validate that value is strictly boolean True."""
    if value is None:
        return AutonomyCheckDiagnostic(
            check_name=check_name,
            passed=False,
            actual=None,
            expected=True,
            reason=f"{check_name} is missing",
        )
    if not isinstance(value, bool):
        return AutonomyCheckDiagnostic(
            check_name=check_name,
            passed=False,
            actual=value,
            expected=True,
            reason=f"{check_name} must be a bool (got {type(value).__name__})",
        )
    if value is not True:
        return AutonomyCheckDiagnostic(
            check_name=check_name,
            passed=False,
            actual=value,
            expected=True,
            reason=f"{check_name} expected True, got {value}",
        )
    return AutonomyCheckDiagnostic(
        check_name=check_name,
        passed=True,
        actual=value,
        expected=True,
        reason="ok",
    )


def _build_receipt(
    *,
    checks: tuple[AutonomyCheckDiagnostic, ...],
    shift_id: str | None,
    evaluated_at_utc: str,
    evidence_payload: Any,
) -> ZeroInterventionCertificationReceipt:
    """Build receipt with deterministic evidence and receipt SHA-256 digests."""
    failing_checks = tuple(check.check_name for check in checks if not check.passed)
    certified = len(failing_checks) == 0
    evidence_digest = _sha256_hex(evidence_payload)
    receipt_body = {
        "schema_version": SCHEMA_VERSION,
        "stage": STAGE_NAME,
        "dau_target": STAGE3_DAU_TARGET,
        "certified": certified,
        "shift_id": shift_id,
        "evaluated_at_utc": evaluated_at_utc,
        "checks": [check.to_dict() for check in checks],
        "failing_checks": list(failing_checks),
        "evidence_digest_sha256": evidence_digest,
    }
    receipt_digest = _sha256_hex(receipt_body)
    return ZeroInterventionCertificationReceipt(
        schema_version=SCHEMA_VERSION,
        stage=STAGE_NAME,
        dau_target=STAGE3_DAU_TARGET,
        certified=certified,
        shift_id=shift_id,
        evaluated_at_utc=evaluated_at_utc,
        checks=checks,
        failing_checks=failing_checks,
        evidence_digest_sha256=evidence_digest,
        receipt_digest_sha256=receipt_digest,
    )


def certify_zero_intervention(
    evidence: AutonomyEvidenceBundle | Mapping[str, Any] | None,
) -> ZeroInterventionCertificationReceipt:
    """Evaluate Stage-3 1M-DAU zero-intervention SLOs and emit a deterministic receipt.

    Fails closed on None, invalid bundle types, missing fields, bool-as-int,
    negative counts, non-int counts, and non-bool flags.
    """
    if evidence is None:
        checks = (
            AutonomyCheckDiagnostic(
                check_name="evidence_bundle",
                passed=False,
                actual=None,
                expected="AutonomyEvidenceBundle",
                reason="evidence bundle is None",
            ),
        )
        return _build_receipt(
            checks=checks,
            shift_id=None,
            evaluated_at_utc=_utc_now_iso(),
            evidence_payload={"evidence": None},
        )

    if isinstance(evidence, Mapping):
        bundle = AutonomyEvidenceBundle.from_dict(evidence)
    elif isinstance(evidence, AutonomyEvidenceBundle):
        bundle = evidence
    else:
        checks = (
            AutonomyCheckDiagnostic(
                check_name="evidence_bundle",
                passed=False,
                actual=type(evidence).__name__,
                expected="AutonomyEvidenceBundle | Mapping",
                reason=f"unsupported evidence type: {type(evidence).__name__}",
            ),
        )
        return _build_receipt(
            checks=checks,
            shift_id=None,
            evaluated_at_utc=_utc_now_iso(),
            evidence_payload={"evidence_type": type(evidence).__name__},
        )

    checks = (
        _check_zero_int("founder_interventions_per_shift", bundle.founder_interventions_per_shift),
        _check_zero_int("lock_errors", bundle.lock_errors),
        _check_zero_int("bom_files", bundle.bom_files),
        _check_strict_true("pqc_strict", bundle.pqc_strict),
        _check_strict_true("census_ok", bundle.census_ok),
    )
    evaluated_at = bundle.evaluated_at_utc if bundle.evaluated_at_utc is not None else _utc_now_iso()
    return _build_receipt(
        checks=checks,
        shift_id=bundle.shift_id,
        evaluated_at_utc=evaluated_at,
        evidence_payload=bundle.to_evidence_dict(),
    )
