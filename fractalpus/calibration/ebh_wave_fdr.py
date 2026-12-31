"""Anytime-valid betting martingale e-processes and e-BH wave FDR control.

Pure Python 3.10+ stdlib implementation (zero numpy/scipy dependencies).
Provides:
- ``BettingMartingaleEProcess``: Online Newton Step (ONS) adaptive betting
  martingale over continuous ``[0, 1]`` observations, valid under continuous
  per-step peeking. Supports one-sided upper conditional null
  ``H0: E[X_t | F_{t-1}] <= mu_0`` a.s. for all ``t >= 1``, and optional
  two-sided convex mixture mode for ``H0: E[X_t | F_{t-1}] == mu_0`` a.s.
- ``merge_dependent_e_values``: Convex weighted arithmetic mean for merging
  arbitrarily dependent e-values.
- ``ebh_fdr_select`` and ``EBHWaveFDRSelector``: Benjamini-Hochberg for
  e-values (e-BH, Wang & Ramdas 2022) providing finite-sample FDR control
  under arbitrary dependence across wave candidates.

Emits 4-gate-compliant ``DecisionContractV1`` and ``DecisionEffectV1`` receipt
dicts on every selection. Persists to the capability ledger ONLY when an
explicit ``ops_dir`` is supplied.
"""

from __future__ import annotations

# wiring-exempt: reason="Staged WN2-03 (#2157) library organ; external live wiring deferred to follow-on integration lane outside disjoint 4-file slice" expiry=2027-01-15

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
import math
from pathlib import Path
from typing import Any
import uuid

from fractalpus.effective_work import (
    DECISION_CONTRACT_SCHEMA,
    DECISION_EFFECT_SCHEMA,
    VALID_PROVENANCES,
    normalize_provenance,
)

PRODUCER_ID = "calibration.ebh_wave_fdr"
DEFAULT_CONSUMER_ID = "wave_promotion_gate"
_ONS_STEP_SCALE: float = 2.0 / (2.0 - math.log(3.0))
_MAX_LOG_E: float = 700.0
_WEIGHT_SUM_TOL: float = 1e-9
_PLACEHOLDER_CONSUMERS: frozenset[str] = frozenset(
    {"", "none", "n/a", "na", "null", "unknown", "self", "producer", "tbd"}
)

__all__ = [
    "DEFAULT_CONSUMER_ID",
    "PRODUCER_ID",
    "BettingMartingaleEProcess",
    "EBHSelectionResult",
    "EBHWaveFDRSelector",
    "ebh_fdr_select",
    "merge_dependent_e_values",
]


