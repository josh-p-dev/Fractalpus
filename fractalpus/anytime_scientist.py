"""Anytime-valid sequential experiment scientist with betting e-processes,
MEL-OPE confidence sequences, stopped e-BH FDR control, and causal DR-OPE pre-screening.

Pure Python 3.10+ standard library implementation (`python -I` compatible).
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import sys
from typing import Any, Callable, Literal, Mapping, Sequence

from fractalpus.causal_replay import DoublyRobustOPE, LoggedTrace
from fractalpus.evolve_engine import (
    MutationProposal,
    NegativeResultLedger,
    ShadowTrialReceipt,
    promote_winner,
)


VerdictType = Literal["CONFIRMED", "GRAVEYARDED", "CEILING_ABORT", "INCONCLUSIVE"]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _require_finite_float(value: Any, *, field_name: str = "value") -> float:
    """Strict numeric validation: NEVER coerce None/null/bool/NaN/Inf to 0.0."""
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"invalid_{field_name}: expected finite number, got {value!r}")
    f = float(value)
    if not math.isfinite(f):
        raise ValueError(f"non_finite_{field_name}: {value!r}")
    return f


def _canonical_sha256(payload: Mapping[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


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
        if not (0.0 < self.alpha < 1.0):
            raise ValueError(f"alpha must be in (0, 1), got {self.alpha}")
        if not (0.0 < self.fdr_alpha < 1.0):
            raise ValueError(f"fdr_alpha must be in (0, 1), got {self.fdr_alpha}")
        if self.min_ess < 0.0:
            raise ValueError(f"min_ess must be >= 0, got {self.min_ess}")
        if not (0.0 <= self.max_clipping_rate <= 1.0):
            raise ValueError(f"max_clipping_rate must be in [0, 1], got {self.max_clipping_rate}")
        if self.ceiling_window < 1:
            raise ValueError(f"ceiling_window must be >= 1, got {self.ceiling_window}")
        if self.max_steps < 1:
            raise ValueError(f"max_steps must be >= 1, got {self.max_steps}")
        if self.ons_eta <= 0.0:
            raise ValueError(f"ons_eta must be > 0, got {self.ons_eta}")
        low, high = self.value_bounds
        if not (math.isfinite(low) and math.isfinite(high) and low < high):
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

        # Strict betting domain: 1 + lambda * (x - mu0) > 0 for all x in [low, high].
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

        # ONS update on log-wealth gradient w.r.t. lambda (for F_t -> lambda_{t+1}).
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
        for idx, raw in enumerate(logged_traces):
            if isinstance(raw, LoggedTrace):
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
            return ScientistCycleReceipt(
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
            ledger = NegativeResultLedger(self.state_dir)
            prop_id = proposal["proposal_id"] if isinstance(proposal, Mapping) else proposal.proposal_id
            prop_digest = proposal.get("proposal_digest", "") if isinstance(proposal, Mapping) else proposal.proposal_digest
            entry = ledger.record_negative(
                proposal_id=str(prop_id),
                proposal_digest=str(prop_digest),
                reasons=[reason],
                metadata={"hypothesis_id": hypothesis_id, "e_value": proc.e_value},
            )
            graveyard_entry_id = str(entry.get("timestamp_utc", _utc_now_iso()))
        elif verdict == "CONFIRMED" and self.state_dir is not None and proposal is not None and trial_receipt is not None:
            artifact = promote_winner(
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
        return ScientistCycleReceipt(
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


def _run_self_test() -> int:
    cfg = AnytimeConfig(alpha=0.05, max_steps=100, ceiling_window=10, value_bounds=(-1.0, 1.0))
    sci = AnytimeScientist(config=cfg)

    # 1. Confirm positive signal
    pos_receipt = sci.evaluate_stream("hyp-pos", [0.4] * 60, ess=80.0, clipping_rate=0.05)
    assert pos_receipt.verdict == "CONFIRMED", f"expected CONFIRMED, got {pos_receipt}"
    assert pos_receipt.e_value >= 20.0

    # 2. Early abort on regression (< 50% of max_steps)
    neg_receipt = sci.evaluate_stream("hyp-neg", [-0.6] * 100, ess=80.0, clipping_rate=0.05)
    assert neg_receipt.verdict == "GRAVEYARDED", f"expected GRAVEYARDED, got {neg_receipt}"
    assert neg_receipt.steps_executed < 50

    # 3. Ceiling abort
    ceil_sci = AnytimeScientist(
        config=AnytimeConfig(alpha=0.05, max_steps=100, ceiling_window=5, value_bounds=(-1.0, 1.0))
    )
    ceil_receipt = ceil_sci.evaluate_stream("hyp-ceil", [1.0] * 30, ess=80.0, clipping_rate=0.05)
    assert ceil_receipt.verdict == "CEILING_ABORT", f"expected CEILING_ABORT, got {ceil_receipt}"
    assert ceil_receipt.steps_executed == 5

    # 4. Stopped e-BH FDR selection
    discoveries = sci.ebh.select_discoveries(fdr_alpha=0.05)
    assert "hyp-pos" in discoveries

    print("anytime_scientist self-test PASSED")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AnytimeScientist CLI")
    parser.add_argument("--self-test", action="store_true", help="Run built-in self-test")
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.self_test:
        return _run_self_test()
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
