"""Offline-verifiable Merkle proof bundle builder & integrity checker.

Builds deterministic, canonically ordered RFC 6962 Merkle proof bundles for
SmartScript provenance receipts and verifies every inclusion proof, leaf hash,
Merkle root, privacy rail constraint, and bundle digest completely offline.

Pure Python 3.10+ standard library only; ``python -I`` safe; zero network.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from fractalpus.jev_receipts import ReceiptPrivacyError
from fractalpus.merkle_provenance.ledger import (
    SCHEMA_VERSION,
    InclusionProof,
    canonical_json_bytes,
    compute_merkle_root,
    hash_leaf,
    hash_node,
    largest_power_of_two_less_than,
    scan_hard_privacy_rail,
)
from fractalpus.merkle_provenance.pqc_attestation_verifier import (
    AttestationBundle,
    AttestationVerificationResult,
    verify_offline_attestation_bundle,
)
from fractalpus.security.cnsa2_digest import (
    DEFAULT_DIGEST_ALG,
    empty_tree_root_for_alg,
    hash_bytes,
    infer_digest_alg_from_hex,
    is_legacy_digest,
    is_valid_digest_hex,
    normalize_digest_alg,
)

PROOF_BUNDLE_SCHEMA_VERSION: str = SCHEMA_VERSION

__all__ = [
    "PROOF_BUNDLE_SCHEMA_VERSION",
    "ProofBundleAttestationResult",
    "ProofBundleVerificationResult",
    "SmartScriptProofBundle",
    "build_proof_bundle",
    "verify_proof_bundle",
    "verify_proof_bundle_integrity",
    "verify_proof_bundle_with_attestation",
]


def _is_sha256_hex(value: Any) -> bool:
    """Return True iff *value* is a 64-character hexadecimal string."""
    if not isinstance(value, str) or len(value) != 64:
        return False
    try:
        bytes.fromhex(value)
    except ValueError:
        return False
    return True


def _require_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string, got {type(value).__name__}")
    return value


def _require_nonneg_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field_name} must be an integer, got {type(value).__name__}")
    if value < 0:
        raise ValueError(f"{field_name} must be non-negative, got {value}")
    return value


def _require_digest_hex(value: Any, field_name: str, digest_alg: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string, got {type(value).__name__}")
    if not is_valid_digest_hex(value, alg=digest_alg):
        raise ValueError(f"{field_name} must be valid {digest_alg} hexadecimal")
    return value


def _build_inclusion_siblings(
    leaf_hashes: Sequence[str],
    index: int,
    *,
    digest_alg: str = DEFAULT_DIGEST_ALG,
) -> list[tuple[str, str]]:
    """Build RFC 6962 bottom-up (side, sibling_hash) pairs for *index*."""
    n = len(leaf_hashes)
    if n <= 1:
        return []
    k = largest_power_of_two_less_than(n)
    if index < k:
        siblings = _build_inclusion_siblings(
            leaf_hashes[:k], index, digest_alg=digest_alg
        )
        right_root = compute_merkle_root(leaf_hashes[k:], digest_alg=digest_alg)
        siblings.append(("right", right_root))
        return siblings
    siblings = _build_inclusion_siblings(
        leaf_hashes[k:], index - k, digest_alg=digest_alg
    )
    left_root = compute_merkle_root(leaf_hashes[:k], digest_alg=digest_alg)
    siblings.append(("left", left_root))
    return siblings


def _compute_bundle_body(
    *,
    schema_version: str,
    receipt_ids: tuple[str, ...],
    receipts: dict[str, dict[str, Any]],
    leaf_hashes: dict[str, str],
    inclusion_proofs: dict[str, InclusionProof],
    tree_size: int,
    merkle_root: str,
    digest_alg: str = DEFAULT_DIGEST_ALG,
    include_digest_alg: bool = True,
) -> dict[str, Any]:
    """Return canonical pre-digest bundle body dict."""
    body: dict[str, Any] = {
        "schema_version": schema_version,
        "receipt_ids": list(receipt_ids),
        "receipts": {rid: receipts[rid] for rid in receipt_ids},
        "leaf_hashes": {rid: leaf_hashes[rid] for rid in receipt_ids},
        "inclusion_proofs": {
            rid: inclusion_proofs[rid].to_dict() for rid in receipt_ids
        },
        "tree_size": tree_size,
        "merkle_root": merkle_root,
    }
    if include_digest_alg:
        body["digest_alg"] = digest_alg
    return body


def _compute_bundle_digest(
    body: Mapping[str, Any], *, digest_alg: str = DEFAULT_DIGEST_ALG
) -> str:
    """Compute hex digest of canonical JSON bytes for *body*."""
    return hash_bytes(canonical_json_bytes(body), alg=digest_alg)


@dataclass(frozen=True)
class ProofBundleVerificationResult:
    """Outcome of offline Merkle proof bundle verification."""

    valid: bool
    reason: str
    receipt_count: int = 0
    merkle_root: str = field(
        default_factory=lambda: empty_tree_root_for_alg(DEFAULT_DIGEST_ALG)
    )
    bundle_digest: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize verification result to a plain JSON-friendly dict."""
        return {
            "valid": self.valid,
            "reason": self.reason,
            "receipt_count": self.receipt_count,
            "merkle_root": self.merkle_root,
            "bundle_digest": self.bundle_digest,
            "details": dict(self.details),
        }


