"""Tests for XS-1 (#7479) pheromone-weighted claim contention breaker."""

from __future__ import annotations

from pathlib import Path

from fractalpus.stigmergic_board.board import StigmergicBoard
from fractalpus.stigmergic_board.contention_breaker import (
    arbitrate_claim_group,
    cluster_overlapping_claims,
    is_same_owner,
    resolve_claim_contention,
    scopes_overlap,
)
from fractalpus.stigmergic_board.pheromone import Pheromone


def _make_claim(
    pheromone_id: str,
    scope: str,
    *,
    author_cid: str = "cid-a",
    worktree_id: str = "wt-a",
    strength: float = 0.8,
    created_at: float = 1000.0,
    ttl_seconds: float = 3600.0,
    summary: str = "claiming scope",
    superseded_by: str | None = None,
) -> Pheromone:
    return Pheromone(
        pheromone_id=pheromone_id,
        kind="claim",
        scope=scope,
        summary=summary,
        author_cid=author_cid,
        worktree_id=worktree_id,
        created_at=created_at,
        ttl_seconds=ttl_seconds,
        strength=strength,
        superseded_by=superseded_by,
    )


def test_scopes_overlap_hierarchical() -> None:
    assert scopes_overlap("wave/xs1", "wave/xs1")
    assert scopes_overlap("wave/xs1", "wave/xs1/board")
    assert scopes_overlap("wave\\xs1\\board", "wave/xs1")
    assert not scopes_overlap("wave/xs1", "wave/xs10")
    assert not scopes_overlap("wave/xs1", "wave/xs2")


def test_duplicate_claims_identical_scope_different_owners() -> None:
    now = 1200.0
    weak = _make_claim("cl-weak", "wave/xs1", author_cid="cid-a", worktree_id="wt-a", strength=0.4, created_at=1000.0)
    strong = _make_claim("cl-strong", "wave/xs1", author_cid="cid-b", worktree_id="wt-b", strength=0.9, created_at=1100.0)

    receipt = resolve_claim_contention([weak, strong], now=now)
    assert receipt.claim_count == 2
    assert receipt.active_claim_count == 2
    assert receipt.expired_claim_count == 0
    assert receipt.contended_group_count == 1
    assert len(receipt.decisions) == 1

    decision = receipt.decisions[0]
    assert decision.status == "resolved"
    assert decision.winner is not None
    assert decision.winner.pheromone_id == "cl-strong"
    assert decision.suppressed_ids == ("cl-weak",)
    assert decision.reason == "highest_effective_strength_then_recency"
    assert decision.mode == "deterministic_s0"


def test_overlapping_prefix_scopes_clustered_and_resolved() -> None:
    now = 1050.0
    parent_claim = _make_claim("cl-parent", "wave/xs1", author_cid="cid-a", worktree_id="wt-a", strength=0.6, created_at=1000.0)
    child_claim = _make_claim("cl-child", "wave/xs1/board", author_cid="cid-b", worktree_id="wt-b", strength=0.95, created_at=1040.0)
    unrelated_claim = _make_claim("cl-other", "wave/xs2", author_cid="cid-c", worktree_id="wt-c", strength=0.5, created_at=1000.0)

    clusters = cluster_overlapping_claims([parent_claim, child_claim, unrelated_claim])
    assert len(clusters) == 2

    receipt = resolve_claim_contention([parent_claim, child_claim, unrelated_claim], now=now)
    assert receipt.contended_group_count == 1
    assert receipt.suppressed_ids == ("cl-parent",)
    decisions_by_scope = {d.scope: d for d in receipt.decisions}
    assert decisions_by_scope["wave/xs1/board"].winner is not None
    assert decisions_by_scope["wave/xs1/board"].winner.pheromone_id == "cl-child"
    assert decisions_by_scope["wave/xs2"].status == "uncontested"


def test_decay_expiration_yields_to_fresher_claim() -> None:
    now = 5000.0
    expired = _make_claim(
        "cl-expired",
        "wave/xs1",
        author_cid="cid-old",
        worktree_id="wt-old",
        strength=1.0,
        created_at=1000.0,
        ttl_seconds=1000.0,
    )
    fresh = _make_claim(
        "cl-fresh",
        "wave/xs1",
        author_cid="cid-new",
        worktree_id="wt-new",
        strength=0.6,
        created_at=4900.0,
        ttl_seconds=3600.0,
    )

    decision = arbitrate_claim_group([expired, fresh], now=now)
    assert decision.status == "uncontested"
    assert decision.winner is not None
    assert decision.winner.pheromone_id == "cl-fresh"
    assert decision.suppressed_ids == ()
    assert decision.expired_ids == ("cl-expired",)


def test_all_claims_expired_returns_expired_status() -> None:
    old = _make_claim("cl-1", "wave/xs1", created_at=100.0, ttl_seconds=50.0)
    decision = arbitrate_claim_group([old], now=500.0)
    assert decision.status == "expired"
    assert decision.winner is None
    assert decision.expired_ids == ("cl-1",)


def test_deterministic_tie_breaking_and_idempotent_reclaim() -> None:
    now = 1000.0
    first = _make_claim("cl-b", "wave/xs1", author_cid="cid-a", worktree_id="wt-a", strength=0.8, created_at=1000.0)
    second = _make_claim("cl-a", "wave/xs1", author_cid="cid-a", worktree_id="wt-a", strength=0.8, created_at=1000.0)

    assert is_same_owner(first, second)
    decision = arbitrate_claim_group([first, second], now=now)
    assert decision.status == "resolved"
    assert decision.winner is not None
    assert decision.winner.pheromone_id == "cl-a"
    assert decision.suppressed_ids == ("cl-b",)
    assert decision.reason == "idempotent_reclaim_same_owner"

    # Reversing input order yields the exact same winner.
    decision_rev = arbitrate_claim_group([second, first], now=now)
    assert decision_rev.winner is not None
    assert decision_rev.winner.pheromone_id == "cl-a"


def test_board_integration_end_to_end_sqlite(tmp_path: Path) -> None:
    board = StigmergicBoard(board_dir=tmp_path / "board")
    try:
        t0 = 10_000.0
        c1 = board.post(
            kind="claim",
            scope="wave/xs1",
            summary="older weaker claim",
            author_cid="cid-1",
            worktree_id="wt-1",
            strength=0.4,
            created_at=t0,
            ttl_seconds=3600.0,
            pheromone_id="cl-board-1",
        )
        c2 = board.post(
            kind="claim",
            scope="wave/xs1/sub",
            summary="newer stronger claim",
            author_cid="cid-2",
            worktree_id="wt-2",
            strength=0.95,
            created_at=t0 + 10.0,
            ttl_seconds=3600.0,
            pheromone_id="cl-board-2",
        )

        digest = board.digest_for_agent(prefix="wave/xs1", use_jev=False, now=t0 + 20.0)
        contention = digest["claim_contention"]
        assert contention is not None
        assert contention["contended_group_count"] == 1
        assert contention["suppressed_ids"] == [c1.pheromone_id]

        receipt = board.resolve_claim_contention(
            prefix="wave/xs1",
            now=t0 + 20.0,
            use_jev=False,
            suppress_losers=True,
        )
        assert receipt["suppressed_ids"] == [c1.pheromone_id]

        loser_after = board.get(c1.pheromone_id)
        winner_after = board.get(c2.pheromone_id)
        assert loser_after is not None
        assert loser_after.superseded_by == c2.pheromone_id
        assert winner_after is not None
        assert winner_after.superseded_by is None
    finally:
        board.close()
