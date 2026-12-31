"""Fail-closed edge tests for sale_dala_auction and speciation_engine (TJ-3 #6625)."""

from __future__ import annotations

import math

import pytest

from fractalpus.comms.sale_dala_auction import (
    BoardMessage,
    SaleAuctionConfig,
    StrategyBid,
    compute_externality_cost,
    compute_marginal_info_gain,
    evaluate_board_message,
    run_sale_auction,
)
from fractalpus.squads.speciation_engine import SpeciationEngine


def test_strategy_bid_rejects_bool_and_non_finite() -> None:
    with pytest.raises(TypeError, match="confidence"):
        StrategyBid(bidder_id="b1", model_tier="worker", confidence=True)
    with pytest.raises(TypeError, match="estimated_tokens"):
        StrategyBid(bidder_id="b1", model_tier="worker", estimated_tokens=True)
    with pytest.raises(TypeError, match="task_value_usd"):
        StrategyBid(bidder_id="b1", model_tier="worker", task_value_usd=False)
    with pytest.raises(TypeError, match="unit_token_cost_usd"):
        StrategyBid(bidder_id="b1", model_tier="worker", unit_token_cost_usd=True)
    with pytest.raises(ValueError, match="finite"):
        StrategyBid(bidder_id="b1", model_tier="worker", confidence=math.nan)
    with pytest.raises(ValueError, match="finite"):
        StrategyBid(bidder_id="b1", model_tier="worker", task_value_usd=math.inf)
    with pytest.raises(ValueError, match="finite"):
        StrategyBid(bidder_id="b1", model_tier="worker", unit_token_cost_usd=-0.1)


def test_strategy_bid_from_dict_fail_closed() -> None:
    with pytest.raises(TypeError, match="Mapping"):
        StrategyBid.from_dict("not-a-mapping")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="bidder_id"):
        StrategyBid.from_dict({"model_tier": "worker"})
    with pytest.raises(ValueError, match="model_tier"):
        StrategyBid.from_dict({"bidder_id": "b1", "model_tier": "  "})

    bid = StrategyBid.from_dict({"bidder_id": "b1", "model_tier": "worker"})
    assert bid.bidder_id == "b1"
    assert bid.model_tier == "worker"


def test_sale_auction_config_fail_closed() -> None:
    with pytest.raises(TypeError, match="max_bid_tokens"):
        SaleAuctionConfig(max_bid_tokens=True)
    with pytest.raises(ValueError, match="max_bid_tokens"):
        SaleAuctionConfig(max_bid_tokens=0)
    with pytest.raises(TypeError, match="task_value_usd"):
        SaleAuctionConfig(task_value_usd=False)
    with pytest.raises(ValueError, match="finite"):
        SaleAuctionConfig(task_value_usd=math.nan)
    with pytest.raises(ValueError, match="finite"):
        SaleAuctionConfig(tier_price_per_1k_tokens_usd={"worker": math.inf})
    with pytest.raises(TypeError, match="bool"):
        SaleAuctionConfig(tier_price_per_1k_tokens_usd={"worker": True})  # type: ignore[dict-item]


def test_run_sale_auction_rejects_malformed_bid() -> None:
    with pytest.raises(TypeError, match="StrategyBid or Mapping"):
        run_sale_auction([123], emit_telemetry=False)  # type: ignore[list-item]


def test_run_sale_auction_valid_flow() -> None:
    bids = [
        StrategyBid(
            bidder_id="w1",
            model_tier="worker",
            approach="Fix edge check.",
            expected_files=("a.py",),
            verification_oracle="pytest",
            estimated_tokens=500,
            confidence=0.9,
        ),
        StrategyBid(
            bidder_id="f1",
            model_tier="flagship",
            approach="Full rewrite.",
            expected_files=("a.py",),
            verification_oracle="pytest",
            estimated_tokens=2000,
            confidence=0.95,
        ),
    ]
    res = run_sale_auction(bids, emit_telemetry=False)
    assert res.winner is not None
    assert res.winner.bidder_id == "w1"
    assert res.flagship_avoided is True
    assert math.isfinite(res.estimated_savings_usd)


