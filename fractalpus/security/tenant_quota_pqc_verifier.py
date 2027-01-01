"""CNSA 2.0 SHA-384 tenant quota-guardrail & cross-tenant isolation verifier.

Pure Python 3.10+ standard library module that verifies multi-tenant quota
enforcement and zero cross-tenant bleed against
:class:`fractalpus.security.tenant_quota_guardrails.TenantQuotaGuardrails`,
emitting deterministic CNSA 2.0 ``SHA-384`` attestation receipts.

All receipts are sanitized of machine-local host paths and verified fail-closed.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from fractalpus.security.tenant_quota_guardrails import (
    TenantQuotaExceededError,
    TenantQuotaGuardrails,
    validate_tenant_id,
    validate_usd_amount,
)

__all__ = [
    "ATTESTATION_SCHEMA_VERSION",
    "DIGEST_ALGORITHM",
    "TenantIsolationAttestation",
    "TenantQuotaAttestationError",
    "assert_tenant_isolation",
    "build_isolation_receipt",
    "canonical_json_bytes",
    "compute_sha384_digest",
    "sanitize_attestation_text",
    "verify_isolation_receipt",
    "verify_tenant_isolation",
]

ATTESTATION_SCHEMA_VERSION = "1.0"
DIGEST_ALGORITHM = "SHA-384"

_SHA384_HEX_RE = re.compile(r"^[0-9a-f]{96}$")
_HOST_PATH_RE = re.compile(
    r"(?:[A-Za-z]:\\|/" + r"Users/|/" + r"home/)[^\s'\",;)]+"
)


class TenantQuotaAttestationError(ValueError):
    """Raised fail-closed when isolation verification or receipt validation fails."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "attestation_invalid",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.error_code = str(error_code)
        self.details: dict[str, Any] = dict(details) if details is not None else {}
        super().__init__(sanitize_attestation_text(message))


def sanitize_attestation_text(text: str) -> str:
    """Redact any accidental machine-local host path fragments from text."""
    return _HOST_PATH_RE.sub("<redacted-path>", str(text or ""))


def _utc_iso(now: datetime | None = None) -> str:
    dt = now if now is not None else datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat()


def _sanitize_value(value: Any) -> Any:
    if isinstance(value, str):
        return sanitize_attestation_text(value)
    if isinstance(value, Mapping):
        return {str(k): _sanitize_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_value(v) for v in value]
    return value


def canonical_json_bytes(payload: Mapping[str, Any]) -> bytes:
    """Serialize *payload* into canonical deterministic UTF-8 JSON bytes."""
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")


def compute_sha384_digest(payload: Mapping[str, Any]) -> str:
    """Compute a lowercase hex CNSA 2.0 SHA-384 digest over canonical JSON."""
    return hashlib.sha384(canonical_json_bytes(payload)).hexdigest()


