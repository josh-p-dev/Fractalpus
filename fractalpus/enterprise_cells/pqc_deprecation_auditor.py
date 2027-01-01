"""Cross-Repo PQC Algorithm Deprecation & Zero-Ed25519/P-256/SHA-1 Migration Auditor (FN-1 / #8983).

Pure Python 3.10+ standard library implementation providing:
- Allowlist enforcement for PQC signing algorithms (``ML-DSA-87``, ``SLH-DSA``
  including FIPS 205 parameter variants such as ``SLH-DSA-SHA2-256s``) and
  digest algorithms (``SHA-384``, ``SHA-512``) with boundary-safe matching
- Fail-closed rejection of deprecated classical / weak primitives (``Ed25519``,
  ``P-256``, ``ECDSA-P256``, ``RSA-1024``..``RSA-4096``, ``SHA-1``, ``MD5``),
  unknown/unapproved algorithms, and malformed usage records
- Concrete PQC migration guidance per offending ``component_id``
- Atomic audit receipt persistence via :mod:`fractalpus.fs_atomic`
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json

PQC_DEPRECATION_SCHEMA_VERSION = "fractalpus.pqc.deprecation_audit.v1"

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
    "rsa-1024",
    "rsa-2048",
    "rsa-3072",
    "rsa-4096",
    "sha-1",
    "sha1",
    "md5",
)

_SIGNING_REPLACEMENT = "ML-DSA-87 or SLH-DSA (FIPS 204/205)"
_DIGEST_REPLACEMENT = "SHA-384 or SHA-512"

__all__ = [
    "APPROVED_PQC_DIGEST_ALGORITHMS",
    "APPROVED_PQC_SIGNING_ALGORITHMS",
    "DEPRECATED_CLASSICAL_ALGORITHMS",
    "PQC_DEPRECATION_SCHEMA_VERSION",
    "CryptoUsageRecord",
    "PQCDeprecationAuditReport",
    "PQCDeprecationViolation",
    "audit_pqc_algorithm_deprecation",
    "persist_deprecation_audit_receipt",
    "verify_release_pqc_zero_tolerance",
]


@dataclass(frozen=True)
class CryptoUsageRecord:
    """Single cryptographic algorithm usage record across a repository."""

    component_id: str
    algorithm: str
    digest_algorithm: str | None = "SHA-384"
    repo: str | None = None
    file_path: str | None = None
    usage_context: str | None = None

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> CryptoUsageRecord:
        """Construct a validated :class:`CryptoUsageRecord` from a mapping."""
        if not isinstance(data, Mapping):
            raise TypeError("crypto usage record must be a mapping")
        component_id = data.get("component_id")
        if not isinstance(component_id, str) or not component_id.strip():
            raise ValueError("component_id must be a non-empty string")
        algorithm = data.get("algorithm")
        if not isinstance(algorithm, str) or not algorithm.strip():
            raise ValueError("algorithm must be a non-empty string")

        digest_algorithm = data.get("digest_algorithm", "SHA-384")
        if isinstance(digest_algorithm, str):
            digest_algorithm = digest_algorithm.strip() or None

        repo = data.get("repo")
        file_path = data.get("file_path")
        usage_context = data.get("usage_context")
        return cls(
            component_id=component_id.strip(),
            algorithm=algorithm.strip(),
            digest_algorithm=digest_algorithm,
            repo=repo.strip() if isinstance(repo, str) and repo.strip() else None,
            file_path=file_path.strip() if isinstance(file_path, str) and file_path.strip() else None,
            usage_context=(
                usage_context.strip()
                if isinstance(usage_context, str) and usage_context.strip()
                else None
            ),
        )


@dataclass(frozen=True)
class PQCDeprecationViolation:
    """Single fail-closed deprecation or policy violation finding."""

    component_id: str
    algorithm: str
    reason: str
    recommended_replacement: str
    severity: str = "error"
    field: str = "algorithm"
    repo: str | None = None
    file_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "component_id": self.component_id,
            "algorithm": self.algorithm,
            "reason": self.reason,
            "recommended_replacement": self.recommended_replacement,
            "severity": self.severity,
            "field": self.field,
            "repo": self.repo,
            "file_path": self.file_path,
        }


@dataclass(frozen=True)
class PQCDeprecationAuditReport:
    """Immutable audit receipt produced by :func:`audit_pqc_algorithm_deprecation`."""

    schema_version: str
    compliant: bool
    checked_at: str
    checked_count: int
    compliant_components: tuple[str, ...]
    violations: tuple[PQCDeprecationViolation, ...]
    summary: str
    receipt_sha256: str
    receipt_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "compliant": self.compliant,
            "checked_at": self.checked_at,
            "checked_count": self.checked_count,
            "compliant_components": list(self.compliant_components),
            "violations": [v.to_dict() for v in self.violations],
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


def _match_first(text: str, patterns: list[tuple[str, re.Pattern[str]]]) -> str | None:
    for name, pattern in patterns:
        if pattern.search(text):
            return name
    return None


def _compute_receipt_sha256(core_payload: Mapping[str, Any]) -> str:
    canonical = json.dumps(
        core_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _extract_fallback_component_id(entry: Any, idx: int) -> str:
    if isinstance(entry, Mapping):
        raw = entry.get("component_id")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return f"record[{idx}]"


def persist_deprecation_audit_receipt(
    report: PQCDeprecationAuditReport,
    receipt_path: Path | str,
) -> Path:
    """Persist a deprecation audit report atomically via :func:`fractalpus.fs_atomic.atomic_write_json`."""
    target = Path(receipt_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(target, report.to_dict())
    return target


def audit_pqc_algorithm_deprecation(
    records: Sequence[CryptoUsageRecord | Mapping[str, Any]],
    *,
    now: datetime | None = None,
    require_digest: bool = True,
    receipt_path: Path | str | None = None,
) -> PQCDeprecationAuditReport:
    """Audit cryptographic usage records for deprecated classical/weak algorithms.

    Fails closed on malformed records, deprecated primitives (``Ed25519``,
    ``P-256``, ``ECDSA-P256``, ``RSA-*``, ``SHA-1``, ``MD5``), and unknown or
    unapproved signing/digest algorithms.
    """
    current = _utc_now(now)
    checked_at = current.isoformat()

    compliant_components: list[str] = []
    violations: list[PQCDeprecationViolation] = []
    checked_count = 0

    if not isinstance(records, (list, tuple)):
        violations.append(
            PQCDeprecationViolation(
                component_id="records",
                algorithm="",
                reason="records_invalid",
                recommended_replacement=f"Provide a sequence of CryptoUsageRecord using {_SIGNING_REPLACEMENT}",
                field="records",
            )
        )
    else:
        for idx, entry in enumerate(records):
            checked_count += 1
            if isinstance(entry, CryptoUsageRecord):
                record = entry
            elif isinstance(entry, Mapping):
                try:
                    record = CryptoUsageRecord.from_mapping(entry)
                except (TypeError, ValueError) as exc:
                    bad_id = _extract_fallback_component_id(entry, idx)
                    violations.append(
                        PQCDeprecationViolation(
                            component_id=bad_id,
                            algorithm=str(entry.get("algorithm", "")),
                            reason=f"record_invalid:{exc}",
                            recommended_replacement=_SIGNING_REPLACEMENT,
                            repo=entry.get("repo") if isinstance(entry.get("repo"), str) else None,
                            file_path=(
                                entry.get("file_path")
                                if isinstance(entry.get("file_path"), str)
                                else None
                            ),
                        )
                    )
                    continue
            else:
                violations.append(
                    PQCDeprecationViolation(
                        component_id=f"record[{idx}]",
                        algorithm="",
                        reason="record_invalid:expected_mapping_or_CryptoUsageRecord",
                        recommended_replacement=_SIGNING_REPLACEMENT,
                    )
                )
                continue

            component_ok = True
            alg = record.algorithm.strip() if isinstance(record.algorithm, str) else ""
            if not alg:
                component_ok = False
                violations.append(
                    PQCDeprecationViolation(
                        component_id=record.component_id,
                        algorithm="",
                        reason="algorithm_invalid",
                        recommended_replacement=_SIGNING_REPLACEMENT,
                        repo=record.repo,
                        file_path=record.file_path,
                    )
                )
            else:
                deprecated_alg = _match_first(alg, _DEPRECATED_PATTERNS)
                if deprecated_alg is not None:
                    component_ok = False
                    violations.append(
                        PQCDeprecationViolation(
                            component_id=record.component_id,
                            algorithm=alg,
                            reason=f"algorithm_deprecated:{deprecated_alg}",
                            recommended_replacement=_SIGNING_REPLACEMENT,
                            repo=record.repo,
                            file_path=record.file_path,
                        )
                    )
                elif _match_first(alg, _APPROVED_SIGNING_PATTERNS) is None:
                    component_ok = False
                    violations.append(
                        PQCDeprecationViolation(
                            component_id=record.component_id,
                            algorithm=alg,
                            reason="algorithm_unapproved",
                            recommended_replacement=_SIGNING_REPLACEMENT,
                            repo=record.repo,
                            file_path=record.file_path,
                        )
                    )

            digest_alg = record.digest_algorithm
            if digest_alg is None or (isinstance(digest_alg, str) and not digest_alg.strip()):
                if require_digest:
                    component_ok = False
                    violations.append(
                        PQCDeprecationViolation(
                            component_id=record.component_id,
                            algorithm="",
                            reason="digest_missing",
                            recommended_replacement=_DIGEST_REPLACEMENT,
                            field="digest_algorithm",
                            repo=record.repo,
                            file_path=record.file_path,
                        )
                    )
            elif not isinstance(digest_alg, str):
                component_ok = False
                violations.append(
                    PQCDeprecationViolation(
                        component_id=record.component_id,
                        algorithm=str(digest_alg),
                        reason="digest_invalid",
                        recommended_replacement=_DIGEST_REPLACEMENT,
                        field="digest_algorithm",
                        repo=record.repo,
                        file_path=record.file_path,
                    )
                )
            else:
                norm_digest = digest_alg.strip()
                deprecated_digest = _match_first(norm_digest, _DEPRECATED_PATTERNS)
                if deprecated_digest is not None:
                    component_ok = False
                    violations.append(
                        PQCDeprecationViolation(
                            component_id=record.component_id,
                            algorithm=norm_digest,
                            reason=f"digest_deprecated:{deprecated_digest}",
                            recommended_replacement=_DIGEST_REPLACEMENT,
                            field="digest_algorithm",
                            repo=record.repo,
                            file_path=record.file_path,
                        )
                    )
                elif _match_first(norm_digest, _APPROVED_DIGEST_PATTERNS) is None:
                    component_ok = False
                    violations.append(
                        PQCDeprecationViolation(
                            component_id=record.component_id,
                            algorithm=norm_digest,
                            reason="digest_unapproved",
                            recommended_replacement=_DIGEST_REPLACEMENT,
                            field="digest_algorithm",
                            repo=record.repo,
                            file_path=record.file_path,
                        )
                    )

            if component_ok:
                compliant_components.append(record.component_id)

    compliant = len(violations) == 0
    if compliant:
        summary = f"PASS: {len(compliant_components)} compliant PQC component(s)"
    else:
        summary = (
            f"FAIL: {len(violations)} violation(s) across {checked_count} component(s), "
            f"{len(compliant_components)} compliant"
        )

    core_payload = {
        "schema_version": PQC_DEPRECATION_SCHEMA_VERSION,
        "compliant": compliant,
        "checked_at": checked_at,
        "checked_count": checked_count,
        "compliant_components": compliant_components,
        "violations": [v.to_dict() for v in violations],
        "summary": summary,
    }
    digest = _compute_receipt_sha256(core_payload)
    report = PQCDeprecationAuditReport(
        schema_version=PQC_DEPRECATION_SCHEMA_VERSION,
        compliant=compliant,
        checked_at=checked_at,
        checked_count=checked_count,
        compliant_components=tuple(compliant_components),
        violations=tuple(violations),
        summary=summary,
        receipt_sha256=digest,
        receipt_path=str(receipt_path) if receipt_path is not None else None,
    )
    if receipt_path is not None:
        persist_deprecation_audit_receipt(report, receipt_path)
    return report


def verify_release_pqc_zero_tolerance(
    posture: Any,
    *,
    now: datetime | None = None,
    max_key_age_seconds: float | None = None,
) -> Any:
    """Delegate release-level PQC zero-tolerance verification to the FV-3 verifier."""
    from fractalpus.enterprise_cells.pqc_zero_tolerance_verifier import (
        verify_pqc_zero_tolerance,
    )

    return verify_pqc_zero_tolerance(
        posture,
        now=now,
        max_key_age_seconds=max_key_age_seconds,
    )
