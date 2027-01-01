"""Pheromone-weighted claim contention breaker (XS-1 / #7479).

Deterministic S0 arbitration of competing ``claim`` pheromones across waves
and hierarchical scopes using effective FadeMem decayed strength, owner
identity (``author_cid``, ``worktree_id``), timestamps, and TTL.

Optionally escalates multi-owner contention to hosted ``jev-1.16.0`` when
``use_jev=True`` and ``JEV_API_KEY`` is configured, falling back honestly to
deterministic S0 arbitration otherwise.
"""

from __future__ import annotations

import os
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from fractalpus.stigmergic_board.pheromone import (
    DEFAULT_DECAY_LAMBDA,
    DEFAULT_REINFORCE_ALPHA,
    Pheromone,
    _compute_decay_python,
    normalize_scope,
)
from fractalpus.stigmergic_board.privacy import _emit_stigmergy_decision_effect

_ORGAN_ID = "fractalpus.stigmergic_board.contention_breaker"
_DEFAULT_MIN_STRENGTH = 0.05

ContentionStatus = Literal["uncontested", "resolved", "expired"]
ContentionMode = Literal["deterministic_s0", "hosted_jev"]


def scopes_overlap(scope_a: str, scope_b: str) -> bool:
    """Return True if two scopes are identical or share a hierarchical prefix."""
    norm_a = normalize_scope(scope_a)
    norm_b = normalize_scope(scope_b)
    if not norm_a or not norm_b:
        return False
    if norm_a == norm_b:
        return True
    return norm_a.startswith(f"{norm_b}/") or norm_b.startswith(f"{norm_a}/")


def effective_claim_strength(
    claim: Pheromone,
    *,
    now: float,
    decay_lambda: float = DEFAULT_DECAY_LAMBDA,
    reinforce_alpha: float = DEFAULT_REINFORCE_ALPHA,
) -> tuple[float, str]:
    """Compute FadeMem effective decayed strength and decay reason for a claim."""
    return _compute_decay_python(
        strength=claim.strength,
        created_at=claim.created_at,
        ttl_seconds=claim.ttl_seconds,
        access_count=claim.access_count,
        now=float(now),
        decay_lambda=decay_lambda,
        reinforce_alpha=reinforce_alpha,
        superseded=claim.superseded_by is not None,
    )


def owner_identity(claim: Pheromone) -> tuple[str, str]:
    """Return the normalized ``(author_cid, worktree_id)`` identity tuple."""
    return (claim.author_cid.strip(), claim.worktree_id.strip())


def is_same_owner(claim_a: Pheromone, claim_b: Pheromone) -> bool:
    """Return True when two claims belong to the same author/worktree owner."""
    author_a, wt_a = owner_identity(claim_a)
    author_b, wt_b = owner_identity(claim_b)
    if not author_a and not wt_a:
        return False
    if not author_b and not wt_b:
        return False
    if author_a and author_b and wt_a and wt_b:
        return author_a == author_b and wt_a == wt_b
    if author_a and author_b:
        return author_a == author_b
    if wt_a and wt_b:
        return wt_a == wt_b
    return False


def cluster_overlapping_claims(claims: Sequence[Pheromone]) -> list[list[Pheromone]]:
    """Group claim pheromones into connected components of overlapping scopes."""
    items = list(claims)
    n = len(items)
    if n == 0:
        return []

    parent = list(range(n))

    def _find(idx: int) -> int:
        while parent[idx] != idx:
            parent[idx] = parent[parent[idx]]
            idx = parent[idx]
        return idx

    def _union(a: int, b: int) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            parent[rb] = ra

    norm_scopes = [normalize_scope(ph.scope) for ph in items]
    for i in range(n):
        for j in range(i + 1, n):
            if scopes_overlap(norm_scopes[i], norm_scopes[j]):
                _union(i, j)

    groups: dict[int, list[Pheromone]] = {}
    for i, ph in enumerate(items):
        root = _find(i)
        groups.setdefault(root, []).append(ph)

    return sorted(
        groups.values(),
        key=lambda grp: min(normalize_scope(ph.scope) for ph in grp),
    )


@dataclass(frozen=True, slots=True)
class ContentionDecision:
    """Structured arbitration outcome for a cluster of overlapping claim scopes."""

    scope: str
    status: ContentionStatus
    winner: Pheromone | None
    winner_effective_strength: float
    losers: tuple[Pheromone, ...]
    suppressed_ids: tuple[str, ...]
    expired_ids: tuple[str, ...]
    overlapping_scopes: tuple[str, ...]
    reason: str
    mode: ContentionMode = "deterministic_s0"
    jev_decision: Any = None
    estimated_cost_usd: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope": self.scope,
            "status": self.status,
            "winner_id": self.winner.pheromone_id if self.winner is not None else None,
            "winner_author_cid": self.winner.author_cid if self.winner is not None else None,
            "winner_worktree_id": self.winner.worktree_id if self.winner is not None else None,
            "winner_effective_strength": round(self.winner_effective_strength, 6),
            "loser_ids": [ph.pheromone_id for ph in self.losers],
            "suppressed_ids": list(self.suppressed_ids),
            "expired_ids": list(self.expired_ids),
            "overlapping_scopes": list(self.overlapping_scopes),
            "reason": self.reason,
            "mode": self.mode,
            "estimated_cost_usd": self.estimated_cost_usd,
            "jev_decision": self.jev_decision,
        }


