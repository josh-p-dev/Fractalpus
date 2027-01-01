"""Cryptographic signing and fail-closed verification for Domain Pack C5 tablets.

Wraps ``fractalpus.proof_carrying_capsules`` primitives (``CAPSULE_SCHEMA_VERSION``,
``CapsuleKeyring``, ``ProofCarryingCapsule``) with strict tablet budget, hygiene,
expiry, revocation, and leakage-attestation checks.

Pure Python 3.10+ stdlib + internal Fractalpus imports. ``python -I`` safe.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from fractalpus.proof_carrying_capsules import (
    CAPSULE_SCHEMA_VERSION,
    CapsuleKeyring,
    ProofCarryingCapsule,
)
from fractalpus.security.pqc_crypto import (
    BUILTIN_PQC_ALGS,
    DEFAULT_PQC_ALG,
    DEPRECATED_ALGS,
    ERR_DEPRECATED_ALG_BLOCKED,
    ML_DSA_87_ALG,
    KeyPair,
    sign_envelope,
    verify_envelope,
)
from fractalpus.tablets_federated.schema import (
    CAPSULE_KIND,
    SIGNATURE_SCHEMES,
    DomainPackTablet,
    SignedTabletCapsule,
    TabletBudgetError,
    TabletSchemaError,
    compute_capsule_id,
    parse_iso_utc,
    utc_now_iso,
    validate_tablet_budget,
)
from fractalpus.tablets_federated.scrubber import (
    TabletHygieneReport,
    assert_tablet_clean,
    scan_tablet_hygiene,
)

__all__ = [
    "TabletKeyring",
    "TabletSigningError",
    "TabletTrustPolicy",
    "TabletVerificationResult",
    "sign_tablet_capsule",
    "to_proof_carrying_capsule",
    "verify_tablet_capsule",
]


_HEX_DIGITS: frozenset[str] = frozenset("0123456789abcdefABCDEF")
_PQC_SCHEMES: frozenset[str] = frozenset({*BUILTIN_PQC_ALGS, ML_DSA_87_ALG, "slh-dsa-sha384"})
_LEGACY_SCHEMES: frozenset[str] = frozenset({*DEPRECATED_ALGS, "ed25519-envelope", "hmac-sha256"})


def _is_valid_hex(value: Any, *, exact_len: int | None = None) -> bool:
    """Return True iff *value* is a non-empty, even-length hex string without prefixes."""
    if not isinstance(value, str) or not value or value != value.strip():
        return False
    if value.lower().startswith(("0x", "sha256:")):
        return False
    if exact_len is not None and len(value) != exact_len:
        return False
    if len(value) % 2 != 0:
        return False
    return all(ch in _HEX_DIGITS for ch in value)


class TabletSigningError(ValueError):
    """Raised when signing a Domain Pack tablet capsule fails."""


@dataclass(frozen=True)
class TabletTrustPolicy:
    """Fail-closed trust policy governing Domain Pack tablet capsule admission."""

    trusted_key_ids: tuple[str, ...] = ()
    revoked_key_ids: tuple[str, ...] = ()
    revoked_capsule_ids: tuple[str, ...] = ()
    revoked_tablet_ids: tuple[str, ...] = ()
    allowed_schemes: tuple[str, ...] = SIGNATURE_SCHEMES
    require_signature: bool = True
    allow_expired: bool = False
    forbidden_patterns: tuple[str, ...] = ()
    pqc_strict: bool = False
    quorum_threshold: int = 1


@dataclass(frozen=True)
class TabletVerificationResult:
    """Structured result emitted by :func:`verify_tablet_capsule`."""

    valid: bool
    status: str
    reason: str
    capsule_id: str
    tablet_id: str
    signature_scheme: str
    signature_valid: bool
    hygiene_clean: bool
    budget_bytes: int
    verified_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": bool(self.valid),
            "status": str(self.status),
            "reason": str(self.reason),
            "capsule_id": str(self.capsule_id),
            "tablet_id": str(self.tablet_id),
            "signature_scheme": str(self.signature_scheme),
            "signature_valid": bool(self.signature_valid),
            "hygiene_clean": bool(self.hygiene_clean),
            "budget_bytes": int(self.budget_bytes),
            "verified_utc": str(self.verified_utc),
        }


class TabletKeyring:
    """Keyring composing ``CapsuleKeyring`` with PQC (``SLH-DSA`` + ``SHA-384``) and legacy signers."""

    def __init__(
        self,
        hmac_keys: Mapping[str, bytes | str] | None = None,
        ed25519_signers: Mapping[str, Callable[[bytes], bytes]] | None = None,
        ed25519_verifiers: Mapping[str, Callable[[bytes, bytes], bool]] | None = None,
        pqc_signers: Mapping[str, KeyPair | Callable[[bytes], bytes]] | None = None,
        pqc_verifiers: Mapping[str, bytes | Callable[[bytes, bytes], bool]] | None = None,
    ) -> None:
        self._capsule_keyring = CapsuleKeyring(
            hmac_keys=hmac_keys,
            ed25519_verifiers=ed25519_verifiers,
        )
        self._ed25519_signers: dict[str, Callable[[bytes], bytes]] = {}
        self._pqc_signers: dict[str, KeyPair | Callable[[bytes], bytes]] = {}
        self._pqc_verifiers: dict[str, bytes | Callable[[bytes, bytes], bool]] = {}
        if ed25519_signers:
            for key_id, signer in ed25519_signers.items():
                self.register_ed25519_signer(key_id, signer)
        if pqc_signers:
            for key_id, signer in pqc_signers.items():
                self.register_pqc_signer(key_id, signer)
        if pqc_verifiers:
            for key_id, verifier in pqc_verifiers.items():
                self.register_pqc_verifier(key_id, verifier)

    @property
    def capsule_keyring(self) -> CapsuleKeyring:
        """Return the underlying :class:`CapsuleKeyring` instance."""
        return self._capsule_keyring

    def add_hmac_key(self, key_id: str, secret: bytes | str) -> None:
        """Register an HMAC-SHA256 shared secret under *key_id*."""
        kid = str(key_id).strip()
        if not kid:
            raise TabletSigningError("key_id must be non-empty")
        self._capsule_keyring.add_hmac_key(kid, secret)

    def register_ed25519_signer(
        self,
        key_id: str,
        signer: Callable[[bytes], bytes],
    ) -> None:
        """Register an ``ed25519-envelope`` signing callable under *key_id*."""
        kid = str(key_id).strip()
        if not kid:
            raise TabletSigningError("key_id must be non-empty")
        if not callable(signer):
            raise TypeError("ed25519 signer must be callable")
        self._ed25519_signers[kid] = signer

    def register_ed25519_verifier(
        self,
        key_id: str,
        verifier: Callable[[bytes, bytes], bool],
    ) -> None:
        """Register an ``ed25519-envelope`` verification callable under *key_id*."""
        kid = str(key_id).strip()
        if not kid:
            raise TabletSigningError("key_id must be non-empty")
        self._capsule_keyring.register_ed25519_verifier(kid, verifier)

    def register_pqc_signer(
        self,
        key_id: str,
        signer: KeyPair | Callable[[bytes], bytes],
    ) -> None:
        """Register a PQC signing ``KeyPair`` or callable under *key_id*."""
        kid = str(key_id).strip()
        if not kid:
            raise TabletSigningError("key_id must be non-empty")
        if not isinstance(signer, KeyPair) and not callable(signer):
            raise TypeError("pqc signer must be a KeyPair or callable")
        self._pqc_signers[kid] = signer

    def register_pqc_verifier(
        self,
        key_id: str,
        verifier: bytes | Callable[[bytes, bytes], bool],
    ) -> None:
        """Register a PQC public key ``bytes`` or verification callable under *key_id*."""
        kid = str(key_id).strip()
        if not kid:
            raise TabletSigningError("key_id must be non-empty")
        if not isinstance(verifier, (bytes, bytearray)) and not callable(verifier):
            raise TypeError("pqc verifier must be bytes or callable")
        self._pqc_verifiers[kid] = bytes(verifier) if isinstance(verifier, bytearray) else verifier

    def sign(
        self,
        scheme: str,
        key_id: str,
        payload: bytes,
        *,
        pqc_strict: bool = False,
    ) -> str:
        """Sign *payload* using *scheme* and *key_id*, returning lowercase hex."""
        alg = str(scheme).strip().lower()
        kid = str(key_id).strip()
        if not kid:
            raise TabletSigningError("key_id must be non-empty")
        if pqc_strict and alg in _LEGACY_SCHEMES:
            raise TabletSigningError(
                f"{ERR_DEPRECATED_ALG_BLOCKED}: {alg} is blocked when pqc_strict=True"
            )
        if alg in _PQC_SCHEMES:
            signer = self._pqc_signers.get(kid)
            if signer is None:
                raise TabletSigningError(f"unknown PQC signer key_id: {kid}")
            try:
                if isinstance(signer, KeyPair):
                    env = sign_envelope(payload, signer, alg=signer.alg, pqc_strict=True)
                    return env.to_json().encode("utf-8").hex().lower()
                sig_bytes = signer(payload)
            except TabletSigningError:
                raise
            except Exception as exc:
                raise TabletSigningError(f"PQC signer failed for {kid}: {exc}") from exc
            if not isinstance(sig_bytes, (bytes, bytearray, memoryview)):
                raise TabletSigningError(
                    f"PQC signer for {kid} must return bytes-like output"
                )
            return bytes(sig_bytes).hex().lower()
        if alg == "hmac-sha256":
            try:
                return self._capsule_keyring.sign_hmac(kid, payload).lower()
            except KeyError as exc:
                raise TabletSigningError(f"unknown HMAC key_id: {kid}") from exc
        if alg == "ed25519-envelope":
            signer = self._ed25519_signers.get(kid)
            if signer is None:
                raise TabletSigningError(f"unknown ed25519 signer key_id: {kid}")
            try:
                sig_bytes = signer(payload)
            except Exception as exc:
                raise TabletSigningError(f"ed25519 signer failed for {kid}: {exc}") from exc
            if not isinstance(sig_bytes, (bytes, bytearray, memoryview)):
                raise TabletSigningError(
                    f"ed25519 signer for {kid} must return bytes-like output"
                )
            return bytes(sig_bytes).hex().lower()
        raise TabletSigningError(f"unsupported signature scheme: {scheme!r}")

    def verify(
        self,
        scheme: str,
        key_id: str,
        payload: bytes,
        sig_hex: str,
        *,
        pqc_strict: bool = False,
    ) -> bool:
        """Verify *sig_hex* over *payload* using PQC verifiers or ``CapsuleKeyring``."""
        if (
            not isinstance(scheme, str)
            or not scheme.strip()
            or not isinstance(key_id, str)
            or not key_id.strip()
            or not isinstance(payload, bytes)
            or not _is_valid_hex(sig_hex)
        ):
            return False
        alg = scheme.strip().lower()
        if pqc_strict and alg in _LEGACY_SCHEMES:
            return False
        if alg in _PQC_SCHEMES:
            verifier = self._pqc_verifiers.get(key_id.strip())
            if verifier is None:
                return False
            try:
                sig_bytes = bytes.fromhex(sig_hex)
                if isinstance(verifier, bytes):
                    env_json = sig_bytes.decode("utf-8")
                    res = verify_envelope(env_json, verifier, payload=payload, pqc_strict=True)
                    return bool(res.ok)
                return bool(verifier(payload, sig_bytes))
            except Exception:  # noqa: BLE001 - fail closed on verifier error
                return False
        try:
            return bool(self._capsule_keyring.verify(scheme, key_id, payload, sig_hex))
        except Exception:  # noqa: BLE001 - fail closed on verifier error
            return False

    def sign_quorum(
        self,
        payload: bytes,
        key_ids: Sequence[str],
        *,
        scheme: str = DEFAULT_PQC_ALG,
        pqc_strict: bool = True,
    ) -> dict[str, Any]:
        """Sign *payload* with multiple distinct signers and a ``SHA-384`` digest."""
        alg = str(scheme).strip().lower()
        if pqc_strict and alg in _LEGACY_SCHEMES:
            raise TabletSigningError(
                f"{ERR_DEPRECATED_ALG_BLOCKED}: {alg} is blocked when pqc_strict=True"
            )
        seen: set[str] = set()
        signatures: list[dict[str, str]] = []
        digest_sha384 = hashlib.sha384(payload).hexdigest()
        for raw_kid in key_ids:
            kid = str(raw_kid).strip()
            if not kid:
                raise TabletSigningError("key_id must be non-empty")
            if kid in seen:
                raise TabletSigningError(f"duplicate signer key_id in quorum: {kid}")
            seen.add(kid)
            sig_hex = self.sign(alg, kid, payload, pqc_strict=pqc_strict)
            signatures.append({"key_id": kid, "alg": alg, "sig_hex": sig_hex})
        return {
            "scheme": alg,
            "digest_sha384": digest_sha384,
            "signatures": signatures,
        }

    def verify_quorum(
        self,
        payload: bytes,
        quorum_envelope: Mapping[str, Any],
        *,
        threshold: int = 2,
        trusted_key_ids: Sequence[str] = (),
        pqc_strict: bool = True,
    ) -> tuple[bool, str]:
        """Verify a multi-signer PQC quorum envelope (fail-closed)."""
        if not isinstance(threshold, int) or isinstance(threshold, bool) or threshold < 1:
            return False, "invalid_quorum_threshold"
        if not isinstance(quorum_envelope, Mapping):
            return False, "malformed_quorum_envelope"
        scheme = str(quorum_envelope.get("scheme", "")).strip().lower()
        if not scheme:
            return False, "missing_quorum_scheme"
        if pqc_strict and scheme in _LEGACY_SCHEMES:
            return False, f"{ERR_DEPRECATED_ALG_BLOCKED}:{scheme}"
        expected_digest = quorum_envelope.get("digest_sha384")
        if expected_digest is not None:
            actual_digest = hashlib.sha384(payload).hexdigest()
            if not isinstance(expected_digest, str) or expected_digest.lower() != actual_digest:
                return False, "digest_sha384_mismatch"
        entries = quorum_envelope.get("signatures")
        if not isinstance(entries, Sequence) or isinstance(entries, (str, bytes, bytearray)):
            return False, "malformed_quorum_signatures"
        trusted = {str(k).strip() for k in trusted_key_ids if str(k).strip()}
        seen: set[str] = set()
        valid_count = 0
        for entry in entries:
            if not isinstance(entry, Mapping):
                return False, "malformed_quorum_entry"
            kid = str(entry.get("key_id", "")).strip()
            alg = str(entry.get("alg", scheme)).strip().lower()
            sig_hex = entry.get("sig_hex", "")
            if not kid:
                return False, "missing_key_id"
            if kid in seen:
                return False, "duplicate_signer_id"
            seen.add(kid)
            if pqc_strict and alg in _LEGACY_SCHEMES:
                return False, f"{ERR_DEPRECATED_ALG_BLOCKED}:{alg}"
            if trusted and kid not in trusted:
                continue
            if self.verify(alg, kid, payload, sig_hex, pqc_strict=pqc_strict):
                valid_count += 1
        if valid_count < threshold:
            return False, "insufficient_quorum"
        return True, "ok"


def sign_tablet_capsule(
    tablet: DomainPackTablet,
    keyring: TabletKeyring,
    key_id: str,
    *,
    signature_scheme: str = "hmac-sha256",
    publisher_id: str | None = None,
    created_utc: str | None = None,
    expiry_utc: str | None = None,
    min_fractalpus_version: str = "0.1.0",
    parent_capsule_ids: Sequence[str] = (),
    forbidden_patterns: Sequence[str] = (),
) -> SignedTabletCapsule:
    """Wrap *tablet* into a hygiene-attested, content-addressed, signed capsule."""
    scheme = str(signature_scheme).strip().lower()
    if scheme not in SIGNATURE_SCHEMES:
        raise TabletSigningError(f"unsupported signature scheme: {signature_scheme!r}")

    kid = str(key_id).strip()
    if not kid:
        raise TabletSigningError("key_id must be non-empty")

    if not isinstance(tablet, DomainPackTablet):
        raise TabletSigningError(
            f"tablet must be a DomainPackTablet, got {type(tablet).__name__}"
        )

    raw_tablet_bytes = tablet.canonical_bytes()
    byte_size = validate_tablet_budget(raw_tablet_bytes)

    created = str(created_utc) if created_utc is not None else tablet.created_utc
    expiry = str(expiry_utc) if expiry_utc is not None else tablet.expiry_utc
    created_dt = parse_iso_utc(created, "created_utc")
    expiry_dt = parse_iso_utc(expiry, "expiry_utc")
    if expiry_dt <= created_dt:
        raise TabletSigningError("expiry_utc must be strictly after created_utc")

    tablet_dict = tablet.to_dict()
    hygiene_report: TabletHygieneReport = assert_tablet_clean(
        tablet_dict,
        forbidden_patterns=forbidden_patterns,
    )

    tablet_sha256 = hashlib.sha256(raw_tablet_bytes).hexdigest()
    proof_certificate: dict[str, Any] = {
        "capsule_kind": CAPSULE_KIND,
        "tablet_id": tablet.tablet_id,
        "domain_pack": tablet.domain_pack,
        "tablet_sha256": tablet_sha256,
        "byte_size": byte_size,
        "schema_version": tablet.schema_version,
    }

    pub_id = str(publisher_id) if publisher_id is not None else tablet.publisher_id
    draft = SignedTabletCapsule(
        schema_version=CAPSULE_SCHEMA_VERSION,
        capsule_kind=CAPSULE_KIND,
        capsule_id="",
        tablet_id=tablet.tablet_id,
        domain_pack=tablet.domain_pack,
        publisher_id=pub_id,
        created_utc=created,
        expiry_utc=expiry,
        min_fractalpus_version=str(min_fractalpus_version),
        parent_capsule_ids=tuple(str(pid) for pid in parent_capsule_ids),
        tablet=tablet_dict,
        proof_certificate=proof_certificate,
        leakage_attestation_digest=hygiene_report.digest_sha256,
        signature_scheme=scheme,
        signature=None,
    )

    # Ensure capsule envelope metadata is also free of hygiene violations before signing.
    assert_tablet_clean(draft.canonical_body(), forbidden_patterns=forbidden_patterns)

    capsule_id = compute_capsule_id(draft.canonical_body())
    unsigned = replace(draft, capsule_id=capsule_id)
    sig_hex = keyring.sign(scheme, kid, unsigned.signing_bytes())
    return replace(
        unsigned,
        signature={
            "algorithm": scheme,
            "key_id": kid,
            "sig_hex": sig_hex,
        },
    )


def verify_tablet_capsule(
    capsule: SignedTabletCapsule | Mapping[str, Any],
    trust_policy: TabletTrustPolicy,
    *,
    keyring: TabletKeyring | None = None,
    now_utc: str | None = None,
) -> TabletVerificationResult:
    """Fail-closed verification of a :class:`SignedTabletCapsule` under *trust_policy*."""
    verified_ts = str(now_utc) if now_utc is not None else utc_now_iso()

    def _reject(
        reason: str,
        *,
        capsule_id: str = "",
        tablet_id: str = "",
        signature_scheme: str = "",
        signature_valid: bool = False,
        hygiene_clean: bool = False,
        budget_bytes: int = 0,
    ) -> TabletVerificationResult:
        return TabletVerificationResult(
            valid=False,
            status="REJECTED",
            reason=reason,
            capsule_id=capsule_id,
            tablet_id=tablet_id,
            signature_scheme=signature_scheme,
            signature_valid=signature_valid,
            hygiene_clean=hygiene_clean,
            budget_bytes=budget_bytes,
            verified_utc=verified_ts,
        )

    # 1. Parse capsule and validate capsule kind.
    try:
        parsed = (
            capsule
            if isinstance(capsule, SignedTabletCapsule)
            else SignedTabletCapsule.from_dict(capsule)
        )
    except (TabletSchemaError, ValueError, TypeError, KeyError) as exc:
        return _reject(f"malformed_capsule:{exc}")

    if parsed.capsule_kind != CAPSULE_KIND:
        return _reject(
            "invalid_capsule_kind",
            capsule_id=parsed.capsule_id,
            tablet_id=parsed.tablet_id,
            signature_scheme=parsed.signature_scheme,
        )

    # 2. Verify content-addressed capsule_id.
    try:
        expected_capsule_id = compute_capsule_id(parsed.canonical_body())
    except TabletSchemaError as exc:
        return _reject(
            f"canonicalization_error:{exc}",
            capsule_id=parsed.capsule_id,
            tablet_id=parsed.tablet_id,
            signature_scheme=parsed.signature_scheme,
        )
    if parsed.capsule_id != expected_capsule_id:
        return _reject(
            "capsule_id_mismatch",
            capsule_id=parsed.capsule_id,
            tablet_id=parsed.tablet_id,
            signature_scheme=parsed.signature_scheme,
        )

    # 3. Re-parse embedded tablet (enforces strict < MAX_TABLET_BYTES and tablet_id).
    if not isinstance(parsed.tablet, Mapping):
        return _reject(
            "invalid_tablet:tablet_must_be_mapping",
            capsule_id=parsed.capsule_id,
            tablet_id=parsed.tablet_id,
            signature_scheme=parsed.signature_scheme
            if isinstance(parsed.signature_scheme, str)
            else "",
        )
    try:
        tablet = DomainPackTablet.from_dict(parsed.tablet)
        budget_bytes = tablet.byte_size()
    except TabletBudgetError as exc:
        return _reject(
            f"tablet_budget_exceeded:{exc}",
            capsule_id=parsed.capsule_id,
            tablet_id=parsed.tablet_id,
            signature_scheme=parsed.signature_scheme,
        )
    except (TabletSchemaError, ValueError, TypeError, KeyError) as exc:
        return _reject(
            f"invalid_tablet:{exc}",
            capsule_id=parsed.capsule_id,
            tablet_id=parsed.tablet_id,
            signature_scheme=parsed.signature_scheme,
        )

    if parsed.tablet_id != tablet.tablet_id:
        return _reject(
            "tablet_id_mismatch",
            capsule_id=parsed.capsule_id,
            tablet_id=parsed.tablet_id,
            signature_scheme=parsed.signature_scheme,
            budget_bytes=budget_bytes,
        )
    if parsed.domain_pack != tablet.domain_pack:
        return _reject(
            "domain_pack_mismatch",
            capsule_id=parsed.capsule_id,
            tablet_id=tablet.tablet_id,
            signature_scheme=parsed.signature_scheme,
            budget_bytes=budget_bytes,
        )

    # 4. Revocation checks.
    if parsed.capsule_id in trust_policy.revoked_capsule_ids:
        return _reject(
            "capsule_revoked",
            capsule_id=parsed.capsule_id,
            tablet_id=tablet.tablet_id,
            signature_scheme=parsed.signature_scheme,
            budget_bytes=budget_bytes,
        )
    if tablet.tablet_id in trust_policy.revoked_tablet_ids:
        return _reject(
            "tablet_revoked",
            capsule_id=parsed.capsule_id,
            tablet_id=tablet.tablet_id,
            signature_scheme=parsed.signature_scheme,
            budget_bytes=budget_bytes,
        )

    # 5. Expiry checks (capsule and embedded tablet).
    if not trust_policy.allow_expired:
        try:
            now_dt = parse_iso_utc(verified_ts, "now_utc")
            cap_exp_dt = parse_iso_utc(parsed.expiry_utc, "expiry_utc")
            tab_exp_dt = parse_iso_utc(tablet.expiry_utc, "tablet.expiry_utc")
        except (TabletSchemaError, ValueError, TypeError):
            return _reject(
                "invalid_expiry_timestamp",
                capsule_id=parsed.capsule_id,
                tablet_id=tablet.tablet_id,
                signature_scheme=parsed.signature_scheme,
                budget_bytes=budget_bytes,
            )
        if now_dt > cap_exp_dt or now_dt > tab_exp_dt:
            return _reject(
                "capsule_expired",
                capsule_id=parsed.capsule_id,
                tablet_id=tablet.tablet_id,
                signature_scheme=parsed.signature_scheme,
                budget_bytes=budget_bytes,
            )

    # 6. Allowed signature scheme check.
    if not isinstance(parsed.signature_scheme, str) or not parsed.signature_scheme.strip():
        return _reject(
            "disallowed_signature_scheme",
            capsule_id=parsed.capsule_id,
            tablet_id=tablet.tablet_id,
            signature_scheme="",
            budget_bytes=budget_bytes,
        )
    parsed_scheme = parsed.signature_scheme.strip().lower()
    if trust_policy.pqc_strict and parsed_scheme in _LEGACY_SCHEMES:
        return _reject(
            f"{ERR_DEPRECATED_ALG_BLOCKED}:{parsed_scheme}",
            capsule_id=parsed.capsule_id,
            tablet_id=tablet.tablet_id,
            signature_scheme=parsed.signature_scheme,
            budget_bytes=budget_bytes,
        )
    allowed_schemes = {str(s).strip().lower() for s in trust_policy.allowed_schemes}
    if parsed_scheme not in allowed_schemes:
        return _reject(
            "disallowed_signature_scheme",
            capsule_id=parsed.capsule_id,
            tablet_id=tablet.tablet_id,
            signature_scheme=parsed.signature_scheme,
            budget_bytes=budget_bytes,
        )

    # 7. Detached signature & trust-policy checks.
    sig_valid = False
    if parsed.signature is None:
        if trust_policy.require_signature:
            return _reject(
                "missing_signature",
                capsule_id=parsed.capsule_id,
                tablet_id=tablet.tablet_id,
                signature_scheme=parsed.signature_scheme,
                budget_bytes=budget_bytes,
            )
    else:
        if not isinstance(parsed.signature, Mapping):
            return _reject(
                "invalid_signature_envelope",
                capsule_id=parsed.capsule_id,
                tablet_id=tablet.tablet_id,
                signature_scheme=parsed.signature_scheme,
                budget_bytes=budget_bytes,
            )
        raw_alg = parsed.signature.get("algorithm")
        raw_key_id = parsed.signature.get("key_id")
        raw_sig_hex = parsed.signature.get("sig_hex")
        if not isinstance(raw_alg, str) or not raw_alg.strip():
            return _reject(
                "signature_scheme_mismatch",
                capsule_id=parsed.capsule_id,
                tablet_id=tablet.tablet_id,
                signature_scheme=parsed.signature_scheme,
                budget_bytes=budget_bytes,
            )
        alg = raw_alg.strip().lower()
        if alg != parsed_scheme:
            return _reject(
                "signature_scheme_mismatch",
                capsule_id=parsed.capsule_id,
                tablet_id=tablet.tablet_id,
                signature_scheme=parsed.signature_scheme,
                budget_bytes=budget_bytes,
            )
        if not isinstance(raw_key_id, str) or not raw_key_id.strip():
            return _reject(
                "missing_key_id",
                capsule_id=parsed.capsule_id,
                tablet_id=tablet.tablet_id,
                signature_scheme=parsed.signature_scheme,
                budget_bytes=budget_bytes,
            )
        key_id = raw_key_id.strip()
        if not _is_valid_hex(raw_sig_hex):
            return _reject(
                "malformed_signature",
                capsule_id=parsed.capsule_id,
                tablet_id=tablet.tablet_id,
                signature_scheme=parsed.signature_scheme,
                budget_bytes=budget_bytes,
            )
        sig_hex = raw_sig_hex
        if key_id in trust_policy.revoked_key_ids:
            return _reject(
                "key_revoked",
                capsule_id=parsed.capsule_id,
                tablet_id=tablet.tablet_id,
                signature_scheme=parsed.signature_scheme,
                budget_bytes=budget_bytes,
            )
        if trust_policy.trusted_key_ids and key_id not in trust_policy.trusted_key_ids:
            return _reject(
                "untrusted_key",
                capsule_id=parsed.capsule_id,
                tablet_id=tablet.tablet_id,
                signature_scheme=parsed.signature_scheme,
                budget_bytes=budget_bytes,
            )
        if keyring is None:
            return _reject(
                "missing_keyring",
                capsule_id=parsed.capsule_id,
                tablet_id=tablet.tablet_id,
                signature_scheme=parsed.signature_scheme,
                budget_bytes=budget_bytes,
            )
        try:
            verified = keyring.verify(alg, key_id, parsed.signing_bytes(), sig_hex)
        except Exception:  # noqa: BLE001 - fail closed on verifier error
            verified = False
        if not verified:
            return _reject(
                "invalid_signature",
                capsule_id=parsed.capsule_id,
                tablet_id=tablet.tablet_id,
                signature_scheme=parsed.signature_scheme,
                budget_bytes=budget_bytes,
            )
        sig_valid = True

    # 8. Proof certificate consistency checks.
    cert = parsed.proof_certificate
    if (
        not isinstance(cert, Mapping)
        or cert.get("tablet_id") != tablet.tablet_id
        or cert.get("capsule_kind") != CAPSULE_KIND
    ):
        return _reject(
            "invalid_proof_certificate",
            capsule_id=parsed.capsule_id,
            tablet_id=tablet.tablet_id,
            signature_scheme=parsed.signature_scheme,
            signature_valid=sig_valid,
            budget_bytes=budget_bytes,
        )
    if "tablet_sha256" in cert:
        cert_sha = cert.get("tablet_sha256")
        if not _is_valid_hex(cert_sha, exact_len=64):
            return _reject(
                "malformed_proof_certificate_digest",
                capsule_id=parsed.capsule_id,
                tablet_id=tablet.tablet_id,
                signature_scheme=parsed.signature_scheme,
                signature_valid=sig_valid,
                budget_bytes=budget_bytes,
            )
        expected_tablet_sha = hashlib.sha256(tablet.canonical_bytes()).hexdigest()
        if cert_sha.lower() != expected_tablet_sha.lower():
            return _reject(
                "proof_certificate_digest_mismatch",
                capsule_id=parsed.capsule_id,
                tablet_id=tablet.tablet_id,
                signature_scheme=parsed.signature_scheme,
                signature_valid=sig_valid,
                budget_bytes=budget_bytes,
            )
    if "byte_size" in cert and cert.get("byte_size") != budget_bytes:
        return _reject(
            "proof_certificate_size_mismatch",
            capsule_id=parsed.capsule_id,
            tablet_id=tablet.tablet_id,
            signature_scheme=parsed.signature_scheme,
            signature_valid=sig_valid,
            budget_bytes=budget_bytes,
        )

    # 9. Full capsule canonical body hygiene scan.
    body_report = scan_tablet_hygiene(
        parsed.canonical_body(),
        forbidden_patterns=trust_policy.forbidden_patterns,
    )
    if not body_report.clean:
        return _reject(
            "hygiene_violation",
            capsule_id=parsed.capsule_id,
            tablet_id=tablet.tablet_id,
            signature_scheme=parsed.signature_scheme,
            signature_valid=sig_valid,
            hygiene_clean=False,
            budget_bytes=budget_bytes,
        )

    # 10. Non-circular leakage attestation digest check against embedded tablet.
    tablet_report = scan_tablet_hygiene(
        tablet.to_dict(),
        forbidden_patterns=trust_policy.forbidden_patterns,
    )
    if not tablet_report.clean:
        return _reject(
            "hygiene_violation",
            capsule_id=parsed.capsule_id,
            tablet_id=tablet.tablet_id,
            signature_scheme=parsed.signature_scheme,
            signature_valid=sig_valid,
            hygiene_clean=False,
            budget_bytes=budget_bytes,
        )
    if not _is_valid_hex(parsed.leakage_attestation_digest, exact_len=64):
        return _reject(
            "malformed_leakage_digest",
            capsule_id=parsed.capsule_id,
            tablet_id=tablet.tablet_id,
            signature_scheme=parsed.signature_scheme,
            signature_valid=sig_valid,
            hygiene_clean=True,
            budget_bytes=budget_bytes,
        )
    if parsed.leakage_attestation_digest != tablet_report.digest_sha256:
        return _reject(
            "leakage_digest_mismatch",
            capsule_id=parsed.capsule_id,
            tablet_id=tablet.tablet_id,
            signature_scheme=parsed.signature_scheme,
            signature_valid=sig_valid,
            hygiene_clean=True,
            budget_bytes=budget_bytes,
        )

    return TabletVerificationResult(
        valid=True,
        status="ACCEPTED",
        reason="ok",
        capsule_id=parsed.capsule_id,
        tablet_id=tablet.tablet_id,
        signature_scheme=parsed.signature_scheme,
        signature_valid=sig_valid,
        hygiene_clean=True,
        budget_bytes=budget_bytes,
        verified_utc=verified_ts,
    )


def to_proof_carrying_capsule(capsule: SignedTabletCapsule) -> ProofCarryingCapsule:
    """Convert *capsule* into a :class:`ProofCarryingCapsule` via its adapter dict."""
    if not isinstance(capsule, SignedTabletCapsule):
        raise TabletSigningError(
            f"capsule must be a SignedTabletCapsule, got {type(capsule).__name__}"
        )
    assert_tablet_clean(capsule.tablet)
    return ProofCarryingCapsule.from_dict(capsule.to_proof_capsule_dict())
