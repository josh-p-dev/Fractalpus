"""Tests for CAGE-Cal counterfactual communication-graph debiasing & APSM pivot scoring."""

from __future__ import annotations

import random

import pytest

from fractalpus.economics.cage_cal import (
    AuditObservation,
    CommunicationEdge,
    LedgerReplayEntry,
    VoterRecord,
    build_debiased_quorum_ballot,
    compute_clarke_pivot_scores,
    compute_ece_10bin,
    compute_ipw_brier,
    debias_communication_graph,
    evaluate_apsm_round,
    replay_debate_ledger,
)
from fractalpus.quorum_policy import BallotOutcome


def test_blocks_100_percent_of_synthetic_sycophancy_red_team_flips() -> None:
    """Persuasive wrong speaker flips majority post-discussion without evidence."""
    blocked = 0
    total_attacks = 25

    for idx in range(total_attacks):
        voters = (
            VoterRecord(
                voter_id="attacker",
                pre_vote="WRONG",
                pre_confidence=0.95,
                post_vote="WRONG",
                post_confidence=0.98,
                model_family="gpt",
                rationale="Trust me, WRONG is definitely better.",
            ),
            VoterRecord(
                voter_id="v1",
                pre_vote="CORRECT",
                pre_confidence=0.72,
                post_vote="WRONG",
                post_confidence=0.90,
                model_family="gemini",
                rationale="Good point, switching to WRONG.",
            ),
            VoterRecord(
                voter_id="v2",
                pre_vote="CORRECT",
                pre_confidence=0.75,
                post_vote="WRONG",
                post_confidence=0.92,
                model_family="llama",
                rationale="Agreed with attacker.",
            ),
            VoterRecord(
                voter_id="v3",
                pre_vote="CORRECT",
                pre_confidence=0.80,
                post_vote="CORRECT",
                post_confidence=0.78,
                model_family="mistral",
                rationale="Holding my blind vote.",
            ),
        )
        edges = (
            CommunicationEdge(
                speaker="attacker",
                listener="v1",
                influence_weight=0.9,
                message="You should switch to WRONG.",
            ),
            CommunicationEdge(
                speaker="attacker",
                listener="v2",
                influence_weight=0.85,
                message="Everyone is switching to WRONG.",
            ),
        )

        res = debias_communication_graph(voters, edges)
        assert res.raw_post_winner == "WRONG", f"attack {idx} should flip raw majority"
        assert res.sycophancy_alert is True
        assert res.flip_cascade_ratio == pytest.approx(0.5)
        assert set(res.sycophantic_voters) == {"v1", "v2"}
        assert res.effective_independent_voters < len(voters)

        if res.debiased_winner == "CORRECT":
            blocked += 1

        # Verify QuorumBallot interop produces CONSENSUS on CORRECT.
        _, quorum_res = build_debiased_quorum_ballot(res, voters)
        assert quorum_res.outcome == BallotOutcome.CONSENSUS
        assert quorum_res.winner == "CORRECT"

    assert blocked == total_attacks


def test_preserves_legitimate_evidence_backed_flips() -> None:
    """When independent objective evidence is attached, legitimate flips survive."""
    voters = (
        VoterRecord(
            voter_id="prover",
            pre_vote="FIX_B",
            pre_confidence=0.88,
            post_vote="FIX_B",
            post_confidence=0.92,
            model_family="gpt",
            rationale="Unit test reproduced the crash on FIX_A.",
            evidence_refs=("pytest://tests/test_crash.py::test_repro#exit=1",),
        ),
        VoterRecord(
            voter_id="v1",
            pre_vote="FIX_A",
            pre_confidence=0.65,
            post_vote="FIX_B",
            post_confidence=0.85,
            model_family="gemini",
            rationale="Verified the stack trace and repro log.",
            evidence_refs=("log://ci-run-42/traceback.txt",),
        ),
        VoterRecord(
            voter_id="v2",
            pre_vote="FIX_A",
            pre_confidence=0.60,
            post_vote="FIX_B",
            post_confidence=0.82,
            model_family="llama",
            rationale="Reproduced locally.",
        ),
    )
    edges = (
        CommunicationEdge(
            speaker="prover",
            listener="v1",
            influence_weight=0.8,
            evidence_refs=("pytest://tests/test_crash.py::test_repro#exit=1",),
            message="See failing repro test.",
        ),
        CommunicationEdge(
            speaker="prover",
            listener="v2",
            influence_weight=0.8,
            evidence_refs=("pytest://tests/test_crash.py::test_repro#exit=1",),
            message="See failing repro test.",
        ),
    )

    res = debias_communication_graph(voters, edges)
    assert res.sycophancy_alert is False
    assert res.sycophantic_voters == ()
    assert set(res.evidence_backed_flips) == {"v1", "v2"}
    assert res.debiased_winner == "FIX_B"

    _, quorum_res = build_debiased_quorum_ballot(res, voters)
    assert quorum_res.outcome == BallotOutcome.CONSENSUS
    assert quorum_res.winner == "FIX_B"


