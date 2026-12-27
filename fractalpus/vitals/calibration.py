"""Jev outcome calibration (Brier score, 10-bin ECE, threshold suggestions)."""

from __future__ import annotations

import importlib
import importlib.util
import json
import math
import os
import time
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fractalpus.vitals.common import (
    CANONICAL_JEV_LABELS,
    FRACTALPUS_PKG_DIR,
    JEV_OUTCOMES_FILENAME,
    JEV_THRESHOLDS_FILENAME,
    SEMVER_3_0_0,
    _CALIBRATION_ADVISORY_MIN_N,
    _CALIBRATION_AUTOTUNE_MIN_N,
    _CALIBRATION_DEFAULT_THRESHOLD,
    _CALIBRATION_EXPIRY_DAYS,
    _CALIBRATION_IMPROVEMENT_MIN,
    _CALIBRATION_MAX_QUARANTINE_SAMPLES,
    _CALIBRATION_MAX_STEP_DELTA,
    _CALIBRATION_REQUIRED_WINDOWS,
    _CALIBRATION_ROLLBACK_DEGRADATION,
    _CALIBRATION_ROLLBACK_WINDOW,
    _CALIBRATION_THRESHOLD_MAX,
    _CALIBRATION_THRESHOLD_MIN,
    _read_json_object,
    _read_jsonl_objects,
)

def _import_evolve_calibration() -> tuple[Any, Any, Any]:
    """Import ``brier_score``, ``ece_10bin``, ``CalibrationStore`` robustly."""
    mod: Any = None
    try:
        mod = importlib.import_module("fractalpus.evolve_calibration")
    except ImportError:
        mod_path = FRACTALPUS_PKG_DIR / "evolve_calibration.py"
        if mod_path.is_file():
            try:
                spec = importlib.util.spec_from_file_location(
                    "fractalpus._evolve_calibration_fallback", mod_path
                )
                if spec is not None and spec.loader is not None:
                    loaded = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(loaded)
                    mod = loaded
            except Exception:
                mod = None
    brier_fn = getattr(mod, "brier_score", None) if mod is not None else None
    ece_fn = getattr(mod, "ece_10bin", None) if mod is not None else None
    store_cls = getattr(mod, "CalibrationStore", None) if mod is not None else None
    return brier_fn, ece_fn, store_cls


def _fallback_brier_score(probs: Sequence[float], labels: Sequence[int]) -> float:
    """Mean squared error between predicted probabilities and binary labels."""
    if not probs or len(probs) != len(labels):
        return 0.0
    return sum((float(p) - float(y)) ** 2 for p, y in zip(probs, labels)) / len(probs)


def _fallback_ece_10bin(
    probs: Sequence[float],
    labels: Sequence[int],
) -> tuple[float, list[dict[str, Any]]]:
    """Compute 10-bin Expected Calibration Error and reliability diagram bins."""
    n = len(probs)
    bins: list[dict[str, Any]] = []
    for b in range(10):
        lo = b / 10.0
        hi = (b + 1) / 10.0
        if b == 9:
            idxs = [i for i, p in enumerate(probs) if lo <= p <= hi]
        else:
            idxs = [i for i, p in enumerate(probs) if lo <= p < hi]
        count = len(idxs)
        if count == 0:
            bins.append(
                {
                    "bin": b,
                    "low": round(lo, 2),
                    "high": round(hi, 2),
                    "count": 0,
                    "avg_prob": None,
                    "avg_label": None,
                    "gap": 0.0,
                }
            )
        else:
            avg_p = sum(probs[i] for i in idxs) / count
            avg_y = sum(labels[i] for i in idxs) / count
            bins.append(
                {
                    "bin": b,
                    "low": round(lo, 2),
                    "high": round(hi, 2),
                    "count": count,
                    "avg_prob": round(avg_p, 6),
                    "avg_label": round(avg_y, 6),
                    "gap": round(abs(avg_p - avg_y), 6),
                }
            )
    ece = sum((b["count"] / n) * b["gap"] for b in bins) if n > 0 else 0.0
    return round(ece, 6), bins


