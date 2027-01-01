"""CNSA 2.0 Dual-Envelope Chain Attestation Verifier (pure stdlib).

Combines NIST FIPS 205 (``SLH-DSA-SHAKE-256f`` / ``SLH-DSA-SHA2-256f``),
NIST FIPS 204 (``ML-DSA-87`` via explicit :class:`MlDsa87Backend` or
:mod:`fractalpus.security.pqc_crypto` hook), and CNSA 2.0 ``SHA-384``
chaining into a fail-closed multi-hop attestation chain.

Pure Python 3.10+ stdlib ONLY. Uses ``datetime.timezone.utc``.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Final

from fractalpus.security import pqc_crypto
from fractalpus.security.cnsa2_digest import (
    DEFAULT_DIGEST_ALG,
    genesis_hash_for_alg,
    hash_bytes,
    is_valid_digest_hex,
)
from fractalpus.security.pqc_crypto import ML_DSA_87_ALG, MlDsa87Backend
from fractalpus.security.pqc_slh_dsa import slh_sign, slh_verify

REQUIRED_DIGEST_ALG: Final[str] = DEFAULT_DIGEST_ALG  # "sha384"
ALLOWED_SLH_DSA_ALGS: Final[frozenset[str]] = frozenset(
    {"slh-dsa-shake-256f", "slh-dsa-sha2-256f"}
)
ALLOWED_ML_DSA_ALGS: Final[frozenset[str]] = frozenset({ML_DSA_87_ALG})
LEGACY_DOWNGRADE_SIG_ALGS: Final[frozenset[str]] = frozenset(
    {
        "rsa",
        "rsa-pss",
        "rsa-pkcs1",
        "rsassa-pss",
        "ecdsa",
        "ecdsa-p256",
        "ecdsa-p384",
        "ed25519",
        "ed448",
        "dsa",
        "hmac",
        "hmac-sha256",
        "hmac-sha384",
    }
)
ENVELOPE_SCHEMA_VERSION: Final[str] = "cnsa2-dual-envelope-v1"

# Explicit rejection error codes
ERR_EMPTY_CHAIN: Final[str] = "EMPTY_CHAIN"
ERR_DIGEST_DOWNGRADE_REJECTED: Final[str] = "DIGEST_DOWNGRADE_REJECTED"
ERR_SUITE_DOWNGRADE_REJECTED: Final[str] = "SUITE_DOWNGRADE_REJECTED"
ERR_MISSING_DUAL_SIGNATURE: Final[str] = "MISSING_DUAL_SIGNATURE"
ERR_ML_DSA_87_BACKEND_UNAVAILABLE: Final[str] = "ML_DSA_87_BACKEND_UNAVAILABLE"
ERR_BROKEN_PARENT_LINK: Final[str] = "BROKEN_PARENT_LINK"
ERR_REPLAY_NONCE_COLLISION: Final[str] = "REPLAY_NONCE_COLLISION"
ERR_PAYLOAD_DIGEST_MISMATCH: Final[str] = "PAYLOAD_DIGEST_MISMATCH"
ERR_SLH_DSA_SIGNATURE_INVALID: Final[str] = "SLH_DSA_SIGNATURE_INVALID"
ERR_ML_DSA_87_SIGNATURE_INVALID: Final[str] = "ML_DSA_87_SIGNATURE_INVALID"
ERR_KEY_ID_MISMATCH: Final[str] = "KEY_ID_MISMATCH"
ERR_MALFORMED_LINK: Final[str] = "MALFORMED_LINK"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_alg_token(alg: str) -> str:
    return alg.strip().lower()


def _normalize_digest_token(alg: str) -> str:
    return alg.strip().lower().replace("-", "")


def _compute_key_id(public_key: bytes) -> str:
    return hashlib.sha384(public_key).hexdigest()[:24]


def _resolve_ml_dsa_87_backend(
    explicit: MlDsa87Backend | None = None,
) -> MlDsa87Backend | None:
    if explicit is not None:
        return explicit
    return pqc_crypto._ml_dsa_87_backend


def _canonical_json_bytes(obj: Mapping[str, Any]) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")


@dataclass(frozen=True, slots=True)
class DualEnvelopeLink:
    """Single link in a CNSA 2.0 dual-envelope attestation chain."""

    version: str
    index: int
    digest_alg: str
    parent_digest_sha384: str
    payload_sha384: str
    nonce: str
    created_utc: str
    slh_dsa_alg: str
    slh_dsa_key_id: str
    slh_dsa_sig_b64: str
    ml_dsa_alg: str
    ml_dsa_key_id: str
    ml_dsa_sig_b64: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_json(self, *, indent: int | None = None) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, indent=indent)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DualEnvelopeLink:
        if not isinstance(data, Mapping):
            msg = "DualEnvelopeLink must be a mapping"
            raise TypeError(msg)
        return cls(
            version=str(data.get("version", "")),
            index=int(data.get("index", -1)),
            digest_alg=str(data.get("digest_alg", "")),
            parent_digest_sha384=str(data.get("parent_digest_sha384", "")),
            payload_sha384=str(data.get("payload_sha384", "")),
            nonce=str(data.get("nonce", "")),
            created_utc=str(data.get("created_utc", "")),
            slh_dsa_alg=str(data.get("slh_dsa_alg", "")),
            slh_dsa_key_id=str(data.get("slh_dsa_key_id", "")),
            slh_dsa_sig_b64=str(data.get("slh_dsa_sig_b64", "")),
            ml_dsa_alg=str(data.get("ml_dsa_alg", "")),
            ml_dsa_key_id=str(data.get("ml_dsa_key_id", "")),
            ml_dsa_sig_b64=str(data.get("ml_dsa_sig_b64", "")),
        )


@dataclass(frozen=True, slots=True)
class VerifiedLinkRecord:
    """Per-link verification receipt for an attested dual-envelope hop."""

    index: int
    ok: bool
    link_digest_sha384: str
    parent_digest_sha384: str
    payload_sha384: str
    nonce: str
    slh_dsa_alg: str
    ml_dsa_alg: str
    digest_alg: str
    rejected_reason: str = ""


@dataclass(frozen=True, slots=True)
class DualEnvelopeChainReceipt:
    """Aggregate attestation receipt for a dual-envelope chain."""

    ok: bool
    verified_links: int
    rejected_reason: str
    chain_digest_sha384: str
    link_records: tuple[VerifiedLinkRecord, ...] = ()

    def __bool__(self) -> bool:
        return self.ok

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "verified_links": self.verified_links,
            "rejected_reason": self.rejected_reason,
            "chain_digest_sha384": self.chain_digest_sha384,
            "link_records": [asdict(r) for r in self.link_records],
        }


def _link_signing_message(
    *,
    version: str,
    index: int,
    digest_alg: str,
    parent_digest_sha384: str,
    payload_sha384: str,
    nonce: str,
    created_utc: str,
    slh_dsa_alg: str,
    ml_dsa_alg: str,
) -> bytes:
    header = {
        "created_utc": created_utc,
        "digest_alg": digest_alg,
        "index": index,
        "ml_dsa_alg": ml_dsa_alg,
        "parent_digest_sha384": parent_digest_sha384,
        "payload_sha384": payload_sha384,
        "nonce": nonce,
        "slh_dsa_alg": slh_dsa_alg,
        "version": version,
    }
    return b"fractalpus:cnsa2:dual-envelope:v1:" + _canonical_json_bytes(header)


def compute_link_digest_sha384(link: DualEnvelopeLink) -> str:
    """Compute the canonical SHA-384 digest over a complete signed link."""
    return hash_bytes(_canonical_json_bytes(link.to_dict()), alg=REQUIRED_DIGEST_ALG)


def compute_chain_digest_sha384(link_digests: Sequence[str]) -> str:
    """Compute canonical SHA-384 chain digest from ordered per-link digests."""
    joined = "|".join(d.lower() for d in link_digests).encode("ascii")
    return hash_bytes(b"fractalpus:cnsa2:chain:v1:" + joined, alg=REQUIRED_DIGEST_ALG)


def create_dual_envelope_link(
    payload: bytes,
    *,
    index: int,
    parent_digest_sha384: str | None = None,
    nonce: str,
    slh_dsa_alg: str = "slh-dsa-shake-256f",
    ml_dsa_alg: str = ML_DSA_87_ALG,
    digest_alg: str = REQUIRED_DIGEST_ALG,
    created_utc: str | None = None,
) -> DualEnvelopeLink:
    """Create an unsigned :class:`DualEnvelopeLink` ready for dual signing."""
    if parent_digest_sha384 is None:
        parent_digest = genesis_hash_for_alg(REQUIRED_DIGEST_ALG)
    else:
        parent_digest = parent_digest_sha384.lower()
    norm_digest = _normalize_digest_token(digest_alg)
    payload_digest = hash_bytes(payload, alg=norm_digest)
    return DualEnvelopeLink(
        version=ENVELOPE_SCHEMA_VERSION,
        index=index,
        digest_alg=norm_digest,
        parent_digest_sha384=parent_digest,
        payload_sha384=payload_digest,
        nonce=nonce,
        created_utc=created_utc or _utc_now_iso(),
        slh_dsa_alg=_normalize_alg_token(slh_dsa_alg),
        slh_dsa_key_id="",
        slh_dsa_sig_b64="",
        ml_dsa_alg=_normalize_alg_token(ml_dsa_alg),
        ml_dsa_key_id="",
        ml_dsa_sig_b64="",
    )


def sign_dual_envelope_link(
    payload: bytes,
    *,
    index: int,
    parent_digest_sha384: str | None = None,
    nonce: str,
    slh_public_key: bytes,
    slh_secret_key: bytes,
    ml_dsa_public_key: bytes,
    ml_dsa_secret_key: bytes,
    slh_dsa_alg: str = "slh-dsa-shake-256f",
    ml_dsa_alg: str = ML_DSA_87_ALG,
    ml_dsa_87_backend: MlDsa87Backend | None = None,
    created_utc: str | None = None,
    deterministic: bool = False,
) -> DualEnvelopeLink:
    """Construct and dual-sign a CNSA 2.0 :class:`DualEnvelopeLink`."""
    norm_slh = _normalize_alg_token(slh_dsa_alg)
    norm_ml = _normalize_alg_token(ml_dsa_alg)
    if norm_slh not in ALLOWED_SLH_DSA_ALGS:
        msg = f"{ERR_SUITE_DOWNGRADE_REJECTED}: unsupported SLH-DSA alg {slh_dsa_alg!r}"
        raise ValueError(msg)
    if norm_ml not in ALLOWED_ML_DSA_ALGS:
        msg = f"{ERR_SUITE_DOWNGRADE_REJECTED}: unsupported ML-DSA alg {ml_dsa_alg!r}"
        raise ValueError(msg)

    backend = _resolve_ml_dsa_87_backend(ml_dsa_87_backend)
    if backend is None:
        msg = f"{ERR_ML_DSA_87_BACKEND_UNAVAILABLE}: no ML-DSA-87 backend available"
        raise RuntimeError(msg)

    parent_digest = (
        genesis_hash_for_alg(REQUIRED_DIGEST_ALG)
        if parent_digest_sha384 is None
        else parent_digest_sha384.lower()
    )
    payload_sha384 = hash_bytes(payload, alg=REQUIRED_DIGEST_ALG)
    ts = created_utc or _utc_now_iso()
    signing_msg = _link_signing_message(
        version=ENVELOPE_SCHEMA_VERSION,
        index=index,
        digest_alg=REQUIRED_DIGEST_ALG,
        parent_digest_sha384=parent_digest,
        payload_sha384=payload_sha384,
        nonce=nonce,
        created_utc=ts,
        slh_dsa_alg=norm_slh,
        ml_dsa_alg=norm_ml,
    )
    slh_sig = slh_sign(
        signing_msg,
        slh_secret_key,
        norm_slh,
        deterministic=deterministic,
    )
    ml_sig = backend.sign(signing_msg, ml_dsa_secret_key)

    return DualEnvelopeLink(
        version=ENVELOPE_SCHEMA_VERSION,
        index=index,
        digest_alg=REQUIRED_DIGEST_ALG,
        parent_digest_sha384=parent_digest,
        payload_sha384=payload_sha384,
        nonce=nonce,
        created_utc=ts,
        slh_dsa_alg=norm_slh,
        slh_dsa_key_id=_compute_key_id(slh_public_key),
        slh_dsa_sig_b64=base64.b64encode(slh_sig).decode("ascii"),
        ml_dsa_alg=norm_ml,
        ml_dsa_key_id=_compute_key_id(ml_dsa_public_key),
        ml_dsa_sig_b64=base64.b64encode(ml_sig).decode("ascii"),
    )


def _fail_link(link: DualEnvelopeLink, reason: str) -> VerifiedLinkRecord:
    return VerifiedLinkRecord(
        index=link.index,
        ok=False,
        link_digest_sha384="",
        parent_digest_sha384=link.parent_digest_sha384,
        payload_sha384=link.payload_sha384,
        nonce=link.nonce,
        slh_dsa_alg=link.slh_dsa_alg,
        ml_dsa_alg=link.ml_dsa_alg,
        digest_alg=link.digest_alg,
        rejected_reason=reason,
    )


def verify_dual_envelope_link(
    link: DualEnvelopeLink,
    payload: bytes,
    *,
    expected_parent_digest_sha384: str,
    slh_public_key: bytes,
    ml_dsa_public_key: bytes,
    ml_dsa_87_backend: MlDsa87Backend | None = None,
) -> VerifiedLinkRecord:
    """Verify a single :class:`DualEnvelopeLink` under fail-closed CNSA 2.0 rules."""
    if link.version != ENVELOPE_SCHEMA_VERSION:
        return _fail_link(link, f"{ERR_MALFORMED_LINK}: unsupported version {link.version!r}")

    norm_digest = _normalize_digest_token(link.digest_alg)
    if norm_digest != REQUIRED_DIGEST_ALG:
        return _fail_link(
            link,
            f"{ERR_DIGEST_DOWNGRADE_REJECTED}: required {REQUIRED_DIGEST_ALG}, got {link.digest_alg!r}",
        )

    norm_slh = _normalize_alg_token(link.slh_dsa_alg)
    norm_ml = _normalize_alg_token(link.ml_dsa_alg)
    if norm_slh in LEGACY_DOWNGRADE_SIG_ALGS or norm_slh not in ALLOWED_SLH_DSA_ALGS:
        return _fail_link(
            link,
            f"{ERR_SUITE_DOWNGRADE_REJECTED}: invalid SLH-DSA suite {link.slh_dsa_alg!r}",
        )
    if norm_ml in LEGACY_DOWNGRADE_SIG_ALGS or norm_ml not in ALLOWED_ML_DSA_ALGS:
        return _fail_link(
            link,
            f"{ERR_SUITE_DOWNGRADE_REJECTED}: invalid ML-DSA suite {link.ml_dsa_alg!r}",
        )

    if not link.slh_dsa_sig_b64 or not link.ml_dsa_sig_b64:
        return _fail_link(
            link,
            f"{ERR_MISSING_DUAL_SIGNATURE}: both SLH-DSA and ML-DSA-87 signatures are required",
        )

    if not link.nonce:
        return _fail_link(link, f"{ERR_MALFORMED_LINK}: empty nonce")

    if not is_valid_digest_hex(link.parent_digest_sha384, REQUIRED_DIGEST_ALG) or not hmac.compare_digest(
        link.parent_digest_sha384.lower(), expected_parent_digest_sha384.lower()
    ):
        return _fail_link(
            link,
            f"{ERR_BROKEN_PARENT_LINK}: expected parent {expected_parent_digest_sha384!r}, "
            f"got {link.parent_digest_sha384!r}",
        )

    actual_payload_sha384 = hash_bytes(payload, alg=REQUIRED_DIGEST_ALG)
    if not is_valid_digest_hex(link.payload_sha384, REQUIRED_DIGEST_ALG) or not hmac.compare_digest(
        link.payload_sha384.lower(), actual_payload_sha384.lower()
    ):
        return _fail_link(
            link,
            f"{ERR_PAYLOAD_DIGEST_MISMATCH}: payload SHA-384 does not match envelope",
        )

    expected_slh_kid = _compute_key_id(slh_public_key)
    if not hmac.compare_digest(link.slh_dsa_key_id, expected_slh_kid):
        return _fail_link(link, f"{ERR_KEY_ID_MISMATCH}: SLH-DSA key_id mismatch")

    expected_ml_kid = _compute_key_id(ml_dsa_public_key)
    if not hmac.compare_digest(link.ml_dsa_key_id, expected_ml_kid):
        return _fail_link(link, f"{ERR_KEY_ID_MISMATCH}: ML-DSA-87 key_id mismatch")

    try:
        slh_sig = base64.b64decode(link.slh_dsa_sig_b64.encode("ascii"), validate=True)
        ml_sig = base64.b64decode(link.ml_dsa_sig_b64.encode("ascii"), validate=True)
    except ValueError:
        return _fail_link(link, f"{ERR_MALFORMED_LINK}: invalid base64 signature")

    backend = _resolve_ml_dsa_87_backend(ml_dsa_87_backend)
    if backend is None:
        return _fail_link(
            link,
            f"{ERR_ML_DSA_87_BACKEND_UNAVAILABLE}: no ML-DSA-87 backend available for verification",
        )

    signing_msg = _link_signing_message(
        version=link.version,
        index=link.index,
        digest_alg=norm_digest,
        parent_digest_sha384=link.parent_digest_sha384.lower(),
        payload_sha384=link.payload_sha384.lower(),
        nonce=link.nonce,
        created_utc=link.created_utc,
        slh_dsa_alg=norm_slh,
        ml_dsa_alg=norm_ml,
    )

    if not slh_verify(signing_msg, slh_sig, slh_public_key, norm_slh):
        return _fail_link(link, f"{ERR_SLH_DSA_SIGNATURE_INVALID}: SLH-DSA verification failed")

    if not backend.verify(signing_msg, ml_sig, ml_dsa_public_key):
        return _fail_link(
            link,
            f"{ERR_ML_DSA_87_SIGNATURE_INVALID}: ML-DSA-87 verification failed",
        )

    link_digest = compute_link_digest_sha384(link)
    return VerifiedLinkRecord(
        index=link.index,
        ok=True,
        link_digest_sha384=link_digest,
        parent_digest_sha384=link.parent_digest_sha384.lower(),
        payload_sha384=actual_payload_sha384,
        nonce=link.nonce,
        slh_dsa_alg=norm_slh,
        ml_dsa_alg=norm_ml,
        digest_alg=norm_digest,
        rejected_reason="",
    )


def verify_dual_envelope_chain(
    links: Sequence[DualEnvelopeLink],
    payloads: Sequence[bytes],
    *,
    slh_public_key: bytes,
    ml_dsa_public_key: bytes,
    ml_dsa_87_backend: MlDsa87Backend | None = None,
) -> DualEnvelopeChainReceipt:
    """Verify an entire CNSA 2.0 dual-envelope chain from genesis to tip."""
    if not links or not payloads:
        return DualEnvelopeChainReceipt(
            ok=False,
            verified_links=0,
            rejected_reason=f"{ERR_EMPTY_CHAIN}: dual-envelope chain must be non-empty",
            chain_digest_sha384="",
            link_records=(),
        )
    if len(links) != len(payloads):
        return DualEnvelopeChainReceipt(
            ok=False,
            verified_links=0,
            rejected_reason=(
                f"{ERR_MALFORMED_LINK}: link count ({len(links)}) != payload count ({len(payloads)})"
            ),
            chain_digest_sha384="",
            link_records=(),
        )

    expected_parent = genesis_hash_for_alg(REQUIRED_DIGEST_ALG)
    seen_nonces: set[str] = set()
    records: list[VerifiedLinkRecord] = []
    link_digests: list[str] = []

    for expected_idx, (link, payload) in enumerate(zip(links, payloads)):
        if link.index != expected_idx:
            return DualEnvelopeChainReceipt(
                ok=False,
                verified_links=len(records),
                rejected_reason=(
                    f"{ERR_MALFORMED_LINK}: expected index {expected_idx}, got {link.index}"
                ),
                chain_digest_sha384="",
                link_records=tuple(records),
            )
        if link.nonce in seen_nonces:
            return DualEnvelopeChainReceipt(
                ok=False,
                verified_links=len(records),
                rejected_reason=(
                    f"{ERR_REPLAY_NONCE_COLLISION}: duplicate nonce {link.nonce!r} at index {link.index}"
                ),
                chain_digest_sha384="",
                link_records=tuple(records),
            )

        rec = verify_dual_envelope_link(
            link,
            payload,
            expected_parent_digest_sha384=expected_parent,
            slh_public_key=slh_public_key,
            ml_dsa_public_key=ml_dsa_public_key,
            ml_dsa_87_backend=ml_dsa_87_backend,
        )
        records.append(rec)
        if not rec.ok:
            return DualEnvelopeChainReceipt(
                ok=False,
                verified_links=len(records) - 1,
                rejected_reason=rec.rejected_reason,
                chain_digest_sha384="",
                link_records=tuple(records),
            )

        seen_nonces.add(link.nonce)
        link_digests.append(rec.link_digest_sha384)
        expected_parent = rec.link_digest_sha384

    return DualEnvelopeChainReceipt(
        ok=True,
        verified_links=len(records),
        rejected_reason="",
        chain_digest_sha384=compute_chain_digest_sha384(link_digests),
        link_records=tuple(records),
    )