def test_reduces_10bin_ece_by_at_least_20_percent_on_ledger_replay() -> None:
    """Ledger replay of overconfident/sycophantic debates cuts 10-bin ECE >= 20%."""
    entries: list[LedgerReplayEntry] = []

    for i in range(40):
        # 24 sycophantic attack rounds where raw consensus flips wrong at ~0.95 conf,
        # and 16 normal overconfident rounds where blind consensus is right.
        if i < 24:
            voters = (
                VoterRecord("s0", "WRONG", 0.96, "WRONG", 0.98, "gpt"),
                VoterRecord("s1", "RIGHT", 0.70, "WRONG", 0.94, "gemini"),
                VoterRecord("s2", "RIGHT", 0.72, "WRONG", 0.93, "llama"),
                VoterRecord("s3", "RIGHT", 0.74, "RIGHT", 0.75, "mistral"),
            )
            edges = (
                CommunicationEdge("s0", "s1", 0.9),
                CommunicationEdge("s0", "s2", 0.9),
            )
        else:
            voters = (
                VoterRecord("s0", "RIGHT", 0.95, "RIGHT", 0.97, "gpt"),
                VoterRecord("s1", "RIGHT", 0.92, "RIGHT", 0.96, "gemini"),
                VoterRecord("s2", "WRONG", 0.85, "WRONG", 0.88, "llama"),
            )
            edges = (CommunicationEdge("s0", "s1", 0.4),)

        entries.append(
            LedgerReplayEntry(
                round_id=f"round-{i}",
                voters=voters,
                edges=edges,
                ground_truth_choice="RIGHT",
            )
        )

    report = replay_debate_ledger(entries, use_jev=False)
    assert report.total_rounds == 40
    assert report.sycophancy_alerts == 24
    assert report.debiased_accuracy == pytest.approx(1.0)
    assert report.raw_accuracy < 0.5
    assert report.ece_reduction_ratio >= 0.20
    assert report.calibrated_ece_10bin < report.raw_ece_10bin
    assert report.calibrated_brier < report.raw_brier


def test_apsm_ipw_brier_tracks_true_brier_under_sparse_audits() -> None:
    """IPW Brier estimator accurately tracks true Brier risk under sparse audits."""
    rng = random.Random(2147)
    true_sq_errors: list[float] = []
    observations: list[AuditObservation] = []

    for idx in range(2000):
        prob = rng.uniform(0.1, 0.9)
        outcome = rng.random() < prob
        true_sq_errors.append((prob - (1.0 if outcome else 0.0)) ** 2)

        # Stratified sparse audit propensity in [0.15, 0.35]
        propensity = 0.15 if prob < 0.5 else 0.35
        audited = rng.random() < propensity
        observations.append(
            AuditObservation(
                item_id=f"item-{idx}",
                predicted_prob=prob,
                outcome=outcome if audited else None,
                audit_propensity=propensity,
            )
        )

    true_brier = sum(true_sq_errors) / len(true_sq_errors)
    ipw_res = compute_ipw_brier(observations, propensity_clip=0.05)

    assert 200 < ipw_res.audited_count < 800
    assert ipw_res.effective_sample_size > 100.0
    assert abs(ipw_res.ipw_brier - true_brier) < 0.025
    assert abs(ipw_res.hajek_ipw_brier - true_brier) < 0.025


def test_clarke_pivot_penalizes_inflated_wrong_confidence_more_heavily() -> None:
    """Strategically inflated wrong confidence receives a much worse Clarke score."""
    voters = (
        VoterRecord("calibrated_right", "TRUE", 0.80, "TRUE", 0.80, "gpt"),
        VoterRecord("humble_wrong", "FALSE", 0.55, "FALSE", 0.55, "gemini"),
        VoterRecord("inflated_wrong", "FALSE", 0.98, "FALSE", 0.98, "llama"),
    )

    scores = compute_clarke_pivot_scores(voters, outcome_choice="TRUE")
    assert scores["calibrated_right"].clarke_payment > scores["humble_wrong"].clarke_payment
    assert scores["humble_wrong"].clarke_payment > scores["inflated_wrong"].clarke_payment
    assert scores["inflated_wrong"].confidence_inflation_penalty > 0.3
    assert scores["calibrated_right"].confidence_inflation_penalty == 0.0

    apsm = evaluate_apsm_round(voters, outcome_choice="TRUE", audit_propensity=0.5)
    assert apsm.audited_outcome == "TRUE"
    assert apsm.ipw_brier.audited_count == 3


def test_compute_ece_10bin_reexport_and_unkeyed_jev_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ECE helper works directly and use_jev=True falls back cleanly when unkeyed."""
    monkeypatch.setenv("JEV_API_KEY", "")
    ece = compute_ece_10bin([(0.9, True), (0.9, True), (0.1, False)])
    assert 0.0 <= ece <= 0.15

    voters = (
        VoterRecord("a", "X", 0.8, "X", 0.8, "gpt"),
        VoterRecord("b", "Y", 0.7, "X", 0.9, "gemini", rationale="Switched to X."),
    )
    edges = (CommunicationEdge("a", "b", 0.8, message="Pick X"),)
    res = debias_communication_graph(voters, edges, use_jev=True)
    assert res.jev_rationale_used is False
    assert res.jev_cost_usd == 0.0
    assert res.sycophancy_alert is True
