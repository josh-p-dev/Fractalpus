"""CNSA 2.0 SHA-384 Airgap Telemetry-Wall & Zero-Egress Proof Verifier.

Pure Python 3.10+ stdlib fail-closed verifier that proves an airgap telemetry
sink performs zero outbound egress, enforces Bucket-A redaction hygiene via
``egress_redactor``, and emits/verifies deterministic CNSA 2.0 ``SHA-384``
attestation receipts.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from fractalpus.security.airgap_telemetry_wall import (
    DEFAULT_TELEMETRY_MODE,
    OPT_IN_CONSENTED_MODE,
    TelemetryEgressDecision,
    enforce_airgap_telemetry_wall,
)
from fractalpus.security.egress_redactor import (
    EgressRedactionHit,
    redact_egress_mapping,
    verify_egress_clean,
)

ATTESTATION_SCHEMA_VERSION = "1.0"
ATTESTATION_ALGORITHM = "SHA-384"

_ALLOWED_LOCAL_SINK_TYPES = frozenset({"none", "local_file", "loopback", "memory"})
_REMOTE_URL_SCHEMES = frozenset({"http", "https", "ws", "wss", "ftp", "ftps", "grpc", "grpcs"})
_BYPASS_FLAG_KEYS = (
    "allow_external",
    "bypass_airgap",
    "disable_egress_wall",
    "ignore_telemetry_wall",
    "force_opt_in",
    "skip_redaction",
)


@dataclass(frozen=True)
class AirgapEgressAttestationReceipt:
    """Immutable CNSA 2.0 SHA-384 attestation receipt for zero-egress proofs."""

    schema_version: str
    algorithm: str
    allowed: bool
    mode: str
    sink_type: str
    sink_target: str
    sockets_opened: int
    reason: str
    attested_at_utc: str
    payload_sha384: str
    sink_sha384: str
    attestation_sha384: str
    redaction_hits: list[EgressRedactionHit] = field(default_factory=list)
    violations: list[str] = field(default_factory=list)
    telemetry_decision: TelemetryEgressDecision | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "algorithm": self.algorithm,
            "allowed": self.allowed,
            "mode": self.mode,
            "sink_type": self.sink_type,
            "sink_target": self.sink_target,
            "sockets_opened": self.sockets_opened,
            "reason": self.reason,
            "attested_at_utc": self.attested_at_utc,
            "payload_sha384": self.payload_sha384,
            "sink_sha384": self.sink_sha384,
            "attestation_sha384": self.attestation_sha384,
            "redaction_hits": [hit.to_dict() for hit in self.redaction_hits],
            "violations": list(self.violations),
            "telemetry_decision": (
                self.telemetry_decision.to_dict()
                if self.telemetry_decision is not None
                else None
            ),
        }


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_json(data: Any) -> bytes:
    return json.dumps(
        data,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        default=str,
    ).encode("utf-8")


def _sha384_hex(raw: bytes) -> str:
    return hashlib.sha384(raw).hexdigest()


def _is_loopback_host(host: str | None) -> bool:
    if not host:
        return False
    normalized = host.strip().lower().rstrip(".")
    if normalized == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def _inspect_endpoint(target: str) -> str | None:
    """Return a violation code if ``target`` points to a remote/sneaky endpoint."""
    stripped = target.strip()
    if not stripped:
        return None
    lowered = stripped.lower()
    if "://" in lowered:
        parsed = urlsplit(stripped)
        scheme = (parsed.scheme or "").lower()
        if parsed.username or parsed.password or "@" in parsed.netloc:
            return "sneaky_url_userinfo_rejected"
        if scheme == "file":
            return None
        if scheme in _REMOTE_URL_SCHEMES:
            host = parsed.hostname
            if not _is_loopback_host(host):
                return "external_url_endpoint_rejected"
            # Guard against redirect-like query parameters pointing externally.
            if any(
                token in (parsed.query or "").lower()
                for token in ("redirect=", "next=", "url=", "http://", "https://", "ws://", "wss://")
            ):
                return "sneaky_url_redirect_rejected"
            return None
        return "unsupported_url_scheme_rejected"

    # Raw host/IP detection when no scheme is present.
    if "@" in stripped and "/" not in stripped.split("@", 1)[0]:
        return "sneaky_url_userinfo_rejected"
    if lowered.startswith(("localhost.", "127.0.0.1.")):
        return "sneaky_subdomain_rejected"
    try:
        addr = ipaddress.ip_address(stripped)
    except ValueError:
        return None
    if not addr.is_loopback:
        return "external_ip_endpoint_rejected"
    return None


def _collect_egress_hits(value: Any, hits: list[EgressRedactionHit]) -> None:
    """Recursively verify Bucket-A cleanliness on keys and string values."""
    if value is None or isinstance(value, (bool, int, float)):
        return
    if isinstance(value, str):
        clean, found = verify_egress_clean(value)
        if not clean:
            hits.extend(found)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str):
                key_clean, key_hits = verify_egress_clean(key)
                if not key_clean:
                    hits.extend(key_hits)
            _collect_egress_hits(item, hits)
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            _collect_egress_hits(item, hits)
        return
    hits.append(
        EgressRedactionHit(
            category="invalid_input",
            rule_id="non_serializable_airgap_payload",
            count=1,
        )
    )


def _compute_attestation_body(
    *,
    schema_version: str,
    algorithm: str,
    allowed: bool,
    mode: str,
    sink_type: str,
    sink_target: str,
    sockets_opened: int,
    reason: str,
    attested_at_utc: str,
    payload_sha384: str,
    sink_sha384: str,
    violations: list[str],
    redaction_hits: list[EgressRedactionHit],
) -> dict[str, Any]:
    return {
        "schema_version": schema_version,
        "algorithm": algorithm,
        "allowed": allowed,
        "mode": mode,
        "sink_type": sink_type,
        "sink_target": sink_target,
        "sockets_opened": sockets_opened,
        "reason": reason,
        "attested_at_utc": attested_at_utc,
        "payload_sha384": payload_sha384,
        "sink_sha384": sink_sha384,
        "violations": list(violations),
        "redaction_hits": [hit.to_dict() for hit in redaction_hits],
    }


def _emit_receipt(
    *,
    allowed: bool,
    mode: str,
    sink_type: str,
    sink_target: str,
    sockets_opened: int,
    reason: str,
    attested_at_utc: str,
    payload_for_hash: Any,
    sink_metadata: dict[str, Any],
    redaction_hits: list[EgressRedactionHit],
    violations: list[str],
    telemetry_decision: TelemetryEgressDecision | None = None,
) -> AirgapEgressAttestationReceipt:
    payload_sha384 = _sha384_hex(_canonical_json(payload_for_hash))
    sink_sha384 = _sha384_hex(_canonical_json(sink_metadata))
    body = _compute_attestation_body(
        schema_version=ATTESTATION_SCHEMA_VERSION,
        algorithm=ATTESTATION_ALGORITHM,
        allowed=allowed,
        mode=mode,
        sink_type=sink_type,
        sink_target=sink_target,
        sockets_opened=sockets_opened,
        reason=reason,
        attested_at_utc=attested_at_utc,
        payload_sha384=payload_sha384,
        sink_sha384=sink_sha384,
        violations=violations,
        redaction_hits=redaction_hits,
    )
    attestation_sha384 = _sha384_hex(_canonical_json(body))
    return AirgapEgressAttestationReceipt(
        schema_version=ATTESTATION_SCHEMA_VERSION,
        algorithm=ATTESTATION_ALGORITHM,
        allowed=allowed,
        mode=mode,
        sink_type=sink_type,
        sink_target=sink_target,
        sockets_opened=sockets_opened,
        reason=reason,
        attested_at_utc=attested_at_utc,
        payload_sha384=payload_sha384,
        sink_sha384=sink_sha384,
        attestation_sha384=attestation_sha384,
        redaction_hits=redaction_hits,
        violations=violations,
        telemetry_decision=telemetry_decision,
    )


def verify_zero_egress_proof(
    payload: dict[str, Any] | None,
    *,
    mode: str | None = DEFAULT_TELEMETRY_MODE,
    sink_type: str = "none",
    sink_target: str = "",
    sockets_opened: int = 0,
    sink_metadata: dict[str, Any] | None = None,
    allow_external: bool = False,
    bypass_airgap: bool = False,
    attested_at_utc: str | None = None,
) -> AirgapEgressAttestationReceipt:
    """Verify zero-egress airgap invariants and emit a SHA-384 attestation receipt.

    Fails closed when:
    - Any bypass flag is set (``allow_external``, ``bypass_airgap``, or metadata equivalents).
    - ``mode`` is anything other than ``"local_only"`` (including unconsented opt-in smuggling).
    - ``sockets_opened`` is non-zero.
    - ``sink_type`` is not local-only or ``sink_target`` resolves to an external/sneaky endpoint.
    - ``payload`` or ``sink_metadata`` fails Bucket-A egress redaction checks.
    """
    normalized_mode = mode.strip() if isinstance(mode, str) else ""
    effective_mode = normalized_mode or DEFAULT_TELEMETRY_MODE
    normalized_sink_type = sink_type.strip().lower() if isinstance(sink_type, str) else ""
    normalized_target = sink_target.strip() if isinstance(sink_target, str) else ""
    timestamp = attested_at_utc if isinstance(attested_at_utc, str) and attested_at_utc else _utc_now_iso()
    metadata = dict(sink_metadata) if isinstance(sink_metadata, dict) else {}
    metadata_snapshot: dict[str, Any] = {
        "mode": effective_mode,
        "sink_type": normalized_sink_type,
        "sink_target": normalized_target,
        "sockets_opened": sockets_opened,
        **metadata,
    }

    violations: list[str] = []
    hits: list[EgressRedactionHit] = []

    if allow_external or bypass_airgap:
        violations.append("bypass_flag_rejected")
    for flag_key in _BYPASS_FLAG_KEYS:
        if bool(metadata.get(flag_key)):
            violations.append(f"metadata_bypass_flag_rejected:{flag_key}")

    if effective_mode == OPT_IN_CONSENTED_MODE:
        violations.append("opt_in_mode_not_airgap_local_only")
    elif effective_mode != DEFAULT_TELEMETRY_MODE:
        violations.append("invalid_telemetry_mode_smuggling")

    if not isinstance(sockets_opened, int) or isinstance(sockets_opened, bool) or sockets_opened != 0:
        violations.append("nonzero_sockets_opened_rejected")

    if normalized_sink_type not in _ALLOWED_LOCAL_SINK_TYPES:
        violations.append("non_local_sink_type_rejected")

    endpoint_violation = _inspect_endpoint(normalized_target)
    if endpoint_violation is not None:
        violations.append(endpoint_violation)

    # Also check any endpoint/url fields embedded in sink metadata.
    for key in ("endpoint", "url", "host", "target", "uri"):
        candidate = metadata.get(key)
        if isinstance(candidate, str) and candidate.strip():
            meta_ep_violation = _inspect_endpoint(candidate)
            if meta_ep_violation is not None:
                violations.append(meta_ep_violation)

    # Invoke the underlying telemetry wall with local_only enforcement.
    wall_decision = enforce_airgap_telemetry_wall(
        payload if isinstance(payload, dict) else None,
        mode=effective_mode,
        transport=None,
    )

    if payload is not None and not isinstance(payload, dict):
        violations.append("invalid_payload_type")
    elif isinstance(payload, dict):
        _collect_egress_hits(payload, hits)

    _collect_egress_hits(metadata_snapshot, hits)
    if hits:
        violations.append("bucket_a_redaction_blocked")

    # Never hash raw sensitive values on failure; redact before hashing.
    safe_payload = (
        redact_egress_mapping(payload, fail_closed=True)
        if isinstance(payload, dict)
        else {}
    )
    safe_metadata = redact_egress_mapping(metadata_snapshot, fail_closed=True)
    safe_target = (
        normalized_target
        if verify_egress_clean(normalized_target)[0]
        else "[REDACTED]"
    )

    allowed = len(violations) == 0
    reason = "airgap_zero_egress_verified" if allowed else violations[0]
    return _emit_receipt(
        allowed=allowed,
        mode=effective_mode,
        sink_type=normalized_sink_type,
        sink_target=safe_target,
        sockets_opened=sockets_opened if isinstance(sockets_opened, int) and not isinstance(sockets_opened, bool) else -1,
        reason=reason,
        attested_at_utc=timestamp,
        payload_for_hash=safe_payload,
        sink_metadata=safe_metadata,
        redaction_hits=hits,
        violations=violations,
        telemetry_decision=wall_decision,
    )


def verify_attestation_receipt(
    receipt: AirgapEgressAttestationReceipt | dict[str, Any],
    *,
    expected_payload: dict[str, Any] | None = None,
    expected_sink_metadata: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """Fail-closed verification of a SHA-384 attestation receipt and optional bindings."""
    if isinstance(receipt, AirgapEgressAttestationReceipt):
        data = receipt.to_dict()
    elif isinstance(receipt, dict):
        data = receipt
    else:
        return False, "invalid_receipt_type"

    if data.get("schema_version") != ATTESTATION_SCHEMA_VERSION:
        return False, "schema_version_mismatch"
    if data.get("algorithm") != ATTESTATION_ALGORITHM:
        return False, "algorithm_mismatch"

    recorded_digest = data.get("attestation_sha384")
    if not isinstance(recorded_digest, str) or len(recorded_digest) != 96:
        return False, "invalid_attestation_digest_format"

    redaction_hits: list[EgressRedactionHit] = []
    raw_hits = data.get("redaction_hits")
    if isinstance(raw_hits, list):
        for item in raw_hits:
            if isinstance(item, dict):
                redaction_hits.append(
                    EgressRedactionHit(
                        category=str(item.get("category", "")),
                        rule_id=str(item.get("rule_id", "")),
                        count=int(item.get("count", 0)),
                    )
                )

    violations = data.get("violations")
    if not isinstance(violations, list):
        return False, "invalid_violations_field"

    body = _compute_attestation_body(
        schema_version=str(data.get("schema_version", "")),
        algorithm=str(data.get("algorithm", "")),
        allowed=bool(data.get("allowed", False)),
        mode=str(data.get("mode", "")),
        sink_type=str(data.get("sink_type", "")),
        sink_target=str(data.get("sink_target", "")),
        sockets_opened=int(data.get("sockets_opened", -1)),
        reason=str(data.get("reason", "")),
        attested_at_utc=str(data.get("attested_at_utc", "")),
        payload_sha384=str(data.get("payload_sha384", "")),
        sink_sha384=str(data.get("sink_sha384", "")),
        violations=[str(v) for v in violations],
        redaction_hits=redaction_hits,
    )
    expected_digest = _sha384_hex(_canonical_json(body))
    if not hmac.compare_digest(recorded_digest, expected_digest):
        return False, "attestation_digest_tampered"

    if expected_payload is not None:
        safe_payload = redact_egress_mapping(expected_payload, fail_closed=True)
        expected_payload_digest = _sha384_hex(_canonical_json(safe_payload))
        if not hmac.compare_digest(str(data.get("payload_sha384", "")), expected_payload_digest):
            return False, "payload_digest_mismatch"

    if expected_sink_metadata is not None:
        safe_metadata = redact_egress_mapping(expected_sink_metadata, fail_closed=True)
        expected_sink_digest = _sha384_hex(_canonical_json(safe_metadata))
        if not hmac.compare_digest(str(data.get("sink_sha384", "")), expected_sink_digest):
            return False, "sink_metadata_digest_mismatch"

    return True, "attestation_verified"


__all__ = [
    "ATTESTATION_ALGORITHM",
    "ATTESTATION_SCHEMA_VERSION",
    "AirgapEgressAttestationReceipt",
    "verify_attestation_receipt",
    "verify_zero_egress_proof",
]
