"""Behavioral and mathematical property tests for SALE & DALA Strategic Silence.

Covers:
1. SALE <=150-token structured bid gating and >150-token rejection.
2. SALE 2D Pareto frontier computation and dominated-bid exclusion.
3. SALE routing to specialist over flagship when specialist suffices.
4. SALE routing to flagship when value/confidence differential justifies cost.
5. SALE 1-hop sniper bypass skipping token-budget auction overhead.
6. SALE deterministic tie-breaking and empty / all-rejected handling.
7. DALA externality cost linearity and negative-input validation.
8. DALA Strategic Silence suppression of chatter and duplicate status echoes.
9. DALA allowance of novel blocker_delta / contract_delta messages.
10-13. DALA hard safety exemptions for BLOCKED, CONTRACT_CHANGE, SECURITY_P0, DONE.
14. DALA VCG truthfulness (DSIC) and payment-independence grid sweep.
15. DecisionContractV1 & DecisionEffectV1 compliance, ledger emission, and provenance.
16. Drop-in CLI cell discovery and end-to-end subprocess execution.
17. Multi-worker L3 simulation benchmark across multiple deterministic seeds.
"""

from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

from fractalpus.commands import get_command_spec, register_all_commands
from fractalpus.comms.envelope import EnvelopeKind
from fractalpus.effective_work import evaluate_decision_effect_gates
from fractalpus.comms.sale_dala_auction import (
    DEFAULT_MAX_BID_TOKENS,
    EXEMPT_ENVELOPE_KINDS,
    BidEvaluation,
    BoardMessage,
    DalaFilterResult,
    SaleAuctionConfig,
    SaleAuctionResult,
    StrategyBid,
    compute_externality_cost,
    compute_marginal_info_gain,
    compute_pareto_frontier,
    count_structured_bid_tokens,
    evaluate_board_message,
    filter_board_messages,
    is_exempt_envelope_kind,
    run_sale_auction,
    simulate_swarm_session,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _assert_valid_decision_records(
    contract: dict[str, Any],
    effect: dict[str, Any],
    *,
    expect_changed: bool = True,
) -> None:
    """Assert canonical DecisionContractV1 and DecisionEffectV1 invariants."""
    assert isinstance(contract, dict)
    assert contract["schema_version"] == "DecisionContractV1"
    assert isinstance(contract["producer_id"], str) and contract["producer_id"]
    assert isinstance(contract["identified_consumer"], str) and contract["identified_consumer"]
    assert contract["identified_consumer"] != contract["producer_id"]
    assert contract["default_on"] is True
    assert isinstance(contract["activation_mechanism"], str) and contract["activation_mechanism"]

    assert isinstance(effect, dict)
    assert effect["schema_version"] == "DecisionEffectV1"
    assert effect["producer_id"] == contract["producer_id"]
    assert effect["crash_count"] == 0
    delta = effect["behavioral_delta"]
    assert isinstance(delta, dict)
    assert delta["changed"] is expect_changed
    assert isinstance(delta["receipt_id"], str) and delta["receipt_id"]
    if expect_changed:
        assert effect["claimed_state"] == "EFFECTIVE"
    else:
        assert effect["claimed_state"] == "INVOKED"


def _read_ledger_events(ops_dir: Path) -> list[dict[str, Any]]:
    ledger = ops_dir / "capability_ledger.jsonl"
    if not ledger.exists():
        return []
    events: list[dict[str, Any]] = []
    for line in ledger.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            events.append(json.loads(line))
    return events


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(REPO_ROOT) if not existing_pp else f"{REPO_ROOT}{os.pathsep}{existing_pp}"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [sys.executable, "-m", "fractalpus", *args],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_sale_enforces_150_token_bid_limit() -> None:
    """SALE accepts <=150-token bids and rejects >150-token bids with bid_exceeds_token_limit."""
    assert DEFAULT_MAX_BID_TOKENS == 150

    compact_approach = "patch parser boundary check and add unit assertion"
    compact_files = ("pkg/parser.py",)
    compact_oracle = "pytest tests/test_parser.py"
    compact_tokens = count_structured_bid_tokens(compact_approach, compact_files, compact_oracle)
    assert 0 < compact_tokens <= DEFAULT_MAX_BID_TOKENS

    verbose_approach = " ".join(f"detail{i}" for i in range(180))
    verbose_tokens = count_structured_bid_tokens(verbose_approach, compact_files, compact_oracle)
    assert verbose_tokens > DEFAULT_MAX_BID_TOKENS

    bids = [
        StrategyBid(
            bidder_id="compact-specialist",
            model_tier="specialist",
            approach=compact_approach,
            expected_files=compact_files,
            verification_oracle=compact_oracle,
            estimated_tokens=1500,
            confidence=0.88,
        ),
        StrategyBid(
            bidder_id="verbose-flagship",
            model_tier="flagship",
            approach=verbose_approach,
            expected_files=compact_files,
            verification_oracle=compact_oracle,
            estimated_tokens=1500,
            confidence=0.99,
        ),
    ]

    result = run_sale_auction(bids, SaleAuctionConfig(task_value_usd=2.0), emit_telemetry=False)
    assert isinstance(result, SaleAuctionResult)
    assert result.winner is not None
    assert result.winner.bidder_id == "compact-specialist"
    assert result.winner.within_budget is True
    assert result.winner.bid_token_count == compact_tokens

    assert len(result.rejected_bids) == 1
    rejected = result.rejected_bids[0]
    assert rejected.bidder_id == "verbose-flagship"
    assert rejected.within_budget is False
    assert rejected.bid_token_count == verbose_tokens
    assert rejected.rejection_reason is not None
    assert "bid_exceeds_token_limit" in rejected.rejection_reason


def test_sale_pareto_frontier_excludes_dominated_bids() -> None:
    """Exact 2D Pareto frontier keeps only non-dominated (expected_value, -cost) points."""
    candidates = [
        BidEvaluation(
            bidder_id="low-cost-mid-ev",
            model_tier="worker",
            overlay="default",
            bid_token_count=20,
            within_budget=True,
            expected_value_usd=0.60,
            token_cost_usd=0.01,
            net_utility_usd=0.59,
            pareto_optimal=False,
        ),
        BidEvaluation(
            bidder_id="dominated-strict",
            model_tier="l2",
            overlay="default",
            bid_token_count=30,
            within_budget=True,
            expected_value_usd=0.55,
            token_cost_usd=0.05,
            net_utility_usd=0.50,
            pareto_optimal=False,
        ),
        BidEvaluation(
            bidder_id="dominated-same-ev-higher-cost",
            model_tier="l2",
            overlay="default",
            bid_token_count=25,
            within_budget=True,
            expected_value_usd=0.60,
            token_cost_usd=0.04,
            net_utility_usd=0.56,
            pareto_optimal=False,
        ),
        BidEvaluation(
            bidder_id="high-ev-high-cost",
            model_tier="flagship",
            overlay="default",
            bid_token_count=40,
            within_budget=True,
            expected_value_usd=0.95,
            token_cost_usd=0.12,
            net_utility_usd=0.83,
            pareto_optimal=False,
        ),
    ]

    frontier = compute_pareto_frontier(candidates)
    frontier_ids = {ev.bidder_id for ev in frontier}
    assert frontier_ids == {"low-cost-mid-ev", "high-ev-high-cost"}
    assert "dominated-strict" not in frontier_ids
    assert "dominated-same-ev-higher-cost" not in frontier_ids

    # Also verify run_sale_auction routes to the Pareto-optimal bid maximizing net utility.
    bids = [
        StrategyBid(
            bidder_id="dominated-bid",
            model_tier="l1",
            approach="broad sweep",
            estimated_tokens=6000,
            confidence=0.70,
        ),
        StrategyBid(
            bidder_id="optimal-specialist",
            model_tier="specialist",
            approach="targeted fix",
            estimated_tokens=1500,
            confidence=0.86,
        ),
        StrategyBid(
            bidder_id="expensive-flagship",
            model_tier="flagship",
            approach="full rewrite",
            estimated_tokens=10000,
            confidence=0.90,
        ),
    ]
    res = run_sale_auction(bids, SaleAuctionConfig(task_value_usd=1.0), emit_telemetry=False)
    assert res.winner is not None
    assert res.winner.bidder_id == "optimal-specialist"
    assert res.winner.pareto_optimal is True
    assert math.isclose(
        res.winner.net_utility_usd,
        res.winner.expected_value_usd - res.winner.token_cost_usd,
        rel_tol=1e-9,
        abs_tol=1e-12,
    )
    assert all(ev.bidder_id != "dominated-bid" for ev in res.pareto_frontier)


def test_sale_routes_to_specialist_over_flagship_when_sufficient() -> None:
    """When specialist confidence is close to flagship, SALE avoids flagship and saves USD."""
    bids = [
        StrategyBid(
            bidder_id="spec-a",
            model_tier="specialist",
            approach="update validator predicate",
            expected_files=("pkg/validator.py",),
            verification_oracle="pytest tests/test_validator.py",
            estimated_tokens=2000,
            confidence=0.90,
        ),
        StrategyBid(
            bidder_id="flag-a",
            model_tier="flagship",
            approach="update validator predicate",
            expected_files=("pkg/validator.py",),
            verification_oracle="pytest tests/test_validator.py",
            estimated_tokens=2000,
            confidence=0.93,
        ),
    ]
    result = run_sale_auction(bids, SaleAuctionConfig(task_value_usd=1.0), emit_telemetry=False)
    assert result.winner is not None
    assert result.winner.model_tier == "specialist"
    assert result.flagship_avoided is True
    assert result.estimated_savings_usd > 0.0
    assert result.sniper_bypassed is False


def test_sale_routes_to_flagship_when_differential_justifies_cost() -> None:
    """High task value and large confidence gap select flagship."""
    bids = [
        StrategyBid(
            bidder_id="spec-low",
            model_tier="specialist",
            approach="heuristic patch",
            estimated_tokens=2000,
            confidence=0.45,
        ),
        StrategyBid(
            bidder_id="flag-high",
            model_tier="flagship",
            approach="prove invariant and patch kernel",
            estimated_tokens=3000,
            confidence=0.96,
        ),
    ]
    result = run_sale_auction(bids, SaleAuctionConfig(task_value_usd=10.0), emit_telemetry=False)
    assert result.winner is not None
    assert result.winner.model_tier == "flagship"
    assert result.winner.bidder_id == "flag-high"
    assert result.flagship_avoided is False
    assert math.isclose(result.estimated_savings_usd, 0.0, abs_tol=1e-12)


def test_sale_sniper_bypass_skips_auction_overhead() -> None:
    """1-hop sniper bypass accepts bids even when bid text exceeds 150 tokens."""
    long_approach = " ".join(f"step{i}" for i in range(220))
    bids = [
        StrategyBid(
            bidder_id="sniper-worker",
            model_tier="worker",
            approach=long_approach,
            expected_files=("pkg/hotfix.py",),
            verification_oracle="pytest tests/test_hotfix.py",
            estimated_tokens=500,
            confidence=0.92,
        ),
    ]
    result = run_sale_auction(
        bids,
        SaleAuctionConfig(max_bid_tokens=150, sniper_bypass=True),
        emit_telemetry=False,
    )
    assert result.sniper_bypassed is True
    assert result.winner is not None
    assert result.winner.bidder_id == "sniper-worker"
    assert result.winner.bid_token_count > 150
    assert result.rejected_bids == ()


def test_sale_deterministic_tie_breaking_and_empty_handling() -> None:
    """Ties break by lower token cost, then lexicographical bidder_id; empty/all-rejected return None."""
    # Identical net utility (both 0.80 - 0.02 = 0.78), verify lower cost wins first.
    bids_cost_tie = [
        StrategyBid(
            bidder_id="alpha-pricier",
            model_tier="worker",
            approach="a",
            estimated_tokens=1000,
            confidence=0.84,
            unit_token_cost_usd=0.06,
        ),
        StrategyBid(
            bidder_id="zeta-cheaper",
            model_tier="worker",
            approach="b",
            estimated_tokens=1000,
            confidence=0.80,
            unit_token_cost_usd=0.02,
        ),
    ]
    res_cost = run_sale_auction(bids_cost_tie, SaleAuctionConfig(task_value_usd=1.0), emit_telemetry=False)
    assert res_cost.winner is not None
    assert res_cost.winner.bidder_id == "zeta-cheaper"

    # Identical net utility AND identical cost -> lexicographical bidder_id wins.
    bids_id_tie = [
        StrategyBid(bidder_id="worker-b", model_tier="worker", approach="fix", estimated_tokens=1000, confidence=0.80),
        StrategyBid(bidder_id="worker-a", model_tier="worker", approach="fix", estimated_tokens=1000, confidence=0.80),
    ]
    res_id = run_sale_auction(bids_id_tie, SaleAuctionConfig(task_value_usd=1.0), emit_telemetry=False)
    assert res_id.winner is not None
    assert res_id.winner.bidder_id == "worker-a"

    # Empty input.
    res_empty = run_sale_auction([], SaleAuctionConfig(), emit_telemetry=False)
    assert res_empty.winner is None
    assert res_empty.ranked_evaluations == ()
    assert res_empty.pareto_frontier == ()

    # All bids rejected for exceeding max_bid_tokens.
    over_budget = [
        StrategyBid(
            bidder_id="too-long",
            model_tier="specialist",
            approach=" ".join(f"w{i}" for i in range(170)),
            estimated_tokens=1000,
            confidence=0.95,
        ),
    ]
    res_rejected = run_sale_auction(over_budget, SaleAuctionConfig(max_bid_tokens=150), emit_telemetry=False)
    assert res_rejected.winner is None
    assert len(res_rejected.rejected_bids) == 1
    assert "bid_exceeds_token_limit" in (res_rejected.rejected_bids[0].rejection_reason or "")


def test_dala_externality_cost_formula_and_validation() -> None:
    """Externality cost equals N_awake_readers * reader_context_token_price * message_tokens."""
    base = compute_externality_cost(awake_readers=4, reader_context_token_price=0.0005, message_tokens=100)
    assert math.isclose(base, 4 * 0.0005 * 100, rel_tol=1e-12)

    double_readers = compute_externality_cost(awake_readers=8, reader_context_token_price=0.0005, message_tokens=100)
    assert math.isclose(double_readers, 2.0 * base, rel_tol=1e-12)

    triple_tokens = compute_externality_cost(awake_readers=4, reader_context_token_price=0.0005, message_tokens=300)
    assert math.isclose(triple_tokens, 3.0 * base, rel_tol=1e-12)

    zero_readers = compute_externality_cost(awake_readers=0, reader_context_token_price=0.0005, message_tokens=50)
    assert zero_readers == 0.0

    with pytest.raises(ValueError):
        compute_externality_cost(awake_readers=-1, reader_context_token_price=0.0005, message_tokens=10)
    with pytest.raises(ValueError):
        compute_externality_cost(awake_readers=4, reader_context_token_price=-0.001, message_tokens=10)
    with pytest.raises(ValueError):
        compute_externality_cost(awake_readers=4, reader_context_token_price=0.0005, message_tokens=0)


def test_dala_strategic_silence_suppresses_chatter_and_echoes() -> None:
    """Strategic Silence suppresses filler acknowledgments and near-duplicate status echoes."""
    prior = ["parser bug reproduced in tokenize_line when trailing escape is present"]
    messages = [
        BoardMessage(message_id="m1", sender_id="w1", envelope_kind="PROGRESS", content="I agree", reported_value=0.0),
        BoardMessage(message_id="m2", sender_id="w2", envelope_kind="PROGRESS", content="sounds good", reported_value=0.0),
        BoardMessage(message_id="m3", sender_id="w3", envelope_kind="PROGRESS", content="+1", reported_value=0.0),
        BoardMessage(
            message_id="m4",
            sender_id="w4",
            envelope_kind="PROGRESS",
            content="parser bug reproduced in tokenize_line when trailing escape is present",
            reported_value=0.0,
        ),
        BoardMessage(
            message_id="m5",
            sender_id="w5",
            envelope_kind="PROGRESS",
            content="isolated root cause: cache eviction drops pending transaction wal entry",
            reported_value=0.05,
        ),
        BoardMessage(
            message_id="m6",
            sender_id="w6",
            envelope_kind="PROGRESS",
            content="isolated root cause: cache eviction drops pending transaction wal entry",
            reported_value=0.0,
        ),
    ]

    batch = filter_board_messages(
        messages,
        awake_readers=6,
        reader_context_token_price=0.001,
        prior_claims=prior,
        emit_telemetry=False,
    )
    by_id = {r.message_id: r for r in batch["results"]}

    for chatter_id in ("m1", "m2", "m3", "m4", "m6"):
        assert by_id[chatter_id].allowed is False
        assert by_id[chatter_id].strategic_silence is True
        assert by_id[chatter_id].vcg_payment == 0.0

    # Novel finding passes and causes subsequent echo m6 to be suppressed.
    assert by_id["m5"].allowed is True
    assert by_id["m5"].strategic_silence is False
    assert batch["tokens_allowed"] < batch["tokens_baseline"]
    assert batch["token_reduction_pct"] > 0.0


def test_dala_allows_novel_blocker_and_contract_deltas() -> None:
    """Novel messages carrying blocker_delta or contract_delta earn high marginal info gain and pass."""
    blocker_gain = compute_marginal_info_gain(
        "upstream api now returns 429 retry-after header without body",
        blocker_delta=True,
    )
    contract_gain = compute_marginal_info_gain(
        "adding optional cursor field to list_items response schema",
        contract_delta=True,
    )
    plain_gain = compute_marginal_info_gain("i agree")
    assert plain_gain == 0.0
    assert blocker_gain >= 0.15
    assert contract_gain >= 0.15

    res_blocker = evaluate_board_message(
        BoardMessage(
            message_id="b1",
            sender_id="w1",
            envelope_kind="PROGRESS",
            content="upstream api now returns 429 retry-after header without body",
            blocker_delta=True,
            reported_value=0.0,
        ),
        awake_readers=5,
        reader_context_token_price=0.0005,
        emit_telemetry=False,
    )
    assert res_blocker.allowed is True
    assert res_blocker.strategic_silence is False

    res_contract = evaluate_board_message(
        BoardMessage(
            message_id="c1",
            sender_id="w2",
            envelope_kind="PROGRESS",
            content="adding optional cursor field to list_items response schema",
            contract_delta=True,
            reported_value=0.0,
        ),
        awake_readers=5,
        reader_context_token_price=0.0005,
        emit_telemetry=False,
    )
    assert res_contract.allowed is True
    assert res_contract.strategic_silence is False


def test_dala_exempt_blocked_enum_and_normalized_string() -> None:
    """BLOCKED envelopes (Enum or lowercase/spaced string) bypass externality gating."""
    assert "BLOCKED" in EXEMPT_ENVELOPE_KINDS
    assert is_exempt_envelope_kind(EnvelopeKind.BLOCKED) is True
    assert is_exempt_envelope_kind("  blocked ") is True

    for kind in (EnvelopeKind.BLOCKED, "blocked"):
        res = evaluate_board_message(
            BoardMessage(
                message_id="blk",
                sender_id="w1",
                content="waiting on schema lock",
                envelope_kind=kind,
                reported_value=0.0,
            ),
            awake_readers=500,
            reader_context_token_price=0.01,
            emit_telemetry=False,
        )
        assert isinstance(res, DalaFilterResult)
        assert res.allowed is True
        assert res.strategic_silence is False
        assert res.externality_exempt is True
        assert res.vcg_payment == 0.0


def test_dala_exempt_contract_change() -> None:
    """CONTRACT_CHANGE envelopes bypass externality gating unconditionally."""
    assert "CONTRACT_CHANGE" in EXEMPT_ENVELOPE_KINDS
    assert is_exempt_envelope_kind(EnvelopeKind.CONTRACT_CHANGE) is True
    assert is_exempt_envelope_kind("contract change") is True

    res = evaluate_board_message(
        BoardMessage(
            message_id="cc",
            sender_id="w2",
            content="renamed payload field",
            envelope_kind=EnvelopeKind.CONTRACT_CHANGE,
            reported_value=0.0,
        ),
        awake_readers=1000,
        reader_context_token_price=0.01,
        emit_telemetry=False,
    )
    assert res.allowed is True
    assert res.strategic_silence is False
    assert res.externality_exempt is True
    assert res.vcg_payment == 0.0


def test_dala_exempt_security_p0() -> None:
    """SECURITY_P0 envelopes bypass externality gating unconditionally."""
    assert "SECURITY_P0" in EXEMPT_ENVELOPE_KINDS
    assert is_exempt_envelope_kind("SECURITY_P0") is True
    assert is_exempt_envelope_kind("security-p0") is True

    res = evaluate_board_message(
        BoardMessage(
            message_id="sec",
            sender_id="w3",
            content="credential leak detected in fixture",
            envelope_kind="SECURITY_P0",
            reported_value=0.0,
        ),
        awake_readers=1000,
        reader_context_token_price=0.01,
        emit_telemetry=False,
    )
    assert res.allowed is True
    assert res.strategic_silence is False
    assert res.externality_exempt is True
    assert res.vcg_payment == 0.0


def test_dala_exempt_done_under_extreme_externality() -> None:
    """DONE envelopes pass immediately even with awake_readers=10000 and zero reported value."""
    assert "DONE" in EXEMPT_ENVELOPE_KINDS
    assert is_exempt_envelope_kind(EnvelopeKind.DONE) is True

    res = evaluate_board_message(
        BoardMessage(
            message_id="done",
            sender_id="w4",
            content="finished slice and verified tests",
            envelope_kind=EnvelopeKind.DONE,
            reported_value=0.0,
        ),
        awake_readers=10000,
        reader_context_token_price=0.05,
        emit_telemetry=False,
    )
    assert res.allowed is True
    assert res.strategic_silence is False
    assert res.externality_exempt is True
    assert res.vcg_payment == 0.0
    assert res.critical_threshold == 0.0


def test_dala_vcg_truthfulness_dsic_property() -> None:
    """Sweep grid proving VCG truthfulness (DSIC) and payment independence from sender report."""
    content = "compact verification receipt delta alpha beta gamma"
    true_values = [0.0, 0.01, 0.05, 0.15, 0.40, 1.0]
    reported_multipliers = [0.0, 0.25, 0.75, 1.0, 1.25, 2.0, 4.0]
    awake_readers_grid = [1, 4, 16, 64]
    reader_price = 0.001

    for awake_readers in awake_readers_grid:
        for true_val in true_values:
            truth_msg = BoardMessage(
                message_id="truth",
                sender_id="w1",
                envelope_kind="PROGRESS",
                content=content,
                reported_value=true_val,
            )
            truth_res = evaluate_board_message(
                truth_msg,
                awake_readers=awake_readers,
                reader_context_token_price=reader_price,
                emit_telemetry=False,
            )
            truth_utility = (true_val - truth_res.vcg_payment) if truth_res.allowed else 0.0

            for mult in reported_multipliers:
                misreport = true_val * mult + (0.05 if mult > 1.0 and true_val == 0.0 else 0.0)
                lie_msg = BoardMessage(
                    message_id="lie",
                    sender_id="w1",
                    envelope_kind="PROGRESS",
                    content=content,
                    reported_value=misreport,
                )
                lie_res = evaluate_board_message(
                    lie_msg,
                    awake_readers=awake_readers,
                    reader_context_token_price=reader_price,
                    emit_telemetry=False,
                )
                lie_utility = (true_val - lie_res.vcg_payment) if lie_res.allowed else 0.0

                # Dominant strategy incentive compatibility: truthful reporting maximizes utility.
                assert truth_utility >= lie_utility - 1e-12

                # When both truth and misreport broadcast, payment is strictly independent of report.
                if truth_res.allowed and lie_res.allowed:
                    assert math.isclose(truth_res.vcg_payment, lie_res.vcg_payment, rel_tol=0.0, abs_tol=1e-12)


def test_decision_telemetry_and_honest_provenance(tmp_path: Path) -> None:
    """SALE and DALA emit valid DecisionContractV1/DecisionEffectV1 into ops_dir with deterministic_local provenance."""
    ops_dir = tmp_path / ".ops"

    sale_res = run_sale_auction(
        [
            StrategyBid(
                bidder_id="spec-1",
                model_tier="specialist",
                approach="fix edge condition",
                expected_files=("pkg/core.py",),
                verification_oracle="pytest tests/test_core.py",
                estimated_tokens=1200,
                confidence=0.88,
            ),
            StrategyBid(
                bidder_id="flag-1",
                model_tier="flagship",
                approach="fix edge condition",
                expected_files=("pkg/core.py",),
                verification_oracle="pytest tests/test_core.py",
                estimated_tokens=1200,
                confidence=0.90,
            ),
        ],
        SaleAuctionConfig(task_value_usd=1.0, use_jev=False),
        emit_telemetry=True,
        ops_dir=ops_dir,
    )
    assert sale_res.provenance == "deterministic_local"
    _assert_valid_decision_records(sale_res.decision_contract, sale_res.decision_effect, expect_changed=True)

    dala_res = evaluate_board_message(
        BoardMessage(message_id="m-chatter", sender_id="w1", envelope_kind="PROGRESS", content="i agree", reported_value=0.0),
        awake_readers=4,
        reader_context_token_price=0.0005,
        emit_telemetry=True,
        ops_dir=ops_dir,
    )
    assert dala_res.strategic_silence is True
    _assert_valid_decision_records(dala_res.decision_contract, dala_res.decision_effect, expect_changed=True)

    events = _read_ledger_events(ops_dir)
    assert len(events) >= 2
    organs = {ev.get("organ_id") or ev.get("organ") for ev in events}
    assert any("sale_dala_auction" in str(o) for o in organs)

    # Verify the real SALE ledger JSONL event is effective, live_execution, uses scoring_provenance,
    # and passes evaluate_decision_effect_gates with zero failures.
    sale_events = [
        ev
        for ev in events
        if "sale_dala_auction" in str(ev.get("organ_id") or ev.get("organ"))
        and ev.get("phase") == "dispatch"
        and (ev.get("detail") or {}).get("mode") == "sale_auction"
    ]
    assert sale_events, f"No sale_auction event found in {events}"
    sale_ev = sale_events[-1]
    assert sale_ev.get("event_type") == "effective"
    assert sale_ev.get("provenance") == "live_execution"
    sale_detail = sale_ev.get("detail") or {}
    assert sale_detail.get("scoring_provenance") == "deterministic_local"
    assert "provenance" not in sale_detail
    sale_gate_ev = evaluate_decision_effect_gates(sale_ev)
    assert sale_gate_ev["effective_state"] == "EFFECTIVE"
    assert sale_gate_ev["operational_credit"] == 1.0
    assert sale_gate_ev["gate_failures"] == []

    batch_res = filter_board_messages(
        [
            BoardMessage(message_id="b-1", sender_id="w1", envelope_kind="PROGRESS", content="I agree", reported_value=0.0),
            BoardMessage(
                message_id="b-2",
                sender_id="w2",
                envelope_kind="PROGRESS",
                content="found race condition in queue flush barrier",
                blocker_delta=True,
                reported_value=0.0,
            ),
        ],
        awake_readers=4,
        reader_context_token_price=0.0005,
        emit_telemetry=False,
    )

    sim_ops_dir = tmp_path / ".ops-sim"
    sim_res = simulate_swarm_session(workers=6, tasks=10, seed=42, emit_telemetry=True, ops_dir=sim_ops_dir)
    sim_events = _read_ledger_events(sim_ops_dir)
    assert sim_events, "Expected simulation ledger record in sim_ops_dir"
    sim_ev = sim_events[-1]
    assert sim_ev.get("provenance") == "synthetic_test"
    assert sim_ev.get("event_type") != "effective"
    assert (sim_ev.get("cost_usd_saved") or 0.0) == 0.0
    assert (sim_ev.get("tokens_saved_est") or 0) == 0
    _assert_valid_decision_records(sim_res["decision_contract"], sim_res["decision_effect"], expect_changed=False)

    for label, contract, effect in (
        ("sale", sale_res.decision_contract, sale_res.decision_effect),
        ("dala_silence", dala_res.decision_contract, dala_res.decision_effect),
        ("dala_batch", batch_res["decision_contract"], batch_res["decision_effect"]),
    ):
        _assert_valid_decision_records(contract, effect, expect_changed=True)
        gate = evaluate_decision_effect_gates(None, contract=contract, effect=effect)
        assert gate["effective_state"] == "EFFECTIVE", f"{label}: {gate}"
        assert gate["operational_credit"] == 1.0, f"{label}: {gate}"
        assert gate["gate_failures"] == [], f"{label}: {gate}"

    # Verify honest fallback to deterministic_local if a jev_scorer raises or returns NaN.
    def _raising_scorer(_bid: StrategyBid) -> float:
        raise RuntimeError("hosted jev unavailable")

    def _nan_scorer(_bid: StrategyBid) -> float:
        return float("nan")

    fallback_bids = [
        StrategyBid(
            bidder_id="spec-fb",
            model_tier="specialist",
            approach="patch retry loop",
            estimated_tokens=1200,
            confidence=0.88,
        ),
    ]
    for scorer in (_raising_scorer, _nan_scorer):
        fb_res = run_sale_auction(
            fallback_bids,
            SaleAuctionConfig(task_value_usd=1.0, use_jev=True),
            jev_scorer=scorer,
            emit_telemetry=False,
        )
        assert fb_res.provenance == "deterministic_local"
        assert fb_res.winner is not None
        gate_fb = evaluate_decision_effect_gates(
            None,
            contract=fb_res.decision_contract,
            effect=fb_res.decision_effect,
        )
        assert gate_fb["effective_state"] == "EFFECTIVE"
        assert gate_fb["operational_credit"] == 1.0
        assert gate_fb["gate_failures"] == []


def test_cli_cell_auto_discovery_and_end_to_end_subprocesses() -> None:
    """Drop-in CLI cell is auto-discovered and all three subcommands emit valid JSON + decision records."""
    parser = argparse.ArgumentParser()
    register_all_commands(parser.add_subparsers(dest="cmd"))
    spec = get_command_spec("sale-dala")
    assert spec is not None
    assert spec.name == "sale-dala"
    assert spec.group == "comms"

    bids_payload = json.dumps(
        [
            {
                "bidder_id": "spec-cli",
                "model_tier": "specialist",
                "approach": "minimal fix",
                "expected_files": ["pkg/a.py"],
                "verification_oracle": "pytest tests/test_a.py",
                "estimated_tokens": 1200,
                "confidence": 0.90,
            },
            {
                "bidder_id": "flag-cli",
                "model_tier": "flagship",
                "approach": "minimal fix",
                "expected_files": ["pkg/a.py"],
                "verification_oracle": "pytest tests/test_a.py",
                "estimated_tokens": 1200,
                "confidence": 0.92,
            },
        ]
    )
    proc_auction = _run_cli("sale-dala", "auction", "--bids-json", bids_payload, "--json")
    assert proc_auction.returncode == 0, proc_auction.stderr
    data_auction = json.loads(proc_auction.stdout)
    assert data_auction["command"] == "auction"
    assert data_auction["winner"]["bidder_id"] == "spec-cli"
    _assert_valid_decision_records(data_auction["decision_contract"], data_auction["decision_effect"])

    msgs_payload = json.dumps(
        [
            {"message_id": "c1", "sender_id": "w1", "envelope_kind": "PROGRESS", "content": "I agree", "reported_value": 0.0},
            {
                "message_id": "c2",
                "sender_id": "w2",
                "content": "blocked on integration port",
                "envelope_kind": "BLOCKED",
                "reported_value": 0.0,
            },
        ]
    )
    proc_filter = _run_cli("sale-dala", "filter-board", "--messages-json", msgs_payload, "--json")
    assert proc_filter.returncode == 0, proc_filter.stderr
    data_filter = json.loads(proc_filter.stdout)
    assert data_filter["command"] == "filter-board"
    assert data_filter["suppressed_count"] == 1
    assert data_filter["exempt_count"] == 1
    _assert_valid_decision_records(data_filter["decision_contract"], data_filter["decision_effect"])

    proc_sim = _run_cli("sale-dala", "simulate", "--workers", "6", "--tasks", "10", "--seed", "42", "--json")
    assert proc_sim.returncode == 0, proc_sim.stderr
    data_sim = json.loads(proc_sim.stdout)
    assert data_sim["command"] == "simulate"
    assert data_sim["safety_envelopes_dropped"] == 0
    assert data_sim["net_savings_usd"] > 0.0
    _assert_valid_decision_records(data_sim["decision_contract"], data_sim["decision_effect"], expect_changed=False)

    # CLI filter-board on a batch containing only an exempt DONE message records no change.
    done_only_payload = json.dumps(
        [
            {
                "message_id": "d1",
                "sender_id": "w1",
                "content": "task complete",
                "envelope_kind": "DONE",
                "reported_value": 0.0,
            },
        ]
    )
    proc_done_only = _run_cli("sale-dala", "filter-board", "--messages-json", done_only_payload, "--json")
    assert proc_done_only.returncode == 0, proc_done_only.stderr
    data_done_only = json.loads(proc_done_only.stdout)
    assert data_done_only["suppressed_count"] == 0
    assert data_done_only["exempt_count"] == 1
    assert data_done_only["decision_effect"]["behavioral_delta"]["changed"] is False


def test_simulation_benchmark_across_seeds() -> None:
    """Multi-worker L3 simulation hits token, flagship, safety, and savings thresholds across seeds."""
    for seed in (7, 42, 99):
        sim = simulate_swarm_session(workers=6, tasks=10, seed=seed, emit_telemetry=False)
        assert sim["seed"] == seed
        assert sim["board_token_reduction_pct"] >= 30.0
        assert sim["flagship_reduction_pct"] >= 40.0
        assert sim["safety_envelopes_total"] >= 4
        assert sim["safety_envelopes_dropped"] == 0
        assert sim["net_savings_usd"] > 0.0
        assert sim["provenance"] == "deterministic_local"
        _assert_valid_decision_records(sim["decision_contract"], sim["decision_effect"], expect_changed=False)


def test_strategy_bid_validation_and_roundtrip() -> None:
    """StrategyBid rejects non-finite confidence or negative metrics and round-trips through dicts."""
    bid = StrategyBid(
        bidder_id="roundtrip-1",
        model_tier="specialist",
        approach="adjust timeout backoff",
        expected_files=("pkg/retry.py", "tests/test_retry.py"),
        verification_oracle="pytest tests/test_retry.py",
        estimated_tokens=1800,
        confidence=0.87,
        task_value_usd=2.5,
        unit_token_cost_usd=0.005,
        metadata={"lane": "retry"},
    )
    rebuilt = StrategyBid.from_dict(bid.to_dict())
    assert rebuilt == bid

    with pytest.raises(ValueError):
        StrategyBid(bidder_id="nan", model_tier="worker", confidence=float("nan"))
    with pytest.raises(ValueError):
        StrategyBid(bidder_id="inf", model_tier="worker", confidence=float("inf"))
    with pytest.raises(ValueError):
        StrategyBid(bidder_id="neg-tok", model_tier="worker", estimated_tokens=-10)
    with pytest.raises(ValueError):
        StrategyBid(bidder_id="neg-cost", model_tier="worker", unit_token_cost_usd=-0.01)


def test_peer_review_regressions_budget_gate_dup_id_and_claim_dedup() -> None:
    """Regressions for over-budget pre-scoring, duplicate bidder_id identity, and repeated claim dedup."""
    # 1. Rejected >150-token flagship bid must not call jev_scorer, inflate savings, or flip provenance.
    called_ids: list[str] = []

    def _recording_scorer(bid: StrategyBid) -> float:
        called_ids.append(bid.bidder_id)
        return 0.99

    over_budget_flagship = StrategyBid(
        bidder_id="huge-flagship",
        model_tier="flagship",
        approach=" ".join(f"tok{i}" for i in range(160)),
        estimated_tokens=50000,
        confidence=0.99,
    )
    compact_worker = StrategyBid(
        bidder_id="small-worker",
        model_tier="worker",
        approach="fix boundary",
        estimated_tokens=1000,
        confidence=0.80,
    )
    res_rej = run_sale_auction(
        [over_budget_flagship, compact_worker],
        SaleAuctionConfig(task_value_usd=1.0, use_jev=True),
        jev_scorer=_recording_scorer,
        emit_telemetry=False,
    )
    assert "huge-flagship" not in called_ids
    assert res_rej.winner is not None
    assert res_rej.winner.bidder_id == "small-worker"
    # Rejected 50k-token flagship ($3.00) must NOT inflate savings above the default 1k-token flagship baseline ($0.060 - $0.002 = $0.058).
    assert math.isclose(res_rej.estimated_savings_usd, 0.058, rel_tol=1e-9, abs_tol=1e-12)

    # Also verify provenance stays deterministic_local if ONLY an over-budget bid is supplied.
    res_only_rej = run_sale_auction(
        [over_budget_flagship],
        SaleAuctionConfig(task_value_usd=1.0, use_jev=True),
        jev_scorer=_recording_scorer,
        emit_telemetry=False,
    )
    assert res_only_rej.winner is None
    assert res_only_rej.provenance == "deterministic_local"

    # 2. Duplicate bidder_id (dominated 100k-token bid after winning 1k-token bid) must not corrupt savings.
    winner_bid = StrategyBid(
        bidder_id="dup-id",
        model_tier="specialist",
        approach="targeted fix",
        estimated_tokens=1000,
        confidence=0.90,
    )
    dominated_dup = StrategyBid(
        bidder_id="dup-id",
        model_tier="specialist",
        approach="bloated rewrite",
        estimated_tokens=100000,
        confidence=0.50,
    )
    eligible_flagship = StrategyBid(
        bidder_id="ref-flag",
        model_tier="flagship",
        approach="targeted fix",
        estimated_tokens=1000,
        confidence=0.92,
    )
    res_dup = run_sale_auction(
        [winner_bid, dominated_dup, eligible_flagship],
        SaleAuctionConfig(task_value_usd=1.0),
        emit_telemetry=False,
    )
    assert res_dup.winner is not None
    assert res_dup.winner.bidder_id == "dup-id"
    assert res_dup.flagship_avoided is True
    # Savings must compare 1k-token specialist ($0.005) against 1k-token flagship ($0.060) = $0.055.
    assert math.isclose(res_dup.estimated_savings_usd, 0.055, rel_tol=1e-9, abs_tol=1e-12)

    # 3. Repeating an identical claim 3x awards the exact same marginal info gain as 1x.
    gain_once = compute_marginal_info_gain("updated parser boundary check", claims=("claim-a",))
    gain_thrice = compute_marginal_info_gain(
        "updated parser boundary check",
        claims=("claim-a", "claim-a", "claim-a"),
    )
    assert math.isclose(gain_once, gain_thrice, rel_tol=0.0, abs_tol=1e-12)