@dataclass(frozen=True)
class SmartScriptProofBundle:
    """Immutable, canonically ordered RFC 6962 proof bundle for SmartScript receipts."""

    schema_version: str
    receipt_ids: tuple[str, ...]
    receipts: dict[str, dict[str, Any]]
    leaf_hashes: dict[str, str]
    inclusion_proofs: dict[str, InclusionProof]
    tree_size: int
    merkle_root: str
    bundle_digest: str
    digest_alg: str = DEFAULT_DIGEST_ALG

    def to_dict(self) -> dict[str, Any]:
        """Return canonical dict representation including ``bundle_digest``."""
        body = _compute_bundle_body(
            schema_version=self.schema_version,
            receipt_ids=self.receipt_ids,
            receipts=self.receipts,
            leaf_hashes=self.leaf_hashes,
            inclusion_proofs=self.inclusion_proofs,
            tree_size=self.tree_size,
            merkle_root=self.merkle_root,
            digest_alg=self.digest_alg,
        )
        body["bundle_digest"] = self.bundle_digest
        return body

    def to_json(self) -> str:
        """Serialize bundle to deterministic canonical UTF-8 JSON string."""
        return canonical_json_bytes(self.to_dict()).decode("utf-8")

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SmartScriptProofBundle:
        """Parse and structurally validate a mapping into a ``SmartScriptProofBundle``."""
        if not isinstance(data, Mapping):
            raise TypeError(
                f"Expected mapping for SmartScriptProofBundle, got {type(data).__name__}"
            )
        schema_version = _require_str(data["schema_version"], "schema_version")

        raw_alg = data.get("digest_alg")
        if raw_alg is not None:
            digest_alg = normalize_digest_alg(str(raw_alg))
        else:
            raw_root = data.get("merkle_root")
            if isinstance(raw_root, str) and is_valid_digest_hex(raw_root):
                digest_alg = infer_digest_alg_from_hex(raw_root)
            else:
                digest_alg = "sha256"

        raw_ids = data["receipt_ids"]
        if not isinstance(raw_ids, (list, tuple)):
            raise TypeError(
                f"receipt_ids must be a list or tuple, got {type(raw_ids).__name__}"
            )
        receipt_ids = tuple(_require_str(rid, f"receipt_ids[{idx}]") for idx, rid in enumerate(raw_ids))

        raw_receipts = data["receipts"]
        if not isinstance(raw_receipts, Mapping):
            raise TypeError(
                f"receipts must be a mapping, got {type(raw_receipts).__name__}"
            )
        receipts: dict[str, dict[str, Any]] = {}
        for k, v in raw_receipts.items():
            key_str = _require_str(k, "receipts key")
            if not isinstance(v, Mapping):
                raise TypeError(
                    f"receipts[{key_str!r}] must be a mapping, got {type(v).__name__}"
                )
            receipts[key_str] = dict(v)

        raw_leaves = data["leaf_hashes"]
        if not isinstance(raw_leaves, Mapping):
            raise TypeError(
                f"leaf_hashes must be a mapping, got {type(raw_leaves).__name__}"
            )
        leaf_hashes: dict[str, str] = {}
        for k, v in raw_leaves.items():
            key_str = _require_str(k, "leaf_hashes key")
            leaf_hashes[key_str] = _require_digest_hex(
                v, f"leaf_hashes[{key_str!r}]", digest_alg
            )

        raw_proofs = data["inclusion_proofs"]
        if not isinstance(raw_proofs, Mapping):
            raise TypeError(
                f"inclusion_proofs must be a mapping, got {type(raw_proofs).__name__}"
            )
        inclusion_proofs: dict[str, InclusionProof] = {}
        for k, v in raw_proofs.items():
            key_str = _require_str(k, "inclusion_proofs key")
            if isinstance(v, InclusionProof):
                inclusion_proofs[key_str] = v
            else:
                inclusion_proofs[key_str] = InclusionProof.from_dict(v)

        tree_size = _require_nonneg_int(data["tree_size"], "tree_size")
        merkle_root = _require_digest_hex(data["merkle_root"], "merkle_root", digest_alg)
        bundle_digest = _require_digest_hex(
            data["bundle_digest"], "bundle_digest", digest_alg
        )

        return cls(
            schema_version=schema_version,
            receipt_ids=receipt_ids,
            receipts=receipts,
            leaf_hashes=leaf_hashes,
            inclusion_proofs=inclusion_proofs,
            tree_size=tree_size,
            merkle_root=merkle_root,
            bundle_digest=bundle_digest,
            digest_alg=digest_alg,
        )

    @classmethod
    def from_json(cls, raw: str | bytes) -> SmartScriptProofBundle:
        """Deserialize a canonical JSON string or UTF-8 bytes into a bundle."""
        if not isinstance(raw, (str, bytes)):
            raise TypeError(f"Expected str or bytes, got {type(raw).__name__}")
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        parsed = json.loads(text)
        if not isinstance(parsed, Mapping):
            raise TypeError("JSON root must be an object")
        return cls.from_dict(parsed)


