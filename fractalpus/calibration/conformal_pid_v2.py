"""Conformal PID v2 controller with bounded-loss CRC and 3-outcome gating.

Pure Python 3.10+ stdlib implementation (zero numpy/scipy dependencies).
Implements the online PID quantile update rule from Angelopoulos et al. (2023)
with saturating integral term, conditional anti-windup, finite-sample Conformal
Risk Control (CRC) per risk tier, and adaptive 3-outcome ``act`` / ``hold`` /
``escalate`` decision gating.

Emits 4-gate-compliant ``DecisionContractV1`` and ``DecisionEffectV1`` receipt
dicts on every decision and threshold update. Persists to the capability ledger
ONLY when an explicit ``ops_dir`` is supplied.
"""

from __future__ import annotations

# wiring-exempt: reason="Staged WN2-03 (#2157) library organ; external live wiring deferred to follow-on integration lane outside disjoint 4-file slice" expiry=2027-01-15

from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
import math
from pathlib import Path
from typing import Any
import uuid

from fractalpus.conformal_gate import (
    FAIL_CLOSED_JEV_STATUSES,
    RISK_TIERS,
    _clip,
    _is_valid_number,
)
from fractalpus.effective_work import (
    DECISION_CONTRACT_SCHEMA,
    DECISION_EFFECT_SCHEMA,
    VALID_PROVENANCES,
    normalize_provenance,
)

PRODUCER_ID = "calibration.conformal_pid_v2"
DEFAULT_CONSUMER_ID = "verification_ladder_gate"
_HIGH_RISK_TIERS: frozenset[str] = frozenset({"gh_ui", "core_bus_hooks_security"})
_PLACEHOLDER_CONSUMERS: frozenset[str] = frozenset(
    {"", "none", "n/a", "na", "null", "unknown", "self", "producer", "tbd"}
)
VALID_ACTIONS: frozenset[str] = frozenset({"act", "hold", "escalate"})

__all__ = [
    "DEFAULT_CONSUMER_ID",
    "PRODUCER_ID",
    "VALID_ACTIONS",
    "ConformalGateV2",
    "ConformalPIDController",
    "PIDDecision",
    "PIDTierConfig",
    "PIDUpdateReceipt",
]


def _validate_finite(value: Any, name: str) -> float:
    if not _is_valid_number(value):
        raise ValueError(f"{name} must be a finite non-bool number, got {value!r}")
    return float(value)


def _validate_positive_int(value: Any, name: str, *, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}, got {value!r}")
    return int(value)


def _validate_consumer_id(consumer_id: str) -> str:
    if not isinstance(consumer_id, str):
        raise ValueError("consumer_id must be a non-empty string")
    cleaned = consumer_id.strip()
    if cleaned.lower() in _PLACEHOLDER_CONSUMERS:
        raise ValueError(
            f"consumer_id must be a non-placeholder actor, got {consumer_id!r}"
        )
    if cleaned == PRODUCER_ID:
        raise ValueError(f"consumer_id must differ from producer_id ({PRODUCER_ID!r})")
    return cleaned


def _validate_provenance(provenance: str) -> str:
    if not isinstance(provenance, str) or provenance.strip() not in VALID_PROVENANCES:
        raise ValueError(
            f"provenance must be one of {sorted(VALID_PROVENANCES)}, got {provenance!r}"
        )
    return normalize_provenance(provenance.strip())


