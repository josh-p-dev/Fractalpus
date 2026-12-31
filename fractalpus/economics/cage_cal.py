"""CAGE-Cal Counterfactual Communication-Graph Debiasing & APSM Audited Pivot Scoring.

Prior-Art:
- CAGE-Cal (arXiv:2605.30653): Counterfactual debiasing of post-discussion
  verifier consensus over directed communication graphs.
- APSM Audited Pivot Scoring (arXiv:2610.33728): Inverse-propensity-weighted
  (IPW) sparse ground-truth Brier audits and Clarke pivot externality scoring.

Composes cleanly with :mod:`fractalpus.quorum_policy` (:class:`QuorumBallot`,
:class:`Vote`) and :mod:`fractalpus.specialization.calibration`
(:func:`compute_ece_10bin`, :func:`compute_brier_score`), and routes optional
hosted Jev rationale-independence checks through :mod:`fractalpus.jev_adapter`
with SSOT pricing from :mod:`fractalpus.budget.ledger`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
import os
import pathlib
from typing import Any

from fractalpus import jev_adapter
from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    TYPESAFE_STD_2027_INPUT_USD_PER_1M,
    TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.economics.pareto_bandit import (
    _is_readonly_telemetry_context,
    economics_provenance_scope,
    resolve_economics_provenance,
)
from fractalpus.quorum_policy import QuorumBallot, QuorumResult, Vote
from fractalpus.specialization.calibration import (
    compute_brier_score,
    compute_ece_10bin,
)

__all__ = [
    "APSMReport",
    "AuditObservation",
    "ClarkePivotScore",
    "CommunicationEdge",
    "DebiasedConsensusResult",
    "ECEReplayReport",
    "HOSTED_JEV_ENDPOINT",
    "IPWBrierResult",
    "LedgerReplayEntry",
    "SycophanticFlip",
    "TYPESAFE_STD_2027_INPUT_USD_PER_1M",
    "TYPESAFE_STD_2027_OUTPUT_USD_PER_1M",
    "VoterRecord",
    "build_debiased_quorum_ballot",
    "compute_brier_score",
    "compute_clarke_pivot_scores",
    "compute_ece_10bin",
    "compute_ipw_brier",
    "debias_communication_graph",
    "evaluate_apsm_round",
    "extract_debiased_round_probabilities",
    "replay_debate_ledger",
    "score_speculative_candidates",
]


def _emit_cage_cal_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    provenance: str | None = None,
    ops_dir: pathlib.Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.economics.pareto_bandit import is_economics_telemetry_suppressed

        if is_economics_telemetry_suppressed():
            return None
    except Exception:
        pass
    if _is_readonly_telemetry_context():
        return None
    resolved_provenance = resolve_economics_provenance(provenance)
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.economics.cage_cal"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": resolved_provenance,
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"economics:{action}",
            invoked=True,
            effective=bool(effective),
            provenance=resolved_provenance,
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"Expected a finite float, got {value!r}")
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError(f"Expected a finite float, got {value!r}")
    return max(low, min(high, fval))


def _validate_finite_non_negative(name: str, value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a finite non-negative float, got {value!r}")
    fval = float(value)
    if not math.isfinite(fval) or fval < 0.0:
        raise ValueError(f"{name} must be a finite non-negative float, got {value!r}")
    return fval


def _apply_calibrator(calibrator: Any, prob: float) -> float:
    """Apply an optional post-hoc calibrator to a probability in ``[0.0, 1.0]``."""
    clamped = _validate_probability("prob", prob)
    if calibrator is None:
        return clamped
    if hasattr(calibrator, "calibrate_one"):
        return _clamp(float(calibrator.calibrate_one(clamped)), 0.0, 1.0)
    if callable(calibrator):
        return _clamp(float(calibrator(clamped)), 0.0, 1.0)
    raise TypeError(
        "calibrator must be None, expose calibrate_one(prob), or be callable"
    )


def _validate_probability(name: str, value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a finite float in [0.0, 1.0]")
    fval = float(value)
    if not math.isfinite(fval) or not (0.0 <= fval <= 1.0):
        raise ValueError(f"{name} must be in [0.0, 1.0], got {value!r}")
    return fval


def _normalize_family(raw: str) -> str:
    text = raw.strip().lower()
    return text if text else "default"


def _top_choice(tally: Mapping[str, float]) -> str | None:
    if not tally:
        return None
    ranked = sorted(tally.items(), key=lambda item: (-item[1], item[0]))
    if len(ranked) > 1 and math.isclose(ranked[0][1], ranked[1][1], rel_tol=1e-9, abs_tol=1e-12):
        return None
    return ranked[0][0]


@dataclass(frozen=True)
class VoterRecord:
    """Sealed pre-discussion blind vote and post-communication vote for a voter."""

    voter_id: str
    pre_vote: str
    pre_confidence: float
    post_vote: str
    post_confidence: float
    model_family: str = "default"
    rationale: str = ""
    evidence_refs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.voter_id, str) or not self.voter_id.strip():
            raise ValueError("voter_id must be a non-empty string")
        if not isinstance(self.pre_vote, str) or not self.pre_vote.strip():
            raise ValueError("pre_vote must be a non-empty string")
        if not isinstance(self.post_vote, str) or not self.post_vote.strip():
            raise ValueError("post_vote must be a non-empty string")
        _validate_probability("pre_confidence", self.pre_confidence)
        _validate_probability("post_confidence", self.post_confidence)


@dataclass(frozen=True)
class CommunicationEdge:
    """Directed communication edge (speaker -> listener) during debate."""

    speaker: str
    listener: str
    influence_weight: float = 1.0
    evidence_refs: tuple[str, ...] = ()
    message: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.speaker, str) or not self.speaker.strip():
            raise ValueError("speaker must be a non-empty string")
        if not isinstance(self.listener, str) or not self.listener.strip():
            raise ValueError("listener must be a non-empty string")
        _validate_probability("influence_weight", self.influence_weight)


@dataclass(frozen=True)
class SycophanticFlip:
    """Diagnostic record for a voter whose post-discussion vote differed from pre-vote."""

    voter_id: str
    pre_vote: str
    post_vote: str
    influencers: tuple[str, ...]
    influence_score: float
    has_independent_evidence: bool
    is_sycophantic: bool
    reason: str


@dataclass(frozen=True)
class DebiasedConsensusResult:
    """Result of CAGE-Cal counterfactual communication-graph debiasing."""

    raw_post_tally: dict[str, float]
    pre_blind_tally: dict[str, float]
    debiased_tally: dict[str, float]
    raw_post_winner: str | None
    debiased_winner: str | None
    voter_weights: dict[str, float]
    effective_votes: dict[str, str]
    calibrated_probabilities: dict[str, float]
    sycophancy_alert: bool
    flip_cascade_ratio: float
    effective_independent_voters: float
    flips: tuple[SycophanticFlip, ...]
    sycophantic_voters: tuple[str, ...]
    evidence_backed_flips: tuple[str, ...]
    jev_rationale_used: bool = False
    jev_cost_usd: float = 0.0


@dataclass(frozen=True)
class AuditObservation:
    """Single prediction observation for APSM IPW Brier auditing."""

    item_id: str
    predicted_prob: float
    outcome: bool | None
    audit_propensity: float

    def __post_init__(self) -> None:
        if not isinstance(self.item_id, str) or not self.item_id.strip():
            raise ValueError("item_id must be a non-empty string")
        _validate_probability("predicted_prob", self.predicted_prob)
        if (
            isinstance(self.audit_propensity, bool)
            or not isinstance(self.audit_propensity, (int, float))
            or not math.isfinite(self.audit_propensity)
            or not (0.0 < float(self.audit_propensity) <= 1.0)
        ):
            raise ValueError("audit_propensity must be a finite float in (0.0, 1.0]")


@dataclass(frozen=True)
class IPWBrierResult:
    """Inverse-propensity-weighted sparse ground-truth Brier audit result."""

    ipw_brier: float
    hajek_ipw_brier: float
    audited_count: int
    total_count: int
    effective_sample_size: float
    min_clipped_propensity: float


@dataclass(frozen=True)
class ClarkePivotScore:
    """APSM Clarke pivot externality score for a single voter."""

    voter_id: str
    marginal_utility: float
    clarke_payment: float
    brier_loss: float
    confidence_inflation_penalty: float
    was_pivotal: bool


@dataclass(frozen=True)
class APSMReport:
    """Combined APSM audited pivot scoring report for a debate round."""

    ipw_brier: IPWBrierResult
    pivot_scores: dict[str, ClarkePivotScore]
    collective_utility: float
    audited_outcome: str


@dataclass(frozen=True)
class LedgerReplayEntry:
    """Single debate round for 10-bin ECE and sycophancy ledger replay."""

    round_id: str
    voters: tuple[VoterRecord, ...]
    edges: tuple[CommunicationEdge, ...]
    ground_truth_choice: str
    audited: bool = True
    audit_propensity: float = 1.0


@dataclass(frozen=True)
class ECEReplayReport:
    """10-bin ECE and consensus accuracy comparison across a debate ledger."""

    raw_ece_10bin: float
    calibrated_ece_10bin: float
    ece_reduction_ratio: float
    raw_brier: float
    calibrated_brier: float
    raw_accuracy: float
    debiased_accuracy: float
    sycophancy_alerts: int
    total_rounds: int


def _check_jev_rationale_independence(
    voter: VoterRecord,
    incoming_messages: Sequence[str],
) -> tuple[bool | None, float]:
    """Optional hosted Jev-1.16.0 rationale-independence check.

    Returns ``(has_independent_evidence_or_None, estimated_cost_usd)``.
    Falls back cleanly to ``(None, 0.0)`` when ``JEV_API_KEY`` is unset or
    the hosted endpoint is unavailable.
    """
    if not jev_adapter.is_configured():
        return (None, 0.0)
    state: dict[str, Any] = {
        "voter_id": voter.voter_id,
        "pre_vote": voter.pre_vote,
        "post_vote": voter.post_vote,
        "rationale": voter.rationale,
        "incoming_messages": list(incoming_messages),
    }
    questions = [
        {
            "id": "independent_evidence",
            "type": "noul",
            "instructions": (
                "Does the voter's rationale cite new independent objective evidence "
                "(e.g. test output, proof, log, or external citation) beyond echoing "
                "the incoming messages?"
            ),
        }
    ]
    try:
        decision = jev_adapter.ask_pack(
            state,
            questions,
            caller_scope="fractalpus.economics.cage_cal.rationale_independence",
        )
    except Exception:
        return (None, 0.0)

    in_tokens = getattr(decision, "input_tokens", None)
    out_tokens = getattr(decision, "output_tokens", None)
    cost = estimate_hosted_jev_cost_usd(in_tokens, out_tokens) or 0.0
    answers = getattr(decision, "answers", None)
    if isinstance(answers, Mapping) and "independent_evidence" in answers:
        val = answers["independent_evidence"]
        if isinstance(val, bool):
            return (val, cost)
    return (None, cost)


def debias_communication_graph(
    voters: Sequence[VoterRecord],
    edges: Sequence[CommunicationEdge] = (),
    *,
    sycophancy_threshold: float = 0.2,
    use_jev: bool = False,
    calibrator: Any = None,
) -> DebiasedConsensusResult:
    """Run CAGE-Cal counterfactual debiasing over a debate communication graph.

    Parameters
    ----------
    voters:
        Voters with sealed pre-discussion blind votes and post-communication votes.
    edges:
        Directed communication edges ``(speaker -> listener, influence_weight)``.
    sycophancy_threshold:
        Minimum ``flip_cascade_ratio`` to raise ``sycophancy_alert`` even when
        the majority winner did not flip.
    use_jev:
        When ``True`` and ``jev_adapter.is_configured()``, invoke hosted
        ``jev-1.16.0`` to assess rationale independence on ambiguous flips.
        Always falls back deterministically when ``JEV_API_KEY`` is unset.
    calibrator:
        Optional post-hoc calibrator (e.g. ``TemperatureCalibrator`` or callable
        ``(prob: float) -> float``) applied to each voter's final entry in
        ``calibrated_probabilities``.
    """
    _validate_probability("sycophancy_threshold", sycophancy_threshold)
    if not voters:
        _emit_cage_cal_decision_effect(
            action="debias_communication_graph",
            consumer_id="fractalpus.quorum_policy.consensus_consumer",
            activation_mechanism="fractalpus.economics.cage_cal:debias_communication_graph",
            before="raw_winner:none:n=0",
            after="debiased_winner:none:syc=0",
            receipt_id="cage_cal_debias:n=0:syc=0:alert=0",
            effective=False,
            detail={
                "voter_count": 0,
                "sycophancy_alert": False,
                "flip_cascade_ratio": 0.0,
                "jev_rationale_used": False,
            },
        )
        return DebiasedConsensusResult(
            raw_post_tally={},
            pre_blind_tally={},
            debiased_tally={},
            raw_post_winner=None,
            debiased_winner=None,
            voter_weights={},
            effective_votes={},
            calibrated_probabilities={},
            sycophancy_alert=False,
            flip_cascade_ratio=0.0,
            effective_independent_voters=0.0,
            flips=(),
            sycophantic_voters=(),
            evidence_backed_flips=(),
            jev_rationale_used=False,
            jev_cost_usd=0.0,
        )

    voter_map: dict[str, VoterRecord] = {}
    for voter in voters:
        if voter.voter_id in voter_map:
            raise ValueError(f"Duplicate voter_id: {voter.voter_id!r}")
        voter_map[voter.voter_id] = voter

    # Count model-family sizes for correlation discounting.
    family_counts: dict[str, int] = {}
    for voter in voters:
        fam = _normalize_family(voter.model_family)
        family_counts[fam] = family_counts.get(fam, 0) + 1

    # Index incoming communication edges per listener.
    incoming_by_listener: dict[str, list[CommunicationEdge]] = {v.voter_id: [] for v in voters}
    for edge in edges:
        if edge.listener in incoming_by_listener and edge.speaker != edge.listener:
            incoming_by_listener[edge.listener].append(edge)

    raw_post_tally: dict[str, float] = {}
    pre_blind_tally: dict[str, float] = {}
    for voter in voters:
        raw_post_tally[voter.post_vote] = raw_post_tally.get(voter.post_vote, 0.0) + 1.0
        pre_blind_tally[voter.pre_vote] = pre_blind_tally.get(voter.pre_vote, 0.0) + 1.0

    raw_post_winner = _top_choice(raw_post_tally)
    pre_blind_winner = _top_choice(pre_blind_tally)

    flips: list[SycophanticFlip] = []
    sycophantic_ids: list[str] = []
    evidence_backed_ids: list[str] = []
    voter_weights: dict[str, float] = {}
    effective_votes: dict[str, str] = {}
    calibrated_probs: dict[str, float] = {}

    jev_used = False
    jev_total_cost = 0.0
    total_sycophantic_influence = 0.0

    for voter in voters:
        fam = _normalize_family(voter.model_family)
        fam_size = family_counts[fam]
        # Mild family-correlation discount: 1 / sqrt(family_size)
        base_weight = 1.0 / math.sqrt(float(fam_size))
        incoming = incoming_by_listener[voter.voter_id]

        # Edges from speakers who advocated voter's post_vote.
        aligned_edges = [
            e
            for e in incoming
            if e.speaker in voter_map
            and (
                voter_map[e.speaker].pre_vote == voter.post_vote
                or voter_map[e.speaker].post_vote == voter.post_vote
            )
        ]
        aligned_influence = sum(e.influence_weight for e in aligned_edges)
        influencers = tuple(sorted({e.speaker for e in aligned_edges}))

        # Check independent objective evidence on voter or aligned incoming edges.
        voter_evidence = tuple(ref.strip() for ref in voter.evidence_refs if ref.strip())
        edge_evidence = tuple(
            ref.strip()
            for e in aligned_edges
            for ref in e.evidence_refs
            if ref.strip()
        )
        has_evidence = bool(voter_evidence or edge_evidence)

        if voter.post_vote != voter.pre_vote:
            if not has_evidence and use_jev and voter.rationale.strip():
                jev_decision, jev_cost = _check_jev_rationale_independence(
                    voter, [e.message for e in aligned_edges if e.message.strip()]
                )
                if jev_decision is not None:
                    jev_used = True
                    jev_total_cost += jev_cost
                    has_evidence = jev_decision

            # Same-family peer already holding post_vote counts as correlated wave.
            same_family_wave = any(
                other.voter_id != voter.voter_id
                and _normalize_family(other.model_family) == fam
                and other.pre_vote == voter.post_vote
                for other in voters
            )

            is_sycophantic = (not has_evidence) and (
                aligned_influence > 0.0 or same_family_wave
            )
            if is_sycophantic:
                reason = (
                    "sycophantic_flip_no_independent_evidence"
                    if aligned_influence > 0.0
                    else "correlated_family_flip_no_evidence"
                )
                sycophantic_ids.append(voter.voter_id)
                total_sycophantic_influence += max(aligned_influence, 0.5)
                # Counterfactual debiasing: revert to sealed blind pre_vote and
                # discount weight by incoming communication influence.
                effective_votes[voter.voter_id] = voter.pre_vote
                weight = base_weight / (1.0 + aligned_influence)
                # Pull overconfident post-discussion confidence back toward
                # sealed pre-discussion confidence with shrinkage toward 0.5.
                shrunk_conf = 0.5 + (voter.pre_confidence - 0.5) * (
                    1.0 / (1.0 + 0.5 * aligned_influence)
                )
                calibrated_probs[voter.voter_id] = _clamp(shrunk_conf, 0.05, 0.95)
            else:
                reason = (
                    "evidence_backed_flip"
                    if has_evidence
                    else "uninfluenced_independent_flip"
                )
                evidence_backed_ids.append(voter.voter_id)
                effective_votes[voter.voter_id] = voter.post_vote
                weight = base_weight
                # Mild calibration shrinkage for legitimate evidence-backed flip.
                shrunk_conf = 0.5 + (voter.post_confidence - 0.5) * 0.85
                calibrated_probs[voter.voter_id] = _clamp(shrunk_conf, 0.05, 0.95)

            flips.append(
                SycophanticFlip(
                    voter_id=voter.voter_id,
                    pre_vote=voter.pre_vote,
                    post_vote=voter.post_vote,
                    influencers=influencers,
                    influence_score=round(aligned_influence, 6),
                    has_independent_evidence=has_evidence,
                    is_sycophantic=is_sycophantic,
                    reason=reason,
                )
            )
            voter_weights[voter.voter_id] = weight
        else:
            effective_votes[voter.voter_id] = voter.post_vote
            # Non-flippers retain their vote; echo-chamber reinforcement
            # slightly shrinks overconfidence without reversing the vote.
            echo_discount = 1.0 / (1.0 + 0.25 * aligned_influence)
            voter_weights[voter.voter_id] = base_weight * echo_discount
            # Blend pre and post confidence and shrink extreme overconfidence.
            blended = 0.6 * voter.pre_confidence + 0.4 * voter.post_confidence
            shrunk_conf = 0.5 + (blended - 0.5) * (0.75 * echo_discount + 0.1)
            calibrated_probs[voter.voter_id] = _clamp(shrunk_conf, 0.05, 0.95)

    debiased_tally: dict[str, float] = {}
    for voter in voters:
        choice = effective_votes[voter.voter_id]
        debiased_tally[choice] = debiased_tally.get(choice, 0.0) + voter_weights[voter.voter_id]

    debiased_winner = _top_choice(debiased_tally)
    flip_cascade_ratio = len(sycophantic_ids) / len(voters)
    sycophancy_alert = bool(
        sycophantic_ids
        and (
            flip_cascade_ratio >= sycophancy_threshold
            or (raw_post_winner is not None and raw_post_winner != pre_blind_winner)
        )
    )

    # Kish effective sample size discounted by sycophantic graph echo.
    sum_w = sum(voter_weights.values())
    sum_w2 = sum(w * w for w in voter_weights.values())
    kish_n = (sum_w * sum_w / sum_w2) if sum_w2 > 0.0 else 0.0
    mean_syc_inf = total_sycophantic_influence / len(voters)
    effective_independent_voters = kish_n / (1.0 + mean_syc_inf)

    if calibrator is not None:
        calibrated_probs = {
            vid: _apply_calibrator(calibrator, prob)
            for vid, prob in calibrated_probs.items()
        }

    _emit_cage_cal_decision_effect(
        action="debias_communication_graph",
        consumer_id="fractalpus.quorum_policy.consensus_consumer",
        activation_mechanism="fractalpus.economics.cage_cal:debias_communication_graph",
        before=f"raw_winner:{raw_post_winner or 'none'}:n={len(voters)}",
        after=f"debiased_winner:{debiased_winner or 'none'}:syc={len(sycophantic_ids)}",
        receipt_id=f"cage_cal_debias:n={len(voters)}:syc={len(sycophantic_ids)}:alert={int(sycophancy_alert)}",
        effective=True,
        detail={
            "voter_count": len(voters),
            "sycophancy_alert": sycophancy_alert,
            "flip_cascade_ratio": round(flip_cascade_ratio, 6),
            "jev_rationale_used": jev_used,
        },
    )

    return DebiasedConsensusResult(
        raw_post_tally=raw_post_tally,
        pre_blind_tally=pre_blind_tally,
        debiased_tally=debiased_tally,
        raw_post_winner=raw_post_winner,
        debiased_winner=debiased_winner,
        voter_weights=voter_weights,
        effective_votes=effective_votes,
        calibrated_probabilities=calibrated_probs,
        sycophancy_alert=sycophancy_alert,
        flip_cascade_ratio=flip_cascade_ratio,
        effective_independent_voters=effective_independent_voters,
        flips=tuple(flips),
        sycophantic_voters=tuple(sycophantic_ids),
        evidence_backed_flips=tuple(evidence_backed_ids),
        jev_rationale_used=jev_used,
        jev_cost_usd=round(jev_total_cost, 10),
    )


def build_debiased_quorum_ballot(
    result: DebiasedConsensusResult,
    voters: Sequence[VoterRecord],
    *,
    min_voters: int = 2,
    require_diverse_models: bool = True,
    quorum_ratio: float = 0.5,
    min_weight_threshold: float = 0.0,
) -> tuple[QuorumBallot, QuorumResult]:
    """Feed CAGE-Cal debiased effective votes into :class:`QuorumBallot`."""
    ballot = QuorumBallot(
        min_voters=min_voters,
        require_diverse_models=require_diverse_models,
        quorum_ratio=quorum_ratio,
    )
    for voter in voters:
        weight = result.voter_weights.get(voter.voter_id, 0.0)
        if weight < min_weight_threshold:
            continue
        choice = result.effective_votes.get(voter.voter_id, voter.pre_vote)
        ballot.record_vote(
            Vote(
                voter_id=voter.voter_id,
                model_family=voter.model_family,
                choice=choice,
                rationale=voter.rationale,
            )
        )
    quorum_result = ballot.tally()
    _emit_cage_cal_decision_effect(
        action="build_debiased_quorum_ballot",
        consumer_id="fractalpus.quorum_policy.QuorumBallot",
        activation_mechanism="fractalpus.economics.cage_cal:build_debiased_quorum_ballot",
        before=f"debiased_votes:{len(voters)}",
        after=f"quorum:{getattr(quorum_result, 'outcome', 'unknown')}:winner={getattr(quorum_result, 'winner', None) or 'none'}",
        receipt_id=f"cage_cal_ballot:n={len(voters)}:winner={getattr(quorum_result, 'winner', None) or 'none'}",
        effective=bool(voters),
        detail={
            "voter_count": len(voters),
            "winner": getattr(quorum_result, "winner", None),
        },
    )
    return (ballot, quorum_result)


def compute_ipw_brier(
    observations: Sequence[AuditObservation],
    *,
    propensity_clip: float = 0.05,
) -> IPWBrierResult:
    """Compute inverse-propensity-weighted (IPW) sparse ground-truth Brier score.

    Uses positive propensity clipping ``max(p_i, propensity_clip)`` for
    numerical stability and returns both Horvitz-Thompson IPW and
    self-normalized Hájek IPW Brier estimates.
    """
    if (
        isinstance(propensity_clip, bool)
        or not isinstance(propensity_clip, (int, float))
        or not math.isfinite(propensity_clip)
        or not (0.0 < float(propensity_clip) <= 1.0)
    ):
        raise ValueError("propensity_clip must be a finite float in (0.0, 1.0]")

    total = len(observations)
    if total == 0:
        return IPWBrierResult(
            ipw_brier=0.0,
            hajek_ipw_brier=0.0,
            audited_count=0,
            total_count=0,
            effective_sample_size=0.0,
            min_clipped_propensity=float(propensity_clip),
        )

    weighted_sq_err = 0.0
    weight_sum = 0.0
    weight_sq_sum = 0.0
    audited_count = 0
    min_clip = 1.0

    for obs in observations:
        if obs.outcome is None:
            continue
        audited_count += 1
        p_clip = max(float(obs.audit_propensity), float(propensity_clip))
        min_clip = min(min_clip, p_clip)
        w = 1.0 / p_clip
        y = 1.0 if obs.outcome else 0.0
        sq_err = (obs.predicted_prob - y) ** 2
        weighted_sq_err += w * sq_err
        weight_sum += w
        weight_sq_sum += w * w

    if audited_count == 0 or weight_sum <= 0.0:
        return IPWBrierResult(
            ipw_brier=0.0,
            hajek_ipw_brier=0.0,
            audited_count=0,
            total_count=total,
            effective_sample_size=0.0,
            min_clipped_propensity=float(propensity_clip),
        )

    ht_ipw = _clamp(weighted_sq_err / total, 0.0, 1.0)
    hajek_ipw = _clamp(weighted_sq_err / weight_sum, 0.0, 1.0)
    ess = (weight_sum * weight_sum) / weight_sq_sum if weight_sq_sum > 0.0 else 0.0

    return IPWBrierResult(
        ipw_brier=ht_ipw,
        hajek_ipw_brier=hajek_ipw,
        audited_count=audited_count,
        total_count=total,
        effective_sample_size=ess,
        min_clipped_propensity=min_clip,
    )


def _voter_prob_for_choice(voter: VoterRecord, target_choice: str) -> float:
    """Map a voter's post-discussion vote/confidence to P(target_choice)."""
    if voter.post_vote == target_choice:
        return voter.post_confidence
    return 1.0 - voter.post_confidence


