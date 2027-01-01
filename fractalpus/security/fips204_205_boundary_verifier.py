"""NIST FIPS 204 (ML-DSA-87) & FIPS 205 (SLH-DSA) boundary edge-case verifier.

Pure Python 3.10+ stdlib ONLY.

Verifies valid boundary cases (zero-length message, 0-byte and 255-byte context
strings, pure-mode domain-separation prefix) and fail-closed rejections
(oversized context > 255 bytes, truncated/oversized/empty/invalid-base64
signatures, wrong domain-separation prefix, single-bit flips in public key,
signature, and payload, and malformed/deprecated envelopes).

Every verification result and audit report emits a deterministic ``SHA-384``
attestation digest over canonical sorted JSON fields and a UTC timestamp.
"""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Final

from fractalpus.security.pqc_crypto import (
    DEFAULT_PQC_ALG,
    DEPRECATED_ALGS,
    ENVELOPE_VERSION,
    ERR_BACKEND_UNAVAILABLE,
    ERR_DEPRECATED_ALG_BLOCKED,
    ERR_MALFORMED_ENVELOPE,
    ERR_SIGNATURE_INVALID,
    ERR_UNSUPPORTED_ALG,
    KeyPair,
    SignatureEnvelopeV2,
    generate_keypair,
    sign_envelope,
    verify_envelope,
)

# NIST FIPS 204 / FIPS 205 pure-mode domain separation constants
FIPS_PURE_MODE_PREFIX: Final[bytes] = b"\x00"
MAX_CONTEXT_LENGTH: Final[int] = 255

# Boundary-specific error codes (supplementing pqc_crypto codes)
ERR_CONTEXT_TOO_LONG: Final[str] = "CONTEXT_TOO_LONG"
ERR_DOMAIN_PREFIX_MISMATCH: Final[str] = "DOMAIN_PREFIX_MISMATCH"
ERR_SIGNATURE_TRUNCATED: Final[str] = "SIGNATURE_TRUNCATED"
ERR_SIGNATURE_OVERSIZED: Final[str] = "SIGNATURE_OVERSIZED"
ERR_SIGNATURE_EMPTY: Final[str] = "SIGNATURE_EMPTY"
ERR_INVALID_BASE64: Final[str] = "INVALID_BASE64"

__all__ = [
    "ERR_BACKEND_UNAVAILABLE",
    "ERR_CONTEXT_TOO_LONG",
    "ERR_DEPRECATED_ALG_BLOCKED",
    "ERR_DOMAIN_PREFIX_MISMATCH",
    "ERR_INVALID_BASE64",
    "ERR_MALFORMED_ENVELOPE",
    "ERR_SIGNATURE_EMPTY",
    "ERR_SIGNATURE_INVALID",
    "ERR_SIGNATURE_OVERSIZED",
    "ERR_SIGNATURE_TRUNCATED",
    "ERR_UNSUPPORTED_ALG",
    "FIPS_PURE_MODE_PREFIX",
    "MAX_CONTEXT_LENGTH",
    "BoundaryAuditReport",
    "BoundaryCheckResult",
    "compute_sha384_receipt",
    "encode_pure_domain_message",
    "flip_single_bit",
    "run_boundary_audit",
    "sign_with_context",
    "verify_boundary_envelope",
]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_alg(alg: str) -> str:
    return alg.strip().lower()


def _to_bytes(data: bytes | str) -> bytes:
    if isinstance(data, bytes):
        return data
    return data.encode("utf-8")


