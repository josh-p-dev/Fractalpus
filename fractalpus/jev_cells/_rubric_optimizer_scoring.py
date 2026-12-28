"""Validation, statistical scoring, e-value, and rubric evaluation helpers.

Pure Python 3.10+ stdlib cell split from ``rubric_self_optimizer.py`` so every
module under ``fractalpus/jev_cells/`` stays strictly under 900 LOC.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import math
from pathlib import Path
from typing import Any

from ._rubric_optimizer_models import (
    DEFAULT_E_VALUE_BETTING_LAMBDAS,
    RubricMetrics,
    RubricObservation,
    RubricSpec,
)
from .craft_advisor import _max_score_from_qspec


def _require_finite_float(
    value: Any,
    name: str,
    *,
    allow_bool: bool = False,
) -> float:
    if isinstance(value, bool):
        if not allow_bool:
            raise ValueError(f"{name} must be a real number, not bool")
        fval = 1.0 if value else 0.0
    elif isinstance(value, (int, float)):
        try:
            fval = float(value)
        except OverflowError as exc:
            raise ValueError(f"{name} overflows float range") from exc
    else:
        raise ValueError(f"{name} must be a real number, got {type(value).__name__}")
    if not math.isfinite(fval):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return fval


def _validate_unit_prob(
    value: Any,
    name: str,
    *,
    allow_bool: bool = False,
) -> float:
    fval = _require_finite_float(value, name, allow_bool=allow_bool)
    if fval < 0.0 or fval > 1.0:
        raise ValueError(f"{name} must be in [0.0, 1.0], got {fval}")
    return fval


def _validate_choice_prob_dict(
    probs: Any,
    name: str,
) -> dict[str, float]:
    if not isinstance(probs, Mapping):
        raise ValueError(f"{name} must be a probability mapping, got {type(probs).__name__}")
    if not probs:
        raise ValueError(f"{name} must be a non-empty probability mapping")
    cleaned: dict[str, float] = {}
    for k, v in probs.items():
        cleaned[str(k)] = _validate_unit_prob(v, f"{name}[{k!r}]", allow_bool=False)
    total_mass = sum(cleaned.values())
    if not math.isfinite(total_mass) or abs(total_mass - 1.0) > 1e-3:
        raise ValueError(
            f"{name} probability mass must sum to 1.0 (+/- 1e-3), got {total_mass}"
        )
    return cleaned


def brier_score_binary(probs: Sequence[float], outcomes: Sequence[float]) -> float:
    """Compute mean binary Brier score in ``[0.0, 1.0]``."""
    if len(probs) != len(outcomes):
        raise ValueError("probs and outcomes must have equal length")
    if not probs:
        raise ValueError("probs and outcomes must be non-empty")
    total = 0.0
    for idx, (p_raw, y_raw) in enumerate(zip(probs, outcomes)):
        p = _validate_unit_prob(p_raw, f"probs[{idx}]", allow_bool=False)
        y = _validate_unit_prob(y_raw, f"outcomes[{idx}]", allow_bool=True)
        diff = p - y
        total += diff * diff
    return total / len(probs)


def brier_score_multiclass(
    prob_dicts: Sequence[Mapping[str, float]],
    outcomes: Sequence[str],
    classes: Sequence[str] | None = None,
) -> float:
    """Compute mean multiclass Brier score in ``[0.0, 2.0]``."""
    if len(prob_dicts) != len(outcomes):
        raise ValueError("prob_dicts and outcomes must have equal length")
    if not prob_dicts:
        raise ValueError("prob_dicts and outcomes must be non-empty")
    validated_dicts = [
        _validate_choice_prob_dict(probs_raw, f"prob_dicts[{idx}]")
        for idx, probs_raw in enumerate(prob_dicts)
    ]
    if classes is None:
        label_set: set[str] = {str(y) for y in outcomes}
        for d in validated_dicts:
            label_set.update(d.keys())
        class_list = sorted(label_set)
    else:
        class_list = [str(c) for c in classes]
    if not class_list:
        raise ValueError("classes must be non-empty")

    total = 0.0
    for probs, y_raw in zip(validated_dicts, outcomes):
        y = str(y_raw)
        sample_loss = 0.0
        for cls_name in class_list:
            p = probs.get(cls_name, 0.0)
            target = 1.0 if cls_name == y else 0.0
            diff = p - target
            sample_loss += diff * diff
        total += sample_loss
    return total / len(validated_dicts)


def log_loss_binary(
    probs: Sequence[float],
    outcomes: Sequence[float],
    eps: float = 1e-15,
) -> float:
    """Compute mean binary cross-entropy log loss."""
    if len(probs) != len(outcomes):
        raise ValueError("probs and outcomes must have equal length")
    if not probs:
        raise ValueError("probs and outcomes must be non-empty")
    if not (0.0 < eps < 0.5):
        raise ValueError("eps must satisfy 0.0 < eps < 0.5")
    total = 0.0
    for idx, (p_raw, y_raw) in enumerate(zip(probs, outcomes)):
        p = min(max(_validate_unit_prob(p_raw, f"probs[{idx}]", allow_bool=False), eps), 1.0 - eps)
        y = _validate_unit_prob(y_raw, f"outcomes[{idx}]", allow_bool=True)
        total += -(y * math.log(p) + (1.0 - y) * math.log(1.0 - p))
    return total / len(probs)


def log_loss_multiclass(
    prob_dicts: Sequence[Mapping[str, float]],
    outcomes: Sequence[str],
    eps: float = 1e-15,
) -> float:
    """Compute mean multiclass negative log-likelihood."""
    if len(prob_dicts) != len(outcomes):
        raise ValueError("prob_dicts and outcomes must have equal length")
    if not prob_dicts:
        raise ValueError("prob_dicts and outcomes must be non-empty")
    if not (0.0 < eps < 0.5):
        raise ValueError("eps must satisfy 0.0 < eps < 0.5")
    total = 0.0
    for idx, (probs_raw, y_raw) in enumerate(zip(prob_dicts, outcomes)):
        probs = _validate_choice_prob_dict(probs_raw, f"prob_dicts[{idx}]")
        y = str(y_raw)
        p_raw = probs.get(y, 0.0)
        p = min(max(p_raw, eps), 1.0 - eps)
        total += -math.log(p)
    return total / len(prob_dicts)


def _compute_calibration_bins(
    confidences: Sequence[float],
    correctness: Sequence[float],
    num_bins: int = 10,
) -> tuple[float, list[dict[str, Any]]]:
    if len(confidences) != len(correctness):
        raise ValueError("confidences and correctness must have equal length")
    if num_bins < 1:
        raise ValueError("num_bins must be >= 1")
    bins_data: list[list[tuple[float, float]]] = [[] for _ in range(num_bins)]
    n = len(confidences)
    for idx, (c_raw, y_raw) in enumerate(zip(confidences, correctness)):
        c = _validate_unit_prob(c_raw, f"confidences[{idx}]")
        y = _validate_unit_prob(y_raw, f"correctness[{idx}]")
        bin_idx = min(int(c * num_bins), num_bins - 1)
        bins_data[bin_idx].append((c, y))

    ece = 0.0
    summary_bins: list[dict[str, Any]] = []
    for bin_idx, items in enumerate(bins_data):
        lo = bin_idx / num_bins
        hi = (bin_idx + 1) / num_bins
        count = len(items)
        if count > 0:
            mean_conf = sum(c for c, _ in items) / count
            mean_acc = sum(y for _, y in items) / count
            gap = abs(mean_acc - mean_conf)
            ece += (count / n) * gap
        else:
            mean_conf = 0.0
            mean_acc = 0.0
            gap = 0.0
        summary_bins.append({
            "bin_index": bin_idx,
            "lower": round(lo, 6),
            "upper": round(hi, 6),
            "count": count,
            "mean_confidence": round(mean_conf, 6),
            "mean_accuracy": round(mean_acc, 6),
            "gap": round(gap, 6),
        })
    return ece, summary_bins


def expected_calibration_error(
    confidences: Sequence[float],
    correctness: Sequence[float],
    num_bins: int = 10,
) -> float:
    """Compute equal-width Expected Calibration Error (ECE)."""
    if not confidences and not correctness:
        return 0.0
    ece, _ = _compute_calibration_bins(confidences, correctness, num_bins=num_bins)
    return ece


def compute_f1_accuracy(
    probs: Sequence[float],
    outcomes: Sequence[float],
    threshold: float = 0.5,
) -> tuple[float, float]:
    """Compute binary ``(f1, accuracy)`` at the given probability threshold."""
    if len(probs) != len(outcomes):
        raise ValueError("probs and outcomes must have equal length")
    if not probs:
        return 0.0, 0.0
    tp = fp = tn = fn = 0
    for idx, (p_raw, y_raw) in enumerate(zip(probs, outcomes)):
        p = _validate_unit_prob(p_raw, f"probs[{idx}]")
        y = _validate_unit_prob(y_raw, f"outcomes[{idx}]")
        pred_pos = p >= threshold
        true_pos = y >= 0.5
        if pred_pos and true_pos:
            tp += 1
        elif pred_pos and not true_pos:
            fp += 1
        elif not pred_pos and true_pos:
            fn += 1
        else:
            tn += 1
    accuracy = (tp + tn) / len(probs)
    denom = 2 * tp + fp + fn
    f1 = (2.0 * tp / denom) if denom > 0 else 0.0
    return f1, accuracy


def pearson_correlation(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    """Compute Pearson correlation coefficient, or ``None`` if undefined."""
    if len(xs) != len(ys):
        raise ValueError("xs and ys must have equal length")
    n = len(xs)
    if n < 2:
        return None
    x_vals = [_require_finite_float(v, f"xs[{i}]") for i, v in enumerate(xs)]
    y_vals = [_require_finite_float(v, f"ys[{i}]") for i, v in enumerate(ys)]
    mean_x = sum(x_vals) / n
    mean_y = sum(y_vals) / n
    cov = sum((x - mean_x) * (y - mean_y) for x, y in zip(x_vals, y_vals))
    var_x = sum((x - mean_x) ** 2 for x in x_vals)
    var_y = sum((y - mean_y) ** 2 for y in y_vals)
    if var_x <= 0.0 or var_y <= 0.0:
        return None
    r = cov / math.sqrt(var_x * var_y)
    return max(-1.0, min(1.0, r))


def _average_ranks(values: Sequence[float]) -> list[float]:
    indexed = sorted(enumerate(values), key=lambda pair: pair[1])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(indexed):
        j = i
        while j + 1 < len(indexed) and indexed[j + 1][1] == indexed[i][1]:
            j += 1
        avg_rank = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[indexed[k][0]] = avg_rank
        i = j + 1
    return ranks


def spearman_correlation(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    """Compute Spearman rank correlation with average tie handling."""
    if len(xs) != len(ys):
        raise ValueError("xs and ys must have equal length")
    if len(xs) < 2:
        return None
    x_vals = [_require_finite_float(v, f"xs[{i}]") for i, v in enumerate(xs)]
    y_vals = [_require_finite_float(v, f"ys[{i}]") for i, v in enumerate(ys)]
    return pearson_correlation(_average_ranks(x_vals), _average_ranks(y_vals))


def compute_log_e_value_brier_diff(
    incumbent_briers: Sequence[float],
    candidate_briers: Sequence[float],
    *,
    is_multiclass: bool = False,
) -> float:
    """Compute ``log(e_value)`` for the mixture-betting e-value under ``H0``.

    Sequential validity requires conditionally nonpositive expected gains
    ``E[d_i | F_{i-1}] <= 0`` over unique precommitted evidence units
    ``d_i = (incumbent_i - candidate_i) / scale`` bounded in ``[-1, 1]``
    (``scale=2.0`` for multiclass Brier in ``[0, 2]``, ``1.0`` for binary
    Brier in ``[0, 1]``). Duplicate ``obs_id`` rows are rejected by
    ``evaluate_promotion_gate``.
    """
    if len(incumbent_briers) != len(candidate_briers):
        raise ValueError("incumbent_briers and candidate_briers must have equal length")
    if not incumbent_briers:
        return 0.0

    scale = 2.0 if is_multiclass else 1.0
    diffs: list[float] = []
    for idx, (inc_raw, cand_raw) in enumerate(zip(incumbent_briers, candidate_briers)):
        inc_v = _require_finite_float(inc_raw, f"incumbent_briers[{idx}]")
        cand_v = _require_finite_float(cand_raw, f"candidate_briers[{idx}]")
        d = (inc_v - cand_v) / scale
        diffs.append(max(-1.0, min(1.0, d)))

    log_wealths: list[float] = []
    for lam in DEFAULT_E_VALUE_BETTING_LAMBDAS:
        log_w = sum(math.log(1.0 + lam * d) for d in diffs)
        log_wealths.append(log_w)

    max_lw = max(log_wealths)
    return (
        max_lw
        + math.log(sum(math.exp(lw - max_lw) for lw in log_wealths))
        - math.log(len(log_wealths))
    )


def compute_e_value_brier_diff(
    incumbent_briers: Sequence[float],
    candidate_briers: Sequence[float],
    *,
    is_multiclass: bool = False,
) -> float:
    """Compute a valid sequential mixture-betting e-value under ``H0: E[d] <= 0``.

    Returns a JSON-safe finite float clamped at ``exp(709.0)`` on extreme
    evidence; callers comparing against large thresholds should use
    ``compute_log_e_value_brier_diff``.
    """
    log_e = compute_log_e_value_brier_diff(
        incumbent_briers,
        candidate_briers,
        is_multiclass=is_multiclass,
    )
    return math.exp(min(log_e, 709.0))


def _normalize_scalar(
    value: Any,
    max_score: float | None,
    name: str,
    *,
    allow_bool: bool = False,
) -> float:
    fval = _require_finite_float(value, name, allow_bool=allow_bool)
    if max_score is not None and max_score > 1.0:
        if fval < 0.0 or fval > max_score:
            raise ValueError(f"{name} must be in [0.0, {max_score}], got {fval}")
        return fval / max_score
    if fval < 0.0 or fval > 1.0:
        raise ValueError(f"{name} must be in [0.0, 1.0], got {fval}")
    return fval


def _coerce_choice_probs(pred: Any) -> dict[str, float]:
    if pred is None or not isinstance(pred, Mapping):
        raise ValueError("choice prediction must be a probability mapping")
    if "probabilities" in pred:
        probs_node = pred["probabilities"]
        if not isinstance(probs_node, Mapping):
            raise ValueError("choice prediction 'probabilities' must be a mapping")
        return _validate_choice_prob_dict(probs_node, "prediction.probabilities")
    return _validate_choice_prob_dict(pred, "prediction")


def _median(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2 == 1:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def _collect_choice_classes(
    spec: RubricSpec,
    observations: Sequence[RubricObservation],
) -> list[str]:
    """Return sorted union of declared options, observed outcomes, and predicted keys."""
    classes_set: set[str] = set(spec.options)
    for obs in observations:
        classes_set.add(str(obs.outcome))
        prob_dict = _coerce_choice_probs(obs.prediction)
        classes_set.update(prob_dict.keys())
    return sorted(classes_set)


def evaluate_rubric(
    spec: RubricSpec,
    observations: Sequence[RubricObservation],
    *,
    num_bins: int = 10,
    latency_target_ms: float = 150.0,
) -> RubricMetrics:
    """Evaluate a ``RubricSpec`` across ``observations`` (noul, score, or choice)."""
    if not observations:
        raise ValueError("observations must be non-empty")

    wire = spec.wire_type.strip().lower()
    latencies = [_require_finite_float(obs.latency_ms, "latency_ms") for obs in observations]
    tokens = [int(obs.input_tokens) for obs in observations]
    mean_input_tokens = sum(tokens) / len(tokens)
    p50_latency_ms = _median(latencies)
    within_latency_target = p50_latency_ms <= latency_target_ms

    if wire == "choice":
        prob_dicts = [_coerce_choice_probs(obs.prediction) for obs in observations]
        outcomes_str = [str(obs.outcome) for obs in observations]
        classes = _collect_choice_classes(spec, observations)

        brier = brier_score_multiclass(prob_dicts, outcomes_str, classes=classes)
        ll = log_loss_multiclass(prob_dicts, outcomes_str)

        confs: list[float] = []
        correct: list[float] = []
        preds_top: list[str] = []
        true_class_probs: list[float] = []
        for probs, y in zip(prob_dicts, outcomes_str):
            if probs:
                top_label, top_prob = max(probs.items(), key=lambda kv: (kv[1], kv[0]))
            else:
                top_label, top_prob = "", 0.0
            preds_top.append(top_label)
            confs.append(max(0.0, min(1.0, float(top_prob))))
            correct.append(1.0 if top_label == y else 0.0)
            true_class_probs.append(max(0.0, min(1.0, float(probs.get(y, 0.0)))))

        ece, bins = _compute_calibration_bins(confs, correct, num_bins=num_bins)
        accuracy = sum(correct) / len(correct)

        per_class_f1: list[float] = []
        for cls_name in classes:
            tp = sum(1 for p, y in zip(preds_top, outcomes_str) if p == cls_name and y == cls_name)
            fp = sum(1 for p, y in zip(preds_top, outcomes_str) if p == cls_name and y != cls_name)
            fn = sum(1 for p, y in zip(preds_top, outcomes_str) if p != cls_name and y == cls_name)
            denom = 2 * tp + fp + fn
            per_class_f1.append((2.0 * tp / denom) if denom > 0 else 0.0)
        f1 = sum(per_class_f1) / len(per_class_f1) if per_class_f1 else 0.0

        pearson_r = pearson_correlation(true_class_probs, correct)
        spearman_r = spearman_correlation(true_class_probs, correct)

        counts: dict[str, int] = {c: 0 for c in classes}
        for y in outcomes_str:
            counts[y] = counts.get(y, 0) + 1
        base_dist = {c: counts[c] / len(outcomes_str) for c in classes}
        base_rate_brier = brier_score_multiclass(
            [base_dist] * len(outcomes_str),
            outcomes_str,
            classes=classes,
        )
    else:
        qspec = spec.to_jev_pack()["questions"][spec.rubric_id]
        max_score = _max_score_from_qspec(qspec) if wire == "score" else None
        probs: list[float] = []
        outcomes: list[float] = []
        for idx, obs in enumerate(observations):
            pred_raw = obs.prediction
            if isinstance(pred_raw, Mapping):
                if "probability" in pred_raw:
                    pred_raw = pred_raw["probability"]
                elif "noul" in pred_raw:
                    pred_raw = pred_raw["noul"]
                elif "score" in pred_raw:
                    pred_raw = pred_raw["score"]
                elif "expected_score" in pred_raw:
                    pred_raw = pred_raw["expected_score"]
            p = _normalize_scalar(pred_raw, max_score, f"prediction[{idx}]", allow_bool=False)
            y = _normalize_scalar(obs.outcome, max_score, f"outcome[{idx}]", allow_bool=(wire != "score"))
            probs.append(p)
            outcomes.append(y)

        brier = brier_score_binary(probs, outcomes)
        ll = log_loss_binary(probs, outcomes)
        ece, bins = _compute_calibration_bins(probs, outcomes, num_bins=num_bins)
        f1, accuracy = compute_f1_accuracy(probs, outcomes)
        pearson_r = pearson_correlation(probs, outcomes)
        spearman_r = spearman_correlation(probs, outcomes)
        base_rate = sum(outcomes) / len(outcomes)
        base_rate_brier = brier_score_binary([base_rate] * len(outcomes), outcomes)

    return RubricMetrics(
        rubric_id=spec.rubric_id,
        rubric_version=spec.version,
        count=len(observations),
        brier_score=brier,
        log_loss=ll,
        ece=ece,
        accuracy=accuracy,
        f1=f1,
        pearson_r=pearson_r,
        spearman_r=spearman_r,
        base_rate_brier=base_rate_brier,
        mean_input_tokens=mean_input_tokens,
        p50_latency_ms=p50_latency_ms,
        within_latency_target=within_latency_target,
        bins=bins,
    )


def _load_outcomes_index(
    outcomes_path: str | Path,
) -> tuple[dict[str, Mapping[str, Any]], dict[str, Mapping[str, Any]], dict[str, Mapping[str, Any]]]:
    by_obs: dict[str, Mapping[str, Any]] = {}
    by_call: dict[str, Mapping[str, Any]] = {}
    by_digest: dict[str, Mapping[str, Any]] = {}
    path = Path(outcomes_path)
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            raw = line.strip()
            if not raw:
                continue
            try:
                rec = json.loads(raw)
            except (json.JSONDecodeError, ValueError):
                continue
            if not isinstance(rec, Mapping):
                continue
            if rec.get("obs_id") is not None:
                by_obs[str(rec["obs_id"])] = rec
            if rec.get("call_id") is not None:
                by_call[str(rec["call_id"])] = rec
            if rec.get("state_digest") is not None:
                by_digest[str(rec["state_digest"])] = rec
    return by_obs, by_call, by_digest


def load_observations_jsonl(
    path: str | Path,
    *,
    outcomes_path: str | Path | None = None,
) -> tuple[list[RubricObservation], int]:
    """Load rubric observations from JSONL, safely skipping corrupt lines.

    When ``outcomes_path`` is provided, joins receipt/prediction records with
    outcome records by ``obs_id``, ``call_id``, or ``state_digest``.
    Returns ``(observations, skipped_count)``.
    """
    by_obs: dict[str, Mapping[str, Any]] = {}
    by_call: dict[str, Mapping[str, Any]] = {}
    by_digest: dict[str, Mapping[str, Any]] = {}
    if outcomes_path is not None:
        by_obs, by_call, by_digest = _load_outcomes_index(outcomes_path)

    observations: list[RubricObservation] = []
    skipped = 0
    file_path = Path(path)

    with file_path.open("r", encoding="utf-8") as fh:
        for line in fh:
            raw = line.strip()
            if not raw:
                continue
            try:
                rec = json.loads(raw)
            except (json.JSONDecodeError, ValueError):
                skipped += 1
                continue
            if not isinstance(rec, Mapping):
                skipped += 1
                continue

            obs_id_raw = rec.get("obs_id") or rec.get("call_id") or rec.get("state_digest")
            if obs_id_raw is None:
                skipped += 1
                continue
            obs_id = str(obs_id_raw)

            matched_outcome: Mapping[str, Any] | None = None
            if outcomes_path is not None:
                if rec.get("obs_id") is not None and str(rec["obs_id"]) in by_obs:
                    matched_outcome = by_obs[str(rec["obs_id"])]
                elif rec.get("call_id") is not None and str(rec["call_id"]) in by_call:
                    matched_outcome = by_call[str(rec["call_id"])]
                elif rec.get("state_digest") is not None and str(rec["state_digest"]) in by_digest:
                    matched_outcome = by_digest[str(rec["state_digest"])]

            outcome = (
                matched_outcome["outcome"]
                if matched_outcome is not None and "outcome" in matched_outcome
                else rec.get("outcome")
            )
            if outcome is None:
                skipped += 1
                continue

            if "prediction" in rec:
                prediction = rec["prediction"]
            elif "probability" in rec:
                prediction = rec["probability"]
            elif "answer" in rec:
                prediction = rec["answer"]
            else:
                skipped += 1
                continue

            rubric_id = str(rec.get("rubric_id") or rec.get("judgment_key") or "unknown")
            rubric_version = str(rec.get("rubric_version") or "v0")
            wire_type = str(rec.get("wire_type") or "noul").lower()
            outcome_source = str(
                (matched_outcome.get("outcome_source") if matched_outcome else None)
                or rec.get("outcome_source")
                or "ci"
            )

            # Reject split conflicts between receipt and outcome records to prevent holdout leakage.
            rec_split_raw = rec.get("split")
            out_split_raw = matched_outcome.get("split") if matched_outcome is not None else None
            rec_split = str(rec_split_raw).strip().lower() if rec_split_raw is not None and str(rec_split_raw).strip() else None
            out_split = str(out_split_raw).strip().lower() if out_split_raw is not None and str(out_split_raw).strip() else None
            if rec_split is not None and out_split is not None and rec_split != out_split:
                skipped += 1
                continue
            split = out_split or rec_split or "train"

            raw_latency = rec.get("latency_ms", 0.0)
            raw_tokens = rec.get("input_tokens", 0)
            raw_meta = rec.get("metadata")
            try:
                latency_ms = _require_finite_float(0.0 if raw_latency is None else raw_latency, "latency_ms")
                if latency_ms < 0.0:
                    raise ValueError("latency_ms must be >= 0")
                if raw_tokens is None:
                    input_tokens = 0
                elif isinstance(raw_tokens, bool) or not isinstance(raw_tokens, int):
                    raise ValueError("input_tokens must be an int")
                else:
                    input_tokens = raw_tokens
                if input_tokens < 0:
                    raise ValueError("input_tokens must be >= 0")
                _require_finite_float(input_tokens, "input_tokens")
                if raw_meta is not None and not isinstance(raw_meta, Mapping):
                    raise ValueError("metadata must be a mapping")
                if wire_type == "choice":
                    _coerce_choice_probs(prediction)
                else:
                    pred_val = prediction
                    if isinstance(pred_val, Mapping):
                        for key in ("probability", "noul", "score", "expected_score"):
                            if key in pred_val:
                                pred_val = pred_val[key]
                                break
                    _require_finite_float(pred_val, "prediction", allow_bool=False)
                    if wire_type == "noul":
                        _validate_unit_prob(pred_val, "prediction", allow_bool=False)
                        _validate_unit_prob(outcome, "outcome", allow_bool=True)
            except (TypeError, ValueError, OverflowError):
                skipped += 1
                continue

            meta = dict(raw_meta or {})
            for extra_key in ("call_id", "state_digest", "requested_model", "answered_model"):
                if extra_key in rec and extra_key not in meta:
                    meta[extra_key] = rec[extra_key]

            observations.append(
                RubricObservation(
                    obs_id=obs_id,
                    rubric_id=rubric_id,
                    rubric_version=rubric_version,
                    wire_type=wire_type,
                    prediction=prediction,
                    outcome=outcome,
                    latency_ms=latency_ms,
                    input_tokens=input_tokens,
                    outcome_source=outcome_source,
                    split=split,
                    metadata=meta,
                )
            )

    return observations, skipped
