"""Pure Offline Zero-Trust Verifier for the Action-Provenance Merkle Ledger.

Zero network calls, zero API keys required. Verifies inclusion proofs,
consistency proofs, full JSONL ledgers, and SLSA-for-Agents provenance bundles
in sub-100ms for hundreds/thousands of entries.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from fractalpus.merkle_provenance.ledger import (
    EMPTY_TREE_ROOT,
    GENESIS_HASH,
    SCHEMA_VERSION,
    SLSA_PREDICATE_TYPE,
    ChainCheckpoint,
    ConsistencyProof,
    InclusionProof,
    LedgerEntry,
    MerkleFrontier,
    ReleaseMerkleBundle,
    compute_entry_hash,
    compute_merkle_root,
    hash_leaf,
    hash_node,
    record_provenance_decision,
    scan_hard_privacy_rail,
)
from fractalpus.merkle_provenance.merkle_audit_ledger import (
    EMPTY_TREE_ROOT as AUDIT_EMPTY_TREE_ROOT,
)
from fractalpus.merkle_provenance.merkle_audit_ledger import (
    AuditInclusionProof,
    MerkleAuditLedger,
)
from fractalpus.merkle_provenance.merkle_audit_ledger import (
    verify_inclusion_proof as verify_audit_inclusion_proof,
)
from fractalpus.merkle_provenance.native_digest_bridge import (
    find_native_binary,
    verify_jsonl_chain,
)
from fractalpus.security.cnsa2_digest import (
    DEFAULT_DIGEST_ALG,
    empty_tree_root_for_alg,
    genesis_hash_for_alg,
    infer_digest_alg_from_hex,
    is_legacy_digest,
    is_valid_digest_hex,
    normalize_digest_alg,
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
    return is_valid_digest_hex(value, alg="sha256")


def _peek_ledger_digest_alg(path: Path) -> str:
    """Detect digest_alg from the first non-empty JSONL line of *path*."""
    try:
        with path.open("rb") as fh:
            for raw_line in fh:
                stripped = raw_line.strip()
                if not stripped:
                    continue
                obj = json.loads(stripped.decode("utf-8"))
                if not isinstance(obj, dict):
                    break
                raw_alg = obj.get("digest_alg")
                if raw_alg is not None:
                    return normalize_digest_alg(str(raw_alg))
                raw_root = obj.get("merkle_root")
                if isinstance(raw_root, str) and is_valid_digest_hex(raw_root):
                    return infer_digest_alg_from_hex(raw_root)
                return "sha256"
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        pass
    return DEFAULT_DIGEST_ALG


def verify_inclusion_proof(proof: InclusionProof) -> VerificationResult:
    """Verify an RFC 6962 O(log N) Merkle inclusion proof offline."""
    try:
        alg = normalize_digest_alg(getattr(proof, "digest_alg", DEFAULT_DIGEST_ALG))
    except ValueError as exc:
        return VerificationResult(valid=False, reason=str(exc))

    if isinstance(proof.tree_size, bool) or not isinstance(proof.tree_size, int):
        return VerificationResult(
            valid=False,
            reason="tree_size must be an integer",
            details={"tree_size": proof.tree_size},
        )
    if isinstance(proof.seq, bool) or not isinstance(proof.seq, int):
        return VerificationResult(
            valid=False,
            reason="seq must be an integer",
            details={"seq": proof.seq},
        )
    if not isinstance(proof.siblings, (tuple, list)):
        return VerificationResult(
            valid=False,
            reason="siblings must be a tuple or list",
        )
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
    if not is_valid_digest_hex(proof.leaf_hash, alg) or not is_valid_digest_hex(
        proof.merkle_root, alg
    ):
        return VerificationResult(
            valid=False,
            reason="invalid hex digest in proof",
            details={"seq": proof.seq, "digest_alg": alg},
        )
    if proof.tree_size > 1 and not proof.siblings:
        return VerificationResult(
            valid=False,
            reason="empty inclusion proof for tree_size > 1",
            details={"seq": proof.seq, "tree_size": proof.tree_size},
        )
    if proof.tree_size == 1 and proof.siblings:
        return VerificationResult(
            valid=False,
            reason="non-empty inclusion proof for tree_size == 1",
            details={"seq": proof.seq, "tree_size": proof.tree_size},
        )

    current = proof.leaf_hash
    for idx, item in enumerate(proof.siblings):
        if not isinstance(item, (tuple, list)) or len(item) != 2:
            return VerificationResult(
                valid=False,
                reason=f"invalid sibling entry at step {idx}: expected (side, digest) pair",
                details={"step": idx},
            )
        side, sibling_hex = item
        if not is_valid_digest_hex(sibling_hex, alg):
            return VerificationResult(
                valid=False,
                reason=f"invalid sibling hex digest at step {idx}",
                details={"step": idx, "digest_alg": alg},
            )
        if side == "right":
            current = hash_node(current, sibling_hex, digest_alg=alg)
        elif side == "left":
            current = hash_node(sibling_hex, current, digest_alg=alg)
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
                "digest_alg": alg,
                "legacy_digest": is_legacy_digest(alg),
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
            "digest_alg": alg,
            "legacy_digest": is_legacy_digest(alg),
        },
    )


def verify_consistency_proof(
    old_root: str, new_root: str, proof: ConsistencyProof
) -> VerificationResult:
    """Verify an RFC 6962 §2.1.2 consistency proof between two checkpoints."""
    try:
        alg = normalize_digest_alg(getattr(proof, "digest_alg", DEFAULT_DIGEST_ALG))
    except ValueError as exc:
        return VerificationResult(valid=False, reason=str(exc))

    first = proof.old_size
    second = proof.new_size

    if (
        isinstance(first, bool)
        or not isinstance(first, int)
        or isinstance(second, bool)
        or not isinstance(second, int)
    ):
        return VerificationResult(
            valid=False,
            reason="old_size and new_size must be integers",
            details={"old_size": first, "new_size": second},
        )
    if not isinstance(proof.proof_hashes, (tuple, list)):
        return VerificationResult(
            valid=False,
            reason="proof_hashes must be a tuple or list",
        )
    if first < 0 or second < 0 or first > second:
        return VerificationResult(
            valid=False,
            reason="invalid tree sizes: require 0 <= old_size <= new_size",
            details={"old_size": first, "new_size": second},
        )
    if not is_valid_digest_hex(old_root, alg) or not is_valid_digest_hex(new_root, alg):
        return VerificationResult(
            valid=False,
            reason="invalid hex digest for old_root or new_root",
            details={"digest_alg": alg},
        )
    if proof.old_root != old_root or proof.new_root != new_root:
        return VerificationResult(
            valid=False,
            reason="proof root metadata does not match supplied checkpoint roots",
        )

    expected_empty = empty_tree_root_for_alg(alg)
    if first == 0:
        if old_root != expected_empty:
            return VerificationResult(
                valid=False,
                reason="old_size is 0 but old_root is not EMPTY_TREE_ROOT",
            )
        if proof.proof_hashes:
            return VerificationResult(
                valid=False,
                reason="non-empty proof_hashes for old_size == 0",
            )
        return VerificationResult(
            valid=True,
            reason="ok",
            details={"digest_alg": alg, "legacy_digest": is_legacy_digest(alg)},
        )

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
        return VerificationResult(
            valid=True,
            reason="ok",
            details={"digest_alg": alg, "legacy_digest": is_legacy_digest(alg)},
        )

    if not proof.proof_hashes:
        return VerificationResult(
            valid=False,
            reason="empty consistency proof for strictly growing tree",
        )
    for idx, h in enumerate(proof.proof_hashes):
        if not is_valid_digest_hex(h, alg):
            return VerificationResult(
                valid=False,
                reason=f"invalid hex digest in consistency proof at index {idx}",
                details={"digest_alg": alg},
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
            fr = hash_node(c, fr, digest_alg=alg)
            sr = hash_node(c, sr, digest_alg=alg)
            while fn != 0 and (fn & 1) == 0:
                fn >>= 1
                sn >>= 1
        else:
            sr = hash_node(sr, c, digest_alg=alg)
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
            "digest_alg": alg,
            "legacy_digest": is_legacy_digest(alg),
        },
    )


def _verify_entry_line(
    raw_line: bytes,
    *,
    expected_seq: int,
    prev_entry_hash: str,
    frontier: MerkleFrontier,
    seen_entry_hashes: set[str] | None = None,
) -> tuple[str | None, str | None, LedgerAuditResult | None]:
    """Validate one JSONL ledger line against chain state and Merkle frontier.

    Returns ``(new_prev_entry_hash, new_root, None)`` on success, or
    ``(None, None, LedgerAuditResult(valid=False, ...))`` on failure.
    """
    try:
        line_text = raw_line.decode("utf-8")
    except UnicodeDecodeError as exc:
        return (
            None,
            None,
            LedgerAuditResult(
                valid=False,
                entry_count=expected_seq,
                merkle_root=frontier.root(),
                failure_seq=expected_seq,
                reason=f"invalid UTF-8 bytes in ledger at seq {expected_seq}: {exc}",
            ),
        )

    try:
        obj = json.loads(line_text)
    except (json.JSONDecodeError, ValueError) as exc:
        return (
            None,
            None,
            LedgerAuditResult(
                valid=False,
                entry_count=expected_seq,
                merkle_root=frontier.root(),
                failure_seq=expected_seq,
                reason=f"corrupt JSONL entry at seq {expected_seq}: {exc}",
            ),
        )
    if not isinstance(obj, dict):
        return (
            None,
            None,
            LedgerAuditResult(
                valid=False,
                entry_count=expected_seq,
                merkle_root=frontier.root(),
                failure_seq=expected_seq,
                reason=(
                    f"corrupt JSONL entry at seq {expected_seq}: "
                    f"expected JSON object, got {type(obj).__name__}"
                ),
            ),
        )
    try:
        entry = LedgerEntry.from_dict(obj)
    except (KeyError, TypeError, ValueError) as exc:
        return (
            None,
            None,
            LedgerAuditResult(
                valid=False,
                entry_count=expected_seq,
                merkle_root=frontier.root(),
                failure_seq=expected_seq,
                reason=f"corrupt JSONL entry at seq {expected_seq}: {exc}",
            ),
        )

    if entry.seq != expected_seq:
        seq_kind = (
            "replayed/duplicate" if entry.seq < expected_seq else "skipped/non-contiguous"
        )
        return (
            None,
            None,
            LedgerAuditResult(
                valid=False,
                entry_count=expected_seq,
                merkle_root=frontier.root(),
                failure_seq=expected_seq,
                reason=(
                    f"non-monotonic seq ({seq_kind}): "
                    f"expected {expected_seq}, got {entry.seq}"
                ),
            ),
        )

    if entry.prev_entry_hash != prev_entry_hash:
        return (
            None,
            None,
            LedgerAuditResult(
                valid=False,
                entry_count=expected_seq,
                merkle_root=frontier.root(),
                failure_seq=expected_seq,
                reason=(
                    f"hash-chain break at seq {expected_seq}: "
                    f"expected prev_entry_hash {prev_entry_hash}, got {entry.prev_entry_hash}"
                ),
            ),
        )

    alg = frontier.digest_alg
    recomputed_leaf = hash_leaf(entry.core_dict(), digest_alg=alg)
    if recomputed_leaf != entry.leaf_hash:
        return (
            None,
            None,
            LedgerAuditResult(
                valid=False,
                entry_count=expected_seq,
                merkle_root=frontier.root(),
                failure_seq=expected_seq,
                reason=f"leaf_hash mismatch (tampered entry) at seq {expected_seq}",
                details={
                    "expected_leaf_hash": recomputed_leaf,
                    "stored_leaf_hash": entry.leaf_hash,
                },
            ),
        )

    recomputed_entry_hash = compute_entry_hash(
        prev_entry_hash, recomputed_leaf, digest_alg=alg
    )
    if recomputed_entry_hash != entry.entry_hash:
        return (
            None,
            None,
            LedgerAuditResult(
                valid=False,
                entry_count=expected_seq,
                merkle_root=frontier.root(),
                failure_seq=expected_seq,
                reason=f"entry_hash mismatch at seq {expected_seq}",
            ),
        )

    if seen_entry_hashes is not None:
        if entry.entry_hash in seen_entry_hashes:
            return (
                None,
                None,
                LedgerAuditResult(
                    valid=False,
                    entry_count=expected_seq,
                    merkle_root=frontier.root(),
                    failure_seq=expected_seq,
                    reason=f"duplicate entry_hash (replay) at seq {expected_seq}",
                ),
            )
        seen_entry_hashes.add(entry.entry_hash)

    expected_root = frontier.append(recomputed_leaf)
    if entry.merkle_root != expected_root:
        return (
            None,
            None,
            LedgerAuditResult(
                valid=False,
                entry_count=expected_seq + 1,
                merkle_root=expected_root,
                failure_seq=expected_seq,
                reason=f"stored merkle_root mismatch at seq {expected_seq}",
                details={
                    "recomputed_root": expected_root,
                    "stored_root": entry.merkle_root,
                },
            ),
        )

    return recomputed_entry_hash, expected_root, None


def _verify_ledger_stream(
    path: Path,
    *,
    expected_checkpoint: ChainCheckpoint | None = None,
) -> tuple[LedgerAuditResult, str]:
    """Stream and verify a JSONL provenance ledger in O(log N) memory."""
    alg = _peek_ledger_digest_alg(path)
    genesis = genesis_hash_for_alg(alg)
    empty_root = empty_tree_root_for_alg(alg)
    prev_entry_hash = genesis
    frontier = MerkleFrontier(digest_alg=alg)
    seen_entry_hashes: set[str] = set()
    entry_count = 0

    with path.open("rb") as fh:
        for raw_line in fh:
            if not raw_line.endswith(b"\n"):
                return (
                    LedgerAuditResult(
                        valid=False,
                        entry_count=entry_count,
                        merkle_root=frontier.root(),
                        failure_seq=entry_count,
                        reason=(
                            "corrupted or truncated trailing bytes "
                            "(missing trailing newline)"
                        ),
                    ),
                    prev_entry_hash,
                )
            if not raw_line.strip():
                continue

            new_hash, new_root, err = _verify_entry_line(
                raw_line,
                expected_seq=entry_count,
                prev_entry_hash=prev_entry_hash,
                frontier=frontier,
                seen_entry_hashes=seen_entry_hashes,
            )
            if err is not None:
                return err, prev_entry_hash
            assert new_hash is not None and new_root is not None

            if (
                expected_checkpoint is not None
                and entry_count + 1 == expected_checkpoint.tree_size
            ) and (
                new_root != expected_checkpoint.merkle_root
                or new_hash != expected_checkpoint.last_entry_hash
            ):
                return (
                    LedgerAuditResult(
                        valid=False,
                        entry_count=entry_count + 1,
                        merkle_root=new_root,
                        failure_seq=entry_count,
                        reason=(
                            f"history divergence/rewrite detected at checkpoint seq {entry_count}"
                        ),
                        details={
                            "expected_merkle_root": expected_checkpoint.merkle_root,
                            "computed_merkle_root": new_root,
                            "expected_last_entry_hash": expected_checkpoint.last_entry_hash,
                            "computed_last_entry_hash": new_hash,
                        },
                    ),
                    prev_entry_hash,
                )

            prev_entry_hash = new_hash
            entry_count += 1

    final_root = frontier.root()
    if entry_count == 0:
        if expected_checkpoint is not None and expected_checkpoint.tree_size > 0:
            return (
                LedgerAuditResult(
                    valid=False,
                    entry_count=0,
                    merkle_root=empty_root,
                    failure_seq=0,
                    reason=(
                        f"ledger truncated: expected at least {expected_checkpoint.tree_size} "
                        "entries from checkpoint, found 0"
                    ),
                ),
                genesis,
            )
        return (
            LedgerAuditResult(
                valid=True,
                entry_count=0,
                merkle_root=empty_root,
                failure_seq=None,
                reason="ok (empty ledger)",
                details={
                    "digest_alg": alg,
                    "legacy_digest": is_legacy_digest(alg),
                },
            ),
            genesis,
        )

    if expected_checkpoint is not None and entry_count < expected_checkpoint.tree_size:
        return (
            LedgerAuditResult(
                valid=False,
                entry_count=entry_count,
                merkle_root=final_root,
                failure_seq=entry_count,
                reason=(
                    f"ledger truncated: expected at least {expected_checkpoint.tree_size} "
                    f"entries from checkpoint, found {entry_count}"
                ),
            ),
            prev_entry_hash,
        )

    return (
        LedgerAuditResult(
            valid=True,
            entry_count=entry_count,
            merkle_root=final_root,
            failure_seq=None,
            reason="ok",
            details={
                "digest_alg": alg,
                "legacy_digest": is_legacy_digest(alg),
            },
        ),
        prev_entry_hash,
    )


def verify_ledger_file(
    ledger_path: Path | str,
    *,
    expected_checkpoint: ChainCheckpoint | None = None,
) -> LedgerAuditResult:
    """Scan and cryptographically verify an entire JSONL provenance ledger."""
    path = Path(ledger_path)
    if not path.exists():
        return LedgerAuditResult(
            valid=False,
            entry_count=0,
            merkle_root=empty_tree_root_for_alg(DEFAULT_DIGEST_ALG),
            failure_seq=None,
            reason=f"ledger file not found: {path.name}",
        )

    alg = _peek_ledger_digest_alg(path)
    genesis = genesis_hash_for_alg(alg)
    empty_root = empty_tree_root_for_alg(alg)

    if expected_checkpoint is not None:
        if expected_checkpoint.tree_size < 0:
            return LedgerAuditResult(
                valid=False,
                entry_count=0,
                merkle_root=empty_root,
                failure_seq=None,
                reason="expected_checkpoint.tree_size must be non-negative",
                details={"tree_size": expected_checkpoint.tree_size},
            )
        if expected_checkpoint.tree_size == 0 and (
            expected_checkpoint.merkle_root != empty_root
            or expected_checkpoint.last_entry_hash != genesis
        ):
            return LedgerAuditResult(
                valid=False,
                entry_count=0,
                merkle_root=empty_root,
                failure_seq=None,
                reason="invalid genesis checkpoint for tree_size == 0",
                details={
                    "expected_merkle_root": empty_root,
                    "checkpoint_merkle_root": expected_checkpoint.merkle_root,
                    "expected_last_entry_hash": genesis,
                    "checkpoint_last_entry_hash": expected_checkpoint.last_entry_hash,
                },
            )

    if alg == "sha256" and find_native_binary() is not None:
        try:
            raw_text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            raw_text = None
        if raw_text is not None:
            native_resp = verify_jsonl_chain(raw_text, use_native=True)
            if native_resp.get("used_native") and native_resp.get("valid") is False:
                failure_seq = native_resp.get("failure_seq")
                return LedgerAuditResult(
                    valid=False,
                    entry_count=int(native_resp.get("entry_count", 0)),
                    merkle_root=empty_root,
                    failure_seq=int(failure_seq) if isinstance(failure_seq, int) and failure_seq >= 0 else None,
                    reason=str(native_resp.get("reason") or "native hash-chain verification failed"),
                    details={
                        "backend": native_resp.get("backend"),
                        "error_code": native_resp.get("error_code"),
                    },
                )

    result, _ = _verify_ledger_stream(path, expected_checkpoint=expected_checkpoint)
    return result


VERIFY_INCREMENTAL_EVENT = "merkle_provenance.verifier.verify_ledger_incremental"


def verify_ledger_incremental(
    ledger_path: Path | str,
    checkpoint: ChainCheckpoint | None = None,
) -> tuple[LedgerAuditResult, ChainCheckpoint | None]:
    """Incrementally verify a JSONL provenance ledger from a prior checkpoint."""
    result, next_checkpoint = _verify_ledger_incremental(ledger_path, checkpoint)
    record_provenance_decision(
        __name__,
        surface="pre_tool_use",
        event=VERIFY_INCREMENTAL_EVENT,
        consumer="verify_ledger_incremental",
        before="unchecked",
        after="verified" if result.valid else "rejected",
        merkle_root=result.merkle_root if result.valid else None,
        entry_count=result.entry_count,
    )
    return result, next_checkpoint


def _verify_ledger_incremental(
    ledger_path: Path | str,
    checkpoint: ChainCheckpoint | None = None,
) -> tuple[LedgerAuditResult, ChainCheckpoint | None]:
    path = Path(ledger_path)
    if checkpoint is None:
        if not path.exists():
            return (
                LedgerAuditResult(
                    valid=False,
                    entry_count=0,
                    merkle_root=EMPTY_TREE_ROOT,
                    failure_seq=None,
                    reason=f"ledger file not found: {path.name}",
                ),
                None,
            )
        result, last_entry_hash = _verify_ledger_stream(path)
        if not result.valid:
            return result, None
        byte_offset = path.stat().st_size
        return (
            result,
            ChainCheckpoint(
                tree_size=result.entry_count,
                merkle_root=result.merkle_root,
                last_entry_hash=last_entry_hash,
                byte_offset=byte_offset,
            ),
        )

    if not path.exists():
        return (
            LedgerAuditResult(
                valid=False,
                entry_count=0,
                merkle_root=EMPTY_TREE_ROOT,
                failure_seq=None,
                reason=f"ledger file not found: {path.name}",
            ),
            None,
        )
    if checkpoint.tree_size < 0 or checkpoint.byte_offset < 0:
        return (
            LedgerAuditResult(
                valid=False,
                entry_count=0,
                merkle_root=EMPTY_TREE_ROOT,
                failure_seq=None,
                reason="checkpoint tree_size and byte_offset must be non-negative",
            ),
            None,
        )

    file_size = path.stat().st_size
    if file_size < checkpoint.byte_offset:
        return (
            LedgerAuditResult(
                valid=False,
                entry_count=checkpoint.tree_size,
                merkle_root=checkpoint.merkle_root,
                failure_seq=checkpoint.tree_size,
                reason="ledger truncated below checkpoint byte_offset",
                details={
                    "file_size": file_size,
                    "checkpoint_byte_offset": checkpoint.byte_offset,
                },
            ),
            None,
        )

    alg = _peek_ledger_digest_alg(path)
    frontier = MerkleFrontier(digest_alg=alg)
    prev_entry_hash = genesis_hash_for_alg(alg)
    seen_entry_hashes: set[str] = set()
    entry_count = 0
    bytes_read = 0

    with path.open("rb") as fh:
        # Prefix verification phase (bounded O(log N) memory)
        while bytes_read < checkpoint.byte_offset:
            remaining = checkpoint.byte_offset - bytes_read
            raw_line = fh.readline(remaining)
            if not raw_line:
                return (
                    LedgerAuditResult(
                        valid=False,
                        entry_count=entry_count,
                        merkle_root=frontier.root(),
                        failure_seq=entry_count,
                        reason="ledger truncated below checkpoint byte_offset",
                    ),
                    None,
                )
            bytes_read += len(raw_line)
            if not raw_line.endswith(b"\n"):
                return (
                    LedgerAuditResult(
                        valid=False,
                        entry_count=entry_count,
                        merkle_root=frontier.root(),
                        failure_seq=entry_count,
                        reason="corrupt prefix at checkpoint: missing newline at byte_offset boundary",
                    ),
                    None,
                )
            if not raw_line.strip():
                continue

            new_hash, _new_root, err = _verify_entry_line(
                raw_line,
                expected_seq=entry_count,
                prev_entry_hash=prev_entry_hash,
                frontier=frontier,
                seen_entry_hashes=seen_entry_hashes,
            )
            if err is not None:
                return err, None
            assert new_hash is not None
            prev_entry_hash = new_hash
            entry_count += 1

        if entry_count != checkpoint.tree_size:
            return (
                LedgerAuditResult(
                    valid=False,
                    entry_count=entry_count,
                    merkle_root=frontier.root(),
                    failure_seq=min(entry_count, checkpoint.tree_size),
                    reason="prefix entry count does not match checkpoint tree_size",
                ),
                None,
            )
        if checkpoint.tree_size > 0 and (
            prev_entry_hash != checkpoint.last_entry_hash
            or frontier.root() != checkpoint.merkle_root
        ):
            return (
                LedgerAuditResult(
                    valid=False,
                    entry_count=entry_count,
                    merkle_root=frontier.root(),
                    failure_seq=checkpoint.tree_size - 1,
                    reason="prefix checkpoint digest mismatch (history divergence/rewrite)",
                    details={
                        "expected_merkle_root": checkpoint.merkle_root,
                        "computed_merkle_root": frontier.root(),
                        "expected_last_entry_hash": checkpoint.last_entry_hash,
                        "computed_last_entry_hash": prev_entry_hash,
                    },
                ),
                None,
            )

        if file_size == checkpoint.byte_offset:
            return (
                LedgerAuditResult(
                    valid=True,
                    entry_count=checkpoint.tree_size,
                    merkle_root=checkpoint.merkle_root,
                    reason="ok (unchanged)",
                ),
                checkpoint,
            )

        # Delta streaming verification phase (bounded O(log N) memory)
        for raw_line in fh:
            if not raw_line.endswith(b"\n"):
                return (
                    LedgerAuditResult(
                        valid=False,
                        entry_count=entry_count,
                        merkle_root=frontier.root(),
                        failure_seq=entry_count,
                        reason=(
                            "corrupted or truncated trailing bytes "
                            "(missing trailing newline)"
                        ),
                    ),
                    None,
                )
            if not raw_line.strip():
                continue

            new_hash, _new_root, err = _verify_entry_line(
                raw_line,
                expected_seq=entry_count,
                prev_entry_hash=prev_entry_hash,
                frontier=frontier,
                seen_entry_hashes=seen_entry_hashes,
            )
            if err is not None:
                return err, None
            assert new_hash is not None
            prev_entry_hash = new_hash
            entry_count += 1

    final_root = frontier.root()
    updated_checkpoint = ChainCheckpoint(
        tree_size=entry_count,
        merkle_root=final_root,
        last_entry_hash=prev_entry_hash,
        byte_offset=file_size,
    )
    return (
        LedgerAuditResult(
            valid=True,
            entry_count=entry_count,
            merkle_root=final_root,
            reason="ok",
        ),
        updated_checkpoint,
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

    raw_alg = bundle.get("digest_alg")
    try:
        if raw_alg is not None:
            alg = normalize_digest_alg(str(raw_alg))
        elif isinstance(bundle_root, str) and is_valid_digest_hex(bundle_root):
            alg = infer_digest_alg_from_hex(bundle_root)
        else:
            alg = "sha256"
    except ValueError as exc:
        return VerificationResult(valid=False, reason=str(exc))

    if not is_valid_digest_hex(bundle_root, alg):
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

    seen_seqs: set[int] = set()
    seen_entry_hashes: set[str] = set()
    for idx, (raw_entry, raw_proof) in enumerate(zip(entries, proofs)):
        try:
            entry = LedgerEntry.from_dict(raw_entry)
            proof = InclusionProof.from_dict(raw_proof)
        except (KeyError, TypeError, ValueError) as exc:
            return VerificationResult(
                valid=False,
                reason=f"malformed entry/proof at bundle index {idx}: {exc}",
            )

        if entry.seq in seen_seqs:
            return VerificationResult(
                valid=False,
                reason=f"duplicate seq (replay) in bundle at seq {entry.seq}",
                details={"seq": entry.seq},
            )
        if entry.entry_hash in seen_entry_hashes:
            return VerificationResult(
                valid=False,
                reason=f"duplicate entry_hash (replay) in bundle at seq {entry.seq}",
                details={"seq": entry.seq},
            )
        seen_seqs.add(entry.seq)
        seen_entry_hashes.add(entry.entry_hash)

        recomputed_leaf = hash_leaf(entry.core_dict(), digest_alg=alg)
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
            "digest_alg": alg,
            "legacy_digest": is_legacy_digest(alg),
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
        except (KeyError, TypeError, ValueError) as exc:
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

    alg = parsed.digest_alg
    if not is_valid_digest_hex(parsed.merkle_root, alg):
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

        recomputed_leaf_hash = hash_leaf({"name": name, "payload": payload}, digest_alg=alg)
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

    recomputed_root = compute_merkle_root(ordered_hashes, digest_alg=alg)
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
            "digest_alg": alg,
            "legacy_digest": is_legacy_digest(alg),
        },
    )


def _verify_audit_jsonl_chain(
    path: Path,
    *,
    expected_genesis: str,
) -> tuple[list[dict[str, Any]] | None, VerificationResult | None]:
    """Verify a replayable audit-bundle JSONL hash chain offline."""
    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        return None, VerificationResult(
            valid=False,
            reason=f"failed reading {path.name}: {exc}",
        )

    if not raw_bytes:
        return [], None

    if not raw_bytes.endswith(b"\n"):
        return None, VerificationResult(
            valid=False,
            reason=f"truncated or malformed JSONL (missing trailing newline) in {path.name}",
        )

    prev_entry_hash = expected_genesis
    entries: list[dict[str, Any]] = []
    for seq, raw_line in enumerate(raw_bytes.splitlines()):
        try:
            obj = json.loads(raw_line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            return None, VerificationResult(
                valid=False,
                reason=f"corrupt JSONL entry in {path.name} at seq {seq}: {exc}",
                details={"file": path.name, "seq": seq},
            )
        if not isinstance(obj, dict):
            return None, VerificationResult(
                valid=False,
                reason=f"expected JSON object in {path.name} at seq {seq}",
                details={"file": path.name, "seq": seq},
            )
        if obj.get("seq") != seq or isinstance(obj.get("seq"), bool):
            return None, VerificationResult(
                valid=False,
                reason=f"non-sequential seq in {path.name}: expected {seq}, got {obj.get('seq')!r}",
                details={"file": path.name, "seq": seq},
            )
        if obj.get("prev_entry_hash") != prev_entry_hash:
            return None, VerificationResult(
                valid=False,
                reason=f"hash-chain break in {path.name} at seq {seq}",
                details={"file": path.name, "seq": seq},
            )
        payload = obj.get("payload")
        if not isinstance(payload, Mapping):
            return None, VerificationResult(
                valid=False,
                reason=f"invalid payload mapping in {path.name} at seq {seq}",
                details={"file": path.name, "seq": seq},
            )
        core = {
            "seq": seq,
            "prev_entry_hash": prev_entry_hash,
            "payload": dict(payload),
        }
        recomputed_leaf = hash_leaf(core)
        if obj.get("leaf_hash") != recomputed_leaf:
            return None, VerificationResult(
                valid=False,
                reason=f"leaf_hash mismatch in {path.name} at seq {seq}",
                details={"file": path.name, "seq": seq},
            )
        recomputed_entry_hash = compute_entry_hash(prev_entry_hash, recomputed_leaf)
        if obj.get("entry_hash") != recomputed_entry_hash:
            return None, VerificationResult(
                valid=False,
                reason=f"entry_hash mismatch in {path.name} at seq {seq}",
                details={"file": path.name, "seq": seq},
            )
        prev_entry_hash = recomputed_entry_hash
        entries.append(obj)

    return entries, None


def verify_audit_bundle(bundle_dir: Path | str) -> VerificationResult:
    """Verify a replayable hash-chained audit bundle completely offline."""
    import hashlib

    from fractalpus.merkle_provenance.audit_bundle_exporter import (
        AUDIT_BUNDLE_SCHEMA_VERSION,
        CONTENT_BUNDLE_FILES,
        INTERVENTION_LOG_FILENAME,
        MANIFEST_FILENAME,
        REQUIRED_BUNDLE_FILES,
        TRAJECTORY_GRAPH_FILENAME,
        compute_bundle_merkle_root,
        is_human_intervention_event,
    )

    root = Path(bundle_dir)
    if not root.is_dir():
        return VerificationResult(
            valid=False,
            reason=f"audit bundle directory not found: {root.name}",
        )

    missing = [name for name in REQUIRED_BUNDLE_FILES if not (root / name).is_file()]
    if missing:
        return VerificationResult(
            valid=False,
            reason=f"missing required audit bundle files: {', '.join(missing)}",
            details={"missing_files": missing},
        )

    try:
        manifest = json.loads((root / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        return VerificationResult(
            valid=False,
            reason=f"corrupt {MANIFEST_FILENAME}: {exc}",
        )

    if not isinstance(manifest, Mapping):
        return VerificationResult(
            valid=False,
            reason=f"{MANIFEST_FILENAME} must contain a JSON object",
        )

    if manifest.get("schema_version") != AUDIT_BUNDLE_SCHEMA_VERSION:
        return VerificationResult(
            valid=False,
            reason=f"unsupported audit bundle schema_version: {manifest.get('schema_version')!r}",
        )

    if manifest.get("genesis_hash") != GENESIS_HASH:
        return VerificationResult(
            valid=False,
            reason="manifest genesis_hash does not match GENESIS_HASH",
        )

    file_digests = manifest.get("file_digests")
    if not isinstance(file_digests, Mapping):
        return VerificationResult(
            valid=False,
            reason="manifest file_digests must be a mapping",
        )

    expected_files = sorted(CONTENT_BUNDLE_FILES)
    if sorted(file_digests.keys()) != expected_files:
        return VerificationResult(
            valid=False,
            reason="manifest file_digests keys do not match expected bundle files",
            details={"expected": expected_files, "actual": sorted(file_digests.keys())},
        )

    manifest_files = manifest.get("files")
    if not isinstance(manifest_files, list) or manifest_files != expected_files:
        return VerificationResult(
            valid=False,
            reason="manifest files list does not match sorted expected bundle files",
        )

    for name in expected_files:
        actual_digest = hashlib.sha256((root / name).read_bytes()).hexdigest()
        expected_digest = file_digests[name]
        if actual_digest != expected_digest:
            return VerificationResult(
                valid=False,
                reason=f"SHA-256 digest mismatch for {name}",
                details={
                    "file": name,
                    "expected_sha256": expected_digest,
                    "actual_sha256": actual_digest,
                },
            )

    recomputed_root = compute_bundle_merkle_root(file_digests)
    if manifest.get("bundle_merkle_root") != recomputed_root:
        return VerificationResult(
            valid=False,
            reason="bundle_merkle_root mismatch",
            details={
                "expected_root": manifest.get("bundle_merkle_root"),
                "computed_root": recomputed_root,
            },
        )

    intervention_entries, err = _verify_audit_jsonl_chain(
        root / INTERVENTION_LOG_FILENAME,
        expected_genesis=GENESIS_HASH,
    )
    if err is not None:
        return err
    assert intervention_entries is not None

    trajectory_entries, err = _verify_audit_jsonl_chain(
        root / TRAJECTORY_GRAPH_FILENAME,
        expected_genesis=GENESIS_HASH,
    )
    if err is not None:
        return err
    assert trajectory_entries is not None

    actual_human_count = sum(
        1 for entry in intervention_entries if is_human_intervention_event(entry["payload"])
    )
    manifest_human_count = manifest.get("human_interventions_during_trial")
    if (
        isinstance(manifest_human_count, bool)
        or not isinstance(manifest_human_count, int)
        or manifest_human_count != actual_human_count
    ):
        return VerificationResult(
            valid=False,
            reason="human_interventions_during_trial count mismatch",
            details={
                "manifest_count": manifest_human_count,
                "actual_count": actual_human_count,
            },
        )

    expected_zero_proof = actual_human_count == 0
    if manifest.get("zero_intervention_proof") is not expected_zero_proof:
        return VerificationResult(
            valid=False,
            reason="zero_intervention_proof flag mismatch",
            details={
                "manifest_flag": manifest.get("zero_intervention_proof"),
                "expected_flag": expected_zero_proof,
                "human_interventions_during_trial": actual_human_count,
            },
        )

    if manifest.get("intervention_count") != len(intervention_entries):
        return VerificationResult(
            valid=False,
            reason="intervention_count mismatch",
        )
    if manifest.get("trajectory_node_count") != len(trajectory_entries):
        return VerificationResult(
            valid=False,
            reason="trajectory_node_count mismatch",
        )

    return VerificationResult(
        valid=True,
        reason="ok",
        details={
            "bundle_merkle_root": recomputed_root,
            "intervention_count": len(intervention_entries),
            "trajectory_node_count": len(trajectory_entries),
            "human_interventions_during_trial": actual_human_count,
            "zero_intervention_proof": expected_zero_proof,
        },
    )


VERIFY_SMARTSCRIPT_PROOF_BUNDLE_EVENT = "merkle_provenance.verifier.verify_smartscript_proof_bundle"


def verify_smartscript_proof_bundle(
    bundle: Mapping[str, Any] | Any,
) -> VerificationResult:
    """Verify a SmartScript Merkle proof bundle offline and record provenance."""
    from fractalpus.merkle_provenance.proof_bundle import verify_proof_bundle

    res = verify_proof_bundle(bundle)
    record_provenance_decision(
        __name__,
        surface="pre_tool_use",
        event=VERIFY_SMARTSCRIPT_PROOF_BUNDLE_EVENT,
        consumer="verify_smartscript_proof_bundle",
        before="unchecked",
        after="verified" if res.valid else "rejected",
        merkle_root=res.merkle_root if res.valid else None,
        receipt_count=res.receipt_count,
        bundle_digest=res.bundle_digest if res.valid else None,
    )
    return VerificationResult(
        valid=res.valid,
        reason=res.reason,
        details={
            "receipt_count": res.receipt_count,
            "merkle_root": res.merkle_root,
            "bundle_digest": res.bundle_digest,
            **res.details,
        },
    )


def audit_chain_integrity(
    source: Path | str | Any,
    *,
    genesis_hash: str = GENESIS_HASH,
    missing_ok: bool = False,
) -> Any:
    """Run deterministic Merkle chain integrity auditing via lazy import."""
    from fractalpus.merkle_provenance.chain_integrity_audit import (
        audit_chain_integrity as _audit_chain_integrity,
    )

    return _audit_chain_integrity(
        source,
        genesis_hash=genesis_hash,
        missing_ok=missing_ok,
    )


_REQUIRED_COMPLIANCE_KEYS: tuple[str, ...] = (
    "@context",
    "@type",
    "schema_version",
    "digest_alg",
    "control_mappings",
    "events",
    "merkle_root",
    "leaf_hashes",
    "leaf_proofs",
    "exported_utc",
)


def _check_egress_clean_recursive(value: Any, path: str = "$") -> list[str]:
    from fractalpus.security.egress_redactor import redact_egress_text

    hits: list[str] = []
    if isinstance(value, str):
        res = redact_egress_text(value, fail_closed=True)
        if not res.clean:
            rule_ids = ",".join(h.rule_id for h in res.hits)
            hits.append(f"egress_redaction_hit({rule_ids}) at {path}")
    elif isinstance(value, Mapping):
        for k, v in value.items():
            if isinstance(k, str):
                k_res = redact_egress_text(k, fail_closed=True)
                if not k_res.clean:
                    rule_ids = ",".join(h.rule_id for h in k_res.hits)
                    hits.append(f"egress_redaction_hit({rule_ids}) at {path}.{k}<key>")
            hits.extend(_check_egress_clean_recursive(v, f"{path}.{k}"))
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            hits.extend(_check_egress_clean_recursive(item, f"{path}[{idx}]"))
    return hits


def _parse_iso_timestamp(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def verify_compliance_bundle(
    bundle_or_path: Mapping[str, Any] | Path | str,
) -> VerificationResult:
    """Verify a JSON-LD CNSA 2.0 Merkle compliance bundle completely offline."""
    if isinstance(bundle_or_path, (Path, str)):
        path = Path(bundle_or_path)
        if not path.is_file():
            return VerificationResult(
                valid=False,
                reason=f"compliance bundle file not found: {path.name}",
            )
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            return VerificationResult(
                valid=False,
                reason=f"corrupt compliance bundle JSON: {exc}",
            )
        if not isinstance(loaded, Mapping):
            return VerificationResult(
                valid=False,
                reason="compliance bundle JSON must be an object",
            )
        bundle: Mapping[str, Any] = loaded
    elif isinstance(bundle_or_path, Mapping):
        bundle = bundle_or_path
    else:
        return VerificationResult(
            valid=False,
            reason=f"expected mapping or path, got {type(bundle_or_path).__name__}",
        )

    missing_keys = [key for key in _REQUIRED_COMPLIANCE_KEYS if key not in bundle]
    if missing_keys:
        return VerificationResult(
            valid=False,
            reason="missing required compliance bundle fields",
            details={"missing_keys": missing_keys},
        )

    try:
        alg = normalize_digest_alg(str(bundle["digest_alg"]))
    except ValueError as exc:
        return VerificationResult(valid=False, reason=str(exc))

    privacy_violations = list(scan_hard_privacy_rail(bundle))
    egress_hits = _check_egress_clean_recursive(bundle)
    if privacy_violations or egress_hits:
        return VerificationResult(
            valid=False,
            reason="privacy_rail_violation",
            details={
                "privacy_violations": privacy_violations,
                "egress_hits": egress_hits,
            },
        )

    events = bundle["events"]
    leaf_hashes = bundle["leaf_hashes"]
    leaf_proofs = bundle["leaf_proofs"]
    merkle_root = bundle["merkle_root"]

    if not isinstance(events, list) or not isinstance(leaf_hashes, list) or not isinstance(leaf_proofs, list):
        return VerificationResult(
            valid=False,
            reason="events, leaf_hashes, and leaf_proofs must be lists",
        )
    if len(events) != len(leaf_hashes) or len(events) != len(leaf_proofs):
        return VerificationResult(
            valid=False,
            reason="length mismatch between events, leaf_hashes, and leaf_proofs",
            details={
                "events_len": len(events),
                "leaf_hashes_len": len(leaf_hashes),
                "leaf_proofs_len": len(leaf_proofs),
            },
        )

    prev_ts: datetime | None = None
    for idx, event in enumerate(events):
        if not isinstance(event, Mapping):
            return VerificationResult(
                valid=False,
                reason=f"event at index {idx} must be a mapping",
                details={"index": idx},
            )
        raw_ts = event.get("timestamp_utc") or event.get("timestamp")
        parsed_ts = _parse_iso_timestamp(raw_ts)
        if parsed_ts is None:
            return VerificationResult(
                valid=False,
                reason="invalid_event_timestamp",
                details={"index": idx, "timestamp": raw_ts},
            )
        if prev_ts is not None and parsed_ts < prev_ts:
            return VerificationResult(
                valid=False,
                reason="non_monotonic_timestamp",
                details={
                    "index": idx,
                    "previous_timestamp": prev_ts.isoformat(),
                    "timestamp": parsed_ts.isoformat(),
                },
            )
        prev_ts = parsed_ts

    if not is_valid_digest_hex(merkle_root, alg):
        return VerificationResult(
            valid=False,
            reason="invalid merkle_root hex digest",
            details={"digest_alg": alg},
        )

    recomputed_leaf_hashes = [hash_leaf(event, digest_alg=alg) for event in events]
    tampered_indices: list[int] = []
    for idx, (recomputed, stored) in enumerate(zip(recomputed_leaf_hashes, leaf_hashes)):
        if recomputed != stored:
            tampered_indices.append(idx)

    recomputed_root = compute_merkle_root(recomputed_leaf_hashes, digest_alg=alg)
    if tampered_indices or recomputed_root != merkle_root:
        return VerificationResult(
            valid=False,
            reason="merkle_root_mismatch",
            details={
                "tampered_leaf_index": tampered_indices[0] if tampered_indices else None,
                "tampered_indices": tampered_indices,
                "expected_root": merkle_root,
                "computed_root": recomputed_root,
                "digest_alg": alg,
            },
        )

    for idx, raw_proof in enumerate(leaf_proofs):
        try:
            proof = InclusionProof.from_dict(raw_proof)
        except (KeyError, TypeError, ValueError) as exc:
            return VerificationResult(
                valid=False,
                reason=f"invalid inclusion proof at index {idx}: {exc}",
                details={"index": idx},
            )
        if proof.leaf_hash != recomputed_leaf_hashes[idx] or proof.merkle_root != merkle_root:
            return VerificationResult(
                valid=False,
                reason="merkle_root_mismatch",
                details={
                    "tampered_leaf_index": idx,
                    "tampered_indices": [idx],
                    "digest_alg": alg,
                },
            )
        proof_res = verify_inclusion_proof(proof)
        if not proof_res.valid:
            return VerificationResult(
                valid=False,
                reason=f"inclusion_proof_invalid: {proof_res.reason}",
                details={"index": idx, **proof_res.details},
            )

    return VerificationResult(
        valid=True,
        reason="ok",
        details={
            "digest_alg": alg,
            "legacy_digest": is_legacy_digest(alg),
            "event_count": len(events),
            "merkle_root": recomputed_root,
        },
    )


def verify_sha384_audit_inclusion(
    event: Any,
    proof: AuditInclusionProof | Mapping[str, Any],
    root_hash: str,
) -> VerificationResult:
    """Verify a SHA-384 Merkle audit ledger inclusion proof offline."""
    ok = verify_audit_inclusion_proof(event, proof, root_hash)
    if not ok:
        return VerificationResult(
            valid=False,
            reason="sha384_audit_inclusion_proof_invalid",
            details={"digest_alg": "sha384"},
        )
    proof_len = (
        len(proof.siblings)
        if isinstance(proof, AuditInclusionProof)
        else len(proof.get("siblings", ()))
    )
    return VerificationResult(
        valid=True,
        reason="ok",
        details={
            "digest_alg": "sha384",
            "merkle_root": root_hash,
            "proof_length": proof_len,
        },
    )


def verify_sha384_audit_ledger_file(ledger_path: Path | str) -> LedgerAuditResult:
    """Load and cryptographically verify a persisted SHA-384 audit ledger file."""
    path = Path(ledger_path)
    if not path.exists():
        return LedgerAuditResult(
            valid=False,
            entry_count=0,
            merkle_root=AUDIT_EMPTY_TREE_ROOT,
            failure_seq=None,
            reason=f"audit ledger file not found: {path.name}",
        )
    try:
        ledger = MerkleAuditLedger.load(path)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        return LedgerAuditResult(
            valid=False,
            entry_count=0,
            merkle_root=AUDIT_EMPTY_TREE_ROOT,
            failure_seq=None,
            reason=f"audit ledger verification failed: {exc}",
        )
    if not ledger.verify_chain():
        return LedgerAuditResult(
            valid=False,
            entry_count=len(ledger),
            merkle_root=ledger.root_hash(),
            failure_seq=None,
            reason="audit ledger chain integrity verification failed",
        )
    return LedgerAuditResult(
        valid=True,
        entry_count=len(ledger),
        merkle_root=ledger.root_hash(),
        failure_seq=None,
        reason="ok",
        details={"digest_alg": "sha384"},
    )
