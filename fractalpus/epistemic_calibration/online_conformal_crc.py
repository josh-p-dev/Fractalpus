"""Online Conformal Risk Control & GRAPA E-Process Engine.

Pure Python 3.10+ standard-library implementation of anytime-valid
betting martingales (GRAPA e-processes with Horvitz-Thompson IPW for
selective observation), Adaptive Conformal Inference (ACI) with
exponentially decayed shift tracking across arbitrary dynamic Mondrian
strata, and 3-outcome conformal abstention for hosted ``jev-1.16.0``
probabilities.

Emits ``DecisionContractV1`` / ``DecisionEffectV1`` envelopes via
``build_decision_envelope`` and optionally records activations through
``record_organ_activation``.

No hardcoded closed domain enums and no invented slot/concurrency caps.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
import math
from pathlib import Path
from typing import Any
import uuid

from fractalpus.epistemic_calibration.verifier_brier_engine import (
    build_decision_envelope,
)
from fractalpus.octopus_ledger.emitter import record_organ_activation

_ORGAN_ID = "online_conformal_crc"
_EXP_CLAMP = 700.0
_VAR_DENOM_EPS = 1e-12
_PROPENSITY_DENOM_EPS = 1e-6
_MIN_LOG_ARG = 1e-12

__all__ = [
    "GRAPAStepReceipt",
    "RegimeChangeReceipt",
    "GRAPAEProcess",
    "ConformalDecision",
    "OnlineConformalCRC",
]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _validate_finite_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number, got {value!r}.")
    try:
        vf = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} must be finite, got {value!r}.") from exc
    if not math.isfinite(vf):
        raise ValueError(f"{name} must be finite, got {value!r}.")
    return vf


def _validate_open_unit(value: Any, name: str) -> float:
    vf = _validate_finite_float(value, name)
    if not (0.0 < vf < 1.0):
        raise ValueError(f"{name} must be in (0.0, 1.0), got {vf!r}.")
    return vf


def _validate_closed_unit(value: Any, name: str) -> float:
    vf = _validate_finite_float(value, name)
    if not (0.0 <= vf <= 1.0):
        raise ValueError(f"{name} must be in [0.0, 1.0], got {vf!r}.")
    return vf


def _validate_half_open_unit(value: Any, name: str) -> float:
    vf = _validate_finite_float(value, name)
    if not (0.0 < vf <= 1.0):
        raise ValueError(f"{name} must be in (0.0, 1.0], got {vf!r}.")
    return vf


def _validate_positive(value: Any, name: str) -> float:
    vf = _validate_finite_float(value, name)
    if vf <= 0.0:
        raise ValueError(f"{name} must be strictly positive, got {vf!r}.")
    return vf


def _validate_nonneg(value: Any, name: str) -> float:
    vf = _validate_finite_float(value, name)
    if vf < 0.0:
        raise ValueError(f"{name} must be non-negative, got {vf!r}.")
    return vf


def _validate_domain(domain: Any) -> str:
    if not isinstance(domain, str) or not domain.strip():
        raise ValueError(f"domain must be a non-empty string, got {domain!r}.")
    return domain.strip()


@dataclass(frozen=True)
class GRAPAStepReceipt:
    """Immutable receipt emitted for each GRAPA e-process update step."""

    step: int
    domain: str
    loss: float
    propensity: float
    effective_loss: float
    alpha: float
    delta: float
    lambda_t: float
    log_wealth_before: float
    log_wealth_after: float
    e_value: float
    threshold_log_wealth: float
    alarm_triggered: bool
    safe_log_wealth_after: float
    safe_certified: bool
    regime_id: int
    ts_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "step": self.step,
            "domain": self.domain,
            "loss": self.loss,
            "propensity": self.propensity,
            "effective_loss": self.effective_loss,
            "alpha": self.alpha,
            "delta": self.delta,
            "lambda_t": self.lambda_t,
            "log_wealth_before": self.log_wealth_before,
            "log_wealth_after": self.log_wealth_after,
            "e_value": self.e_value,
            "threshold_log_wealth": self.threshold_log_wealth,
            "alarm_triggered": self.alarm_triggered,
            "safe_log_wealth_after": self.safe_log_wealth_after,
            "safe_certified": self.safe_certified,
            "regime_id": self.regime_id,
            "ts_utc": self.ts_utc,
        }


@dataclass(frozen=True)
class RegimeChangeReceipt:
    """Explicit receipt emitted when a stratum crosses into a new regime."""

    regime_id: int
    domain: str
    step: int
    trigger_reason: str
    log_wealth_at_transition: float
    cumulative_max_log_wealth: float
    tau_before: float
    tau_after: float
    ts_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "regime_id": self.regime_id,
            "domain": self.domain,
            "step": self.step,
            "trigger_reason": self.trigger_reason,
            "log_wealth_at_transition": self.log_wealth_at_transition,
            "cumulative_max_log_wealth": self.cumulative_max_log_wealth,
            "tau_before": self.tau_before,
            "tau_after": self.tau_after,
            "ts_utc": self.ts_utc,
        }


class GRAPAEProcess:
    """Anytime-valid GRAPA betting e-process with IPW and dual certification.

    Maintains strictly ``F_{t-1}``-measurable bet sizes ``lambda_t`` derived
    solely from past effective losses ``1..t-1`` before observing ``L_t``.
    Never silently resets ``log_wealth`` or truncates ``history``.
    """

    def __init__(
        self,
        *,
        alpha: float = 0.1,
        delta: float = 0.05,
        lambda_max: float = 0.5,
        domain: str = "default",
        ipw_clip_min: float = 1e-3,
    ) -> None:
        self.alpha: float = _validate_open_unit(alpha, "alpha")
        self.delta: float = _validate_open_unit(delta, "delta")
        self.lambda_max: float = _validate_positive(lambda_max, "lambda_max")
        self.domain: str = _validate_domain(domain)
        self.ipw_clip_min: float = _validate_half_open_unit(
            ipw_clip_min, "ipw_clip_min"
        )

        self.log_wealth: float = 0.0
        self.safe_log_wealth: float = 0.0
        self.cumulative_max_log_wealth: float = 0.0
        self.step_count: int = 0
        self.regime_id: int = 0
        self.history: list[GRAPAStepReceipt] = []

        # Welford online moments over past effective losses (F_{t-1}-measurable).
        self._count: int = 0
        self._mean: float = 0.0
        self._m2: float = 0.0

    @property
    def threshold_log_wealth(self) -> float:
        return math.log(1.0 / self.delta)

    @property
    def e_value(self) -> float:
        return math.exp(min(self.log_wealth, _EXP_CLAMP))

    @property
    def alarm_triggered(self) -> bool:
        return self.log_wealth >= self.threshold_log_wealth

    @property
    def safe_certified(self) -> bool:
        return self.safe_log_wealth >= self.threshold_log_wealth

    def _past_moments(self) -> tuple[float, float]:
        if self._count <= 0:
            return 0.0, 0.0
        return self._mean, max(0.0, self._m2 / self._count)

    def compute_predictable_lambda(self, *, propensity: float = 1.0) -> float:
        """Compute strictly ``F_{t-1}``-measurable upper bet size ``lambda_t``.

        For ``t == 1`` (zero past observations), returns ``0.0``.
        """
        _validate_half_open_unit(propensity, "propensity")
        if self._count == 0:
            return 0.0
        mu_hat, var_hat = self._past_moments()
        diff = mu_hat - self.alpha
        denom = var_hat + diff * diff
        if denom <= _VAR_DENOM_EPS:
            return 0.0
        lambda_raw = diff / denom
        upper = min(self.lambda_max, 0.9 / max(self.alpha, _PROPENSITY_DENOM_EPS))
        return max(0.0, min(upper, lambda_raw))

    def _compute_predictable_lambda_safe(self, *, propensity: float = 1.0) -> float:
        """Compute strictly ``F_{t-1}``-measurable lower certification bet."""
        p_t = _validate_half_open_unit(propensity, "propensity")
        if self._count == 0:
            return 0.0
        mu_hat, var_hat = self._past_moments()
        diff = self.alpha - mu_hat
        denom = var_hat + diff * diff
        if denom <= _VAR_DENOM_EPS:
            return 0.0
        lambda_raw_safe = diff / denom
        eff_max = 1.0 / max(p_t, self.ipw_clip_min)
        denom_safe = max(eff_max - self.alpha, 1.0 - self.alpha, _PROPENSITY_DENOM_EPS)
        upper_safe = min(self.lambda_max, 0.9 / denom_safe)
        return max(0.0, min(upper_safe, lambda_raw_safe))

    def update(
        self,
        loss: float,
        *,
        propensity: float = 1.0,
        observed: bool = True,
    ) -> GRAPAStepReceipt:
        """Observe one step and update both upper and lower e-processes."""
        loss_f = _validate_closed_unit(loss, "loss")
        p_t = _validate_half_open_unit(propensity, "propensity")
        if not isinstance(observed, bool):
            raise ValueError(f"observed must be a bool, got {observed!r}.")

        # Strictly compute predictable bets BEFORE observing/recording L_t.
        lambda_t = self.compute_predictable_lambda(propensity=p_t)
        lambda_safe = self._compute_predictable_lambda_safe(propensity=p_t)

        if observed:
            if p_t == 1.0:
                effective_loss = loss_f
            else:
                effective_loss = loss_f / max(p_t, self.ipw_clip_min)
        else:
            effective_loss = 0.0

        log_wealth_before = self.log_wealth
        mult = max(_MIN_LOG_ARG, 1.0 + lambda_t * (effective_loss - self.alpha))
        safe_mult = max(
            _MIN_LOG_ARG, 1.0 + lambda_safe * (self.alpha - effective_loss)
        )
        self.log_wealth += math.log(mult)
        self.safe_log_wealth += math.log(safe_mult)
        if self.log_wealth > self.cumulative_max_log_wealth:
            self.cumulative_max_log_wealth = self.log_wealth

        # Update Welford moments strictly AFTER the bet step.
        self._count += 1
        delta_mean = effective_loss - self._mean
        self._mean += delta_mean / self._count
        delta_mean2 = effective_loss - self._mean
        self._m2 += delta_mean * delta_mean2

        self.step_count += 1
        threshold = self.threshold_log_wealth
        receipt = GRAPAStepReceipt(
            step=self.step_count,
            domain=self.domain,
            loss=loss_f,
            propensity=p_t,
            effective_loss=effective_loss,
            alpha=self.alpha,
            delta=self.delta,
            lambda_t=lambda_t,
            log_wealth_before=log_wealth_before,
            log_wealth_after=self.log_wealth,
            e_value=self.e_value,
            threshold_log_wealth=threshold,
            alarm_triggered=self.log_wealth >= threshold,
            safe_log_wealth_after=self.safe_log_wealth,
            safe_certified=self.safe_log_wealth >= threshold,
            regime_id=self.regime_id,
            ts_utc=_utc_now_iso(),
        )
        self.history.append(receipt)
        return receipt

    def snapshot(self) -> dict[str, Any]:
        """Return a JSON-serializable snapshot of the e-process state."""
        mu_hat, var_hat = self._past_moments()
        return {
            "domain": self.domain,
            "alpha": self.alpha,
            "delta": self.delta,
            "lambda_max": self.lambda_max,
            "ipw_clip_min": self.ipw_clip_min,
            "step_count": self.step_count,
            "regime_id": self.regime_id,
            "log_wealth": self.log_wealth,
            "safe_log_wealth": self.safe_log_wealth,
            "cumulative_max_log_wealth": self.cumulative_max_log_wealth,
            "e_value": self.e_value,
            "threshold_log_wealth": self.threshold_log_wealth,
            "alarm_triggered": self.alarm_triggered,
            "safe_certified": self.safe_certified,
            "running_mean_effective_loss": mu_hat,
            "running_var_effective_loss": var_hat,
        }


@dataclass(frozen=True)
class ConformalDecision:
    """Calibrated 3-outcome decision derived from a probability and stratum state."""

    domain: str
    raw_probability: float
    tau: float
    prediction_set: list[str]
    decision: str
    abstention_width: float
    log_wealth: float
    e_value: float
    alarm_triggered: bool
    safe_certified: bool
    execution_kind: str
    decision_contract: dict[str, Any]
    decision_effect: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "domain": self.domain,
            "raw_probability": self.raw_probability,
            "tau": self.tau,
            "prediction_set": list(self.prediction_set),
            "decision": self.decision,
            "abstention_width": self.abstention_width,
            "log_wealth": self.log_wealth,
            "e_value": self.e_value,
            "alarm_triggered": self.alarm_triggered,
            "safe_certified": self.safe_certified,
            "execution_kind": self.execution_kind,
            "decision_contract": dict(self.decision_contract),
            "decision_effect": dict(self.decision_effect),
        }


class _StratumState:
    __slots__ = ("eprocess", "tau", "empirical_loss_ema", "regime_id", "in_alarm")

    def __init__(
        self,
        *,
        domain: str,
        alpha: float,
        delta: float,
        lambda_max: float,
        initial_tau: float,
    ) -> None:
        self.eprocess = GRAPAEProcess(
            alpha=alpha,
            delta=delta,
            lambda_max=lambda_max,
            domain=domain,
        )
        self.tau: float = initial_tau
        self.empirical_loss_ema: float = alpha
        self.regime_id: int = 0
        self.in_alarm: bool = False


class OnlineConformalCRC:
    """Per-stratum Online Conformal Risk Control & GRAPA e-process coordinator."""

    def __init__(
        self,
        *,
        alpha: float = 0.1,
        delta: float = 0.05,
        gamma: float = 0.05,
        exp_decay: float = 0.95,
        initial_tau: float = 0.5,
        lambda_max: float = 0.5,
        monotone: bool = False,
    ) -> None:
        self.alpha: float = _validate_open_unit(alpha, "alpha")
        self.delta: float = _validate_open_unit(delta, "delta")
        self.gamma: float = _validate_nonneg(gamma, "gamma")
        self.exp_decay: float = _validate_half_open_unit(exp_decay, "exp_decay")
        self.initial_tau: float = _validate_closed_unit(initial_tau, "initial_tau")
        self.lambda_max: float = _validate_positive(lambda_max, "lambda_max")
        if not isinstance(monotone, bool):
            raise TypeError(f"monotone must be a bool, got {monotone!r}.")
        self.monotone: bool = monotone

        self._strata: dict[str, _StratumState] = {}
        self.regime_receipts: list[RegimeChangeReceipt] = []

    def _get_or_create(self, domain: str) -> _StratumState:
        norm_domain = _validate_domain(domain)
        state = self._strata.get(norm_domain)
        if state is None:
            state = _StratumState(
                domain=norm_domain,
                alpha=self.alpha,
                delta=self.delta,
                lambda_max=self.lambda_max,
                initial_tau=self.initial_tau,
            )
            self._strata[norm_domain] = state
        return state

    @staticmethod
    def _compute_abstention_width(state: _StratumState) -> float:
        base = 0.05 + 0.15 * state.tau
        if state.eprocess.alarm_triggered:
            width = base + 0.15
        elif state.eprocess.safe_certified:
            width = max(0.02, base * 0.75)
        else:
            width = base
        return min(0.49, max(0.02, width))

    def get_stratum(self, domain: str) -> dict[str, Any]:
        """Return a snapshot dictionary for the given Mondrian domain stratum."""
        state = self._get_or_create(domain)
        eproc = state.eprocess
        return {
            "domain": eproc.domain,
            "tau": state.tau,
            "alpha": eproc.alpha,
            "delta": eproc.delta,
            "log_wealth": eproc.log_wealth,
            "safe_log_wealth": eproc.safe_log_wealth,
            "e_value": eproc.e_value,
            "alarm_triggered": eproc.alarm_triggered,
            "safe_certified": eproc.safe_certified,
            "regime_id": state.regime_id,
            "step_count": eproc.step_count,
            "empirical_loss_ema": state.empirical_loss_ema,
            "abstention_width": self._compute_abstention_width(state),
        }

    def predict_threshold(self, domain: str) -> float:
        """Return the current dynamic conformal threshold ``tau`` for ``domain``."""
        return self._get_or_create(domain).tau

    def update(
        self,
        domain: str,
        loss: float,
        *,
        propensity: float = 1.0,
        observed: bool = True,
        nonconformity_score: float | None = None,
    ) -> GRAPAStepReceipt:
        """Update the domain stratum with a new observation and return its receipt."""
        if nonconformity_score is not None:
            _validate_closed_unit(nonconformity_score, "nonconformity_score")

        state = self._get_or_create(domain)
        eproc = state.eprocess
        receipt = eproc.update(loss, propensity=propensity, observed=observed)

        # Exponentially decayed shift-aware empirical loss EMA.
        state.empirical_loss_ema = (
            self.exp_decay * state.empirical_loss_ema
            + (1.0 - self.exp_decay) * receipt.effective_loss
        )

        # ACI / Online CRC threshold update.
        tau_before = state.tau
        tau_candidate = min(
            1.0,
            max(0.0, tau_before + self.gamma * (receipt.effective_loss - self.alpha)),
        )
        tau_after = max(tau_before, tau_candidate) if self.monotone else tau_candidate
        state.tau = tau_after

        # Emit explicit regime transition receipt on crossing into alarm without
        # resetting log_wealth or truncating history.
        if receipt.alarm_triggered and not state.in_alarm:
            state.regime_id += 1
            eproc.regime_id = state.regime_id
            state.in_alarm = True
            self.regime_receipts.append(
                RegimeChangeReceipt(
                    regime_id=state.regime_id,
                    domain=eproc.domain,
                    step=receipt.step,
                    trigger_reason="grapa_e_wealth_threshold_crossed",
                    log_wealth_at_transition=receipt.log_wealth_after,
                    cumulative_max_log_wealth=eproc.cumulative_max_log_wealth,
                    tau_before=tau_before,
                    tau_after=tau_after,
                    ts_utc=receipt.ts_utc,
                )
            )
            receipt = replace(receipt, regime_id=state.regime_id)
            eproc.history[-1] = receipt
        elif not receipt.alarm_triggered:
            state.in_alarm = False

        return receipt

    def calibrate_jev_outcome(
        self,
        raw_probability: float,
        *,
        domain: str = "routing",
        execution_kind: str = "caller_supplied_prob",
        consumer_id: str = "online_conformal_crc",
        receipt_id: str | None = None,
        record_activation: bool = False,
        ops_dir: str | Path | None = None,
    ) -> ConformalDecision:
        """Convert a hosted ``jev-1.16.0`` probability into a 3-outcome decision."""
        raw_prob = _validate_closed_unit(raw_probability, "raw_probability")
        state = self._get_or_create(domain)
        eproc = state.eprocess

        norm_consumer = (
            consumer_id.strip()
            if isinstance(consumer_id, str) and consumer_id.strip()
            else _ORGAN_ID
        )
        norm_exec_kind = (
            execution_kind.strip()
            if isinstance(execution_kind, str) and execution_kind.strip()
            else "caller_supplied_prob"
        )

        abstention_width = self._compute_abstention_width(state)
        if raw_prob >= 0.5 + abstention_width:
            prediction_set = ["pass"]
            decision = "act"
        elif raw_prob <= 0.5 - abstention_width:
            prediction_set = ["fail"]
            decision = "hold"
        else:
            prediction_set = ["pass", "fail"]
            decision = "escalate"

        eff_receipt_id = (
            receipt_id
            if isinstance(receipt_id, str) and receipt_id.strip()
            else f"crc-{uuid.uuid4().hex[:12]}"
        )
        decision_contract, decision_effect = build_decision_envelope(
            _ORGAN_ID,
            norm_consumer,
            "online_conformal_crc_calibration",
            before={
                "domain": eproc.domain,
                "raw_probability": raw_prob,
                "execution_kind": norm_exec_kind,
            },
            after={
                "domain": eproc.domain,
                "decision": decision,
                "prediction_set": prediction_set,
                "tau": state.tau,
                "abstention_width": abstention_width,
                "alarm_triggered": eproc.alarm_triggered,
                "safe_certified": eproc.safe_certified,
            },
            receipt_id=eff_receipt_id,
            provenance="live_execution",
            effective=True,
        )

        if record_activation:
            record_organ_activation(
                _ORGAN_ID,
                phase="conformal_calibration",
                invoked=True,
                effective=True,
                ops_dir=ops_dir,
                provenance="live_execution",
                decision_contract=decision_contract,
                decision_effect=decision_effect,
                detail={
                    "domain": eproc.domain,
                    "decision": decision,
                    "execution_kind": norm_exec_kind,
                    "alarm_triggered": eproc.alarm_triggered,
                    "safe_certified": eproc.safe_certified,
                },
            )

        return ConformalDecision(
            domain=eproc.domain,
            raw_probability=raw_prob,
            tau=state.tau,
            prediction_set=prediction_set,
            decision=decision,
            abstention_width=abstention_width,
            log_wealth=eproc.log_wealth,
            e_value=eproc.e_value,
            alarm_triggered=eproc.alarm_triggered,
            safe_certified=eproc.safe_certified,
            execution_kind=norm_exec_kind,
            decision_contract=decision_contract,
            decision_effect=decision_effect,
        )

    def list_domains(self) -> list[str]:
        """Return sorted list of dynamically observed domain strata."""
        return sorted(self._strata)

    def status_summary(self) -> dict[str, Any]:
        """Return an aggregate summary across all observed Mondrian strata."""
        domains = self.list_domains()
        strata = {d: self.get_stratum(d) for d in domains}
        alarm_domains = [d for d in domains if strata[d]["alarm_triggered"]]
        certified_domains = [d for d in domains if strata[d]["safe_certified"]]
        return {
            "alpha": self.alpha,
            "delta": self.delta,
            "gamma": self.gamma,
            "exp_decay": self.exp_decay,
            "initial_tau": self.initial_tau,
            "lambda_max": self.lambda_max,
            "domain_count": len(domains),
            "domains": domains,
            "alarm_domains": alarm_domains,
            "certified_domains": certified_domains,
            "regime_change_count": len(self.regime_receipts),
            "strata": strata,
        }