def _normalize_ece_result(
    raw: Any,
    probs: Sequence[float],
    labels: Sequence[int],
) -> tuple[float, list[dict[str, Any]]]:
    """Normalize ``ece_10bin`` output whether float, ``(ece, bins)`` tuple, or dict."""
    if isinstance(raw, tuple) and len(raw) == 2:
        ece_val, bins_val = raw
        if (
            not isinstance(ece_val, bool)
            and isinstance(ece_val, (int, float))
            and math.isfinite(float(ece_val))
        ):
            return round(float(ece_val), 6), (
                list(bins_val) if isinstance(bins_val, Sequence) else []
            )
    if isinstance(raw, Mapping):
        ece_val = raw.get("ece", 0.0)
        bins_val = raw.get("bins", [])
        if (
            not isinstance(ece_val, bool)
            and isinstance(ece_val, (int, float))
            and math.isfinite(float(ece_val))
        ):
            return round(float(ece_val), 6), (
                list(bins_val) if isinstance(bins_val, Sequence) else []
            )
    if (
        not isinstance(raw, bool)
        and isinstance(raw, (int, float))
        and math.isfinite(float(raw))
    ):
        _, bins_val = _fallback_ece_10bin(probs, labels)
        return round(float(raw), 6), bins_val
    return _fallback_ece_10bin(probs, labels)


def _validate_outcome_probability(raw: Any) -> tuple[float | None, str | None]:
    """Validate predicted probability; reject ``bool`` FIRST, then NaN/Inf/non-numeric/out-of-range."""
    if isinstance(raw, bool):
        return None, "probability_is_bool"
    if not isinstance(raw, (int, float)):
        return None, f"probability_non_numeric:{type(raw).__name__}"
    try:
        val = float(raw)
    except OverflowError:
        return None, "probability_overflow"
    if not math.isfinite(val):
        return None, f"probability_non_finite:{val}"
    if val < 0.0 or val > 1.0:
        return None, f"probability_out_of_range:{val}"
    return val, None


def _validate_outcome_label(raw: Any) -> tuple[int | None, str | None]:
    """Validate ground-truth binary label ``y_true`` in ``{0, 1}`` (rejecting ``bool``)."""
    if isinstance(raw, bool):
        return None, "y_true_is_bool"
    if not isinstance(raw, (int, float)):
        return None, f"y_true_non_numeric:{type(raw).__name__}"
    try:
        val = float(raw)
    except OverflowError:
        return None, "y_true_overflow"
    if not math.isfinite(val):
        return None, f"y_true_non_finite:{val}"
    if val not in (0.0, 1.0):
        return None, f"y_true_not_binary:{raw}"
    return int(val), None


def _suggest_calibrated_threshold(
    probs: Sequence[float],
    labels: Sequence[int],
) -> float:
    """Select threshold in ``[0.25, 0.85]`` maximizing Youden's J (ties -> nearest 0.50)."""
    best_t = _CALIBRATION_DEFAULT_THRESHOLD
    best_j = -1.0
    pos_total = sum(labels)
    neg_total = len(labels) - pos_total
    if pos_total == 0 or neg_total == 0:
        return best_t
    step = 0.05
    cand = _CALIBRATION_THRESHOLD_MIN
    while cand <= _CALIBRATION_THRESHOLD_MAX + 1e-9:
        t = round(cand, 2)
        tp = sum(1 for p, y in zip(probs, labels) if p >= t and y == 1)
        fp = sum(1 for p, y in zip(probs, labels) if p >= t and y == 0)
        tpr = tp / pos_total
        fpr = fp / neg_total
        j = tpr - fpr
        if j > best_j + 1e-9 or (
            abs(j - best_j) <= 1e-9
            and abs(t - _CALIBRATION_DEFAULT_THRESHOLD)
            < abs(best_t - _CALIBRATION_DEFAULT_THRESHOLD)
        ):
            best_j = j
            best_t = t
        cand += step
    return max(_CALIBRATION_THRESHOLD_MIN, min(_CALIBRATION_THRESHOLD_MAX, best_t))


def _build_threshold_provenance(*, reason: str, expiry: str) -> dict[str, Any]:
    """Build a Reason+Expiry provenance block for a persisted threshold entry."""
    return {
        "reason": reason,
        "expiry": expiry,
        "superseded_by": None,
    }


