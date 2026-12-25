"""Behavioral tests for the Continuous Value-Per-Dollar-Per-Conflict-Cone Auction Scheduler."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    TYPESAFE_STD_2027_INPUT_USD_PER_1M,
    TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
)
from fractalpus.commands import discover_commands
from fractalpus.commands.auction_cmd import COMMAND_SPEC, cmd_auction, register_parser
from fractalpus.economics.auction_scheduler import (
    ConflictCone,
    ContinuousAuctionScheduler,
    HostResourceTelemetry,
    TaskBid,
    estimate_bid_jev_overhead_usd,
    globs_overlap,
    refine_bid_urgency_with_jev,
)


def test_disjoint_scheduling_picks_highest_value_per_dollar_first() -> None:
    scheduler = ContinuousAuctionScheduler()
    scheduler.submit_bids(
        [
            TaskBid(
                task_id="low-roi",
                expected_value=10.0,
                estimated_cost_usd=5.0,
                conflict_cone=ConflictCone(owned_globs=("src/a.py",)),
            ),
            TaskBid(
                task_id="high-roi",
                expected_value=20.0,
                estimated_cost_usd=2.0,
                conflict_cone=ConflictCone(owned_globs=("src/b.py",)),
            ),
            TaskBid(
                task_id="mid-roi",
                expected_value=15.0,
                estimated_cost_usd=3.0,
                conflict_cone=ConflictCone(owned_globs=("src/c.py",)),
            ),
        ]
    )

    first = scheduler.claim_next()
    second = scheduler.claim_next()
    third = scheduler.claim_next()
    fourth = scheduler.claim_next()

    assert first is not None and first.task_id == "high-roi"
    assert second is not None and second.task_id == "mid-roi"
    assert third is not None and third.task_id == "low-roi"
    assert fourth is None


def test_overlapping_conflict_cones_block_concurrent_claim_until_release() -> None:
    scheduler = ContinuousAuctionScheduler()
    scheduler.submit_bids(
        [
            TaskBid(
                task_id="writer-dir",
                expected_value=100.0,
                estimated_cost_usd=1.0,
                conflict_cone=ConflictCone(
                    owned_globs=("fractalpus/economics/**",),
                    ast_symbols=("fractalpus.economics.Auction",),
                ),
            ),
            TaskBid(
                task_id="writer-file-overlap",
                expected_value=80.0,
                estimated_cost_usd=1.0,
                conflict_cone=ConflictCone(owned_globs=("fractalpus/economics/auction_scheduler.py",)),
            ),
            TaskBid(
                task_id="writer-ast-overlap",
                expected_value=70.0,
                estimated_cost_usd=1.0,
                conflict_cone=ConflictCone(
                    owned_globs=("tests/other.py",),
                    ast_symbols=("fractalpus.economics.Auction.clear",),
                ),
            ),
            TaskBid(
                task_id="writer-disjoint",
                expected_value=10.0,
                estimated_cost_usd=1.0,
                conflict_cone=ConflictCone(owned_globs=("fractalpus/commands/auction_cmd.py",)),
            ),
        ]
    )

    # First continuous clear claims writer-dir and writer-disjoint, blocking both overlapping bids.
    claimed = scheduler.clear_batch()
    assert [lease.task_id for lease in claimed] == ["writer-dir", "writer-disjoint"]

    # Releasing writer-dir immediately unblocks writer-file-overlap WITHOUT waiting for writer-disjoint!
    assert scheduler.release_lease("writer-dir", completed=True) is True
    next_claimed = scheduler.clear_batch()
    assert [lease.task_id for lease in next_claimed] == [
        "writer-file-overlap",
        "writer-ast-overlap",
    ]
    assert "writer-disjoint" in scheduler.active_leases


def test_starvation_free_aging_promotes_stale_ready_tasks() -> None:
    scheduler = ContinuousAuctionScheduler(aging_half_life_seconds=100.0, aging_weight=1.0)
    scheduler.submit_bids(
        [
            TaskBid(
                task_id="fresh-high",
                expected_value=10.0,
                estimated_cost_usd=1.0,
                age_seconds=0.0,
                conflict_cone=ConflictCone(owned_globs=("src/shared.py",)),
            ),
            TaskBid(
                task_id="stale-ready",
                expected_value=5.0,
                estimated_cost_usd=1.0,
                age_seconds=300.0,  # aging_boost = 1 + 3.0 = 4.0 -> adjusted_value = 20.0
                conflict_cone=ConflictCone(owned_globs=("src/shared.py",)),
            ),
        ]
    )

    winner = scheduler.claim_next()
    assert winner is not None
    assert winner.task_id == "stale-ready"
    assert winner.score.aging_boost > 1.0


def test_dependency_dag_respected_and_incomplete_release_does_not_unblock() -> None:
    scheduler = ContinuousAuctionScheduler()
    scheduler.submit_bids(
        [
            TaskBid(
                task_id="step-1",
                expected_value=5.0,
                estimated_cost_usd=1.0,
                conflict_cone=ConflictCone(owned_globs=("a.py",)),
            ),
            TaskBid(
                task_id="step-2",
                expected_value=50.0,
                estimated_cost_usd=1.0,
                dependencies=("step-1",),
                conflict_cone=ConflictCone(owned_globs=("b.py",)),
            ),
            TaskBid(
                task_id="step-3",
                expected_value=100.0,
                estimated_cost_usd=1.0,
                dependencies=("step-2",),
                conflict_cone=ConflictCone(owned_globs=("c.py",)),
            ),
        ]
    )

    # Only step-1 is eligible initially despite step-3 having higher value.
    claimed_1 = scheduler.clear_batch()
    assert [lease.task_id for lease in claimed_1] == ["step-1"]

    # Releasing step-1 without completion (requeued) must NOT unblock step-2.
    assert scheduler.release_lease("step-1", completed=False, requeue=True) is True
    assert scheduler.score_bid(scheduler.pending_bids["step-2"]).eligible is False

    # Claim and complete step-1 -> step-2 immediately becomes claimable.
    assert scheduler.claim_next() is not None
    assert scheduler.release_lease("step-1", completed=True) is True
    claimed_2 = scheduler.clear_batch()
    assert [lease.task_id for lease in claimed_2] == ["step-2"]

    # Complete step-2 -> step-3 immediately becomes claimable.
    assert scheduler.release_lease("step-2", completed=True) is True
    claimed_3 = scheduler.clear_batch()
    assert [lease.task_id for lease in claimed_3] == ["step-3"]


def test_resource_governed_admission_respects_ram_budget_and_429_without_invented_caps() -> None:
    scheduler = ContinuousAuctionScheduler()
    task_ids = [f"task-{idx:02d}" for idx in range(12)]
    # Submit disjoint tasks; with ample resources all clear simultaneously (zero invented cap!).
    for idx, task_id in enumerate(task_ids):
        scheduler.submit_bid(
            TaskBid(
                task_id=task_id,
                expected_value=10.0 + idx,
                estimated_cost_usd=0.5,
                estimated_ram_gb=1.0,
                conflict_cone=ConflictCone(owned_globs=(f"pkg/mod_{idx}.py",)),
            )
        )

    # 1) HTTP 429 backoff blocks all admission.
    assert scheduler.clear_batch(HostResourceTelemetry(rate_limited_429=True)) == []

    # 2) Tight RAM (2.5 GB free, 1.0 GB per task) admits at most what fits in RAM.
    ram_claimed = scheduler.clear_batch(HostResourceTelemetry(free_ram_gb=2.5, min_ram_per_task_gb=1.0))
    assert len(ram_claimed) == 2

    # 3) Budget cap (2.0 USD total; 1.0 USD already active) admits only what fits in budget.
    budget_claimed = scheduler.clear_batch(
        HostResourceTelemetry(free_ram_gb=64.0, budget_remaining_usd=2.0)
    )
    assert len(budget_claimed) == 2

    # 4) Ample resources admit all remaining disjoint tasks at once with none stranded.
    rest_claimed = scheduler.clear_batch(HostResourceTelemetry(free_ram_gb=64.0))
    claimed_ids = {lease.task_id for lease in (*ram_claimed, *budget_claimed, *rest_claimed)}
    expected_rest_ids = set(task_ids) - {lease.task_id for lease in (*ram_claimed, *budget_claimed)}
    assert {lease.task_id for lease in rest_claimed} == expected_rest_ids
    assert claimed_ids == set(task_ids)
    assert set(scheduler.active_leases) == set(task_ids)
    assert scheduler.pending_bids == {}


def test_jev_pricing_ssot_and_unkeyed_deterministic_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    assert HOSTED_JEV_ENDPOINT.startswith("https://")
    cost = estimate_bid_jev_overhead_usd(input_tokens=1_000_000, output_tokens=500_000)
    expected = TYPESAFE_STD_2027_INPUT_USD_PER_1M + 0.5 * TYPESAFE_STD_2027_OUTPUT_USD_PER_1M
    assert cost == pytest.approx(expected)

    monkeypatch.setenv("JEV_API_KEY", "")
    bid = TaskBid(
        task_id="unkeyed-bid",
        expected_value=10.0,
        estimated_cost_usd=1.0,
        jev_urgency_score=0.8,
        conflict_cone=ConflictCone(owned_globs=("src/x.py",)),
    )
    assert refine_bid_urgency_with_jev(bid) == 0.8

    scheduler = ContinuousAuctionScheduler(use_jev_refinement=True)
    scheduler.submit_bid(bid)
    score = scheduler.score_bid(bid)
    assert score.jev_urgency_multiplier == pytest.approx(1.3)


def test_glob_overlap_semantics() -> None:
    assert globs_overlap("src/a.py", "src/a.py") is True
    assert globs_overlap("src/*.py", "src/a.py") is True
    assert globs_overlap("src/*.py", "src/*.md") is False
    assert globs_overlap("src/a/*.py", "src/b/*.py") is False
    assert globs_overlap("src/**", "src/deep/nested/file.py") is True


def test_cellular_cli_auction_discovery_and_json_roundtrip(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    registry = discover_commands()
    assert "auction" in registry
    assert registry["auction"].name == COMMAND_SPEC.name

    bids_file = tmp_path / "bids.json"
    bids_file.write_text(
        json.dumps(
            [
                {
                    "task_id": "t-high",
                    "expected_value": 40.0,
                    "estimated_cost_usd": 2.0,
                    "owned_globs": ["fractalpus/a.py"],
                },
                {
                    "task_id": "t-overlap",
                    "expected_value": 20.0,
                    "estimated_cost_usd": 2.0,
                    "owned_globs": ["fractalpus/a.py"],
                },
                {
                    "task_id": "t-disjoint",
                    "expected_value": 15.0,
                    "estimated_cost_usd": 1.0,
                    "owned_globs": ["fractalpus/b.py"],
                },
            ]
        ),
        encoding="utf-8",
    )

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    register_parser(subparsers)

    # 1. score
    args_score = parser.parse_args(["auction", "score", "--bids", str(bids_file), "--json"])
    assert cmd_auction(args_score) == 0
    score_out = json.loads(capsys.readouterr().out)
    assert score_out["command"] == "score"
    assert [item["task_id"] for item in score_out["ranked"]] == [
        "t-high",
        "t-disjoint",
        "t-overlap",
    ]

    # 2. clear
    args_clear = parser.parse_args(["auction", "clear", "--bids", str(bids_file), "--json"])
    assert cmd_auction(args_clear) == 0
    clear_out = json.loads(capsys.readouterr().out)
    assert clear_out["command"] == "clear"
    assert [item["task_id"] for item in clear_out["claimed"]] == ["t-high", "t-disjoint"]
    assert [item["task_id"] for item in clear_out["remaining_pending"]] == ["t-overlap"]

    # 3. status
    args_status = parser.parse_args(["auction", "status", "--bids", str(bids_file), "--json"])
    assert cmd_auction(args_status) == 0
    status_out = json.loads(capsys.readouterr().out)
    assert status_out["command"] == "status"
    assert status_out["pending_count"] == 3
