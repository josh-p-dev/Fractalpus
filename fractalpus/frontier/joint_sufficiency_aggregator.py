"""Contradiction-preserving multi-hop evidence aggregator & joint-sufficiency packer.

Models:
- Individual ``EvidenceItem`` units with token costs and relevance scores.
- ``JointSufficiencyChain`` groups where multiple evidence hops are jointly
  required to support a causal inference.
- ``ContradictionEdge`` pairs where two evidence items mutually contradict.

Guarantees under token-budget trimming:
1. Never silently drops one side of a contradicting pair: either BOTH sides
   survive together, or an explicit ``PARTIAL_EVIDENCE_WARNING`` with the
   structured contradiction edge record is preserved in the packed bundle.
2. Never silently truncates a multi-hop joint-sufficiency chain: either all
   required hops are packed atomically, or an explicit
   ``PARTIAL_EVIDENCE_WARNING`` naming the missing hop(s) is emitted.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

PARTIAL_EVIDENCE_WARNING: str = "PARTIAL_EVIDENCE_WARNING"


def estimate_tokens(text: str) -> int:
    """Deterministic lightweight token estimator (~4 chars per token, min 1)."""
    stripped = text.strip()
    if not stripped:
        return 1
    word_est = len(stripped.split())
    char_est = (len(stripped) + 3) // 4
    return max(1, max(word_est, char_est))


@dataclass(frozen=True)
class EvidenceItem:
    """A single unit of evidence with token cost and relevance weight."""

    item_id: str
    content: str
    relevance: float = 0.5
    tokens: int | None = None
    source: str = ""
    hop_index: int = 0

    @property
    def token_cost(self) -> int:
        if self.tokens is not None:
            return max(1, int(self.tokens))
        return estimate_tokens(self.content)

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "content": self.content,
            "relevance": float(self.relevance),
            "tokens": self.token_cost,
            "source": self.source,
            "hop_index": int(self.hop_index),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EvidenceItem:
        return cls(
            item_id=str(data["item_id"]),
            content=str(data["content"]),
            relevance=float(data.get("relevance", 0.5)),
            tokens=int(data["tokens"]) if data.get("tokens") is not None else None,
            source=str(data.get("source", "")),
            hop_index=int(data.get("hop_index", 0)),
        )


@dataclass(frozen=True)
class JointSufficiencyChain:
    """A multi-hop chain where all ``required_item_ids`` are jointly required."""

    chain_id: str
    claim: str
    required_item_ids: tuple[str, ...]
    priority: float = 1.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "chain_id": self.chain_id,
            "claim": self.claim,
            "required_item_ids": list(self.required_item_ids),
            "priority": float(self.priority),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> JointSufficiencyChain:
        return cls(
            chain_id=str(data["chain_id"]),
            claim=str(data.get("claim", "")),
            required_item_ids=tuple(str(i) for i in data.get("required_item_ids", ())),
            priority=float(data.get("priority", 1.0)),
        )


@dataclass(frozen=True)
class ContradictionEdge:
    """An unresolved contradiction between two evidence items."""

    edge_id: str
    left_item_id: str
    right_item_id: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "edge_id": self.edge_id,
            "left_item_id": self.left_item_id,
            "right_item_id": self.right_item_id,
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ContradictionEdge:
        return cls(
            edge_id=str(data["edge_id"]),
            left_item_id=str(data["left_item_id"]),
            right_item_id=str(data["right_item_id"]),
            reason=str(data.get("reason", "")),
        )


@dataclass(frozen=True)
class PartialEvidenceWarning:
    """Explicit warning emitted whenever budget trimming breaks a chain or pair."""

    code: str
    kind: str
    entity_id: str
    included_ids: tuple[str, ...]
    missing_ids: tuple[str, ...]
    message: str
    contradiction_edge: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "code": self.code,
            "kind": self.kind,
            "entity_id": self.entity_id,
            "included_ids": list(self.included_ids),
            "missing_ids": list(self.missing_ids),
            "message": self.message,
        }
        if self.contradiction_edge is not None:
            payload["contradiction_edge"] = dict(self.contradiction_edge)
        return payload


@dataclass(frozen=True)
class PackedEvidenceBundle:
    """Result of budget-bounded contradiction-preserving evidence packing."""

    included_items: tuple[EvidenceItem, ...]
    omitted_item_ids: tuple[str, ...]
    preserved_contradictions: tuple[ContradictionEdge, ...]
    complete_chains: tuple[str, ...]
    warnings: tuple[PartialEvidenceWarning, ...]
    used_tokens: int
    token_budget: int
    rendered_text: str
    digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "JointSufficiencyBundleV1",
            "included_item_ids": [item.item_id for item in self.included_items],
            "included_items": [item.to_dict() for item in self.included_items],
            "omitted_item_ids": list(self.omitted_item_ids),
            "preserved_contradictions": [c.to_dict() for c in self.preserved_contradictions],
            "complete_chains": list(self.complete_chains),
            "warnings": [w.to_dict() for w in self.warnings],
            "used_tokens": self.used_tokens,
            "token_budget": self.token_budget,
            "rendered_text": self.rendered_text,
            "digest": self.digest,
        }


class JointSufficiencyAggregator:
    """Packs evidence under a token budget while preserving contradictions and chains."""

    def pack(
        self,
        *,
        items: Iterable[EvidenceItem],
        chains: Iterable[JointSufficiencyChain] = (),
        contradictions: Iterable[ContradictionEdge] = (),
        token_budget: int,
    ) -> PackedEvidenceBundle:
        if token_budget < 1:
            raise ValueError("token_budget must be >= 1")

        item_map: dict[str, EvidenceItem] = {item.item_id: item for item in items}
        chain_list = list(chains)
        contradiction_list = list(contradictions)

        included_ids: list[str] = []
        included_set: set[str] = set()
        used_tokens = 0

        def _cost_of_missing(ids: Iterable[str]) -> int:
            return sum(
                item_map[iid].token_cost
                for iid in ids
                if iid in item_map and iid not in included_set
            )

        def _add_ids(ids: Iterable[str]) -> None:
            nonlocal used_tokens
            for iid in ids:
                if iid in item_map and iid not in included_set:
                    included_set.add(iid)
                    included_ids.append(iid)
                    used_tokens += item_map[iid].token_cost

        # Step 1: Attempt to pack contradicting pairs atomically (both sides together).
        sorted_contradictions = sorted(
            contradiction_list,
            key=lambda c: (
                -(
                    (item_map[c.left_item_id].relevance if c.left_item_id in item_map else 0.0)
                    + (item_map[c.right_item_id].relevance if c.right_item_id in item_map else 0.0)
                ),
                c.edge_id,
            ),
        )
        for edge in sorted_contradictions:
            pair = (edge.left_item_id, edge.right_item_id)
            if edge.left_item_id in item_map and edge.right_item_id in item_map:
                needed = _cost_of_missing(pair)
                if used_tokens + needed <= token_budget:
                    _add_ids(pair)

        # Step 2: Attempt to pack multi-hop joint-sufficiency chains atomically.
        sorted_chains = sorted(
            chain_list,
            key=lambda ch: (-float(ch.priority), ch.chain_id),
        )
        for chain in sorted_chains:
            if all(iid in item_map for iid in chain.required_item_ids):
                needed = _cost_of_missing(chain.required_item_ids)
                if used_tokens + needed <= token_budget:
                    _add_ids(chain.required_item_ids)

        # Step 3: Fill remaining budget with highest-relevance standalone items,
        # never silently breaking a contradicting pair without later warning.
        remaining_items = sorted(
            (item for iid, item in item_map.items() if iid not in included_set),
            key=lambda it: (-float(it.relevance), it.item_id),
        )
        for item in remaining_items:
            if used_tokens + item.token_cost <= token_budget:
                _add_ids((item.item_id,))

        # Step 4: Audit all contradiction edges and joint chains — emit explicit
        # PARTIAL_EVIDENCE_WARNING for any incomplete pair or chain.
        preserved_contradictions: list[ContradictionEdge] = []
        warnings: list[PartialEvidenceWarning] = []

        for edge in sorted_contradictions:
            left_in = edge.left_item_id in included_set
            right_in = edge.right_item_id in included_set
            if left_in and right_in:
                preserved_contradictions.append(edge)
            else:
                inc = tuple(iid for iid in (edge.left_item_id, edge.right_item_id) if iid in included_set)
                miss = tuple(iid for iid in (edge.left_item_id, edge.right_item_id) if iid not in included_set)
                warnings.append(
                    PartialEvidenceWarning(
                        code=PARTIAL_EVIDENCE_WARNING,
                        kind="contradiction_pair",
                        entity_id=edge.edge_id,
                        included_ids=inc,
                        missing_ids=miss,
                        message=(
                            f"{PARTIAL_EVIDENCE_WARNING}: contradiction edge '{edge.edge_id}' "
                            f"could not pack both sides under token_budget={token_budget}; "
                            f"included={list(inc)} missing={list(miss)} reason={edge.reason}"
                        ),
                        contradiction_edge=edge.to_dict(),
                    )
                )

        complete_chains: list[str] = []
        for chain in sorted_chains:
            inc = tuple(iid for iid in chain.required_item_ids if iid in included_set)
            miss = tuple(iid for iid in chain.required_item_ids if iid not in included_set)
            if not miss and chain.required_item_ids:
                complete_chains.append(chain.chain_id)
            else:
                warnings.append(
                    PartialEvidenceWarning(
                        code=PARTIAL_EVIDENCE_WARNING,
                        kind="joint_chain",
                        entity_id=chain.chain_id,
                        included_ids=inc,
                        missing_ids=miss,
                        message=(
                            f"{PARTIAL_EVIDENCE_WARNING}: joint-sufficiency chain '{chain.chain_id}' "
                            f"is incomplete under token_budget={token_budget}; "
                            f"missing_hops={list(miss)}"
                        ),
                    )
                )

        included_items = tuple(item_map[iid] for iid in included_ids)
        omitted_ids = tuple(sorted(iid for iid in item_map if iid not in included_set))

        lines: list[str] = [
            f"[JOINT_SUFFICIENCY_BUNDLE used_tokens={used_tokens} token_budget={token_budget}]"
        ]
        for item in included_items:
            lines.append(f"- [{item.item_id}] (tokens={item.token_cost}) {item.content}")
        for edge in preserved_contradictions:
            lines.append(
                f"- [CONTRADICTION {edge.edge_id}] {edge.left_item_id} <-> {edge.right_item_id}: {edge.reason}"
            )
        for warning in warnings:
            lines.append(f"- [{warning.code}] {warning.message}")
        rendered_text = "\n".join(lines)

        digest = hashlib.sha256(
            json.dumps(
                {
                    "included": list(included_ids),
                    "omitted": list(omitted_ids),
                    "warnings": [w.to_dict() for w in warnings],
                    "used_tokens": used_tokens,
                    "token_budget": token_budget,
                },
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()

        return PackedEvidenceBundle(
            included_items=included_items,
            omitted_item_ids=omitted_ids,
            preserved_contradictions=tuple(preserved_contradictions),
            complete_chains=tuple(complete_chains),
            warnings=tuple(warnings),
            used_tokens=used_tokens,
            token_budget=token_budget,
            rendered_text=rendered_text,
            digest=digest,
        )

    @classmethod
    def pack_from_dict(cls, payload: dict[str, Any], *, token_budget: int | None = None) -> PackedEvidenceBundle:
        items = [EvidenceItem.from_dict(d) for d in payload.get("items", [])]
        chains = [JointSufficiencyChain.from_dict(d) for d in payload.get("chains", [])]
        contradictions = [ContradictionEdge.from_dict(d) for d in payload.get("contradictions", [])]
        budget = int(token_budget if token_budget is not None else payload.get("token_budget", 256))
        return cls().pack(
            items=items,
            chains=chains,
            contradictions=contradictions,
            token_budget=budget,
        )
