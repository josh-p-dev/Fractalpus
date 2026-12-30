"""Closed-loop sequential AutoTunerLoop combining e-values, calibration, and perturbations."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .calibration import (
    CalibrationSummary,
    check_calibration_non_regression,
    compute_calibration_summary,
    item_brier_loss,
)
from .client import EvaluationResult, EvaluatorProtocol
from .evalue import EValueReport, run_paired_evalue_test
from .perturbations import (
    PerturbationSuiteResult,
    check_perturbation_gates,
    run_perturbation_audits,
)


@dataclass(frozen=True)
class AutoTunerConfig:
    """Configuration thresholds and tolerances for :class:`AutoTunerLoop`."""

    promotion_threshold: float = 20.0
    lambda_max: float = 0.5
    min_steps: int = 5
    futility_threshold: float = 0.05
    early_stop: bool = True
    brier_tol: float = 0.0
    ece_tol: float = 0.0
    log_loss_tol: float = 0.0
    drift_tol: float = 0.0
    flip_tol: float = 0.0
    max_mean_abs_delta: float = 0.15
    max_flip_rate: float = 0.10
    require_live_hosted: bool = False
    n_permutations: int = 2


@dataclass(frozen=True)
class PromotionDecision:
    """Structured promotion decision emitted for one candidate pack."""

    candidate_id: str
    promoted: bool
    reasons: list[str]
    evalue: EValueReport
    baseline_calibration: CalibrationSummary
    candidate_calibration: CalibrationSummary
    calibration_gate: dict[str, Any]
    baseline_perturbations: dict[str, PerturbationSuiteResult] | None
    candidate_perturbations: dict[str, PerturbationSuiteResult] | None
    perturbation_gate: dict[str, Any] | None
    live_hosted_all: bool
    receipts: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "promoted": bool(self.promoted),
            "reasons": list(self.reasons),
            "evalue": self.evalue.to_dict(),
            "baseline_calibration": self.baseline_calibration.to_dict(),
            "candidate_calibration": self.candidate_calibration.to_dict(),
            "calibration_gate": dict(self.calibration_gate),
            "baseline_perturbations": (
                {k: v.to_dict() for k, v in self.baseline_perturbations.items()}
                if self.baseline_perturbations is not None
                else None
            ),
            "candidate_perturbations": (
                {k: v.to_dict() for k, v in self.candidate_perturbations.items()}
                if self.candidate_perturbations is not None
                else None
            ),
            "perturbation_gate": (
                dict(self.perturbation_gate)
                if self.perturbation_gate is not None
                else None
            ),
            "live_hosted_all": bool(self.live_hosted_all),
            "receipts": list(self.receipts),
        }


def _collect_audit_receipts(
    audits: Mapping[str, PerturbationSuiteResult] | None,
) -> list[dict[str, Any]]:
    if not audits:
        return []
    out: list[dict[str, Any]] = []
    for suite_res in audits.values():
        out.extend(suite_res.receipts)
    return out


class AutoTunerLoop:
    """Sequential auto-tuner enforcing e-value, calibration, and SS-09..SS-11 gates."""

    def __init__(
        self,
        evaluator: EvaluatorProtocol,
        config: AutoTunerConfig | None = None,
    ) -> None:
        self.evaluator = evaluator
        self.config = config if config is not None else AutoTunerConfig()

    def evaluate_candidate(
        self,
        baseline_pack: Mapping[str, Any],
        candidate_pack: Mapping[str, Any],
        cases: Sequence[Mapping[str, Any]],
        *,
        candidate_id: str = "candidate",
        _baseline_results: Sequence[EvaluationResult] | None = None,
        _baseline_audits: dict[str, PerturbationSuiteResult] | None = None,
    ) -> PromotionDecision:
        """Evaluate a single candidate pack against ``baseline_pack`` on ``cases``."""
        if not cases:
            raise ValueError("cases must be non-empty")

        cfg = self.config
        if _baseline_results is not None:
            if len(_baseline_results) != len(cases):
                raise ValueError(
                    f"Length mismatch: {len(_baseline_results)} baseline results vs {len(cases)} cases"
                )
            base_results = list(_baseline_results)
        else:
            base_results = [self.evaluator.evaluate(case, baseline_pack) for case in cases]

        cand_results = [self.evaluator.evaluate(case, candidate_pack) for case in cases]

        base_losses = [item_brier_loss(r, c) for r, c in zip(base_results, cases)]
        cand_losses = [item_brier_loss(r, c) for r, c in zip(cand_results, cases)]

        evalue_report = run_paired_evalue_test(
            base_losses,
            cand_losses,
            threshold=cfg.promotion_threshold,
            lambda_max=cfg.lambda_max,
            min_steps=cfg.min_steps,
            futility_threshold=cfg.futility_threshold,
            early_stop=cfg.early_stop,
        )

        base_cal = compute_calibration_summary(base_results, cases)
        cand_cal = compute_calibration_summary(cand_results, cases)
        cal_gate = check_calibration_non_regression(
            base_cal,
            cand_cal,
            brier_tol=cfg.brier_tol,
            ece_tol=cfg.ece_tol,
            log_loss_tol=cfg.log_loss_tol,
        )

        reasons: list[str] = []
        if not evalue_report.promoted:
            if evalue_report.stop_reason == "futility_threshold_reached":
                reasons.append(
                    f"e-value futility reached: e_value={evalue_report.e_value:.6f} <= "
                    f"futility_threshold={cfg.futility_threshold:.6f}"
                )
            else:
                reasons.append(
                    f"e-value below promotion threshold: max_e_value={evalue_report.max_e_value:.6f} < "
                    f"threshold={cfg.promotion_threshold:.6f}"
                )
        if not cal_gate["ok"]:
            reasons.extend(cal_gate["reasons"])

        base_audits: dict[str, PerturbationSuiteResult] | None = None
        cand_audits: dict[str, PerturbationSuiteResult] | None = None
        pert_gate: dict[str, Any] | None = None

        if _baseline_audits is not None:
            base_audits = _baseline_audits
        else:
            base_audits = run_perturbation_audits(
                self.evaluator,
                cases,
                baseline_pack,
                baseline_results=base_results,
                n_permutations=cfg.n_permutations,
            )

        cand_audits = run_perturbation_audits(
            self.evaluator,
            cases,
            candidate_pack,
            baseline_results=cand_results,
            n_permutations=cfg.n_permutations,
        )
        pert_gate = check_perturbation_gates(
            base_audits,
            cand_audits,
            drift_tol=cfg.drift_tol,
            flip_tol=cfg.flip_tol,
            max_mean_abs_delta=cfg.max_mean_abs_delta,
            max_flip_rate=cfg.max_flip_rate,
        )
        if not pert_gate["ok"]:
            reasons.extend(pert_gate["reasons"])

        receipts: list[dict[str, Any]] = []
        receipts.extend(r.receipt.to_dict() for r in base_results)
        receipts.extend(r.receipt.to_dict() for r in cand_results)
        receipts.extend(_collect_audit_receipts(base_audits))
        receipts.extend(_collect_audit_receipts(cand_audits))

        live_hosted_all = bool(receipts) and all(bool(r.get("live_hosted")) for r in receipts)
        if cfg.require_live_hosted and not live_hosted_all:
            reasons.append("require_live_hosted=True but one or more receipts are not live_hosted")

        promoted = len(reasons) == 0
        return PromotionDecision(
            candidate_id=candidate_id,
            promoted=promoted,
            reasons=reasons,
            evalue=evalue_report,
            baseline_calibration=base_cal,
            candidate_calibration=cand_cal,
            calibration_gate=cal_gate,
            baseline_perturbations=base_audits,
            candidate_perturbations=cand_audits,
            perturbation_gate=pert_gate,
            live_hosted_all=live_hosted_all,
            receipts=receipts,
        )

    def run_tuning_round(
        self,
        baseline_pack: Mapping[str, Any],
        candidate_packs: Mapping[str, Mapping[str, Any]] | Sequence[tuple[str, Mapping[str, Any]]],
        cases: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any]:
        """Evaluate multiple candidates against one baseline pack and select a winner."""
        if not cases:
            raise ValueError("cases must be non-empty")

        if isinstance(candidate_packs, Mapping):
            items: list[tuple[str, Mapping[str, Any]]] = [
                (str(k), v) for k, v in candidate_packs.items()
            ]
        else:
            items = [(str(cid), pack) for cid, pack in candidate_packs]

        base_results = [self.evaluator.evaluate(case, baseline_pack) for case in cases]
        base_audits = run_perturbation_audits(
            self.evaluator,
            cases,
            baseline_pack,
            baseline_results=base_results,
            n_permutations=self.config.n_permutations,
        )

        decisions: list[PromotionDecision] = []
        for candidate_id, cand_pack in items:
            decision = self.evaluate_candidate(
                baseline_pack,
                cand_pack,
                cases,
                candidate_id=candidate_id,
                _baseline_results=base_results,
                _baseline_audits=base_audits,
            )
            decisions.append(decision)

        promoted_decisions = [d for d in decisions if d.promoted]
        promoted_decision = (
            max(promoted_decisions, key=lambda d: d.evalue.max_e_value)
            if promoted_decisions
            else None
        )
        best_decision = (
            max(decisions, key=lambda d: d.evalue.max_e_value) if decisions else None
        )

        all_receipts: list[dict[str, Any]] = []
        for d in decisions:
            all_receipts.extend(d.receipts)

        return {
            "ok": True,
            "promoted_candidate_id": (
                promoted_decision.candidate_id if promoted_decision is not None else None
            ),
            "best_candidate_id": (
                best_decision.candidate_id if best_decision is not None else None
            ),
            "decisions": [d.to_dict() for d in decisions],
            "n_candidates": len(decisions),
            "live_hosted_all": bool(all_receipts)
            and all(bool(r.get("live_hosted")) for r in all_receipts),
            "receipts": all_receipts,
        }


__all__ = [
    "AutoTunerConfig",
    "AutoTunerLoop",
    "PromotionDecision",
]
