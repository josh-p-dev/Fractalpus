"""Crypto-agile PQC Signature Envelope v2 (NIST FIPS 205 & FIPS 204 hook).

Pure Python 3.11+ stdlib ONLY.

- Default algorithm: ``slh-dsa-shake-256f`` (NIST FIPS 205, pure stdlib)
- Also built-in: ``slh-dsa-sha2-256f`` (NIST FIPS 205, pure stdlib)
- Extensible hook: ``ml-dsa-87`` (NIST FIPS 204) via explicit backend registration;
  fails closed with ``BACKEND_UNAVAILABLE`` if no backend is registered.
- Legacy ``ed25519``: deprecated/read-only and strictly blocked under
  ``pqc_strict=True`` (default ``True``) with ``DEPRECATED_ALG_BLOCKED``.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Final

from fractalpus.security.pqc_slh_dsa import (
    resolve_params,
    slh_keygen,
    slh_sign,
    slh_verify,
)

DEFAULT_PQC_ALG: Final[str] = "slh-dsa-shake-256f"
BUILTIN_PQC_ALGS: Final[tuple[str, ...]] = ("slh-dsa-shake-256f", "slh-dsa-sha2-256f")
DEPRECATED_ALGS: Final[frozenset[str]] = frozenset({"ed25519"})
ML_DSA_87_ALG: Final[str] = "ml-dsa-87"
ENVELOPE_VERSION: Final[str] = "2"

# Error codes
ERR_SIGNATURE_INVALID: Final[str] = "SIGNATURE_INVALID"
ERR_DEPRECATED_ALG_BLOCKED: Final[str] = "DEPRECATED_ALG_BLOCKED"
ERR_BACKEND_UNAVAILABLE: Final[str] = "BACKEND_UNAVAILABLE"
ERR_MALFORMED_ENVELOPE: Final[str] = "MALFORMED_ENVELOPE"
ERR_UNSUPPORTED_ALG: Final[str] = "UNSUPPORTED_ALG"
ERR_PAYLOAD_MISMATCH: Final[str] = "PAYLOAD_MISMATCH"


@dataclass(frozen=True, slots=True)
class MlDsa87Backend:
    """Backend callback triple for native/external NIST FIPS 204 ML-DSA-87."""

    name: str
    keygen: Callable[[], tuple[bytes, bytes]]
    sign: Callable[[bytes, bytes], bytes]
    verify: Callable[[bytes, bytes, bytes], bool]


_ml_dsa_87_backend: MlDsa87Backend | None = None


def register_ml_dsa_87_backend(
    *,
    name: str,
    keygen: Callable[[], tuple[bytes, bytes]],
    sign: Callable[[bytes, bytes], bytes],
    verify: Callable[[bytes, bytes, bytes], bool],
) -> None:
    """Register an external/native NIST FIPS 204 ML-DSA-87 backend."""
    global _ml_dsa_87_backend
    _ml_dsa_87_backend = MlDsa87Backend(
        name=name,
        keygen=keygen,
        sign=sign,
        verify=verify,
    )


def unregister_ml_dsa_87_backend() -> None:
    """Remove any registered ML-DSA-87 backend."""
    global _ml_dsa_87_backend
    _ml_dsa_87_backend = None


def has_ml_dsa_87_backend() -> bool:
    """Return True if an ML-DSA-87 backend is currently registered."""
    return _ml_dsa_87_backend is not None


def _compute_key_id(public_key: bytes) -> str:
    return hashlib.sha256(public_key).hexdigest()[:24]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_alg(alg: str) -> str:
    return alg.strip().lower()


def _to_bytes(payload: bytes | str) -> bytes:
    if isinstance(payload, bytes):
        return payload
    return payload.encode("utf-8")


@dataclass(frozen=True, slots=True)
class KeyPair:
    """Crypto-agile asymmetric keypair."""

    alg: str
    key_id: str
    public_key: bytes
    secret_key: bytes


@dataclass(frozen=True, slots=True)
class SignatureEnvelopeV2:
    """JSON-serializable crypto-agile signature envelope (v2)."""

    version: str
    alg: str
    key_id: str
    payload_sha256: str
    signature_b64: str
    created_utc: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_json(self, *, indent: int | None = None) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, indent=indent)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SignatureEnvelopeV2:
        required = (
            "version",
            "alg",
            "key_id",
            "payload_sha256",
            "signature_b64",
            "created_utc",
        )
        if not isinstance(data, dict):
            msg = "Envelope must be a mapping"
            raise TypeError(msg)
        for field_name in required:
            val = data.get(field_name)
            if not isinstance(val, str) or not val:
                msg = f"Missing or invalid envelope field: {field_name}"
                raise ValueError(msg)
        if data["version"] != ENVELOPE_VERSION:
            msg = f"Unsupported envelope version: {data['version']!r}"
            raise ValueError(msg)
        return cls(
            version=data["version"],
            alg=_normalize_alg(data["alg"]),
            key_id=data["key_id"],
            payload_sha256=data["payload_sha256"],
            signature_b64=data["signature_b64"],
            created_utc=data["created_utc"],
        )

    @classmethod
    def from_json(cls, raw: str) -> SignatureEnvelopeV2:
        parsed = json.loads(raw)
        return cls.from_dict(parsed)


@dataclass(frozen=True, slots=True)
class VerificationResult:
    """Structured result of envelope verification."""

    ok: bool
    alg: str
    error_code: str | None = None
    detail: str | None = None


def generate_keypair(
    alg: str = DEFAULT_PQC_ALG,
    *,
    sk_seed: bytes | None = None,
    sk_prf: bytes | None = None,
    pk_seed: bytes | None = None,
) -> KeyPair:
    """Generate a PQC keypair for the requested algorithm."""
    norm = _normalize_alg(alg)
    if norm in DEPRECATED_ALGS:
        msg = f"{ERR_DEPRECATED_ALG_BLOCKED}: {norm} key generation is disabled"
        raise ValueError(msg)
    if norm in BUILTIN_PQC_ALGS:
        pk, sk = slh_keygen(norm, sk_seed=sk_seed, sk_prf=sk_prf, pk_seed=pk_seed)
        return KeyPair(alg=norm, key_id=_compute_key_id(pk), public_key=pk, secret_key=sk)
    if norm == ML_DSA_87_ALG:
        if _ml_dsa_87_backend is None:
            msg = f"{ERR_BACKEND_UNAVAILABLE}: no ML-DSA-87 backend registered"
            raise RuntimeError(msg)
        pk, sk = _ml_dsa_87_backend.keygen()
        return KeyPair(alg=norm, key_id=_compute_key_id(pk), public_key=pk, secret_key=sk)
    msg = f"{ERR_UNSUPPORTED_ALG}: {alg!r}"
    raise ValueError(msg)


def _canonical_signing_bytes(alg: str, key_id: str, payload_sha256: str) -> bytes:
    return f"fractalpus:sig-env:v2:{alg}:{key_id}:{payload_sha256}".encode("ascii")


def sign_envelope(
    payload: bytes | str,
    keypair: KeyPair,
    *,
    alg: str | None = None,
    pqc_strict: bool = True,
    created_utc: str | None = None,
    deterministic: bool = False,
) -> SignatureEnvelopeV2:
    """Sign ``payload`` and return a :class:`SignatureEnvelopeV2`."""
    norm_alg = _normalize_alg(alg or keypair.alg or DEFAULT_PQC_ALG)
    if norm_alg in DEPRECATED_ALGS:
        if pqc_strict:
            msg = f"{ERR_DEPRECATED_ALG_BLOCKED}: {norm_alg} is blocked when pqc_strict=True"
            raise ValueError(msg)
        msg = f"{ERR_DEPRECATED_ALG_BLOCKED}: {norm_alg} signing is read-only/deprecated"
        raise ValueError(msg)

    payload_bytes = _to_bytes(payload)
    payload_sha256 = hashlib.sha256(payload_bytes).hexdigest()
    signing_msg = _canonical_signing_bytes(norm_alg, keypair.key_id, payload_sha256)

    if norm_alg in BUILTIN_PQC_ALGS:
        resolve_params(norm_alg)
        sig = slh_sign(
            signing_msg,
            keypair.secret_key,
            norm_alg,
            deterministic=deterministic,
        )
    elif norm_alg == ML_DSA_87_ALG:
        if _ml_dsa_87_backend is None:
            msg = f"{ERR_BACKEND_UNAVAILABLE}: no ML-DSA-87 backend registered"
            raise RuntimeError(msg)
        sig = _ml_dsa_87_backend.sign(signing_msg, keypair.secret_key)
    else:
        msg = f"{ERR_UNSUPPORTED_ALG}: {norm_alg!r}"
        raise ValueError(msg)

    return SignatureEnvelopeV2(
        version=ENVELOPE_VERSION,
        alg=norm_alg,
        key_id=keypair.key_id,
        payload_sha256=payload_sha256,
        signature_b64=base64.b64encode(sig).decode("ascii"),
        created_utc=created_utc or _utc_now_iso(),
    )


def verify_envelope(
    envelope: SignatureEnvelopeV2 | dict[str, Any] | str,
    public_key: bytes,
    *,
    payload: bytes | str | None = None,
    pqc_strict: bool = True,
) -> VerificationResult:
    """Verify a :class:`SignatureEnvelopeV2` (fail-closed)."""
    if isinstance(envelope, str):
        try:
            env = SignatureEnvelopeV2.from_json(envelope)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            return VerificationResult(
                ok=False,
                alg="unknown",
                error_code=ERR_MALFORMED_ENVELOPE,
                detail=str(exc),
            )
    elif isinstance(envelope, dict):
        try:
            env = SignatureEnvelopeV2.from_dict(envelope)
        except (TypeError, ValueError) as exc:
            return VerificationResult(
                ok=False,
                alg=str(envelope.get("alg", "unknown")),
                error_code=ERR_MALFORMED_ENVELOPE,
                detail=str(exc),
            )
    elif isinstance(envelope, SignatureEnvelopeV2):
        env = envelope
    else:
        return VerificationResult(
            ok=False,
            alg="unknown",
            error_code=ERR_MALFORMED_ENVELOPE,
            detail="Invalid envelope type",
        )

    alg = _normalize_alg(env.alg)
    if alg in DEPRECATED_ALGS and pqc_strict:
        return VerificationResult(
            ok=False,
            alg=alg,
            error_code=ERR_DEPRECATED_ALG_BLOCKED,
            detail=f"Legacy algorithm {alg!r} is blocked under pqc_strict=True",
        )

    if payload is not None:
        actual_sha = hashlib.sha256(_to_bytes(payload)).hexdigest()
        if not hmac.compare_digest(actual_sha, env.payload_sha256):
            return VerificationResult(
                ok=False,
                alg=alg,
                error_code=ERR_SIGNATURE_INVALID,
                detail="Payload SHA-256 mismatch",
            )

    expected_key_id = _compute_key_id(public_key)
    if not hmac.compare_digest(expected_key_id, env.key_id):
        return VerificationResult(
            ok=False,
            alg=alg,
            error_code=ERR_SIGNATURE_INVALID,
            detail="Public key ID mismatch",
        )

    try:
        sig = base64.b64decode(env.signature_b64.encode("ascii"), validate=True)
    except ValueError:
        return VerificationResult(
            ok=False,
            alg=alg,
            error_code=ERR_MALFORMED_ENVELOPE,
            detail="Invalid base64 signature encoding",
        )

    signing_msg = _canonical_signing_bytes(alg, env.key_id, env.payload_sha256)

    if alg in BUILTIN_PQC_ALGS:
        valid = slh_verify(signing_msg, sig, public_key, alg)
        if valid:
            return VerificationResult(ok=True, alg=alg)
        return VerificationResult(
            ok=False,
            alg=alg,
            error_code=ERR_SIGNATURE_INVALID,
            detail="SLH-DSA signature verification failed",
        )

    if alg == ML_DSA_87_ALG:
        if _ml_dsa_87_backend is None:
            return VerificationResult(
                ok=False,
                alg=alg,
                error_code=ERR_BACKEND_UNAVAILABLE,
                detail="No ML-DSA-87 backend registered",
            )
        valid = _ml_dsa_87_backend.verify(signing_msg, sig, public_key)
        if valid:
            return VerificationResult(ok=True, alg=alg)
        return VerificationResult(
            ok=False,
            alg=alg,
            error_code=ERR_SIGNATURE_INVALID,
            detail="ML-DSA-87 signature verification failed",
        )

    if alg in DEPRECATED_ALGS:
        return VerificationResult(
            ok=False,
            alg=alg,
            error_code=ERR_BACKEND_UNAVAILABLE,
            detail="Legacy ed25519 verification backend is not bundled in pure-stdlib PQC core",
        )

    return VerificationResult(
        ok=False,
        alg=alg,
        error_code=ERR_UNSUPPORTED_ALG,
        detail=f"Unsupported algorithm: {alg!r}",
    )


def get_pqc_status() -> dict[str, Any]:
    """Return current crypto-agile PQC runtime status."""
    return {
        "default_alg": DEFAULT_PQC_ALG,
        "builtin_algs": list(BUILTIN_PQC_ALGS),
        "deprecated_algs": sorted(DEPRECATED_ALGS),
        "ml_dsa_87_backend_registered": has_ml_dsa_87_backend(),
        "ml_dsa_87_backend_name": _ml_dsa_87_backend.name if _ml_dsa_87_backend else None,
        "pqc_strict_default": True,
        "envelope_version": ENVELOPE_VERSION,
    }


def verify_pqc_boundary_envelope(
    envelope: SignatureEnvelopeV2 | dict[str, Any] | str,
    public_key: bytes,
    *,
    payload: bytes | str | None = None,
    context: bytes = b"",
    expected_sig_len: int | None = None,
    pqc_strict: bool = True,
) -> Any:
    """Verify a PQC signature envelope with strict FIPS 204/205 boundary checks."""
    from fractalpus.security.fips204_205_boundary_verifier import (
        verify_boundary_envelope,
    )

    return verify_boundary_envelope(
        envelope,
        public_key,
        payload=payload,
        context=context,
        expected_sig_len=expected_sig_len,
        pqc_strict=pqc_strict,
    )