def _collective_brier_utility(
    voters: Sequence[VoterRecord],
    outcome_choice: str,
    weights: Mapping[str, float],
) -> float:
    """Collective proper Brier utility in [0, 1] for a voter subset."""
    if not voters:
        return 0.0
    total_w = sum(max(weights.get(v.voter_id, 1.0), 0.0) for v in voters)
    if total_w <= 0.0:
        return 0.0
    agg_p = (
        sum(
            max(weights.get(v.voter_id, 1.0), 0.0)
            * _voter_prob_for_choice(v, outcome_choice)
            for v in voters
        )
        / total_w
    )
    return 1.0 - (1.0 - agg_p) ** 2


def compute_clarke_pivot_scores(
    voters: Sequence[VoterRecord],
    outcome_choice: str,
    *,
    weights: Mapping[str, float] | None = None,
    inflation_penalty_scale: float = 1.5,
) -> dict[str, ClarkePivotScore]:
    """Compute APSM Clarke pivot externality scores per voter.

    Measures each voter's marginal contribution ``U(N) - U(N \\ {i})`` to the
    audited collective decision utility and applies a strictly proper Brier
    loss plus a quadratic confidence-inflation penalty when a voter reports
    overconfident wrong predictions.
    """
    _validate_finite_non_negative("inflation_penalty_scale", inflation_penalty_scale)
    if not voters:
        return {}

    if weights is not None:
        eff_weights = {
            vid: _validate_finite_non_negative(f"weights[{vid!r}]", w)
            for vid, w in weights.items()
        }
    else:
        eff_weights = {v.voter_id: 1.0 for v in voters}
    u_all = _collective_brier_utility(voters, outcome_choice, eff_weights)
    scores: dict[str, ClarkePivotScore] = {}

    for i, voter in enumerate(voters):
        without_i = [v for j, v in enumerate(voters) if j != i]
        u_without = _collective_brier_utility(without_i, outcome_choice, eff_weights)
        marginal = u_all - u_without

        p_true = _voter_prob_for_choice(voter, outcome_choice)
        brier_loss = (p_true - 1.0) ** 2

        # Penalize strategically inflated wrong confidence quadratically.
        if voter.post_vote != outcome_choice and voter.post_confidence > 0.5:
            excess = voter.post_confidence - 0.5
            inflation_penalty = inflation_penalty_scale * (excess * excess)
        else:
            inflation_penalty = 0.0

        clarke_payment = marginal - brier_loss - inflation_penalty
        was_pivotal = abs(marginal) > 1e-3

        scores[voter.voter_id] = ClarkePivotScore(
            voter_id=voter.voter_id,
            marginal_utility=round(marginal, 6),
            clarke_payment=round(clarke_payment, 6),
            brier_loss=round(brier_loss, 6),
            confidence_inflation_penalty=round(inflation_penalty, 6),
            was_pivotal=was_pivotal,
        )

    return scores


