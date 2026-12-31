"""Exact calibration metrics and non-regression gates for Jev Auto-Tuner."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

try:
    from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0
except ImportError:
    from .client import DEFAULT_MODEL as MODEL_SLUG_JEV_1_16_0

try:
    from fractalpus.budget.ledger import URL_HTTPS_API_TYPESAFE_AI_V1_SYSTEMONE
except ImportError:
    from fractalpus.budget.ledger import (
        HOSTED_JEV_ENDPOINT as URL_HTTPS_API_TYPESAFE_AI_V1_SYSTEMONE,
    )

_BINARY_TRUE = frozenset({"yes", "true", "1", "y", "positive", "pass", "approve", "ok"})
_BINARY_FALSE = frozenset({"no", "false", "0", "n", "negative", "fail", "reject"})
_LOCAL_EXECUTION_MARKERS: tuple[str, ...] = ("local", "offline", "mock")


def _to_binary_label(raw: Any) -> int:
    if isinstance(raw, bool):
        return 1 if raw else 0
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        if raw in (0, 1, 0.0, 1.0):
            return int(raw)
        raise ValueError(f"Expected binary numeric label 0/1, got {raw!r}")
    if isinstance(raw, str):
        norm = raw.strip().lower()
        if norm in _BINARY_TRUE:
            return 1
        if norm in _BINARY_FALSE:
            return 0
    raise ValueError(f"Cannot interpret {raw!r} as a binary label")


def _is_binary_label(raw: Any) -> bool:
    if isinstance(raw, bool):
        return True
    if isinstance(raw, (int, float)) and raw in (0, 1, 0.0, 1.0):
        return True
    return bool(isinstance(raw, str) and raw.strip().lower() in _BINARY_TRUE | _BINARY_FALSE)


def _require_finite_float(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise TypeError(f"{name} must be a finite number, got {value!r}")
    try:
        val = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite number, got {value!r}") from exc
    if not math.isfinite(val):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return val


def _validate_eps(eps: float) -> float:
    eps_f = _require_finite_float(eps, "eps")
    if not (0.0 < eps_f < 0.5):
        raise ValueError(f"eps must be strictly in (0, 0.5), got {eps!r}")
    return eps_f


def _clamp_prob(p: float, eps: float = 0.0) -> float:
    val = _require_finite_float(p, "Probability")
    if val < 0.0 or val > 1.0:
        raise ValueError(f"Probability must be in [0.0, 1.0], got {p!r}")
    if eps > 0.0:
        eps_f = _validate_eps(eps)
        return min(1.0 - eps_f, max(eps_f, val))
    return val


def _extract_gold(case: Mapping[str, Any]) -> Any:
    if not isinstance(case, Mapping):
        raise TypeError(f"Case record must be a mapping, got {type(case).__name__}")
    for key in ("gold", "label", "expected", "target"):
        if key in case:
            return case[key]
    raise ValueError(
        "Case mapping missing required gold label field ('gold', 'label', 'expected', or 'target')"
    )


def _extract_binary_prob(probs: Mapping[str, float]) -> float:
    if not isinstance(probs, Mapping) or not probs:
        raise ValueError("Probabilities mapping must not be empty")
    lower_map = {
        str(k).strip().lower(): _clamp_prob(v) for k, v in probs.items()
    }
    for key in ("yes", "true", "positive", "1", "pass", "approve", "ok"):
        if key in lower_map:
            return _clamp_prob(lower_map[key])
    for key in ("no", "false", "negative", "0", "fail", "reject"):
        if key in lower_map:
            return _clamp_prob(1.0 - lower_map[key])
    if len(lower_map) == 1:
        return _clamp_prob(next(iter(lower_map.values())))
    return _clamp_prob(max(lower_map.values()))


def _predicted_label(result: Any) -> str:
    probs = result.probabilities
    decision = getattr(result, "decision", None)
    if isinstance(decision, str) and decision and (decision in probs or not probs):
        return decision
    if probs:
        return max(probs.items(), key=lambda kv: (float(kv[1]), str(kv[0])))[0]
    return ""


def _use_binary_mode(results: Sequence[Any], cases: Sequence[Mapping[str, Any]]) -> bool:
    if not cases:
        return True
    golds = [_extract_gold(c) for c in cases]
    if all(isinstance(g, (bool, int, float)) and g in (0, 1, 0.0, 1.0) for g in golds):
        return True
    if not all(_is_binary_label(g) for g in golds):
        return False
    all_keys = {str(k).strip().lower() for r in results for k in r.probabilities}
    if len(all_keys) > 2:
        return False
    if all_keys and all_keys.issubset(_BINARY_TRUE | _BINARY_FALSE):
        return True
    gold_strs = {str(g).strip().lower() for g in golds if isinstance(g, str)}
    return bool(gold_strs) and gold_strs.issubset(_BINARY_TRUE | _BINARY_FALSE) and not all(
        str(g) in r.probabilities for g, r in zip(golds, results)
    )


def brier_score(probs: Sequence[float], labels: Sequence[float | int | bool]) -> float:
    """Compute exact binary Brier score: mean((p - y)^2)."""
    if len(probs) != len(labels):
        raise ValueError(f"Length mismatch: {len(probs)} probs vs {len(labels)} labels")
    if not probs:
        raise ValueError("brier_score requires at least one sample")
    total = 0.0
    for p, y in zip(probs, labels):
        pf = _clamp_prob(p)
        yf = float(_to_binary_label(y))
        diff = pf - yf
        total += diff * diff
    return total / len(probs)


def multiclass_brier_score(
    prob_dicts: Sequence[Mapping[str, float]],
    gold_labels: Sequence[Any],
    classes: Sequence[str] | None = None,
) -> float:
    """Compute multiclass Brier score: mean_i sum_c (p_{i,c} - y_{i,c})^2."""
    if len(prob_dicts) != len(gold_labels):
        raise ValueError(
            f"Length mismatch: {len(prob_dicts)} probability dicts vs {len(gold_labels)} labels"
        )
    if not prob_dicts:
        raise ValueError("multiclass_brier_score requires at least one sample")

    if classes is None:
        cls_set: set[str] = set()
        for pd in prob_dicts:
            cls_set.update(str(k) for k in pd)
        for g in gold_labels:
            cls_set.add(str(g))
        cls_list = sorted(cls_set)
    else:
        cls_list = [str(c) for c in classes]

    if not cls_list:
        raise ValueError("multiclass_brier_score requires at least one class")

    total = 0.0
    for pd, gold in zip(prob_dicts, gold_labels):
        if not isinstance(pd, Mapping) or not pd:
            raise ValueError("Each probability dict in multiclass_brier_score must be a non-empty mapping")
        for v in pd.values():
            _clamp_prob(v)
        gold_str = str(gold)
        row_sum = 0.0
        for c in cls_list:
            p_c = _clamp_prob(pd.get(c, 0.0))
            y_c = 1.0 if c == gold_str else 0.0
            diff = p_c - y_c
            row_sum += diff * diff
        total += row_sum
    return total / len(prob_dicts)


def expected_calibration_error(
    probs: Sequence[float],
    labels: Sequence[float | int | bool],
    n_bins: int = 10,
) -> float:
    """Compute Expected Calibration Error (ECE) using equal-width bins in [0, 1]."""
    if len(probs) != len(labels):
        raise ValueError(f"Length mismatch: {len(probs)} probs vs {len(labels)} labels")
    if not probs:
        raise ValueError("expected_calibration_error requires at least one sample")
    if isinstance(n_bins, bool) or not isinstance(n_bins, int) or n_bins < 1:
        raise ValueError(f"n_bins must be an integer >= 1, got {n_bins!r}")

    bin_counts = [0] * n_bins
    bin_prob_sums = [0.0] * n_bins
    bin_label_sums = [0.0] * n_bins

    for p, y in zip(probs, labels):
        pf = _clamp_prob(p)
        yf = float(_to_binary_label(y))
        idx = min(n_bins - 1, int(pf * n_bins))
        bin_counts[idx] += 1
        bin_prob_sums[idx] += pf
        bin_label_sums[idx] += yf

    n = float(len(probs))
    ece = 0.0
    for count, p_sum, y_sum in zip(bin_counts, bin_prob_sums, bin_label_sums):
        if count == 0:
            continue
        avg_conf = p_sum / count
        avg_acc = y_sum / count
        ece += (count / n) * abs(avg_acc - avg_conf)
    return ece


def log_loss(
    probs: Sequence[float],
    labels: Sequence[float | int | bool],
    eps: float = 1e-12,
) -> float:
    """Compute exact binary cross-entropy log loss."""
    if len(probs) != len(labels):
        raise ValueError(f"Length mismatch: {len(probs)} probs vs {len(labels)} labels")
    if not probs:
        raise ValueError("log_loss requires at least one sample")
    eps_f = _validate_eps(eps)

    total = 0.0
    for p, y in zip(probs, labels):
        pf = _clamp_prob(p, eps=eps_f)
        yf = float(_to_binary_label(y))
        total += -(yf * math.log(pf) + (1.0 - yf) * math.log(1.0 - pf))
    return total / len(probs)


@dataclass(frozen=True)
class CalibrationSummary:
    """Summary of exact calibration and accuracy metrics."""

    brier: float
    ece: float
    log_loss: float
    accuracy: float
    n_samples: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "brier": float(self.brier),
            "ece": float(self.ece),
            "log_loss": float(self.log_loss),
            "accuracy": float(self.accuracy),
            "n_samples": int(self.n_samples),
        }


def compute_calibration_summary(
    results: Sequence[Any],
    cases: Sequence[Mapping[str, Any]],
) -> CalibrationSummary:
    """Compute CalibrationSummary for paired EvaluationResult and case sequences."""
    if len(results) != len(cases):
        raise ValueError(f"Length mismatch: {len(results)} results vs {len(cases)} cases")
    if not results:
        raise ValueError("compute_calibration_summary requires at least one sample")

    n = len(results)
    if _use_binary_mode(results, cases):
        probs = [_extract_binary_prob(r.probabilities) for r in results]
        labels = [_to_binary_label(_extract_gold(c)) for c in cases]
        preds = [1 if p >= 0.5 else 0 for p in probs]
        acc = sum(1 for pred, y in zip(preds, labels) if pred == y) / n
        return CalibrationSummary(
            brier=brier_score(probs, labels),
            ece=expected_calibration_error(probs, labels),
            log_loss=log_loss(probs, labels),
            accuracy=acc,
            n_samples=n,
        )

    prob_dicts = [r.probabilities for r in results]
    golds = [str(_extract_gold(c)) for c in cases]
    mc_brier = multiclass_brier_score(prob_dicts, golds)

    eps = 1e-12
    confs: list[float] = []
    corrects: list[int] = []
    ll_total = 0.0
    for r, pd, g in zip(results, prob_dicts, golds):
        pred = _predicted_label(r)
        is_ok = 1 if pred == g else 0
        corrects.append(is_ok)
        max_conf = _clamp_prob(max(pd.values())) if pd else 0.0
        confs.append(max_conf)
        p_gold = _clamp_prob(pd.get(g, 0.0), eps=eps)
        ll_total += -math.log(p_gold)

    return CalibrationSummary(
        brier=mc_brier,
        ece=expected_calibration_error(confs, corrects),
        log_loss=ll_total / n,
        accuracy=sum(corrects) / n,
        n_samples=n,
    )


def item_brier_loss(result: Any, case: Mapping[str, Any]) -> float:
    """Compute per-item Brier loss strictly bounded in [0.0, 1.0].

    For binary cases returns (p - y)^2 in [0.0, 1.0].
    For multiclass cases returns 0.5 * sum_c (p_c - y_c)^2 in [0.0, 1.0],
    guaranteeing paired differences (loss_base - loss_cand) lie in [-1.0, 1.0].
    """
    gold = _extract_gold(case)
    probs = result.probabilities
    if not isinstance(probs, Mapping) or not probs:
        raise ValueError("Probabilities mapping must not be empty")
    if _use_binary_mode([result], [case]):
        p = _extract_binary_prob(probs)
        y = float(_to_binary_label(gold))
        loss = (p - y) ** 2
        return min(1.0, max(0.0, loss))

    gold_str = str(gold)
    keys = {str(k) for k in probs} | {gold_str}
    sq_sum = 0.0
    for k in keys:
        p_k = _clamp_prob(probs.get(k, 0.0))
        y_k = 1.0 if k == gold_str else 0.0
        diff = p_k - y_k
        sq_sum += diff * diff
    return min(1.0, max(0.0, sq_sum / 2.0))


def item_log_loss(
    result: Any,
    case: Mapping[str, Any],
    eps: float = 1e-12,
    normalized: bool = False,
) -> float:
    """Compute per-item cross-entropy log loss.

    If ``normalized=True``, divides by ``-math.log(eps)`` and clamps strictly to ``[0.0, 1.0]``.
    """
    eps_f = _validate_eps(eps)
    gold = _extract_gold(case)
    probs = result.probabilities
    if not isinstance(probs, Mapping) or not probs:
        raise ValueError("Probabilities mapping must not be empty")

    if _use_binary_mode([result], [case]):
        p = _clamp_prob(_extract_binary_prob(probs), eps=eps_f)
        y = float(_to_binary_label(gold))
        loss = -(y * math.log(p) + (1.0 - y) * math.log(1.0 - p))
    else:
        p_gold = _clamp_prob(probs.get(str(gold), 0.0), eps=eps_f)
        loss = -math.log(p_gold)

    if normalized:
        scale = -math.log(eps_f)
        return min(1.0, max(0.0, loss / scale))
    return loss


def temperature_scale_probabilities(
    probs: Mapping[str, float],
    temperature: float,
) -> dict[str, float]:
    """Apply temperature scaling to a probability mapping via log-space softmax."""
    if not isinstance(probs, Mapping) or not probs:
        raise ValueError("probs mapping must not be empty")
    temp = _require_finite_float(temperature, "temperature")
    if temp <= 0.0:
        raise ValueError(f"temperature must be strictly positive, got {temperature!r}")

    keys = [str(k) for k in probs]
    scaled = [math.log(_clamp_prob(v, eps=1e-12)) / temp for v in probs.values()]
    max_scaled = max(scaled)
    exps = [math.exp(s - max_scaled) for s in scaled]
    denom = sum(exps)
    if not math.isfinite(denom) or denom <= 0.0:
        raise ValueError(f"temperature scaling produced invalid normalizer: {denom!r}")
    return {k: e / denom for k, e in zip(keys, exps)}


def fit_temperature_scaling(
    results: Sequence[Any],
    cases: Sequence[Mapping[str, Any]],
    *,
    min_temp: float = 0.05,
    max_temp: float = 10.0,
    grid_steps: int = 40,
) -> float:
    """Fit optimal scalar temperature minimizing mean ``item_log_loss``."""
    if len(results) != len(cases):
        raise ValueError(f"Length mismatch: {len(results)} results vs {len(cases)} cases")
    if not results:
        raise ValueError("fit_temperature_scaling requires at least one sample")
    lo_bound = _require_finite_float(min_temp, "min_temp")
    hi_bound = _require_finite_float(max_temp, "max_temp")
    if not (0.0 < lo_bound < hi_bound):
        raise ValueError(
            f"Require 0 < min_temp < max_temp, got min_temp={min_temp!r}, max_temp={max_temp!r}"
        )
    if isinstance(grid_steps, bool) or not isinstance(grid_steps, int) or grid_steps < 2:
        raise ValueError(f"grid_steps must be an integer >= 2, got {grid_steps!r}")

    n = len(results)

    def _objective(temp: float) -> float:
        total = 0.0
        for r, c in zip(results, cases):
            scaled_probs = temperature_scale_probabilities(r.probabilities, temp)
            proxy = SimpleNamespace(
                probabilities=scaled_probs,
                decision=getattr(r, "decision", None),
            )
            total += item_log_loss(proxy, c)
        return total / n

    log_min = math.log(lo_bound)
    log_max = math.log(hi_bound)
    grid_logs = [log_min + (log_max - log_min) * i / (grid_steps - 1) for i in range(grid_steps)]
    grid_losses = [_objective(math.exp(lg)) for lg in grid_logs]

    best_idx = min(range(grid_steps), key=lambda i: grid_losses[i])
    best_log = grid_logs[best_idx]
    best_loss = grid_losses[best_idx]

    # Local golden-section refinement in log-temperature space around grid minimum.
    a = grid_logs[max(0, best_idx - 1)]
    b = grid_logs[min(grid_steps - 1, best_idx + 1)]
    phi = (math.sqrt(5.0) - 1.0) / 2.0
    c_pt = b - phi * (b - a)
    d_pt = a + phi * (b - a)
    fc = _objective(math.exp(c_pt))
    fd = _objective(math.exp(d_pt))

    for _ in range(32):
        if abs(b - a) < 1e-9:
            break
        if fc < fd:
            b = d_pt
            d_pt = c_pt
            fd = fc
            c_pt = b - phi * (b - a)
            fc = _objective(math.exp(c_pt))
        else:
            a = c_pt
            c_pt = d_pt
            fc = fd
            d_pt = a + phi * (b - a)
            fd = _objective(math.exp(d_pt))

    mid = 0.5 * (a + b)
    f_mid = _objective(math.exp(mid))
    for cand_log, cand_loss in ((c_pt, fc), (d_pt, fd), (mid, f_mid)):
        if cand_loss < best_loss:
            best_log = cand_log
            best_loss = cand_loss

    optimal_temp = math.exp(best_log)
    if not math.isfinite(optimal_temp) or optimal_temp <= 0.0:
        raise ValueError(f"Fitted temperature is not finite and positive: {optimal_temp!r}")
    return optimal_temp


def validate_hosted_jev_receipt(
    receipt: Any,
    *,
    require_live_hosted: bool = True,
) -> dict[str, Any]:
    """Validate a hosted Jev API receipt against model, endpoint, and honesty invariants."""
    if isinstance(receipt, Mapping):
        data = receipt
    elif callable(getattr(receipt, "to_dict", None)):
        converted = receipt.to_dict()
        if not isinstance(converted, Mapping):
            raise TypeError("receipt.to_dict() must return a mapping")
        data = converted
    else:
        raise TypeError("receipt must be a mapping or provide a callable to_dict()")

    raw_model = data.get("model")
    raw_endpoint = data.get("endpoint")
    model = "" if raw_model is None else str(raw_model)
    endpoint = "" if raw_endpoint is None else str(raw_endpoint)
    live_hosted = bool(data.get("live_hosted", False))

    reasons: list[str] = []
    if model != MODEL_SLUG_JEV_1_16_0:
        reasons.append(f"model mismatch: expected {MODEL_SLUG_JEV_1_16_0!r}, got {model!r}")
    if (require_live_hosted or live_hosted) and endpoint not in (
        URL_HTTPS_API_TYPESAFE_AI_V1_SYSTEMONE,
        "/v1/systemone",
    ):
        reasons.append(
            "endpoint mismatch: expected "
            f"{URL_HTTPS_API_TYPESAFE_AI_V1_SYSTEMONE!r} or '/v1/systemone', got {endpoint!r}"
        )
    if require_live_hosted and not live_hosted:
        reasons.append("live_hosted must be True when require_live_hosted=True")

    if live_hosted:
        for field in ("provider", "harness"):
            raw_val = data.get(field)
            norm_val = "" if raw_val is None else str(raw_val).strip().lower()
            if any(marker in norm_val for marker in _LOCAL_EXECUTION_MARKERS):
                reasons.append(
                    f"fabricated local-only Jev claim: {field}={raw_val!r} while live_hosted=True"
                )
        if data.get("zero_cost") is True:
            reasons.append(
                "fabricated unbilled hosted-API claim: zero_cost=True while live_hosted=True"
            )
        if "cost_usd" in data and data["cost_usd"] is not None:
            raw_cost = data["cost_usd"]
            try:
                cost = _require_finite_float(raw_cost, "cost_usd")
            except ValueError as exc:
                reasons.append(str(exc))
            else:
                if cost == 0.0:
                    reasons.append(
                        "fabricated non-positive cost_usd claim: cost_usd==0.0 while live_hosted=True"
                    )
                elif cost < 0.0:
                    reasons.append(f"invalid negative cost_usd: {cost!r}")

    return {
        "ok": len(reasons) == 0,
        "reasons": reasons,
        "model": model,
        "endpoint": endpoint,
        "live_hosted": live_hosted,
    }


def check_calibration_non_regression(
    baseline: CalibrationSummary,
    candidate: CalibrationSummary,
    *,
    brier_tol: float = 0.0,
    ece_tol: float = 0.0,
    log_loss_tol: float = 0.0,
) -> dict[str, Any]:
    """Check that candidate calibration does not regress beyond tolerances."""
    brier_tol_f = _require_finite_float(brier_tol, "brier_tol")
    ece_tol_f = _require_finite_float(ece_tol, "ece_tol")
    log_loss_tol_f = _require_finite_float(log_loss_tol, "log_loss_tol")

    for name, summary in (("baseline", baseline), ("candidate", candidate)):
        _require_finite_float(summary.brier, f"{name}.brier")
        _require_finite_float(summary.ece, f"{name}.ece")
        _require_finite_float(summary.log_loss, f"{name}.log_loss")
        _require_finite_float(summary.accuracy, f"{name}.accuracy")

    deltas = {
        "brier": float(candidate.brier - baseline.brier),
        "ece": float(candidate.ece - baseline.ece),
        "log_loss": float(candidate.log_loss - baseline.log_loss),
        "accuracy": float(candidate.accuracy - baseline.accuracy),
    }
    reasons: list[str] = []
    if deltas["brier"] > brier_tol_f:
        reasons.append(
            f"brier regression: delta={deltas['brier']:.6f} > tol={brier_tol_f:.6f}"
        )
    if deltas["ece"] > ece_tol_f:
        reasons.append(
            f"ece regression: delta={deltas['ece']:.6f} > tol={ece_tol_f:.6f}"
        )
    if deltas["log_loss"] > log_loss_tol_f:
        reasons.append(
            f"log_loss regression: delta={deltas['log_loss']:.6f} > tol={log_loss_tol_f:.6f}"
        )
    return {
        "ok": len(reasons) == 0,
        "reasons": reasons,
        "deltas": deltas,
    }


__all__ = [
    "CalibrationSummary",
    "brier_score",
    "check_calibration_non_regression",
    "compute_calibration_summary",
    "expected_calibration_error",
    "fit_temperature_scaling",
    "item_brier_loss",
    "item_log_loss",
    "log_loss",
    "multiclass_brier_score",
    "temperature_scale_probabilities",
    "validate_hosted_jev_receipt",
]
