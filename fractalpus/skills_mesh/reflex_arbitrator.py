"""Causal cycle-breaker, semantic-delta deduplicator, and priority arbitrator for skills mesh reflexes.

Pure stdlib, event-driven, zero wall-clock polling, zero hardcoded skill registries,
and zero invented default caps.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

ChainNode = tuple[str, str, str]  # (root, capability_name, envelope_id)
ArbitrationStatus = Literal[
    "accepted",
    "blocked_cycle",
    "deduplicated",
    "blocked_depth",
]


def _json_default(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray)):
        return {"__bytes_hex__": value.hex()}
    if isinstance(value, (set, frozenset)):
        return sorted((repr(item) for item in value))
    return str(value)


def canonical_payload_hash(payload: Any) -> str:
    """Return a deterministic SHA-256 hex digest for an arbitrary payload."""
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=_json_default,
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def detect_cycle(
    identity: ChainNode,
    visited_chain: Sequence[ChainNode],
) -> ChainNode | None:
    """Return the offending chain node if ``identity`` already appears in ``visited_chain``."""
    if identity in visited_chain:
        return identity
    return None


@dataclass(frozen=True, slots=True)
class ReflexCandidate:
    """A single candidate autonomic reflex competing to execute on a lifecycle event."""

    root: str
    capability_name: str
    envelope_id: str
    event_surface: str
    payload: Any = None
    priority: int = 0
    visited_chain: tuple[ChainNode, ...] = ()
    payload_hash: str | None = None

    def identity(self) -> ChainNode:
        """Return the causal cycle identity tuple ``(root, capability_name, envelope_id)``."""
        return (self.root, self.capability_name, self.envelope_id)

    def canonical_hash(self) -> str:
        """Return the precomputed payload hash or compute a canonical SHA-256 digest."""
        if self.payload_hash:
            return self.payload_hash
        return canonical_payload_hash(self.payload)

    def next_visited_chain(self) -> tuple[ChainNode, ...]:
        """Return the causal chain extended with this candidate's identity."""
        return (*self.visited_chain, self.identity())


@dataclass(frozen=True, slots=True)
class ArbitrationReceipt:
    """Structured decision receipt emitted for every accepted or suppressed reflex candidate."""

    status: ArbitrationStatus
    accepted: bool
    root: str
    capability_name: str
    envelope_id: str
    event_surface: str
    priority: int
    payload_hash: str
    reason: str
    identity: ChainNode
    visited_chain: tuple[ChainNode, ...]
    cycle_node: ChainNode | None = None
    rank: int | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation of this receipt."""
        return {
            "status": self.status,
            "accepted": self.accepted,
            "root": self.root,
            "capability_name": self.capability_name,
            "envelope_id": self.envelope_id,
            "event_surface": self.event_surface,
            "priority": self.priority,
            "payload_hash": self.payload_hash,
            "reason": self.reason,
            "identity": list(self.identity),
            "visited_chain": [list(node) for node in self.visited_chain],
            "cycle_node": list(self.cycle_node) if self.cycle_node is not None else None,
            "rank": self.rank,
        }


@dataclass(frozen=True, slots=True)
class ArbitrationBatchResult:
    """Ordered result of arbitrating one or more concurrent reflex candidates."""

    accepted: tuple[ReflexCandidate, ...]
    suppressed: tuple[ReflexCandidate, ...]
    receipts: tuple[ArbitrationReceipt, ...]

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable summary of the arbitration batch."""
        return {
            "accepted_count": len(self.accepted),
            "suppressed_count": len(self.suppressed),
            "accepted": [
                {
                    "root": c.root,
                    "capability_name": c.capability_name,
                    "envelope_id": c.envelope_id,
                    "event_surface": c.event_surface,
                    "priority": c.priority,
                }
                for c in self.accepted
            ],
            "suppressed": [
                {
                    "root": c.root,
                    "capability_name": c.capability_name,
                    "envelope_id": c.envelope_id,
                    "event_surface": c.event_surface,
                    "priority": c.priority,
                }
                for c in self.suppressed
            ],
            "receipts": [r.to_dict() for r in self.receipts],
        }


def _candidate_sort_key(candidate: ReflexCandidate) -> tuple[int, str, str, str, str]:
    return (
        -candidate.priority,
        candidate.capability_name,
        candidate.envelope_id,
        candidate.root,
        candidate.event_surface,
    )