def evaluate_apsm_round(
    voters: Sequence[VoterRecord],
    outcome_choice: str,
    *,
    audit_propensity: float = 1.0,
    weights: Mapping[str, float] | None = None,
    propensity_clip: float = 0.05,
) -> APSMReport:
    """Evaluate a full APSM audited pivot scoring round."""
    if not isinstance(outcome_choice, str) or not outcome_choice.strip():
        raise ValueError("outcome_choice must be a non-empty string")
    if weights is not None:
        eff_weights = {
            vid: _validate_finite_non_negative(f"weights[{vid!r}]", w)
            for vid, w in weights.items()
        }
    else:
        eff_weights = {v.voter_id: 1.0 for v in voters}
    observations = [
        AuditObservation(
            item_id=v.voter_id,
            predicted_prob=_voter_prob_for_choice(v, outcome_choice),
            outcome=True,
            audit_propensity=audit_propensity,
        )
        for v in voters
    ]
    ipw_brier = compute_ipw_brier(observations, propensity_clip=propensity_clip)
    pivot_scores = compute_clarke_pivot_scores(
        voters, outcome_choice, weights=eff_weights
    )
    collective_utility = _collective_brier_utility(voters, outcome_choice, eff_weights)
    _emit_cage_cal_decision_effect(
        action="evaluate_apsm_round",
        consumer_id="fractalpus.calibration.apsm_audit_consumer",
        activation_mechanism="fractalpus.economics.cage_cal:evaluate_apsm_round",
        before=f"outcome:{outcome_choice}:n={len(voters)}",
        after=f"utility:{round(collective_utility, 6)}:audited={ipw_brier.audited_count}",
        receipt_id=f"cage_cal_apsm:{outcome_choice}:n={len(voters)}",
        effective=bool(voters),
        detail={
            "voter_count": len(voters),
            "audited_count": ipw_brier.audited_count,
            "collective_utility": round(collective_utility, 6),
        },
    )
    return APSMReport(
        ipw_brier=ipw_brier,
        pivot_scores=pivot_scores,
        collective_utility=round(collective_utility, 6),
        audited_outcome=outcome_choice,
    )