def compute_sha384_receipt(fields: dict[str, Any]) -> str:
    """Compute a deterministic SHA-384 hex digest over canonical sorted JSON."""
    canonical = json.dumps(fields, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha384(canonical).hexdigest()


def encode_pure_domain_message(message: bytes | str, context: bytes = b"") -> bytes:
    """Encode ``message`` with FIPS 204/205 pure-mode prefix ``0x00 || len(ctx) || ctx || M``.

    Fails closed with ``ValueError(CONTEXT_TOO_LONG)`` if ``len(context) > 255``.
    Never silently truncates.
    """
    if not isinstance(context, bytes):
        msg = "context must be bytes"
        raise TypeError(msg)
    if len(context) > MAX_CONTEXT_LENGTH:
        msg = (
            f"{ERR_CONTEXT_TOO_LONG}: context length {len(context)} "
            f"exceeds maximum {MAX_CONTEXT_LENGTH} bytes"
        )
        raise ValueError(msg)
    msg_bytes = _to_bytes(message)
    return FIPS_PURE_MODE_PREFIX + bytes([len(context)]) + context + msg_bytes


def flip_single_bit(data: bytes, byte_index: int = 0, bit_index: int = 0) -> bytes:
    """Return a copy of ``data`` with a single bit flipped."""
    if not data:
        msg = "Cannot flip a bit in empty bytes"
        raise ValueError(msg)
    idx = byte_index % len(data)
    mask = 1 << (bit_index % 8)
    buf = bytearray(data)
    buf[idx] ^= mask
    return bytes(buf)


@dataclass(frozen=True, slots=True)
class BoundaryCheckResult:
    """Deterministic result of a single boundary verification check."""

    check_id: str
    alg: str
    ok: bool
    expected_ok: bool
    passed: bool
    error_code: str | None
    detail: str | None
    checked_utc: str
    digest_sha384: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class BoundaryAuditReport:
    """Aggregated FIPS 204/205 boundary verification audit report."""

    alg: str
    total_checks: int
    passed_checks: int
    failed_checks: int
    all_passed: bool
    results: tuple[BoundaryCheckResult, ...]
    generated_utc: str
    digest_sha384: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "alg": self.alg,
            "total_checks": self.total_checks,
            "passed_checks": self.passed_checks,
            "failed_checks": self.failed_checks,
            "all_passed": self.all_passed,
            "results": [r.to_dict() for r in self.results],
            "generated_utc": self.generated_utc,
            "digest_sha384": self.digest_sha384,
        }


def _make_check_result(
    *,
    check_id: str,
    alg: str,
    ok: bool,
    expected_ok: bool = True,
    error_code: str | None = None,
    detail: str | None = None,
    checked_utc: str | None = None,
) -> BoundaryCheckResult:
    ts = checked_utc or _utc_now_iso()
    passed = ok == expected_ok
    receipt_fields = {
        "alg": alg,
        "check_id": check_id,
        "checked_utc": ts,
        "detail": detail,
        "error_code": error_code,
        "expected_ok": expected_ok,
        "ok": ok,
        "passed": passed,
    }
    return BoundaryCheckResult(
        check_id=check_id,
        alg=alg,
        ok=ok,
        expected_ok=expected_ok,
        passed=passed,
        error_code=error_code,
        detail=detail,
        checked_utc=ts,
        digest_sha384=compute_sha384_receipt(receipt_fields),
    )


def sign_with_context(
    payload: bytes | str,
    keypair: KeyPair,
    *,
    context: bytes = b"",
    alg: str | None = None,
    pqc_strict: bool = True,
    created_utc: str | None = None,
    deterministic: bool = False,
) -> SignatureEnvelopeV2:
    """Sign ``payload`` encoded with FIPS 204/205 pure-mode domain separation."""
    domain_msg = encode_pure_domain_message(payload, context=context)
    return sign_envelope(
        domain_msg,
        keypair,
        alg=alg,
        pqc_strict=pqc_strict,
        created_utc=created_utc,
        deterministic=deterministic,
    )


