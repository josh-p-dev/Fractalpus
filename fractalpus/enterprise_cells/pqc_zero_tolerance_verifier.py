"""Live PQC-First Key-Rotation & Deprecated-Algorithm Zero-Tolerance Verifier (FV-3 / #9042).

Pure Python 3.10+ standard library implementation enforcing:
- Active PQC signing algorithms (``ML-DSA-87``, ``SLH-DSA`` including FIPS 205
  parameter variants such as ``SLH-DSA-SHA2-256s``) and strong digests
  (``SHA-384``, ``SHA-512``)
- Zero-tolerance fail-closed rejection of deprecated classical / weak primitives
  (``Ed25519``, ``P-256``, ``ECDSA-P256``, ``RSA-*``, ``SHA-1``, ``SHA1``, ``MD5``)
- Fail-closed verification of signing-key rotation freshness and expiration
  timestamps, plus malformed/empty release postures
- Canonical ``SHA-384`` receipt digest computed over sorted-key compact JSON
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from fractalpus.enterprise_cells.pqc_deprecation_auditor import (
    APPROVED_PQC_DIGEST_ALGORITHMS,
    APPROVED_PQC_SIGNING_ALGORITHMS,
    DEPRECATED_CLASSICAL_ALGORITHMS,
    audit_pqc_algorithm_deprecation,
)

PQC_ZERO_TOLERANCE_SCHEMA_VERSION = "fractalpus.pqc.zero_tolerance_verifier.v1"
DEFAULT_PQC_POLICY_VERSION = "fips-204-205-sha384"

_SIGNING_REPLACEMENT = "ML-DSA-87 or SLH-DSA (FIPS 204/205)"
_DIGEST_REPLACEMENT = "SHA-384 or SHA-512"
_EXTRA_DEPRECATED_RSA_PATTERN = re.compile(r"(?<![A-Za-z0-9])rsa[-_]?\d+(?![A-Za-z0-9])", re.IGNORECASE)

__all__ = [
    "DEFAULT_PQC_POLICY_VERSION",
    "PQC_ZERO_TOLERANCE_SCHEMA_VERSION",
    "PQCReleasePosture",
    "PQCSigningKeyRecord",
    "PQCZeroToleranceReceipt",
    "PQCZeroToleranceViolation",
    "verify_pqc_zero_tolerance",
]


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


def _match_deprecated(text: str) -> str | None:
    matched = _match_first(text, _DEPRECATED_PATTERNS)
    if matched is not None:
        return matched
    rsa_match = _EXTRA_DEPRECATED_RSA_PATTERN.search(text)
    if rsa_match is not None:
        return rsa_match.group(0).lower()
    return None


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if not isinstance(now, datetime):
        raise TypeError("now must be a datetime instance or None")
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _parse_utc_timestamp(value: Any, *, field_name: str) -> datetime:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{field_name} must be a valid ISO-8601 timestamp, datetime, or epoch number")
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if isinstance(value, (int, float)):
        numeric = float(value)
        if not math.isfinite(numeric):
            raise ValueError(f"{field_name} must be a finite epoch timestamp")
        try:
            return datetime.fromtimestamp(numeric, tz=timezone.utc)
        except (OverflowError, OSError, ValueError) as exc:
            raise ValueError(f"{field_name} is out of range for UTC timestamp") from exc
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise ValueError(f"{field_name} must not be empty")
        normalized = stripped[:-1] + "+00:00" if stripped.endswith(("Z", "z")) else stripped
        try:
            parsed = datetime.fromisoformat(normalized)
        except ValueError as exc:
            raise ValueError(f"{field_name} is not a valid ISO-8601 timestamp") from exc
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    raise ValueError(f"{field_name} must be a valid ISO-8601 timestamp, datetime, or epoch number")


def _compute_receipt_sha384(core_payload: Mapping[str, Any]) -> str:
    canonical = json.dumps(
        core_payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha384(canonical).hexdigest()


def _record_unique(target: list[str], seen: set[str], value: str) -> None:
    cleaned = value.strip()
    if cleaned and cleaned not in seen:
        seen.add(cleaned)
        target.append(cleaned)


def _extract_fallback_key_id(entry: Any, idx: int) -> str:
    if isinstance(entry, Mapping):
        for candidate in ("key_id", "component_id"):
            raw = entry.get(candidate)
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
    return f"signing_key[{idx}]"


@dataclass(frozen=True)
class PQCSigningKeyRecord:
    """Single release signing key entry evaluated for PQC posture and rotation freshness."""

    key_id: str
    algorithm: str
    digest_algorithm: str = "SHA-384"
    rotated_at: str | datetime | int | float = ""
    expires_at: str | datetime | int | float = ""
    max_rotation_age_seconds: int | float | None = None
    component_id: str | None = None

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> PQCSigningKeyRecord:
        if not isinstance(data, Mapping):
            raise TypeError("signing key record must be a mapping")
        key_id = data.get("key_id")
        if not isinstance(key_id, str) or not key_id.strip():
            raise ValueError("key_id must be a non-empty string")
        algorithm = data.get("algorithm")
        if not isinstance(algorithm, str) or not algorithm.strip():
            raise ValueError("algorithm must be a non-empty string")

        digest_raw = data.get("digest_algorithm", "SHA-384")
        if digest_raw is None or not isinstance(digest_raw, str):
            raise ValueError("digest_algorithm must be a non-empty string")
        digest_algorithm = digest_raw.strip()
        if not digest_algorithm:
            raise ValueError("digest_algorithm must be a non-empty string")

        max_age_raw = data.get("max_rotation_age_seconds")
        max_age: int | float | None
        if max_age_raw is None:
            max_age = None
        elif isinstance(max_age_raw, bool) or not isinstance(max_age_raw, (int, float)):
            raise ValueError("max_rotation_age_seconds must be a positive finite number or None")
        elif not math.isfinite(float(max_age_raw)) or float(max_age_raw) <= 0:
            raise ValueError("max_rotation_age_seconds must be a positive finite number")
        else:
            max_age = max_age_raw

        component_raw = data.get("component_id")
        component_id = (
            component_raw.strip()
            if isinstance(component_raw, str) and component_raw.strip()
            else None
        )
        return cls(
            key_id=key_id.strip(),
            algorithm=algorithm.strip(),
            digest_algorithm=digest_algorithm,
            rotated_at=data.get("rotated_at", ""),
            expires_at=data.get("expires_at", ""),
            max_rotation_age_seconds=max_age,
            component_id=component_id,
        )


@dataclass(frozen=True)
class PQCReleasePosture:
    """Release signing-key and crypto-usage posture for zero-tolerance verification."""

    release_id: str
    signing_keys: tuple[PQCSigningKeyRecord | Mapping[str, Any], ...]
    crypto_records: tuple[Any, ...] = ()
    policy_version: str = DEFAULT_PQC_POLICY_VERSION

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> PQCReleasePosture:
        if not isinstance(data, Mapping):
            raise TypeError("release posture must be a mapping")
        release_id = data.get("release_id")
        if not isinstance(release_id, str) or not release_id.strip():
            raise ValueError("release_id must be a non-empty string")
        signing_keys = data.get("signing_keys")
        if not isinstance(signing_keys, Sequence) or isinstance(signing_keys, (str, bytes)):
            raise TypeError("signing_keys must be a sequence")
        crypto_records = data.get("crypto_records", ())
        if not isinstance(crypto_records, Sequence) or isinstance(crypto_records, (str, bytes)):
            raise TypeError("crypto_records must be a sequence")
        policy_raw = data.get("policy_version", DEFAULT_PQC_POLICY_VERSION)
        if not isinstance(policy_raw, str) or not policy_raw.strip():
            raise ValueError("policy_version must be a non-empty string")
        return cls(
            release_id=release_id.strip(),
            signing_keys=tuple(signing_keys),
            crypto_records=tuple(crypto_records),
            policy_version=policy_raw.strip(),
        )


@dataclass(frozen=True)
class PQCZeroToleranceViolation:
    """Structured violation emitted by :func:`verify_pqc_zero_tolerance`."""

    target_id: str
    algorithm: str
    reason: str
    recommended_replacement: str
    severity: str = "error"
    field: str = "algorithm"
    target_type: str = "signing_key"

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_id": self.target_id,
            "algorithm": self.algorithm,
            "reason": self.reason,
            "recommended_replacement": self.recommended_replacement,
            "severity": self.severity,
            "field": self.field,
            "target_type": self.target_type,
        }


@dataclass(frozen=True)
class PQCZeroToleranceReceipt:
    """Immutable verification receipt with canonical SHA-384 integrity digest."""

    schema_version: str
    release_id: str
    policy_version: str
    zero_tolerance_passed: bool
    checked_at: str
    checked_key_count: int
    checked_record_count: int
    offending_key_ids: tuple[str, ...]
    offending_algorithms: tuple[str, ...]
    violations: tuple[dict[str, Any], ...]
    receipt_sha384: str
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "release_id": self.release_id,
            "policy_version": self.policy_version,
            "zero_tolerance_passed": self.zero_tolerance_passed,
            "checked_at": self.checked_at,
            "checked_key_count": self.checked_key_count,
            "checked_record_count": self.checked_record_count,
            "offending_key_ids": list(self.offending_key_ids),
            "offending_algorithms": list(self.offending_algorithms),
            "violations": [dict(v) for v in self.violations],
            "receipt_sha384": self.receipt_sha384,
            "summary": self.summary,
        }


def _build_receipt(
    *,
    release_id: str,
    policy_version: str,
    checked_at: str,
    checked_key_count: int,
    checked_record_count: int,
    offending_key_ids: list[str],
    offending_algorithms: list[str],
    violations: list[dict[str, Any]],
) -> PQCZeroToleranceReceipt:
    passed = len(violations) == 0
    if passed:
        summary = (
            f"PASS: release {release_id} passed PQC zero-tolerance check "
            f"({checked_key_count} key(s), {checked_record_count} record(s))"
        )
    else:
        summary = (
            f"FAIL: release {release_id} rejected with {len(violations)} violation(s) "
            f"({checked_key_count} key(s), {checked_record_count} record(s))"
        )

    core_payload = {
        "schema_version": PQC_ZERO_TOLERANCE_SCHEMA_VERSION,
        "release_id": release_id,
        "policy_version": policy_version,
        "zero_tolerance_passed": passed,
        "checked_at": checked_at,
        "checked_key_count": checked_key_count,
        "checked_record_count": checked_record_count,
        "offending_key_ids": offending_key_ids,
        "offending_algorithms": offending_algorithms,
        "violations": violations,
        "summary": summary,
    }
    return PQCZeroToleranceReceipt(
        schema_version=PQC_ZERO_TOLERANCE_SCHEMA_VERSION,
        release_id=release_id,
        policy_version=policy_version,
        zero_tolerance_passed=passed,
        checked_at=checked_at,
        checked_key_count=checked_key_count,
        checked_record_count=checked_record_count,
        offending_key_ids=tuple(offending_key_ids),
        offending_algorithms=tuple(offending_algorithms),
        violations=tuple(violations),
        receipt_sha384=_compute_receipt_sha384(core_payload),
        summary=summary,
    )


def verify_pqc_zero_tolerance(
    posture: PQCReleasePosture | Mapping[str, Any],
    *,
    now: datetime | None = None,
    max_key_age_seconds: float | None = None,
) -> PQCZeroToleranceReceipt:
    """Verify a release posture against PQC-first FIPS 204/205 + SHA-384 zero tolerance.

    Fails closed on:
    - malformed or empty release posture / signing key list
    - any deprecated classical or weak algorithm (``Ed25519``, ``P-256``,
      ``ECDSA-P256``, ``RSA-*``, ``SHA-1``, ``SHA1``, ``MD5``)
    - any unknown or unapproved signing/digest algorithm
    - unparseable, missing, expired, or overdue key rotation timestamps
    """
    current = _utc_now(now)
    checked_at = current.isoformat()

    offending_key_ids: list[str] = []
    seen_key_ids: set[str] = set()
    offending_algorithms: list[str] = []
    seen_algorithms: set[str] = set()
    violations: list[dict[str, Any]] = []

    def add_violation(
        violation: PQCZeroToleranceViolation,
        *,
        record_key_id: bool = True,
        record_algorithm: bool = False,
    ) -> None:
        violations.append(violation.to_dict())
        if record_key_id:
            _record_unique(offending_key_ids, seen_key_ids, violation.target_id)
        if record_algorithm and violation.algorithm:
            _record_unique(offending_algorithms, seen_algorithms, violation.algorithm)

    if max_key_age_seconds is not None and (
        isinstance(max_key_age_seconds, bool)
        or not isinstance(max_key_age_seconds, (int, float))
        or not math.isfinite(float(max_key_age_seconds))
        or float(max_key_age_seconds) <= 0
    ):
        add_violation(
            PQCZeroToleranceViolation(
                target_id="policy",
                algorithm="",
                reason="policy_max_key_age_invalid",
                recommended_replacement="Set max_key_age_seconds to a positive finite number or None",
                field="max_key_age_seconds",
                target_type="policy",
            ),
            record_key_id=False,
        )

    normalized: PQCReleasePosture | None = None
    if isinstance(posture, PQCReleasePosture):
        normalized = posture
    elif isinstance(posture, Mapping):
        try:
            normalized = PQCReleasePosture.from_mapping(posture)
        except (TypeError, ValueError) as exc:
            release_id = (
                posture.get("release_id").strip()
                if isinstance(posture.get("release_id"), str) and posture.get("release_id").strip()
                else "invalid-release"
            )
            add_violation(
                PQCZeroToleranceViolation(
                    target_id=release_id,
                    algorithm="",
                    reason=f"posture_invalid:{exc}",
                    recommended_replacement=f"Provide valid PQCReleasePosture with {_SIGNING_REPLACEMENT}",
                    field="posture",
                    target_type="posture",
                ),
                record_key_id=False,
            )
            return _build_receipt(
                release_id=release_id,
                policy_version=DEFAULT_PQC_POLICY_VERSION,
                checked_at=checked_at,
                checked_key_count=0,
                checked_record_count=0,
                offending_key_ids=offending_key_ids,
                offending_algorithms=offending_algorithms,
                violations=violations,
            )
    else:
        add_violation(
            PQCZeroToleranceViolation(
                target_id="invalid-release",
                algorithm="",
                reason="posture_invalid:expected_PQCReleasePosture_or_mapping",
                recommended_replacement=f"Provide valid PQCReleasePosture with {_SIGNING_REPLACEMENT}",
                field="posture",
                target_type="posture",
            ),
            record_key_id=False,
        )
        return _build_receipt(
            release_id="invalid-release",
            policy_version=DEFAULT_PQC_POLICY_VERSION,
            checked_at=checked_at,
            checked_key_count=0,
            checked_record_count=0,
            offending_key_ids=offending_key_ids,
            offending_algorithms=offending_algorithms,
            violations=violations,
        )

    if not isinstance(normalized.release_id, str) or not normalized.release_id.strip():
        add_violation(
            PQCZeroToleranceViolation(
                target_id="release_id",
                algorithm="",
                reason="release_id_invalid",
                recommended_replacement="Provide a non-empty release_id string",
                field="release_id",
                target_type="posture",
            ),
            record_key_id=False,
        )

    release_id = normalized.release_id.strip() if isinstance(normalized.release_id, str) else "invalid-release"
    policy_version = (
        normalized.policy_version.strip()
        if isinstance(normalized.policy_version, str) and normalized.policy_version.strip()
        else DEFAULT_PQC_POLICY_VERSION
    )

    if not isinstance(normalized.signing_keys, Sequence) or isinstance(
        normalized.signing_keys, (str, bytes)
    ):
        add_violation(
            PQCZeroToleranceViolation(
                target_id="signing_keys",
                algorithm="",
                reason="signing_keys_invalid",
                recommended_replacement=f"Provide a non-empty sequence of signing keys using {_SIGNING_REPLACEMENT}",
                field="signing_keys",
                target_type="posture",
            ),
            record_key_id=False,
        )
        signing_keys: tuple[Any, ...] = ()
    else:
        signing_keys = tuple(normalized.signing_keys)

    if not signing_keys:
        add_violation(
            PQCZeroToleranceViolation(
                target_id="signing_keys",
                algorithm="",
                reason="signing_keys_empty",
                recommended_replacement=f"Provide at least one active signing key using {_SIGNING_REPLACEMENT}",
                field="signing_keys",
                target_type="posture",
            ),
            record_key_id=False,
        )

    checked_key_count = len(signing_keys)
    for idx, entry in enumerate(signing_keys):
        if isinstance(entry, PQCSigningKeyRecord):
            key = entry
        elif isinstance(entry, Mapping):
            try:
                key = PQCSigningKeyRecord.from_mapping(entry)
            except (TypeError, ValueError) as exc:
                fallback_id = _extract_fallback_key_id(entry, idx)
                raw_alg = entry.get("algorithm")
                alg_text = raw_alg.strip() if isinstance(raw_alg, str) else ""
                add_violation(
                    PQCZeroToleranceViolation(
                        target_id=fallback_id,
                        algorithm=alg_text,
                        reason=f"key_record_invalid:{exc}",
                        recommended_replacement=_SIGNING_REPLACEMENT,
                        field="signing_key",
                    ),
                    record_key_id=True,
                    record_algorithm=bool(alg_text),
                )
                continue
        else:
            add_violation(
                PQCZeroToleranceViolation(
                    target_id=f"signing_key[{idx}]",
                    algorithm="",
                    reason="key_record_invalid:expected_mapping_or_PQCSigningKeyRecord",
                    recommended_replacement=_SIGNING_REPLACEMENT,
                    field="signing_key",
                ),
                record_key_id=True,
            )
            continue

        key_id = key.key_id.strip() if isinstance(key.key_id, str) else ""
        if not key_id:
            add_violation(
                PQCZeroToleranceViolation(
                    target_id=f"signing_key[{idx}]",
                    algorithm=key.algorithm if isinstance(key.algorithm, str) else "",
                    reason="key_id_invalid",
                    recommended_replacement="Provide a non-empty key_id string",
                    field="key_id",
                ),
                record_key_id=True,
            )
            key_id = f"signing_key[{idx}]"

        # Algorithm zero-tolerance check
        alg = key.algorithm.strip() if isinstance(key.algorithm, str) else ""
        if not alg:
            add_violation(
                PQCZeroToleranceViolation(
                    target_id=key_id,
                    algorithm="",
                    reason="algorithm_invalid",
                    recommended_replacement=_SIGNING_REPLACEMENT,
                    field="algorithm",
                ),
                record_key_id=True,
            )
        else:
            deprecated_alg = _match_deprecated(alg)
            if deprecated_alg is not None:
                add_violation(
                    PQCZeroToleranceViolation(
                        target_id=key_id,
                        algorithm=alg,
                        reason=f"algorithm_deprecated:{deprecated_alg}",
                        recommended_replacement=_SIGNING_REPLACEMENT,
                        field="algorithm",
                    ),
                    record_key_id=True,
                    record_algorithm=True,
                )
            elif _match_first(alg, _APPROVED_SIGNING_PATTERNS) is None:
                add_violation(
                    PQCZeroToleranceViolation(
                        target_id=key_id,
                        algorithm=alg,
                        reason="algorithm_unapproved",
                        recommended_replacement=_SIGNING_REPLACEMENT,
                        field="algorithm",
                    ),
                    record_key_id=True,
                    record_algorithm=True,
                )

        # Digest zero-tolerance check
        digest_alg = key.digest_algorithm.strip() if isinstance(key.digest_algorithm, str) else ""
        if not digest_alg:
            add_violation(
                PQCZeroToleranceViolation(
                    target_id=key_id,
                    algorithm="",
                    reason="digest_invalid",
                    recommended_replacement=_DIGEST_REPLACEMENT,
                    field="digest_algorithm",
                ),
                record_key_id=True,
            )
        else:
            deprecated_digest = _match_deprecated(digest_alg)
            if deprecated_digest is not None:
                add_violation(
                    PQCZeroToleranceViolation(
                        target_id=key_id,
                        algorithm=digest_alg,
                        reason=f"digest_deprecated:{deprecated_digest}",
                        recommended_replacement=_DIGEST_REPLACEMENT,
                        field="digest_algorithm",
                    ),
                    record_key_id=True,
                    record_algorithm=True,
                )
            elif _match_first(digest_alg, _APPROVED_DIGEST_PATTERNS) is None:
                add_violation(
                    PQCZeroToleranceViolation(
                        target_id=key_id,
                        algorithm=digest_alg,
                        reason="digest_unapproved",
                        recommended_replacement=_DIGEST_REPLACEMENT,
                        field="digest_algorithm",
                    ),
                    record_key_id=True,
                    record_algorithm=True,
                )

        # Rotation and expiration timestamp checks
        rotated_dt: datetime | None = None
        expires_dt: datetime | None = None

        try:
            rotated_dt = _parse_utc_timestamp(key.rotated_at, field_name="rotated_at")
        except ValueError as exc:
            add_violation(
                PQCZeroToleranceViolation(
                    target_id=key_id,
                    algorithm=alg,
                    reason=f"key_timestamp_invalid:{exc}",
                    recommended_replacement="Provide a valid UTC ISO-8601 or epoch rotated_at timestamp",
                    field="rotated_at",
                ),
                record_key_id=True,
            )

        try:
            expires_dt = _parse_utc_timestamp(key.expires_at, field_name="expires_at")
        except ValueError as exc:
            add_violation(
                PQCZeroToleranceViolation(
                    target_id=key_id,
                    algorithm=alg,
                    reason=f"key_timestamp_invalid:{exc}",
                    recommended_replacement="Provide a valid UTC ISO-8601 or epoch expires_at timestamp",
                    field="expires_at",
                ),
                record_key_id=True,
            )

        if expires_dt is not None and expires_dt <= current:
            add_violation(
                PQCZeroToleranceViolation(
                    target_id=key_id,
                    algorithm=alg,
                    reason="key_expired",
                    recommended_replacement=f"Rotate signing key using {_SIGNING_REPLACEMENT} + SHA-384",
                    field="expires_at",
                ),
                record_key_id=True,
            )

        if rotated_dt is not None:
            if rotated_dt > current:
                add_violation(
                    PQCZeroToleranceViolation(
                        target_id=key_id,
                        algorithm=alg,
                        reason="key_timestamp_invalid:rotated_at_in_future",
                        recommended_replacement="Ensure rotated_at is not later than verification time",
                        field="rotated_at",
                    ),
                    record_key_id=True,
                )
            elif expires_dt is not None and rotated_dt >= expires_dt:
                add_violation(
                    PQCZeroToleranceViolation(
                        target_id=key_id,
                        algorithm=alg,
                        reason="key_timestamp_invalid:rotated_at_not_before_expires_at",
                        recommended_replacement="Ensure rotated_at precedes expires_at",
                        field="rotated_at",
                    ),
                    record_key_id=True,
                )

            effective_max_age: float | None = None
            if key.max_rotation_age_seconds is not None:
                if (
                    isinstance(key.max_rotation_age_seconds, bool)
                    or not isinstance(key.max_rotation_age_seconds, (int, float))
                    or not math.isfinite(float(key.max_rotation_age_seconds))
                    or float(key.max_rotation_age_seconds) <= 0
                ):
                    add_violation(
                        PQCZeroToleranceViolation(
                            target_id=key_id,
                            algorithm=alg,
                            reason="key_max_rotation_age_invalid",
                            recommended_replacement="Set max_rotation_age_seconds to a positive finite number",
                            field="max_rotation_age_seconds",
                        ),
                        record_key_id=True,
                    )
                else:
                    effective_max_age = float(key.max_rotation_age_seconds)
            elif (
                max_key_age_seconds is not None
                and not isinstance(max_key_age_seconds, bool)
                and isinstance(max_key_age_seconds, (int, float))
                and math.isfinite(float(max_key_age_seconds))
                and float(max_key_age_seconds) > 0
            ):
                effective_max_age = float(max_key_age_seconds)

            if effective_max_age is not None and rotated_dt <= current:
                age_seconds = (current - rotated_dt).total_seconds()
                if age_seconds > effective_max_age:
                    add_violation(
                        PQCZeroToleranceViolation(
                            target_id=key_id,
                            algorithm=alg,
                            reason="key_rotation_overdue",
                            recommended_replacement=(
                                f"Rotate signing key (age {age_seconds:.1f}s > {effective_max_age:.1f}s)"
                            ),
                            field="rotated_at",
                        ),
                        record_key_id=True,
                    )

    # Delegate optional additional crypto_records to the existing deprecation auditor
    checked_record_count = 0
    if not isinstance(normalized.crypto_records, Sequence) or isinstance(
        normalized.crypto_records, (str, bytes)
    ):
        add_violation(
            PQCZeroToleranceViolation(
                target_id="crypto_records",
                algorithm="",
                reason="crypto_records_invalid",
                recommended_replacement=f"Provide a sequence of crypto records using {_SIGNING_REPLACEMENT}",
                field="crypto_records",
                target_type="posture",
            ),
            record_key_id=False,
        )
    elif normalized.crypto_records:
        checked_record_count = len(normalized.crypto_records)
        audit_report = audit_pqc_algorithm_deprecation(
            normalized.crypto_records,
            now=current,
            require_digest=True,
        )
        for v in audit_report.violations:
            add_violation(
                PQCZeroToleranceViolation(
                    target_id=v.component_id,
                    algorithm=v.algorithm,
                    reason=v.reason,
                    recommended_replacement=v.recommended_replacement,
                    severity=v.severity,
                    field=v.field,
                    target_type="crypto_record",
                ),
                record_key_id=True,
                record_algorithm=bool(v.algorithm),
            )

    return _build_receipt(
        release_id=release_id,
        policy_version=policy_version,
        checked_at=checked_at,
        checked_key_count=checked_key_count,
        checked_record_count=checked_record_count,
        offending_key_ids=offending_key_ids,
        offending_algorithms=offending_algorithms,
        violations=violations,
    )