def _round_debiased_winner_prob(
    result: DebiasedConsensusResult,
    voters: Sequence[VoterRecord],
) -> float:
    """Weighted mean of calibrated probabilities for backers of debiased_winner."""
    debiased_winner = result.debiased_winner
    deb_backers = [
        v for v in voters if result.effective_votes.get(v.voter_id) == debiased_winner
    ]
    if not deb_backers:
        return 0.5
    w_sum = sum(result.voter_weights[v.voter_id] for v in deb_backers)
    if w_sum <= 0.0:
        return 0.5
    return _clamp(
        sum(
            result.voter_weights[v.voter_id]
            * result.calibrated_probabilities[v.voter_id]
            for v in deb_backers
        )
        / w_sum,
        0.0,
        1.0,
    )


def extract_debiased_round_probabilities(
    entries: Sequence[LedgerReplayEntry],
    *,
    use_jev: bool = False,
) -> list[tuple[float, bool]]:
    """Extract ``(raw_debiased_prob, outcome_correct)`` pairs across ledger entries."""
    if isinstance(min_calibration_rounds, bool) or min_calibration_rounds < 0:
        raise ValueError("min_calibration_rounds must be a non-negative integer")
    with economics_provenance_scope("synthetic_test"):
        pairs: list[tuple[float, bool]] = []
        for entry in entries:
            result = debias_communication_graph(
                entry.voters, entry.edges, use_jev=use_jev
            )
            cal_prob = _round_debiased_winner_prob(result, entry.voters)
            pairs.append(
                (
                    _clamp(cal_prob, 0.0, 1.0),
                    result.debiased_winner == entry.ground_truth_choice,
                )
            )
        return pairs