def verify_boundary_envelope(
    envelope: SignatureEnvelopeV2 | dict[str, Any] | str,
    public_key: bytes,
    *,
    payload: bytes | str | None = None,
    context: bytes = b"",
    domain_prefix: bytes = FIPS_PURE_MODE_PREFIX,
    expected_sig_len: int | None = None,
    pqc_strict: bool = True,
    check_id: str = "boundary_verify",
    expected_ok: bool = True,
    checked_utc: str | None = None,
) -> BoundaryCheckResult:
    """Verify a PQC signature envelope with strict FIPS 204/205 boundary checks.

    Fail-closed: never silently truncates contexts or falls back on errors.
    """
    ts = checked_utc or _utc_now_iso()

    # 1. Context length boundary (FIPS 204 / 205 mandate <= 255 bytes)
    if not isinstance(context, bytes) or len(context) > MAX_CONTEXT_LENGTH:
        ctx_len = len(context) if isinstance(context, bytes) else -1
        return _make_check_result(
            check_id=check_id,
            alg="unknown",
            ok=False,
            expected_ok=expected_ok,
            error_code=ERR_CONTEXT_TOO_LONG,
            detail=f"Context length {ctx_len} exceeds maximum {MAX_CONTEXT_LENGTH} bytes",
            checked_utc=ts,
        )

    # 2. Pure-mode domain-separation prefix check
    if domain_prefix != FIPS_PURE_MODE_PREFIX:
        return _make_check_result(
            check_id=check_id,
            alg="unknown",
            ok=False,
            expected_ok=expected_ok,
            error_code=ERR_DOMAIN_PREFIX_MISMATCH,
            detail=(
                f"Expected pure-mode prefix {FIPS_PURE_MODE_PREFIX.hex()!r}, "
                f"got {domain_prefix.hex()!r}"
            ),
            checked_utc=ts,
        )

    # 3. Parse envelope strictly
    env: SignatureEnvelopeV2
    if isinstance(envelope, str):
        try:
            env = SignatureEnvelopeV2.from_json(envelope)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            return _make_check_result(
                check_id=check_id,
                alg="unknown",
                ok=False,
                expected_ok=expected_ok,
                error_code=ERR_MALFORMED_ENVELOPE,
                detail=str(exc),
                checked_utc=ts,
            )
    elif isinstance(envelope, dict):
        try:
            env = SignatureEnvelopeV2.from_dict(envelope)
        except (TypeError, ValueError) as exc:
            return _make_check_result(
                check_id=check_id,
                alg=str(envelope.get("alg", "unknown")),
                ok=False,
                expected_ok=expected_ok,
                error_code=ERR_MALFORMED_ENVELOPE,
                detail=str(exc),
                checked_utc=ts,
            )
    elif isinstance(envelope, SignatureEnvelopeV2):
        env = envelope
    else:
        return _make_check_result(
            check_id=check_id,
            alg="unknown",
            ok=False,
            expected_ok=expected_ok,
            error_code=ERR_MALFORMED_ENVELOPE,
            detail="Invalid envelope type",
            checked_utc=ts,
        )

    alg = _normalize_alg(env.alg)

    # 4. Deprecated algorithm policy check
    if alg in DEPRECATED_ALGS and pqc_strict:
        return _make_check_result(
            check_id=check_id,
            alg=alg,
            ok=False,
            expected_ok=expected_ok,
            error_code=ERR_DEPRECATED_ALG_BLOCKED,
            detail=f"Legacy algorithm {alg!r} is blocked under pqc_strict=True",
            checked_utc=ts,
        )

    # 5. Signature base64 & length boundary checks
    if not env.signature_b64:
        return _make_check_result(
            check_id=check_id,
            alg=alg,
            ok=False,
            expected_ok=expected_ok,
            error_code=ERR_SIGNATURE_EMPTY,
            detail="Signature field is empty",
            checked_utc=ts,
        )
    try:
        raw_sig = base64.b64decode(env.signature_b64.encode("ascii"), validate=True)
    except ValueError:
        return _make_check_result(
            check_id=check_id,
            alg=alg,
            ok=False,
            expected_ok=expected_ok,
            error_code=ERR_INVALID_BASE64,
            detail="Invalid base64 signature encoding",
            checked_utc=ts,
        )
    if not raw_sig:
        return _make_check_result(
            check_id=check_id,
            alg=alg,
            ok=False,
            expected_ok=expected_ok,
            error_code=ERR_SIGNATURE_EMPTY,
            detail="Decoded signature is empty",
            checked_utc=ts,
        )
    if expected_sig_len is not None:
        if len(raw_sig) < expected_sig_len:
            return _make_check_result(
                check_id=check_id,
                alg=alg,
                ok=False,
                expected_ok=expected_ok,
                error_code=ERR_SIGNATURE_TRUNCATED,
                detail=f"Signature length {len(raw_sig)} < expected {expected_sig_len}",
                checked_utc=ts,
            )
        if len(raw_sig) > expected_sig_len:
            return _make_check_result(
                check_id=check_id,
                alg=alg,
                ok=False,
                expected_ok=expected_ok,
                error_code=ERR_SIGNATURE_OVERSIZED,
                detail=f"Signature length {len(raw_sig)} > expected {expected_sig_len}",
                checked_utc=ts,
            )

    # 6. Build domain-separated message if payload is provided
    verify_payload: bytes | None = None
    if payload is not None:
        verify_payload = encode_pure_domain_message(payload, context=context)

    vr = verify_envelope(env, public_key, payload=verify_payload, pqc_strict=pqc_strict)
    return _make_check_result(
        check_id=check_id,
        alg=vr.alg,
        ok=vr.ok,
        expected_ok=expected_ok,
        error_code=vr.error_code,
        detail=vr.detail,
        checked_utc=ts,
    )


