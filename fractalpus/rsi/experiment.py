"""Consolidated experiment & anytime-valid scientist module.

Combines:
- Betting e-processes, MEL-OPE confidence sequences, stopped e-BH FDR control,
  and causal DR-OPE pre-screening (formerly ``fractalpus.anytime_scientist``).
- Pre-registered paired blind evaluation with provenance-hashed receipts
  (formerly ``fractalpus.experiment_scientist``).

Pure Python 3.10+ standard library core (`python -I` compatible).
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import random
import sys
from typing import TYPE_CHECKING, Any, Callable, Literal, Mapping, Sequence

from fractalpus.rsi.telemetry_miner import SanitizedTraceRecord, TelemetryMiner, TraceBundle

if TYPE_CHECKING:
    from fractalpus.causal_replay import LoggedTrace
    from fractalpus.holdout_gate import HoldoutGateReceipt
    from fractalpus.rsi.lineage import (
        MutationProposal,
        NegativeResultLedger,
        PromotionArtifact,
        ShadowTrialReceipt,
    )

def _load_lineage_symbol(name: str) -> Any:
    """Lazily resolve a symbol from fractalpus.rsi.lineage."""
    from fractalpus.rsi import lineage as _lineage
    return getattr(_lineage, name)


VerdictType = Literal["CONFIRMED", "GRAVEYARDED", "CEILING_ABORT", "INCONCLUSIVE"]
VALID_VERDICTS = frozenset({"PROMOTE", "REJECT", "INCONCLUSIVE"})

__all__ = [
    # Anytime scientist exports
    "VerdictType",
    "AnytimeConfig",
    "BettingEProcess",
    "StoppedEBHController",
    "ScientistCycleReceipt",
    "AnytimeScientist",
    "_run_self_test",
    "_require_finite_float",
    # Experiment scientist exports
    "VALID_VERDICTS",
    "PreRegisteredHypothesis",
    "ExperimentReceipt",
    "ExperimentScientist",
    "_load_benchmark_input",
    "_default_score",
    "evaluate_policy_gate_experiment",
    # Unified CLI
    "main",
]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _utc_now_iso_sec() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _require_finite_float(value: Any, *, field_name: str = "value") -> float:
    """Strict numeric validation: NEVER coerce None/null/bool/NaN/Inf to 0.0."""
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"invalid_{field_name}: expected finite number, got {value!r}")
    f = float(value)
    if not math.isfinite(f):
        raise ValueError(f"non_finite_{field_name}: {value!r}")
    return f


def _canonical_sha256(payload: Mapping[str, Any], *, ensure_ascii: bool = False) -> str:
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=ensure_ascii,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _emit_rsi_decision_effect(
    *,
    action: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    provenance: str = "live_execution",
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
    activation_mechanism: str | None = None,
) -> dict[str, Any] | None:
    try:
        from ._io import is_rsi_telemetry_suppressed

        if is_rsi_telemetry_suppressed():
            return None
    except Exception:
        pass
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.rsi.experiment"
    surface = "stop"
    event = "rsi.experiment.hypothesis_evaluated"
    consumer_id = "fractalpus.rsi.loop_and_lineage_consumer"
    eff_ops: Path | str | None = (
        ops_dir if ops_dir is not None else os.environ.get("FRACTALPUS_OPS_DIR")
    )
    if not eff_ops:
        return None
    eff = bool(effective)
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism or f"rsi.experiment.{action}",
        "surface": surface,
        "event": event,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if eff else "INVOKED",
        "provenance": provenance,
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": eff,
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"rsi:{surface}:{event}",
            invoked=True,
            effective=eff,
            provenance=provenance,
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Anytime-valid sequential scientist (formerly fractalpus.anytime_scientist)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AnytimeConfig:
    """Frozen configuration for AnytimeScientist."""

    alpha: float = 0.05
    fdr_alpha: float = 0.05
    min_ess: float = 30.0
    max_clipping_rate: float = 0.25
    ceiling_window: int = 12
    max_steps: int = 200
    ons_eta: float = 0.5
    value_bounds: tuple[float, float] = (-20.0, 20.0)

    def __post_init__(self) -> None:
        alpha = _require_finite_float(self.alpha, field_name="alpha")
        if not (0.0 < alpha < 1.0):
            raise ValueError(f"alpha must be in (0, 1), got {self.alpha}")
        fdr_alpha = _require_finite_float(self.fdr_alpha, field_name="fdr_alpha")
        if not (0.0 < fdr_alpha < 1.0):
            raise ValueError(f"fdr_alpha must be in (0, 1), got {self.fdr_alpha}")
        min_ess = _require_finite_float(self.min_ess, field_name="min_ess")
        if min_ess < 0.0:
            raise ValueError(f"min_ess must be >= 0, got {self.min_ess}")
        max_clipping_rate = _require_finite_float(self.max_clipping_rate, field_name="max_clipping_rate")
        if not (0.0 <= max_clipping_rate <= 1.0):
            raise ValueError(f"max_clipping_rate must be in [0, 1], got {self.max_clipping_rate}")
        if isinstance(self.ceiling_window, bool) or not isinstance(self.ceiling_window, int) or self.ceiling_window < 1:
            raise ValueError(f"ceiling_window must be an int >= 1, got {self.ceiling_window!r}")
        if isinstance(self.max_steps, bool) or not isinstance(self.max_steps, int) or self.max_steps < 1:
            raise ValueError(f"max_steps must be an int >= 1, got {self.max_steps!r}")
        ons_eta = _require_finite_float(self.ons_eta, field_name="ons_eta")
        if ons_eta <= 0.0:
            raise ValueError(f"ons_eta must be > 0, got {self.ons_eta}")
        if (
            isinstance(self.value_bounds, (str, bytes))
            or not isinstance(self.value_bounds, Sequence)
            or len(self.value_bounds) != 2
        ):
            raise ValueError(f"value_bounds must be a 2-item sequence of finite floats, got {self.value_bounds!r}")
        low = _require_finite_float(self.value_bounds[0], field_name="value_bounds[0]")
        high = _require_finite_float(self.value_bounds[1], field_name="value_bounds[1]")
        if not (low < high):
            raise ValueError(f"value_bounds must be finite with low < high, got {self.value_bounds}")


class BettingEProcess:
    """Non-negative betting e-process with predictable ONS bets.

    Under H0: E[X_t | F_{t-1}] = mu0 with X_t in [low, high],
    W_t = prod_{i=1}^t (1 + lambda_i * (X_i - mu0)) >= 0 is a non-negative
    martingale starting at W_0 = 1.0, satisfying Ville's inequality:
    P_{H0}(exists t: W_t >= 1/alpha) <= alpha.
    """

    def __init__(
        self,
        mu0: float = 0.0,
        bounds: tuple[float, float] = (-1.0, 1.0),
        eta: float = 0.5,
    ) -> None:
        low = _require_finite_float(bounds[0], field_name="bounds_low")
        high = _require_finite_float(bounds[1], field_name="bounds_high")
        if low >= high:
            raise ValueError(f"bounds must satisfy low < high, got {bounds}")
        mu0_f = _require_finite_float(mu0, field_name="mu0")
        if not (low <= mu0_f <= high):
            raise ValueError(f"mu0={mu0_f} must lie within bounds=[{low}, {high}]")
        eta_f = _require_finite_float(eta, field_name="eta")
        if eta_f <= 0.0:
            raise ValueError(f"eta must be > 0, got {eta_f}")

        self.mu0: float = mu0_f
        self.bounds: tuple[float, float] = (low, high)
        self.eta: float = eta_f
        self._wealth: float = 1.0
        self._lambda: float = 0.0
        self._ons_grad_sq_sum: float = 1.0
        self._history: list[float] = []

        span = high - low
        self._lam_min: float = (-0.99 / (high - mu0_f)) if high > mu0_f else (-0.99 / span)
        self._lam_max: float = (0.99 / (mu0_f - low)) if low < mu0_f else (0.99 / span)
        if high == mu0_f:
            self._lam_max = 0.0
        if low == mu0_f:
            self._lam_min = 0.0

    @property
    def e_value(self) -> float:
        return self._wealth

    @property
    def steps(self) -> int:
        return len(self._history)

    def _clip_lambda(self, lam: float) -> float:
        return max(self._lam_min, min(self._lam_max, lam))

    def step(self, x_t: float) -> float:
        """Observe x_t, update wealth using predictable lambda_t, then update ONS."""
        x = _require_finite_float(x_t, field_name="x_t")
        low, high = self.bounds
        x_clamped = max(low, min(high, x))

        diff = x_clamped - self.mu0
        multiplier = 1.0 + self._lambda * diff
        if multiplier <= 0.0:
            multiplier = 1e-12
        self._wealth = max(0.0, self._wealth * multiplier)
        self._history.append(x_clamped)

        grad = diff / multiplier
        self._ons_grad_sq_sum += grad * grad
        next_lam = self._lambda + (self.eta * grad) / self._ons_grad_sq_sum
        self._lambda = self._clip_lambda(next_lam)
        return self._wealth

    def _replay_wealth(self, mu: float) -> float:
        """Replay the exact ONS betting e-process for candidate mean mu."""
        low, high = self.bounds
        span = high - low
        lam_min = (-0.99 / (high - mu)) if high > mu else (-0.99 / span)
        lam_max = (0.99 / (mu - low)) if low < mu else (0.99 / span)
        if high == mu:
            lam_max = 0.0
        if low == mu:
            lam_min = 0.0

        wealth = 1.0
        lam = 0.0
        grad_sq_sum = 1.0
        for x in self._history:
            diff = x - mu
            mult = 1.0 + lam * diff
            if mult <= 0.0:
                mult = 1e-12
            wealth = max(0.0, wealth * mult)
            grad = diff / mult
            grad_sq_sum += grad * grad
            lam = max(lam_min, min(lam_max, lam + (self.eta * grad) / grad_sq_sum))
        return wealth

    def confidence_sequence(self, alpha: float = 0.05) -> tuple[float, float]:
        """Return anytime-valid (cs_low, cs_high) by inverting W_t(mu) < 1/alpha."""
        alpha_f = _require_finite_float(alpha, field_name="alpha")
        if not (0.0 < alpha_f < 1.0):
            raise ValueError(f"alpha must be in (0, 1), got {alpha_f}")
        low, high = self.bounds
        if not self._history:
            return (low, high)

        threshold = 1.0 / alpha_f
        grid_n = 101
        step_size = (high - low) / (grid_n - 1)
        accepted: list[float] = []
        for i in range(grid_n):
            mu = low + i * step_size
            if self._replay_wealth(mu) < threshold:
                accepted.append(mu)

        if not accepted:
            mean_x = sum(self._history) / len(self._history)
            clamped_mean = max(low, min(high, mean_x))
            return (clamped_mean, clamped_mean)

        cs_low = accepted[0]
        if cs_low > low:
            lo_b, hi_b = max(low, cs_low - step_size), cs_low
            for _ in range(20):
                mid = 0.5 * (lo_b + hi_b)
                if self._replay_wealth(mid) < threshold:
                    hi_b = mid
                else:
                    lo_b = mid
            cs_low = hi_b

        cs_high = accepted[-1]
        if cs_high < high:
            lo_b, hi_b = cs_high, min(high, cs_high + step_size)
            for _ in range(20):
                mid = 0.5 * (lo_b + hi_b)
                if self._replay_wealth(mid) < threshold:
                    lo_b = mid
                else:
                    hi_b = mid
            cs_high = lo_b

        return (cs_low, cs_high)


class StoppedEBHController:
    """Causal-filtration-safe stopped e-BH multiple-testing controller."""

    def __init__(self) -> None:
        self._arms: dict[str, BettingEProcess] = {}

    def register_arm(self, hypothesis_id: str, process: BettingEProcess) -> None:
        if not isinstance(hypothesis_id, str) or not hypothesis_id.strip():
            raise ValueError("hypothesis_id must be a non-empty string")
        self._arms[hypothesis_id] = process

    def select_discoveries(self, fdr_alpha: float = 0.05) -> list[str]:
        alpha_f = _require_finite_float(fdr_alpha, field_name="fdr_alpha")
        if not (0.0 < alpha_f < 1.0):
            raise ValueError(f"fdr_alpha must be in (0, 1), got {alpha_f}")
        m = len(self._arms)
        if m == 0:
            return []

        ranked = sorted(
            ((hid, proc.e_value) for hid, proc in self._arms.items()),
            key=lambda item: item[1],
            reverse=True,
        )
        best_k = 0
        for idx, (_, e_val) in enumerate(ranked, start=1):
            if e_val >= (m / (alpha_f * idx)):
                best_k = idx
        return [hid for hid, _ in ranked[:best_k]]


@dataclass(frozen=True)
class ScientistCycleReceipt:
    """Audit receipt for a single AnytimeScientist hypothesis cycle."""

    hypothesis_id: str
    verdict: VerdictType
    steps_executed: int
    e_value: float
    cs_low: float
    cs_high: float
    ess: float
    clipping_rate: float
    graveyard_entry_id: str | None = None
    promotion_artifact_id: str | None = None
    reason: str = ""
    provenance_sha256: str = ""


class AnytimeScientist:
    """Orchestrates DR-OPE pre-screening, anytime betting e-processes,
    early regression/ceiling aborts, stopped e-BH FDR control, and
    promotion/graveyarding.
    """

    def __init__(
        self,
        config: AnytimeConfig | None = None,
        state_dir: str | Path | None = None,
    ) -> None:
        self.config = config or AnytimeConfig()
        self.state_dir = Path(state_dir) if state_dir is not None else None
        self.ebh = StoppedEBHController()

    @staticmethod
    def _validate_traces_strict(logged_traces: Sequence[LoggedTrace | Mapping[str, Any]]) -> None:
        from fractalpus.causal_replay import LoggedTrace as _LoggedTrace

        for idx, raw in enumerate(logged_traces):
            if isinstance(raw, _LoggedTrace):
                _require_finite_float(raw.reward, field_name=f"trace[{idx}].reward")
                _require_finite_float(raw.propensity, field_name=f"trace[{idx}].propensity")
            elif isinstance(raw, Mapping):
                if "reward" not in raw:
                    raise ValueError(f"trace[{idx}] missing required 'reward'")
                _require_finite_float(raw["reward"], field_name=f"trace[{idx}].reward")
                if "propensity" in raw:
                    _require_finite_float(raw["propensity"], field_name=f"trace[{idx}].propensity")
            else:
                raise ValueError(f"trace[{idx}] must be LoggedTrace or Mapping")

    def prescreen_dr_ope(
        self,
        logged_traces: Sequence[LoggedTrace | dict[str, Any]],
        target_policy: Callable[[dict[str, Any]], str] | Mapping[str, str],
        propensity_fn: Callable[[dict[str, Any], str], float] | None = None,
        outcome_model: Callable[[dict[str, Any], str], float] | None = None,
    ) -> tuple[list[float], float, float]:
        """Run strict DR-OPE pre-screen, returning (dr_terms, ess, clipping_rate)."""
        from fractalpus.causal_replay import DoublyRobustOPE

        self._validate_traces_strict(logged_traces)
        ope_res = DoublyRobustOPE.evaluate_counterfactual_policy(
            logged_traces=logged_traces,
            target_policy=target_policy,
            propensity_fn=propensity_fn,
            outcome_model=outcome_model,
            min_ess=self.config.min_ess,
            alpha=self.config.alpha,
        )
        dr_terms = DoublyRobustOPE.compute_dr_terms(
            logged_traces=logged_traces,
            target_policy=target_policy,
            propensity_fn=propensity_fn,
            outcome_model=outcome_model,
        )
        for idx, term in enumerate(dr_terms):
            _require_finite_float(term, field_name=f"dr_term[{idx}]")
        return dr_terms, ope_res.ess, ope_res.clipping_rate

    def prescreen_mutation_candidates(
        self,
        candidates: Sequence[Any],
        logged_traces: Sequence[LoggedTrace | Mapping[str, Any]],
        baseline_policy: Callable[[dict[str, Any]], str] | Mapping[str, str],
    ) -> list[dict[str, Any]]:
        """Pre-screen candidate mutations against logged traces and a baseline policy
        using DR-OPE paired deltas and an anytime-valid BettingEProcess.
        """
        if not candidates:
            return []

        if not logged_traces:
            results: list[dict[str, Any]] = []
            for idx, cand in enumerate(candidates):
                cand_id = self._extract_candidate_id(cand, idx)
                results.append(
                    {
                        "candidate_id": cand_id,
                        "passed": False,
                        "status": "REJECT",
                        "verdict": "INCONCLUSIVE",
                        "e_value": 1.0,
                        "estimated_value": None,
                        "baseline_value": None,
                        "estimated_delta": None,
                        "cs_low": self.config.value_bounds[0],
                        "cs_high": self.config.value_bounds[1],
                        "ess": 0.0,
                        "clipping_rate": 0.0,
                        "reason": "empty_logged_traces",
                    }
                )
            return results

        base_terms, base_ess, base_clip = self.prescreen_dr_ope(
            logged_traces=logged_traces,
            target_policy=baseline_policy,
        )
        baseline_value = sum(base_terms) / len(base_terms) if base_terms else 0.0
        threshold = 1.0 / self.config.alpha

        results = []
        for idx, cand in enumerate(candidates):
            cand_id = self._extract_candidate_id(cand, idx)
            target_policy = self._extract_candidate_policy(cand)
            if target_policy is None:
                results.append(
                    {
                        "candidate_id": cand_id,
                        "passed": False,
                        "status": "REJECT",
                        "verdict": "INCONCLUSIVE",
                        "e_value": 1.0,
                        "estimated_value": None,
                        "baseline_value": baseline_value,
                        "estimated_delta": None,
                        "cs_low": self.config.value_bounds[0],
                        "cs_high": self.config.value_bounds[1],
                        "ess": 0.0,
                        "clipping_rate": 0.0,
                        "reason": "missing_target_policy",
                    }
                )
                continue

            cand_terms, ess, clipping_rate = self.prescreen_dr_ope(
                logged_traces=logged_traces,
                target_policy=target_policy,
            )
            deltas = [c - b for c, b in zip(cand_terms, base_terms)]
            estimated_value = sum(cand_terms) / len(cand_terms) if cand_terms else 0.0
            estimated_delta = sum(deltas) / len(deltas) if deltas else 0.0

            proc = BettingEProcess(
                mu0=0.0,
                bounds=self.config.value_bounds,
                eta=self.config.ons_eta,
            )
            for d_t in deltas:
                proc.step(d_t)
            e_value = proc.e_value
            cs_low, cs_high = proc.confidence_sequence(alpha=self.config.alpha)

            if (
                ess < self.config.min_ess
                or base_ess < self.config.min_ess
                or clipping_rate > self.config.max_clipping_rate
                or base_clip > self.config.max_clipping_rate
            ):
                passed = False
                status = "REJECT"
                verdict: VerdictType = "INCONCLUSIVE"
                reason = "ope_prescreen_failed"
            elif cs_high < 0.0:
                passed = False
                status = "REJECT"
                verdict = "GRAVEYARDED"
                reason = "negative_delta_cs"
            elif e_value >= threshold and cs_low > 0.0:
                passed = True
                status = "PASS"
                verdict = "CONFIRMED"
                reason = "ville_threshold_crossed"
            else:
                passed = False
                status = "REJECT"
                verdict = "INCONCLUSIVE"
                reason = "insufficient_evidence"

            results.append(
                {
                    "candidate_id": cand_id,
                    "passed": passed,
                    "status": status,
                    "verdict": verdict,
                    "e_value": e_value,
                    "estimated_value": estimated_value,
                    "baseline_value": baseline_value,
                    "estimated_delta": estimated_delta,
                    "cs_low": cs_low,
                    "cs_high": cs_high,
                    "ess": ess,
                    "clipping_rate": clipping_rate,
                    "reason": reason,
                }
            )
        return results

    @staticmethod
    def _extract_candidate_id(candidate: Any, index: int) -> str:
        if isinstance(candidate, Mapping):
            for key in ("candidate_id", "id", "proposal_id", "name"):
                val = candidate.get(key)
                if isinstance(val, str) and val.strip():
                    return val
        else:
            for attr in ("candidate_id", "id", "proposal_id", "name"):
                val = getattr(candidate, attr, None)
                if isinstance(val, str) and val.strip():
                    return val
        return f"candidate-{index}"

    @staticmethod
    def _extract_candidate_policy(
        candidate: Any,
    ) -> Callable[[dict[str, Any]], str] | Mapping[str, str] | None:
        if isinstance(candidate, Mapping):
            for key in ("target_policy", "policy"):
                val = candidate.get(key)
                if callable(val) or isinstance(val, Mapping):
                    return val
        elif callable(candidate):
            return candidate
        else:
            for attr in ("target_policy", "policy"):
                val = getattr(candidate, attr, None)
                if callable(val) or isinstance(val, Mapping):
                    return val
        return None

    def _is_ceiling_saturated(self, window: Sequence[float]) -> bool:
        if len(window) < self.config.ceiling_window:
            return False
        tail = window[-self.config.ceiling_window :]
        high = self.config.value_bounds[1]
        mean_val = sum(tail) / len(tail)
        var_val = sum((x - mean_val) ** 2 for x in tail) / len(tail)
        return var_val <= 1e-12 and abs(mean_val - high) <= 1e-9

    def evaluate_stream(
        self,
        hypothesis_id: str,
        observations: Sequence[float],
        *,
        ess: float = 100.0,
        clipping_rate: float = 0.0,
        proposal: MutationProposal | Mapping[str, Any] | None = None,
        trial_receipt: ShadowTrialReceipt | None = None,
        dry_run: bool = True,
        holdout_receipt: Any = None,
        holdout_pack_path: Path | str | None = None,
    ) -> ScientistCycleReceipt:
        """Stream observations through BettingEProcess with early abort & MEL-OPE CS."""
        ess_f = _require_finite_float(ess, field_name="ess")
        if ess_f < 0.0:
            raise ValueError(f"ess must be >= 0.0, got {ess!r}")
        clip_f = _require_finite_float(clipping_rate, field_name="clipping_rate")
        if not (0.0 <= clip_f <= 1.0):
            raise ValueError(f"clipping_rate must be in [0.0, 1.0], got {clipping_rate!r}")
        ess = ess_f
        clipping_rate = clip_f

        proc = BettingEProcess(
            mu0=0.0,
            bounds=self.config.value_bounds,
            eta=self.config.ons_eta,
        )
        self.ebh.register_arm(hypothesis_id, proc)

        if ess < self.config.min_ess or clipping_rate > self.config.max_clipping_rate:
            cs_low, cs_high = self.config.value_bounds
            payload = {
                "hypothesis_id": hypothesis_id,
                "verdict": "INCONCLUSIVE",
                "ess": ess,
                "clipping_rate": clipping_rate,
            }
            receipt = ScientistCycleReceipt(
                hypothesis_id=hypothesis_id,
                verdict="INCONCLUSIVE",
                steps_executed=0,
                e_value=proc.e_value,
                cs_low=cs_low,
                cs_high=cs_high,
                ess=ess,
                clipping_rate=clipping_rate,
                reason="ope_prescreen_failed",
                provenance_sha256=_canonical_sha256(payload),
            )
            if not dry_run or os.environ.get("FRACTALPUS_OPS_DIR"):
                _emit_rsi_decision_effect(
                    action="evaluate_stream",
                    before="pending",
                    after=f"{receipt.verdict}:e={receipt.e_value:.4f}",
                    receipt_id=receipt.provenance_sha256[:16] or hypothesis_id,
                    effective=False,
                    crashed=False,
                    provenance="dry_run" if dry_run else "live_execution",
                    ops_dir=self.state_dir.parent if self.state_dir is not None else None,
                    detail={
                        "hypothesis_id": hypothesis_id,
                        "verdict": receipt.verdict,
                        "reason": receipt.reason,
                        "steps_executed": 0,
                        "ess": ess,
                        "clipping_rate": clipping_rate,
                        "dry_run": dry_run,
                    },
                )
            return receipt

        verdict: VerdictType = "INCONCLUSIVE"
        reason = "max_steps_reached"
        seen: list[float] = []
        max_steps = min(self.config.max_steps, len(observations))
        threshold = 1.0 / self.config.alpha

        for step_idx in range(max_steps):
            x_t = _require_finite_float(observations[step_idx], field_name=f"observations[{step_idx}]")
            seen.append(x_t)
            proc.step(x_t)

            if self._is_ceiling_saturated(seen):
                verdict = "CEILING_ABORT"
                reason = "ceiling_saturated"
                break

            cs_low, cs_high = proc.confidence_sequence(alpha=self.config.alpha)
            if cs_high < 0.0:
                verdict = "GRAVEYARDED"
                reason = "early_regression_cs_negative"
                break
            if proc.e_value >= threshold and cs_low > 0.0:
                verdict = "CONFIRMED"
                reason = "ville_threshold_crossed"
                break
        else:
            cs_low, cs_high = proc.confidence_sequence(alpha=self.config.alpha)

        if verdict == "INCONCLUSIVE":
            cs_low, cs_high = proc.confidence_sequence(alpha=self.config.alpha)
            if proc.e_value >= threshold and cs_low > 0.0:
                verdict = "CONFIRMED"
                reason = "ville_threshold_crossed"

        graveyard_entry_id: str | None = None
        promotion_artifact_id: str | None = None

        if verdict == "GRAVEYARDED" and self.state_dir is not None and proposal is not None:
            ledger = _load_lineage_symbol("NegativeResultLedger")(self.state_dir)
            prop_id = proposal["proposal_id"] if isinstance(proposal, Mapping) else proposal.proposal_id
            prop_digest = (
                proposal.get("proposal_digest", "")
                if isinstance(proposal, Mapping)
                else proposal.proposal_digest
            )
            entry = ledger.record_negative(
                proposal_id=str(prop_id),
                proposal_digest=str(prop_digest),
                reasons=[reason],
                metadata={"hypothesis_id": hypothesis_id, "e_value": proc.e_value},
            )
            graveyard_entry_id = str(entry.get("timestamp_utc", _utc_now_iso()))
        elif (
            verdict == "CONFIRMED"
            and self.state_dir is not None
            and proposal is not None
            and trial_receipt is not None
        ):
            artifact = _load_lineage_symbol("promote_winner")(
                self.state_dir,
                proposal,
                trial_receipt,
                dry_run=dry_run,
                holdout_receipt=holdout_receipt,
                holdout_pack_path=holdout_pack_path,
            )
            promotion_artifact_id = artifact.promotion_id

        payload = {
            "hypothesis_id": hypothesis_id,
            "verdict": verdict,
            "steps_executed": proc.steps,
            "e_value": round(proc.e_value, 12),
            "cs_low": round(cs_low, 12),
            "cs_high": round(cs_high, 12),
            "ess": ess,
            "clipping_rate": clipping_rate,
            "reason": reason,
        }
        receipt = ScientistCycleReceipt(
            hypothesis_id=hypothesis_id,
            verdict=verdict,
            steps_executed=proc.steps,
            e_value=proc.e_value,
            cs_low=cs_low,
            cs_high=cs_high,
            ess=ess,
            clipping_rate=clipping_rate,
            graveyard_entry_id=graveyard_entry_id,
            promotion_artifact_id=promotion_artifact_id,
            reason=reason,
            provenance_sha256=_canonical_sha256(payload),
        )
        if not dry_run or os.environ.get("FRACTALPUS_OPS_DIR"):
            effective = (
                not dry_run
                and math.isfinite(receipt.e_value)
                and receipt.verdict in {"CONFIRMED", "GRAVEYARDED", "CEILING_ABORT"}
            )
            _emit_rsi_decision_effect(
                action="evaluate_stream",
                before="pending",
                after=f"{receipt.verdict}:e={receipt.e_value:.4f}",
                receipt_id=receipt.provenance_sha256[:16] or hypothesis_id,
                effective=effective,
                crashed=False,
                provenance="dry_run" if dry_run else "live_execution",
                ops_dir=self.state_dir.parent if self.state_dir is not None else None,
                detail={
                    "hypothesis_id": hypothesis_id,
                    "verdict": receipt.verdict,
                    "reason": receipt.reason,
                    "steps_executed": receipt.steps_executed,
                    "ess": ess,
                    "clipping_rate": clipping_rate,
                    "dry_run": dry_run,
                },
            )
        return receipt


def _run_self_test() -> int:
    cfg = AnytimeConfig(alpha=0.05, ceiling_window=10, value_bounds=(-1.0, 1.0))
    sci = AnytimeScientist(config=cfg)

    pos_receipt = sci.evaluate_stream("hyp-pos", [0.4] * 60, ess=80.0, clipping_rate=0.05)
    assert pos_receipt.verdict == "CONFIRMED", f"expected CONFIRMED, got {pos_receipt}"
    assert pos_receipt.e_value >= 20.0

    neg_receipt = sci.evaluate_stream("hyp-neg", [-0.6] * 100, ess=80.0, clipping_rate=0.05)
    assert neg_receipt.verdict == "GRAVEYARDED", f"expected GRAVEYARDED, got {neg_receipt}"
    assert neg_receipt.steps_executed < 50

    ceil_sci = AnytimeScientist(
        config=AnytimeConfig(alpha=0.05, ceiling_window=5, value_bounds=(-1.0, 1.0))
    )
    ceil_receipt = ceil_sci.evaluate_stream("hyp-ceil", [1.0] * 30, ess=80.0, clipping_rate=0.05)
    assert ceil_receipt.verdict == "CEILING_ABORT", f"expected CEILING_ABORT, got {ceil_receipt}"
    assert ceil_receipt.steps_executed == 5

    discoveries = sci.ebh.select_discoveries(fdr_alpha=0.05)
    assert "hyp-pos" in discoveries

    print("anytime_scientist self-test PASSED")
    return 0


# ---------------------------------------------------------------------------
# Pre-registered paired blind experiment scientist
# (formerly fractalpus.experiment_scientist)
# ---------------------------------------------------------------------------


def _default_score(item: Any) -> float:
    """Compute a deterministic higher-is-better score for a trace record, mapping, or number."""
    if isinstance(item, bool):
        raise ValueError(f"invalid_score: expected finite number, got {item!r}")
    if isinstance(item, (int, float)):
        return _require_finite_float(item, field_name="score")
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
        if "score" in item:
            return _require_finite_float(item["score"], field_name="score")
        score = 0.0
        if bool(item.get("pr_merged", False)):
            score += 100.0
        if str(item.get("status", "")).lower() in {"completed", "success", "passed", "ok"}:
            score += 20.0
        score += _require_finite_float(item.get("ci_passed", 0), field_name="ci_passed") * 10.0
        score -= _require_finite_float(item.get("ci_failed", 0), field_name="ci_failed") * 10.0
        score -= _require_finite_float(item.get("retry_count", 0), field_name="retry_count") * 2.0
        score -= _require_finite_float(item.get("compactions", 0), field_name="compactions") * 1.0
        score -= _require_finite_float(item.get("stall_seconds", 0.0), field_name="stall_seconds") * 0.1
        return _require_finite_float(score, field_name="score")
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
    pre_registered_utc: str = field(default_factory=_utc_now_iso_sec)
    hypothesis_hash: str = ""
    sanitized: bool = True

    def __post_init__(self) -> None:
        if self.sanitized is not True:
            raise ValueError("PreRegisteredHypothesis.sanitized must be True")
        alpha = _require_finite_float(self.alpha, field_name="alpha")
        if not (0.0 < alpha < 1.0):
            raise ValueError(f"alpha must be in (0, 1), got {self.alpha!r}")
        p1 = _require_finite_float(self.p1, field_name="p1")
        if not (0.5 < p1 < 1.0):
            raise ValueError(f"p1 must be in (0.5, 1), got {self.p1!r}")
        if isinstance(self.seed, bool) or not isinstance(self.seed, int):
            raise ValueError(f"seed must be an int (not bool), got {self.seed!r}")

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
        return _canonical_sha256(self._hash_payload(), ensure_ascii=True)

    def to_dict(self) -> dict[str, Any]:
        payload = self._hash_payload()
        payload["hypothesis_hash"] = self.hypothesis_hash
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PreRegisteredHypothesis:
        if not isinstance(data, Mapping):
            raise ValueError(f"PreRegisteredHypothesis.from_dict expects Mapping, got {type(data).__name__}")
        if data.get("sanitized", True) is not True:
            raise ValueError("PreRegisteredHypothesis.sanitized must be True")
        return cls(
            hypothesis_id=str(data["hypothesis_id"]),
            title=str(data["title"]),
            null_hypothesis=str(data["null_hypothesis"]),
            alternative_hypothesis=str(data["alternative_hypothesis"]),
            alpha=data.get("alpha", 0.05),
            p1=data.get("p1", 0.75),
            seed=data.get("seed", 42),
            pre_registered_utc=str(data.get("pre_registered_utc", _utc_now_iso_sec())),
            hypothesis_hash=str(data.get("hypothesis_hash", "")),
            sanitized=True,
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
        if isinstance(self.seed, bool) or not isinstance(self.seed, int):
            raise ValueError(f"seed must be an int (not bool), got {self.seed!r}")
        for name in ("num_pairs", "wins", "losses", "ties"):
            val = getattr(self, name)
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                raise ValueError(f"{name} must be a non-negative int (not bool), got {val!r}")
        if self.wins + self.losses + self.ties != self.num_pairs:
            raise ValueError(
                f"wins + losses + ties ({self.wins + self.losses + self.ties}) != num_pairs ({self.num_pairs})"
            )
        if self.verdict == "PROMOTE" and self.num_pairs == 0:
            raise ValueError("verdict cannot be PROMOTE when num_pairs == 0")
        _require_finite_float(self.final_e_value, field_name="final_e_value")
        _require_finite_float(self.demotion_e_value, field_name="demotion_e_value")
        _require_finite_float(self.p_anytime, field_name="p_anytime")
        _require_finite_float(self.effect_size, field_name="effect_size")
        if isinstance(self.ci_95, (str, bytes)) or not isinstance(self.ci_95, Sequence) or len(self.ci_95) != 2:
            raise ValueError(f"ci_95 must be a 2-item sequence, got {self.ci_95!r}")
        _require_finite_float(self.ci_95[0], field_name="ci_95[0]")
        _require_finite_float(self.ci_95[1], field_name="ci_95[1]")
        if isinstance(self.betting_martingale_trajectory, (str, bytes)) or not isinstance(
            self.betting_martingale_trajectory, Sequence
        ):
            raise ValueError("betting_martingale_trajectory must be a sequence")
        for idx, item in enumerate(self.betting_martingale_trajectory):
            _require_finite_float(item, field_name=f"betting_martingale_trajectory[{idx}]")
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
        return _canonical_sha256(self._provenance_payload(), ensure_ascii=True)

    def to_dict(self) -> dict[str, Any]:
        payload = self._provenance_payload()
        payload["provenance_sha256"] = self.provenance_sha256
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ExperimentReceipt:
        if not isinstance(data, Mapping):
            raise ValueError(f"ExperimentReceipt.from_dict expects Mapping, got {type(data).__name__}")
        ci_raw = data.get("ci_95", (0.0, 1.0))
        if isinstance(ci_raw, (str, bytes)) or not isinstance(ci_raw, Sequence) or len(ci_raw) != 2:
            raise ValueError(f"ci_95 must be a 2-item sequence, got {ci_raw!r}")
        traj_raw = data.get("betting_martingale_trajectory", ())
        if isinstance(traj_raw, (str, bytes)) or not isinstance(traj_raw, Sequence):
            raise ValueError(f"betting_martingale_trajectory must be a sequence, got {traj_raw!r}")
        sanitized = data.get("sanitized", True)
        if sanitized is not True:
            raise ValueError("ExperimentReceipt.sanitized must be True")
        return cls(
            hypothesis_id=str(data["hypothesis_id"]),
            hypothesis_hash=str(data["hypothesis_hash"]),
            pre_registered_utc=str(data["pre_registered_utc"]),
            evaluated_utc=str(data["evaluated_utc"]),
            seed=data["seed"],
            num_pairs=data["num_pairs"],
            wins=data["wins"],
            losses=data["losses"],
            ties=data["ties"],
            betting_martingale_trajectory=tuple(traj_raw),
            final_e_value=data["final_e_value"],
            demotion_e_value=data["demotion_e_value"],
            p_anytime=data["p_anytime"],
            effect_size=data["effect_size"],
            ci_95=(ci_raw[0], ci_raw[1]),
            verdict=str(data["verdict"]),
            provenance_sha256=str(data.get("provenance_sha256", "")),
            sanitized=sanitized,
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
            pre_registered_utc=pre_registered_utc or _utc_now_iso_sec(),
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
        arena: Any,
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
        arena: Any | None = None,
        suite_id: str | None = None,
    ) -> ExperimentReceipt:
        """Run deterministic paired randomized blind evaluation and return an ExperimentReceipt."""
        from fractalpus.eval_firewall import SymmetricEProcess
        from fractalpus.evolve_calibration import evaluate_paired_eprocess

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
                first_score = _require_finite_float(score_fn(cand_item), field_name="cand_score")
                second_score = _require_finite_float(score_fn(base_item), field_name="base_score")
                cand_score, base_score = first_score, second_score
            else:
                first_score = _require_finite_float(score_fn(base_item), field_name="base_score")
                second_score = _require_finite_float(score_fn(cand_item), field_name="cand_score")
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

        receipt = ExperimentReceipt(
            hypothesis_id=hypothesis.hypothesis_id,
            hypothesis_hash=hypothesis.hypothesis_hash,
            pre_registered_utc=hypothesis.pre_registered_utc,
            evaluated_utc=evaluated_utc or _utc_now_iso_sec(),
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
        effective = math.isfinite(receipt.final_e_value) and receipt.verdict in {
            "PROMOTE",
            "REJECT",
        }
        _emit_rsi_decision_effect(
            action="evaluate_paired_blind",
            before=f"hypothesis:{receipt.hypothesis_hash[:12]}",
            after=f"{receipt.verdict}:e={receipt.final_e_value:.4f}:n={receipt.num_pairs}",
            receipt_id=receipt.provenance_sha256[:16] or receipt.hypothesis_id,
            effective=effective,
            crashed=False,
            ops_dir=self.state_dir.parent if self.state_dir is not None else None,
            detail={
                "hypothesis_id": receipt.hypothesis_id,
                "verdict": receipt.verdict,
                "num_pairs": receipt.num_pairs,
                "wins": receipt.wins,
                "losses": receipt.losses,
                "ties": receipt.ties,
                "ceiling_saturated": ceiling_saturated,
            },
        )
        return receipt

    @staticmethod
    def emit_receipt(receipt: ExperimentReceipt, output_path: Path | str) -> Path:
        """Write a sanitized ExperimentReceipt to JSON."""
        path = Path(output_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(receipt.to_dict(), indent=2, sort_keys=True, allow_nan=False) + "\n",
            encoding="utf-8",
        )
        return path

    def verify_reproducibility(
        self,
        hypothesis: PreRegisteredHypothesis | Mapping[str, Any],
        baseline: TraceBundle | Sequence[Any],
        candidate: TraceBundle | Sequence[Any],
        expected_receipt: ExperimentReceipt | Mapping[str, Any],
        **kwargs: Any,
    ) -> Any:
        """Verify deterministic replay and SHA-384 receipt binding."""
        from fractalpus.rsi.experiment_repro_verifier import verify_experiment_reproducibility

        return verify_experiment_reproducibility(
            hypothesis,
            baseline,
            candidate,
            expected_receipt,
            **kwargs,
        )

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
        return _load_lineage_symbol("NegativeResultLedger")(target_dir)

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
        """Promote a winning mutation proposal via lineage/evolve_engine.promote_winner.

        When ``holdout_receipt`` is supplied and ``holdout_receipt.allowed`` is False,
        promotion is hard-blocked (and the deterministic receipt is written if
        ``holdout_receipt_path`` is provided).
        """
        from fractalpus.holdout_gate import emit_holdout_gate_receipt, verify_holdout_receipt

        if holdout_receipt is not None and not holdout_receipt.allowed:
            if holdout_receipt_path is not None:
                emit_holdout_gate_receipt(holdout_receipt, holdout_receipt_path)
            raise ValueError(
                f"Holdout promotion gate {holdout_receipt.action}: {', '.join(holdout_receipt.reasons)}"
            )
        if not dry_run or holdout_receipt is not None:
            prop_id = (
                proposal.get("proposal_id")
                if isinstance(proposal, Mapping)
                else getattr(proposal, "proposal_id", None)
            )
            prop_digest = (
                proposal.get("proposal_digest")
                if isinstance(proposal, Mapping)
                else getattr(proposal, "proposal_digest", None)
            )
            t_digest = (
                trial_receipt.get("trial_digest")
                if isinstance(trial_receipt, Mapping)
                else getattr(trial_receipt, "trial_digest", None)
            )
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
        return _load_lineage_symbol("promote_winner")(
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


def evaluate_policy_gate_experiment(
    *,
    before_metrics: Mapping[str, float],
    after_metrics: Mapping[str, float],
    min_improvement: float = 0.0,
    max_regression: float = 0.0,
    timed_out: bool = False,
    checks_failed: bool = False,
    higher_is_better: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Evaluate objective before/after metrics for a candidate policy/gate mutation.

    Enforces zero silent fallback: timeouts, failed checks, missing metrics, or
    non-finite values can never produce a ``PROMOTE`` verdict.
    """
    if not isinstance(before_metrics, Mapping) or not isinstance(after_metrics, Mapping):
        raise ValueError("before_metrics and after_metrics must be mappings")
    if timed_out:
        return {
            "verdict": "REJECT",
            "passed": False,
            "reason": "experiment_timed_out",
            "deltas": {},
        }
    if checks_failed:
        return {
            "verdict": "REJECT",
            "passed": False,
            "reason": "experiment_checks_failed",
            "deltas": {},
        }
    shared_keys = sorted(set(before_metrics.keys()) & set(after_metrics.keys()))
    if not shared_keys:
        return {
            "verdict": "INCONCLUSIVE",
            "passed": False,
            "reason": "no_shared_metrics",
            "deltas": {},
        }
    min_imp = _require_finite_float(min_improvement, field_name="min_improvement")
    max_reg = _require_finite_float(max_regression, field_name="max_regression")
    if max_reg < 0.0:
        raise ValueError(f"max_regression must be >= 0, got {max_regression!r}")

    higher_set = set(higher_is_better) if higher_is_better is not None else set(shared_keys)
    deltas: dict[str, float] = {}
    regressed: list[str] = []
    improved: list[str] = []
    for key in shared_keys:
        b = _require_finite_float(before_metrics[key], field_name=f"before_metrics[{key}]")
        a = _require_finite_float(after_metrics[key], field_name=f"after_metrics[{key}]")
        raw_delta = a - b
        signed_delta = raw_delta if key in higher_set else -raw_delta
        deltas[key] = round(signed_delta, 6)
        if signed_delta < -max_reg:
            regressed.append(key)
        elif signed_delta > min_imp:
            improved.append(key)

    if regressed:
        return {
            "verdict": "REJECT",
            "passed": False,
            "reason": f"metric_regression:{','.join(regressed)}",
            "deltas": deltas,
        }
    if improved:
        return {
            "verdict": "PROMOTE",
            "passed": True,
            "reason": f"metrics_improved:{','.join(improved)}",
            "deltas": deltas,
        }
    return {
        "verdict": "INCONCLUSIVE",
        "passed": False,
        "reason": "no_significant_improvement",
        "deltas": deltas,
    }


