"""TTL Expiry & Supersession Auto-Retraction Engine (#4068).

Composes cleanly with :class:`TransitiveAutoRetractionEngine` and
:class:`BeliefSupersessionGraph` to track belief TTLs, detect expired or
superseded root beliefs, transitively retract all downstream dependent claims,
and emit signed wave-closeout sweep receipts.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from fractalpus.consolidation.auto_retraction_engine import (
    DEFAULT_HMAC_KEY,
    BeliefNode,
    RetractionBlastReceiptV1,
    TransitiveAutoRetractionEngine,
)
from fractalpus.consolidation.supersession_graph import (
    BeliefSupersessionGraph,
    format_utc_iso,
    parse_iso8601_utc,
)

SCHEMA_VERSION_SWEEP = "WaveCloseoutSweepReceiptV1"


def _canonical_bytes(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _sign_sweep(payload: Mapping[str, Any], hmac_key: str | None = None) -> str:
    key = (hmac_key if hmac_key is not None else DEFAULT_HMAC_KEY).encode("utf-8")
    return hmac.new(key, _canonical_bytes(payload), hashlib.sha256).hexdigest()


@dataclass(frozen=True)
class TTLBeliefRecord:
    """Tracked belief with optional TTL/expiry metadata."""

    claim_id: str
    statement: str
    premise_ids: tuple[str, ...] = ()
    ttl_sec: int | None = None
    created_at_utc: str = ""
    expiry_utc: str | None = None
    evidence_digest: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def is_expired(self, now_dt: datetime) -> bool:
        if not self.expiry_utc:
            return False
        return parse_iso8601_utc(self.expiry_utc, field_name="expiry_utc") <= now_dt

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim_id": self.claim_id,
            "statement": self.statement,
            "premise_ids": list(self.premise_ids),
            "ttl_sec": self.ttl_sec,
            "created_at_utc": self.created_at_utc,
            "expiry_utc": self.expiry_utc,
            "evidence_digest": self.evidence_digest,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class WaveCloseoutSweepReceipt:
    """Signed receipt for a TTL/supersession wave-closeout retraction sweep."""

    sweep_id: str
    now_utc: str
    expired_roots: tuple[str, ...]
    superseded_roots: tuple[str, ...]
    transitively_retracted: tuple[str, ...]
    active_survivors: tuple[str, ...]
    blast_receipts: tuple[RetractionBlastReceiptV1, ...]
    receipt_hash: str
    signature_hmac_sha256: str
    schema_version: str = SCHEMA_VERSION_SWEEP

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "sweep_id": self.sweep_id,
            "now_utc": self.now_utc,
            "expired_roots": list(self.expired_roots),
            "superseded_roots": list(self.superseded_roots),
            "transitively_retracted": list(self.transitively_retracted),
            "active_survivors": list(self.active_survivors),
            "blast_receipts": [r.to_dict() for r in self.blast_receipts],
            "receipt_hash": self.receipt_hash,
            "signature_hmac_sha256": self.signature_hmac_sha256,
        }

    def verify_signature(self, hmac_key: str | None = None) -> bool:
        payload = self.to_dict()
        payload.pop("signature_hmac_sha256", None)
        expected = _sign_sweep(payload, hmac_key)
        return hmac.compare_digest(expected, self.signature_hmac_sha256)


class TTLBeliefRetractionManager:
    """Tracks TTL beliefs and performs transitive expiry/supersession retraction."""

    def __init__(
        self,
        *,
        engine: TransitiveAutoRetractionEngine | None = None,
        supersession_graph: BeliefSupersessionGraph | None = None,
        hmac_key: str | None = None,
    ) -> None:
        self._supersession_graph = supersession_graph
        self._hmac_key = hmac_key
        self._engine = (
            engine
            if engine is not None
            else TransitiveAutoRetractionEngine(
                supersession_graph=supersession_graph,
                hmac_key=hmac_key,
            )
        )
        self._records: dict[str, TTLBeliefRecord] = {}

    @property
    def engine(self) -> TransitiveAutoRetractionEngine:
        return self._engine

    def register_belief(
        self,
        claim_id: str,
        statement: str,
        *,
        premise_ids: Sequence[str] = (),
        ttl_sec: int | None = None,
        created_at_utc: str | datetime | None = None,
        expiry_utc: str | datetime | None = None,
        evidence_digest: str = "",
        metadata: Mapping[str, Any] | None = None,
    ) -> BeliefNode:
        if ttl_sec is not None and (isinstance(ttl_sec, bool) or int(ttl_sec) <= 0):
            raise ValueError(f"ttl_sec must be a positive integer, got {ttl_sec!r}")

        created_dt = (
            parse_iso8601_utc(created_at_utc, field_name="created_at_utc")
            if created_at_utc is not None
            else datetime.now(timezone.utc)
        )
        created_iso = format_utc_iso(created_dt)

        if expiry_utc is not None and str(expiry_utc).strip():
            expiry_iso: str | None = format_utc_iso(parse_iso8601_utc(expiry_utc, field_name="expiry_utc"))
        elif ttl_sec is not None:
            expiry_iso = format_utc_iso(created_dt + timedelta(seconds=int(ttl_sec)))
        else:
            expiry_iso = None

        merged_meta = dict(metadata) if metadata is not None else {}
        if ttl_sec is not None:
            merged_meta["ttl_sec"] = int(ttl_sec)
        if expiry_iso is not None:
            merged_meta["expiry_utc"] = expiry_iso

        node = self._engine.register_claim(
            claim_id,
            statement,
            premise_ids=premise_ids,
            evidence_digest=evidence_digest,
            metadata=merged_meta,
        )
        self._records[node.claim_id] = TTLBeliefRecord(
            claim_id=node.claim_id,
            statement=node.statement,
            premise_ids=node.premise_ids,
            ttl_sec=int(ttl_sec) if ttl_sec is not None else None,
            created_at_utc=created_iso,
            expiry_utc=expiry_iso,
            evidence_digest=node.evidence_digest,
            metadata=merged_meta,
        )
        return node

    def get_belief(self, claim_id: str) -> BeliefNode | None:
        return self._engine._graph.get_claim(claim_id)

    def list_beliefs(self) -> list[BeliefNode]:
        return self._engine._graph.list_claims()

    def retract_expired(
        self,
        *,
        now_utc: str | datetime | None = None,
        retraction_window_sec: int = 86400 * 30,
    ) -> dict[str, Any]:
        """Auto-retract all expired or superseded beliefs and their dependents."""
        if isinstance(retraction_window_sec, bool) or int(retraction_window_sec) <= 0:
            raise ValueError(
                f"retraction_window_sec must be a positive integer, got {retraction_window_sec!r}"
            )
        now_dt = (
            parse_iso8601_utc(now_utc, field_name="now_utc")
            if now_utc is not None
            else datetime.now(timezone.utc)
        )
        now_iso = format_utc_iso(now_dt)
        retraction_expiry_iso = format_utc_iso(now_dt + timedelta(seconds=retraction_window_sec))

        expired_roots: list[str] = []
        superseded_roots: list[str] = []
        blast_receipts: list[RetractionBlastReceiptV1] = []
        retracted_all: list[str] = []
        retracted_seen: set[str] = set()

        for claim_id in sorted(self._records):
            node = self._engine._graph.get_claim(claim_id)
            if node is None or node.status != "active":
                continue

            record = self._records[claim_id]
            reason: str | None = None
            superseded_by: str | None = None

            if record.is_expired(now_dt):
                expired_roots.append(claim_id)
                reason = f"ttl_expired_at:{record.expiry_utc}"
            elif self._supersession_graph is not None:
                resolved = self._supersession_graph.resolve_active_belief(claim_id, now_utc=now_dt)
                if resolved != claim_id:
                    superseded_roots.append(claim_id)
                    superseded_by = resolved
                    reason = f"superseded_by:{resolved}"

            if reason is None:
                continue

            receipt = self._engine.retract_claim(
                claim_id,
                reason=reason,
                expiry_utc=retraction_expiry_iso,
                refutation_evidence_digest=record.evidence_digest,
                contradicted_by_claim_id=superseded_by,
            )
            blast_receipts.append(receipt)
            for cid in receipt.retracted_claim_ids:
                if cid not in retracted_seen:
                    retracted_seen.add(cid)
                    retracted_all.append(cid)

        root_set = set(expired_roots) | set(superseded_roots)
        transitively_retracted = [cid for cid in retracted_all if cid not in root_set]
        active_survivors = sorted(
            node.claim_id for node in self._engine._graph.list_claims() if node.status == "active"
        )

        return {
            "now_utc": now_iso,
            "expired_roots": expired_roots,
            "superseded_roots": superseded_roots,
            "transitively_retracted": transitively_retracted,
            "retracted_total": len(retracted_all),
            "active_survivors": active_survivors,
            "blast_receipts": blast_receipts,
        }

    def run_wave_closeout_sweep(
        self,
        *,
        now_utc: str | datetime | None = None,
    ) -> WaveCloseoutSweepReceipt:
        """Run a full wave-closeout TTL/supersession sweep and emit a signed receipt."""
        sweep_id = f"sweep-{uuid.uuid4().hex[:16]}"
        outcome = self.retract_expired(now_utc=now_utc)
        blast_receipts: tuple[RetractionBlastReceiptV1, ...] = tuple(outcome["blast_receipts"])

        hash_seed = {
            "sweep_id": sweep_id,
            "now_utc": outcome["now_utc"],
            "expired_roots": outcome["expired_roots"],
            "superseded_roots": outcome["superseded_roots"],
            "transitively_retracted": outcome["transitively_retracted"],
            "active_survivors": outcome["active_survivors"],
            "blast_receipt_ids": [r.receipt_id for r in blast_receipts],
        }
        receipt_hash = hashlib.sha256(_canonical_bytes(hash_seed)).hexdigest()

        unsigned_payload: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION_SWEEP,
            "sweep_id": sweep_id,
            "now_utc": outcome["now_utc"],
            "expired_roots": list(outcome["expired_roots"]),
            "superseded_roots": list(outcome["superseded_roots"]),
            "transitively_retracted": list(outcome["transitively_retracted"]),
            "active_survivors": list(outcome["active_survivors"]),
            "blast_receipts": [r.to_dict() for r in blast_receipts],
            "receipt_hash": receipt_hash,
        }
        signature = _sign_sweep(unsigned_payload, self._hmac_key)

        return WaveCloseoutSweepReceipt(
            sweep_id=sweep_id,
            now_utc=outcome["now_utc"],
            expired_roots=tuple(outcome["expired_roots"]),
            superseded_roots=tuple(outcome["superseded_roots"]),
            transitively_retracted=tuple(outcome["transitively_retracted"]),
            active_survivors=tuple(outcome["active_survivors"]),
            blast_receipts=blast_receipts,
            receipt_hash=receipt_hash,
            signature_hmac_sha256=signature,
        )