def build_proof_bundle(
    receipts: Mapping[str, Mapping[str, Any]],
    *,
    digest_alg: str = DEFAULT_DIGEST_ALG,
) -> SmartScriptProofBundle:
    """Build a fail-closed, canonically ordered RFC 6962 proof bundle.

    Raises:
        ValueError: If *receipts* is not a mapping, is empty, or contains blank/non-str IDs.
        TypeError: If any receipt payload is not a mapping.
        ReceiptPrivacyError: If any receipt ID or payload violates the Hard Privacy Rail.
    """
    alg = normalize_digest_alg(digest_alg)
    if not isinstance(receipts, Mapping):
        raise TypeError(
            f"receipts must be a non-empty mapping, got {type(receipts).__name__}"
        )
    if not receipts:
        raise ValueError("receipts must not be empty")

    validated_receipts: dict[str, dict[str, Any]] = {}
    for rid, payload in receipts.items():
        if not isinstance(rid, str) or not rid.strip():
            raise ValueError(f"receipt ID must be a non-empty string, got {rid!r}")
        if not isinstance(payload, Mapping):
            raise TypeError(
                f"receipt payload for {rid!r} must be a mapping, got {type(payload).__name__}"
            )
        id_violations = scan_hard_privacy_rail(rid)
        if id_violations:
            raise ReceiptPrivacyError("; ".join(id_violations))
        payload_dict = dict(payload)
        payload_violations = scan_hard_privacy_rail(payload_dict)
        if payload_violations:
            raise ReceiptPrivacyError("; ".join(payload_violations))
        validated_receipts[rid] = payload_dict

    receipt_ids = tuple(sorted(validated_receipts.keys()))
    leaf_hashes: dict[str, str] = {}
    ordered_hashes: list[str] = []
    for rid in receipt_ids:
        lh = hash_leaf(
            {"receipt_id": rid, "payload": validated_receipts[rid]}, digest_alg=alg
        )
        leaf_hashes[rid] = lh
        ordered_hashes.append(lh)

    tree_size = len(receipt_ids)
    merkle_root = compute_merkle_root(ordered_hashes, digest_alg=alg)
    inclusion_proofs: dict[str, InclusionProof] = {}
    for idx, rid in enumerate(receipt_ids):
        siblings = tuple(_build_inclusion_siblings(ordered_hashes, idx, digest_alg=alg))
        inclusion_proofs[rid] = InclusionProof(
            seq=idx,
            tree_size=tree_size,
            leaf_hash=leaf_hashes[rid],
            merkle_root=merkle_root,
            siblings=siblings,
            digest_alg=alg,
        )

    body = _compute_bundle_body(
        schema_version=PROOF_BUNDLE_SCHEMA_VERSION,
        receipt_ids=receipt_ids,
        receipts=validated_receipts,
        leaf_hashes=leaf_hashes,
        inclusion_proofs=inclusion_proofs,
        tree_size=tree_size,
        merkle_root=merkle_root,
        digest_alg=alg,
    )
    bundle_digest = _compute_bundle_digest(body, digest_alg=alg)

    return SmartScriptProofBundle(
        schema_version=PROOF_BUNDLE_SCHEMA_VERSION,
        receipt_ids=receipt_ids,
        receipts={rid: validated_receipts[rid] for rid in receipt_ids},
        leaf_hashes=leaf_hashes,
        inclusion_proofs=inclusion_proofs,
        tree_size=tree_size,
        merkle_root=merkle_root,
        bundle_digest=bundle_digest,
        digest_alg=alg,
    )


