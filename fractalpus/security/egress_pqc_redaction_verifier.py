"""Pure-stdlib Bucket-A egress redaction completeness & SHA-384 attestation verifier.

Verifies post-redaction Bucket-A completeness on outbound text and nested
mapping/sequence payloads using ``fractalpus.security.egress_redactor``, and
emits deterministic SHA-384 attestation receipts without echoing raw secrets
or machine-local paths.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from fractalpus.security.egress_redactor import (
    redact_egress_mapping,
    redact_egress_text,
    verify_egress_clean,
)


@dataclass(frozen=True)
class EgressRedactionAttestation:
    """Deterministic SHA-384 attestation receipt for egress redaction completeness."""

    passed: bool
    payload_kind: str
    sha384_digest: str
    redacted_sha384: str
    residual_hits: list[dict[str, Any]] = field(default_factory=list)
    fail_closed_triggered: bool = False
    reason: str = ""
    attested_at_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize the attestation receipt to a JSON-compatible dict."""
        return {
            "passed": self.passed,
            "payload_kind": self.payload_kind,
            "sha384_digest": self.sha384_digest,
            "redacted_sha384": self.redacted_sha384,
            "residual_hits": [dict(hit) for hit in self.residual_hits],
            "fail_closed_triggered": self.fail_closed_triggered,
            "reason": self.reason,
            "attested_at_utc": self.attested_at_utc,
        }


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_json_bytes(obj: Any) -> bytes:
    """Encode an object as deterministic canonical JSON UTF-8 bytes."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def _sha384_hex(obj: Any) -> str:
    return hashlib.sha384(_canonical_json_bytes(obj)).hexdigest()


def _classify_payload(payload: Any) -> str:
    if payload is None:
        return "none"
    if isinstance(payload, str):
        return "text"
    if isinstance(payload, dict):
        return "mapping"
    if isinstance(payload, (list, tuple)):
        return "sequence"
    if isinstance(payload, (bool, int, float)):
        return "primitive"
    return "unsupported"


def _is_supported_and_json_serializable(value: Any) -> tuple[bool, str | None]:
    """Validate that a payload contains only supported JSON-serializable values.

    Rejects arbitrary objects, bytes, sets, non-string/primitive dict keys, and
    non-finite structures without echoing raw content.
    """
    if value is None or isinstance(value, (bool, int, float, str)):
        return True, None
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                return False, "non_string_mapping_key"
            ok, err = _is_supported_and_json_serializable(item)
            if not ok:
                return False, err
        return True, None
    if isinstance(value, (list, tuple)):
        for item in value:
            ok, err = _is_supported_and_json_serializable(item)
            if not ok:
                return False, err
        return True, None
    return False, f"unsupported_type:{type(value).__name__}"


def _scan_residual_hits(value: Any, path: str = "$") -> list[dict[str, Any]]:
    """Recursively verify zero residual Bucket-A leaks across keys and values."""
    hits: list[dict[str, Any]] = []
    if isinstance(value, str):
        clean, found = verify_egress_clean(value)
        if not clean:
            for item in found:
                hits.append(
                    {
                        "path": path,
                        "category": item.category,
                        "rule_id": item.rule_id,
                        "count": item.count,
                    }
                )
        return hits
    if isinstance(value, dict):
        for key, item in value.items():
            key_path = f"{path}.<key>"
            if isinstance(key, str):
                clean, found = verify_egress_clean(key)
                if not clean:
                    for hit in found:
                        hits.append(
                            {
                                "path": key_path,
                                "category": hit.category,
                                "rule_id": hit.rule_id,
                                "count": hit.count,
                            }
                        )
            hits.extend(_scan_residual_hits(item, f"{path}.{key}" if isinstance(key, str) else key_path))
        return hits
    if isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            hits.extend(_scan_residual_hits(item, f"{path}[{idx}]"))
        return hits
    return hits


def _build_fail_closed_attestation(
    *,
    payload_kind: str,
    reason: str,
    rule_id: str,
    attested_at: str,
    category: str = "invalid_input",
) -> EgressRedactionAttestation:
    """Construct a fail-closed attestation with zero raw payload echo."""
    residual_hits = [
        {
            "path": "$",
            "category": category,
            "rule_id": rule_id,
            "count": 1,
        }
    ]
    redacted_sha384 = _sha384_hex({"status": "fail_closed", "payload_kind": payload_kind})
    envelope = {
        "passed": False,
        "payload_kind": payload_kind,
        "redacted_sha384": redacted_sha384,
        "residual_hits": residual_hits,
        "fail_closed_triggered": True,
        "reason": reason,
        "attested_at_utc": attested_at,
    }
    return EgressRedactionAttestation(
        passed=False,
        payload_kind=payload_kind,
        sha384_digest=_sha384_hex(envelope),
        redacted_sha384=redacted_sha384,
        residual_hits=residual_hits,
        fail_closed_triggered=True,
        reason=reason,
        attested_at_utc=attested_at,
    )


def verify_egress_redaction_completeness(
    payload: Any,
    *,
    already_redacted: bool = False,
    custom_scrubber: Callable[[Any], Any] | None = None,
    attested_at_utc: str | None = None,
) -> EgressRedactionAttestation:
    """Verify post-redaction Bucket-A completeness and emit a SHA-384 attestation.

    Args:
        payload: Outbound text, nested mapping/sequence, or safe primitive.
        already_redacted: When ``True``, verify ``payload`` directly without
            re-scrubbing and fail closed if any residual leak remains.
        custom_scrubber: Optional callable invoked when ``already_redacted=False``
            instead of the default ``egress_redactor`` functions.
        attested_at_utc: Optional ISO-8601 UTC timestamp for deterministic testing.

    Returns:
        An ``EgressRedactionAttestation`` whose SHA-384 digests bind the
        redacted payload and verification metadata without echoing raw secrets
        or machine-local paths.
    """
    attested_at = attested_at_utc if attested_at_utc is not None else _now_utc_iso()
    payload_kind = _classify_payload(payload)

    valid_input, input_err = _is_supported_and_json_serializable(payload)
    if not valid_input:
        return _build_fail_closed_attestation(
            payload_kind=payload_kind,
            reason=f"Unsupported or non-JSON-serializable payload ({input_err})",
            rule_id="invalid_payload_type",
            attested_at=attested_at,
        )

    if already_redacted:
        candidate = payload
    elif custom_scrubber is not None:
        try:
            candidate = custom_scrubber(payload)
        except Exception:  # noqa: BLE001 - fail-closed security boundary
            return _build_fail_closed_attestation(
                payload_kind=payload_kind,
                reason="Custom scrubber raised an exception; failing closed",
                rule_id="custom_scrubber_exception",
                attested_at=attested_at,
                category="internal_error",
            )
    elif isinstance(payload, str):
        candidate = redact_egress_text(payload, fail_closed=True).redacted_text
    else:
        candidate = redact_egress_mapping(payload, fail_closed=True)

    valid_candidate, candidate_err = _is_supported_and_json_serializable(candidate)
    if not valid_candidate:
        return _build_fail_closed_attestation(
            payload_kind=payload_kind,
            reason=f"Redacted payload is not JSON-serializable ({candidate_err})",
            rule_id="invalid_redacted_payload_type",
            attested_at=attested_at,
        )

    try:
        # Ensure canonical JSON encoding succeeds (e.g. rejects circular refs).
        redacted_bytes = _canonical_json_bytes(candidate)
    except (TypeError, ValueError):
        return _build_fail_closed_attestation(
            payload_kind=payload_kind,
            reason="Redacted payload failed canonical JSON serialization",
            rule_id="json_serialization_error",
            attested_at=attested_at,
        )

    redacted_sha384 = hashlib.sha384(redacted_bytes).hexdigest()
    residual_hits = _scan_residual_hits(candidate)
    passed = len(residual_hits) == 0
    fail_closed_triggered = not passed
    reason = (
        "Bucket-A egress redaction completeness verified with zero residual leaks"
        if passed
        else f"Residual Bucket-A egress leaks detected ({len(residual_hits)} hit(s)); failing closed"
    )

    # Never echo raw mapping key names in residual hit paths when they leaked.
    sanitized_hits = [
        {
            "path": "<redacted_path>" if hit["category"] == "local_path" else hit["path"],
            "category": hit["category"],
            "rule_id": hit["rule_id"],
            "count": hit["count"],
        }
        for hit in residual_hits
    ]

    envelope = {
        "passed": passed,
        "payload_kind": payload_kind,
        "redacted_sha384": redacted_sha384,
        "residual_hits": sanitized_hits,
        "fail_closed_triggered": fail_closed_triggered,
        "reason": reason,
        "attested_at_utc": attested_at,
    }
    return EgressRedactionAttestation(
        passed=passed,
        payload_kind=payload_kind,
        sha384_digest=_sha384_hex(envelope),
        redacted_sha384=redacted_sha384,
        residual_hits=sanitized_hits,
        fail_closed_triggered=fail_closed_triggered,
        reason=reason,
        attested_at_utc=attested_at,
    )


__all__ = [
    "EgressRedactionAttestation",
    "verify_egress_redaction_completeness",
]
