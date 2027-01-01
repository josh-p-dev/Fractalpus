"""CNSA 2.0 fail-closed signed policy-pack integrity & expiry verifier.

Pure Python 3.10+ stdlib ONLY (uses ``datetime.timezone.utc``, zero ``datetime.UTC``).

Standalone verifier cell for ``OrgPolicyPackV1`` bundles from
``fractalpus.security.policy_pack``:
- Validates CNSA 2.0 post-quantum signature algorithms
  (``slh-dsa-shake-256f``, ``slh-dsa-sha2-256f``, ``ml-dsa-87``)
  via ``fractalpus.security.pqc_crypto``.
- Rejects unsigned packs, deprecated/legacy algorithms (e.g. ``ed25519``),
  and untrusted key IDs.
- Computes and verifies canonical ``SHA-384`` payload digests and rejects
  weak digest suites (``md5``, ``sha1``, ``sha224``, ``sha256``).
- Enforces ``Reason+Expiry`` TTL bounds (missing/malformed/expired
  ``expires_utc``, max TTL cap when configured, required ``reason`` metadata
  when enforced).
"""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Final

from fractalpus.security.policy_pack import (
    OrgPolicyPackV1,
    PolicyPackError,
    canonical_policy_payload,
)
from fractalpus.security.pqc_crypto import (
    BUILTIN_PQC_ALGS,
    DEPRECATED_ALGS,
    ERR_DEPRECATED_ALG_BLOCKED,
    ML_DSA_87_ALG,
    verify_envelope,
)

CNSA2_ALLOWED_SIG_ALGS: Final[frozenset[str]] = frozenset({*BUILTIN_PQC_ALGS, ML_DSA_87_ALG})
CNSA2_DIGEST_ALG: Final[str] = "sha384"
WEAK_DIGEST_ALGS: Final[frozenset[str]] = frozenset({"md5", "sha1", "sha224", "sha256"})

# Structured fail-closed violation codes
ERR_UNSIGNED_POLICY_PACK: Final[str] = "UNSIGNED_POLICY_PACK"
ERR_DEPRECATED_SIG_ALG: Final[str] = "DEPRECATED_SIG_ALG"
ERR_UNSUPPORTED_SIG_ALG: Final[str] = "UNSUPPORTED_SIG_ALG"
ERR_SIG_ALG_MISMATCH: Final[str] = "SIG_ALG_MISMATCH"
ERR_UNTRUSTED_KEY_ID: Final[str] = "UNTRUSTED_KEY_ID"
ERR_SIGNATURE_INVALID: Final[str] = "SIGNATURE_INVALID"
ERR_WEAK_DIGEST_ALG: Final[str] = "WEAK_DIGEST_ALG"
ERR_DIGEST_MISMATCH: Final[str] = "DIGEST_MISMATCH"
ERR_EXPIRED_POLICY_PACK: Final[str] = "EXPIRED_POLICY_PACK"
ERR_INVALID_EXPIRY: Final[str] = "INVALID_EXPIRY"
ERR_TTL_EXCEEDED: Final[str] = "TTL_EXCEEDED"
ERR_MISSING_REASON: Final[str] = "MISSING_REASON"
ERR_MALFORMED_POLICY_PACK: Final[str] = "MALFORMED_POLICY_PACK"


@dataclass(frozen=True, slots=True)
class PolicyPackPqcVerificationReceipt:
    """Structured receipt emitted by CNSA 2.0 policy-pack verification."""

    ok: bool
    violations: tuple[str, ...]
    violation_codes: tuple[str, ...]
    alg: str
    digest_alg: str = CNSA2_DIGEST_ALG
    payload_sha384: str = ""
    key_id: str = ""
    expires_utc: str = ""
    verified_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "violations": list(self.violations),
            "violation_codes": list(self.violation_codes),
            "alg": self.alg,
            "digest_alg": self.digest_alg,
            "payload_sha384": self.payload_sha384,
            "key_id": self.key_id,
            "expires_utc": self.expires_utc,
            "verified_utc": self.verified_utc,
        }


def _normalize_digest_alg(raw: str) -> str:
    return raw.strip().lower().replace("-", "").replace("_", "")


def _normalize_sig_alg(raw: str) -> str:
    return raw.strip().lower()


