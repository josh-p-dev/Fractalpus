"""Transitive Auto-Retraction Engine & Blast-Radius Closure Store.

Maintains a directed belief dependency graph (``premise -> dependent``) and
performs deterministic transitive auto-retraction when a root claim is refuted:

- Computes the exact downstream BFS closure and counts cycles with a 3-color
  DFS over the reachable subgraph (diamond DAGs report ``0`` cycles while
  cycles such as ``X -> Y -> Z -> X`` terminate deterministically with
  ``cycles_encountered >= 1``).
- Retracts every affected belief atomically in-memory with reason, canonical
  UTC ISO-8601 expiry, root claim reference, and receipt ID while leaving
  unrelated beliefs active and untouched.
- Optionally records supersession edges on an attached
  :class:`BeliefSupersessionGraph` (without touching disk when unattached).
- Issues HMAC-SHA256 signed :class:`RetractionBlastReceiptV1` receipts over
  canonical JSON payloads.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import tempfile
import uuid
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.consolidation.supersession_graph import (
    BeliefSupersessionGraph,
    format_utc_iso,
    parse_iso8601_utc,
)

SCHEMA_VERSION_RECEIPT = "RetractionBlastReceiptV1"
SCHEMA_VERSION_STATE = "TransitiveAutoRetractionStateV1"
DEFAULT_HMAC_KEY = "fractalpus:retraction-receipt:v1"

_WHITE = 0
_GRAY = 1
_BLACK = 2

_VALID_STATUSES = frozenset({"active", "retracted"})


class PoisonedBeliefError(RuntimeError):
    """Raised when attempting to use a retracted or unknown belief as active."""


def _utc_now_iso() -> str:
    return format_utc_iso(datetime.now(timezone.utc))


def _require_non_negative_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field_name} must be a non-negative integer, got {value!r}")
    if value < 0:
        raise ValueError(f"{field_name} must be >= 0, got {value}")
    return value


def _require_non_empty_str(value: Any, field_name: str) -> str:
    text = str(value if value is not None else "").strip()
    if not text:
        raise ValueError(f"{field_name} must be a non-empty string")
    return text


def _dedupe_preserve_order(items: Sequence[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    ordered: list[str] = []
    for item in items:
        clean = str(item).strip()
        if not clean or clean in seen:
            continue
        seen.add(clean)
        ordered.append(clean)
    return tuple(ordered)


def _canonical_json_bytes(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _sign_payload(payload: Mapping[str, Any], hmac_key: str | None = None) -> str:
    key = (hmac_key if hmac_key is not None else DEFAULT_HMAC_KEY).encode("utf-8")
    return hmac.new(key, _canonical_json_bytes(payload), hashlib.sha256).hexdigest()


@dataclass(frozen=True)
class BeliefNode:
    """Immutable snapshot of a single belief node in the dependency graph."""

    claim_id: str
    statement: str
    premise_ids: tuple[str, ...]
    evidence_digest: str
    status: str
    retraction_reason: str | None = None
    retraction_expiry_utc: str | None = None
    retracted_by_root: str | None = None
    retraction_receipt_id: str | None = None
    created_at_utc: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim_id": self.claim_id,
            "statement": self.statement,
            "premise_ids": list(self.premise_ids),
            "evidence_digest": self.evidence_digest,
            "status": self.status,
            "retraction_reason": self.retraction_reason,
            "retraction_expiry_utc": self.retraction_expiry_utc,
            "retracted_by_root": self.retracted_by_root,
            "retraction_receipt_id": self.retraction_receipt_id,
            "created_at_utc": self.created_at_utc,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BeliefNode:
        if not isinstance(data, Mapping):
            raise ValueError("BeliefNode record must be a mapping")
        claim_id = _require_non_empty_str(data.get("claim_id"), "claim_id")
        statement = _require_non_empty_str(data.get("statement"), "statement")
        raw_premises = data.get("premise_ids", ())
        if isinstance(raw_premises, (str, bytes)) or not isinstance(raw_premises, Sequence):
            raise ValueError("premise_ids must be a sequence of strings")
        premise_ids = _dedupe_preserve_order(raw_premises)
        status = str(data.get("status", "active")).strip()
        if status not in _VALID_STATUSES:
            raise ValueError(f"Invalid BeliefNode status {status!r}; expected one of {sorted(_VALID_STATUSES)}")
        raw_metadata = data.get("metadata")
        metadata = dict(raw_metadata) if isinstance(raw_metadata, Mapping) else {}
        return cls(
            claim_id=claim_id,
            statement=statement,
            premise_ids=premise_ids,
            evidence_digest=str(data.get("evidence_digest") or "").strip(),
            status=status,
            retraction_reason=(
                str(data["retraction_reason"]) if data.get("retraction_reason") is not None else None
            ),
            retraction_expiry_utc=(
                str(data["retraction_expiry_utc"])
                if data.get("retraction_expiry_utc") is not None
                else None
            ),
            retracted_by_root=(
                str(data["retracted_by_root"]) if data.get("retracted_by_root") is not None else None
            ),
            retraction_receipt_id=(
                str(data["retraction_receipt_id"])
                if data.get("retraction_receipt_id") is not None
                else None
            ),
            created_at_utc=str(data.get("created_at_utc") or "").strip(),
            metadata=metadata,
        )


@dataclass(frozen=True)
class RetractionBlastReceiptV1:
    """Signed receipt summarizing a transitive auto-retraction operation."""

    receipt_id: str
    root_claim_id: str
    refutation_evidence_digest: str
    reason: str
    expiry_utc: str
    retracted_claim_ids: tuple[str, ...]
    retracted_count: int
    untouched_active_count: int
    supersession_edges_recorded: int
    cycles_encountered: int
    issued_at_utc: str
    signature_hmac_sha256: str
    schema_version: str = SCHEMA_VERSION_RECEIPT

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "receipt_id": self.receipt_id,
            "root_claim_id": self.root_claim_id,
            "refutation_evidence_digest": self.refutation_evidence_digest,
            "reason": self.reason,
            "expiry_utc": self.expiry_utc,
            "retracted_claim_ids": list(self.retracted_claim_ids),
            "retracted_count": self.retracted_count,
            "untouched_active_count": self.untouched_active_count,
            "supersession_edges_recorded": self.supersession_edges_recorded,
            "cycles_encountered": self.cycles_encountered,
            "issued_at_utc": self.issued_at_utc,
            "signature_hmac_sha256": self.signature_hmac_sha256,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RetractionBlastReceiptV1:
        if not isinstance(data, Mapping):
            raise ValueError("RetractionBlastReceiptV1 record must be a mapping")
        raw_retracted = data.get("retracted_claim_ids", ())
        if isinstance(raw_retracted, (str, bytes)) or not isinstance(raw_retracted, Sequence):
            raise ValueError("retracted_claim_ids must be a sequence of strings")
        retracted_claim_ids = tuple(str(cid) for cid in raw_retracted)
        retracted_count = _require_non_negative_int(data.get("retracted_count"), "retracted_count")
        untouched_active_count = _require_non_negative_int(
            data.get("untouched_active_count"), "untouched_active_count"
        )
        supersession_edges_recorded = _require_non_negative_int(
            data.get("supersession_edges_recorded"), "supersession_edges_recorded"
        )
        cycles_encountered = _require_non_negative_int(
            data.get("cycles_encountered"), "cycles_encountered"
        )
        if len(retracted_claim_ids) != retracted_count:
            raise ValueError(
                f"retracted_count ({retracted_count}) does not match "
                f"len(retracted_claim_ids) ({len(retracted_claim_ids)})"
            )
        expiry_utc = _require_non_empty_str(data.get("expiry_utc"), "expiry_utc")
        parse_iso8601_utc(expiry_utc, field_name="expiry_utc")
        issued_at_utc = _require_non_empty_str(data.get("issued_at_utc"), "issued_at_utc")
        parse_iso8601_utc(issued_at_utc, field_name="issued_at_utc")
        return cls(
            receipt_id=_require_non_empty_str(data.get("receipt_id"), "receipt_id"),
            root_claim_id=_require_non_empty_str(data.get("root_claim_id"), "root_claim_id"),
            refutation_evidence_digest=str(data.get("refutation_evidence_digest") or "").strip(),
            reason=_require_non_empty_str(data.get("reason"), "reason"),
            expiry_utc=expiry_utc,
            retracted_claim_ids=retracted_claim_ids,
            retracted_count=retracted_count,
            untouched_active_count=untouched_active_count,
            supersession_edges_recorded=supersession_edges_recorded,
            cycles_encountered=cycles_encountered,
            issued_at_utc=issued_at_utc,
            signature_hmac_sha256=str(data.get("signature_hmac_sha256") or ""),
            schema_version=str(data.get("schema_version") or SCHEMA_VERSION_RECEIPT),
        )

    def verify_signature(self, hmac_key: str | None = None) -> bool:
        payload = self.to_dict()
        payload.pop("signature_hmac_sha256", None)
        expected = _sign_payload(payload, hmac_key)
        return hmac.compare_digest(expected, self.signature_hmac_sha256)


class BeliefDependencyGraph:
    """Directed graph mapping ``premise_id -> set(dependent_claim_ids)``."""

    def __init__(self) -> None:
        self._claims: dict[str, BeliefNode] = {}
        self._premises: dict[str, tuple[str, ...]] = {}
        self._dependents: dict[str, set[str]] = {}

    def _set_node(self, node: BeliefNode) -> None:
        previous_premises = self._premises.get(node.claim_id, ())
        for old_premise in previous_premises:
            dep_set = self._dependents.get(old_premise)
            if dep_set is not None:
                dep_set.discard(node.claim_id)
                if not dep_set:
                    self._dependents.pop(old_premise, None)

        self._claims[node.claim_id] = node
        self._premises[node.claim_id] = node.premise_ids
        for premise_id in node.premise_ids:
            self._dependents.setdefault(premise_id, set()).add(node.claim_id)

    def add_claim(
        self,
        claim_id: str,
        statement: str,
        *,
        premise_ids: Sequence[str] = (),
        evidence_digest: str = "",
        metadata: Mapping[str, Any] | None = None,
    ) -> BeliefNode:
        clean_id = _require_non_empty_str(claim_id, "claim_id")
        clean_statement = _require_non_empty_str(statement, "statement")
        deduped_premises = _dedupe_preserve_order(premise_ids)
        node = BeliefNode(
            claim_id=clean_id,
            statement=clean_statement,
            premise_ids=deduped_premises,
            evidence_digest=str(evidence_digest or "").strip(),
            status="active",
            created_at_utc=_utc_now_iso(),
            metadata=dict(metadata) if metadata is not None else {},
        )
        self._set_node(node)
        return node

    def replace_node(self, node: BeliefNode) -> None:
        """Replace an existing node while preserving adjacency indexes."""
        if node.claim_id not in self._claims:
            raise KeyError(f"Unknown claim_id: {node.claim_id!r}")
        self._set_node(node)

    def get_claim(self, claim_id: str) -> BeliefNode | None:
        return self._claims.get(claim_id)

    def list_claims(self) -> list[BeliefNode]:
        return [self._claims[cid] for cid in sorted(self._claims)]

    def _sorted_registered_dependents(self, claim_id: str) -> list[str]:
        return sorted(dep for dep in self._dependents.get(claim_id, ()) if dep in self._claims)

    def compute_blast_radius(self, root_claim_id: str) -> dict[str, Any]:
        if root_claim_id not in self._claims:
            raise KeyError(f"Claim {root_claim_id!r} is not registered")

        # Deterministic BFS closure for exact downstream hop distances.
        hop_distances: dict[str, int] = {root_claim_id: 0}
        affected: list[str] = [root_claim_id]
        queue: deque[str] = deque([root_claim_id])
        while queue:
            current = queue.popleft()
            next_hop = hop_distances[current] + 1
            for neighbor in self._sorted_registered_dependents(current):
                if neighbor not in hop_distances:
                    hop_distances[neighbor] = next_hop
                    affected.append(neighbor)
                    queue.append(neighbor)

        # Iterative 3-color DFS over the reachable subgraph to count back-edges accurately.
        color: dict[str, int] = {root_claim_id: _GRAY}
        stack: list[tuple[str, list[str], int]] = [
            (root_claim_id, self._sorted_registered_dependents(root_claim_id), 0)
        ]
        cycles_encountered = 0

        while stack:
            node, neighbors, idx = stack[-1]
            if idx < len(neighbors):
                stack[-1] = (node, neighbors, idx + 1)
                nxt = neighbors[idx]
                nxt_color = color.get(nxt, _WHITE)
                if nxt_color == _GRAY:
                    cycles_encountered += 1
                elif nxt_color == _WHITE:
                    color[nxt] = _GRAY
                    stack.append((nxt, self._sorted_registered_dependents(nxt), 0))
            else:
                color[node] = _BLACK
                stack.pop()

        affected_set = set(affected)
        untouched = sorted(cid for cid in self._claims if cid not in affected_set)
        return {
            "root_claim_id": root_claim_id,
            "affected_claim_ids": affected,
            "hop_distances": hop_distances,
            "cycles_encountered": cycles_encountered,
            "untouched_claim_ids": untouched,
        }

    def to_dict(self) -> dict[str, Any]:
        return {"claims": [node.to_dict() for node in self.list_claims()]}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BeliefDependencyGraph:
        if not isinstance(data, Mapping):
            raise ValueError("BeliefDependencyGraph record must be a mapping")
        graph = cls()
        raw_claims = data.get("claims", ())
        if isinstance(raw_claims, (str, bytes)) or not isinstance(raw_claims, Sequence):
            raise ValueError("claims must be a sequence of belief node records")
        for item in raw_claims:
            node = BeliefNode.from_dict(item)
            graph._set_node(node)
        return graph


class TransitiveAutoRetractionEngine:
    """Orchestrates blast-radius previews, transitive retraction, and signed receipts."""

    def __init__(
        self,
        graph: BeliefDependencyGraph | None = None,
        *,
        supersession_graph: BeliefSupersessionGraph | Any | None = None,
        hmac_key: str | None = None,
        state_path: str | Path | None = None,
    ) -> None:
        self._graph = graph if graph is not None else BeliefDependencyGraph()
        self._supersession_graph = supersession_graph
        self._hmac_key = hmac_key
        self._state_path = Path(state_path) if state_path is not None else None
        self._receipts: list[RetractionBlastReceiptV1] = []

    def register_claim(
        self,
        claim_id: str,
        statement: str,
        *,
        premise_ids: Sequence[str] = (),
        evidence_digest: str = "",
        metadata: Mapping[str, Any] | None = None,
    ) -> BeliefNode:
        return self._graph.add_claim(
            claim_id,
            statement,
            premise_ids=premise_ids,
            evidence_digest=evidence_digest,
            metadata=metadata,
        )

    def preview_blast_radius(self, root_claim_id: str) -> dict[str, Any]:
        return self._graph.compute_blast_radius(root_claim_id)

    def retract_claim(
        self,
        root_claim_id: str,
        *,
        reason: str,
        expiry_utc: str,
        refutation_evidence_digest: str = "",
        contradicted_by_claim_id: str | None = None,
    ) -> RetractionBlastReceiptV1:
        clean_reason = _require_non_empty_str(reason, "reason")
        canonical_expiry_utc = format_utc_iso(
            parse_iso8601_utc(_require_non_empty_str(expiry_utc, "expiry_utc"), field_name="expiry_utc")
        )
        clean_evidence_digest = str(refutation_evidence_digest or "").strip()
        clean_contradicted_by = (
            contradicted_by_claim_id.strip() if contradicted_by_claim_id is not None else ""
        )

        blast = self._graph.compute_blast_radius(root_claim_id)
        affected_ids: list[str] = list(blast["affected_claim_ids"])
        affected_set = set(affected_ids)
        receipt_id = f"retract-{uuid.uuid4().hex[:16]}"
        issued_at_utc = _utc_now_iso()

        for cid in affected_ids:
            existing = self._graph.get_claim(cid)
            if existing is None:
                continue
            retracted_node = replace(
                existing,
                status="retracted",
                retraction_reason=clean_reason,
                retraction_expiry_utc=canonical_expiry_utc,
                retracted_by_root=root_claim_id,
                retraction_receipt_id=receipt_id,
            )
            self._graph.replace_node(retracted_node)

        untouched_active_count = sum(
            1
            for node in self._graph.list_claims()
            if node.claim_id not in affected_set and node.status == "active"
        )

        supersession_edges_recorded = 0
        if self._supersession_graph is not None:
            for cid in affected_ids:
                superseded_by = (
                    clean_contradicted_by
                    if clean_contradicted_by and clean_contradicted_by != cid
                    else f"retracted:{receipt_id}"
                )
                self._supersession_graph.add_edge(
                    cid,
                    superseded_by,
                    reason=clean_reason,
                    expiry_utc=canonical_expiry_utc,
                    evidence_digest=clean_evidence_digest,
                )
                supersession_edges_recorded += 1

        unsigned_payload: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION_RECEIPT,
            "receipt_id": receipt_id,
            "root_claim_id": root_claim_id,
            "refutation_evidence_digest": clean_evidence_digest,
            "reason": clean_reason,
            "expiry_utc": canonical_expiry_utc,
            "retracted_claim_ids": list(affected_ids),
            "retracted_count": len(affected_ids),
            "untouched_active_count": untouched_active_count,
            "supersession_edges_recorded": supersession_edges_recorded,
            "cycles_encountered": int(blast["cycles_encountered"]),
            "issued_at_utc": issued_at_utc,
        }
        signature = _sign_payload(unsigned_payload, self._hmac_key)

        receipt = RetractionBlastReceiptV1(
            receipt_id=receipt_id,
            root_claim_id=root_claim_id,
            refutation_evidence_digest=clean_evidence_digest,
            reason=clean_reason,
            expiry_utc=canonical_expiry_utc,
            retracted_claim_ids=tuple(affected_ids),
            retracted_count=len(affected_ids),
            untouched_active_count=untouched_active_count,
            supersession_edges_recorded=supersession_edges_recorded,
            cycles_encountered=int(blast["cycles_encountered"]),
            issued_at_utc=issued_at_utc,
            signature_hmac_sha256=signature,
            schema_version=SCHEMA_VERSION_RECEIPT,
        )
        self._receipts.append(receipt)
        return receipt

    def query_belief(self, claim_id: str) -> dict[str, Any]:
        node = self._graph.get_claim(claim_id)
        if node is None:
            return {
                "claim_id": claim_id,
                "status": "unknown",
                "usable": False,
            }
        if node.status == "retracted":
            return {
                "claim_id": claim_id,
                "status": "retracted",
                "usable": False,
                "retracted_by_root": node.retracted_by_root,
                "reason": node.retraction_reason,
                "expiry_utc": node.retraction_expiry_utc,
                "receipt_id": node.retraction_receipt_id,
            }
        return {
            "claim_id": claim_id,
            "status": "active",
            "usable": True,
            "statement": node.statement,
            "premise_ids": list(node.premise_ids),
            "evidence_digest": node.evidence_digest,
        }

    def assert_active(self, claim_id: str) -> BeliefNode:
        node = self._graph.get_claim(claim_id)
        if node is None:
            raise PoisonedBeliefError(f"Belief {claim_id!r} is unknown and cannot be used as active")
        if node.status != "active":
            raise PoisonedBeliefError(
                f"Belief {claim_id!r} was retracted (root={node.retracted_by_root!r}, "
                f"receipt={node.retraction_receipt_id!r}, reason={node.retraction_reason!r})"
            )
        return node

    def verify_receipt(self, receipt: RetractionBlastReceiptV1) -> bool:
        if not isinstance(receipt, RetractionBlastReceiptV1):
            return False
        try:
            _require_non_empty_str(receipt.receipt_id, "receipt_id")
            _require_non_empty_str(receipt.root_claim_id, "root_claim_id")
            _require_non_empty_str(receipt.reason, "reason")
            retracted_count = _require_non_negative_int(receipt.retracted_count, "retracted_count")
            _require_non_negative_int(receipt.untouched_active_count, "untouched_active_count")
            _require_non_negative_int(
                receipt.supersession_edges_recorded, "supersession_edges_recorded"
            )
            _require_non_negative_int(receipt.cycles_encountered, "cycles_encountered")
            if len(receipt.retracted_claim_ids) != retracted_count:
                return False
            parse_iso8601_utc(receipt.expiry_utc, field_name="expiry_utc")
            parse_iso8601_utc(receipt.issued_at_utc, field_name="issued_at_utc")
        except (TypeError, ValueError):
            return False
        return receipt.verify_signature(self._hmac_key)

    def status(self) -> dict[str, Any]:
        claims = self._graph.list_claims()
        active_claims = sum(1 for node in claims if node.status == "active")
        retracted_claims = sum(1 for node in claims if node.status == "retracted")
        return {
            "total_claims": len(claims),
            "active_claims": active_claims,
            "retracted_claims": retracted_claims,
            "receipts_count": len(self._receipts),
            "supersession_graph_attached": self._supersession_graph is not None,
            "state_path": str(self._state_path) if self._state_path is not None else None,
        }

    def save(self, path: str | Path | None = None) -> Path:
        target = Path(path) if path is not None else self._state_path
        if target is None:
            raise ValueError("No path provided and engine state_path is not set")
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": SCHEMA_VERSION_STATE,
            "graph": self._graph.to_dict(),
            "receipts": [receipt.to_dict() for receipt in self._receipts],
        }
        serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{target.name}.",
            suffix=".tmp",
            dir=str(target.parent),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(serialized)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        self._state_path = target
        return target

    @classmethod
    def load(cls, path: str | Path, **kwargs: Any) -> TransitiveAutoRetractionEngine:
        source = Path(path)
        raw = json.loads(source.read_text(encoding="utf-8"))
        if not isinstance(raw, Mapping):
            raise ValueError("Saved engine state must be a JSON object")
        graph = BeliefDependencyGraph.from_dict(raw.get("graph", {}))
        engine = cls(graph=graph, state_path=source, **kwargs)
        raw_receipts = raw.get("receipts", ())
        if isinstance(raw_receipts, (str, bytes)) or not isinstance(raw_receipts, Sequence):
            raise ValueError("Saved receipts must be a sequence")
        engine._receipts = [RetractionBlastReceiptV1.from_dict(item) for item in raw_receipts]
        return engine


__all__ = [
    "DEFAULT_HMAC_KEY",
    "SCHEMA_VERSION_RECEIPT",
    "BeliefDependencyGraph",
    "BeliefNode",
    "PoisonedBeliefError",
    "RetractionBlastReceiptV1",
    "TransitiveAutoRetractionEngine",
]