class ReflexArbitrator:
    """Event-driven arbitrator preventing reflex storms and infinite causal loops.

    Enforces:
    1. Causal cycle detection via ``visited_chain`` over ``(root, capability_name, envelope_id)``.
    2. Semantic-delta deduplication via canonical SHA-256 payload hashing.
    3. Deterministic priority ordering with stable tie-breaking across concurrent candidates.
    4. Optional caller-supplied ``max_depth`` safety bound (unbounded by default).
    """

    def __init__(
        self,
        *,
        max_depth: int | None = None,
        scope_dedup_by_root: bool = True,
    ) -> None:
        if max_depth is not None and (
            isinstance(max_depth, bool) or not isinstance(max_depth, int) or max_depth < 0
        ):
            raise ValueError(f"max_depth must be a non-negative int or None, got {max_depth!r}")
        self.max_depth = max_depth
        self.scope_dedup_by_root = scope_dedup_by_root
        self._last_payload_hashes: dict[tuple[str, ...], str] = {}

    def _dedup_key(self, candidate: ReflexCandidate) -> tuple[str, ...]:
        if self.scope_dedup_by_root:
            return (candidate.root, candidate.capability_name, candidate.event_surface)
        return (candidate.capability_name, candidate.event_surface)

    def _evaluate_with_state(
        self,
        candidate: ReflexCandidate,
        hash_state: dict[tuple[str, ...], str],
        *,
        rank: int | None = None,
    ) -> ArbitrationReceipt:
        identity = candidate.identity()
        digest = candidate.canonical_hash()
        chain = tuple(candidate.visited_chain)

        cycle_node = detect_cycle(identity, chain)
        if cycle_node is not None:
            offending_chain = (*chain, identity)
            return ArbitrationReceipt(
                status="blocked_cycle",
                accepted=False,
                root=candidate.root,
                capability_name=candidate.capability_name,
                envelope_id=candidate.envelope_id,
                event_surface=candidate.event_surface,
                priority=candidate.priority,
                payload_hash=digest,
                reason=f"causal cycle detected re-entering {cycle_node!r}",
                identity=identity,
                visited_chain=offending_chain,
                cycle_node=cycle_node,
                rank=rank,
            )

        if self.max_depth is not None and len(chain) >= self.max_depth:
            return ArbitrationReceipt(
                status="blocked_depth",
                accepted=False,
                root=candidate.root,
                capability_name=candidate.capability_name,
                envelope_id=candidate.envelope_id,
                event_surface=candidate.event_surface,
                priority=candidate.priority,
                payload_hash=digest,
                reason=f"causal chain depth {len(chain)} reached caller max_depth={self.max_depth}",
                identity=identity,
                visited_chain=chain,
                rank=rank,
            )

        key = self._dedup_key(candidate)
        if hash_state.get(key) == digest:
            return ArbitrationReceipt(
                status="deduplicated",
                accepted=False,
                root=candidate.root,
                capability_name=candidate.capability_name,
                envelope_id=candidate.envelope_id,
                event_surface=candidate.event_surface,
                priority=candidate.priority,
                payload_hash=digest,
                reason=f"identical payload hash already observed for {key!r}",
                identity=identity,
                visited_chain=chain,
                rank=rank,
            )

        hash_state[key] = digest
        return ArbitrationReceipt(
            status="accepted",
            accepted=True,
            root=candidate.root,
            capability_name=candidate.capability_name,
            envelope_id=candidate.envelope_id,
            event_surface=candidate.event_surface,
            priority=candidate.priority,
            payload_hash=digest,
            reason="accepted",
            identity=identity,
            visited_chain=(*chain, identity),
            rank=rank,
        )

    def evaluate_one(
        self,
        candidate: ReflexCandidate,
        *,
        record: bool = True,
    ) -> ArbitrationReceipt:
        """Evaluate a single candidate reflex against cycle, depth, and semantic-delta rules."""
        state = self._last_payload_hashes if record else dict(self._last_payload_hashes)
        return self._evaluate_with_state(candidate, state, rank=0)

    def arbitrate(
        self,
        candidates: Sequence[ReflexCandidate],
        *,
        record: bool = True,
    ) -> ArbitrationBatchResult:
        """Arbitrate concurrent candidate reflexes in deterministic priority order."""
        ordered = sorted(candidates, key=_candidate_sort_key)
        state = self._last_payload_hashes if record else dict(self._last_payload_hashes)

        accepted: list[ReflexCandidate] = []
        suppressed: list[ReflexCandidate] = []
        receipts: list[ArbitrationReceipt] = []

        for rank, candidate in enumerate(ordered):
            receipt = self._evaluate_with_state(candidate, state, rank=rank)
            receipts.append(receipt)
            if receipt.accepted:
                accepted.append(candidate)
            else:
                suppressed.append(candidate)

        return ArbitrationBatchResult(
            accepted=tuple(accepted),
            suppressed=tuple(suppressed),
            receipts=tuple(receipts),
        )

    def reset_dedup(self) -> None:
        """Clear recorded semantic-delta hashes."""
        self._last_payload_hashes.clear()


__all__ = [
    "ArbitrationBatchResult",
    "ArbitrationReceipt",
    "ArbitrationStatus",
    "ChainNode",
    "ReflexArbitrator",
    "ReflexCandidate",
    "canonical_payload_hash",
    "detect_cycle",
]