def run_boundary_audit(
    alg: str = DEFAULT_PQC_ALG,
    *,
    sk_seed: bytes | None = None,
    sk_prf: bytes | None = None,
    pk_seed: bytes | None = None,
    generated_utc: str | None = None,
) -> BoundaryAuditReport:
    """Run the full deterministic FIPS 204/205 boundary suite for ``alg``."""
    ts = generated_utc or _utc_now_iso()
    norm_alg = _normalize_alg(alg)
    kp = generate_keypair(norm_alg, sk_seed=sk_seed, sk_prf=sk_prf, pk_seed=pk_seed)

    results: list[BoundaryCheckResult] = []

    # Valid: zero-length message with 0-byte context
    env_empty = sign_with_context(b"", kp, context=b"", created_utc=ts, deterministic=True)
    raw_sig = base64.b64decode(env_empty.signature_b64.encode("ascii"))
    sig_len = len(raw_sig)
    results.append(
        verify_boundary_envelope(
            env_empty,
            kp.public_key,
            payload=b"",
            context=b"",
            expected_sig_len=sig_len,
            check_id="valid_zero_length_message",
            expected_ok=True,
            checked_utc=ts,
        )
    )

    # Valid: exact 255-byte context boundary
    ctx_255 = bytes(range(255))
    env_ctx255 = sign_with_context(
        b"boundary-payload", kp, context=ctx_255, created_utc=ts, deterministic=True
    )
    results.append(
        verify_boundary_envelope(
            env_ctx255,
            kp.public_key,
            payload=b"boundary-payload",
            context=ctx_255,
            expected_sig_len=sig_len,
            check_id="valid_context_255_bytes",
            expected_ok=True,
            checked_utc=ts,
        )
    )

    # Reject: oversized context (256 bytes)
    results.append(
        verify_boundary_envelope(
            env_ctx255,
            kp.public_key,
            payload=b"boundary-payload",
            context=b"x" * 256,
            check_id="reject_context_256_bytes",
            expected_ok=False,
            checked_utc=ts,
        )
    )

    # Reject: wrong domain-separation prefix
    results.append(
        verify_boundary_envelope(
            env_empty,
            kp.public_key,
            payload=b"",
            domain_prefix=b"\x01",
            check_id="reject_wrong_domain_prefix",
            expected_ok=False,
            checked_utc=ts,
        )
    )

    # Reject: truncated signature
    trunc_dict = env_empty.to_dict()
    trunc_dict["signature_b64"] = base64.b64encode(raw_sig[:-1]).decode("ascii")
    results.append(
        verify_boundary_envelope(
            trunc_dict,
            kp.public_key,
            payload=b"",
            expected_sig_len=sig_len,
            check_id="reject_truncated_signature",
            expected_ok=False,
            checked_utc=ts,
        )
    )

    # Reject: single-bit flip in public key
    results.append(
        verify_boundary_envelope(
            env_empty,
            flip_single_bit(kp.public_key),
            payload=b"",
            check_id="reject_bitflip_public_key",
            expected_ok=False,
            checked_utc=ts,
        )
    )

    # Reject: single-bit flip in signature
    sig_flip_dict = env_empty.to_dict()
    sig_flip_dict["signature_b64"] = base64.b64encode(flip_single_bit(raw_sig)).decode("ascii")
    results.append(
        verify_boundary_envelope(
            sig_flip_dict,
            kp.public_key,
            payload=b"",
            check_id="reject_bitflip_signature",
            expected_ok=False,
            checked_utc=ts,
        )
    )

    # Reject: single-bit flip in payload
    results.append(
        verify_boundary_envelope(
            env_ctx255,
            kp.public_key,
            payload=flip_single_bit(b"boundary-payload"),
            context=ctx_255,
            check_id="reject_bitflip_payload",
            expected_ok=False,
            checked_utc=ts,
        )
    )

    # Reject: malformed envelope (wrong version)
    bad_ver = env_empty.to_dict()
    bad_ver["version"] = "1"
    results.append(
        verify_boundary_envelope(
            bad_ver,
            kp.public_key,
            check_id="reject_wrong_version",
            expected_ok=False,
            checked_utc=ts,
        )
    )

    # Reject: deprecated ed25519 under pqc_strict=True
    ed_env = {
        "version": ENVELOPE_VERSION,
        "alg": "ed25519",
        "key_id": "0" * 24,
        "payload_sha256": "a" * 64,
        "signature_b64": base64.b64encode(b"sig").decode("ascii"),
        "created_utc": ts,
    }
    results.append(
        verify_boundary_envelope(
            ed_env,
            kp.public_key,
            pqc_strict=True,
            check_id="reject_deprecated_ed25519",
            expected_ok=False,
            checked_utc=ts,
        )
    )

    passed_checks = sum(1 for r in results if r.passed)
    failed_checks = len(results) - passed_checks
    summary_fields = {
        "alg": norm_alg,
        "all_passed": failed_checks == 0,
        "failed_checks": failed_checks,
        "generated_utc": ts,
        "passed_checks": passed_checks,
        "result_digests": [r.digest_sha384 for r in results],
        "total_checks": len(results),
    }
    return BoundaryAuditReport(
        alg=norm_alg,
        total_checks=len(results),
        passed_checks=passed_checks,
        failed_checks=failed_checks,
        all_passed=failed_checks == 0,
        results=tuple(results),
        generated_utc=ts,
        digest_sha384=compute_sha384_receipt(summary_fields),
    )