@dataclass(frozen=True, slots=True)
class ContentionReceipt:
    """Aggregate receipt for claim contention evaluation across a board snapshot."""

    evaluated_at: float
    claim_count: int
    active_claim_count: int
    expired_claim_count: int
    contended_group_count: int
    decisions: tuple[ContentionDecision, ...]
    suppressed_ids: tuple[str, ...]
    expired_ids: tuple[str, ...]
    schema_version: str = "ContentionReceiptV1"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "evaluated_at": self.evaluated_at,
            "claim_count": self.claim_count,
            "active_claim_count": self.active_claim_count,
            "expired_claim_count": self.expired_claim_count,
            "contended_group_count": self.contended_group_count,
            "suppressed_ids": list(self.suppressed_ids),
            "expired_ids": list(self.expired_ids),
            "decisions": [dec.to_dict() for dec in self.decisions],
        }


def arbitrate_claim_group(
    claims: Sequence[Pheromone],
    *,
    now: float | None = None,
    min_strength: float = _DEFAULT_MIN_STRENGTH,
    decay_lambda: float = DEFAULT_DECAY_LAMBDA,
    reinforce_alpha: float = DEFAULT_REINFORCE_ALPHA,
    use_jev: bool = False,
    ops_dir: Path | str | None = None,
) -> ContentionDecision:
    """Arbitrate a single overlapping group of claim pheromones deterministically.

    Winner ranking order:
    1. Highest effective FadeMem decayed strength.
    2. Most recent ``created_at`` timestamp.
    3. Lexicographically smallest ``pheromone_id`` (stable deterministic tie-break).
    """
    ts = time.time() if now is None else float(now)
    claim_items = [ph for ph in claims if ph.kind == "claim"]
    all_scopes = tuple(sorted({normalize_scope(ph.scope) for ph in claim_items}))
    primary_scope = all_scopes[0] if all_scopes else ""

    active_scored: list[tuple[float, Pheromone]] = []
    expired_ids: list[str] = []

    for ph in claim_items:
        eff, reason = effective_claim_strength(
            ph,
            now=ts,
            decay_lambda=decay_lambda,
            reinforce_alpha=reinforce_alpha,
        )
        if reason in ("expired", "superseded") or eff < min_strength:
            expired_ids.append(ph.pheromone_id)
        else:
            active_scored.append((eff, ph))

    expired_tuple = tuple(sorted(expired_ids))
    if not active_scored:
        decision = ContentionDecision(
            scope=primary_scope,
            status="expired",
            winner=None,
            winner_effective_strength=0.0,
            losers=(),
            suppressed_ids=(),
            expired_ids=expired_tuple,
            overlapping_scopes=all_scopes,
            reason="all_claims_expired_or_weak",
        )
        _emit_stigmergy_decision_effect(
            organ_id=_ORGAN_ID,
            action="arbitrate_claim_group",
            consumer_id="fractalpus.stigmergic_board.board",
            activation_mechanism="fractalpus/stigmergic_board/contention_breaker.py:arbitrate_claim_group",
            before=f"claims:{len(claim_items)}",
            after=f"expired:{len(expired_tuple)}",
            receipt_id=f"contention:{primary_scope}:expired",
            effective=bool(expired_tuple),
            ops_dir=ops_dir,
        )
        return decision

    # Sort descending by effective strength, descending by recency, ascending by pheromone_id.
    active_scored.sort(key=lambda item: (-item[0], -item[1].created_at, item[1].pheromone_id))
    winner_eff, winner = active_scored[0]
    losers = tuple(ph for _eff, ph in active_scored[1:])
    suppressed_ids = tuple(ph.pheromone_id for ph in losers)
    winner_scope = normalize_scope(winner.scope)

    if not losers:
        reason = "single_active_claim"
        status: ContentionStatus = "uncontested"
    elif all(is_same_owner(winner, loser) for loser in losers):
        reason = "idempotent_reclaim_same_owner"
        status = "resolved"
    else:
        reason = "highest_effective_strength_then_recency"
        status = "resolved"

    mode: ContentionMode = "deterministic_s0"
    jev_decision: Any = None
    estimated_cost_usd = 0.0

    has_multi_owner = any(not is_same_owner(winner, loser) for loser in losers)
    api_key = os.environ.get("JEV_API_KEY", "").strip()
    if use_jev and api_key and has_multi_owner:
        try:
            from fractalpus.budget.ledger import (
                HOSTED_JEV_MODEL_ID,
                estimate_hosted_jev_cost_usd,
            )
            from fractalpus.jev_adapter import ask_pack

            state = {
                "task": "claim_contention_arbitration",
                "scope": winner_scope,
                "claims": [
                    {
                        "id": ph.pheromone_id,
                        "scope": ph.scope,
                        "author_cid": ph.author_cid,
                        "worktree_id": ph.worktree_id,
                        "effective_strength": round(eff, 6),
                        "created_at": ph.created_at,
                    }
                    for eff, ph in active_scored
                ],
            }
            questions = [
                {
                    "id": "confirm_winner",
                    "type": "noul",
                    "instructions": "Does the highest-weighted claim cleanly supersede overlapping claims?",
                }
            ]
            jev_resp = ask_pack(
                state,
                questions,
                model=HOSTED_JEV_MODEL_ID,
                caller_scope="fractalpus.stigmergic_board.contention_breaker",
            )
            if getattr(jev_resp, "status", None) == "ok":
                in_tok = getattr(jev_resp, "input_tokens", None)
                out_tok = getattr(jev_resp, "output_tokens", 0)
                mode = "hosted_jev"
                jev_decision = getattr(jev_resp, "answers", None)
                estimated_cost_usd = estimate_hosted_jev_cost_usd(in_tok, out_tok)
        except (ImportError, OSError, RuntimeError, TypeError, ValueError):
            mode = "deterministic_s0"

    decision = ContentionDecision(
        scope=winner_scope,
        status=status,
        winner=winner,
        winner_effective_strength=winner_eff,
        losers=losers,
        suppressed_ids=suppressed_ids,
        expired_ids=expired_tuple,
        overlapping_scopes=all_scopes,
        reason=reason,
        mode=mode,
        jev_decision=jev_decision,
        estimated_cost_usd=estimated_cost_usd,
    )
    _emit_stigmergy_decision_effect(
        organ_id=_ORGAN_ID,
        action="arbitrate_claim_group",
        consumer_id="fractalpus.stigmergic_board.board",
        activation_mechanism="fractalpus/stigmergic_board/contention_breaker.py:arbitrate_claim_group",
        before=f"claims:{len(claim_items)}",
        after=f"{status}:winner={winner.pheromone_id}:suppressed={len(suppressed_ids)}",
        receipt_id=f"contention:{winner_scope}:{winner.pheromone_id}",
        effective=bool(suppressed_ids or expired_tuple),
        ops_dir=ops_dir,
    )
    return decision