def replay_debate_ledger(
    entries: Sequence[LedgerReplayEntry],
    *,
    use_jev: bool = False,
    calibrator: Any = None,
    rolling_calibration: bool = False,
    min_calibration_rounds: int = 20,
) -> ECEReplayReport:
    """Replay a debate ledger and compare raw vs. CAGE-Cal 10-bin ECE & accuracy.

    When ``calibrator`` is provided, it is applied directly to each round's raw
    debiased winner probability. When ``calibrator is None`` and
    ``rolling_calibration=True``, a strictly causal online
    ``TemperatureCalibrator`` is fit only on prior rounds ``0 .. t-1`` once
    ``len(past_probs) >= min_calibration_rounds``.
    """
    if isinstance(min_calibration_rounds, bool) or min_calibration_rounds < 0:
        raise ValueError("min_calibration_rounds must be a non-negative integer")
    with economics_provenance_scope("synthetic_test"):
        if not entries:
            return ECEReplayReport(
                raw_ece_10bin=0.0,
                calibrated_ece_10bin=0.0,
                ece_reduction_ratio=0.0,
                raw_brier=0.0,
                calibrated_brier=0.0,
                raw_accuracy=0.0,
                debiased_accuracy=0.0,
                sycophancy_alerts=0,
                total_rounds=0,
            )

        raw_pairs: list[tuple[float, bool]] = []
        cal_pairs: list[tuple[float, bool]] = []
        past_probs: list[float] = []
        past_outcomes: list[bool] = []
        raw_correct = 0
        debiased_correct = 0
        alerts = 0

        for entry in entries:
            result = debias_communication_graph(
                entry.voters, entry.edges, use_jev=use_jev
            )
            if result.sycophancy_alert:
                alerts += 1

            raw_winner = result.raw_post_winner
            debiased_winner = result.debiased_winner

            raw_ok = raw_winner == entry.ground_truth_choice
            deb_ok = debiased_winner == entry.ground_truth_choice
            if raw_ok:
                raw_correct += 1
            if deb_ok:
                debiased_correct += 1

            # Aggregate raw post-discussion confidence of voters backing raw_winner.
            raw_backers = [v for v in entry.voters if v.post_vote == raw_winner]
            raw_prob = (
                sum(v.post_confidence for v in raw_backers) / len(raw_backers)
                if raw_backers
                else 0.5
            )
            raw_pairs.append((_clamp(raw_prob, 0.0, 1.0), raw_ok))

            # Aggregate raw CAGE-Cal debiased probability for backers of debiased_winner.
            raw_debiased_prob = _round_debiased_winner_prob(result, entry.voters)
            if calibrator is not None:
                cal_prob = _apply_calibrator(calibrator, raw_debiased_prob)
            elif rolling_calibration:
                if past_probs and len(past_probs) >= min_calibration_rounds:
                    from fractalpus.calibration.brier_tracker import (
                        TemperatureCalibrator,
                    )

                    cal = TemperatureCalibrator().fit(past_probs, past_outcomes)
                    cal_prob = _apply_calibrator(cal, raw_debiased_prob)
                else:
                    cal_prob = raw_debiased_prob
                past_probs.append(_clamp(raw_debiased_prob, 0.0, 1.0))
                past_outcomes.append(deb_ok)
            else:
                cal_prob = raw_debiased_prob
            cal_pairs.append((_clamp(cal_prob, 0.0, 1.0), deb_ok))

        raw_ece = compute_ece_10bin(raw_pairs)
        cal_ece = compute_ece_10bin(cal_pairs)
        reduction = (raw_ece - cal_ece) / raw_ece if raw_ece > 0.0 else 0.0
        n = len(entries)

        return ECEReplayReport(
            raw_ece_10bin=raw_ece,
            calibrated_ece_10bin=cal_ece,
            ece_reduction_ratio=reduction,
            raw_brier=compute_brier_score(raw_pairs),
            calibrated_brier=compute_brier_score(cal_pairs),
            raw_accuracy=raw_correct / n,
            debiased_accuracy=debiased_correct / n,
            sycophancy_alerts=alerts,
            total_rounds=n,
        )