def _build_receipt_payloads(
    *,
    consumer_id: str,
    activation_mechanism: str,
    changed: bool,
    before: Any,
    after: Any,
    receipt_id: str,
    provenance: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    canonical_prov = _validate_provenance(provenance)
    contract: dict[str, Any] = {
        "schema_version": DECISION_CONTRACT_SCHEMA,
        "producer_id": PRODUCER_ID,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect: dict[str, Any] = {
        "schema_version": DECISION_EFFECT_SCHEMA,
        "producer_id": PRODUCER_ID,
        "claimed_state": "EFFECTIVE" if changed else "INVOKED",
        "provenance": canonical_prov,
        "crash_count": 0,
        "behavioral_delta": {
            "changed": bool(changed),
            "before": before,
            "after": after,
            "receipt_id": receipt_id,
        },
    }
    return contract, effect


def _maybe_emit_ledger(
    *,
    ops_dir: Path | str | None,
    phase: str,
    changed: bool,
    provenance: str,
    contract: dict[str, Any],
    effect: dict[str, Any],
    detail: dict[str, Any],
) -> None:
    if ops_dir is None:
        return
    from fractalpus.octopus_ledger.emitter import record_organ_activation

    record_organ_activation(
        PRODUCER_ID,
        ops_dir=ops_dir,
        phase=phase,
        invoked=True,
        effective=changed,
        provenance=provenance,
        detail=detail,
        decision_contract=contract,
        decision_effect=effect,
    )


def _median(values: list[float]) -> float:
    s = sorted(values)
    n = len(s)
    mid = n // 2
    if n % 2 == 1:
        return s[mid]
    return 0.5 * (s[mid - 1] + s[mid])


def _mad(values: list[float]) -> float:
    if len(values) < 2:
        return 0.0
    med = _median(values)
    return _median([abs(v - med) for v in values])


@dataclass(frozen=True)
class PIDTierConfig:
    """Validated PID + CRC configuration for a single risk tier."""

    alpha_target: float = 0.10
    eta: float = 0.04
    k_i: float = 0.002
    k_d: float = 0.005
    r_i_scale: float = 1.0
    c_sat: float = 5.0
    integral_limit: float = 10.0
    q_init: float = 0.5
    q_min: float = 0.0
    q_max: float = 1.0
    max_loss: float = 1.0
    window_size: int = 200
    n_min: int = 10
    hold_band_ratio: float = 0.12
    min_band: float = 0.02
    mad_scale: float = 0.5

    def __post_init__(self) -> None:
        alpha = _validate_finite(self.alpha_target, "alpha_target")
        if not (0.0 < alpha < 1.0):
            raise ValueError(f"alpha_target must be in (0, 1), got {alpha!r}")
        eta = _validate_finite(self.eta, "eta")
        if eta < 0.0:
            raise ValueError(f"eta must be >= 0, got {eta!r}")
        k_i = _validate_finite(self.k_i, "k_i")
        if k_i < 0.0:
            raise ValueError(f"k_i must be >= 0, got {k_i!r}")
        k_d = _validate_finite(self.k_d, "k_d")
        if k_d < 0.0:
            raise ValueError(f"k_d must be >= 0, got {k_d!r}")
        r_i_scale = _validate_finite(self.r_i_scale, "r_i_scale")
        if r_i_scale < 0.0:
            raise ValueError(f"r_i_scale must be >= 0, got {r_i_scale!r}")
        c_sat = _validate_finite(self.c_sat, "c_sat")
        if c_sat <= 0.0:
            raise ValueError(f"c_sat must be > 0, got {c_sat!r}")
        integral_limit = _validate_finite(self.integral_limit, "integral_limit")
        if integral_limit <= 0.0:
            raise ValueError(f"integral_limit must be > 0, got {integral_limit!r}")
        q_min = _validate_finite(self.q_min, "q_min")
        q_max = _validate_finite(self.q_max, "q_max")
        if not (q_min < q_max):
            raise ValueError(f"must satisfy q_min < q_max, got [{q_min}, {q_max}]")
        q_init = _validate_finite(self.q_init, "q_init")
        if not (q_min <= q_init <= q_max):
            raise ValueError(f"q_init={q_init} must be in [{q_min}, {q_max}]")
        max_loss = _validate_finite(self.max_loss, "max_loss")
        if max_loss <= 0.0:
            raise ValueError(f"max_loss must be > 0, got {max_loss!r}")
        _validate_positive_int(self.window_size, "window_size", minimum=1)
        _validate_positive_int(self.n_min, "n_min", minimum=1)
        hold_band_ratio = _validate_finite(self.hold_band_ratio, "hold_band_ratio")
        if hold_band_ratio < 0.0:
            raise ValueError(f"hold_band_ratio must be >= 0, got {hold_band_ratio!r}")
        min_band = _validate_finite(self.min_band, "min_band")
        if min_band < 0.0:
            raise ValueError(f"min_band must be >= 0, got {min_band!r}")
        mad_scale = _validate_finite(self.mad_scale, "mad_scale")
        if mad_scale < 0.0:
            raise ValueError(f"mad_scale must be >= 0, got {mad_scale!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "alpha_target": float(self.alpha_target),
            "eta": float(self.eta),
            "k_i": float(self.k_i),
            "k_d": float(self.k_d),
            "r_i_scale": float(self.r_i_scale),
            "c_sat": float(self.c_sat),
            "integral_limit": float(self.integral_limit),
            "q_init": float(self.q_init),
            "q_min": float(self.q_min),
            "q_max": float(self.q_max),
            "max_loss": float(self.max_loss),
            "window_size": int(self.window_size),
            "n_min": int(self.n_min),
            "hold_band_ratio": float(self.hold_band_ratio),
            "min_band": float(self.min_band),
            "mad_scale": float(self.mad_scale),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PIDTierConfig:
        if not isinstance(data, Mapping):
            raise ValueError("PIDTierConfig data must be a mapping")
        return cls(
            alpha_target=data["alpha_target"],
            eta=data["eta"],
            k_i=data["k_i"],
            k_d=data["k_d"],
            r_i_scale=data["r_i_scale"],
            c_sat=data["c_sat"],
            integral_limit=data["integral_limit"],
            q_init=data["q_init"],
            q_min=data["q_min"],
            q_max=data["q_max"],
            max_loss=data["max_loss"],
            window_size=data["window_size"],
            n_min=data["n_min"],
            hold_band_ratio=data["hold_band_ratio"],
            min_band=data["min_band"],
            mad_scale=data["mad_scale"],
        )


@dataclass(frozen=True)
class PIDDecision:
    """3-outcome calibrated decision with DecisionContractV1/DecisionEffectV1 receipts."""

    risk_tier: str
    nonconformity_score: float
    action: str
    quantile: float
    act_threshold: float
    escalate_threshold: float
    ambiguity_band: float
    alpha_target: float
    n_samples: int
    reason: str
    jev_status: str
    receipt_id: str
    provenance: str
    decision_contract: dict[str, Any]
    decision_effect: dict[str, Any]

    @property
    def should_escalate(self) -> bool:
        return self.action == "escalate"

    def to_dict(self) -> dict[str, Any]:
        return {
            "producer_id": PRODUCER_ID,
            "provenance": self.provenance,
            "invoked": True,
            "risk_tier": self.risk_tier,
            "nonconformity_score": (
                float(self.nonconformity_score)
                if _is_valid_number(self.nonconformity_score)
                else None
            ),
            "action": self.action,
            "quantile": float(self.quantile),
            "act_threshold": float(self.act_threshold),
            "escalate_threshold": float(self.escalate_threshold),
            "ambiguity_band": float(self.ambiguity_band),
            "alpha_target": float(self.alpha_target),
            "n_samples": int(self.n_samples),
            "reason": self.reason,
            "jev_status": self.jev_status,
            "receipt_id": self.receipt_id,
            "decision_contract": dict(self.decision_contract),
            "decision_effect": dict(self.decision_effect),
        }


@dataclass(frozen=True)
class PIDUpdateReceipt:
    """Receipt emitted after a single online Conformal PID update step."""

    risk_tier: str
    step: int
    nonconformity_score: float
    err_t: float
    loss_t: float
    q_before: float
    q_after: float
    p_term: float
    i_term: float
    d_term: float
    integral_err: float
    alpha_target: float
    anti_windup_active: bool
    receipt_id: str
    provenance: str
    decision_contract: dict[str, Any]
    decision_effect: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "producer_id": PRODUCER_ID,
            "provenance": self.provenance,
            "invoked": True,
            "risk_tier": self.risk_tier,
            "step": int(self.step),
            "nonconformity_score": float(self.nonconformity_score),
            "err_t": float(self.err_t),
            "loss_t": float(self.loss_t),
            "q_before": float(self.q_before),
            "q_after": float(self.q_after),
            "p_term": float(self.p_term),
            "i_term": float(self.i_term),
            "d_term": float(self.d_term),
            "integral_err": float(self.integral_err),
            "alpha_target": float(self.alpha_target),
            "anti_windup_active": bool(self.anti_windup_active),
            "receipt_id": self.receipt_id,
            "decision_contract": dict(self.decision_contract),
            "decision_effect": dict(self.decision_effect),
        }


@dataclass
class _PIDTierState:
    config: PIDTierConfig
    q: float
    integral_err: float = 0.0
    prev_err: float | None = None
    step_count: int = 0
    total_err: float = 0.0
    total_loss: float = 0.0
    history: deque[tuple[float, float]] | None = None

    def __post_init__(self) -> None:
        if self.history is None:
            self.history = deque(maxlen=self.config.window_size)


class ConformalPIDController:
    """Online per-risk-tier Conformal PID controller with bounded-loss CRC."""

    def __init__(
        self,
        *,
        default_config: PIDTierConfig | None = None,
        tier_configs: Mapping[str, PIDTierConfig] | None = None,
        consumer_id: str = DEFAULT_CONSUMER_ID,
        risk_tiers: tuple[str, ...] = RISK_TIERS,
    ) -> None:
        self.consumer_id = _validate_consumer_id(consumer_id)
        if not risk_tiers:
            raise ValueError("risk_tiers must be non-empty")
        self.risk_tiers: tuple[str, ...] = tuple(risk_tiers)
        base_cfg = default_config if default_config is not None else PIDTierConfig()
        if not isinstance(base_cfg, PIDTierConfig):
            raise TypeError("default_config must be a PIDTierConfig instance")
        self.default_config = base_cfg

        resolved_configs: dict[str, PIDTierConfig] = {
            tier: base_cfg for tier in self.risk_tiers
        }
        if tier_configs is not None:
            for tier, cfg in tier_configs.items():
                if tier not in resolved_configs:
                    raise ValueError(f"unknown risk_tier in tier_configs: {tier!r}")
                if not isinstance(cfg, PIDTierConfig):
                    raise TypeError(f"tier_configs[{tier!r}] must be a PIDTierConfig")
                resolved_configs[tier] = cfg

        self._tiers: dict[str, _PIDTierState] = {
            tier: _PIDTierState(config=cfg, q=cfg.q_init)
            for tier, cfg in resolved_configs.items()
        }

    def _get_tier(self, risk_tier: str) -> _PIDTierState:
        if risk_tier not in self._tiers:
            raise ValueError(f"unknown risk_tier: {risk_tier!r}")
        return self._tiers[risk_tier]

    def quantile_for(self, risk_tier: str) -> float:
        """Return the current PID quantile ``q_t`` for a risk tier."""
        return float(self._get_tier(risk_tier).q)

    def _compute_ambiguity_band(
        self, state: _PIDTierState, extra_ambiguity: float = 0.0
    ) -> float:
        cfg = state.config
        assert state.history is not None
        scores = [s for s, _ in state.history]
        base_band = cfg.hold_band_ratio * max(abs(state.q), cfg.min_band)
        disp_band = cfg.mad_scale * _mad(scores) if len(scores) >= 4 else 0.0
        band = max(cfg.min_band, base_band, disp_band) + extra_ambiguity
        return float(_clip(band, 0.0, cfg.q_max - cfg.q_min))

    def _r_i(self, cfg: PIDTierConfig, integral_err: float) -> float:
        return cfg.r_i_scale * math.tanh(integral_err / cfg.c_sat)

    def evaluate(
        self,
        risk_tier: str,
        nonconformity_score: float,
        *,
        jev_status: str = "ok",
        ambiguity: float = 0.0,
        provenance: str = "live_execution",
        ops_dir: Path | str | None = None,
    ) -> PIDDecision:
        """Evaluate a score into ``act`` / ``hold`` / ``escalate`` with receipts."""
        state = self._get_tier(risk_tier)
        cfg = state.config
        assert state.history is not None
        n_samples = len(state.history)
        canonical_prov = _validate_provenance(provenance)
        receipt_id = uuid.uuid4().hex

        score_valid = _is_valid_number(nonconformity_score)
        score_val = float(nonconformity_score) if score_valid else math.nan
        amb_valid = _is_valid_number(ambiguity) and float(ambiguity) >= 0.0
        amb_val = float(ambiguity) if amb_valid else 0.0

        band = self._compute_ambiguity_band(state, extra_ambiguity=amb_val)
        escalate_threshold = float(state.q)
        act_threshold = float(max(cfg.q_min, state.q - band))

        if not isinstance(jev_status, str):
            action = "escalate"
            reason = "invalid_jev_status"
        elif jev_status in FAIL_CLOSED_JEV_STATUSES:
            action = "escalate"
            reason = f"jev_status_{jev_status}"
        elif not score_valid:
            action = "escalate"
            reason = "invalid_score"
        elif not amb_valid:
            action = "escalate"
            reason = "invalid_ambiguity"
        elif n_samples < cfg.n_min or state.step_count < cfg.n_min:
            if risk_tier in _HIGH_RISK_TIERS:
                action = "escalate"
                reason = "cold_start_high_risk"
            else:
                action = "hold"
                reason = "cold_start"
        elif score_val <= act_threshold:
            action = "act"
            reason = "within_act_bound"
        elif score_val <= escalate_threshold:
            action = "hold"
            reason = "within_ambiguity_band"
        else:
            action = "escalate"
            reason = "nonconformity_exceeds_quantile"

        changed = action != "act"
        contract, effect = _build_receipt_payloads(
            consumer_id=self.consumer_id,
            activation_mechanism="conformal_pid_v2.evaluate",
            changed=changed,
            before="act",
            after=action,
            receipt_id=receipt_id,
            provenance=canonical_prov,
        )
        _maybe_emit_ledger(
            ops_dir=ops_dir,
            phase="conformal_pid_v2.evaluate",
            changed=changed,
            provenance=canonical_prov,
            contract=contract,
            effect=effect,
            detail={
                "risk_tier": risk_tier,
                "action": action,
                "reason": reason,
                "quantile": escalate_threshold,
                "act_threshold": act_threshold,
                "escalate_threshold": escalate_threshold,
                "ambiguity_band": band,
            },
        )
        return PIDDecision(
            risk_tier=risk_tier,
            nonconformity_score=score_val,
            action=action,
            quantile=escalate_threshold,
            act_threshold=act_threshold,
            escalate_threshold=escalate_threshold,
            ambiguity_band=band,
            alpha_target=cfg.alpha_target,
            n_samples=n_samples,
            reason=reason,
            jev_status=jev_status,
            receipt_id=receipt_id,
            provenance=canonical_prov,
            decision_contract=contract,
            decision_effect=effect,
        )

    def update(
        self,
        risk_tier: str,
        nonconformity_score: float,
        *,
        is_error: bool | None = None,
        loss: float | None = None,
        provenance: str = "live_execution",
        ops_dir: Path | str | None = None,
    ) -> PIDUpdateReceipt:
        """Apply one exact Angelopoulos et al. (2023) Conformal PID update step."""
        state = self._get_tier(risk_tier)
        cfg = state.config
        assert state.history is not None
        score_val = _validate_finite(nonconformity_score, "nonconformity_score")
        canonical_prov = _validate_provenance(provenance)

        if loss is not None:
            loss_val = _validate_finite(loss, "loss")
            if not (0.0 <= loss_val <= cfg.max_loss):
                raise ValueError(f"loss={loss_val} must be in [0, {cfg.max_loss}]")
            err_t = loss_val / cfg.max_loss
            crc_loss = loss_val
        elif is_error is not None:
            if not isinstance(is_error, bool):
                raise ValueError(f"is_error must be a bool or None, got {is_error!r}")
            err_t = 1.0 if is_error else 0.0
            loss_val = err_t * cfg.max_loss
            # Keep full max_loss for counterfactual CRC evaluation across thresholds.
            crc_loss = cfg.max_loss
        else:
            err_t = 1.0 if score_val > state.q else 0.0
            loss_val = err_t * cfg.max_loss
            # Keep full max_loss so crc_empirical_risk(tier, q) evaluates counterfactual misses.
            crc_loss = cfg.max_loss

        q_before = state.q
        err_diff = err_t - cfg.alpha_target

        # Conditional anti-windup: stop integrating when saturated in same direction
        at_upper_sat = q_before >= cfg.q_max and err_diff > 0.0
        at_lower_sat = q_before <= cfg.q_min and err_diff < 0.0
        anti_windup_active = False
        if at_upper_sat or at_lower_sat:
            new_integral = state.integral_err
            anti_windup_active = True
        else:
            raw_integral = state.integral_err + err_diff
            new_integral = _clip(raw_integral, -cfg.integral_limit, cfg.integral_limit)
            anti_windup_active = new_integral != raw_integral

        d_err = 0.0 if state.prev_err is None else (err_t - state.prev_err)
        p_term = cfg.eta * err_diff
        i_term = cfg.k_i * self._r_i(cfg, new_integral)
        d_term = cfg.k_d * d_err

        raw_q_after = q_before + p_term + i_term + d_term
        if not math.isfinite(raw_q_after):
            raise ValueError(
                f"PID quantile update produced non-finite value {raw_q_after!r} "
                f"(q_before={q_before!r}, p={p_term!r}, i={i_term!r}, d={d_term!r})"
            )
        q_after = _clip(raw_q_after, cfg.q_min, cfg.q_max)

        state.q = q_after
        state.integral_err = new_integral
        state.prev_err = err_t
        state.step_count += 1
        state.total_err += err_t
        state.total_loss += loss_val
        state.history.append((score_val, crc_loss))

        receipt_id = uuid.uuid4().hex
        before_val = round(q_before, 8)
        after_val = round(q_after, 8)
        changed = after_val != before_val
        contract, effect = _build_receipt_payloads(
            consumer_id=self.consumer_id,
            activation_mechanism="conformal_pid_v2.update",
            changed=changed,
            before=before_val,
            after=after_val,
            receipt_id=receipt_id,
            provenance=canonical_prov,
        )
        _maybe_emit_ledger(
            ops_dir=ops_dir,
            phase="conformal_pid_v2.update",
            changed=changed,
            provenance=canonical_prov,
            contract=contract,
            effect=effect,
            detail={
                "risk_tier": risk_tier,
                "step": state.step_count,
                "q_before": q_before,
                "q_after": q_after,
                "err_t": err_t,
                "loss_t": loss_val,
                "anti_windup_active": anti_windup_active,
            },
        )
        return PIDUpdateReceipt(
            risk_tier=risk_tier,
            step=state.step_count,
            nonconformity_score=score_val,
            err_t=err_t,
            loss_t=loss_val,
            q_before=q_before,
            q_after=q_after,
            p_term=p_term,
            i_term=i_term,
            d_term=d_term,
            integral_err=new_integral,
            alpha_target=cfg.alpha_target,
            anti_windup_active=anti_windup_active,
            receipt_id=receipt_id,
            provenance=canonical_prov,
            decision_contract=contract,
            decision_effect=effect,
        )

    def crc_empirical_risk(
        self,
        risk_tier: str,
        threshold: float | None = None,
    ) -> float | None:
        """Compute finite-sample CRC upper bound for a tier's sliding window.

        Bound: ``(sum_{i=1}^n L_i(q) + max_loss) / ((n + 1) * max_loss)`` where
        ``L_i(q) = loss_i`` if ``score_i > q`` else ``0.0``.
        """
        state = self._get_tier(risk_tier)
        cfg = state.config
        assert state.history is not None
        n = len(state.history)
        if n == 0:
            return None
        q = state.q if threshold is None else _validate_finite(threshold, "threshold")
        loss_sum = sum(loss for score, loss in state.history if score > q)
        bound = (loss_sum + cfg.max_loss) / ((n + 1) * cfg.max_loss)
        if not math.isfinite(bound):
            raise ValueError(
                f"CRC empirical risk bound is non-finite: {bound!r} "
                f"(loss_sum={loss_sum!r}, n={n}, max_loss={cfg.max_loss!r})"
            )
        return bound

    def crc_threshold_for(self, risk_tier: str) -> float | None:
        """Return smallest threshold in ``[q_min, q_max]`` achieving CRC bound <= alpha_target, else None."""
        state = self._get_tier(risk_tier)
        cfg = state.config
        assert state.history is not None
        n = len(state.history)
        if n < cfg.n_min:
            return None
        candidates = sorted(
            {_clip(score, cfg.q_min, cfg.q_max) for score, _ in state.history}
            | {float(cfg.q_max)}
        )
        for cand in candidates:
            bound = self.crc_empirical_risk(risk_tier, threshold=cand)
            if bound is not None and bound <= cfg.alpha_target:
                return float(cand)
        return None

    def reset(self, risk_tier: str | None = None) -> None:
        """Reset state for one tier or all tiers."""
        targets = (
            [self._get_tier(risk_tier)]
            if risk_tier is not None
            else list(self._tiers.values())
        )
        for state in targets:
            state.q = state.config.q_init
            state.integral_err = 0.0
            state.prev_err = None
            state.step_count = 0
            state.total_err = 0.0
            state.total_loss = 0.0
            if state.history is not None:
                state.history.clear()

    def summary(self, risk_tier: str | None = None) -> dict[str, Any]:
        """Return summary statistics for one tier or all tiers."""
        if risk_tier is not None:
            state = self._get_tier(risk_tier)
            cfg = state.config
            assert state.history is not None
            emp_err = (
                (state.total_err / state.step_count) if state.step_count > 0 else 0.0
            )
            mean_loss = (
                (state.total_loss / state.step_count) if state.step_count > 0 else 0.0
            )
            band = self._compute_ambiguity_band(state)
            return {
                "risk_tier": risk_tier,
                "step_count": state.step_count,
                "n_window": len(state.history),
                "empirical_err": emp_err,
                "alpha_target": cfg.alpha_target,
                "error_gap": emp_err - cfg.alpha_target,
                "integral_err": state.integral_err,
                "mean_loss": mean_loss,
                "quantile": state.q,
                "act_threshold": float(max(cfg.q_min, state.q - band)),
                "escalate_threshold": float(state.q),
                "ambiguity_band": band,
                "crc_risk_at_q": self.crc_empirical_risk(risk_tier),
                "crc_threshold": self.crc_threshold_for(risk_tier),
            }
        return {tier: self.summary(tier) for tier in self.risk_tiers}

    def to_dict(self) -> dict[str, Any]:
        """Serialize controller config and per-tier state to a JSON-compatible dict."""
        return {
            "producer_id": PRODUCER_ID,
            "consumer_id": self.consumer_id,
            "risk_tiers": list(self.risk_tiers),
            "default_config": self.default_config.to_dict(),
            "tiers": {
                tier: {
                    "config": state.config.to_dict(),
                    "q": float(state.q),
                    "integral_err": float(state.integral_err),
                    "prev_err": None
                    if state.prev_err is None
                    else float(state.prev_err),
                    "step_count": int(state.step_count),
                    "total_err": float(state.total_err),
                    "total_loss": float(state.total_loss),
                    "history": [
                        [float(s), float(loss)] for s, loss in (state.history or ())
                    ],
                }
                for tier, state in self._tiers.items()
            },
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ConformalPIDController:
        """Reconstruct a controller from a serialized dict with strict validation."""
        if not isinstance(data, Mapping):
            raise ValueError("data must be a mapping")
        if "default_config" not in data:
            raise ValueError("default_config is required")
        default_cfg = PIDTierConfig.from_dict(data["default_config"])
        tiers_raw = data.get("tiers")
        if not isinstance(tiers_raw, Mapping):
            raise ValueError("tiers must be a mapping")
        raw_risk_tiers = data.get("risk_tiers", list(tiers_raw.keys()))
        if isinstance(raw_risk_tiers, (str, bytes)) or not isinstance(
            raw_risk_tiers, (list, tuple)
        ):
            raise ValueError("risk_tiers must be a list or tuple of tier names")
        risk_tiers = tuple(raw_risk_tiers)
        if len(risk_tiers) != len(set(risk_tiers)):
            raise ValueError("risk_tiers must not contain duplicates")
        if set(tiers_raw.keys()) != set(risk_tiers):
            raise ValueError("tiers keys must match risk_tiers exactly")
        tier_configs: dict[str, PIDTierConfig] = {}
        for tier, tdata in tiers_raw.items():
            if not isinstance(tdata, Mapping):
                raise ValueError(f"tiers[{tier!r}] must be a mapping")
            if "config" not in tdata:
                raise ValueError(f"tiers[{tier!r}].config is required")
            if "q" not in tdata:
                raise ValueError(f"tiers[{tier!r}].q is required")
            tier_configs[tier] = PIDTierConfig.from_dict(tdata["config"])
        ctrl = cls(
            default_config=default_cfg,
            tier_configs=tier_configs,
            consumer_id=data.get("consumer_id", DEFAULT_CONSUMER_ID),
            risk_tiers=risk_tiers,
        )
        for tier, tdata in tiers_raw.items():
            state = ctrl._get_tier(tier)
            cfg = state.config
            q_val = _validate_finite(tdata["q"], f"tiers[{tier!r}].q")
            if not (cfg.q_min <= q_val <= cfg.q_max):
                raise ValueError(
                    f"tiers[{tier!r}].q={q_val} must be in [{cfg.q_min}, {cfg.q_max}]"
                )
            integral_err = _validate_finite(
                tdata.get("integral_err", 0.0), f"tiers[{tier!r}].integral_err"
            )
            if not (-cfg.integral_limit <= integral_err <= cfg.integral_limit):
                raise ValueError(
                    f"tiers[{tier!r}].integral_err={integral_err} out of "
                    f"[{-cfg.integral_limit}, {cfg.integral_limit}]"
                )
            prev_err_raw = tdata.get("prev_err")
            if prev_err_raw is None:
                prev_err: float | None = None
            else:
                prev_err = _validate_finite(prev_err_raw, f"tiers[{tier!r}].prev_err")
                if not (0.0 <= prev_err <= 1.0):
                    raise ValueError(
                        f"tiers[{tier!r}].prev_err={prev_err} must be in [0, 1]"
                    )
            step_count = _validate_positive_int(
                tdata.get("step_count", 0),
                f"tiers[{tier!r}].step_count",
                minimum=0,
            )
            total_err = _validate_finite(
                tdata.get("total_err", 0.0), f"tiers[{tier!r}].total_err"
            )
            total_loss = _validate_finite(
                tdata.get("total_loss", 0.0), f"tiers[{tier!r}].total_loss"
            )
            if total_err < 0.0:
                raise ValueError(
                    f"tiers[{tier!r}].total_err must be >= 0, got {total_err}"
                )
            if total_loss < 0.0:
                raise ValueError(
                    f"tiers[{tier!r}].total_loss must be >= 0, got {total_loss}"
                )
            raw_hist = tdata.get("history", ())
            if isinstance(raw_hist, (str, bytes)) or not isinstance(
                raw_hist, (list, tuple)
            ):
                raise ValueError(f"tiers[{tier!r}].history must be a list or tuple")
            if len(raw_hist) > cfg.window_size:
                raise ValueError(
                    f"tiers[{tier!r}].history length {len(raw_hist)} exceeds "
                    f"window_size {cfg.window_size}"
                )
            if len(raw_hist) > step_count:
                raise ValueError(
                    f"tiers[{tier!r}].history length {len(raw_hist)} exceeds "
                    f"step_count {step_count}"
                )
            if total_err > step_count + 1e-9:
                raise ValueError(
                    f"tiers[{tier!r}].total_err={total_err} exceeds step_count={step_count}"
                )
            if total_loss > step_count * cfg.max_loss + 1e-9:
                raise ValueError(
                    f"tiers[{tier!r}].total_loss={total_loss} exceeds "
                    f"step_count * max_loss={step_count * cfg.max_loss}"
                )
            if step_count == 0 and (
                len(raw_hist) != 0
                or total_err != 0.0
                or total_loss != 0.0
                or integral_err != 0.0
                or prev_err is not None
            ):
                raise ValueError(
                    f"tiers[{tier!r}] has inconsistent nonzero state with step_count=0"
                )
            hist: deque[tuple[float, float]] = deque(maxlen=cfg.window_size)
            for idx, item in enumerate(raw_hist):
                if (
                    isinstance(item, (str, bytes))
                    or not isinstance(item, (list, tuple))
                    or len(item) != 2
                ):
                    raise ValueError(
                        f"tiers[{tier!r}].history[{idx}] must be a (score, loss) pair"
                    )
                s_val = _validate_finite(item[0], f"tiers[{tier!r}].history[{idx}][0]")
                l_val = _validate_finite(item[1], f"tiers[{tier!r}].history[{idx}][1]")
                if not (0.0 <= l_val <= cfg.max_loss):
                    raise ValueError(
                        f"tiers[{tier!r}].history[{idx}][1]={l_val} must be in "
                        f"[0, {cfg.max_loss}]"
                    )
                hist.append((s_val, l_val))
            state.q = q_val
            state.integral_err = integral_err
            state.prev_err = prev_err
            state.step_count = step_count
            state.total_err = total_err
            state.total_loss = total_loss
            state.history = hist
        return ctrl


class ConformalGateV2(ConformalPIDController):
    """Alias subclass for ``ConformalPIDController`` matching gate v2 naming."""