def resolve_claim_contention(
    pheromones: Sequence[Pheromone],
    *,
    now: float | None = None,
    min_strength: float = _DEFAULT_MIN_STRENGTH,
    decay_lambda: float = DEFAULT_DECAY_LAMBDA,
    reinforce_alpha: float = DEFAULT_REINFORCE_ALPHA,
    use_jev: bool = False,
    ops_dir: Path | str | None = None,
) -> ContentionReceipt:
    """Evaluate and resolve claim contention across all overlapping scopes."""
    ts = time.time() if now is None else float(now)
    claims = [ph for ph in pheromones if ph.kind == "claim"]
    clusters = cluster_overlapping_claims(claims)

    decisions: list[ContentionDecision] = []
    all_suppressed: list[str] = []
    all_expired: list[str] = []
    contended_count = 0
    active_count = 0

    for cluster in clusters:
        dec = arbitrate_claim_group(
            cluster,
            now=ts,
            min_strength=min_strength,
            decay_lambda=decay_lambda,
            reinforce_alpha=reinforce_alpha,
            use_jev=use_jev,
            ops_dir=ops_dir,
        )
        decisions.append(dec)
        all_suppressed.extend(dec.suppressed_ids)
        all_expired.extend(dec.expired_ids)
        if dec.status == "resolved":
            contended_count += 1
        if dec.winner is not None:
            active_count += 1 + len(dec.losers)

    receipt = ContentionReceipt(
        evaluated_at=ts,
        claim_count=len(claims),
        active_claim_count=active_count,
        expired_claim_count=len(all_expired),
        contended_group_count=contended_count,
        decisions=tuple(decisions),
        suppressed_ids=tuple(all_suppressed),
        expired_ids=tuple(all_expired),
    )
    _emit_stigmergy_decision_effect(
        organ_id=_ORGAN_ID,
        action="resolve_claim_contention",
        consumer_id="fractalpus.stigmergic_board.board",
        activation_mechanism="fractalpus/stigmergic_board/contention_breaker.py:resolve_claim_contention",
        before=f"claims:{len(claims)}",
        after=f"resolved:{contended_count}:suppressed:{len(all_suppressed)}",
        receipt_id=f"contention_receipt:{len(claims)}:{len(all_suppressed)}",
        effective=bool(all_suppressed or all_expired),
        ops_dir=ops_dir,
    )
    return receipt
