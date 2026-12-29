"""Bi-temporal causal memory store and Personalized PageRank (PPR) retrieval engine.

Tracks both:
- Event-time validity: ``(valid_from, valid_to)`` — when a causal claim/edge held in the world.
- Transaction-time validity: ``(recorded_at, superseded_at)`` — when the system believed it.

Supports exact ``as_of(event_time, tx_time)`` point-in-time queries with zero
future-leakage, typed ``ScarTrust`` provenance scoring integrated into PPR
personalization and node ranking, and deterministic ``8192``-char bounded
context packet rendering.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any

DEFAULT_PACKET_CHAR_BUDGET: int = 8192


class VerificationProvenance(str, Enum):
    """Honesty-ladder provenance tier for a causal claim or scar."""

    LIVE_VERIFIED = "live_verified"
    UNIT_VERIFIED = "unit_verified"
    OBSERVED = "observed"
    INFERRED = "inferred"
    UNVERIFIED = "unverified"


_PROVENANCE_WEIGHTS: dict[VerificationProvenance, float] = {
    VerificationProvenance.LIVE_VERIFIED: 1.0,
    VerificationProvenance.UNIT_VERIFIED: 0.82,
    VerificationProvenance.OBSERVED: 0.68,
    VerificationProvenance.INFERRED: 0.45,
    VerificationProvenance.UNVERIFIED: 0.2,
}


def parse_utc_timestamp(value: str | datetime) -> datetime:
    """Normalize an ISO-8601 string or datetime into a timezone-aware UTC datetime."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def format_utc_timestamp(value: datetime | None) -> str | None:
    """Format a UTC datetime deterministically as ISO-8601 with Z suffix."""
    if value is None:
        return None
    normalized = parse_utc_timestamp(value)
    return normalized.isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class ScarTrust:
    """Typed provenance and scar-trust score for ranking causal beliefs."""

    provenance: VerificationProvenance = VerificationProvenance.OBSERVED
    scar_weight: float = 0.5
    recency_decay: float = 1.0
    evidence_count: int = 1
    scar_id: str | None = None

    def effective_score(self) -> float:
        """Compute deterministic positive trust weight for PPR personalization."""
        prov_weight = _PROVENANCE_WEIGHTS.get(self.provenance, 0.2)
        clamped_scar = max(0.01, float(self.scar_weight))
        clamped_decay = max(0.05, min(1.0, float(self.recency_decay)))
        evidence_boost = 1.0 + 0.15 * math.log1p(max(0, int(self.evidence_count)))
        return round(prov_weight * clamped_scar * clamped_decay * evidence_boost, 6)

    def to_dict(self) -> dict[str, Any]:
        return {
            "provenance": self.provenance.value,
            "scar_weight": float(self.scar_weight),
            "recency_decay": float(self.recency_decay),
            "evidence_count": int(self.evidence_count),
            "scar_id": self.scar_id,
            "effective_score": self.effective_score(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> ScarTrust:
        if not data:
            return cls()
        raw_prov = str(data.get("provenance", VerificationProvenance.OBSERVED.value))
        try:
            prov = VerificationProvenance(raw_prov)
        except ValueError:
            prov = VerificationProvenance.UNVERIFIED
        return cls(
            provenance=prov,
            scar_weight=float(data.get("scar_weight", 0.5)),
            recency_decay=float(data.get("recency_decay", 1.0)),
            evidence_count=int(data.get("evidence_count", 1)),
            scar_id=data.get("scar_id"),
        )


def _interval_contains(start: datetime, end: datetime | None, point: datetime) -> bool:
    if point < start:
        return False
    return not (end is not None and point >= end)


@dataclass(frozen=True)
class BiTemporalClaim:
    """A causal claim versioned along both event-time and transaction-time axes."""

    claim_id: str
    subject: str
    content: str
    valid_from: datetime
    recorded_at: datetime
    valid_to: datetime | None = None
    superseded_at: datetime | None = None
    scar_trust: ScarTrust = field(default_factory=ScarTrust)
    supersedes: str | None = None
    tags: tuple[str, ...] = ()

    def is_active_as_of(self, event_time: datetime, tx_time: datetime) -> bool:
        """Return True iff claim is valid at event_time and known at tx_time."""
        return _interval_contains(self.valid_from, self.valid_to, event_time) and _interval_contains(
            self.recorded_at, self.superseded_at, tx_time
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim_id": self.claim_id,
            "subject": self.subject,
            "content": self.content,
            "valid_from": format_utc_timestamp(self.valid_from),
            "valid_to": format_utc_timestamp(self.valid_to),
            "recorded_at": format_utc_timestamp(self.recorded_at),
            "superseded_at": format_utc_timestamp(self.superseded_at),
            "scar_trust": self.scar_trust.to_dict(),
            "supersedes": self.supersedes,
            "tags": list(self.tags),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BiTemporalClaim:
        return cls(
            claim_id=str(data["claim_id"]),
            subject=str(data.get("subject", "")),
            content=str(data["content"]),
            valid_from=parse_utc_timestamp(data["valid_from"]),
            valid_to=parse_utc_timestamp(data["valid_to"]) if data.get("valid_to") else None,
            recorded_at=parse_utc_timestamp(data["recorded_at"]),
            superseded_at=parse_utc_timestamp(data["superseded_at"]) if data.get("superseded_at") else None,
            scar_trust=ScarTrust.from_dict(data.get("scar_trust")),
            supersedes=data.get("supersedes"),
            tags=tuple(str(t) for t in data.get("tags", ())),
        )


@dataclass(frozen=True)
class BiTemporalEdge:
    """Directed causal edge versioned along event-time and transaction-time axes."""

    edge_id: str
    source_id: str
    target_id: str
    relation: str
    valid_from: datetime
    recorded_at: datetime
    weight: float = 1.0
    valid_to: datetime | None = None
    superseded_at: datetime | None = None

    def is_active_as_of(self, event_time: datetime, tx_time: datetime) -> bool:
        return _interval_contains(self.valid_from, self.valid_to, event_time) and _interval_contains(
            self.recorded_at, self.superseded_at, tx_time
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "edge_id": self.edge_id,
            "source_id": self.source_id,
            "target_id": self.target_id,
            "relation": self.relation,
            "weight": float(self.weight),
            "valid_from": format_utc_timestamp(self.valid_from),
            "valid_to": format_utc_timestamp(self.valid_to),
            "recorded_at": format_utc_timestamp(self.recorded_at),
            "superseded_at": format_utc_timestamp(self.superseded_at),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BiTemporalEdge:
        return cls(
            edge_id=str(data["edge_id"]),
            source_id=str(data["source_id"]),
            target_id=str(data["target_id"]),
            relation=str(data.get("relation", "causes")),
            weight=float(data.get("weight", 1.0)),
            valid_from=parse_utc_timestamp(data["valid_from"]),
            valid_to=parse_utc_timestamp(data["valid_to"]) if data.get("valid_to") else None,
            recorded_at=parse_utc_timestamp(data["recorded_at"]),
            superseded_at=parse_utc_timestamp(data["superseded_at"]) if data.get("superseded_at") else None,
        )


@dataclass(frozen=True)
class BiTemporalSnapshot:
    """Point-in-time causal graph view at (event_time, tx_time)."""

    event_time: datetime
    tx_time: datetime
    claims: dict[str, BiTemporalClaim]
    edges: tuple[BiTemporalEdge, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_time": format_utc_timestamp(self.event_time),
            "tx_time": format_utc_timestamp(self.tx_time),
            "claim_ids": sorted(self.claims.keys()),
            "claims": [self.claims[cid].to_dict() for cid in sorted(self.claims.keys())],
            "edges": [edge.to_dict() for edge in self.edges],
        }


@dataclass(frozen=True)
class PPRContextPacket:
    """Bounded context packet rendered from Personalized PageRank over a snapshot."""

    event_time: str
    tx_time: str
    char_budget: int
    char_count: int
    included_claim_ids: tuple[str, ...]
    omitted_claim_ids: tuple[str, ...]
    scores: dict[str, float]
    text: str
    digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "BiTemporalPPRPacketV1",
            "event_time": self.event_time,
            "tx_time": self.tx_time,
            "char_budget": self.char_budget,
            "char_count": self.char_count,
            "included_claim_ids": list(self.included_claim_ids),
            "omitted_claim_ids": list(self.omitted_claim_ids),
            "scores": dict(self.scores),
            "text": self.text,
            "digest": self.digest,
        }


class BiTemporalCausalMemory:
    """In-memory bi-temporal causal graph with ScarTrust-weighted PPR retrieval."""

    def __init__(self) -> None:
        self._claims: dict[str, BiTemporalClaim] = {}
        self._edges: list[BiTemporalEdge] = []

    def add_claim(self, claim: BiTemporalClaim) -> None:
        if claim.claim_id in self._claims:
            raise ValueError(f"Duplicate claim_id: {claim.claim_id}")
        self._claims[claim.claim_id] = claim

    def supersede_claim(
        self,
        old_claim_id: str,
        *,
        new_claim_id: str,
        content: str,
        tx_time: str | datetime,
        valid_from: str | datetime | None = None,
        valid_to: str | datetime | None = None,
        scar_trust: ScarTrust | None = None,
        tags: Iterable[str] | None = None,
    ) -> BiTemporalClaim:
        """Record a retroactive or updated belief superseding ``old_claim_id`` at ``tx_time``."""
        if old_claim_id not in self._claims:
            raise KeyError(f"Unknown claim_id to supersede: {old_claim_id}")
        old = self._claims[old_claim_id]
        tx_dt = parse_utc_timestamp(tx_time)
        if tx_dt < old.recorded_at:
            raise ValueError("Superseding tx_time cannot precede original recorded_at")
        self._claims[old_claim_id] = BiTemporalClaim(
            claim_id=old.claim_id,
            subject=old.subject,
            content=old.content,
            valid_from=old.valid_from,
            valid_to=old.valid_to,
            recorded_at=old.recorded_at,
            superseded_at=tx_dt,
            scar_trust=old.scar_trust,
            supersedes=old.supersedes,
            tags=old.tags,
        )
        replacement = BiTemporalClaim(
            claim_id=new_claim_id,
            subject=old.subject,
            content=content,
            valid_from=parse_utc_timestamp(valid_from) if valid_from is not None else old.valid_from,
            valid_to=parse_utc_timestamp(valid_to) if valid_to is not None else old.valid_to,
            recorded_at=tx_dt,
            superseded_at=None,
            scar_trust=scar_trust if scar_trust is not None else old.scar_trust,
            supersedes=old_claim_id,
            tags=tuple(tags) if tags is not None else old.tags,
        )
        self.add_claim(replacement)
        return replacement

    def add_edge(self, edge: BiTemporalEdge) -> None:
        self._edges.append(edge)

    def as_of(self, event_time: str | datetime, tx_time: str | datetime) -> BiTemporalSnapshot:
        """Return exact point-in-time causal snapshot with zero future-leakage."""
        ev_dt = parse_utc_timestamp(event_time)
        tx_dt = parse_utc_timestamp(tx_time)
        active_claims = {
            cid: claim
            for cid, claim in self._claims.items()
            if claim.is_active_as_of(ev_dt, tx_dt)
        }
        active_edges = tuple(
            edge
            for edge in self._edges
            if edge.is_active_as_of(ev_dt, tx_dt)
            and edge.source_id in active_claims
            and edge.target_id in active_claims
        )
        return BiTemporalSnapshot(
            event_time=ev_dt,
            tx_time=tx_dt,
            claims=active_claims,
            edges=active_edges,
        )

    def personalized_pagerank(
        self,
        *,
        event_time: str | datetime,
        tx_time: str | datetime,
        seed_ids: Iterable[str] | None = None,
        damping: float = 0.85,
        iterations: int = 40,
        tolerance: float = 1e-9,
    ) -> dict[str, float]:
        """Run ScarTrust-weighted Personalized PageRank over the as_of snapshot."""
        snapshot = self.as_of(event_time, tx_time)
        nodes = sorted(snapshot.claims.keys())
        if not nodes:
            return {}

        seed_set = {sid for sid in (seed_ids or ()) if sid in snapshot.claims}
        if not seed_set:
            seed_set = set(nodes)

        # Personalization vector weighted by ScarTrust on active seed nodes.
        personalization: dict[str, float] = {}
        total_seed_trust = 0.0
        for nid in nodes:
            if nid in seed_set:
                w = snapshot.claims[nid].scar_trust.effective_score()
                personalization[nid] = w
                total_seed_trust += w
            else:
                personalization[nid] = 0.0

        if total_seed_trust <= 0.0:
            uniform = 1.0 / len(nodes)
            personalization = {nid: uniform for nid in nodes}
        else:
            personalization = {nid: val / total_seed_trust for nid, val in personalization.items()}

        # Build outgoing weighted adjacency weighted by edge weight * target ScarTrust.
        outgoing: dict[str, list[tuple[str, float]]] = {nid: [] for nid in nodes}
        for edge in snapshot.edges:
            target_trust = snapshot.claims[edge.target_id].scar_trust.effective_score()
            w = max(0.01, float(edge.weight)) * target_trust
            outgoing[edge.source_id].append((edge.target_id, w))

        out_totals: dict[str, float] = {
            nid: sum(weight for _, weight in edges) for nid, edges in outgoing.items()
        }

        rank = dict(personalization)
        alpha = max(0.0, min(0.99, float(damping)))
        for _ in range(max(1, int(iterations))):
            next_rank = {nid: (1.0 - alpha) * personalization[nid] for nid in nodes}
            dangling_mass = 0.0
            for nid in nodes:
                total_out = out_totals[nid]
                if total_out <= 0.0:
                    dangling_mass += rank[nid]
                else:
                    share = alpha * rank[nid] / total_out
                    for target_id, weight in outgoing[nid]:
                        next_rank[target_id] += share * weight

            if dangling_mass > 0.0:
                for nid in nodes:
                    next_rank[nid] += alpha * dangling_mass * personalization[nid]

            diff = sum(abs(next_rank[nid] - rank[nid]) for nid in nodes)
            rank = next_rank
            if diff <= tolerance:
                break

        # Combine structural PPR score with intrinsic ScarTrust tie-breaking.
        blended: dict[str, float] = {}
        for nid in nodes:
            trust = snapshot.claims[nid].scar_trust.effective_score()
            blended[nid] = round(rank[nid] * (0.75 + 0.25 * trust), 8)
        return blended

    def render_context_packet(
        self,
        *,
        event_time: str | datetime,
        tx_time: str | datetime,
        seed_ids: Iterable[str] | None = None,
        char_budget: int = DEFAULT_PACKET_CHAR_BUDGET,
    ) -> PPRContextPacket:
        """Render a deterministic context packet strictly within ``char_budget`` chars."""
        if char_budget < 64:
            raise ValueError("char_budget must be at least 64 characters")
        snapshot = self.as_of(event_time, tx_time)
        scores = self.personalized_pagerank(
            event_time=snapshot.event_time,
            tx_time=snapshot.tx_time,
            seed_ids=seed_ids,
        )
        ranked_ids = sorted(
            scores.keys(),
            key=lambda cid: (-scores[cid], -snapshot.claims[cid].scar_trust.effective_score(), cid),
        )

        ev_iso = format_utc_timestamp(snapshot.event_time) or ""
        tx_iso = format_utc_timestamp(snapshot.tx_time) or ""
        header = f"[BITEMPORAL_PPR event_time={ev_iso} tx_time={tx_iso}]\n"
        lines: list[str] = [header]
        current_len = len(header)
        included: list[str] = []
        omitted: list[str] = []

        for cid in ranked_ids:
            claim = snapshot.claims[cid]
            entry = (
                f"- [{cid}] score={scores[cid]:.5f} "
                f"trust={claim.scar_trust.effective_score():.3f} "
                f"prov={claim.scar_trust.provenance.value} "
                f"subj={claim.subject}: {claim.content}\n"
            )
            if current_len + len(entry) <= char_budget:
                lines.append(entry)
                current_len += len(entry)
                included.append(cid)
            else:
                omitted.append(cid)

        text = "".join(lines)
        if len(text) > char_budget:
            text = text[:char_budget]

        digest = hashlib.sha256(
            json.dumps(
                {
                    "event_time": ev_iso,
                    "tx_time": tx_iso,
                    "included": included,
                    "omitted": omitted,
                    "text": text,
                },
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()

        return PPRContextPacket(
            event_time=ev_iso,
            tx_time=tx_iso,
            char_budget=char_budget,
            char_count=len(text),
            included_claim_ids=tuple(included),
            omitted_claim_ids=tuple(omitted),
            scores=scores,
            text=text,
            digest=digest,
        )

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> BiTemporalCausalMemory:
        """Construct a BiTemporalCausalMemory from a JSON-compatible dictionary."""
        memory = cls()
        for raw_claim in payload.get("claims", []):
            memory.add_claim(BiTemporalClaim.from_dict(raw_claim))
        for raw_edge in payload.get("edges", []):
            memory.add_edge(BiTemporalEdge.from_dict(raw_edge))
        return memory