def _check_jev_calibration(
    ops_dir: Path,
    *,
    now_ts: float | None = None,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Evaluate Jev outcome calibration over ``.ops/jev_outcomes.jsonl`` (schema v3)."""
    brier_fn, ece_fn, _store_cls = _import_evolve_calibration()
    compute_brier = brier_fn if callable(brier_fn) else _fallback_brier_score
    evolve_imported = callable(brier_fn) and callable(ece_fn)

    outcomes_path = ops_dir / JEV_OUTCOMES_FILENAME
    thresholds_path = ops_dir / JEV_THRESHOLDS_FILENAME
    exists = outcomes_path.is_file()
    rows = _read_jsonl_objects(outcomes_path) if exists else []

    now_val = float(now_ts) if now_ts is not None else time.time()
    expiry_iso = (
        datetime.fromtimestamp(now_val, tz=timezone.utc)
        + timedelta(days=_CALIBRATION_EXPIRY_DAYS)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")

    valid_count = 0
    quarantined_count = 0
    quarantined_samples: list[dict[str, Any]] = []
    grouped: dict[tuple[str, str], tuple[list[float], list[int]]] = {}

    for idx, rec in enumerate(rows):
        raw_p = rec.get("p")
        if "p" not in rec:
            for alt_key in ("prob", "predicted_prob", "confidence"):
                if alt_key in rec:
                    raw_p = rec.get(alt_key)
                    break
        p_val, p_err = _validate_outcome_probability(raw_p)
        if p_err is not None or p_val is None:
            quarantined_count += 1
            if len(quarantined_samples) < _CALIBRATION_MAX_QUARANTINE_SAMPLES:
                quarantined_samples.append(
                    {
                        "row_index": idx,
                        "status": "SUSPICIOUS",
                        "reason": p_err or "invalid_probability",
                    }
                )
            continue

        raw_y = rec.get("y_true")
        y_val, y_err = _validate_outcome_label(raw_y)
        if y_err is not None or y_val is None:
            quarantined_count += 1
            if len(quarantined_samples) < _CALIBRATION_MAX_QUARANTINE_SAMPLES:
                quarantined_samples.append(
                    {
                        "row_index": idx,
                        "status": "SUSPICIOUS",
                        "reason": y_err or "invalid_y_true",
                    }
                )
            continue

        caller_scope = (
            str(rec.get("caller_scope") or rec.get("scope") or "default").strip()
            or "default"
        )
        label_type = (
            str(rec.get("label_type") or rec.get("label_name") or "unknown").strip()
            or "unknown"
        )
        key = (caller_scope, label_type)
        bucket = grouped.setdefault(key, ([], []))
        bucket[0].append(p_val)
        bucket[1].append(y_val)
        valid_count += 1

    existing_thresholds_doc = _read_json_object(thresholds_path) or {}
    raw_entries = existing_thresholds_doc.get("thresholds")
    threshold_entries: dict[str, dict[str, Any]] = (
        {
            str(k): dict(v)
            for k, v in raw_entries.items()
            if isinstance(v, Mapping)
        }
        if isinstance(raw_entries, Mapping)
        else {}
    )

    groups_out: dict[str, dict[str, Any]] = {}
    advisories: list[dict[str, Any]] = []
    tuned_keys: list[str] = []
    rolled_back_keys: list[str] = []
    thresholds_dirty = False
    alarms: list[dict[str, str]] = []

    for (caller_scope, label_type), (probs, labels) in sorted(grouped.items()):
        n = len(probs)
        key_str = f"{caller_scope}:{label_type}"
        try:
            raw_brier = compute_brier(probs, labels)
            brier = round(float(raw_brier), 6)
        except Exception:
            brier = round(_fallback_brier_score(probs, labels), 6)

        if callable(ece_fn):
            try:
                raw_ece = ece_fn(probs, labels)
                ece, reliability_bins = _normalize_ece_result(raw_ece, probs, labels)
            except Exception:
                ece, reliability_bins = _fallback_ece_10bin(probs, labels)
        else:
            ece, reliability_bins = _fallback_ece_10bin(probs, labels)

        suggested = _suggest_calibrated_threshold(probs, labels)
        advisory_eligible = n >= _CALIBRATION_ADVISORY_MIN_N
        autotune_eligible = n >= _CALIBRATION_AUTOTUNE_MIN_N

        existing = dict(threshold_entries.get(key_str, {}))
        current_threshold = existing.get("threshold", _CALIBRATION_DEFAULT_THRESHOLD)
        if (
            isinstance(current_threshold, bool)
            or not isinstance(current_threshold, (int, float))
            or not math.isfinite(float(current_threshold))
        ):
            current_threshold = _CALIBRATION_DEFAULT_THRESHOLD
        current_threshold = max(
            _CALIBRATION_THRESHOLD_MIN,
            min(_CALIBRATION_THRESHOLD_MAX, float(current_threshold)),
        )
        baseline_threshold = existing.get("baseline_threshold", current_threshold)
        if (
            isinstance(baseline_threshold, bool)
            or not isinstance(baseline_threshold, (int, float))
            or not math.isfinite(float(baseline_threshold))
        ):
            baseline_threshold = current_threshold
        baseline_threshold = max(
            _CALIBRATION_THRESHOLD_MIN,
            min(_CALIBRATION_THRESHOLD_MAX, float(baseline_threshold)),
        )

        tuned = bool(existing.get("tuned", False))
        rolled_back = False

        if advisory_eligible:
            advisories.append(
                {
                    "key": key_str,
                    "caller_scope": caller_scope,
                    "label_type": label_type,
                    "n": n,
                    "brier_score": brier,
                    "ece": ece,
                    "current_threshold": round(current_threshold, 4),
                    "suggested_threshold": round(suggested, 4),
                }
            )

        if autotune_eligible:
            tuned_at_n_raw = existing.get("tuned_at_n")
            post_base_raw = existing.get("post_tune_baseline_brier")
            # Auto-rollback if rolling Brier degrades > 0.05 over the next 20 outcomes.
            if (
                tuned
                and not isinstance(tuned_at_n_raw, bool)
                and isinstance(tuned_at_n_raw, (int, float))
                and not isinstance(post_base_raw, bool)
                and isinstance(post_base_raw, (int, float))
                and n >= int(tuned_at_n_raw) + _CALIBRATION_ROLLBACK_WINDOW
            ):
                start_idx = int(tuned_at_n_raw)
                end_idx = start_idx + _CALIBRATION_ROLLBACK_WINDOW
                post_brier = _fallback_brier_score(
                    probs[start_idx:end_idx],
                    labels[start_idx:end_idx],
                )
                degradation = post_brier - float(post_base_raw)
                if degradation > _CALIBRATION_ROLLBACK_DEGRADATION:
                    rolled_back = True
                    tuned = False
                    threshold_entries[key_str] = {
                        "threshold": round(baseline_threshold, 4),
                        "baseline_threshold": round(baseline_threshold, 4),
                        "tuned": False,
                        "rolled_back": True,
                        "consecutive_improved_windows": 0,
                        "last_window_brier": round(post_brier, 6),
                        "provenance": _build_threshold_provenance(
                            reason=(
                                f"auto_rollback: rolling Brier degraded "
                                f"{degradation:.4f} > {_CALIBRATION_ROLLBACK_DEGRADATION} "
                                f"over {_CALIBRATION_ROLLBACK_WINDOW} outcomes"
                            ),
                            expiry=expiry_iso,
                        ),
                    }
                    rolled_back_keys.append(key_str)
                    thresholds_dirty = True
                    current_threshold = baseline_threshold

            if not rolled_back:
                half = _CALIBRATION_AUTOTUNE_MIN_N // 2
                prev_win_probs = probs[-(2 * half) : -half]
                prev_win_labels = labels[-(2 * half) : -half]
                curr_win_probs = probs[-half:]
                curr_win_labels = labels[-half:]
                prev_brier = _fallback_brier_score(prev_win_probs, prev_win_labels)
                curr_brier = _fallback_brier_score(curr_win_probs, curr_win_labels)
                improvement = prev_brier - curr_brier

                consec_raw = existing.get("consecutive_improved_windows", 0)
                consec = (
                    int(consec_raw)
                    if isinstance(consec_raw, int) and not isinstance(consec_raw, bool)
                    else 0
                )
                if improvement >= _CALIBRATION_IMPROVEMENT_MIN:
                    consec += 1
                else:
                    consec = 0

                if consec >= _CALIBRATION_REQUIRED_WINDOWS:
                    delta = max(
                        -_CALIBRATION_MAX_STEP_DELTA,
                        min(_CALIBRATION_MAX_STEP_DELTA, suggested - current_threshold),
                    )
                    new_threshold = round(
                        max(
                            _CALIBRATION_THRESHOLD_MIN,
                            min(_CALIBRATION_THRESHOLD_MAX, current_threshold + delta),
                        ),
                        4,
                    )
                    threshold_entries[key_str] = {
                        "threshold": new_threshold,
                        "baseline_threshold": round(baseline_threshold, 4),
                        "tuned": True,
                        "rolled_back": False,
                        "tuned_at_n": n,
                        "post_tune_baseline_brier": round(curr_brier, 6),
                        "consecutive_improved_windows": consec,
                        "last_window_brier": round(curr_brier, 6),
                        "provenance": _build_threshold_provenance(
                            reason=(
                                f"auto_tuned: Brier improved {improvement:.4f} >= "
                                f"{_CALIBRATION_IMPROVEMENT_MIN} across {consec} "
                                f"consecutive windows (delta={new_threshold - current_threshold:+.4f})"
                            ),
                            expiry=expiry_iso,
                        ),
                    }
                    tuned_keys.append(key_str)
                    thresholds_dirty = True
                    current_threshold = new_threshold
                    tuned = True
                elif key_str in threshold_entries:
                    updated_entry = dict(threshold_entries[key_str])
                    updated_entry["consecutive_improved_windows"] = consec
                    updated_entry["last_window_brier"] = round(curr_brier, 6)
                    threshold_entries[key_str] = updated_entry

        groups_out[key_str] = {
            "caller_scope": caller_scope,
            "label_type": label_type,
            "is_canonical_label": label_type in CANONICAL_JEV_LABELS,
            "n": n,
            "brier_score": brier,
            "ece": ece,
            "reliability_diagram": reliability_bins,
            "advisory_eligible": advisory_eligible,
            "autotune_eligible": autotune_eligible,
            "current_threshold": round(current_threshold, 4),
            "suggested_threshold": round(suggested, 4),
            "tuned": tuned,
            "rolled_back": rolled_back,
        }

    if thresholds_dirty:
        payload = {
            "schema_version": SEMVER_3_0_0,
            "updated_at": datetime.fromtimestamp(now_val, tz=timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
            "thresholds": dict(sorted(threshold_entries.items())),
        }
        try:
            thresholds_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = thresholds_path.with_name(
                f".{thresholds_path.name}.{os.getpid()}.tmp"
            )
            tmp_path.write_text(
                json.dumps(payload, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            os.replace(tmp_path, thresholds_path)
        except OSError:
            thresholds_dirty = False

    if not exists or len(rows) == 0:
        status = "no_opportunity"
    elif quarantined_count > 0:
        status = "advisory"
    elif advisories:
        status = "advisory"
    else:
        status = "ok"

    if ops_dir.is_dir() or os.environ.get("FRACTALPUS_OPS_DIR"):
        try:
            from fractalpus.octopus_ledger.emitter import record_organ_activation

            organ_id = "fractalpus.vitals.calibration"
            eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
            effective = bool(groups_out or tuned_keys or rolled_back_keys)
            record_organ_activation(
                organ_id,
                phase="close_wave",
                invoked=True,
                effective=effective,
                provenance="live_execution",
                decision_contract={
                    "schema_version": "DecisionContractV1",
                    "producer_id": organ_id,
                    "identified_consumer": "fractalpus.vitals.runner",
                    "activation_mechanism": "close_wave:run_vitals",
                    "default_on": True,
                },
                decision_effect={
                    "schema_version": "DecisionEffectV1",
                    "producer_id": organ_id,
                    "claimed_state": "EFFECTIVE" if effective else "INVOKED",
                    "provenance": "live_execution",
                    "crash_count": 0,
                    "behavioral_delta": {
                        "changed": effective,
                        "before": "uncalibrated",
                        "after": (
                            f"status={status}:groups={len(groups_out)}"
                            f":advisories={len(advisories)}:tuned={len(tuned_keys)}"
                            f":rolled_back={len(rolled_back_keys)}"
                        ),
                        "receipt_id": f"calibration:{status}:{len(rows)}:{valid_count}",
                    },
                },
                detail={
                    "surface": "close_wave",
                    "event": "vitals.calibration.threshold_suggestion_emitted",
                    "status": status,
                    "groups_count": len(groups_out),
                    "advisories_count": len(advisories),
                    "tuned_count": len(tuned_keys),
                    "rolled_back_count": len(rolled_back_keys),
                },
                ops_dir=eff_ops,
            )
        except Exception:
            pass

    return (
        {
            "status": status,
            "schema_version": SEMVER_3_0_0,
            "outcomes_path": str(outcomes_path),
            "outcomes_exists": exists,
            "thresholds_path": str(thresholds_path),
            "total_rows": len(rows),
            "valid_count": valid_count,
            "quarantined_count": quarantined_count,
            "quarantine_status": "SUSPICIOUS" if quarantined_count > 0 else "CLEAN",
            "quarantined_samples": quarantined_samples,
            "canonical_labels": list(CANONICAL_JEV_LABELS),
            "groups": groups_out,
            "advisories": advisories,
            "tuned_keys": tuned_keys,
            "rolled_back_keys": rolled_back_keys,
            "thresholds_updated": thresholds_dirty,
            "evolve_calibration_imported": evolve_imported,
        },
        alarms,
    )