def _load_benchmark_input(path: Path) -> TraceBundle | list[Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict) and "records" in data and "bundle_id" in data:
        return TraceBundle.from_dict(data)
    if isinstance(data, list):
        return data
    raise ValueError(f"Unsupported benchmark JSON format in {path}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run anytime-valid self-test or pre-registered paired blind e-process evaluation."
    )
    parser.add_argument("--self-test", action="store_true", help="Run built-in AnytimeScientist self-test.")
    parser.add_argument("--baseline", type=Path, default=None, help="Path to baseline TraceBundle or JSON list.")
    parser.add_argument("--candidate", type=Path, default=None, help="Path to candidate TraceBundle or JSON list.")
    parser.add_argument("--output", type=Path, default=Path("experiment_receipt.json"), help="Output receipt JSON path.")
    parser.add_argument("--hypothesis-id", default="hyp-001", help="Pre-registered hypothesis ID.")
    parser.add_argument("--title", default="Paired Policy Evaluation", help="Hypothesis title.")
    parser.add_argument("--alpha", type=float, default=0.05, help="Significance level alpha.")
    parser.add_argument("--p1", type=float, default=0.75, help="Alternative win-rate p1.")
    parser.add_argument("--seed", type=int, default=42, help="Deterministic randomization seed.")
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.self_test:
        return _run_self_test()

    if args.baseline is None or args.candidate is None:
        print(
            "error: both --baseline and --candidate are required (synthetic fallback is disabled); "
            "pass --self-test to run built-in AnytimeScientist checks.",
            file=sys.stderr,
        )
        return 2

    baseline = _load_benchmark_input(args.baseline)
    candidate = _load_benchmark_input(args.candidate)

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

    receipt = scientist.evaluate_paired_blind(hypothesis, baseline, candidate)
    out_path = scientist.emit_receipt(receipt, args.output)
    print(json.dumps({"output": str(out_path), "verdict": receipt.verdict, "final_e_value": receipt.final_e_value}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