def _is_real_finite(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False


def _validate_unit_obs(value: Any, name: str = "x") -> float:
    if not _is_real_finite(value):
        raise ValueError(
            f"{name} must be a finite non-bool number in [0, 1], got {value!r}"
        )
    fval = float(value)
    if not (0.0 <= fval <= 1.0):
        raise ValueError(f"{name} must be in [0, 1], got {fval!r}")
    return 0.0 if fval == 0.0 else fval


def _validate_open_unit(value: Any, name: str) -> float:
    if not _is_real_finite(value):
        raise ValueError(
            f"{name} must be a finite non-bool number in (0, 1), got {value!r}"
        )
    fval = float(value)
    if not (0.0 < fval < 1.0):
        raise ValueError(f"{name} must be in (0, 1), got {fval!r}")
    return fval


def _validate_nonneg_finite(value: Any, name: str) -> float:
    if not _is_real_finite(value):
        raise ValueError(f"{name} must be a finite non-bool number >= 0, got {value!r}")
    fval = float(value)
    if fval < 0.0:
        raise ValueError(f"{name} must be >= 0, got {fval!r}")
    return 0.0 if fval == 0.0 else fval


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


def _logaddexp(a: float, b: float) -> float:
    hi = max(a, b)
    lo = min(a, b)
    if math.isinf(lo) and lo < 0.0:
        return hi
    return hi + math.log1p(math.exp(lo - hi))


def _clip(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


class BettingMartingaleEProcess:
    """Online Newton Step (ONS) betting martingale over continuous ``[0, 1]`` data.

    Tests the one-sided upper conditional supermartingale null
    ``H0: E[X_t | F_{t-1}] <= mu_0`` a.s. for all ``t >= 1`` (not mere marginal
    mean ``<= mu_0``, since serial dependence can violate the supermartingale
    property). Predictable bet ``lambda_t`` is updated via Online Newton Step
    with IEEE-754 rounding-safe upper cap so that the wealth factor
    ``1 + lambda_t * (x_t - mu_0) > 0`` holds strictly for all ``x_t in [0, 1]``.

    When ``two_sided=True``, tracks a convex 0.5/0.5 mixture of the upper ONS
    supermartingale and a mirrored lower ONS supermartingale (on ``1 - x_t``
    against ``1 - mu_0``), valid under ``H0: E[X_t | F_{t-1}] == mu_0`` a.s.
    """

    def __init__(
        self,
        *,
        mu_0: float = 0.5,
        alpha: float = 0.05,
        max_bet_fraction: float = 0.5,
        two_sided: bool = False,
    ) -> None:
        self.mu_0 = _validate_open_unit(mu_0, "mu_0")
        self.alpha = _validate_open_unit(alpha, "alpha")
        self.max_bet_fraction = _validate_open_unit(
            max_bet_fraction, "max_bet_fraction"
        )
        if not isinstance(two_sided, bool):
            raise ValueError(f"two_sided must be a bool, got {two_sided!r}")
        self.two_sided = two_sided

        cap_u = self.max_bet_fraction / self.mu_0
        while cap_u > 0.0 and (1.0 + cap_u * (0.0 - self.mu_0)) <= 0.0:
            cap_u = math.nextafter(cap_u, 0.0)
        mu_lo = 1.0 - self.mu_0
        cap_l = self.max_bet_fraction / mu_lo
        while cap_l > 0.0 and (1.0 + cap_l * (0.0 - mu_lo)) <= 0.0:
            cap_l = math.nextafter(cap_l, 0.0)
        self._max_lam_upper: float = cap_u
        self._max_lam_lower: float = cap_l
        self._reject_threshold_log: float = -math.log(self.alpha)

        self._lam_upper: float = 0.0
        self._a_upper: float = 1.0
        self._log_e_upper: float = 0.0

        self._lam_lower: float = 0.0
        self._a_lower: float = 1.0
        self._log_e_lower: float = 0.0

        self._log_e_value: float = 0.0
        self._max_log_e_value: float = 0.0
        self._step_count: int = 0

    @property
    def log_e_value(self) -> float:
        return self._log_e_value

    @property
    def e_value(self) -> float:
        return math.exp(min(self._log_e_value, _MAX_LOG_E))

    @property
    def max_e_value(self) -> float:
        return math.exp(min(self._max_log_e_value, _MAX_LOG_E))

    @property
    def step_count(self) -> int:
        return self._step_count

    @property
    def current_lambda(self) -> float:
        return self._lam_upper

    @property
    def rejected(self) -> bool:
        return self._log_e_value >= self._reject_threshold_log

    def _step_upper(self, x: float) -> float:
        d_t = x - self.mu_0
        factor = 1.0 + self._lam_upper * d_t
        self._log_e_upper += math.log(factor)
        grad = -d_t / factor
        self._a_upper += grad * grad
        self._lam_upper = _clip(
            self._lam_upper - _ONS_STEP_SCALE * (grad / self._a_upper),
            0.0,
            self._max_lam_upper,
        )
        return factor

    def _step_lower(self, x: float) -> float:
        x_lo = 1.0 - x
        mu_lo = 1.0 - self.mu_0
        d_t = x_lo - mu_lo
        factor = 1.0 + self._lam_lower * d_t
        self._log_e_lower += math.log(factor)
        grad = -d_t / factor
        self._a_lower += grad * grad
        self._lam_lower = _clip(
            self._lam_lower - _ONS_STEP_SCALE * (grad / self._a_lower),
            0.0,
            self._max_lam_lower,
        )
        return factor

    def update(self, x: float) -> float:
        """Observe a single value in ``[0, 1]`` and return the updated e-value."""
        x_val = _validate_unit_obs(x, "x")
        self._step_upper(x_val)
        if self.two_sided:
            self._step_lower(x_val)
            self._log_e_value = math.log(0.5) + _logaddexp(
                self._log_e_upper, self._log_e_lower
            )
        else:
            self._log_e_value = self._log_e_upper
        if self._log_e_value > self._max_log_e_value:
            self._max_log_e_value = self._log_e_value
        self._step_count += 1
        return self.e_value

    def update_many(self, xs: Iterable[float]) -> float:
        """Observe a sequence of values in ``[0, 1]`` and return the final e-value."""
        for x in xs:
            self.update(x)
        return self.e_value

    def reset(self) -> None:
        """Reset martingale wealth and ONS state back to time 0."""
        self._lam_upper = 0.0
        self._a_upper = 1.0
        self._log_e_upper = 0.0
        self._lam_lower = 0.0
        self._a_lower = 1.0
        self._log_e_lower = 0.0
        self._log_e_value = 0.0
        self._max_log_e_value = 0.0
        self._step_count = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "mu_0": float(self.mu_0),
            "alpha": float(self.alpha),
            "max_bet_fraction": float(self.max_bet_fraction),
            "two_sided": bool(self.two_sided),
            "lam_upper": float(self._lam_upper),
            "a_upper": float(self._a_upper),
            "log_e_upper": float(self._log_e_upper),
            "lam_lower": float(self._lam_lower),
            "a_lower": float(self._a_lower),
            "log_e_lower": float(self._log_e_lower),
            "log_e_value": float(self._log_e_value),
            "max_log_e_value": float(self._max_log_e_value),
            "step_count": int(self._step_count),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BettingMartingaleEProcess:
        if not isinstance(data, Mapping):
            raise ValueError("data must be a mapping")
        for req_key in ("mu_0", "alpha", "max_bet_fraction"):
            if req_key not in data:
                raise ValueError(f"{req_key} is required")
        two_sided = data.get("two_sided", False)
        if not isinstance(two_sided, bool):
            raise ValueError(f"two_sided must be a bool, got {two_sided!r}")
        proc = cls(
            mu_0=data["mu_0"],
            alpha=data["alpha"],
            max_bet_fraction=data["max_bet_fraction"],
            two_sided=two_sided,
        )

        def _req_finite(key: str, default: float | None = None) -> float:
            raw = data.get(key, default)
            if not _is_real_finite(raw):
                raise ValueError(f"{key} must be a finite non-bool number, got {raw!r}")
            return float(raw)

        lam_upper = _req_finite("lam_upper")
        a_upper = _req_finite("a_upper")
        log_e_upper = _req_finite("log_e_upper")
        lam_lower = _req_finite("lam_lower", 0.0)
        a_lower = _req_finite("a_lower", 1.0)
        log_e_lower = _req_finite("log_e_lower", 0.0)
        log_e_value = _req_finite("log_e_value")
        max_log_e_value = _req_finite("max_log_e_value")
        step_raw = data.get("step_count")
        if isinstance(step_raw, bool) or not isinstance(step_raw, int) or step_raw < 0:
            raise ValueError(
                f"step_count must be a non-negative non-bool integer, got {step_raw!r}"
            )

        if a_upper < 1.0 or a_lower < 1.0:
            raise ValueError("a_upper and a_lower must be >= 1.0")
        if not (0.0 <= lam_upper <= proc._max_lam_upper):
            raise ValueError(
                f"lam_upper={lam_upper} must be in [0, {proc._max_lam_upper}]"
            )
        if not (0.0 <= lam_lower <= proc._max_lam_lower):
            raise ValueError(
                f"lam_lower={lam_lower} must be in [0, {proc._max_lam_lower}]"
            )
        if step_raw == 0 and (
            log_e_upper != 0.0
            or log_e_lower != 0.0
            or log_e_value != 0.0
            or max_log_e_value != 0.0
            or lam_upper != 0.0
            or lam_lower != 0.0
            or a_upper != 1.0
            or a_lower != 1.0
        ):
            raise ValueError("inconsistent nonzero martingale state with step_count=0")
        if max_log_e_value < log_e_value:
            raise ValueError("max_log_e_value must be >= log_e_value")
        expected_log_e = (
            math.log(0.5) + _logaddexp(log_e_upper, log_e_lower)
            if two_sided
            else log_e_upper
        )
        if abs(log_e_value - expected_log_e) > 1e-6:
            raise ValueError(
                f"log_e_value={log_e_value} inconsistent with expected {expected_log_e}"
            )

        proc._lam_upper = lam_upper
        proc._a_upper = a_upper
        proc._log_e_upper = log_e_upper
        proc._lam_lower = lam_lower
        proc._a_lower = a_lower
        proc._log_e_lower = log_e_lower
        proc._log_e_value = log_e_value
        proc._max_log_e_value = max_log_e_value
        proc._step_count = step_raw
        return proc


def merge_dependent_e_values(
    e_values: Sequence[float],
    weights: Sequence[float] | None = None,
) -> float:
    """Merge arbitrarily dependent e-values via convex weighted arithmetic mean."""
    if isinstance(e_values, (str, bytes)) or not isinstance(e_values, Sequence):
        raise ValueError(
            "e_values must be a non-empty sequence of finite non-negative numbers"
        )
    k = len(e_values)
    if k == 0:
        raise ValueError("e_values must be non-empty")
    clean_e = [
        _validate_nonneg_finite(e, f"e_values[{i}]") for i, e in enumerate(e_values)
    ]
    max_e = max(clean_e)

    if weights is None:
        if max_e == 0.0:
            return 0.0
        return max_e * (math.fsum(e / max_e for e in clean_e) / k)

    if isinstance(weights, (str, bytes)) or not isinstance(weights, Sequence):
        raise ValueError("weights must be a sequence of finite non-negative numbers")
    if len(weights) != k:
        raise ValueError(
            f"weights length ({len(weights)}) must match e_values length ({k})"
        )
    clean_w = [
        _validate_nonneg_finite(w, f"weights[{i}]") for i, w in enumerate(weights)
    ]
    w_sum = math.fsum(clean_w)
    if abs(w_sum - 1.0) > _WEIGHT_SUM_TOL:
        raise ValueError(
            f"weights must sum to 1.0 (tol={_WEIGHT_SUM_TOL}), got {w_sum}"
        )
    if max_e == 0.0:
        return 0.0
    norm_w = [w / w_sum for w in clean_w]
    return max_e * math.fsum(w * (e / max_e) for w, e in zip(norm_w, clean_e))


def _normalize_candidates(
    candidates: Mapping[str, float] | Sequence[tuple[str, float]],
) -> list[tuple[str, float]]:
    items: list[tuple[str, float]] = []
    seen: set[str] = set()
    raw_pairs: Iterable[tuple[Any, Any]]
    if isinstance(candidates, Mapping):
        raw_pairs = candidates.items()
    elif isinstance(candidates, Sequence) and not isinstance(candidates, (str, bytes)):
        raw_pairs = candidates
    else:
        raise ValueError(
            "candidates must be a mapping or sequence of (id, e_value) pairs"
        )

    for pair in raw_pairs:
        if not isinstance(pair, tuple) or len(pair) != 2:
            raise ValueError(
                f"each candidate must be a (id, e_value) pair, got {pair!r}"
            )
        cid, raw_e = pair
        if not isinstance(cid, str) or not cid.strip():
            raise ValueError(f"candidate id must be a non-empty string, got {cid!r}")
        cid_clean = cid.strip()
        if cid_clean in seen:
            raise ValueError(f"duplicate candidate id: {cid_clean!r}")
        seen.add(cid_clean)
        e_val = _validate_nonneg_finite(raw_e, f"e_value[{cid_clean!r}]")
        items.append((cid_clean, e_val))
    return items


@dataclass(frozen=True)
class EBHSelectionResult:
    """Result of an e-BH FDR wave selection with DecisionContractV1 receipts."""

    alpha: float
    num_candidates: int
    k_star: int
    threshold: float | None
    selected_ids: tuple[str, ...]
    rejected_ids: tuple[str, ...]
    ordered_candidates: tuple[tuple[str, float], ...]
    receipt_id: str
    provenance: str
    decision_contract: dict[str, Any]
    decision_effect: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "producer_id": PRODUCER_ID,
            "provenance": self.provenance,
            "invoked": True,
            "alpha": float(self.alpha),
            "num_candidates": int(self.num_candidates),
            "k_star": int(self.k_star),
            "threshold": None if self.threshold is None else float(self.threshold),
            "selected_ids": list(self.selected_ids),
            "rejected_ids": list(self.rejected_ids),
            "ordered_candidates": [
                [cid, float(ev)] for cid, ev in self.ordered_candidates
            ],
            "receipt_id": self.receipt_id,
            "decision_contract": dict(self.decision_contract),
            "decision_effect": dict(self.decision_effect),
        }


def ebh_fdr_select(
    candidates: Mapping[str, float] | Sequence[tuple[str, float]],
    *,
    alpha: float = 0.05,
    consumer_id: str = DEFAULT_CONSUMER_ID,
    provenance: str = "live_execution",
    ops_dir: Path | str | None = None,
) -> EBHSelectionResult:
    """Run Benjamini-Hochberg for e-values (e-BH) under arbitrary dependence.

    Selects top ``k* = max { k in 1..K : e_(k) >= K / (alpha * k) }`` candidates
    after sorting descending by e-value (tie-breaking by candidate ID ascending).
    """
    alpha_val = _validate_open_unit(alpha, "alpha")
    consumer = _validate_consumer_id(consumer_id)
    canonical_prov = _validate_provenance(provenance)
    items = _normalize_candidates(candidates)
    items.sort(key=lambda pair: (-pair[1], pair[0]))

    k_total = len(items)
    k_star = 0
    threshold: float | None = None
    alpha_f = Fraction(str(alpha_val))
    for rank, (_, e_val) in enumerate(items, start=1):
        if Fraction(str(e_val)) * alpha_f * rank >= k_total:
            k_star = rank
            threshold = float(Fraction(k_total) / (alpha_f * rank))

    selected_ids = tuple(cid for cid, _ in items[:k_star])
    rejected_ids = tuple(cid for cid, _ in items[k_star:])
    receipt_id = uuid.uuid4().hex
    changed = k_total > 0 and k_star < k_total

    contract: dict[str, Any] = {
        "schema_version": DECISION_CONTRACT_SCHEMA,
        "producer_id": PRODUCER_ID,
        "identified_consumer": consumer,
        "activation_mechanism": "ebh_wave_fdr.select",
        "default_on": True,
    }
    effect: dict[str, Any] = {
        "schema_version": DECISION_EFFECT_SCHEMA,
        "producer_id": PRODUCER_ID,
        "claimed_state": "EFFECTIVE" if changed else "INVOKED",
        "provenance": canonical_prov,
        "crash_count": 0,
        "behavioral_delta": {
            "changed": changed,
            "before": f"unfiltered:{k_total}",
            "after": f"selected:{k_star}",
            "receipt_id": receipt_id,
        },
    }

    if ops_dir is not None:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        record_organ_activation(
            PRODUCER_ID,
            ops_dir=ops_dir,
            phase="ebh_wave_fdr.select",
            invoked=True,
            effective=changed,
            provenance=canonical_prov,
            detail={
                "alpha": alpha_val,
                "num_candidates": k_total,
                "k_star": k_star,
                "threshold": threshold,
                "selected_ids": list(selected_ids),
                "rejected_ids": list(rejected_ids),
            },
            decision_contract=contract,
            decision_effect=effect,
        )

    return EBHSelectionResult(
        alpha=alpha_val,
        num_candidates=k_total,
        k_star=k_star,
        threshold=threshold,
        selected_ids=selected_ids,
        rejected_ids=rejected_ids,
        ordered_candidates=tuple(items),
        receipt_id=receipt_id,
        provenance=canonical_prov,
        decision_contract=contract,
        decision_effect=effect,
    )


class EBHWaveFDRSelector:
    """Stateful selector wrapping ``ebh_fdr_select`` across wave candidates."""

    def __init__(
        self,
        *,
        alpha: float = 0.05,
        consumer_id: str = DEFAULT_CONSUMER_ID,
    ) -> None:
        self.alpha = _validate_open_unit(alpha, "alpha")
        self.consumer_id = _validate_consumer_id(consumer_id)
        self.history: list[EBHSelectionResult] = []

    def select(
        self,
        candidates: Mapping[str, float] | Sequence[tuple[str, float]],
        *,
        provenance: str = "live_execution",
        ops_dir: Path | str | None = None,
    ) -> EBHSelectionResult:
        result = ebh_fdr_select(
            candidates,
            alpha=self.alpha,
            consumer_id=self.consumer_id,
            provenance=provenance,
            ops_dir=ops_dir,
        )
        self.history.append(result)
        return result

    def select_from_processes(
        self,
        processes: Mapping[str, BettingMartingaleEProcess],
        *,
        provenance: str = "live_execution",
        ops_dir: Path | str | None = None,
    ) -> EBHSelectionResult:
        if not isinstance(processes, Mapping):
            raise ValueError(
                "processes must be a mapping of candidate_id -> BettingMartingaleEProcess"
            )
        e_map: dict[str, float] = {}
        for cid, proc in processes.items():
            if not isinstance(proc, BettingMartingaleEProcess):
                raise TypeError(
                    f"process for {cid!r} must be a BettingMartingaleEProcess"
                )
            e_val = _validate_nonneg_finite(proc.e_value, f"process[{cid!r}].e_value")
            e_map[cid] = e_val
        return self.select(e_map, provenance=provenance, ops_dir=ops_dir)

    def merge_and_select(
        self,
        grouped_e_values: Mapping[str, Sequence[float]],
        *,
        weights: Mapping[str, Sequence[float]] | None = None,
        provenance: str = "live_execution",
        ops_dir: Path | str | None = None,
    ) -> EBHSelectionResult:
        if not isinstance(grouped_e_values, Mapping):
            raise ValueError(
                "grouped_e_values must be a mapping of candidate_id -> sequence of e-values"
            )
        if weights is not None and not isinstance(weights, Mapping):
            raise ValueError(
                "weights must be a mapping of candidate_id -> sequence of weights"
            )
        merged: dict[str, float] = {}
        for cid, evs in grouped_e_values.items():
            w = weights.get(cid) if weights is not None else None
            merged[cid] = merge_dependent_e_values(evs, weights=w)
        return self.select(merged, provenance=provenance, ops_dir=ops_dir)

    def reset(self) -> None:
        self.history.clear()
