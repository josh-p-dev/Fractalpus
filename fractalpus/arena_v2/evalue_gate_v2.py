"""Anytime-Valid Sequential Betting-Martingale E-Value Multi-Metric Gate v2.

Pure Python 3.10+ standard library statistical core extending
``fractalpus.arena.singularity_arena`` and ``fractalpus.eval_firewall`` with:

1. ``PairedBettingMartingale``: predictable Online Newton Step (ONS) betting
   martingales on bounded paired differences ``d_t in [-1, 1]`` maintaining
   both promotion (``H0: E[d] <= margin``) and regression
   (``H0: E[d] >= -regression_tolerance``) e-processes, plus a complementary
   ``SymmetricEProcess`` sign tracker from ``fractalpus.eval_firewall``.
2. ``ConfidenceSequence``: time-uniform empirical-Bernstein confidence
   sequences valid simultaneously for all ``t >= 1`` (Ville's inequality).
3. ``MultiMetricEValueGateV2``: cellular multi-axis fail-closed gate across
   the 5 canonical axes (``quality``, ``latency``, ``cost_per_task``,
   ``anti_fossilization``, ``visual_grounding``) plus arbitrary caller-
   registered custom axes, with weighted Bonferroni / Holm alpha-spending
   and immutable hard-floor checks.
4. ``ingest_singularity_pair``: adapter ingesting paired ``ReleaseRunReceipt``
   objects/dicts from ``fractalpus.arena.singularity_arena`` and emitting a
   SHA-256-hashed ``GateVerdictReceipt``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
import hashlib
import json
import math
from typing import Any, Mapping, Sequence

from fractalpus.eval_firewall import SymmetricEProcess

SCHEMA_VERSION = "2.0"
DEFAULT_ALPHA = 0.05

__all__ = [
    "AxisSpec",
    "AxisVerdict",
    "ConfidenceSequence",
    "ConfidenceSequenceState",
    "DEFAULT_ALPHA",
    "GateDecision",
    "GateVerdictReceipt",
    "MultiMetricEValueGateV2",
    "PairedBettingMartingale",
    "SCHEMA_VERSION",
    "default_canonical_axes",
    "ingest_singularity_pair",
]

_LOG_EXP_CAP = 700.0
_ONS_STEP_COEFF = 2.0 / (2.0 - math.log(3.0))
_BET_CAP_FRACTION = 0.75
_CS_LAM_CAP = 0.5


def _utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _canonical_json(obj: Any) -> str:
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )


def _sha256_canonical(obj: Any) -> str:
    return hashlib.sha256(_canonical_json(obj).encode("utf-8")).hexdigest()


def _validate_finite_float(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    out = float(value)
    if not math.isfinite(out):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return out


def _validate_alpha(alpha: float) -> float:
    alpha_f = _validate_finite_float("alpha", alpha)
    if not (0.0 < alpha_f < 1.0):
        raise ValueError(f"alpha must be in (0, 1), got {alpha!r}")
    return alpha_f


class GateDecision(str, Enum):
    """Fail-closed sequential decision for ``MultiMetricEValueGateV2``."""

    PROMOTE = "PROMOTE"
    CONTINUE = "CONTINUE"
    AUTO_REVERT = "AUTO_REVERT"


@dataclass(frozen=True)
class ConfidenceSequenceState:
    """Snapshot of an anytime-valid paired confidence sequence."""

    lower: float
    upper: float
    mean_estimate: float
    n: int
    alpha: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "lower": round(self.lower, 6),
            "upper": round(self.upper, 6),
            "mean_estimate": round(self.mean_estimate, 6),
            "n": self.n,
            "alpha": self.alpha,
        }


class ConfidenceSequence:
    """Anytime-valid empirical-Bernstein confidence sequence on ``E[d] in [-1, 1]``.

    Maps ``d_t in [-1, 1]`` to ``X_t = (d_t + 1) / 2 in [0, 1]`` and maintains
    predictable empirical-Bernstein supermartingales (Waudby-Smith & Ramdas
    2024, Theorem 2) with running intersection so ``(lower, upper)`` is
    simultaneously valid for all ``t >= 1`` at level ``1 - alpha``.
    """

    def __init__(self, alpha: float = DEFAULT_ALPHA) -> None:
        self.alpha = _validate_alpha(alpha)
        self._log_threshold = math.log(2.0 / self.alpha)
        self._n = 0
        self._sum_x = 0.0
        self._sum_sq_pred = 0.0
        self._sum_lam = 0.0
        self._sum_lam_x = 0.0
        self._sum_v_psi = 0.0
        self._lower_x = 0.0
        self._upper_x = 1.0

    @property
    def n(self) -> int:
        return self._n

    @property
    def mean_estimate(self) -> float:
        if self._n == 0:
            return 0.0
        return (2.0 * (self._sum_x / self._n)) - 1.0

    @property
    def lower(self) -> float:
        return (2.0 * self._lower_x) - 1.0

    @property
    def upper(self) -> float:
        return (2.0 * self._upper_x) - 1.0

    def update(self, delta: float) -> ConfidenceSequenceState:
        """Ingest one bounded paired difference ``delta in [-1, 1]``."""
        d_f = max(-1.0, min(1.0, _validate_finite_float("delta", delta)))
        x_t = 0.5 * (d_f + 1.0)

        # Strictly F_{t-1}-measurable (predictable) mean and variance estimates.
        t = self._n + 1
        mu_hat_prev = (0.5 + self._sum_x) / float(t)
        v_hat_prev = (0.25 + self._sum_sq_pred) / float(t)

        # Predictable betting parameter lam_t in (0, _CS_LAM_CAP].
        denom = max(v_hat_prev * float(t) * math.log(1.0 + float(t)), 1e-12)
        lam_t = min(_CS_LAM_CAP, math.sqrt((2.0 * self._log_threshold) / denom))
        psi_e = -math.log(1.0 - lam_t) - lam_t

        v_t = (x_t - mu_hat_prev) ** 2
        self._sum_lam += lam_t
        self._sum_lam_x += lam_t * x_t
        self._sum_v_psi += v_t * psi_e

        if self._sum_lam > 0.0:
            center = self._sum_lam_x / self._sum_lam
            radius = (self._sum_v_psi + self._log_threshold) / self._sum_lam
            self._lower_x = max(self._lower_x, max(0.0, center - radius))
            self._upper_x = min(self._upper_x, min(1.0, center + radius))
            if self._lower_x > self._upper_x:
                mid = 0.5 * (self._lower_x + self._upper_x)
                self._lower_x = mid
                self._upper_x = mid

        # Update running sums AFTER computing predictable quantities for step t.
        self._n = t
        self._sum_x += x_t
        mu_hat_curr = (0.5 + self._sum_x) / float(t + 1)
        self._sum_sq_pred += (x_t - mu_hat_curr) ** 2
        return self.state()

    def state(self) -> ConfidenceSequenceState:
        return ConfidenceSequenceState(
            lower=self.lower,
            upper=self.upper,
            mean_estimate=self.mean_estimate,
            n=self._n,
            alpha=self.alpha,
        )


class _OneSidedONSMartingale:
    """One-sided predictable ONS betting supermartingale for ``H0: E[x_t] <= mu_0``.

    For ``x_t in [-1, 1]`` and ``mu_0 in (-1, 1)``, ``g_t = x_t - mu_0``.
    Betting fraction ``lambda_t in [0, lambda_max]`` is computed strictly from
    ``g_1..g_{t-1}`` via Online Newton Step, ensuring ``1 + lambda_t * g_t > 0``
    and ``E[M_t | F_{t-1}] <= M_{t-1}`` under ``H0``.
    """

    def __init__(self, mu_0: float = 0.0) -> None:
        mu_f = _validate_finite_float("mu_0", mu_0)
        if not (-1.0 < mu_f < 1.0):
            raise ValueError(f"mu_0 must be in (-1, 1), got {mu_0!r}")
        self.mu_0 = mu_f
        self._lambda_max = _BET_CAP_FRACTION / (1.0 + abs(mu_f))
        self._lambda = 0.0
        self._a = 1.0
        self._log_e = 0.0
        self._max_log_e = 0.0
        self._n = 0

    def update(self, x_t: float) -> float:
        x_f = max(-1.0, min(1.0, _validate_finite_float("x_t", x_t)))
        g_t = x_f - self.mu_0
        # Use strictly F_{t-1}-measurable self._lambda before updating it.
        wealth_factor = 1.0 + self._lambda * g_t
        if wealth_factor <= 1e-12:
            wealth_factor = 1e-12
        self._log_e += math.log(wealth_factor)
        if self._log_e > self._max_log_e:
            self._max_log_e = self._log_e

        # ONS update for next step t+1.
        z_t = g_t / wealth_factor
        self._a += z_t * z_t
        next_lam = self._lambda + (_ONS_STEP_COEFF * z_t) / self._a
        self._lambda = max(0.0, min(self._lambda_max, next_lam))
        self._n += 1
        return self.e_value

    @property
    def log_e(self) -> float:
        return self._log_e

    @property
    def e_value(self) -> float:
        return math.exp(min(self._log_e, _LOG_EXP_CAP))

    @property
    def max_e_value(self) -> float:
        return math.exp(min(self._max_log_e, _LOG_EXP_CAP))

    @property
    def current_lambda(self) -> float:
        return self._lambda


class PairedBettingMartingale:
    """Bounded paired betting martingale tracking promotion and regression.

    Normalizes paired ``(baseline_val, candidate_val)`` observations into
    bounded differences ``d_t in [-1, 1]`` where ``d_t > 0`` always indicates
    candidate improvement over baseline (respecting ``direction``).
    """

    def __init__(
        self,
        *,
        direction: str = "higher_is_better",
        alpha: float = DEFAULT_ALPHA,
        margin: float = 0.0,
        regression_tolerance: float = 0.0,
        scale: float | None = None,
    ) -> None:
        if direction not in ("higher_is_better", "lower_is_better"):
            raise ValueError(
                f"direction must be 'higher_is_better' or 'lower_is_better', got {direction!r}"
            )
        self.direction = direction
        self.alpha = _validate_alpha(alpha)
        self.margin = _validate_finite_float("margin", margin)
        self.regression_tolerance = _validate_finite_float(
            "regression_tolerance", regression_tolerance
        )
        if not (-1.0 < self.margin < 1.0):
            raise ValueError(f"margin must be in (-1, 1), got {margin!r}")
        if not (0.0 <= self.regression_tolerance < 1.0):
            raise ValueError(
                f"regression_tolerance must be in [0, 1), got {regression_tolerance!r}"
            )
        if scale is not None:
            scale_f = _validate_finite_float("scale", scale)
            if scale_f <= 0.0:
                raise ValueError(f"scale must be > 0, got {scale!r}")
            self.scale: float | None = scale_f
        else:
            self.scale = None

        self._promote = _OneSidedONSMartingale(mu_0=self.margin)
        self._regress = _OneSidedONSMartingale(mu_0=self.regression_tolerance)
        self._cs = ConfidenceSequence(alpha=self.alpha)
        self._sign_e = SymmetricEProcess(alpha=self.alpha)
        self._n = 0
        self._sum_delta = 0.0
        self._trajectory: list[dict[str, Any]] = []

    def normalize_pair(self, baseline_val: float, candidate_val: float) -> float:
        """Map ``(baseline_val, candidate_val)`` to a bounded delta in ``[-1, 1]``."""
        base_f = _validate_finite_float("baseline_val", baseline_val)
        cand_f = _validate_finite_float("candidate_val", candidate_val)
        raw_diff = (cand_f - base_f) if self.direction == "higher_is_better" else (base_f - cand_f)
        if self.scale is not None:
            scaled = raw_diff / self.scale
        elif 0.0 <= base_f <= 1.0 and 0.0 <= cand_f <= 1.0:
            scaled = raw_diff
        else:
            denom = abs(base_f) + abs(cand_f)
            scaled = 0.0 if denom <= 1e-12 else (raw_diff / denom)
        return max(-1.0, min(1.0, scaled))

    def update_delta(self, delta: float) -> float:
        """Update martingales and confidence sequence with a pre-normalized ``delta in [-1, 1]``."""
        d_f = max(-1.0, min(1.0, _validate_finite_float("delta", delta)))
        self._promote.update(d_f)
        self._regress.update(-d_f)
        self._cs.update(d_f)
        if d_f > 1e-12:
            self._sign_e.update(wins=1)
        elif d_f < -1e-12:
            self._sign_e.update(losses=1)
        else:
            self._sign_e.update(ties=1)
        self._n += 1
        self._sum_delta += d_f
        self._trajectory.append(
            {
                "t": self._n,
                "delta": d_f,
                "e_promote": self.e_promote,
                "e_regress": self.e_regress,
            }
        )
        return d_f

    def update(self, baseline_val: float, candidate_val: float) -> float:
        """Normalize and ingest a paired ``(baseline_val, candidate_val)`` observation."""
        delta = self.normalize_pair(baseline_val, candidate_val)
        return self.update_delta(delta)

    @property
    def n(self) -> int:
        return self._n

    @property
    def mean_delta(self) -> float:
        return 0.0 if self._n == 0 else (self._sum_delta / self._n)

    @property
    def e_promote(self) -> float:
        return self._promote.e_value

    @property
    def e_regress(self) -> float:
        return self._regress.e_value

    @property
    def confidence_sequence(self) -> ConfidenceSequenceState:
        return self._cs.state()

    @property
    def sign_e_process(self) -> SymmetricEProcess:
        return self._sign_e

    @property
    def trajectory(self) -> tuple[dict[str, Any], ...]:
        return tuple(self._trajectory)

    def to_dict(self) -> dict[str, Any]:
        return {
            "direction": self.direction,
            "n": self._n,
            "mean_delta": round(self.mean_delta, 6),
            "e_promote": round(self.e_promote, 6),
            "e_regress": round(self.e_regress, 6),
            "confidence_sequence": self.confidence_sequence.to_dict(),
            "sign_e_process": self._sign_e.to_dict(),
        }


@dataclass(frozen=True)
class AxisSpec:
    """Declarative specification for one axis in ``MultiMetricEValueGateV2``."""

    name: str
    direction: str = "higher_is_better"
    weight: float = 1.0
    primary: bool = False
    required: bool = True
    margin: float = 0.0
    regression_tolerance: float = 0.05
    scale: float | None = None
    hard_floor: float | None = None

    def __post_init__(self) -> None:
        if not self.name or not self.name.strip():
            raise ValueError("axis name must be non-empty")
        if self.direction not in ("higher_is_better", "lower_is_better"):
            raise ValueError(f"invalid direction for axis {self.name!r}: {self.direction!r}")
        w = _validate_finite_float("weight", self.weight)
        if w <= 0.0:
            raise ValueError(f"weight for axis {self.name!r} must be > 0, got {self.weight!r}")
        margin_f = _validate_finite_float("margin", self.margin)
        if not (-1.0 < margin_f < 1.0):
            raise ValueError(
                f"margin for axis {self.name!r} must be in (-1, 1), got {self.margin!r}"
            )
        reg_tol_f = _validate_finite_float("regression_tolerance", self.regression_tolerance)
        if not (0.0 <= reg_tol_f < 1.0):
            raise ValueError(
                f"regression_tolerance for axis {self.name!r} must be in [0, 1), "
                f"got {self.regression_tolerance!r}"
            )
        if self.scale is not None:
            scale_f = _validate_finite_float("scale", self.scale)
            if scale_f <= 0.0:
                raise ValueError(f"scale for axis {self.name!r} must be > 0, got {self.scale!r}")
        if self.hard_floor is not None:
            _validate_finite_float("hard_floor", self.hard_floor)


def default_canonical_axes() -> tuple[AxisSpec, ...]:
    """Return the 5 canonical Fractalpus Arena v2 axes."""
    return (
        AxisSpec(
            name="quality",
            direction="higher_is_better",
            weight=2.0,
            primary=True,
            required=True,
            margin=0.0,
            regression_tolerance=0.05,
        ),
        AxisSpec(
            name="latency",
            direction="lower_is_better",
            weight=1.0,
            primary=False,
            required=True,
            margin=0.0,
            regression_tolerance=0.10,
        ),
        AxisSpec(
            name="cost_per_task",
            direction="lower_is_better",
            weight=1.0,
            primary=False,
            required=True,
            margin=0.0,
            regression_tolerance=0.10,
        ),
        AxisSpec(
            name="anti_fossilization",
            direction="higher_is_better",
            weight=1.0,
            primary=False,
            required=True,
            margin=0.0,
            regression_tolerance=0.05,
        ),
        AxisSpec(
            name="visual_grounding",
            direction="higher_is_better",
            weight=1.0,
            primary=False,
            required=True,
            margin=0.0,
            regression_tolerance=0.05,
        ),
    )


@dataclass(frozen=True)
class AxisVerdict:
    """Per-axis statistical state and threshold checks."""

    name: str
    direction: str
    primary: bool
    required: bool
    n: int
    mean_delta: float
    e_promote: float
    e_regress: float
    alpha_promote: float
    alpha_regress: float
    threshold_promote: float
    threshold_regress: float
    promote_crossed: bool
    regress_crossed: bool
    hard_floor_violated: bool
    confidence_sequence: ConfidenceSequenceState
    trajectory: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "direction": self.direction,
            "primary": self.primary,
            "required": self.required,
            "n": self.n,
            "mean_delta": round(self.mean_delta, 6),
            "e_promote": round(self.e_promote, 6),
            "e_regress": round(self.e_regress, 6),
            "alpha_promote": round(self.alpha_promote, 8),
            "alpha_regress": round(self.alpha_regress, 8),
            "threshold_promote": round(self.threshold_promote, 6),
            "threshold_regress": round(self.threshold_regress, 6),
            "promote_crossed": self.promote_crossed,
            "regress_crossed": self.regress_crossed,
            "hard_floor_violated": self.hard_floor_violated,
            "confidence_sequence": self.confidence_sequence.to_dict(),
            "trajectory": [dict(step) for step in self.trajectory],
        }


@dataclass(frozen=True)
class GateVerdictReceipt:
    """SHA-256-hashed fail-closed verdict receipt from ``MultiMetricEValueGateV2``."""

    schema_version: str
    decision: GateDecision
    alpha: float
    alpha_spending: str
    reasons: tuple[str, ...]
    recommended_focus: tuple[str, ...]
    axes: dict[str, AxisVerdict]
    evaluated_utc: str
    metadata: dict[str, Any] = field(default_factory=dict)
    receipt_sha256: str = ""

    def __post_init__(self) -> None:
        if not self.receipt_sha256:
            object.__setattr__(self, "receipt_sha256", _sha256_canonical(self._hash_payload()))

    def _hash_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "decision": self.decision.value,
            "alpha": self.alpha,
            "alpha_spending": self.alpha_spending,
            "reasons": list(self.reasons),
            "recommended_focus": list(self.recommended_focus),
            "axes": {k: v.to_dict() for k, v in sorted(self.axes.items())},
            "evaluated_utc": self.evaluated_utc,
            "metadata": self.metadata,
        }

    def to_dict(self) -> dict[str, Any]:
        payload = self._hash_payload()
        payload["receipt_sha256"] = self.receipt_sha256
        return payload

    @property
    def e_value_trajectory(self) -> dict[str, tuple[dict[str, Any], ...]]:
        """Per-axis sequential e-value trajectories keyed by axis name."""
        return {name: verdict.trajectory for name, verdict in self.axes.items()}


class MultiMetricEValueGateV2:
    """Anytime-valid multi-metric sequential gate with fail-closed guarantees."""

    def __init__(
        self,
        *,
        alpha: float = DEFAULT_ALPHA,
        alpha_spending: str = "weighted",
        axes: Sequence[AxisSpec] | None = None,
        evalue_min_promote: float | None = None,
        one_sided: bool = False,
    ) -> None:
        self.alpha = _validate_alpha(alpha)
        if alpha_spending not in ("weighted", "holm"):
            raise ValueError(
                f"alpha_spending must be 'weighted' or 'holm', got {alpha_spending!r}"
            )
        self.alpha_spending = alpha_spending
        if evalue_min_promote is not None:
            min_prom_f = _validate_finite_float("evalue_min_promote", evalue_min_promote)
            if min_prom_f <= 0.0:
                raise ValueError(
                    f"evalue_min_promote must be > 0, got {evalue_min_promote!r}"
                )
            self.evalue_min_promote: float | None = min_prom_f
        else:
            self.evalue_min_promote = None
        self.one_sided = bool(one_sided)
        self._specs: dict[str, AxisSpec] = {}
        self._martingales: dict[str, PairedBettingMartingale] = {}
        self._hard_floor_violations: dict[str, list[str]] = {}

        initial_axes = default_canonical_axes() if axes is None else tuple(axes)
        for spec in initial_axes:
            self.register_axis(spec)

    @property
    def axis_names(self) -> tuple[str, ...]:
        return tuple(self._specs.keys())

    def register_axis(self, spec: AxisSpec) -> None:
        """Register a canonical or custom axis dynamically (cellular/extensible)."""
        if spec.name in self._specs:
            raise ValueError(f"axis already registered: {spec.name!r}")
        self._specs[spec.name] = spec
        self._hard_floor_violations[spec.name] = []
        # Allocate per-axis CS alpha conservatively; recalculated on evaluate().
        self._martingales[spec.name] = PairedBettingMartingale(
            direction=spec.direction,
            alpha=self.alpha,
            margin=spec.margin,
            regression_tolerance=spec.regression_tolerance,
            scale=spec.scale,
        )

    def _check_hard_floor(self, spec: AxisSpec, candidate_val: float) -> None:
        if spec.hard_floor is None:
            return
        cand_f = _validate_finite_float("candidate_val", candidate_val)
        violated = (
            (cand_f < spec.hard_floor)
            if spec.direction == "higher_is_better"
            else (cand_f > spec.hard_floor)
        )
        if violated:
            self._hard_floor_violations[spec.name].append(
                f"{spec.name}:candidate={cand_f} violated hard_floor={spec.hard_floor}"
            )

    def update_axis(self, axis_name: str, baseline_val: float, candidate_val: float) -> float:
        """Record one paired observation on a single registered axis."""
        if axis_name not in self._specs:
            raise KeyError(f"unknown axis: {axis_name!r}")
        spec = self._specs[axis_name]
        self._check_hard_floor(spec, candidate_val)
        return self._martingales[axis_name].update(baseline_val, candidate_val)

    def update_axis_delta(
        self,
        axis_name: str,
        delta: float,
        *,
        candidate_val: float | None = None,
    ) -> float:
        """Record one pre-normalized bounded delta ``in [-1, 1]`` on a single axis."""
        if axis_name not in self._specs:
            raise KeyError(f"unknown axis: {axis_name!r}")
        spec = self._specs[axis_name]
        if spec.hard_floor is not None:
            self._check_hard_floor(spec, candidate_val if candidate_val is not None else delta)
        return self._martingales[axis_name].update_delta(delta)

    def update_pair(
        self,
        baseline_metrics: Mapping[str, float],
        candidate_metrics: Mapping[str, float],
    ) -> dict[str, float]:
        """Record paired observations for all registered axes present in both mappings."""
        deltas: dict[str, float] = {}
        for name in self._specs:
            if name in baseline_metrics and name in candidate_metrics:
                deltas[name] = self.update_axis(
                    name, baseline_metrics[name], candidate_metrics[name]
                )
        return deltas

    def _promote_threshold(self, alpha_promote: float) -> float:
        base = 1.0 / alpha_promote
        if self.evalue_min_promote is not None:
            return max(base, self.evalue_min_promote)
        return base

    def _allocate_alphas(self) -> dict[str, tuple[float, float]]:
        """Return ``{axis_name: (alpha_promote, alpha_regress)}`` preserving FWER <= alpha.

        Splits total ``alpha`` evenly between promotion family (``alpha / 2``)
        and regression family (``alpha / 2``), unless ``one_sided=True`` in which
        case the promotion family receives ``alpha``.
        """
        m = len(self._specs)
        if m == 0:
            return {}
        half_alpha = self.alpha / 2.0
        prom_family = self.alpha if self.one_sided else half_alpha
        reg_family = half_alpha
        if self.alpha_spending == "weighted":
            total_w = sum(
                _validate_finite_float(f"weight[{spec.name}]", spec.weight)
                for spec in self._specs.values()
            )
            if not math.isfinite(total_w) or total_w <= 0.0:
                raise ValueError(f"total axis weight must be finite and > 0, got {total_w!r}")
            return {
                name: (
                    prom_family * (spec.weight / total_w),
                    reg_family * (spec.weight / total_w),
                )
                for name, spec in self._specs.items()
            }

        # Holm step-down on e-values (valid under arbitrary dependence).
        prom_order = sorted(
            self._specs.keys(),
            key=lambda n: self._martingales[n].e_promote,
            reverse=True,
        )
        reg_order = sorted(
            self._specs.keys(),
            key=lambda n: self._martingales[n].e_regress,
            reverse=True,
        )
        prom_alphas = {name: prom_family / float(m - idx) for idx, name in enumerate(prom_order)}
        reg_alphas = {name: reg_family / float(m - idx) for idx, name in enumerate(reg_order)}
        return {name: (prom_alphas[name], reg_alphas[name]) for name in self._specs}

    def _is_valid_evalue(self, value: Any) -> bool:
        return (
            not isinstance(value, bool)
            and isinstance(value, (int, float))
            and math.isfinite(float(value))
            and float(value) >= 0.0
        )

    def _holm_crossed(
        self,
        alphas: Mapping[str, tuple[float, float]],
        *,
        is_promote: bool,
    ) -> dict[str, bool]:
        """Apply sequential Holm step-down stopping, halting on first non-crossing rank."""

        def _sort_key(n: str) -> float:
            raw = (
                self._martingales[n].e_promote
                if is_promote
                else self._martingales[n].e_regress
            )
            return float(raw) if self._is_valid_evalue(raw) else -1.0

        order = sorted(
            self._specs.keys(),
            key=_sort_key,
            reverse=True,
        )
        crossed: dict[str, bool] = {}
        stopped = False
        for name in order:
            a_prom, a_reg = alphas[name]
            thresh = self._promote_threshold(a_prom) if is_promote else (1.0 / a_reg)
            val = (
                self._martingales[name].e_promote
                if is_promote
                else self._martingales[name].e_regress
            )
            if not self._is_valid_evalue(val):
                crossed[name] = not is_promote
                stopped = True
            elif not stopped and val >= thresh:
                crossed[name] = True
            else:
                stopped = True
                crossed[name] = False
        return crossed

    def _compute_verdict_state(
        self,
        axis_verdicts: Mapping[str, AxisVerdict],
        *,
        critical_checks_ok: bool,
    ) -> tuple[GateDecision, list[str], list[str]]:
        reasons: list[str] = []
        recommended_focus: list[str] = []
        any_regression = not critical_checks_ok
        if not critical_checks_ok:
            reasons.append("critical_checks_failed")
        any_primary_promote = False
        all_required_safe = True

        for name, verdict in axis_verdicts.items():
            spec = self._specs[name]
            if not self._is_valid_evalue(verdict.e_promote):
                any_regression = True
                reasons.append(f"invalid_evalue:{name}:e_promote={verdict.e_promote!r}")
            if not self._is_valid_evalue(verdict.e_regress):
                any_regression = True
                reasons.append(f"invalid_evalue:{name}:e_regress={verdict.e_regress!r}")
            if verdict.hard_floor_violated:
                any_regression = True
                reasons.extend(self._hard_floor_violations[name])
            if verdict.regress_crossed:
                any_regression = True
                reasons.append(
                    f"axis_regression:{name}"
                    f"(e_regress={verdict.e_regress:.3f}>={verdict.threshold_regress:.3f})"
                )
            if spec.primary and verdict.promote_crossed:
                any_primary_promote = True
            axis_safe = verdict.n > 0 and (
                verdict.confidence_sequence.lower > -spec.regression_tolerance
                or (verdict.promote_crossed and not verdict.regress_crossed)
            )
            if spec.required and not axis_safe:
                all_required_safe = False
                recommended_focus.append(name)
            if spec.primary and not verdict.promote_crossed and name not in recommended_focus:
                recommended_focus.append(name)

        if any_regression:
            return GateDecision.AUTO_REVERT, reasons, recommended_focus
        if any_primary_promote and all_required_safe:
            reasons.append("primary_axis_promoted_with_zero_regressions")
            return GateDecision.PROMOTE, reasons, recommended_focus
        if not any_primary_promote:
            reasons.append("insufficient_promotion_evidence")
        if not all_required_safe:
            reasons.append("required_axes_cs_below_non_regression_bound")
        return GateDecision.CONTINUE, reasons, recommended_focus

    def evaluate(
        self,
        *,
        critical_checks_ok: bool = True,
        metadata: Mapping[str, Any] | None = None,
    ) -> GateVerdictReceipt:
        """Evaluate all axes and return a SHA-256-hashed fail-closed verdict."""
        alphas = self._allocate_alphas()
        prom_map = self._holm_crossed(alphas, is_promote=True) if self.alpha_spending == "holm" else None
        reg_map = self._holm_crossed(alphas, is_promote=False) if self.alpha_spending == "holm" else None
        axis_verdicts: dict[str, AxisVerdict] = {}

        for name, spec in self._specs.items():
            mg = self._martingales[name]
            a_prom, a_reg = alphas[name]
            thresh_prom = self._promote_threshold(a_prom)
            thresh_reg = 1.0 / a_reg
            prom_valid = self._is_valid_evalue(mg.e_promote)
            reg_valid = self._is_valid_evalue(mg.e_regress)
            prom_crossed = (
                False
                if not prom_valid
                else (prom_map[name] if prom_map is not None else (mg.e_promote >= thresh_prom))
            )
            reg_crossed = (
                True
                if not reg_valid
                else (reg_map[name] if reg_map is not None else (mg.e_regress >= thresh_reg))
            )
            axis_verdicts[name] = AxisVerdict(
                name=name,
                direction=spec.direction,
                primary=spec.primary,
                required=spec.required,
                n=mg.n,
                mean_delta=mg.mean_delta,
                e_promote=mg.e_promote,
                e_regress=mg.e_regress,
                alpha_promote=a_prom,
                alpha_regress=a_reg,
                threshold_promote=thresh_prom,
                threshold_regress=thresh_reg,
                promote_crossed=prom_crossed,
                regress_crossed=reg_crossed,
                hard_floor_violated=len(self._hard_floor_violations[name]) > 0,
                confidence_sequence=mg.confidence_sequence,
                trajectory=mg.trajectory,
            )

        decision, reasons, recommended_focus = self._compute_verdict_state(
            axis_verdicts, critical_checks_ok=critical_checks_ok
        )
        return GateVerdictReceipt(
            schema_version=SCHEMA_VERSION,
            decision=decision,
            alpha=self.alpha,
            alpha_spending=self.alpha_spending,
            reasons=tuple(reasons),
            recommended_focus=tuple(recommended_focus),
            axes=axis_verdicts,
            evaluated_utc=_utc_now_iso(),
            metadata=dict(metadata) if metadata else {},
        )


def _as_dict(receipt: Any) -> dict[str, Any]:
    if isinstance(receipt, Mapping):
        return dict(receipt)
    if hasattr(receipt, "to_dict") and callable(receipt.to_dict):
        return dict(receipt.to_dict())
    raise TypeError(f"Expected ReleaseRunReceipt or mapping, got {type(receipt).__name__}")


def _extract_tasks(receipt_dict: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    tasks: dict[str, dict[str, Any]] = {}
    for domain in receipt_dict.get("domains", ()):
        if not isinstance(domain, Mapping):
            continue
        domain_num = int(domain.get("domain", 0))
        for task in domain.get("tasks", ()):
            if not isinstance(task, Mapping):
                continue
            tid = str(task.get("task_id", "")).strip()
            if tid:
                entry = dict(task)
                entry.setdefault("domain", domain_num)
                tasks[tid] = entry
    return tasks


def _extract_explicit_cost(metrics: Mapping[str, Any]) -> float | None:
    for key in ("cost_per_task", "cost_usd"):
        val = metrics.get(key)
        if val is None:
            continue
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return None
        out = float(val)
        return out if math.isfinite(out) else None
    return None


def _ingest_task_pair(
    gate: MultiMetricEValueGateV2,
    bt: Mapping[str, Any],
    ct: Mapping[str, Any],
) -> None:
    b_metrics = bt.get("metrics") if isinstance(bt.get("metrics"), Mapping) else {}
    c_metrics = ct.get("metrics") if isinstance(ct.get("metrics"), Mapping) else {}
    domain = int(ct.get("domain", bt.get("domain", 0)))

    b_qual = 1.0 if bool(bt.get("passed", False)) else 0.0
    c_qual = 1.0 if bool(ct.get("passed", False)) else 0.0
    gate.update_axis("quality", b_qual, c_qual)
    gate.update_axis(
        "latency",
        _validate_finite_float("baseline.wall_clock_ms", bt.get("wall_clock_ms", 0.0)),
        _validate_finite_float("candidate.wall_clock_ms", ct.get("wall_clock_ms", 0.0)),
    )

    b_cost = _extract_explicit_cost(b_metrics)
    c_cost = _extract_explicit_cost(c_metrics)
    if b_cost is not None and c_cost is not None:
        gate.update_axis("cost_per_task", b_cost, c_cost)

    if "anti_fossilization" in b_metrics and "anti_fossilization" in c_metrics:
        gate.update_axis(
            "anti_fossilization",
            _validate_finite_float("baseline.anti_fossilization", b_metrics["anti_fossilization"]),
            _validate_finite_float("candidate.anti_fossilization", c_metrics["anti_fossilization"]),
        )
    elif domain == 2:
        gate.update_axis("anti_fossilization", b_qual, c_qual)

    if "visual_grounding" in b_metrics and "visual_grounding" in c_metrics:
        gate.update_axis(
            "visual_grounding",
            _validate_finite_float("baseline.visual_grounding", b_metrics["visual_grounding"]),
            _validate_finite_float("candidate.visual_grounding", c_metrics["visual_grounding"]),
        )
    elif domain == 3:
        gate.update_axis("visual_grounding", b_qual, c_qual)


def ingest_singularity_pair(
    baseline_receipt: Any,
    candidate_receipt: Any,
    *,
    gate: MultiMetricEValueGateV2 | None = None,
    alpha: float = DEFAULT_ALPHA,
    alpha_spending: str = "weighted",
) -> GateVerdictReceipt:
    """Ingest a paired ``ReleaseRunReceipt`` from ``singularity_arena`` into Gate v2.

    Accepts either ``ReleaseRunReceipt`` instances or their serialized dicts,
    feeds paired task outcomes into ``MultiMetricEValueGateV2``, and returns a
    SHA-256-hashed ``GateVerdictReceipt``.
    """
    base_d = _as_dict(baseline_receipt)
    cand_d = _as_dict(candidate_receipt)
    active_gate = (
        gate
        if gate is not None
        else MultiMetricEValueGateV2(alpha=alpha, alpha_spending=alpha_spending)
    )

    base_tasks = _extract_tasks(base_d)
    cand_tasks = _extract_tasks(cand_d)
    shared_ids = sorted(set(base_tasks.keys()) & set(cand_tasks.keys()))

    for tid in shared_ids:
        _ingest_task_pair(active_gate, base_tasks[tid], cand_tasks[tid])

    if not shared_ids:
        active_gate.update_axis(
            "quality",
            _validate_finite_float(
                "baseline.aggregate_pass_rate", base_d.get("aggregate_pass_rate", 0.0)
            ),
            _validate_finite_float(
                "candidate.aggregate_pass_rate", cand_d.get("aggregate_pass_rate", 0.0)
            ),
        )
        active_gate.update_axis(
            "latency",
            _validate_finite_float(
                "baseline.total_wall_clock_ms", base_d.get("total_wall_clock_ms", 0.0)
            ),
            _validate_finite_float(
                "candidate.total_wall_clock_ms", cand_d.get("total_wall_clock_ms", 0.0)
            ),
        )

    return active_gate.evaluate(
        critical_checks_ok=bool(cand_d.get("critical_checks_ok", True)),
        metadata={
            "baseline_ref": base_d.get("ref", ""),
            "baseline_sha": base_d.get("resolved_sha", ""),
            "candidate_ref": cand_d.get("ref", ""),
            "candidate_sha": cand_d.get("resolved_sha", ""),
            "shared_tasks": len(shared_ids),
        },
    )