def _verify_inclusion_proof_walk(
    proof: InclusionProof,
    expected_seq: int,
    expected_tree_size: int,
    expected_leaf_hash: str,
    expected_merkle_root: str,
    *,
    digest_alg: str = DEFAULT_DIGEST_ALG,
) -> str | None:
    """Return an error reason string if *proof* is invalid, else None."""
    if proof.seq != expected_seq:
        return f"inclusion proof seq mismatch: expected {expected_seq}, got {proof.seq}"
    if proof.tree_size != expected_tree_size:
        return (
            f"inclusion proof tree_size mismatch: expected {expected_tree_size}, "
            f"got {proof.tree_size}"
        )
    if proof.leaf_hash != expected_leaf_hash:
        return "inclusion proof leaf_hash mismatch"
    if proof.merkle_root != expected_merkle_root:
        return "inclusion proof merkle_root mismatch"

    if expected_tree_size == 1 and proof.siblings:
        return "inclusion proof must have no siblings when tree_size == 1"
    if expected_tree_size > 1 and not proof.siblings:
        return "inclusion proof must have siblings when tree_size > 1"

    current = expected_leaf_hash
    for side, sibling_hash in proof.siblings:
        if side not in ("left", "right"):
            return f"invalid inclusion proof sibling side: {side!r}"
        if not is_valid_digest_hex(sibling_hash, alg=digest_alg):
            return "invalid inclusion proof sibling hash"
        if side == "left":
            current = hash_node(sibling_hash, current, digest_alg=digest_alg)
        else:
            current = hash_node(current, sibling_hash, digest_alg=digest_alg)

    if current != expected_merkle_root:
        return "inclusion proof sibling walk does not match merkle_root"
    return None