def test_board_message_and_dala_fail_closed() -> None:
    with pytest.raises(TypeError, match="reported_value"):
        BoardMessage(
            message_id="m1", sender_id="s1", envelope_kind="STATUS", content="hi", reported_value=True
        )
    with pytest.raises(ValueError, match="finite"):
        BoardMessage(
            message_id="m1", sender_id="s1", envelope_kind="STATUS", content="hi", reported_value=math.nan
        )
    with pytest.raises(TypeError, match="message_tokens"):
        BoardMessage(
            message_id="m1", sender_id="s1", envelope_kind="STATUS", content="hi", message_tokens=False
        )
    with pytest.raises(ValueError, match="message_tokens"):
        BoardMessage(
            message_id="m1", sender_id="s1", envelope_kind="STATUS", content="hi", message_tokens=0
        )
    with pytest.raises(TypeError, match="Mapping"):
        BoardMessage.from_dict(["bad"])  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="envelope_kind"):
        BoardMessage.from_dict({"message_id": "m1", "sender_id": "s1"})
    with pytest.raises(TypeError, match="BoardMessage or Mapping"):
        evaluate_board_message("bad", emit_telemetry=False)  # type: ignore[arg-type]


def test_compute_externality_and_marginal_info_gain_fail_closed() -> None:
    with pytest.raises(TypeError, match="awake_readers"):
        compute_externality_cost(
            awake_readers=True, reader_context_token_price=0.001, message_tokens=10
        )
    with pytest.raises(TypeError, match="reader_context_token_price"):
        compute_externality_cost(
            awake_readers=2, reader_context_token_price=False, message_tokens=10
        )
    with pytest.raises(TypeError, match="message_tokens"):
        compute_externality_cost(
            awake_readers=2, reader_context_token_price=0.001, message_tokens=True
        )
    with pytest.raises(ValueError, match="finite"):
        compute_marginal_info_gain("novel signal", token_weight=math.nan)
    with pytest.raises(ValueError, match="finite"):
        compute_marginal_info_gain("novel signal", claim_weight=-1.0)
    with pytest.raises(TypeError, match="blocker_weight"):
        compute_marginal_info_gain("novel signal", blocker_weight=True)
    with pytest.raises(ValueError, match="finite"):
        compute_marginal_info_gain("novel signal", contract_weight=math.inf)

    gain = compute_marginal_info_gain("novel database timeout isolated", blocker_delta=True)
    assert math.isfinite(gain)
    assert gain > 0.0


def test_speciation_engine_fail_closed_validation() -> None:
    engine = SpeciationEngine()
    squad = engine.birth_squad(
        "edge-check",
        domain_signature="edge-check",
        builder_globs=("fractalpus/edge_check/**",),
    )

    with pytest.raises(TypeError, match="solo_baseline_pass_rate"):
        engine.evaluate_squad_fitness(squad, [], solo_baseline_pass_rate=True)
    with pytest.raises(ValueError, match="solo_baseline_pass_rate"):
        engine.evaluate_squad_fitness(squad, [], solo_baseline_pass_rate=math.nan)
    with pytest.raises(ValueError, match="solo_baseline_pass_rate"):
        engine.evaluate_squad_fitness(squad, [], solo_baseline_pass_rate=1.5)
    with pytest.raises(ValueError, match="min_evidence"):
        engine.evaluate_squad_fitness(squad, [], min_evidence=-1)
    with pytest.raises(ValueError, match="min_evidence"):
        engine.evaluate_squad_fitness(squad, [], min_evidence=True)
    with pytest.raises(TypeError, match="min_wilson_promote"):
        engine.evaluate_squad_fitness(squad, [], min_wilson_promote=False)
    with pytest.raises(ValueError, match="min_wilson_promote"):
        engine.evaluate_squad_fitness(squad, [], min_wilson_promote=math.inf)

    with pytest.raises(ValueError, match="min_branch_evidence"):
        engine.specialize_and_split(squad, [], min_branch_evidence=0)
    with pytest.raises(ValueError, match="min_branch_evidence"):
        engine.specialize_and_split(squad, [], min_branch_evidence=True)
    with pytest.raises(TypeError, match="divergence_threshold"):
        engine.specialize_and_split(squad, [], divergence_threshold=True)
    with pytest.raises(ValueError, match="divergence_threshold"):
        engine.specialize_and_split(squad, [], divergence_threshold=math.nan)

    with pytest.raises(ValueError, match="min_evidence"):
        engine.prune_underperformers([squad], {}, min_evidence=-2)
    with pytest.raises(ValueError, match="min_evidence"):
        engine.prune_underperformers([squad], {}, min_evidence=False)

    metrics = engine.evaluate_squad_fitness(squad, [])
    assert metrics.n_attempts == 0
    assert math.isfinite(metrics.pass_rate)
