"""Experiment Scientist: pre-registered paired blind evaluation with anytime-valid e-processes."""

from __future__ import annotations

import argparse
import hashlib
import json
import random
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from fractalpus.anytime_scientist import (
    AnytimeConfig,
    AnytimeScientist,
    BettingEProcess,
    ScientistCycleReceipt,
    StoppedEBHController,
)
from fractalpus.eval_firewall import SymmetricEProcess
from fractalpus.evolve_calibration import evaluate_paired_eprocess
from fractalpus.evolve_engine import (
    MutationProposal,
    NegativeResultLedger,
    PromotionArtifact,
    ShadowTrialReceipt,
    promote_winner,
)
from fractalpus.frontier_arena_v2 import FrontierArenaV2
from fractalpus.holdout_gate import (
    HoldoutGateReceipt,
    emit_holdout_gate_receipt,
    verify_holdout_receipt,
)
from fractalpus.rsi.telemetry_miner import SanitizedTraceRecord, TelemetryMiner, TraceBundle

VALID_VERDICTS = frozenset({"PROMOTE", "REJECT", "INCONCLUSIVE"})


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _canonical_sha256(payload: Mapping[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _default_score(item: Any) -> float:
    """Compute a deterministic higher-is-better score for a trace record, mapping, or number."""
    if isinstance(item, (int, float)) and not isinstance(item, bool):
        return float(item)
    if isinstance(item, SanitizedTraceRecord):
        score = 0.0
        if item.pr_merged:
            score += 100.0
        if item.status.lower() in {"completed", "success", "passed", "ok"}:
            score += 20.0
        score += float(item.ci_passed) * 10.0
        score -= float(item.ci_failed) * 10.0
        score -= float(item.retry_count) * 2.0
        score -= float(item.compactions) * 1.0
        score -= float(item.stall_seconds) * 0.1
        return score
    if isinstance(item, Mapping):
        if "score" in item and isinstance(item["score"], (int, float)):
            return float(item["score"])
        score = 0.0
        if bool(item.get("pr_merged", False)):
            score += 100.0
        if str(item.get("status", "")).lower() in {"completed", "success", "passed", "ok"}:
            score += 20.0
        score += float(item.get("ci_passed", 0)) * 10.0
        score -= float(item.get("ci_failed", 0)) * 10.0
        score -= float(item.get("retry_count", 0)) * 2.0
        score -= float(item.get("compactions", 0)) * 1.0
        score -= float(item.get("stall_seconds", 0.0)) * 0.1
        return score
    raise TypeError(f"Unsupported benchmark item type for default scorer: {type(item).__name__}")


@dataclass(frozen=True)
class PreRegisteredHypothesis:
    """Immutable pre-registered hypothesis with SHA-256 commitment."""

    hypothesis_id: str
    title: str
    null_hypothesis: str
    alternative_hypothesis: str
    alpha: float = 0.05
    p1: float = 0.75
    seed: int = 42
    pre_registered_utc: str = field(default_factory=_utc_now_iso)
    hypothesis_hash: str = ""
    sanitized: bool = True

    def __post_init__(self) -> None:
        if self.sanitized is not True:
            raise ValueError("PreRegisteredHypothesis.sanitized must be True")
        if not (0.0 < self.alpha < 1.0):
            raise ValueError(f"alpha must be in (0, 1), got {self.alpha!r}")
        if not (0.5 < self.p1 < 1.0):
            raise ValueError(f"p1 must be in (0.5, 1), got {self.p1!r}")

        object.__setattr__(self, "hypothesis_id", TelemetryMiner.sanitize_text(self.hypothesis_id))
        object.__setattr__(self, "title", TelemetryMiner.sanitize_text(self.title))
        object.__setattr__(self, "null_hypothesis", TelemetryMiner.sanitize_text(self.null_hypothesis))
        object.__setattr__(
            self,
            "alternative_hypothesis",
            TelemetryMiner.sanitize_text(self.alternative_hypothesis),
        )

        if not self.hypothesis_hash:
            object.__setattr__(self, "hypothesis_hash", self.compute_hash())

    def _hash_payload(self) -> dict[str, Any]:
        return {
            "hypothesis_id": self.hypothesis_id,
            "title": self.title,
            "null_hypothesis": self.null_hypothesis,
            "alternative_hypothesis": self.alternative_hypothesis,
            "alpha": self.alpha,
            "p1": self.p1,
            "seed": self.seed,
            "pre_registered_utc": self.pre_registered_utc,
            "sanitized": self.sanitized,
        }

    def compute_hash(self) -> str:
        """Compute deterministic SHA-256 hash of the pre-registered hypothesis."""
        return _canonical_sha256(self._hash_payload())

    def to_dict(self) -> dict[str, Any]:
        payload = self._hash_payload()
        payload["hypothesis_hash"] = self.hypothesis_hash
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PreRegisteredHypothesis:
        return cls(
            hypothesis_id=str(data["hypothesis_id"]),
            title=str(data["title"]),
            null_hypothesis=str(data["null_hypothesis"]),
            alternative_hypothesis=str(data["alternative_hypothesis"]),
            alpha=float(data.get("alpha", 0.05)),
            p1=float(data.get("p1", 0.75)),
            seed=int(data.get("seed", 42)),
            pre_registered_utc=str(data.get("pre_registered_utc", _utc_now_iso())),
            hypothesis_hash=str(data.get("hypothesis_hash", "")),
            sanitized=bool(data.get("sanitized", True)),
        )


@dataclass(frozen=True)
class ExperimentReceipt:
    """Sanitized, provenance-hashed receipt of a paired blind e-process experiment."""

    hypothesis_id: str
    hypothesis_hash: str
    pre_registered_utc: str
    evaluated_utc: str
    seed: int
    num_pairs: int
    wins: int
    losses: int
    ties: int
    betting_martingale_trajectory: tuple[float, ...]
    final_e_value: float
    demotion_e_value: float
    p_anytime: float
    effect_size: float
    ci_95: tuple[float, float]
    verdict: str
    provenance_sha256: str = ""
    sanitized: bool = True
    notes: str = ""

    def __post_init__(self) -> None:
        if self.sanitized is not True:
            raise ValueError("ExperimentReceipt.sanitized must be True")
        if self.verdict not in VALID_VERDICTS:
            raise ValueError(f"Invalid verdict {self.verdict!r}; expected one of {sorted(VALID_VERDICTS)}")
        object.__setattr__(self, "hypothesis_id", TelemetryMiner.sanitize_text(self.hypothesis_id))
        object.__setattr__(self, "notes", TelemetryMiner.sanitize_text(self.notes))
        if not self.provenance_sha256:
            object.__setattr__(self, "provenance_sha256", self.compute_provenance_sha256())

    def _provenance_payload(self) -> dict[str, Any]:
        return {
            "hypothesis_id": self.hypothesis_id,
            "hypothesis_hash": self.hypothesis_hash,
            "pre_registered_utc": self.pre_registered_utc,
            "evaluated_utc": self.evaluated_utc,
            "seed": self.seed,
            "num_pairs": self.num_pairs,
            "wins": self.wins,
            "losses": self.losses,
            "ties": self.ties,
            "betting_martingale_trajectory": list(self.betting_martingale_trajectory),
            "final_e_value": self.final_e_value,
            "demotion_e_value": self.demotion_e_value,
            "p_anytime": self.p_anytime,
            "effect_size": self.effect_size,
            "ci_95": [self.ci_95[0], self.ci_95[1]],
            "verdict": self.verdict,
            "sanitized": self.sanitized,
            "notes": self.notes,
        }

    def compute_provenance_sha256(self) -> str:
        """Compute deterministic SHA-256 provenance hash of the receipt."""
        return _canonical_sha256(self._provenance_payload())

    def to_dict(self) -> dict[str, Any]:
        payload = self._provenance_payload()
        payload["provenance_sha256"] = self.provenance_sha256
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ExperimentReceipt:
        ci_raw = data.get("ci_95", (0.0, 1.0))
        return cls(
            hypothesis_id=str(data["hypothesis_id"]),
            hypothesis_hash=str(data["hypothesis_hash"]),
            pre_registered_utc=str(data["pre_registered_utc"]),
            evaluated_utc=str(data["evaluated_utc"]),
            seed=int(data["seed"]),
            num_pairs=int(data["num_pairs"]),
            wins=int(data["wins"]),
            losses=int(data["losses"]),
            ties=int(data["ties"]),
            betting_martingale_trajectory=tuple(float(x) for x in data.get("betting_martingale_trajectory", ())),
            final_e_value=float(data["final_e_value"]),
            demotion_e_value=float(data["demotion_e_value"]),
            p_anytime=float(data["p_anytime"]),
            effect_size=float(data["effect_size"]),
            ci_95=(float(ci_raw[0]), float(ci_raw[1])),
            verdict=str(data["verdict"]),
            provenance_sha256=str(data.get("provenance_sha256", "")),
            sanitized=bool(data.get("sanitized", True)),
            notes=str(data.get("notes", "")),
        )


class ExperimentScientist:
    """Runs pre-registered, paired randomized blind evaluations with anytime-valid e-processes."""

    def __init__(
        self,
        anytime_config: AnytimeConfig | None = None,
        state_dir: Path | str | None = None,
    ) -> None:
        self.anytime_config = anytime_config or AnytimeConfig()
        self.state_dir = Path(state_dir) if state_dir is not None else None
        self.anytime_scientist = AnytimeScientist(config=self.anytime_config, state_dir=self.state_dir)
        self.ebh_controller: StoppedEBHController = self.anytime_scientist.ebh

    def pre_register(
        self,
        *,
        hypothesis_id: str,
        title: str,
        null_hypothesis: str,
        alternative_hypothesis: str,
        alpha: float = 0.05,
        p1: float = 0.75,
        seed: int = 42,
        pre_registered_utc: str | None = None,
    ) -> PreRegisteredHypothesis:
        """Create and SHA-256 commit a pre-registered hypothesis."""
        return PreRegisteredHypothesis(
            hypothesis_id=hypothesis_id,
            title=title,
            null_hypothesis=null_hypothesis,
            alternative_hypothesis=alternative_hypothesis,
            alpha=alpha,
            p1=p1,
            seed=seed,
            pre_registered_utc=pre_registered_utc or _utc_now_iso(),
        )

    @staticmethod
    def _pair_items(
        baseline: TraceBundle | Sequence[Any],
        candidate: TraceBundle | Sequence[Any],
    ) -> list[tuple[Any, Any]]:
        if isinstance(baseline, TraceBundle) and isinstance(candidate, TraceBundle):
            cand_by_id = {rec.trace_id: rec for rec in candidate.records}
            matched = [(rec, cand_by_id[rec.trace_id]) for rec in baseline.records if rec.trace_id in cand_by_id]
            if matched:
                return matched
            limit = min(len(baseline.records), len(candidate.records))
            return list(zip(baseline.records[:limit], candidate.records[:limit]))

        base_seq = baseline.records if isinstance(baseline, TraceBundle) else baseline
        cand_seq = candidate.records if isinstance(candidate, TraceBundle) else candidate
        limit = min(len(base_seq), len(cand_seq))
        return list(zip(base_seq[:limit], cand_seq[:limit]))

    def check_arena_non_ceiling(
        self,
        arena: FrontierArenaV2,
        suite_id: str | None = None,
    ) -> dict[str, Any]:
        """Check FrontierArenaV2 non-ceiling gate for a suite or all active suites."""
        return arena.check_non_ceiling(suite_id=suite_id)

    def evaluate_paired_blind(
        self,
        hypothesis: PreRegisteredHypothesis,
        baseline: TraceBundle | Sequence[Any],
        candidate: TraceBundle | Sequence[Any],
        *,
        scorer: Callable[[Any], float] | None = None,
        blind_assignments: bool = True,
        notes: str = "",
        evaluated_utc: str | None = None,
        arena: FrontierArenaV2 | None = None,
        suite_id: str | None = None,
    ) -> ExperimentReceipt:
        """Run deterministic paired randomized blind evaluation and return an ExperimentReceipt."""
        ceiling_saturated = False
        if arena is not None:
            gate = self.check_arena_non_ceiling(arena, suite_id=suite_id)
            if not gate.get("non_ceiling_ok", True):
                ceiling_saturated = True
                ceiling_flag = f"CEILING_SATURATED(suite_id={suite_id or 'all'})"
                notes = f"{notes}; {ceiling_flag}" if notes else ceiling_flag
        score_fn = scorer or _default_score
        pairs = self._pair_items(baseline, candidate)

        rng = random.Random(hypothesis.seed)
        indices = list(range(len(pairs)))
        rng.shuffle(indices)

        outcomes: list[tuple[bool, bool, bool]] = []
        proc = SymmetricEProcess(alpha=hypothesis.alpha, p1=hypothesis.p1)
        trajectory: list[float] = [proc.promotion_e_value]

        for idx in indices:
            base_item, cand_item = pairs[idx]
            flip = rng.choice((True, False)) if blind_assignments else False
            if flip:
                first_score = float(score_fn(cand_item))
                second_score = float(score_fn(base_item))
                cand_score, base_score = first_score, second_score
            else:
                first_score = float(score_fn(base_item))
                second_score = float(score_fn(cand_item))
                base_score, cand_score = first_score, second_score

            if cand_score > base_score:
                outcome = (True, False, False)
            elif cand_score < base_score:
                outcome = (False, True, False)
            else:
                outcome = (False, False, True)

            outcomes.append(outcome)
            proc.update(
                wins=int(outcome[0]),
                losses=int(outcome[1]),
                ties=int(outcome[2]),
            )
            trajectory.append(proc.promotion_e_value)

        verdict_obj = evaluate_paired_eprocess(outcomes, alpha=hypothesis.alpha, p1=hypothesis.p1)
        verdict = verdict_obj.verdict
        if ceiling_saturated and verdict == "PROMOTE":
            verdict = "INCONCLUSIVE"

        return ExperimentReceipt(
            hypothesis_id=hypothesis.hypothesis_id,
            hypothesis_hash=hypothesis.hypothesis_hash,
            pre_registered_utc=hypothesis.pre_registered_utc,
            evaluated_utc=evaluated_utc or _utc_now_iso(),
            seed=hypothesis.seed,
            num_pairs=len(outcomes),
            wins=verdict_obj.wins,
            losses=verdict_obj.losses,
            ties=verdict_obj.ties,
            betting_martingale_trajectory=tuple(trajectory),
            final_e_value=verdict_obj.e_value,
            demotion_e_value=verdict_obj.demotion_e_value,
            p_anytime=verdict_obj.p_anytime,
            effect_size=verdict_obj.effect_size,
            ci_95=verdict_obj.ci_95,
            verdict=verdict,
            notes=notes,
        )

    @staticmethod
    def emit_receipt(receipt: ExperimentReceipt, output_path: Path | str) -> Path:
        """Write a sanitized ExperimentReceipt to JSON."""
        path = Path(output_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(receipt.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
        return path

    def step_evaluate(
        self,
        hypothesis_id: str,
        observations: Sequence[float],
        *,
        ess: float = 100.0,
        clipping_rate: float = 0.0,
        proposal: MutationProposal | Mapping[str, Any] | None = None,
        trial_receipt: ShadowTrialReceipt | None = None,
        dry_run: bool = True,
    ) -> ScientistCycleReceipt:
        """Stream observations through AnytimeScientist with early abort and e-BH FDR control."""
        return self.anytime_scientist.evaluate_stream(
            hypothesis_id=hypothesis_id,
            observations=observations,
            ess=ess,
            clipping_rate=clipping_rate,
            proposal=proposal,
            trial_receipt=trial_receipt,
            dry_run=dry_run,
        )

    def negative_ledger(self, state_dir: Path | str | None = None) -> NegativeResultLedger:
        """Return a NegativeResultLedger bound to state_dir."""
        target_dir = Path(state_dir) if state_dir is not None else self.state_dir
        if target_dir is None:
            raise ValueError("state_dir must be provided either on ExperimentScientist or negative_ledger()")
        return NegativeResultLedger(target_dir)

    def record_negative_result(
        self,
        proposal_id: str,
        proposal_digest: str,
        reasons: Sequence[str],
        *,
        state_dir: Path | str | None = None,
        behavioral_digest: str = "",
        trial_id: str = "",
        trial_digest: str = "",
        metadata: Mapping[str, Any] | None = None,
        timestamp_utc: str | None = None,
    ) -> dict[str, Any]:
        """Record a rejected/failed mutation proposal in NegativeResultLedger."""
        ledger = self.negative_ledger(state_dir=state_dir)
        return ledger.record_negative(
            proposal_id=proposal_id,
            proposal_digest=proposal_digest,
            reasons=reasons,
            behavioral_digest=behavioral_digest,
            trial_id=trial_id,
            trial_digest=trial_digest,
            metadata=metadata,
            timestamp_utc=timestamp_utc,
        )

    def promote_winner(
        self,
        proposal: MutationProposal | Mapping[str, Any],
        trial_receipt: ShadowTrialReceipt,
        *,
        state_dir: Path | str | None = None,
        dry_run: bool = False,
        promotion_id: str | None = None,
        now_utc: str | None = None,
        current_wave: int | None = None,
        holdout_receipt: HoldoutGateReceipt | None = None,
        holdout_receipt_path: Path | str | None = None,
        holdout_pack_path: Path | str | None = None,
    ) -> PromotionArtifact:
        """Promote a winning mutation proposal via evolve_engine.promote_winner.

        When ``holdout_receipt`` is supplied and ``holdout_receipt.allowed`` is False,
        promotion is hard-blocked (and the deterministic receipt is written if
        ``holdout_receipt_path`` is provided).
        """
        if holdout_receipt is not None and not holdout_receipt.allowed:
            if holdout_receipt_path is not None:
                emit_holdout_gate_receipt(holdout_receipt, holdout_receipt_path)
            raise ValueError(
                f"Holdout promotion gate {holdout_receipt.action}: {', '.join(holdout_receipt.reasons)}"
            )
        if not dry_run or holdout_receipt is not None:
            prop_id = proposal.get("proposal_id") if isinstance(proposal, Mapping) else getattr(proposal, "proposal_id", None)
            prop_digest = proposal.get("proposal_digest") if isinstance(proposal, Mapping) else getattr(proposal, "proposal_digest", None)
            t_digest = trial_receipt.get("trial_digest") if isinstance(trial_receipt, Mapping) else getattr(trial_receipt, "trial_digest", None)
            verify_holdout_receipt(
                holdout_receipt,
                proposal_id=prop_id,
                proposal_digest=prop_digest,
                trial_digest=t_digest,
                holdout_pack_path=holdout_pack_path,
                require_binding=True,
            )
        target_dir = Path(state_dir) if state_dir is not None else self.state_dir
        if target_dir is None:
            raise ValueError("state_dir must be provided either on ExperimentScientist or promote_winner()")
        return promote_winner(
            target_dir,
            proposal,
            trial_receipt,
            dry_run=dry_run,
            promotion_id=promotion_id,
            now_utc=now_utc,
            current_wave=current_wave,
            holdout_receipt=holdout_receipt,
            holdout_pack_path=holdout_pack_path,
        )


def _load_benchmark_input(path: Path) -> TraceBundle | list[Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict) and "records" in data and "bundle_id" in data:
        return TraceBundle.from_dict(data)
    if isinstance(data, list):
        return data
    raise ValueError(f"Unsupported benchmark JSON format in {path}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run pre-registered paired blind e-process evaluation.")
    parser.add_argument("--baseline", type=Path, default=None, help="Path to baseline TraceBundle or JSON list.")
    parser.add_argument("--candidate", type=Path, default=None, help="Path to candidate TraceBundle or JSON list.")
    parser.add_argument("--output", type=Path, default=Path("experiment_receipt.json"), help="Output receipt JSON path.")
    parser.add_argument("--hypothesis-id", default="hyp-001", help="Pre-registered hypothesis ID.")
    parser.add_argument("--title", default="Paired Policy Evaluation", help="Hypothesis title.")
    parser.add_argument("--alpha", type=float, default=0.05, help="Significance level alpha.")
    parser.add_argument("--p1", type=float, default=0.75, help="Alternative win-rate p1.")
    parser.add_argument("--seed", type=int, default=42, help="Deterministic randomization seed.")
    args = parser.parse_args(argv)

    scientist = ExperimentScientist()
    hypothesis = scientist.pre_register(
        hypothesis_id=args.hypothesis_id,
        title=args.title,
        null_hypothesis="Candidate policy win-rate <= 0.50 against baseline.",
        alternative_hypothesis=f"Candidate policy win-rate >= {args.p1:.2f} against baseline.",
        alpha=args.alpha,
        p1=args.p1,
        seed=args.seed,
    )

    if args.baseline is not None and args.candidate is not None:
        baseline = _load_benchmark_input(args.baseline)
        candidate = _load_benchmark_input(args.candidate)
    else:
        baseline = [0.5] * 12
        candidate = [0.8] * 12

    receipt = scientist.evaluate_paired_blind(hypothesis, baseline, candidate)
    out_path = scientist.emit_receipt(receipt, args.output)
    print(json.dumps({"output": str(out_path), "verdict": receipt.verdict, "final_e_value": receipt.final_e_value}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