def _parse_iso_utc(raw: str) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def compute_policy_payload_sha384(pack: OrgPolicyPackV1 | Mapping[str, Any]) -> str:
    """Compute canonical SHA-384 hex digest for an ``OrgPolicyPackV1`` payload."""
    payload_bytes = (
        pack.canonical_payload_bytes()
        if isinstance(pack, OrgPolicyPackV1)
        else canonical_policy_payload(pack)
    )
    return hashlib.sha384(payload_bytes).hexdigest()


def verify_policy_pack_pqc(
    pack: OrgPolicyPackV1 | Mapping[str, Any],
    *,
    trusted_public_keys: Mapping[str, bytes],
    declared_digest_alg: str | None = None,
    expected_payload_sha384: str | None = None,
    reason: str | None = None,
    require_reason: bool = False,
    max_ttl_seconds: float | None = None,
    now_utc: datetime | None = None,
    pqc_strict: bool = True,
) -> PolicyPackPqcVerificationReceipt:
    """Verify an ``OrgPolicyPackV1`` bundle against CNSA 2.0 integrity & expiry rules."""
    now = now_utc.astimezone(timezone.utc) if now_utc is not None else datetime.now(timezone.utc)
    verified_utc = now.isoformat()
    violations: list[str] = []
    codes: list[str] = []

    raw_mapping: Mapping[str, Any] | None = pack if isinstance(pack, Mapping) else None
    if raw_mapping is not None:
        try:
            parsed_pack = OrgPolicyPackV1.from_dict(raw_mapping)
        except PolicyPackError as exc:
            return PolicyPackPqcVerificationReceipt(
                ok=False,
                violations=(f"Malformed policy pack: {exc.detail}",),
                violation_codes=(ERR_MALFORMED_POLICY_PACK,),
                alg=str(raw_mapping.get("alg", "")).strip().lower(),
                digest_alg=CNSA2_DIGEST_ALG,
                payload_sha384="",
                key_id=str(raw_mapping.get("key_id", "")),
                expires_utc=str(raw_mapping.get("expires_utc", "")),
                verified_utc=verified_utc,
            )
    else:
        parsed_pack = pack

    pack_alg = _normalize_sig_alg(parsed_pack.alg)
    payload_bytes = parsed_pack.canonical_payload_bytes()
    payload_sha384 = hashlib.sha384(payload_bytes).hexdigest()

    # 1. Digest suite check (CNSA 2.0 requires SHA-384)
    effective_digest = declared_digest_alg
    if effective_digest is None and raw_mapping is not None:
        raw_digest = raw_mapping.get("digest_alg")
        if raw_digest is not None:
            effective_digest = str(raw_digest)
    if effective_digest is not None:
        norm_digest = _normalize_digest_alg(effective_digest)
        if norm_digest in WEAK_DIGEST_ALGS or norm_digest != CNSA2_DIGEST_ALG:
            codes.append(ERR_WEAK_DIGEST_ALG)
            violations.append(
                f"Digest algorithm {effective_digest!r} is rejected; "
                f"CNSA 2.0 requires {CNSA2_DIGEST_ALG!r}"
            )

    # 2. Expected SHA-384 digest match
    effective_expected_sha = expected_payload_sha384
    if effective_expected_sha is None and raw_mapping is not None:
        raw_sha = raw_mapping.get("payload_sha384")
        if raw_sha is not None:
            effective_expected_sha = str(raw_sha)
    if effective_expected_sha is not None:
        norm_expected = effective_expected_sha.strip().lower()
        if not hmac.compare_digest(payload_sha384, norm_expected):
            codes.append(ERR_DIGEST_MISMATCH)
            violations.append("Canonical SHA-384 payload digest mismatch")

    # 3. Signature algorithm policy check
    sig_alg_ok = True
    if pack_alg in DEPRECATED_ALGS:
        sig_alg_ok = False
        codes.append(ERR_DEPRECATED_SIG_ALG)
        violations.append(f"Deprecated signature algorithm {pack_alg!r} is blocked")
    elif pack_alg not in CNSA2_ALLOWED_SIG_ALGS:
        sig_alg_ok = False
        codes.append(ERR_UNSUPPORTED_SIG_ALG)
        violations.append(f"Unsupported non-CNSA 2.0 signature algorithm: {pack_alg!r}")

    # 4. Signature envelope presence & cryptographic verification
    env = parsed_pack.signature_envelope
    if env is None:
        codes.append(ERR_UNSIGNED_POLICY_PACK)
        violations.append("Policy pack is unsigned (missing signature_envelope)")
    else:
        env_alg = _normalize_sig_alg(env.alg)
        env_alg_ok = True
        if env_alg in DEPRECATED_ALGS:
            env_alg_ok = False
            if ERR_DEPRECATED_SIG_ALG not in codes:
                codes.append(ERR_DEPRECATED_SIG_ALG)
                violations.append(
                    f"Deprecated envelope signature algorithm {env_alg!r} is blocked"
                )
        elif env_alg not in CNSA2_ALLOWED_SIG_ALGS:
            env_alg_ok = False
            if ERR_UNSUPPORTED_SIG_ALG not in codes:
                codes.append(ERR_UNSUPPORTED_SIG_ALG)
                violations.append(
                    f"Unsupported non-CNSA 2.0 envelope signature algorithm: {env_alg!r}"
                )
        elif env_alg != pack_alg:
            env_alg_ok = False
            codes.append(ERR_SIG_ALG_MISMATCH)
            violations.append(
                f"Algorithm mismatch between pack ({pack_alg!r}) and envelope ({env_alg!r})"
            )

        pub_key = trusted_public_keys.get(parsed_pack.key_id)
        if pub_key is None:
            codes.append(ERR_UNTRUSTED_KEY_ID)
            violations.append(f"Untrusted or unknown policy key_id: {parsed_pack.key_id!r}")
        elif sig_alg_ok and env_alg_ok:
            result = verify_envelope(
                env,
                pub_key,
                payload=payload_bytes,
                pqc_strict=pqc_strict,
            )
            if not result.ok:
                if result.error_code == ERR_DEPRECATED_ALG_BLOCKED:
                    codes.append(ERR_DEPRECATED_SIG_ALG)
                else:
                    codes.append(ERR_SIGNATURE_INVALID)
                violations.append(result.detail or "Signature verification failed")

    # 5. Reason+Expiry validation
    exp_dt = _parse_iso_utc(parsed_pack.expires_utc)
    if exp_dt is None:
        codes.append(ERR_INVALID_EXPIRY)
        violations.append(f"Missing or malformed expires_utc: {parsed_pack.expires_utc!r}")
    elif now >= exp_dt:
        codes.append(ERR_EXPIRED_POLICY_PACK)
        violations.append(
            f"Policy pack expired at {exp_dt.isoformat()} (verified_utc={verified_utc})"
        )
    elif max_ttl_seconds is not None:
        ttl_remaining = (exp_dt - now).total_seconds()
        if ttl_remaining > max_ttl_seconds:
            codes.append(ERR_TTL_EXCEEDED)
            violations.append(
                f"Policy pack TTL ({ttl_remaining:.1f}s) exceeds max_ttl_seconds "
                f"({max_ttl_seconds:.1f}s)"
            )

    effective_reason = reason
    if effective_reason is None and raw_mapping is not None:
        raw_reason = raw_mapping.get("reason")
        if raw_reason is not None:
            effective_reason = str(raw_reason)
    if require_reason and not (effective_reason or "").strip():
        codes.append(ERR_MISSING_REASON)
        violations.append("Missing required Reason+Expiry metadata: reason")

    return PolicyPackPqcVerificationReceipt(
        ok=len(violations) == 0,
        violations=tuple(violations),
        violation_codes=tuple(codes),
        alg=pack_alg,
        digest_alg=CNSA2_DIGEST_ALG,
        payload_sha384=payload_sha384,
        key_id=parsed_pack.key_id,
        expires_utc=parsed_pack.expires_utc,
        verified_utc=verified_utc,
    )


__all__ = [
    "CNSA2_ALLOWED_SIG_ALGS",
    "CNSA2_DIGEST_ALG",
    "ERR_DEPRECATED_SIG_ALG",
    "ERR_DIGEST_MISMATCH",
    "ERR_EXPIRED_POLICY_PACK",
    "ERR_INVALID_EXPIRY",
    "ERR_MALFORMED_POLICY_PACK",
    "ERR_MISSING_REASON",
    "ERR_SIGNATURE_INVALID",
    "ERR_SIG_ALG_MISMATCH",
    "ERR_TTL_EXCEEDED",
    "ERR_UNSIGNED_POLICY_PACK",
    "ERR_UNSUPPORTED_SIG_ALG",
    "ERR_UNTRUSTED_KEY_ID",
    "ERR_WEAK_DIGEST_ALG",
    "WEAK_DIGEST_ALGS",
    "PolicyPackPqcVerificationReceipt",
    "compute_policy_payload_sha384",
    "verify_policy_pack_pqc",
]
