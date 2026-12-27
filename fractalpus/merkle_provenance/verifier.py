"""Pure Offline Zero-Trust Verifier for the Action-Provenance Merkle Ledger.

Zero network calls, zero API keys required. Verifies inclusion proofs,
consistency proofs, full JSONL ledgers, and SLSA-for-Agents provenance bundles
in sub-100ms for hundreds/thousands of entries.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
from typing import Any

from fractalpus.merkle_provenance.ledger import (
    EMPTY_TREE_ROOT,
    GENESIS_HASH,
    SCHEMA_VERSION,
    SLSA_PREDICATE_TYPE,
    ConsistencyProof,
    InclusionProof,
    LedgerEntry,
    ReleaseMerkleBundle,
    compute_entry_hash,
    compute_merkle_root,
    hash_leaf,
    hash_node,
    record_provenance_decision,
    scan_hard_privacy_rail,
)


@dataclass(frozen=True)
class VerificationResult:
    """Result of verifying a proof or SLSA provenance bundle."""

    valid: bool
    reason: str
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class LedgerAuditResult:
    """Result of auditing an entire JSONL action-provenance ledger."""

    valid: bool
    entry_count: int
    merkle_root: str
    failure_seq: int | None = None
    reason: str = "ok"
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _is_valid_sha256_hex(value: Any) -> bool:
    if not isinstance(value, str) or len(value) != 64:
        return False
    try:
        bytes.fromhex(value)
        return True
    except ValueError:
        return False


def verify_inclusion_proof(proof: InclusionProof) -> VerificationResult:
    """Verify an RFC 6962 O(log N) Merkle inclusion proof offline."""
    if proof.tree_size <= 0:
        return VerificationResult(
            valid=False,
            reason="tree_size must be positive",
            details={"tree_size": proof.tree_size},
        )
    if proof.seq < 0 or proof.seq >= proof.tree_size:
        return VerificationResult(
            valid=False,
            reason="seq out of bounds for tree_size",
            details={"seq": proof.seq, "tree_size": proof.tree_size},
        )
    if not _is_valid_sha256_hex(proof.leaf_hash) or not _is_valid_sha256_hex(
        proof.merkle_root
    ):
        return VerificationResult(
            valid=False,
            reason="invalid hex digest in proof",
            details={"seq": proof.seq},
        )

    current = proof.leaf_hash
    for idx, (side, sibling_hex) in enumerate(proof.siblings):
        if not _is_valid_sha256_hex(sibling_hex):
            return VerificationResult(
                valid=False,
                reason=f"invalid sibling hex digest at step {idx}",
                details={"step": idx},
            )
        if side == "right":
            current = hash_node(current, sibling_hex)
        elif side == "left":
            current = hash_node(sibling_hex, current)
        else:
            return VerificationResult(
                valid=False,
                reason=f"invalid sibling side {side!r} at step {idx}",
                details={"step": idx, "side": side},
            )

    if current != proof.merkle_root:
        return VerificationResult(
            valid=False,
            reason="recomputed Merkle root does not match expected merkle_root",
            details={
                "seq": proof.seq,
                "expected_root": proof.merkle_root,
                "computed_root": current,
            },
        )
    return VerificationResult(
        valid=True,
        reason="ok",
        details={
            "seq": proof.seq,
            "tree_size": proof.tree_size,
            "merkle_root": current,
            "proof_length": len(proof.siblings),
        },
    )


def verify_consistency_proof(
    old_root: str, new_root: str, proof: ConsistencyProof
) -> VerificationResult:
    """Verify an RFC 6962 §2.1.2 consistency proof between two checkpoints."""
    first = proof.old_size
    second = proof.new_size

    if first < 0 or second < 0 or first > second:
        return VerificationResult(
            valid=False,
            reason="invalid tree sizes: require 0 <= old_size <= new_size",
            details={"old_size": first, "new_size": second},
        )
    if not _is_valid_sha256_hex(old_root) or not _is_valid_sha256_hex(new_root):
        return VerificationResult(
            valid=False,
            reason="invalid hex digest for old_root or new_root",
        )
    if proof.old_root != old_root or proof.new_root != new_root:
        return VerificationResult(
            valid=False,
            reason="proof root metadata does not match supplied checkpoint roots",
        )

    if first == 0:
        if old_root != EMPTY_TREE_ROOT:
            return VerificationResult(
                valid=False,
                reason="old_size is 0 but old_root is not EMPTY_TREE_ROOT",
            )
        if proof.proof_hashes:
            return VerificationResult(
                valid=False,
                reason="non-empty proof_hashes for old_size == 0",
            )
        return VerificationResult(valid=True, reason="ok")

    if first == second:
        if old_root != new_root:
            return VerificationResult(
                valid=False,
                reason="old_size == new_size but old_root != new_root",
            )
        if proof.proof_hashes:
            return VerificationResult(
                valid=False,
                reason="non-empty proof_hashes for old_size == new_size",
            )
        return VerificationResult(valid=True, reason="ok")

    if not proof.proof_hashes:
        return VerificationResult(
            valid=False,
            reason="empty consistency proof for strictly growing tree",
        )
    for idx, h in enumerate(proof.proof_hashes):
        if not _is_valid_sha256_hex(h):
            return VerificationResult(
                valid=False,
                reason=f"invalid hex digest in consistency proof at index {idx}",
            )

    # RFC 9162 §2.1.4.2 / RFC 6962 consistency verification algorithm
    proof_list = list(proof.proof_hashes)
    if (first & (first - 1)) == 0:
        # first is an exact power of 2: prepend old_root
        proof_list.insert(0, old_root)

    fn = first - 1
    sn = second - 1
    while fn & 1:
        fn >>= 1
        sn >>= 1

    fr = proof_list[0]
    sr = proof_list[0]

    for c in proof_list[1:]:
        if sn == 0:
            return VerificationResult(
                valid=False,
                reason="consistency proof has trailing unused hashes",
            )
        if (fn & 1) or (fn == sn):
            fr = hash_node(c, fr)
            sr = hash_node(c, sr)
            while fn != 0 and (fn & 1) == 0:
                fn >>= 1
                sn >>= 1
        else:
            sr = hash_node(sr, c)
        fn >>= 1
        sn >>= 1

    if sn != 0:
        return VerificationResult(
            valid=False,
            reason="consistency proof ended before reaching root",
        )
    if fr != old_root:
        return VerificationResult(
            valid=False,
            reason="recomputed old_root does not match expected old_root",
            details={"expected_old_root": old_root, "computed_old_root": fr},
        )
    if sr != new_root:
        return VerificationResult(
            valid=False,
            reason="recomputed new_root does not match expected new_root",
            details={"expected_new_root": new_root, "computed_new_root": sr},
        )

    return VerificationResult(
        valid=True,
        reason="ok",
        details={
            "old_size": first,
            "new_size": second,
            "old_root": fr,
            "new_root": sr,
        },
    )


def verify_ledger_file(ledger_path: Path | str) -> LedgerAuditResult:
    """Scan and cryptographically verify an entire JSONL provenance ledger."""
    path = Path(ledger_path)
    if not path.exists():
        return LedgerAuditResult(
            valid=False,
            entry_count=0,
            merkle_root=EMPTY_TREE_ROOT,
            failure_seq=None,
            reason=f"ledger file not found: {path}",
        )

    raw_text = path.read_text(encoding="utf-8")
    lines = [ln for ln in raw_text.splitlines() if ln.strip()]
    if not lines:
        return LedgerAuditResult(
            valid=True,
            entry_count=0,
            merkle_root=EMPTY_TREE_ROOT,
            failure_seq=None,
            reason="ok (empty ledger)",
        )

    prev_entry_hash = GENESIS_HASH
    leaf_hashes: list[str] = []

    for expected_seq, line in enumerate(lines):
        try:
            obj = json.loads(line)
            entry = LedgerEntry.from_dict(obj)
        except Exception as exc:
            return LedgerAuditResult(
                valid=False,
                entry_count=expected_seq,
                merkle_root=compute_merkle_root(leaf_hashes),
                failure_seq=expected_seq,
                reason=f"corrupt JSONL entry at seq {expected_seq}: {exc}",
            )

        if entry.seq != expected_seq:
            return LedgerAuditResult(
                valid=False,
                entry_count=expected_seq,
                merkle_root=compute_merkle_root(leaf_hashes),
                failure_seq=expected_seq,
                reason=f"non-monotonic seq: expected {expected_seq}, got {entry.seq}",
            )

        if entry.prev_entry_hash != prev_entry_hash:
            return LedgerAuditResult(
                valid=False,
                entry_count=expected_seq,
                merkle_root=compute_merkle_root(leaf_hashes),
                failure_seq=expected_seq,
                reason=(
                    f"hash-chain break at seq {expected_seq}: "
                    f"expected prev_entry_hash {prev_entry_hash}, got {entry.prev_entry_hash}"
                ),
            )

        recomputed_leaf = hash_leaf(entry.core_dict())
        if recomputed_leaf != entry.leaf_hash:
            return LedgerAuditResult(
                valid=False,
                entry_count=expected_seq,
                merkle_root=compute_merkle_root(leaf_hashes),
                failure_seq=expected_seq,
                reason=f"leaf_hash mismatch (tampered entry) at seq {expected_seq}",
                details={
                    "expected_leaf_hash": recomputed_leaf,
                    "stored_leaf_hash": entry.leaf_hash,
                },
            )

        recomputed_entry_hash = compute_entry_hash(prev_entry_hash, recomputed_leaf)
        if recomputed_entry_hash != entry.entry_hash:
            return LedgerAuditResult(
                valid=False,
                entry_count=expected_seq,
                merkle_root=compute_merkle_root(leaf_hashes),
                failure_seq=expected_seq,
                reason=f"entry_hash mismatch at seq {expected_seq}",
            )

        leaf_hashes.append(recomputed_leaf)
        prev_entry_hash = recomputed_entry_hash

    final_root = compute_merkle_root(leaf_hashes)
    # Verify the final stored merkle_root matches the recomputed full tree root
    last_entry = LedgerEntry.from_dict(json.loads(lines[-1]))
    if last_entry.merkle_root != final_root:
        return LedgerAuditResult(
            valid=False,
            entry_count=len(leaf_hashes),
            merkle_root=final_root,
            failure_seq=len(leaf_hashes) - 1,
            reason="final stored merkle_root does not match recomputed Merkle tree root",
            details={
                "recomputed_root": final_root,
                "stored_root": last_entry.merkle_root,
            },
        )

    return LedgerAuditResult(
        valid=True,
        entry_count=len(leaf_hashes),
        merkle_root=final_root,
        failure_seq=None,
        reason="ok",
    )


def verify_slsa_bundle(bundle: Mapping[str, Any]) -> VerificationResult:
    """Verify a self-contained SLSA-for-Agents provenance attestation bundle."""
    if not isinstance(bundle, Mapping):
        return VerificationResult(valid=False, reason="bundle must be a mapping")
    if bundle.get("schema_version") != SCHEMA_VERSION:
        return VerificationResult(
            valid=False,
            reason=f"unsupported schema_version: {bundle.get('schema_version')!r}",
        )
    if bundle.get("predicate_type") != SLSA_PREDICATE_TYPE:
        return VerificationResult(
            valid=False,
            reason=f"unsupported predicate_type: {bundle.get('predicate_type')!r}",
        )

    bundle_root = bundle.get("merkle_root")
    tree_size = bundle.get("tree_size")
    entries = bundle.get("entries")
    proofs = bundle.get("inclusion_proofs")

    if not _is_valid_sha256_hex(bundle_root):
        return VerificationResult(valid=False, reason="invalid bundle merkle_root")
    if not isinstance(entries, list) or not isinstance(proofs, list):
        return VerificationResult(
            valid=False, reason="bundle entries and inclusion_proofs must be lists"
        )
    if len(entries) != len(proofs):
        return VerificationResult(
            valid=False,
            reason="mismatch between entries count and inclusion_proofs count",
        )

    for idx, (raw_entry, raw_proof) in enumerate(zip(entries, proofs)):
        try:
            entry = LedgerEntry.from_dict(raw_entry)
            proof = InclusionProof.from_dict(raw_proof)
        except Exception as exc:
            return VerificationResult(
                valid=False,
                reason=f"malformed entry/proof at bundle index {idx}: {exc}",
            )

        recomputed_leaf = hash_leaf(entry.core_dict())
        if recomputed_leaf != entry.leaf_hash:
            return VerificationResult(
                valid=False,
                reason=f"tampered entry leaf_hash at seq {entry.seq}",
                details={"seq": entry.seq},
            )
        if proof.leaf_hash != entry.leaf_hash or proof.seq != entry.seq:
            return VerificationResult(
                valid=False,
                reason=f"inclusion proof does not bind entry at seq {entry.seq}",
                details={"seq": entry.seq},
            )
        if proof.merkle_root != bundle_root or proof.tree_size != tree_size:
            return VerificationResult(
                valid=False,
                reason=f"inclusion proof root/size mismatch with bundle at seq {entry.seq}",
                details={"seq": entry.seq},
            )

        res = verify_inclusion_proof(proof)
        if not res.valid:
            return VerificationResult(
                valid=False,
                reason=f"inclusion proof failed for seq {entry.seq}: {res.reason}",
                details={"seq": entry.seq},
            )

    return VerificationResult(
        valid=True,
        reason="ok",
        details={
            "verified_entries": len(entries),
            "tree_size": tree_size,
            "merkle_root": bundle_root,
        },
    )


VERIFY_RELEASE_EVENT = "merkle_provenance.verifier.verify_release_merkle_bundle"


def verify_release_merkle_bundle(
    bundle: ReleaseMerkleBundle | Mapping[str, Any],
) -> VerificationResult:
    """Return the preflight decision used by capsule imports and release audits."""
    result = _verify_release_merkle_bundle(bundle)
    # A rejection is a gate decision too. Never copy untrusted names or reasons.
    record_provenance_decision(
        __name__,
        surface="pre_tool_use",
        event=VERIFY_RELEASE_EVENT,
        consumer="verify_release_merkle_bundle",
        before="unchecked",
        after="verified" if result.valid else "rejected",
        merkle_root=result.details.get("merkle_root") if result.valid else None,
    )
    return result


def _verify_release_merkle_bundle(
    bundle: ReleaseMerkleBundle | Mapping[str, Any],
) -> VerificationResult:
    """Verify a self-contained RFC 6962 ReleaseMerkleBundle offline.

    Fail-closed on any tamper in leaf payloads, hashes, proofs, ordering, size,
    root, or Hard Privacy Rail violations.
    """
    if isinstance(bundle, Mapping):
        try:
            parsed = ReleaseMerkleBundle.from_dict(bundle)
        except Exception as exc:
            return VerificationResult(
                valid=False,
                reason=f"malformed release merkle bundle: {exc}",
            )
    elif isinstance(bundle, ReleaseMerkleBundle):
        parsed = bundle
    else:
        return VerificationResult(
            valid=False,
            reason=f"expected ReleaseMerkleBundle or mapping, got {type(bundle).__name__}",
        )

    if parsed.schema_version != SCHEMA_VERSION:
        return VerificationResult(
            valid=False,
            reason=f"unsupported schema_version: {parsed.schema_version!r}",
        )

    if (
        isinstance(parsed.tree_size, bool)
        or not isinstance(parsed.tree_size, int)
        or parsed.tree_size <= 0
    ):
        return VerificationResult(
            valid=False,
            reason="tree_size must be a positive integer",
            details={"tree_size": parsed.tree_size},
        )

    if not isinstance(parsed.leaf_order, (list, tuple)):
        return VerificationResult(valid=False, reason="leaf_order must be a sequence")

    if len(parsed.leaf_order) != parsed.tree_size:
        return VerificationResult(
            valid=False,
            reason="tree_size does not match len(leaf_order)",
            details={"tree_size": parsed.tree_size, "leaf_order_len": len(parsed.leaf_order)},
        )

    if any(not isinstance(name, str) or not name.strip() for name in parsed.leaf_order):
        return VerificationResult(valid=False, reason="leaf_order contains invalid leaf name")

    expected_order = sorted(set(parsed.leaf_order))
    if list(parsed.leaf_order) != expected_order:
        return VerificationResult(
            valid=False,
            reason="leaf_order must be strictly lexicographically sorted with no duplicates",
        )

    order_set = set(parsed.leaf_order)
    if (
        set(parsed.leaves.keys()) != order_set
        or set(parsed.leaf_hashes.keys()) != order_set
        or set(parsed.inclusion_proofs.keys()) != order_set
    ):
        return VerificationResult(
            valid=False,
            reason="key mismatch across leaf_order, leaves, leaf_hashes, and inclusion_proofs",
        )

    if not _is_valid_sha256_hex(parsed.merkle_root):
        return VerificationResult(valid=False, reason="invalid bundle merkle_root")

    ordered_hashes: list[str] = []
    for idx, name in enumerate(parsed.leaf_order):
        payload = parsed.leaves[name]
        if not isinstance(payload, Mapping):
            return VerificationResult(
                valid=False,
                reason=f"leaf payload for {name!r} must be a mapping",
                details={"leaf": name},
            )

        name_violations = scan_hard_privacy_rail(name)
        payload_violations = scan_hard_privacy_rail(payload)
        if name_violations or payload_violations:
            return VerificationResult(
                valid=False,
                reason=f"Hard Privacy Rail violation in leaf {name!r}",
                details={"leaf": name, "violations": list(name_violations + payload_violations)},
            )

        recomputed_leaf_hash = hash_leaf({"name": name, "payload": payload})
        stored_leaf_hash = parsed.leaf_hashes[name]
        if stored_leaf_hash != recomputed_leaf_hash:
            return VerificationResult(
                valid=False,
                reason=f"leaf_hash mismatch for leaf {name!r}",
                details={
                    "leaf": name,
                    "expected_leaf_hash": recomputed_leaf_hash,
                    "stored_leaf_hash": stored_leaf_hash,
                },
            )

        proof = parsed.inclusion_proofs[name]
        if not isinstance(proof, InclusionProof):
            return VerificationResult(
                valid=False,
                reason=f"invalid inclusion proof type for leaf {name!r}",
                details={"leaf": name},
            )
        if (
            proof.seq != idx
            or proof.tree_size != parsed.tree_size
            or proof.leaf_hash != recomputed_leaf_hash
            or proof.merkle_root != parsed.merkle_root
        ):
            return VerificationResult(
                valid=False,
                reason=f"inclusion proof metadata mismatch for leaf {name!r}",
                details={"leaf": name, "seq": idx},
            )

        proof_result = verify_inclusion_proof(proof)
        if not proof_result.valid:
            return VerificationResult(
                valid=False,
                reason=f"inclusion proof failed for leaf {name!r}: {proof_result.reason}",
                details={"leaf": name, "seq": idx},
            )

        ordered_hashes.append(recomputed_leaf_hash)

    recomputed_root = compute_merkle_root(ordered_hashes)
    if recomputed_root != parsed.merkle_root:
        return VerificationResult(
            valid=False,
            reason="recomputed Merkle root does not match bundle merkle_root",
            details={
                "expected_root": parsed.merkle_root,
                "computed_root": recomputed_root,
            },
        )

    return VerificationResult(
        valid=True,
        reason="ok",
        details={
            "tree_size": parsed.tree_size,
            "leaf_count": len(parsed.leaf_order),
            "merkle_root": recomputed_root,
        },
    )
