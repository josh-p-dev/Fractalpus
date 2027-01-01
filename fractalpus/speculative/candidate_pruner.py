"""Backpressure-aware speculative branch candidate pruner and early-stop verifier.

Pure Python 3.10+ stdlib. Prunes strictly on real execution signals:
- fatal CI / error / timeout failure (``early_failure``)
- Pareto dominance across CI status, latency, and diff churn (``dominated``)
- real OS memory / CPU pressure (``ram_backpressure``, ``cpu_backpressure``)

Zero invented concurrency caps. Always preserves the sole surviving valid
candidate (best-so-far invariant), even under severe backpressure.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .worktree_race import CandidateOutcome


@dataclass(frozen=True)
class PrunedArmReceipt:
    """Structured record explaining why a single speculative arm was pruned."""

    arm_id: str
    reason: str
    detail: str
    dominated_by: str | None = None
    latency_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm_id": self.arm_id,
            "reason": self.reason,
            "detail": self.detail,
            "dominated_by": self.dominated_by,
            "latency_ms": self.latency_ms,
        }


@dataclass
class PruningReceipt:
    """Structured receipt emitted after evaluating and pruning race candidates."""

    kept_arm_ids: list[str]
    pruned_arms: list[PrunedArmReceipt]
    pressure_snapshot: dict[str, Any] = field(default_factory=dict)
    saved_latency_ms: float = 0.0
    best_arm_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "kept_arm_ids": list(self.kept_arm_ids),
            "pruned_arms": [arm.to_dict() for arm in self.pruned_arms],
            "pressure_snapshot": dict(self.pressure_snapshot),
            "saved_latency_ms": self.saved_latency_ms,
            "best_arm_id": self.best_arm_id,
        }


def _extract_ci_passed(outcome: CandidateOutcome) -> bool | None:
    meta = outcome.metadata if isinstance(outcome.metadata, dict) else {}
    for key in ("ci_passed", "tests_passed"):
        val = meta.get(key)
        if isinstance(val, bool):
            return val
    result = meta.get("result")
    if isinstance(result, dict):
        for key in ("ci_passed", "tests_passed"):
            val = result.get(key)
            if isinstance(val, bool):
                return val
    return None


def _is_fatal_failure(outcome: CandidateOutcome) -> tuple[bool, str]:
    if outcome.status != "completed":
        detail = f"status={outcome.status}"
        if outcome.error:
            detail = f"{detail}: {outcome.error}"
        return True, detail
    if outcome.error:
        return True, f"error: {outcome.error}"
    ci_passed = _extract_ci_passed(outcome)
    if ci_passed is False:
        return True, "ci_passed=False"
    return False, ""


def _ci_rank(outcome: CandidateOutcome) -> int:
    ci_passed = _extract_ci_passed(outcome)
    if ci_passed is True:
        return 0
    if ci_passed is None:
        return 1
    return 2


def _diff_churn(outcome: CandidateOutcome) -> int:
    return abs(int(outcome.net_loc_delta))


def _candidate_rank_key(outcome: CandidateOutcome) -> tuple[int, float, int, str]:
    return (
        _ci_rank(outcome),
        float(outcome.latency_ms),
        _diff_churn(outcome),
        outcome.arm_id,
    )


def _strictly_dominates(a: CandidateOutcome, b: CandidateOutcome) -> bool:
    """Return True if valid candidate ``a`` strictly Pareto-dominates ``b``."""
    ci_a, ci_b = _ci_rank(a), _ci_rank(b)
    lat_a, lat_b = float(a.latency_ms), float(b.latency_ms)
    churn_a, churn_b = _diff_churn(a), _diff_churn(b)

    no_worse = ci_a <= ci_b and lat_a <= lat_b and churn_a <= churn_b
    strictly_better = ci_a < ci_b or lat_a < lat_b or churn_a < churn_b
    return no_worse and strictly_better


def evaluate_pressure(
    pressure_snapshot: dict[str, Any] | None,
    *,
    ram_min_free_mb: float = 512.0,
    cpu_high_water_pct: float = 92.0,
) -> tuple[bool, bool]:
    """Return ``(ram_backpressure, cpu_backpressure)`` from real OS telemetry."""
    if not pressure_snapshot:
        return False, False

    free_ram = pressure_snapshot.get("free_ram_mb")
    ram_low = False
    if (
        free_ram is not None
        and not isinstance(free_ram, bool)
        and isinstance(free_ram, (int, float))
        and math.isfinite(float(free_ram))
    ):
        ram_low = float(free_ram) < ram_min_free_mb

    cpu_pct = pressure_snapshot.get("cpu_pct")
    cpu_high = False
    if (
        cpu_pct is not None
        and not isinstance(cpu_pct, bool)
        and isinstance(cpu_pct, (int, float))
        and math.isfinite(float(cpu_pct))
    ):
        cpu_high = float(cpu_pct) > cpu_high_water_pct

    return ram_low, cpu_high


def _validate_thresholds(ram_min_free_mb: float, cpu_high_water_pct: float) -> None:
    if (
        isinstance(ram_min_free_mb, bool)
        or not isinstance(ram_min_free_mb, (int, float))
        or not math.isfinite(float(ram_min_free_mb))
        or float(ram_min_free_mb) < 0.0
    ):
        raise ValueError(
            f"ram_min_free_mb must be a finite non-negative number, got {ram_min_free_mb!r}"
        )
    if (
        isinstance(cpu_high_water_pct, bool)
        or not isinstance(cpu_high_water_pct, (int, float))
        or not math.isfinite(float(cpu_high_water_pct))
        or not (0.0 <= float(cpu_high_water_pct) <= 100.0)
    ):
        raise ValueError(
            f"cpu_high_water_pct must be a finite number in [0.0, 100.0], got {cpu_high_water_pct!r}"
        )


def prune_candidates(
    outcomes: Sequence[CandidateOutcome],
    *,
    pressure_snapshot: dict[str, Any] | None = None,
    ram_min_free_mb: float = 512.0,
    cpu_high_water_pct: float = 92.0,
) -> PruningReceipt:
    """Prune dominated, failed, or backpressured candidates and emit a receipt."""
    _validate_thresholds(ram_min_free_mb, cpu_high_water_pct)
    snapshot = dict(pressure_snapshot) if pressure_snapshot is not None else {}

    if not outcomes:
        return PruningReceipt(
            kept_arm_ids=[],
            pruned_arms=[],
            pressure_snapshot=snapshot,
            saved_latency_ms=0.0,
            best_arm_id=None,
        )

    pruned: list[PrunedArmReceipt] = []
    valid: list[CandidateOutcome] = []
    failed: list[tuple[CandidateOutcome, str]] = []

    # Phase 1: Early-stop on fatal failure / CI failure.
    for outcome in outcomes:
        is_fatal, detail = _is_fatal_failure(outcome)
        if is_fatal:
            failed.append((outcome, detail))
        else:
            valid.append(outcome)

    # Best-so-far invariant: if every candidate failed, keep the lowest-latency one.
    if not valid and failed:
        failed.sort(key=lambda pair: (float(pair[0].latency_ms), pair[0].arm_id))
        kept_fallback, _ = failed.pop(0)
        valid.append(kept_fallback)

    for outcome, detail in failed:
        pruned.append(
            PrunedArmReceipt(
                arm_id=outcome.arm_id,
                reason="early_failure",
                detail=detail,
                latency_ms=float(outcome.latency_ms),
            )
        )

    # Phase 2: Pareto dominance pruning among valid survivors.
    nondominated: list[CandidateOutcome] = []
    for candidate in valid:
        dominator: CandidateOutcome | None = None
        for other in valid:
            if other is candidate:
                continue
            if _strictly_dominates(other, candidate):
                dominator = other
                break
        if dominator is not None:
            pruned.append(
                PrunedArmReceipt(
                    arm_id=candidate.arm_id,
                    reason="dominated",
                    detail=(
                        f"strictly dominated by {dominator.arm_id} "
                        f"(latency={dominator.latency_ms}ms vs {candidate.latency_ms}ms, "
                        f"churn={_diff_churn(dominator)} vs {_diff_churn(candidate)})"
                    ),
                    dominated_by=dominator.arm_id,
                    latency_ms=float(candidate.latency_ms),
                )
            )
        else:
            nondominated.append(candidate)

    nondominated.sort(key=_candidate_rank_key)

    # Phase 3: Real OS RAM/CPU backpressure pruning (never prune sole survivor).
    ram_low, cpu_high = evaluate_pressure(
        snapshot,
        ram_min_free_mb=float(ram_min_free_mb),
        cpu_high_water_pct=float(cpu_high_water_pct),
    )
    if (ram_low or cpu_high) and len(nondominated) > 1:
        best = nondominated[0]
        extra = nondominated[1:]
        nondominated = [best]
        reason = "ram_backpressure" if ram_low else "cpu_backpressure"
        pressure_detail = (
            f"free_ram_mb={snapshot.get('free_ram_mb')} < {ram_min_free_mb}"
            if ram_low
            else f"cpu_pct={snapshot.get('cpu_pct')} > {cpu_high_water_pct}"
        )
        for arm in extra:
            pruned.append(
                PrunedArmReceipt(
                    arm_id=arm.arm_id,
                    reason=reason,
                    detail=f"shed under backpressure ({pressure_detail}); kept {best.arm_id}",
                    latency_ms=float(arm.latency_ms),
                )
            )

    saved_latency_ms = round(
        sum(max(0.0, float(entry.latency_ms)) for entry in pruned),
        2,
    )
    kept_arm_ids = [arm.arm_id for arm in nondominated]
    best_arm_id = kept_arm_ids[0] if kept_arm_ids else None

    return PruningReceipt(
        kept_arm_ids=kept_arm_ids,
        pruned_arms=pruned,
        pressure_snapshot=snapshot,
        saved_latency_ms=saved_latency_ms,
        best_arm_id=best_arm_id,
    )


class SpeculativeCandidatePruner:
    """Stateful helper wrapping :func:`prune_candidates` for speculative races."""

    def __init__(
        self,
        *,
        ram_min_free_mb: float = 512.0,
        cpu_high_water_pct: float = 92.0,
    ) -> None:
        _validate_thresholds(ram_min_free_mb, cpu_high_water_pct)
        self.ram_min_free_mb = float(ram_min_free_mb)
        self.cpu_high_water_pct = float(cpu_high_water_pct)
        self.last_receipt: PruningReceipt | None = None

    def prune(
        self,
        outcomes: Sequence[CandidateOutcome],
        *,
        pressure_snapshot: dict[str, Any] | None = None,
    ) -> PruningReceipt:
        receipt = prune_candidates(
            outcomes,
            pressure_snapshot=pressure_snapshot,
            ram_min_free_mb=self.ram_min_free_mb,
            cpu_high_water_pct=self.cpu_high_water_pct,
        )
        self.last_receipt = receipt
        return receipt


__all__ = [
    "PrunedArmReceipt",
    "PruningReceipt",
    "SpeculativeCandidatePruner",
    "evaluate_pressure",
    "prune_candidates",
]