@dataclass(frozen=True)
class TenantIsolationAttestation:
    """Deterministic CNSA 2.0 SHA-384 attestation of tenant quota isolation."""

    schema_version: str
    digest_algorithm: str
    issued_at_utc: str
    tenant_id: str
    sibling_tenant_ids: tuple[str, ...]
    isolated: bool
    noisy_tenant_blocked: bool
    siblings_uninterrupted: bool
    zero_cross_tenant_bleed: bool
    anomalies: tuple[str, ...]
    tenant_snapshots: dict[str, dict[str, float]]
    digest_sha384: str

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable receipt dict including the SHA-384 digest."""
        return {
            "schema_version": self.schema_version,
            "digest_algorithm": self.digest_algorithm,
            "issued_at_utc": self.issued_at_utc,
            "tenant_id": self.tenant_id,
            "sibling_tenant_ids": list(self.sibling_tenant_ids),
            "isolated": self.isolated,
            "noisy_tenant_blocked": self.noisy_tenant_blocked,
            "siblings_uninterrupted": self.siblings_uninterrupted,
            "zero_cross_tenant_bleed": self.zero_cross_tenant_bleed,
            "anomalies": list(self.anomalies),
            "tenant_snapshots": {
                tid: dict(snap) for tid, snap in sorted(self.tenant_snapshots.items())
            },
            "digest_sha384": self.digest_sha384,
        }

    def to_canonical_json(self) -> str:
        """Return canonical JSON representation of the full receipt."""
        return canonical_json_bytes(self.to_dict()).decode("utf-8")


def build_isolation_receipt(
    *,
    tenant_id: str,
    sibling_tenant_ids: Iterable[str],
    noisy_tenant_blocked: bool,
    siblings_uninterrupted: bool,
    zero_cross_tenant_bleed: bool,
    anomalies: Iterable[str],
    tenant_snapshots: Mapping[str, Mapping[str, float]],
    now: datetime | None = None,
) -> dict[str, Any]:
    """Build a sanitized deterministic CNSA 2.0 SHA-384 attestation receipt."""
    clean_tenant = validate_tenant_id(tenant_id)
    clean_siblings = tuple(
        sorted({validate_tenant_id(tid) for tid in sibling_tenant_ids})
    )
    clean_anomalies = tuple(
        sanitize_attestation_text(a) for a in anomalies if str(a).strip()
    )
    clean_snapshots: dict[str, dict[str, float]] = {}
    for tid, snap in sorted(tenant_snapshots.items()):
        c_tid = validate_tenant_id(tid)
        clean_snapshots[c_tid] = {
            str(k): round(float(v), 6) for k, v in sorted(snap.items())
        }

    isolated = bool(
        noisy_tenant_blocked
        and siblings_uninterrupted
        and zero_cross_tenant_bleed
        and not clean_anomalies
    )
    body: dict[str, Any] = _sanitize_value(
        {
            "schema_version": ATTESTATION_SCHEMA_VERSION,
            "digest_algorithm": DIGEST_ALGORITHM,
            "issued_at_utc": _utc_iso(now),
            "tenant_id": clean_tenant,
            "sibling_tenant_ids": list(clean_siblings),
            "isolated": isolated,
            "noisy_tenant_blocked": bool(noisy_tenant_blocked),
            "siblings_uninterrupted": bool(siblings_uninterrupted),
            "zero_cross_tenant_bleed": bool(zero_cross_tenant_bleed),
            "anomalies": list(clean_anomalies),
            "tenant_snapshots": clean_snapshots,
        }
    )
    digest = compute_sha384_digest(body)
    receipt = dict(body)
    receipt["digest_sha384"] = digest
    return receipt


def verify_isolation_receipt(
    receipt: Mapping[str, Any],
    *,
    expected_tenant_id: str | None = None,
    require_isolated: bool = True,
) -> dict[str, Any]:
    """Verify a CNSA 2.0 SHA-384 attestation receipt fail-closed."""
    if not isinstance(receipt, Mapping):
        raise TenantQuotaAttestationError(
            "Attestation receipt must be a mapping",
            error_code="invalid_receipt_type",
        )

    schema_version = receipt.get("schema_version")
    if schema_version != ATTESTATION_SCHEMA_VERSION:
        raise TenantQuotaAttestationError(
            f"Unsupported attestation schema_version: {schema_version!r}",
            error_code="invalid_schema_version",
        )

    digest_alg = receipt.get("digest_algorithm")
    if digest_alg != DIGEST_ALGORITHM:
        raise TenantQuotaAttestationError(
            f"Unsupported digest_algorithm: {digest_alg!r}; expected {DIGEST_ALGORITHM}",
            error_code="invalid_digest_algorithm",
        )

    provided_digest = receipt.get("digest_sha384")
    if not isinstance(provided_digest, str) or not _SHA384_HEX_RE.match(
        provided_digest
    ):
        raise TenantQuotaAttestationError(
            "Missing or malformed SHA-384 digest",
            error_code="invalid_digest_format",
        )

    body = {k: v for k, v in receipt.items() if k != "digest_sha384"}
    expected_digest = compute_sha384_digest(body)
    if not hmac.compare_digest(provided_digest, expected_digest):
        raise TenantQuotaAttestationError(
            "SHA-384 digest mismatch: attestation receipt was tampered with",
            error_code="digest_mismatch",
            details={
                "expected_digest": expected_digest,
                "provided_digest": provided_digest,
            },
        )

    raw_tenant_id = body.get("tenant_id")
    try:
        clean_tenant = validate_tenant_id(str(raw_tenant_id or ""))
    except ValueError as exc:
        raise TenantQuotaAttestationError(
            "Invalid tenant_id in attestation receipt",
            error_code="invalid_tenant_id",
        ) from exc

    if expected_tenant_id is not None:
        clean_expected = validate_tenant_id(expected_tenant_id)
        if clean_tenant != clean_expected:
            raise TenantQuotaAttestationError(
                "Tenant scope mismatch in attestation receipt",
                error_code="tenant_scope_mismatch",
                details={
                    "expected_tenant_id": clean_expected,
                    "actual_tenant_id": clean_tenant,
                },
            )

    serialized = canonical_json_bytes(receipt).decode("utf-8")
    if _HOST_PATH_RE.search(serialized):
        raise TenantQuotaAttestationError(
            "Attestation receipt contains unsanitized machine-local host path",
            error_code="unsanitized_host_path",
        )

    anomalies = body.get("anomalies", [])
    if require_isolated and (
        not body.get("isolated")
        or not body.get("zero_cross_tenant_bleed")
        or bool(anomalies)
    ):
        raise TenantQuotaAttestationError(
            "Attestation receipt reports cross-tenant isolation failure",
            error_code="isolation_violation",
            details={"anomalies": list(anomalies) if isinstance(anomalies, list) else []},
        )

    return dict(receipt)


def verify_tenant_isolation(
    guardrails: TenantQuotaGuardrails,
    *,
    noisy_tenant_id: str,
    sibling_tenant_ids: Iterable[str],
    probe_noisy_usd: float,
    probe_sibling_usd: float,
    approved: bool = False,
    now: datetime | None = None,
) -> TenantIsolationAttestation:
    """Probe noisy-tenant denial and healthy-sibling continuity without bleed."""
    clean_noisy = validate_tenant_id(noisy_tenant_id)
    clean_siblings = tuple(
        sorted(
            {
                validate_tenant_id(tid)
                for tid in sibling_tenant_ids
                if validate_tenant_id(tid) != clean_noisy
            }
        )
    )
    noisy_amount = validate_usd_amount(probe_noisy_usd, "probe_noisy_usd")
    sibling_amount = validate_usd_amount(probe_sibling_usd, "probe_sibling_usd")

    anomalies: list[str] = []

    noisy_before = guardrails.get_spend(clean_noisy, now=now)
    sibling_before: dict[str, dict[str, float]] = {
        sid: guardrails.get_spend(sid, now=now) for sid in clean_siblings
    }

    noisy_blocked = False
    try:
        guardrails.record_spend(
            clean_noisy, noisy_amount, approved=approved, now=now
        )
    except TenantQuotaExceededError as exc:
        noisy_blocked = True
        if exc.tenant_id != clean_noisy:
            anomalies.append(
                f"noisy_decision_tenant_mismatch:{exc.tenant_id}!={clean_noisy}"
            )
    else:
        anomalies.append(f"noisy_tenant_not_blocked:{clean_noisy}")

    noisy_after = guardrails.get_spend(clean_noisy, now=now)
    sibling_after: dict[str, dict[str, float]] = {
        sid: guardrails.get_spend(sid, now=now) for sid in clean_siblings
    }

    zero_bleed = True
    if noisy_after != noisy_before:
        zero_bleed = False
        anomalies.append(f"noisy_spend_mutated_on_denial:{clean_noisy}")

    for sid in clean_siblings:
        if sibling_after[sid] != sibling_before[sid]:
            zero_bleed = False
            anomalies.append(f"cross_tenant_spend_bleed:{sid}")

    siblings_uninterrupted = True
    for sid in clean_siblings:
        decision = guardrails.check_spend(
            sid, sibling_amount, approved=True, now=now
        )
        if not decision.allowed:
            siblings_uninterrupted = False
            anomalies.append(
                f"sibling_tenant_interrupted:{sid}:{decision.error_code}"
            )
        if decision.tenant_id != sid:
            zero_bleed = False
            anomalies.append(
                f"sibling_decision_tenant_mismatch:{decision.tenant_id}!={sid}"
            )

    snapshots: dict[str, dict[str, float]] = {
        clean_noisy: {
            "daily_before_usd": noisy_before["daily_usd"],
            "daily_after_usd": noisy_after["daily_usd"],
            "monthly_before_usd": noisy_before["monthly_usd"],
            "monthly_after_usd": noisy_after["monthly_usd"],
        }
    }
    for sid in clean_siblings:
        snapshots[sid] = {
            "daily_before_usd": sibling_before[sid]["daily_usd"],
            "daily_after_usd": sibling_after[sid]["daily_usd"],
            "monthly_before_usd": sibling_before[sid]["monthly_usd"],
            "monthly_after_usd": sibling_after[sid]["monthly_usd"],
        }

    receipt = build_isolation_receipt(
        tenant_id=clean_noisy,
        sibling_tenant_ids=clean_siblings,
        noisy_tenant_blocked=noisy_blocked,
        siblings_uninterrupted=siblings_uninterrupted,
        zero_cross_tenant_bleed=zero_bleed,
        anomalies=anomalies,
        tenant_snapshots=snapshots,
        now=now,
    )
    return TenantIsolationAttestation(
        schema_version=receipt["schema_version"],
        digest_algorithm=receipt["digest_algorithm"],
        issued_at_utc=receipt["issued_at_utc"],
        tenant_id=receipt["tenant_id"],
        sibling_tenant_ids=tuple(receipt["sibling_tenant_ids"]),
        isolated=bool(receipt["isolated"]),
        noisy_tenant_blocked=bool(receipt["noisy_tenant_blocked"]),
        siblings_uninterrupted=bool(receipt["siblings_uninterrupted"]),
        zero_cross_tenant_bleed=bool(receipt["zero_cross_tenant_bleed"]),
        anomalies=tuple(receipt["anomalies"]),
        tenant_snapshots=receipt["tenant_snapshots"],
        digest_sha384=receipt["digest_sha384"],
    )


def assert_tenant_isolation(
    guardrails: TenantQuotaGuardrails,
    *,
    noisy_tenant_id: str,
    sibling_tenant_ids: Iterable[str],
    probe_noisy_usd: float,
    probe_sibling_usd: float,
    approved: bool = False,
    now: datetime | None = None,
) -> TenantIsolationAttestation:
    """Verify tenant isolation and raise fail-closed on any violation."""
    attestation = verify_tenant_isolation(
        guardrails,
        noisy_tenant_id=noisy_tenant_id,
        sibling_tenant_ids=sibling_tenant_ids,
        probe_noisy_usd=probe_noisy_usd,
        probe_sibling_usd=probe_sibling_usd,
        approved=approved,
        now=now,
    )
    verify_isolation_receipt(
        attestation.to_dict(),
        expected_tenant_id=noisy_tenant_id,
        require_isolated=True,
    )
    return attestation