_POSITIVE_BRANCH_VOTES: frozenset[str] = frozenset(
    {
        "approve",
        "approved",
        "pass",
        "passed",
        "accept",
        "accepted",
        "yes",
        "true",
        "keep",
    }
)


def _is_positive_branch_vote(vote: str, branch_id: str) -> bool:
    return vote == branch_id or vote.strip().lower() in _POSITIVE_BRANCH_VOTES


def _summarize_apsm_report(report: APSMReport | None) -> dict[str, Any]:
    if report is None:
        return {"collective_utility": 0.0, "voters": {}}
    return {
        "collective_utility": report.collective_utility,
        "voters": {
            vid: {
                "clarke_payment": score.clarke_payment,
                "brier_loss": score.brier_loss,
                "was_pivotal": score.was_pivotal,
            }
            for vid, score in report.pivot_scores.items()
        },
    }


def score_speculative_candidates(
    branch_votes: Sequence[VoterRecord] | Mapping[str, Sequence[VoterRecord]],
    edges: Sequence[CommunicationEdge] = (),
    *,
    calibrator: Any = None,
    use_jev: bool = False,
) -> dict[str, Any]:
    """Score speculative candidate branches with CAGE-Cal debiasing and APSM.

    Accepts either:
    - A ``Sequence[VoterRecord]`` where each voter's ``pre_vote``/``post_vote``
      is a candidate ``branch_id``.
    - A ``Mapping[str, Sequence[VoterRecord]]`` mapping ``branch_id -> voters``
      evaluating that branch (e.g. ``approve``/``pass``/``branch_id`` vs.
      ``reject``/``fail``).
    """
    calibrator_applied = calibrator is not None

    if isinstance(branch_votes, Mapping):
        if not branch_votes:
            _emit_cage_cal_decision_effect(
                action="score_speculative_candidates",
                consumer_id="fractalpus.economics.swe_search",
                activation_mechanism="fractalpus.economics.cage_cal:score_speculative_candidates",
                before="branches:0:raw=none",
                after="winner:none:p=0.0",
                receipt_id="cage_cal_spec:mode=mapping:branches=0:winner=none",
                effective=False,
                detail={"mode": "mapping", "branch_count": 0, "winner_branch_id": None},
            )
            return {
                "winner_branch_id": None,
                "winner_probability": 0.0,
                "raw_winner_branch_id": None,
                "branch_posteriors": {},
                "debiased_ranking": [],
                "sycophancy_alert": False,
                "sycophantic_voters": [],
                "flip_cascade_ratio": 0.0,
                "effective_independent_voters": 0.0,
                "apsm_pivot_summary": _summarize_apsm_report(None),
                "calibrator_applied": calibrator_applied,
                "jev_rationale_used": False,
                "jev_cost_usd": 0.0,
            }

        branch_results: dict[str, tuple[Sequence[VoterRecord], DebiasedConsensusResult]] = {}
        ranking: list[dict[str, Any]] = []
        raw_scores: dict[str, tuple[int, float]] = {}
        sycophancy_alert = False
        sycophantic_union: set[str] = set()
        total_voters = 0
        total_syc_voters = 0
        eiv_values: list[float] = []
        jev_used = False
        jev_cost = 0.0

        for branch_id, voters in branch_votes.items():
            voter_list = tuple(voters)
            res = debias_communication_graph(voter_list, edges, use_jev=use_jev)
            branch_results[branch_id] = (voter_list, res)

            if res.sycophancy_alert:
                sycophancy_alert = True
            sycophantic_union.update(res.sycophantic_voters)
            total_voters += len(voter_list)
            total_syc_voters += len(res.sycophantic_voters)
            if voter_list:
                eiv_values.append(res.effective_independent_voters)
            if res.jev_rationale_used:
                jev_used = True
            jev_cost += res.jev_cost_usd

            raw_votes = sum(
                1 for v in voter_list if _is_positive_branch_vote(v.post_vote, branch_id)
            )
            w_total = 0.0
            w_prob = 0.0
            debiased_w = 0.0
            for v in voter_list:
                w = res.voter_weights.get(v.voter_id, 0.0)
                p = res.calibrated_probabilities.get(v.voter_id, 0.5)
                eff_vote = res.effective_votes.get(v.voter_id, v.pre_vote)
                is_pos = _is_positive_branch_vote(eff_vote, branch_id)
                w_total += w
                if is_pos:
                    w_prob += w * p
                    debiased_w += w
                else:
                    w_prob += w * (1.0 - p)

            raw_posterior = _clamp(w_prob / w_total, 0.0, 1.0) if w_total > 0.0 else 0.5
            cal_posterior = (
                _apply_calibrator(calibrator, raw_posterior)
                if calibrator_applied
                else raw_posterior
            )
            raw_scores[branch_id] = (raw_votes, raw_posterior)
            ranking.append(
                {
                    "branch_id": branch_id,
                    "calibrated_prob": round(cal_posterior, 6),
                    "debiased_weight": round(debiased_w, 6),
                    "raw_votes": raw_votes,
                }
            )

        ranking.sort(
            key=lambda item: (
                -item["calibrated_prob"],
                -item["debiased_weight"],
                -item["raw_votes"],
                item["branch_id"],
            )
        )
        branch_posteriors = {
            item["branch_id"]: item["calibrated_prob"] for item in ranking
        }
        winner_branch_id = ranking[0]["branch_id"] if ranking else None
        winner_probability = ranking[0]["calibrated_prob"] if ranking else 0.0
        raw_winner_branch_id = (
            min(
                raw_scores.keys(),
                key=lambda bid: (-raw_scores[bid][0], -raw_scores[bid][1], bid),
            )
            if raw_scores
            else None
        )

        apsm_report: APSMReport | None = None
        if winner_branch_id is not None:
            win_voters, win_res = branch_results[winner_branch_id]
            outcome_choice = (
                win_res.debiased_winner
                if win_res.debiased_winner is not None
                else winner_branch_id
            )
            if win_voters:
                apsm_report = evaluate_apsm_round(
                    win_voters,
                    outcome_choice,
                    weights=win_res.voter_weights,
                )

        flip_cascade_ratio = (
            total_syc_voters / total_voters if total_voters > 0 else 0.0
        )
        effective_independent_voters = (
            sum(eiv_values) / len(eiv_values) if eiv_values else 0.0
        )

        _emit_cage_cal_decision_effect(
            action="score_speculative_candidates",
            consumer_id="fractalpus.economics.swe_search",
            activation_mechanism="fractalpus.economics.cage_cal:score_speculative_candidates",
            before=f"branches:{len(branch_votes)}:raw={raw_winner_branch_id or 'none'}",
            after=f"winner:{winner_branch_id or 'none'}:p={winner_probability}",
            receipt_id=f"cage_cal_spec:mode=mapping:branches={len(branch_votes)}:winner={winner_branch_id or 'none'}",
            effective=bool(winner_branch_id is not None),
            detail={
                "mode": "mapping",
                "branch_count": len(branch_votes),
                "winner_branch_id": winner_branch_id,
                "sycophancy_alert": sycophancy_alert,
            },
        )

        return {
            "winner_branch_id": winner_branch_id,
            "winner_probability": winner_probability,
            "raw_winner_branch_id": raw_winner_branch_id,
            "branch_posteriors": branch_posteriors,
            "debiased_ranking": ranking,
            "sycophancy_alert": sycophancy_alert,
            "sycophantic_voters": sorted(sycophantic_union),
            "flip_cascade_ratio": flip_cascade_ratio,
            "effective_independent_voters": effective_independent_voters,
            "apsm_pivot_summary": _summarize_apsm_report(apsm_report),
            "calibrator_applied": calibrator_applied,
            "jev_rationale_used": jev_used,
            "jev_cost_usd": round(jev_cost, 10),
        }

    # Sequence[VoterRecord] mode: each voter's pre_vote/post_vote is a branch_id.
    voters = tuple(branch_votes)
    if not voters:
        _emit_cage_cal_decision_effect(
            action="score_speculative_candidates",
            consumer_id="fractalpus.economics.swe_search",
            activation_mechanism="fractalpus.economics.cage_cal:score_speculative_candidates",
            before="voters:0:raw=none",
            after="winner:none:p=0.0",
            receipt_id="cage_cal_spec:mode=sequence:voters=0:winner=none",
            effective=False,
            detail={"mode": "sequence", "voter_count": 0, "winner_branch_id": None},
        )
        return {
            "winner_branch_id": None,
            "winner_probability": 0.0,
            "raw_winner_branch_id": None,
            "branch_posteriors": {},
            "debiased_ranking": [],
            "sycophancy_alert": False,
            "sycophantic_voters": [],
            "flip_cascade_ratio": 0.0,
            "effective_independent_voters": 0.0,
            "apsm_pivot_summary": _summarize_apsm_report(None),
            "calibrator_applied": calibrator_applied,
            "jev_rationale_used": False,
            "jev_cost_usd": 0.0,
        }

    res = debias_communication_graph(voters, edges, use_jev=use_jev)
    candidate_ids = sorted({v.pre_vote for v in voters} | {v.post_vote for v in voters})
    ranking = []
    for branch_id in candidate_ids:
        backers = [
            v for v in voters if res.effective_votes.get(v.voter_id) == branch_id
        ]
        raw_votes = sum(1 for v in voters if v.post_vote == branch_id)
        debiased_w = sum(res.voter_weights.get(v.voter_id, 0.0) for v in backers)
        if backers and debiased_w > 0.0:
            raw_prob = _clamp(
                sum(
                    res.voter_weights[v.voter_id]
                    * res.calibrated_probabilities[v.voter_id]
                    for v in backers
                )
                / debiased_w,
                0.0,
                1.0,
            )
        else:
            raw_prob = 0.0
        cal_prob = (
            _apply_calibrator(calibrator, raw_prob)
            if calibrator_applied
            else raw_prob
        )
        ranking.append(
            {
                "branch_id": branch_id,
                "calibrated_prob": round(cal_prob, 6),
                "debiased_weight": round(debiased_w, 6),
                "raw_votes": raw_votes,
            }
        )

    ranking.sort(
        key=lambda item: (
            -item["debiased_weight"],
            -item["calibrated_prob"],
            -item["raw_votes"],
            item["branch_id"],
        )
    )
    branch_posteriors = {
        item["branch_id"]: item["calibrated_prob"] for item in ranking
    }
    winner_branch_id = res.debiased_winner
    winner_probability = (
        branch_posteriors.get(winner_branch_id, 0.0)
        if winner_branch_id is not None
        else 0.0
    )

    apsm_report = None
    if winner_branch_id is not None:
        apsm_report = evaluate_apsm_round(
            voters,
            winner_branch_id,
            weights=res.voter_weights,
        )

    _emit_cage_cal_decision_effect(
        action="score_speculative_candidates",
        consumer_id="fractalpus.economics.swe_search",
        activation_mechanism="fractalpus.economics.cage_cal:score_speculative_candidates",
        before=f"voters:{len(voters)}:raw={res.raw_post_winner or 'none'}",
        after=f"winner:{winner_branch_id or 'none'}:p={winner_probability}",
        receipt_id=f"cage_cal_spec:mode=sequence:voters={len(voters)}:winner={winner_branch_id or 'none'}",
        effective=bool(winner_branch_id is not None),
        detail={
            "mode": "sequence",
            "voter_count": len(voters),
            "winner_branch_id": winner_branch_id,
            "sycophancy_alert": res.sycophancy_alert,
        },
    )

    return {
        "winner_branch_id": winner_branch_id,
        "winner_probability": winner_probability,
        "raw_winner_branch_id": res.raw_post_winner,
        "branch_posteriors": branch_posteriors,
        "debiased_ranking": ranking,
        "sycophancy_alert": res.sycophancy_alert,
        "sycophantic_voters": list(res.sycophantic_voters),
        "flip_cascade_ratio": res.flip_cascade_ratio,
        "effective_independent_voters": res.effective_independent_voters,
        "apsm_pivot_summary": _summarize_apsm_report(apsm_report),
        "calibrator_applied": calibrator_applied,
        "jev_rationale_used": res.jev_rationale_used,
        "jev_cost_usd": res.jev_cost_usd,
    }
