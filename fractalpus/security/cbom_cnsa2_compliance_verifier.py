"""PQC CNSA 2.0 CBOM algorithm-inventory and legacy-cipher zero-tolerance verifier.

Validates Cryptographic Bill of Materials (CBOM) inventories produced by
``fractalpus.security.cbom_scanner`` against CNSA 2.0 policy:
- Approved primitives: ``SLH-DSA``, ``ML-DSA-87``, ``ML-KEM-1024``,
  ``SHA-384``, ``SHA-512``, ``AES-256``.
- Fail-closed rejection of empty, malformed, or missing inventories.
- Fail-closed rejection of banned legacy ciphers (``MD5``, ``SHA-1``,
  ``RSA-2048``, ``ECDSA-P256``, ``P-256``, ``SECP256R1``, ``prime256v1``,
  ``DSA``, ``DH-group-22/23/24``, ``BN254``, ``BLS12-381``, ``ec_pairing``,
  ``Ed25519``) as well as any non-approved or ``deprecated_blocked`` primitive
  under zero-tolerance mode.
- Deterministic ``SHA-384`` compliance attestation receipts over canonical JSON.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.security.cbom_scanner import (
    STATUS_CNSA2_APPROVED,
    STATUS_DEPRECATED_BLOCKED,
    Finding,
    scan_repository,
)

SCHEMA_VERSION = "1.0"
VERIFIER_NAME = "fractalpus.security.cbom_cnsa2_compliance_verifier"
POLICY_CNSA2_ZERO_TOLERANCE = "cnsa2_zero_tolerance"
POLICY_CNSA2_BANNED_ONLY = "cnsa2_banned_only"

CNSA2_APPROVED_PRIMITIVES: frozenset[str] = frozenset(
    {
        "SLH-DSA",
        "ML-DSA-87",
        "ML-KEM-1024",
        "SHA-384",
        "SHA-512",
        "AES-256",
    }
)

BANNED_LEGACY_PRIMITIVES: frozenset[str] = frozenset(
    {
        "MD5",
        "SHA-1",
        "RSA-2048",
        "ECDSA-P256",
        "P-256",
        "SECP256R1",
        "PRIME256V1",
        "DSA",
        "DH-GROUP-22",
        "DH-GROUP-23",
        "DH-GROUP-24",
        "BN254",
        "BLS12-381",
        "EC-PAIRING",
        "EC_PAIRING",
        "ED25519",
    }
)

REQUIRED_FINDING_KEYS: tuple[str, ...] = (
    "file",
    "line",
    "language",
    "primitive",
    "category",
    "status",
)

_APPROVED_NORMALIZED: dict[str, str] = {
    name.upper().replace("_", "-"): name for name in CNSA2_APPROVED_PRIMITIVES
}
_BANNED_NORMALIZED: frozenset[str] = frozenset(
    name.upper().replace("_", "-") for name in BANNED_LEGACY_PRIMITIVES
)


def _normalize_primitive(raw: str) -> str:
    """Normalize a primitive identifier for policy comparison."""
    return raw.strip().upper().replace("_", "-").replace(" ", "-")


def _canonical_json(payload: Any) -> str:
    """Serialize ``payload`` to deterministic canonical JSON."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def compute_sha384_digest(payload: Any) -> str:
    """Return the hex ``SHA-384`` digest of the canonical JSON for ``payload``."""
    return hashlib.sha384(_canonical_json(payload).encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class ComplianceViolation:
    """Single CNSA 2.0 compliance failure recorded in an attestation receipt."""

    code: str
    reason: str
    primitive: str | None = None
    file: str | None = None
    line: int | None = None
    status: str | None = None
    index: int | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize violation deterministically."""
        return {
            "code": self.code,
            "reason": self.reason,
            "primitive": self.primitive,
            "file": self.file,
            "line": self.line,
            "status": self.status,
            "index": self.index,
        }


@dataclass(frozen=True, slots=True)
class CbomCnsa2AttestationReceipt:
    """Deterministic ``SHA-384`` attestation receipt for a CBOM verification run."""

    schema_version: str
    verifier: str
    policy: str
    compliant: bool
    total_findings: int
    approved_count: int
    banned_count: int
    non_approved_count: int
    malformed_count: int
    approved_primitives: tuple[str, ...]
    violations: tuple[ComplianceViolation, ...]
    inventory_sha384: str
    attestation_sha384: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize receipt with its deterministic ``SHA-384`` digest."""
        return {
            "schema_version": self.schema_version,
            "verifier": self.verifier,
            "policy": self.policy,
            "compliant": self.compliant,
            "total_findings": self.total_findings,
            "approved_count": self.approved_count,
            "banned_count": self.banned_count,
            "non_approved_count": self.non_approved_count,
            "malformed_count": self.malformed_count,
            "approved_primitives": list(self.approved_primitives),
            "violations": [v.to_dict() for v in self.violations],
            "inventory_sha384": self.inventory_sha384,
            "attestation_sha384": self.attestation_sha384,
        }


def _build_receipt(
    *,
    policy: str,
    total_findings: int,
    approved_count: int,
    banned_count: int,
    non_approved_count: int,
    malformed_count: int,
    approved_primitives: Sequence[str],
    violations: Sequence[ComplianceViolation],
    inventory_material: Any,
) -> CbomCnsa2AttestationReceipt:
    sorted_approved = tuple(sorted(set(approved_primitives)))
    sorted_violations = tuple(
        sorted(
            violations,
            key=lambda v: (
                v.code,
                v.file or "",
                v.line if v.line is not None else -1,
                v.index if v.index is not None else -1,
                v.primitive or "",
                v.reason,
            ),
        )
    )
    compliant = len(sorted_violations) == 0 and total_findings > 0
    inventory_sha384 = compute_sha384_digest(inventory_material)
    body = {
        "schema_version": SCHEMA_VERSION,
        "verifier": VERIFIER_NAME,
        "policy": policy,
        "compliant": compliant,
        "total_findings": total_findings,
        "approved_count": approved_count,
        "banned_count": banned_count,
        "non_approved_count": non_approved_count,
        "malformed_count": malformed_count,
        "approved_primitives": list(sorted_approved),
        "violations": [v.to_dict() for v in sorted_violations],
        "inventory_sha384": inventory_sha384,
    }
    attestation_sha384 = compute_sha384_digest(body)
    return CbomCnsa2AttestationReceipt(
        schema_version=SCHEMA_VERSION,
        verifier=VERIFIER_NAME,
        policy=policy,
        compliant=compliant,
        total_findings=total_findings,
        approved_count=approved_count,
        banned_count=banned_count,
        non_approved_count=non_approved_count,
        malformed_count=malformed_count,
        approved_primitives=sorted_approved,
        violations=sorted_violations,
        inventory_sha384=inventory_sha384,
        attestation_sha384=attestation_sha384,
    )


def _extract_finding_dict(
    entry: Any, index: int
) -> tuple[dict[str, Any] | None, ComplianceViolation | None]:
    if isinstance(entry, Finding):
        return entry.to_dict(), None
    if not isinstance(entry, Mapping):
        return None, ComplianceViolation(
            code="malformed_finding",
            reason=f"Finding at index {index} must be a Finding or mapping.",
            index=index,
        )

    missing = [key for key in REQUIRED_FINDING_KEYS if key not in entry]
    if missing:
        return None, ComplianceViolation(
            code="malformed_finding",
            reason=f"Finding at index {index} missing required keys: {', '.join(missing)}.",
            index=index,
        )

    file_val = entry["file"]
    line_val = entry["line"]
    language_val = entry["language"]
    primitive_val = entry["primitive"]
    category_val = entry["category"]
    status_val = entry["status"]

    if not all(
        isinstance(v, str) and v.strip()
        for v in (file_val, language_val, primitive_val, category_val, status_val)
    ):
        return None, ComplianceViolation(
            code="malformed_finding",
            reason=f"Finding at index {index} has non-string or blank required text field.",
            index=index,
        )

    if isinstance(line_val, bool) or not isinstance(line_val, int) or line_val < 1:
        return None, ComplianceViolation(
            code="malformed_finding",
            reason=f"Finding at index {index} must have a positive integer line number.",
            index=index,
        )

    return {
        "file": file_val,
        "line": line_val,
        "language": language_val,
        "primitive": primitive_val,
        "category": category_val,
        "status": status_val,
    }, None


def verify_cbom_cnsa2_compliance(
    inventory: Any,
    *,
    zero_tolerance: bool = True,
) -> CbomCnsa2AttestationReceipt:
    """Validate a CBOM inventory against CNSA 2.0 policy and emit a receipt.

    Parameters
    ----------
    inventory:
        Either a mapping containing a ``"findings"`` sequence (such as the
        report dict returned by ``cbom_scanner.scan_repository``) or a direct
        sequence of ``Finding`` objects / finding dicts.
    zero_tolerance:
        When ``True`` (default), reject any primitive not in
        ``CNSA2_APPROVED_PRIMITIVES`` or any status other than
        ``cnsa2_approved``. When ``False``, reject banned legacy ciphers,
        ``deprecated_blocked`` findings, and empty/malformed inventories.
    """
    policy = POLICY_CNSA2_ZERO_TOLERANCE if zero_tolerance else POLICY_CNSA2_BANNED_ONLY

    raw_findings: Sequence[Any]
    if isinstance(inventory, Mapping):
        if "findings" not in inventory:
            return _build_receipt(
                policy=policy,
                total_findings=0,
                approved_count=0,
                banned_count=0,
                non_approved_count=0,
                malformed_count=1,
                approved_primitives=(),
                violations=(
                    ComplianceViolation(
                        code="invalid_inventory",
                        reason="CBOM mapping is missing required 'findings' key.",
                    ),
                ),
                inventory_material={"error": "missing_findings"},
            )
        candidate = inventory["findings"]
        if isinstance(candidate, (str, bytes)) or not isinstance(candidate, Sequence):
            return _build_receipt(
                policy=policy,
                total_findings=0,
                approved_count=0,
                banned_count=0,
                non_approved_count=0,
                malformed_count=1,
                approved_primitives=(),
                violations=(
                    ComplianceViolation(
                        code="invalid_inventory",
                        reason="CBOM 'findings' field must be a sequence.",
                    ),
                ),
                inventory_material={"error": "findings_not_sequence"},
            )
        raw_findings = candidate
    elif not isinstance(inventory, (str, bytes)) and isinstance(inventory, Sequence):
        raw_findings = inventory
    else:
        return _build_receipt(
            policy=policy,
            total_findings=0,
            approved_count=0,
            banned_count=0,
            non_approved_count=0,
            malformed_count=1,
            approved_primitives=(),
            violations=(
                ComplianceViolation(
                    code="invalid_inventory",
                    reason="CBOM inventory must be a mapping with 'findings' or a sequence.",
                ),
            ),
            inventory_material={"error": f"invalid_type:{type(inventory).__name__}"},
        )

    if len(raw_findings) == 0:
        return _build_receipt(
            policy=policy,
            total_findings=0,
            approved_count=0,
            banned_count=0,
            non_approved_count=0,
            malformed_count=0,
            approved_primitives=(),
            violations=(
                ComplianceViolation(
                    code="empty_inventory",
                    reason="CBOM inventory contains zero findings (fail-closed).",
                ),
            ),
            inventory_material=[],
        )

    normalized_inventory: list[dict[str, Any]] = []
    violations: list[ComplianceViolation] = []
    approved_primitives: list[str] = []
    approved_count = 0
    banned_count = 0
    non_approved_count = 0
    malformed_count = 0

    for idx, entry in enumerate(raw_findings):
        item, err = _extract_finding_dict(entry, idx)
        if err is not None or item is None:
            malformed_count += 1
            if err is not None:
                violations.append(err)
            normalized_inventory.append({"index": idx, "malformed": True})
            continue

        normalized_inventory.append(item)
        norm_primitive = _normalize_primitive(item["primitive"])
        status = item["status"].strip()

        if norm_primitive in _BANNED_NORMALIZED or status == STATUS_DEPRECATED_BLOCKED:
            banned_count += 1
            violations.append(
                ComplianceViolation(
                    code="banned_legacy_primitive",
                    reason=(
                        f"Banned legacy or deprecated primitive '{item['primitive']}' "
                        f"(status={status}) is forbidden under CNSA 2.0."
                    ),
                    primitive=item["primitive"],
                    file=item["file"],
                    line=item["line"],
                    status=status,
                    index=idx,
                )
            )
            continue

        canonical_approved = _APPROVED_NORMALIZED.get(norm_primitive)
        if canonical_approved is not None and status == STATUS_CNSA2_APPROVED:
            approved_count += 1
            approved_primitives.append(canonical_approved)
            continue

        if zero_tolerance:
            non_approved_count += 1
            violations.append(
                ComplianceViolation(
                    code="non_cnsa2_primitive",
                    reason=(
                        f"Primitive '{item['primitive']}' (status={status}) is not "
                        "approved under CNSA 2.0 zero-tolerance policy."
                    ),
                    primitive=item["primitive"],
                    file=item["file"],
                    line=item["line"],
                    status=status,
                    index=idx,
                )
            )

    return _build_receipt(
        policy=policy,
        total_findings=len(raw_findings),
        approved_count=approved_count,
        banned_count=banned_count,
        non_approved_count=non_approved_count,
        malformed_count=malformed_count,
        approved_primitives=approved_primitives,
        violations=violations,
        inventory_material=normalized_inventory,
    )


def verify_repository_cbom_cnsa2(
    repo_root: Path,
    changed_files: Sequence[str | Path] | None = None,
    *,
    zero_tolerance: bool = True,
) -> CbomCnsa2AttestationReceipt:
    """Scan a repository via ``cbom_scanner`` and verify CNSA 2.0 compliance."""
    report = scan_repository(Path(repo_root), changed_files=changed_files)
    return verify_cbom_cnsa2_compliance(report, zero_tolerance=zero_tolerance)


__all__ = [
    "BANNED_LEGACY_PRIMITIVES",
    "CNSA2_APPROVED_PRIMITIVES",
    "POLICY_CNSA2_BANNED_ONLY",
    "POLICY_CNSA2_ZERO_TOLERANCE",
    "REQUIRED_FINDING_KEYS",
    "SCHEMA_VERSION",
    "VERIFIER_NAME",
    "CbomCnsa2AttestationReceipt",
    "ComplianceViolation",
    "compute_sha384_digest",
    "verify_cbom_cnsa2_compliance",
    "verify_repository_cbom_cnsa2",
]