def verify_proof_bundle(
    bundle: SmartScriptProofBundle | Mapping[str, Any],
) -> ProofBundleVerificationResult:
    """Offline, fail-closed integrity and Merkle proof verification.

    Never raises on untrusted/malformed bundle mappings; always returns a
    ``ProofBundleVerificationResult`` with ``valid=False`` and a reason.
    """
    if isinstance(bundle, SmartScriptProofBundle):
        parsed = bundle
    elif isinstance(bundle, Mapping):
        try:
            parsed = SmartScriptProofBundle.from_dict(bundle)
        except (KeyError, TypeError, ValueError) as exc:
            return ProofBundleVerificationResult(
                valid=False,
                reason=f"invalid bundle structure: {exc}",
            )
    else:
        return ProofBundleVerificationResult(
            valid=False,
            reason=f"bundle must be SmartScriptProofBundle or mapping, got {type(bundle).__name__}",
        )

    if parsed.schema_version != PROOF_BUNDLE_SCHEMA_VERSION:
        return ProofBundleVerificationResult(
            valid=False,
            reason=(
                f"unsupported schema_version: expected {PROOF_BUNDLE_SCHEMA_VERSION!r}, "
                f"got {parsed.schema_version!r}"
            ),
            receipt_count=len(parsed.receipt_ids),
            merkle_root=parsed.merkle_root,
            bundle_digest=parsed.bundle_digest,
        )

    receipt_ids = parsed.receipt_ids
    if not receipt_ids:
        return ProofBundleVerificationResult(
            valid=False,
            reason="receipt_ids must not be empty",
            receipt_count=0,
            merkle_root=parsed.merkle_root,
            bundle_digest=parsed.bundle_digest,
        )

    if any(not isinstance(rid, str) or not rid.strip() for rid in receipt_ids):
        return ProofBundleVerificationResult(
            valid=False,
            reason="receipt_ids must contain only non-empty strings",
            receipt_count=len(receipt_ids),
            merkle_root=parsed.merkle_root,
            bundle_digest=parsed.bundle_digest,
        )

    if list(receipt_ids) != sorted(set(receipt_ids)):
        return ProofBundleVerificationResult(
            valid=False,
            reason="receipt_ids must be unique and strictly sorted lexicographically",
            receipt_count=len(receipt_ids),
            merkle_root=parsed.merkle_root,
            bundle_digest=parsed.bundle_digest,
        )

    tree_size = len(receipt_ids)
    if parsed.tree_size != tree_size:
        return ProofBundleVerificationResult(
            valid=False,
            reason=f"tree_size mismatch: expected {tree_size}, got {parsed.tree_size}",
            receipt_count=tree_size,
            merkle_root=parsed.merkle_root,
            bundle_digest=parsed.bundle_digest,
        )

    id_set = set(receipt_ids)
    if set(parsed.receipts.keys()) != id_set:
        return ProofBundleVerificationResult(
            valid=False,
            reason="receipts keys do not match receipt_ids",
            receipt_count=tree_size,
            merkle_root=parsed.merkle_root,
            bundle_digest=parsed.bundle_digest,
        )
    if set(parsed.leaf_hashes.keys()) != id_set:
        return ProofBundleVerificationResult(
            valid=False,
            reason="leaf_hashes keys do not match receipt_ids",
            receipt_count=tree_size,
            merkle_root=parsed.merkle_root,
            bundle_digest=parsed.bundle_digest,
        )
    if set(parsed.inclusion_proofs.keys()) != id_set:
        return ProofBundleVerificationResult(
            valid=False,
            reason="inclusion_proofs keys do not match receipt_ids",
            receipt_count=tree_size,
            merkle_root=parsed.merkle_root,
            bundle_digest=parsed.bundle_digest,
        )

    alg = parsed.digest_alg
    recomputed_leaves: list[str] = []
    for rid in receipt_ids:
        id_violations = scan_hard_privacy_rail(rid)
        if id_violations:
            return ProofBundleVerificationResult(
                valid=False,
                reason=f"privacy rail violation in receipt ID {rid!r}",
                receipt_count=tree_size,
                merkle_root=parsed.merkle_root,
                bundle_digest=parsed.bundle_digest,
                details={"violations": list(id_violations)},
            )
        payload = parsed.receipts[rid]
        payload_violations = scan_hard_privacy_rail(payload)
        if payload_violations:
            return ProofBundleVerificationResult(
                valid=False,
                reason=f"privacy rail violation in receipt payload {rid!r}",
                receipt_count=tree_size,
                merkle_root=parsed.merkle_root,
                bundle_digest=parsed.bundle_digest,
                details={"violations": list(payload_violations)},
            )
        expected_leaf = hash_leaf({"receipt_id": rid, "payload": payload}, digest_alg=alg)
        if parsed.leaf_hashes[rid] != expected_leaf:
            return ProofBundleVerificationResult(
                valid=False,
                reason=f"leaf_hash mismatch for receipt {rid!r}",
                receipt_count=tree_size,
                merkle_root=parsed.merkle_root,
                bundle_digest=parsed.bundle_digest,
            )
        recomputed_leaves.append(expected_leaf)

    recomputed_root = compute_merkle_root(recomputed_leaves, digest_alg=alg)
    if parsed.merkle_root != recomputed_root:
        return ProofBundleVerificationResult(
            valid=False,
            reason="merkle_root mismatch",
            receipt_count=tree_size,
            merkle_root=parsed.merkle_root,
            bundle_digest=parsed.bundle_digest,
        )

    for idx, rid in enumerate(receipt_ids):
        err = _verify_inclusion_proof_walk(
            parsed.inclusion_proofs[rid],
            expected_seq=idx,
            expected_tree_size=tree_size,
            expected_leaf_hash=recomputed_leaves[idx],
            expected_merkle_root=recomputed_root,
            digest_alg=alg,
        )
        if err is not None:
            return ProofBundleVerificationResult(
                valid=False,
                reason=f"receipt {rid!r}: {err}",
                receipt_count=tree_size,
                merkle_root=parsed.merkle_root,
                bundle_digest=parsed.bundle_digest,
            )

    body = _compute_bundle_body(
        schema_version=parsed.schema_version,
        receipt_ids=receipt_ids,
        receipts=parsed.receipts,
        leaf_hashes=parsed.leaf_hashes,
        inclusion_proofs=parsed.inclusion_proofs,
        tree_size=parsed.tree_size,
        merkle_root=parsed.merkle_root,
        digest_alg=alg,
    )
    recomputed_digest = _compute_bundle_digest(body, digest_alg=alg)
    if parsed.bundle_digest != recomputed_digest:
        return ProofBundleVerificationResult(
            valid=False,
            reason="bundle_digest mismatch",
            receipt_count=tree_size,
            merkle_root=parsed.merkle_root,
            bundle_digest=parsed.bundle_digest,
        )

    return ProofBundleVerificationResult(
        valid=True,
        reason="ok",
        receipt_count=tree_size,
        merkle_root=recomputed_root,
        bundle_digest=recomputed_digest,
        details={
            "digest_alg": alg,
            "legacy_digest": is_legacy_digest(alg),
        },
    )


