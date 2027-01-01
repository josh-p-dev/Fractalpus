"""Tamper-evident SHA-384 Merkle-chained append-only org audit ledger.

Pure Python 3.10+ stdlib only. Uses RFC 6962 / RFC 9162 domain-separated
SHA-384 hashing (0x00 leaf prefix, 0x01 internal node prefix) to prevent
second-preimage attacks, O(log N) inclusion proofs, sequential chain hashes,
and BOM-less atomic UTF-8 persistence via os.replace.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DIGEST_ALG = "sha384"
DIGEST_HEX_LEN = 96
LEAF_DOMAIN_PREFIX = b"\x00"
INTERNAL_DOMAIN_PREFIX = b"\x01"
EMPTY_TREE_ROOT = hashlib.sha384(b"").hexdigest()
GENESIS_CHAIN_HASH = "0" * DIGEST_HEX_LEN
AUDIT_LEDGER_SCHEMA_VERSION = "1.0"
_HEX_CHARS = frozenset("0123456789abcdef")


def _is_valid_sha384_hex(value: Any) -> bool:
    """Return True iff *value* is a 96-character lowercase SHA-384 hex digest."""
    return (
        isinstance(value, str)
        and len(value) == DIGEST_HEX_LEN
        and all(ch in _HEX_CHARS for ch in value)
    )


def canonical_event_bytes(event: Any) -> bytes:
    """Serialize *event* to deterministic, canonical UTF-8 JSON bytes."""
    return json.dumps(
        event,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def hash_audit_leaf(event: Any) -> str:
    """Compute domain-separated SHA-384 leaf digest: H(0x00 || canonical_json(event))."""
    return hashlib.sha384(LEAF_DOMAIN_PREFIX + canonical_event_bytes(event)).hexdigest()


def hash_audit_node(left_hex: str, right_hex: str) -> str:
    """Compute domain-separated SHA-384 internal digest: H(0x01 || left || right)."""
    if not _is_valid_sha384_hex(left_hex) or not _is_valid_sha384_hex(right_hex):
        raise ValueError("internal node inputs must be 96-char lowercase SHA-384 hex digests")
    return hashlib.sha384(
        INTERNAL_DOMAIN_PREFIX + bytes.fromhex(left_hex) + bytes.fromhex(right_hex)
    ).hexdigest()


def _hash_chain_link(prev_chain_hash: str, leaf_hash: str) -> str:
    """Chain sequential entries using domain-separated SHA-384."""
    return hash_audit_node(prev_chain_hash, leaf_hash)


def _largest_power_of_two_less_than(n: int) -> int:
    """Return the largest power of two strictly less than *n* (requires n >= 2)."""
    power = 1
    while (power << 1) < n:
        power <<= 1
    return power


def _compute_subtree_root(leaves: Sequence[str]) -> str:
    """Compute the RFC 6962 / RFC 9162 binary Merkle root over *leaves*."""
    count = len(leaves)
    if count == 0:
        return EMPTY_TREE_ROOT
    if count == 1:
        return leaves[0]
    split = _largest_power_of_two_less_than(count)
    left = _compute_subtree_root(leaves[:split])
    right = _compute_subtree_root(leaves[split:])
    return hash_audit_node(left, right)


def _build_inclusion_siblings(leaves: Sequence[str], index: int) -> list[tuple[str, str]]:
    """Build O(log N) RFC 6962 sibling list [(side, digest_hex), ...] for *index*."""
    count = len(leaves)
    if count <= 1:
        return []
    split = _largest_power_of_two_less_than(count)
    if index < split:
        path = _build_inclusion_siblings(leaves[:split], index)
        right_root = _compute_subtree_root(leaves[split:])
        path.append(("right", right_root))
        return path
    path = _build_inclusion_siblings(leaves[split:], index - split)
    left_root = _compute_subtree_root(leaves[:split])
    path.append(("left", left_root))
    return path


@dataclass(frozen=True)
class AuditLedgerEntry:
    """Single immutable entry in the SHA-384 Merkle-chained audit ledger."""

    index: int
    timestamp_utc: str
    prev_chain_hash: str
    event: Any
    leaf_hash: str
    chain_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": AUDIT_LEDGER_SCHEMA_VERSION,
            "digest_alg": DIGEST_ALG,
            "index": self.index,
            "timestamp_utc": self.timestamp_utc,
            "prev_chain_hash": self.prev_chain_hash,
            "event": self.event,
            "leaf_hash": self.leaf_hash,
            "chain_hash": self.chain_hash,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AuditLedgerEntry:
        if not isinstance(data, Mapping):
            raise TypeError("entry must be a mapping")
        alg = data.get("digest_alg", DIGEST_ALG)
        if alg != DIGEST_ALG:
            raise ValueError(f"unsupported digest_alg: {alg!r}")
        index = data["index"]
        if isinstance(index, bool) or not isinstance(index, int) or index < 0:
            raise ValueError(f"invalid entry index: {index!r}")
        timestamp_utc = data["timestamp_utc"]
        if not isinstance(timestamp_utc, str) or not timestamp_utc:
            raise ValueError("timestamp_utc must be a non-empty string")
        prev_chain_hash = data["prev_chain_hash"]
        leaf_hash = data["leaf_hash"]
        chain_hash = data["chain_hash"]
        if (
            not _is_valid_sha384_hex(prev_chain_hash)
            or not _is_valid_sha384_hex(leaf_hash)
            or not _is_valid_sha384_hex(chain_hash)
        ):
            raise ValueError("entry digests must be 96-char lowercase SHA-384 hex")
        if "event" not in data:
            raise ValueError("entry missing required 'event' field")
        return cls(
            index=index,
            timestamp_utc=timestamp_utc,
            prev_chain_hash=prev_chain_hash,
            event=data["event"],
            leaf_hash=leaf_hash,
            chain_hash=chain_hash,
        )


@dataclass(frozen=True)
class AuditInclusionProof:
    """O(log N) SHA-384 Merkle inclusion proof for a single audit event."""

    index: int
    tree_size: int
    leaf_hash: str
    merkle_root: str
    siblings: tuple[tuple[str, str], ...]
    digest_alg: str = DIGEST_ALG

    def __len__(self) -> int:
        return len(self.siblings)

    def to_dict(self) -> dict[str, Any]:
        return {
            "digest_alg": self.digest_alg,
            "index": self.index,
            "tree_size": self.tree_size,
            "leaf_hash": self.leaf_hash,
            "merkle_root": self.merkle_root,
            "siblings": [list(item) for item in self.siblings],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AuditInclusionProof:
        if not isinstance(data, Mapping):
            raise TypeError("proof must be a mapping")
        alg = data.get("digest_alg", DIGEST_ALG)
        if alg != DIGEST_ALG:
            raise ValueError(f"unsupported digest_alg: {alg!r}")
        raw_siblings = data["siblings"]
        if not isinstance(raw_siblings, (list, tuple)):
            raise TypeError("siblings must be a sequence")
        parsed_siblings: list[tuple[str, str]] = []
        for item in raw_siblings:
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                raise ValueError("each sibling must be a (side, hash) pair")
            side, digest = item
            if side not in ("left", "right") or not _is_valid_sha384_hex(digest):
                raise ValueError(f"invalid sibling entry: {item!r}")
            parsed_siblings.append((side, digest))
        return cls(
            index=data["index"],
            tree_size=data["tree_size"],
            leaf_hash=data["leaf_hash"],
            merkle_root=data["merkle_root"],
            siblings=tuple(parsed_siblings),
            digest_alg=alg,
        )


def verify_inclusion_proof(
    event: Any,
    proof: AuditInclusionProof | Mapping[str, Any],
    root_hash: str,
) -> bool:
    """Fail-closed O(log N) verification of a SHA-384 Merkle inclusion proof.

    Returns ``True`` iff *event* hashes to the proof's leaf digest, the sibling
    path recomputes *root_hash*, and all structural invariants hold. Returns
    ``False`` on any tampering, mismatch, or malformed input.
    """
    if not _is_valid_sha384_hex(root_hash):
        return False

    try:
        parsed = (
            proof
            if isinstance(proof, AuditInclusionProof)
            else AuditInclusionProof.from_dict(proof)
        )
    except (KeyError, TypeError, ValueError):
        return False

    if parsed.digest_alg != DIGEST_ALG:
        return False
    if isinstance(parsed.tree_size, bool) or not isinstance(parsed.tree_size, int):
        return False
    if isinstance(parsed.index, bool) or not isinstance(parsed.index, int):
        return False
    if parsed.tree_size <= 0 or parsed.index < 0 or parsed.index >= parsed.tree_size:
        return False
    if not _is_valid_sha384_hex(parsed.leaf_hash) or not _is_valid_sha384_hex(
        parsed.merkle_root
    ):
        return False
    if parsed.merkle_root != root_hash:
        return False
    if parsed.tree_size == 1 and parsed.siblings:
        return False
    if parsed.tree_size > 1 and not parsed.siblings:
        return False

    try:
        computed_leaf = hash_audit_leaf(event)
    except (TypeError, ValueError):
        return False
    if computed_leaf != parsed.leaf_hash:
        return False

    current = computed_leaf
    for item in parsed.siblings:
        if not isinstance(item, (tuple, list)) or len(item) != 2:
            return False
        side, sibling_hex = item
        if not _is_valid_sha384_hex(sibling_hex):
            return False
        if side == "right":
            current = hash_audit_node(current, sibling_hex)
        elif side == "left":
            current = hash_audit_node(sibling_hex, current)
        else:
            return False

    return current == root_hash


class MerkleAuditLedger:
    """Append-only SHA-384 Merkle-chained audit ledger with atomic persistence."""

    def __init__(self, ledger_path: Path | str | None = None) -> None:
        self._path: Path | None = Path(ledger_path) if ledger_path is not None else None
        self._entries: list[AuditLedgerEntry] = []
        self._leaf_hashes: list[str] = []
        self._cached_root: str = EMPTY_TREE_ROOT
        if self._path is not None and self._path.exists():
            self._load_from_disk(self._path)

    def __len__(self) -> int:
        return len(self._entries)

    @property
    def entries(self) -> tuple[AuditLedgerEntry, ...]:
        """Return an immutable snapshot of all recorded ledger entries."""
        return tuple(self._entries)

    @property
    def path(self) -> Path | None:
        return self._path

    def append_event(
        self,
        event: Any,
        *,
        timestamp_utc: str | None = None,
        persist: bool = True,
    ) -> AuditLedgerEntry:
        """Append *event* to the Merkle-chained ledger and return its entry."""
        # Validate and canonicalize round-trip so stored payload matches bytes hashed.
        canonical_raw = canonical_event_bytes(event)
        normalized_event = json.loads(canonical_raw.decode("utf-8"))
        leaf_hash = hashlib.sha384(LEAF_DOMAIN_PREFIX + canonical_raw).hexdigest()
        prev_chain_hash = (
            self._entries[-1].chain_hash if self._entries else GENESIS_CHAIN_HASH
        )
        chain_hash = _hash_chain_link(prev_chain_hash, leaf_hash)
        ts = timestamp_utc or datetime.now(timezone.utc).isoformat()
        entry = AuditLedgerEntry(
            index=len(self._entries),
            timestamp_utc=ts,
            prev_chain_hash=prev_chain_hash,
            event=normalized_event,
            leaf_hash=leaf_hash,
            chain_hash=chain_hash,
        )
        self._entries.append(entry)
        self._leaf_hashes.append(leaf_hash)
        self._cached_root = _compute_subtree_root(self._leaf_hashes)
        if persist and self._path is not None:
            self.save(self._path)
        return entry

    def root_hash(self) -> str:
        """Return the current 96-character lowercase SHA-384 Merkle root digest."""
        return self._cached_root

    def generate_inclusion_proof(self, index: int) -> AuditInclusionProof:
        """Generate an O(log N) SHA-384 Merkle inclusion proof for leaf *index*."""
        if isinstance(index, bool) or not isinstance(index, int):
            raise TypeError("index must be an integer")
        tree_size = len(self._leaf_hashes)
        if tree_size == 0:
            raise IndexError("cannot generate inclusion proof for empty ledger")
        if index < 0 or index >= tree_size:
            raise IndexError(f"index {index} out of bounds for tree_size {tree_size}")
        siblings = tuple(_build_inclusion_siblings(self._leaf_hashes, index))
        return AuditInclusionProof(
            index=index,
            tree_size=tree_size,
            leaf_hash=self._leaf_hashes[index],
            merkle_root=self._cached_root,
            siblings=siblings,
            digest_alg=DIGEST_ALG,
        )

    @staticmethod
    def verify_inclusion_proof(
        event: Any,
        proof: AuditInclusionProof | Mapping[str, Any],
        root_hash: str,
    ) -> bool:
        """Verify an inclusion proof against *event* and *root_hash* (fail-closed)."""
        return verify_inclusion_proof(event, proof, root_hash)

    def audit_consent_receipt(
        self,
        receipt: Any,
        proof: AuditInclusionProof | Mapping[str, Any],
        *,
        expected_pack_sha256: str | None = None,
        expected_sha384: str | None = None,
        now_utc: datetime | str | None = None,
    ) -> Any:
        """Audit a single consent receipt against this ledger's current root hash."""
        from fractalpus.merkle_provenance.consent_receipt_auditor import (
            ConsentReceiptAuditor,
        )

        return ConsentReceiptAuditor().audit_receipt(
            receipt,
            proof,
            self._cached_root,
            expected_pack_sha256=expected_pack_sha256,
            expected_sha384=expected_sha384,
            now_utc=now_utc,
        )

    def audit_multi_repo_consent_receipts(
        self,
        items: Sequence[Any],
        *,
        ledger_roots: Mapping[str, str] | None = None,
        now_utc: datetime | str | None = None,
    ) -> Any:
        """Audit consent receipts across one or more repos using this ledger's root."""
        from fractalpus.merkle_provenance.consent_receipt_auditor import (
            ConsentReceiptAuditor,
        )

        return ConsentReceiptAuditor().audit_multi_repo_receipts(
            items,
            root_hash=None if ledger_roots is not None else self._cached_root,
            ledger_roots=ledger_roots,
            now_utc=now_utc,
        )

    def verify_chain(self) -> bool:
        """Recompute and verify all leaf digests, chain links, and indices."""
        prev_hash = GENESIS_CHAIN_HASH
        recomputed_leaves: list[str] = []
        for expected_idx, entry in enumerate(self._entries):
            if entry.index != expected_idx:
                return False
            if entry.prev_chain_hash != prev_hash:
                return False
            try:
                expected_leaf = hash_audit_leaf(entry.event)
            except (TypeError, ValueError):
                return False
            if entry.leaf_hash != expected_leaf:
                return False
            expected_chain = _hash_chain_link(prev_hash, expected_leaf)
            if entry.chain_hash != expected_chain:
                return False
            prev_hash = expected_chain
            recomputed_leaves.append(expected_leaf)
        return _compute_subtree_root(recomputed_leaves) == self._cached_root

    def save(self, path: Path | str | None = None) -> Path:
        """Atomically persist the ledger as BOM-less UTF-8 JSONL via os.replace."""
        target = Path(path) if path is not None else self._path
        if target is None:
            raise ValueError("ledger path must be provided to save()")
        target.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            json.dumps(
                entry.to_dict(),
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            )
            + "\n"
            for entry in self._entries
        ]
        payload = "".join(lines).encode("utf-8")
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=target.parent,
                prefix=f".{target.name}.",
                suffix=".tmp",
                delete=False,
            ) as tmp_fh:
                tmp_path = tmp_fh.name
                tmp_fh.write(payload)
                tmp_fh.flush()
                os.fsync(tmp_fh.fileno())
            os.replace(tmp_path, target)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
        self._path = target
        return target

    def _load_from_disk(self, path: Path) -> None:
        raw_bytes = path.read_bytes()
        if raw_bytes.startswith(b"\xef\xbb\xbf"):
            raise ValueError("UTF-8 BOM is forbidden in audit ledger files")
        text = raw_bytes.decode("utf-8")
        entries: list[AuditLedgerEntry] = []
        leaves: list[str] = []
        prev_hash = GENESIS_CHAIN_HASH
        for line_num, line in enumerate(text.splitlines(), start=1):
            if not line.strip():
                continue
            obj = json.loads(line)
            entry = AuditLedgerEntry.from_dict(obj)
            if entry.index != len(entries):
                raise ValueError(
                    f"non-monotonic index at line {line_num}: expected {len(entries)}, got {entry.index}"
                )
            if entry.prev_chain_hash != prev_hash:
                raise ValueError(f"hash-chain break at line {line_num}")
            expected_leaf = hash_audit_leaf(entry.event)
            if entry.leaf_hash != expected_leaf:
                raise ValueError(f"leaf hash mismatch at line {line_num}")
            expected_chain = _hash_chain_link(prev_hash, expected_leaf)
            if entry.chain_hash != expected_chain:
                raise ValueError(f"chain hash mismatch at line {line_num}")
            prev_hash = expected_chain
            entries.append(entry)
            leaves.append(expected_leaf)
        self._entries = entries
        self._leaf_hashes = leaves
        self._cached_root = _compute_subtree_root(leaves)

    @classmethod
    def load(cls, path: Path | str) -> MerkleAuditLedger:
        """Load and strictly verify a persisted audit ledger from *path*."""
        ledger_path = Path(path)
        if not ledger_path.exists():
            raise FileNotFoundError(f"audit ledger not found: {ledger_path.name}")
        return cls(ledger_path)


__all__ = [
    "AUDIT_LEDGER_SCHEMA_VERSION",
    "DIGEST_ALG",
    "DIGEST_HEX_LEN",
    "EMPTY_TREE_ROOT",
    "GENESIS_CHAIN_HASH",
    "INTERNAL_DOMAIN_PREFIX",
    "LEAF_DOMAIN_PREFIX",
    "AuditInclusionProof",
    "AuditLedgerEntry",
    "MerkleAuditLedger",
    "canonical_event_bytes",
    "hash_audit_leaf",
    "hash_audit_node",
    "verify_inclusion_proof",
]
