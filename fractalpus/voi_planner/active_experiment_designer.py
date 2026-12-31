"""Active-Inference Sequential Verification Experiment Designer (F1.2).

Pure Python 3.10+ standard-library planner that prices verification probes by
expected free energy (EFE), epistemic information gain, and pragmatic risk
avoidance, logs exact selection propensities for IPW-weighted conformal risk
control, and emits deterministic signed plan receipts with DecisionContractV1 /
DecisionEffectV1 envelopes.

Supports any user-supplied ``VerificationProbe`` menu (no closed allowlists)
and imposes no invented slot or budget caps.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from fractalpus.epistemic_calibration.verifier_brier_engine import (
    build_decision_envelope,
)
from fractalpus.octopus_ledger.emitter import record_organ_activation

_ORGAN_ID = "voi_planner.active_experiment_designer"
_ACTIVATION_MECHANISM = "ActiveExperimentDesigner.run_sequential_plan"
_PROB_EPS = 1e-6

__all__ = [
    "DEFAULT_PROBE_MENU",
    "ActiveExperimentDesigner",
    "ConformalRiskOracleProtocol",
    "ExperimentStepReceipt",
    "FalsifiableExperimentSpec",
    "ProbeValuation",
    "SequentialExperimentPlanReceipt",
    "VerificationProbe",
]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _validate_finite_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number (not bool), got {value!r}.")  # noqa: TRY004
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite, got {value!r}.")
    return result


def _validate_non_negative_float(value: Any, name: str) -> float:
    result = _validate_finite_float(value, name)
    if result < 0.0:
        raise ValueError(f"{name} must be >= 0.0, got {result!r}.")
    return result


def _validate_probability(value: Any, name: str) -> float:
    result = _validate_finite_float(value, name)
    if result < 0.0 or result > 1.0:
        raise ValueError(f"{name} must be in [0.0, 1.0], got {result!r}.")
    return result


def _clamp_prob(p: float, eps: float = _PROB_EPS) -> float:
    return min(1.0 - eps, max(eps, _validate_finite_float(p, "p")))


def _binary_entropy_bits(p: float) -> float:
    pc = _clamp_prob(p)
    return -(pc * math.log2(pc) + (1.0 - pc) * math.log2(1.0 - pc))


def _canonical_sha256(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@runtime_checkable
class ConformalRiskOracleProtocol(Protocol):
    """Protocol for online conformal / anytime-valid GRAPA risk oracles."""

    def get_stratum(self, domain: str) -> dict[str, Any]:
        """Return conformal and GRAPA martingale state for ``domain``."""
        ...

    def update(
        self,
        domain: str,
        loss: float,
        *,
        propensity: float = 1.0,
        observed: bool = True,
    ) -> Any:
        """Update oracle state with an IPW-weighted observed loss."""
        ...


class _StandaloneConformalFallback:
    """Lightweight pure-stdlib fallback implementing ConformalRiskOracleProtocol."""

    def __init__(
        self,
        *,
        alpha: float = 0.10,
        delta: float = 0.05,
        initial_tau: float = 0.50,
    ) -> None:
        self._alpha = float(alpha)
        self._delta = float(delta)
        self._initial_tau = float(initial_tau)
        self._strata: dict[str, dict[str, Any]] = {}

    def _ensure_stratum(self, domain: str) -> dict[str, Any]:
        key = domain or "default"
        stratum = self._strata.get(key)
        if stratum is None:
            stratum = {
                "tau": self._initial_tau,
                "alpha": self._alpha,
                "delta": self._delta,
                "log_wealth": 0.0,
                "safe_log_wealth": 0.0,
                "e_value": 1.0,
                "alarm_triggered": False,
                "safe_certified": False,
                "regime_id": 0,
                "step_count": 0,
                "abstention_width": 0.2,
            }
            self._strata[key] = stratum
        return stratum

    def get_stratum(self, domain: str) -> dict[str, Any]:
        return dict(self._ensure_stratum(domain))

    def update(
        self,
        domain: str,
        loss: float,
        *,
        propensity: float = 1.0,
        observed: bool = True,
    ) -> dict[str, Any]:
        stratum = self._ensure_stratum(domain)
        if not observed:
            return dict(stratum)

        eff_loss = min(1.0, max(0.0, float(loss)))
        eff_prop = max(_PROB_EPS, min(1.0, float(propensity)))
        step = int(stratum["step_count"]) + 1
        stratum["step_count"] = step

        # IPW-weighted centered residual relative to alpha.
        ipw_weight = 1.0 / eff_prop
        centered = (eff_loss - self._alpha) * min(ipw_weight, 10.0)
        bet = 0.25
        e_factor = max(1e-6, 1.0 + bet * centered)
        safe_factor = max(1e-6, 1.0 - bet * centered)

        stratum["e_value"] = float(e_factor)
        stratum["log_wealth"] = float(stratum["log_wealth"]) + math.log(e_factor)
        stratum["safe_log_wealth"] = float(stratum["safe_log_wealth"]) + math.log(
            safe_factor
        )

        threshold = math.log(1.0 / max(self._delta, _PROB_EPS))
        if stratum["log_wealth"] >= threshold:
            stratum["alarm_triggered"] = True
        if stratum["safe_log_wealth"] >= threshold:
            stratum["safe_certified"] = True

        # Gentle online tau adaptation (tau rises when loss > alpha) and shrinking abstention width.
        lr = 0.05 / math.sqrt(step)
        new_tau = float(stratum["tau"]) + lr * (eff_loss - self._alpha)
        stratum["tau"] = min(0.95, max(0.05, new_tau))
        stratum["abstention_width"] = max(0.0, 0.2 / math.sqrt(step))
        return dict(stratum)


def _resolve_conformal_backend(
    conformal_crc: Any | None,
) -> tuple[Any, str]:
    if conformal_crc is None:
        try:
            from fractalpus.epistemic_calibration.online_conformal_crc import (
                OnlineConformalCRC,
            )

            return OnlineConformalCRC(), "online_conformal_crc"
        except ImportError:
            return _StandaloneConformalFallback(), "standalone_protocol_fallback"

    name = type(conformal_crc).__name__
    backend = "online_conformal_crc" if name == "OnlineConformalCRC" else name
    return conformal_crc, backend


@dataclass(frozen=True)
class VerificationProbe:
    """Metadata and diagnostic ROC parameters for a verification probe."""

    probe_id: str
    cost_usd: float
    latency_ms: float
    sensitivity: float
    specificity: float
    domain: str = "default"
    description: str = ""

    def __post_init__(self) -> None:
        cleaned_id = self.probe_id.strip() if isinstance(self.probe_id, str) else ""
        if not cleaned_id:
            raise ValueError("probe_id must be a non-empty string.")
        object.__setattr__(self, "probe_id", cleaned_id)

        cost = _validate_non_negative_float(self.cost_usd, "cost_usd")
        object.__setattr__(self, "cost_usd", cost)

        latency = _validate_non_negative_float(self.latency_ms, "latency_ms")
        object.__setattr__(self, "latency_ms", latency)

        sens = _validate_finite_float(self.sensitivity, "sensitivity")
        if not (0.0 < sens < 1.0):
            raise ValueError(
                f"sensitivity must be finite and strictly in (0, 1), got {self.sensitivity!r}."
            )
        object.__setattr__(self, "sensitivity", sens)

        spec = _validate_finite_float(self.specificity, "specificity")
        if not (0.0 < spec < 1.0):
            raise ValueError(
                f"specificity must be finite and strictly in (0, 1), got {self.specificity!r}."
            )
        object.__setattr__(self, "specificity", spec)

    def to_dict(self) -> dict[str, Any]:
        return {
            "probe_id": self.probe_id,
            "cost_usd": self.cost_usd,
            "latency_ms": self.latency_ms,
            "sensitivity": self.sensitivity,
            "specificity": self.specificity,
            "domain": self.domain,
            "description": self.description,
        }


DEFAULT_PROBE_MENU: tuple[VerificationProbe, ...] = (
    VerificationProbe(
        probe_id="blood_s0_guard",
        cost_usd=0.00001,
        latency_ms=2.0,
        sensitivity=0.62,
        specificity=0.98,
        domain="default",
        description="Ultra-fast deterministic S0 guard check.",
    ),
    VerificationProbe(
        probe_id="targeted_pytest",
        cost_usd=0.0002,
        latency_ms=1500.0,
        sensitivity=0.86,
        specificity=0.96,
        domain="default",
        description="Targeted pytest execution covering affected files.",
    ),
    VerificationProbe(
        probe_id="hosted_jev_s1",
        cost_usd=0.0005,
        latency_ms=180.0,
        sensitivity=0.80,
        specificity=0.90,
        domain="default",
        description="Hosted jev-1.16.0 System-1 triage probe.",
    ),
    VerificationProbe(
        probe_id="openrouter_floor_s2",
        cost_usd=0.002,
        latency_ms=1200.0,
        sensitivity=0.88,
        specificity=0.93,
        domain="default",
        description="System-2 independent model review probe.",
    ),
    VerificationProbe(
        probe_id="codex_astra_redteam",
        cost_usd=0.08,
        latency_ms=12000.0,
        sensitivity=0.96,
        specificity=0.97,
        domain="default",
        description="Deep adversarial red-team verification probe.",
    ),
)


@dataclass(frozen=True)
class FalsifiableExperimentSpec:
    """Falsifiable minimal verification experiment specification."""

    experiment_id: str
    target_id: str
    hypothesis: str
    falsification_condition: str
    cost_estimate: float
    latency_estimate_ms: float
    expected_voi_lift: float
    probe_id: str
    horizon: int = 1
    domain: str = "default"
    schema_version: str = "FalsifiableExperimentSpecV1"

    def __post_init__(self) -> None:
        if not isinstance(self.experiment_id, str) or not self.experiment_id.strip():
            raise ValueError("experiment_id must be a non-empty string.")
        if not isinstance(self.target_id, str) or not self.target_id.strip():
            raise ValueError("target_id must be a non-empty string.")
        if not isinstance(self.probe_id, str) or not self.probe_id.strip():
            raise ValueError("probe_id must be a non-empty string.")
        object.__setattr__(
            self,
            "cost_estimate",
            _validate_non_negative_float(self.cost_estimate, "cost_estimate"),
        )
        object.__setattr__(
            self,
            "latency_estimate_ms",
            _validate_non_negative_float(
                self.latency_estimate_ms, "latency_estimate_ms"
            ),
        )
        object.__setattr__(
            self,
            "expected_voi_lift",
            _validate_finite_float(self.expected_voi_lift, "expected_voi_lift"),
        )
        if isinstance(self.horizon, bool) or not isinstance(self.horizon, int) or self.horizon < 1:
            raise ValueError(f"horizon must be an int >= 1, got {self.horizon!r}.")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "experiment_id": self.experiment_id,
            "target_id": self.target_id,
            "hypothesis": self.hypothesis,
            "falsification_condition": self.falsification_condition,
            "cost_estimate": self.cost_estimate,
            "latency_estimate_ms": self.latency_estimate_ms,
            "expected_voi_lift": self.expected_voi_lift,
            "probe_id": self.probe_id,
            "horizon": self.horizon,
            "domain": self.domain,
        }


@dataclass(frozen=True)
class ProbeValuation:
    """Active-inference valuation of a candidate verification probe."""

    probe_id: str
    domain: str
    epistemic_info_gain: float
    pragmatic_risk_avoidance: float
    total_voi: float
    effective_cost: float
    net_voi: float
    voi_per_dollar_ms: float
    expected_free_energy: float
    selection_propensity: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "probe_id": self.probe_id,
            "domain": self.domain,
            "epistemic_info_gain": self.epistemic_info_gain,
            "pragmatic_risk_avoidance": self.pragmatic_risk_avoidance,
            "total_voi": self.total_voi,
            "effective_cost": self.effective_cost,
            "net_voi": self.net_voi,
            "voi_per_dollar_ms": self.voi_per_dollar_ms,
            "expected_free_energy": self.expected_free_energy,
            "selection_propensity": self.selection_propensity,
        }


@dataclass(frozen=True)
class ExperimentStepReceipt:
    """Receipt emitted after executing and observing one verification probe."""

    step: int
    probe_id: str
    domain: str
    prior_risk_prob: float
    posterior_risk_prob: float
    selection_propensity: float
    observed_defect: bool
    loss_observed: float
    epistemic_info_gain: float
    pragmatic_risk_avoidance: float
    net_voi: float
    grapa_log_wealth: float
    conformal_tau: float
    ts_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "step": self.step,
            "probe_id": self.probe_id,
            "domain": self.domain,
            "prior_risk_prob": self.prior_risk_prob,
            "posterior_risk_prob": self.posterior_risk_prob,
            "selection_propensity": self.selection_propensity,
            "observed_defect": self.observed_defect,
            "loss_observed": self.loss_observed,
            "epistemic_info_gain": self.epistemic_info_gain,
            "pragmatic_risk_avoidance": self.pragmatic_risk_avoidance,
            "net_voi": self.net_voi,
            "grapa_log_wealth": self.grapa_log_wealth,
            "conformal_tau": self.conformal_tau,
            "ts_utc": self.ts_utc,
        }


@dataclass(frozen=True)
class SequentialExperimentPlanReceipt:
    """Signed receipt for a completed sequential verification experiment plan."""

    plan_id: str
    domain: str
    stop_reason: str
    recommended_decision: str
    initial_risk_prob: float
    final_risk_prob: float
    total_cost_usd: float
    total_latency_ms: float
    steps: list[ExperimentStepReceipt]
    selected_probes: list[str]
    grapa_log_wealth: float
    grapa_safe_log_wealth: float
    grapa_alarm_triggered: bool
    grapa_safe_certified: bool
    conformal_tau: float
    conformal_backend: str
    signature: str
    decision_contract: dict[str, Any]
    decision_effect: dict[str, Any]
    schema_version: str = "ActiveExperimentPlanReceiptV1"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "plan_id": self.plan_id,
            "domain": self.domain,
            "stop_reason": self.stop_reason,
            "recommended_decision": self.recommended_decision,
            "initial_risk_prob": self.initial_risk_prob,
            "final_risk_prob": self.final_risk_prob,
            "total_cost_usd": self.total_cost_usd,
            "total_latency_ms": self.total_latency_ms,
            "steps": [step.to_dict() for step in self.steps],
            "selected_probes": list(self.selected_probes),
            "grapa_log_wealth": self.grapa_log_wealth,
            "grapa_safe_log_wealth": self.grapa_safe_log_wealth,
            "grapa_alarm_triggered": self.grapa_alarm_triggered,
            "grapa_safe_certified": self.grapa_safe_certified,
            "conformal_tau": self.conformal_tau,
            "conformal_backend": self.conformal_backend,
            "signature": self.signature,
            "decision_contract": dict(self.decision_contract),
            "decision_effect": dict(self.decision_effect),
        }


class ActiveExperimentDesigner:
    """Designs sequential verification experiments via active-inference VOI."""

    def __init__(
        self,
        probes: Sequence[VerificationProbe] | None = None,
        *,
        conformal_crc: Any | None = None,
        latency_weight_usd_per_ms: float = 1e-5,
        failure_loss_usd: float = 100.0,
        criticality: float = 1.0,
        irreversibility: float = 1.0,
        exploration_temperature: float = 0.25,
        min_propensity: float = 0.05,
    ) -> None:
        self.probes: tuple[VerificationProbe, ...] = (
            tuple(DEFAULT_PROBE_MENU) if probes is None else tuple(probes)
        )
        self.conformal_crc, self.conformal_backend = _resolve_conformal_backend(
            conformal_crc
        )
        self.latency_weight_usd_per_ms = _validate_non_negative_float(
            latency_weight_usd_per_ms, "latency_weight_usd_per_ms"
        )
        self.failure_loss_usd = _validate_non_negative_float(
            failure_loss_usd, "failure_loss_usd"
        )
        self.criticality = _validate_non_negative_float(criticality, "criticality")
        self.irreversibility = _validate_non_negative_float(
            irreversibility, "irreversibility"
        )
        self.exploration_temperature = _validate_non_negative_float(
            exploration_temperature, "exploration_temperature"
        )
        self.min_propensity = _validate_probability(min_propensity, "min_propensity")
        self._last_valuations: dict[str, ProbeValuation] = {}

    def _compute_propensities(self, efes: Sequence[float]) -> list[float]:
        n = len(efes)
        if n == 0:
            return []
        if n == 1:
            return [1.0]

        temp = max(self.exploration_temperature, 1e-6)
        scores = [-float(efe) / temp for efe in efes]
        max_score = max(scores)
        exp_scores = [math.exp(max(-700.0, s - max_score)) for s in scores]
        total_exp = sum(exp_scores)
        if total_exp <= 0.0 or not math.isfinite(total_exp):
            softmax = [1.0 / n] * n
        else:
            softmax = [v / total_exp for v in exp_scores]

        eff_min = max(0.0, min(self.min_propensity, 1.0 / n))
        mix = eff_min * n
        return [(1.0 - mix) * p + eff_min for p in softmax]

    def evaluate_probes(
        self,
        risk_prob: float,
        *,
        domain: str = "default",
        exclude_ids: set[str] | frozenset[str] | None = None,
    ) -> list[ProbeValuation]:
        """Score available probes by epistemic gain, pragmatic value, and EFE."""
        risk_val = _validate_probability(risk_prob, "risk_prob")
        excluded = set(exclude_ids) if exclude_ids else set()
        candidates = [p for p in self.probes if p.probe_id not in excluded]
        if not candidates:
            return []

        stratum = self.conformal_crc.get_stratum(domain)
        abstention_width = max(0.0, float(stratum.get("abstention_width", 0.0)))

        p = _clamp_prob(risk_val)
        h_prior = _binary_entropy_bits(p)
        l_fail = self.failure_loss_usd * self.criticality * self.irreversibility
        l_block = max(0.0, min(l_fail * 0.5, self.failure_loss_usd * 0.25))
        prior_opt_loss = min(p * l_fail, l_block)

        raw_metrics: list[tuple[VerificationProbe, float, float, float, float, float, float, float]] = []
        efes: list[float] = []

        for probe in candidates:
            s = probe.sensitivity
            c = probe.specificity
            p_pos = p * s + (1.0 - p) * (1.0 - c)
            p_neg = 1.0 - p_pos
            post_pos = _clamp_prob((p * s) / max(p_pos, _PROB_EPS))
            post_neg = _clamp_prob((p * (1.0 - s)) / max(p_neg, _PROB_EPS))

            expected_h = p_pos * _binary_entropy_bits(post_pos) + p_neg * _binary_entropy_bits(post_neg)
            delta_h = max(0.0, h_prior - expected_h)
            epistemic_info_gain = delta_h * (1.0 + abstention_width)

            post_opt_loss = p_pos * min(post_pos * l_fail, l_block) + p_neg * min(
                post_neg * l_fail, l_block
            )
            pragmatic_risk_avoidance = max(0.0, prior_opt_loss - post_opt_loss)

            total_voi = epistemic_info_gain + pragmatic_risk_avoidance
            effective_cost = probe.cost_usd + probe.latency_ms * self.latency_weight_usd_per_ms
            net_voi = total_voi - effective_cost
            voi_per_dollar_ms = total_voi / max(
                (probe.cost_usd + 1e-6) * (probe.latency_ms + 1.0), 1e-12
            )
            efe = -total_voi + effective_cost

            raw_metrics.append(
                (
                    probe,
                    epistemic_info_gain,
                    pragmatic_risk_avoidance,
                    total_voi,
                    effective_cost,
                    net_voi,
                    voi_per_dollar_ms,
                    efe,
                )
            )
            efes.append(efe)

        propensities = self._compute_propensities(efes)

        valuations: list[ProbeValuation] = []
        for metrics, prop in zip(raw_metrics, propensities):
            (
                probe,
                epistemic_info_gain,
                pragmatic_risk_avoidance,
                total_voi,
                effective_cost,
                net_voi,
                voi_per_dollar_ms,
                efe,
            ) = metrics
            val = ProbeValuation(
                probe_id=probe.probe_id,
                domain=domain,
                epistemic_info_gain=epistemic_info_gain,
                pragmatic_risk_avoidance=pragmatic_risk_avoidance,
                total_voi=total_voi,
                effective_cost=effective_cost,
                net_voi=net_voi,
                voi_per_dollar_ms=voi_per_dollar_ms,
                expected_free_energy=efe,
                selection_propensity=prop,
            )
            valuations.append(val)
            self._last_valuations[probe.probe_id] = val

        valuations.sort(
            key=lambda v: (
                v.net_voi <= 0.0,
                -v.voi_per_dollar_ms,
                v.expected_free_energy,
                v.probe_id,
            )
        )
        return valuations

    def should_stop(
        self,
        risk_prob: float,
        *,
        domain: str = "default",
        exclude_ids: set[str] | frozenset[str] | None = None,
    ) -> tuple[bool, str, str]:
        """Determine whether sequential probing should stop and recommend a decision."""
        risk_val = _validate_probability(risk_prob, "risk_prob")
        stratum = self.conformal_crc.get_stratum(domain)
        tau = float(stratum.get("tau", 0.5))
        alarm_triggered = bool(stratum.get("alarm_triggered", False))
        safe_certified = bool(stratum.get("safe_certified", False))

        risk_ceiling = max(0.0, min(1.0, 1.0 - tau))
        decision_from_risk_and_tau = "hold" if risk_val >= risk_ceiling else "act"

        if alarm_triggered:
            return True, "grapa_certified_block", "hold"
        if safe_certified and risk_prob < risk_ceiling:
            return True, "grapa_certified_act", "act"

        valuations = self.evaluate_probes(
            risk_prob, domain=domain, exclude_ids=exclude_ids
        )
        if not valuations:
            return True, "probe_menu_exhausted", decision_from_risk_and_tau

        max_net_voi = max(v.net_voi for v in valuations)
        if max_net_voi <= 0.0:
            return True, "marginal_voi_exhausted", decision_from_risk_and_tau

        return False, "continue", "escalate"

    def select_next_probe(
        self,
        risk_prob: float,
        *,
        domain: str = "default",
        exclude_ids: set[str] | frozenset[str] | None = None,
    ) -> ProbeValuation | None:
        """Return the highest-ranked probe valuation with positive net VOI."""
        valuations = self.evaluate_probes(
            risk_prob, domain=domain, exclude_ids=exclude_ids
        )
        if not valuations:
            return None
        top = valuations[0]
        if top.net_voi <= 0.0:
            return None
        return top

    def record_observation(
        self,
        probe: VerificationProbe,
        observed_defect: bool,
        *,
        risk_prob: float,
        selection_propensity: float,
        domain: str | None = None,
        step: int = 1,
    ) -> tuple[float, ExperimentStepReceipt]:
        """Apply Bayes posterior update and feed IPW-weighted loss to conformal oracle."""
        eff_domain = domain if domain is not None else probe.domain
        prior = _clamp_prob(_validate_probability(risk_prob, "risk_prob"))
        prop = _validate_probability(selection_propensity, "selection_propensity")
        s = probe.sensitivity
        c = probe.specificity

        if observed_defect:
            num = prior * s
            den = num + (1.0 - prior) * (1.0 - c)
        else:
            num = prior * (1.0 - s)
            den = num + (1.0 - prior) * c
        posterior = _clamp_prob(num / max(den, _PROB_EPS))

        loss_observed = 1.0 if observed_defect else 0.0
        self.conformal_crc.update(
            eff_domain,
            loss_observed,
            propensity=prop,
            observed=True,
        )

        stratum = self.conformal_crc.get_stratum(eff_domain)
        cached = self._last_valuations.get(probe.probe_id)
        epistemic_gain = cached.epistemic_info_gain if cached is not None else 0.0
        pragmatic_gain = cached.pragmatic_risk_avoidance if cached is not None else 0.0
        net_voi = cached.net_voi if cached is not None else 0.0

        receipt = ExperimentStepReceipt(
            step=step,
            probe_id=probe.probe_id,
            domain=eff_domain,
            prior_risk_prob=prior,
            posterior_risk_prob=posterior,
            selection_propensity=float(selection_propensity),
            observed_defect=bool(observed_defect),
            loss_observed=loss_observed,
            epistemic_info_gain=epistemic_gain,
            pragmatic_risk_avoidance=pragmatic_gain,
            net_voi=net_voi,
            grapa_log_wealth=float(stratum.get("log_wealth", 0.0)),
            conformal_tau=float(stratum.get("tau", 0.5)),
            ts_utc=_utc_now_iso(),
        )
        return posterior, receipt

    def run_sequential_plan(
        self,
        initial_risk_prob: float,
        observe_fn: Callable[[VerificationProbe], bool],
        *,
        domain: str = "default",
        record_activation: bool = False,
        ops_dir: Path | str | None = None,
        consumer_id: str = "voi_planner.active_experiment_designer",
    ) -> SequentialExperimentPlanReceipt:
        """Execute a sequential active-inference verification experiment."""
        init_risk = _validate_probability(initial_risk_prob, "initial_risk_prob")
        probe_by_id = {p.probe_id: p for p in self.probes}
        used_ids: set[str] = set()
        steps: list[ExperimentStepReceipt] = []
        selected_probes: list[str] = []
        current_risk = _clamp_prob(init_risk)
        total_cost_usd = 0.0
        total_latency_ms = 0.0

        stop_reason = "probe_menu_exhausted"
        recommended_decision = "hold"

        step_num = 1
        while True:
            stop, stop_reason, recommended_decision = self.should_stop(
                current_risk, domain=domain, exclude_ids=used_ids
            )
            if stop:
                break

            valuation = self.select_next_probe(
                current_risk, domain=domain, exclude_ids=used_ids
            )
            if valuation is None:
                stop_reason = "marginal_voi_exhausted"
                stratum = self.conformal_crc.get_stratum(domain)
                tau = float(stratum.get("tau", 0.5))
                risk_ceiling = max(0.0, min(1.0, 1.0 - tau))
                recommended_decision = "hold" if current_risk >= risk_ceiling else "act"
                break

            probe = probe_by_id[valuation.probe_id]
            observed_defect = bool(observe_fn(probe))
            current_risk, step_receipt = self.record_observation(
                probe,
                observed_defect,
                risk_prob=current_risk,
                selection_propensity=valuation.selection_propensity,
                domain=domain,
                step=step_num,
            )
            used_ids.add(probe.probe_id)
            selected_probes.append(probe.probe_id)
            steps.append(step_receipt)
            total_cost_usd += probe.cost_usd
            total_latency_ms += probe.latency_ms
            step_num += 1

        final_stratum = self.conformal_crc.get_stratum(domain)
        grapa_log_wealth = float(final_stratum.get("log_wealth", 0.0))
        grapa_safe_log_wealth = float(final_stratum.get("safe_log_wealth", 0.0))
        grapa_alarm_triggered = bool(final_stratum.get("alarm_triggered", False))
        grapa_safe_certified = bool(final_stratum.get("safe_certified", False))
        conformal_tau = float(final_stratum.get("tau", 0.5))

        sig_payload: dict[str, Any] = {
            "schema_version": "ActiveExperimentPlanReceiptV1",
            "domain": domain,
            "stop_reason": stop_reason,
            "recommended_decision": recommended_decision,
            "initial_risk_prob": round(float(initial_risk_prob), 8),
            "final_risk_prob": round(current_risk, 8),
            "total_cost_usd": round(total_cost_usd, 10),
            "total_latency_ms": round(total_latency_ms, 6),
            "selected_probes": selected_probes,
            "outcomes": [s.observed_defect for s in steps],
            "grapa_log_wealth": round(grapa_log_wealth, 8),
            "grapa_safe_log_wealth": round(grapa_safe_log_wealth, 8),
            "grapa_alarm_triggered": grapa_alarm_triggered,
            "grapa_safe_certified": grapa_safe_certified,
            "conformal_tau": round(conformal_tau, 8),
            "conformal_backend": self.conformal_backend,
        }
        signature = _canonical_sha256(sig_payload)
        plan_id = f"voi-plan-{signature[:16]}"

        decision_contract, decision_effect = build_decision_envelope(
            _ORGAN_ID,
            consumer_id,
            _ACTIVATION_MECHANISM,
            before={"risk_prob": round(float(initial_risk_prob), 8)},
            after={
                "risk_prob": round(current_risk, 8),
                "stop_reason": stop_reason,
                "recommended_decision": recommended_decision,
                "selected_probes": list(selected_probes),
            },
            receipt_id=plan_id,
            provenance="live_execution",
            effective=True,
        )

        if record_activation:
            try:
                record_organ_activation(
                    _ORGAN_ID,
                    phase="runtime",
                    invoked=True,
                    effective=True,
                    latency_ms=total_latency_ms,
                    ops_dir=ops_dir,
                    provenance="live_execution",
                    decision_contract=decision_contract,
                    decision_effect=decision_effect,
                    detail={
                        "plan_id": plan_id,
                        "domain": domain,
                        "stop_reason": stop_reason,
                        "recommended_decision": recommended_decision,
                        "selected_probes": list(selected_probes),
                    },
                )
            except Exception:  # noqa: BLE001, S110
                pass

        return SequentialExperimentPlanReceipt(
            plan_id=plan_id,
            domain=domain,
            stop_reason=stop_reason,
            recommended_decision=recommended_decision,
            initial_risk_prob=float(initial_risk_prob),
            final_risk_prob=current_risk,
            total_cost_usd=total_cost_usd,
            total_latency_ms=total_latency_ms,
            steps=steps,
            selected_probes=selected_probes,
            grapa_log_wealth=grapa_log_wealth,
            grapa_safe_log_wealth=grapa_safe_log_wealth,
            grapa_alarm_triggered=grapa_alarm_triggered,
            grapa_safe_certified=grapa_safe_certified,
            conformal_tau=conformal_tau,
            conformal_backend=self.conformal_backend,
            signature=signature,
            decision_contract=decision_contract,
            decision_effect=decision_effect,
        )

    def design_plan_preview(
        self,
        initial_risk_prob: float,
        *,
        domain: str = "default",
    ) -> dict[str, Any]:
        """Return a non-mutating preview of ranked probes and stopping decision."""
        init_risk = _validate_probability(initial_risk_prob, "initial_risk_prob")
        stop, stop_reason, recommended_decision = self.should_stop(
            init_risk, domain=domain
        )
        valuations = self.evaluate_probes(init_risk, domain=domain)
        stratum = self.conformal_crc.get_stratum(domain)
        return {
            "domain": domain,
            "initial_risk_prob": init_risk,
            "should_stop": stop,
            "stop_reason": stop_reason,
            "recommended_decision": recommended_decision,
            "conformal_tau": float(stratum.get("tau", 0.5)),
            "conformal_backend": self.conformal_backend,
            "ranked_probes": [v.to_dict() for v in valuations],
        }

    def design_minimal_experiment(
        self,
        *,
        target_id: str,
        risk_prob: float,
        hypothesis: str | None = None,
        falsification_condition: str | None = None,
        budget_usd: float | None = None,
        horizon: int = 1,
        domain: str = "default",
        exclude_ids: set[str] | frozenset[str] | None = None,
    ) -> FalsifiableExperimentSpec:
        """Design a minimal, falsifiable verification experiment for a target."""
        cleaned_target = target_id.strip() if isinstance(target_id, str) else ""
        if not cleaned_target:
            raise ValueError("target_id must be a non-empty string.")
        risk_val = _validate_probability(risk_prob, "risk_prob")
        if isinstance(horizon, bool) or not isinstance(horizon, int) or horizon < 1:
            raise ValueError(f"horizon must be an int >= 1, got {horizon!r}.")
        if budget_usd is not None:
            budget_val: float | None = _validate_non_negative_float(budget_usd, "budget_usd")
        else:
            budget_val = None

        valuations = self.evaluate_probes(
            risk_val, domain=domain, exclude_ids=exclude_ids
        )
        if not valuations:
            raise ValueError("No verification probes available to design experiment.")

        probe_by_id = {p.probe_id: p for p in self.probes}
        if budget_val is not None:
            affordable = [
                v
                for v in valuations
                if probe_by_id[v.probe_id].cost_usd <= budget_val + 1e-12
            ]
            if not affordable:
                cheapest_val = min(
                    valuations,
                    key=lambda v: (probe_by_id[v.probe_id].cost_usd, v.probe_id),
                )
                affordable = [cheapest_val]
        else:
            affordable = valuations

        positive_affordable = [v for v in affordable if v.net_voi > 0.0]
        if positive_affordable:
            chosen_valuation = positive_affordable[0]
        else:
            chosen_valuation = max(
                affordable,
                key=lambda v: (v.net_voi, -probe_by_id[v.probe_id].cost_usd),
            )

        probe = probe_by_id[chosen_valuation.probe_id]
        eff_hypothesis = (
            hypothesis.strip()
            if isinstance(hypothesis, str) and hypothesis.strip()
            else (
                f"Target '{cleaned_target}' meets quality bar under probe "
                f"'{probe.probe_id}' (prior risk {float(risk_prob):.2f})."
            )
        )
        eff_falsification = (
            falsification_condition.strip()
            if isinstance(falsification_condition, str)
            and falsification_condition.strip()
            else (
                f"Probe '{probe.probe_id}' observes a defect "
                f"(sensitivity={probe.sensitivity:.2f}, specificity={probe.specificity:.2f}) "
                f"raising posterior risk above conformal threshold."
            )
        )

        id_payload: dict[str, Any] = {
            "schema_version": "FalsifiableExperimentSpecV1",
            "target_id": cleaned_target,
            "probe_id": probe.probe_id,
            "horizon": horizon,
            "domain": domain,
            "risk_prob": round(float(risk_prob), 8),
            "hypothesis": eff_hypothesis,
            "falsification_condition": eff_falsification,
        }
        experiment_id = f"exp-{_canonical_sha256(id_payload)[:16]}"

        return FalsifiableExperimentSpec(
            experiment_id=experiment_id,
            target_id=cleaned_target,
            hypothesis=eff_hypothesis,
            falsification_condition=eff_falsification,
            cost_estimate=probe.cost_usd,
            latency_estimate_ms=probe.latency_ms,
            expected_voi_lift=chosen_valuation.net_voi,
            probe_id=probe.probe_id,
            horizon=horizon,
            domain=domain,
        )

    def plan_multi_horizon_experiments(
        self,
        *,
        bets: Sequence[Any],
        budget_usd: float,
        budget_seconds: float | None = None,
        min_voi_per_dollar_second: float = 0.0,
        domain: str = "default",
    ) -> dict[str, Any]:
        """Rank multi-horizon engineering bets and design falsifiable experiments."""
        budget_val = _validate_non_negative_float(budget_usd, "budget_usd")
        budget_sec_val = (
            _validate_non_negative_float(budget_seconds, "budget_seconds")
            if budget_seconds is not None
            else None
        )
        min_voi_val = _validate_non_negative_float(
            min_voi_per_dollar_second, "min_voi_per_dollar_second"
        )
        from fractalpus.voi_planner.budgeted_multi_horizon_voi import (
            BudgetedMultiHorizonVOI,
        )

        ranking = BudgetedMultiHorizonVOI().rank_engineering_bets(
            bets,
            budget_usd=budget_val,
            budget_seconds=budget_sec_val,
            min_voi_per_dollar_second=min_voi_val,
        )
        bet_map = {getattr(b, "bet_id", ""): b for b in bets}
        experiments: list[FalsifiableExperimentSpec] = []
        for ev in ranking.selected_bets:
            bet = bet_map.get(ev.bet_id)
            prior_success = float(getattr(bet, "prior_success_prob", 0.5)) if bet is not None else 0.5
            risk_prob = min(1.0, max(0.0, 1.0 - prior_success))
            experiments.append(
                self.design_minimal_experiment(
                    target_id=ev.bet_id,
                    risk_prob=risk_prob,
                    budget_usd=ev.cost_usd,
                    horizon=ev.horizon,
                    domain=domain,
                )
            )
        return {
            "ranking": ranking.to_dict(),
            "experiments": [exp.to_dict() for exp in experiments],
        }