def verify_proof_bundle_integrity(
    bundle: SmartScriptProofBundle | Mapping[str, Any],
) -> bool:
    """Return True iff *bundle* passes full offline Merkle proof verification."""
    return verify_proof_bundle(bundle).valid


@dataclass(frozen=True)
class ProofBundleAttestationResult:
    """Combined outcome of Merkle proof bundle and PQC attestation verification."""

    valid: bool
    proof_result: ProofBundleVerificationResult
    attestation_result: AttestationVerificationResult
    reason: str = "ok"

    def to_dict(self) -> dict[str, Any]:
        """Serialize combined verification result to a plain JSON-friendly dict."""
        return {
            "valid": self.valid,
            "reason": self.reason,
            "proof_result": self.proof_result.to_dict(),
            "attestation_result": self.attestation_result.to_dict(),
        }


def verify_proof_bundle_with_attestation(
    bundle: SmartScriptProofBundle | Mapping[str, Any],
    attestation: AttestationBundle | Mapping[str, Any] | str | bytes,
    *,
    public_key: bytes | None = None,
    subject_payloads: Mapping[str, bytes] | None = None,
    component_payloads: Mapping[str, bytes] | None = None,
    pqc_strict: bool = True,
) -> ProofBundleAttestationResult:
    """Verify both an offline Merkle proof bundle and its PQC attestation bundle."""
    proof_result = verify_proof_bundle(bundle)
    attestation_result = verify_offline_attestation_bundle(
        attestation,
        public_key=public_key,
        subject_payloads=subject_payloads,
        component_payloads=component_payloads,
        pqc_strict=pqc_strict,
    )
    if not proof_result.valid:
        return ProofBundleAttestationResult(
            valid=False,
            proof_result=proof_result,
            attestation_result=attestation_result,
            reason=f"proof bundle invalid: {proof_result.reason}",
        )
    if not attestation_result.valid:
        joined = ", ".join(attestation_result.reason_codes) or "unknown"
        return ProofBundleAttestationResult(
            valid=False,
            proof_result=proof_result,
            attestation_result=attestation_result,
            reason=f"attestation invalid: {joined}",
        )
    return ProofBundleAttestationResult(
        valid=True,
        proof_result=proof_result,
        attestation_result=attestation_result,
        reason="ok",
    )
