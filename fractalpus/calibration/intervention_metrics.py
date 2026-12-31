"""Dual-Axis Calibration Metrics & SS-09..SS-11 Counterfactual Perturbation Sweeps.

1. **Dual-Axis Calibration** (``compute_dual_axis_calibration``):
   - Axis 1 (Predictive Calibration): Brier score, ECE, and sample count computed
     strictly on un-intervened outcomes (``NO_WARNING``, ``IGNORED_FAILED``,
     ``IGNORED_SUCCEEDED``).
   - Axis 2 (Intervention Effectiveness): prevented-disaster uplift, heed-rate,
     counterfactual risk reduction, and cry-wolf rate on intervened warnings.

2. **SS-09..SS-11 Counterfactual Perturbation Sweep Engine**:
   - AST-discovered invariant sweep runner (``discover_invariant_predicates``)
     that discovers invariant/warning predicates without hardcoded caps.
   - Counterfactual sweep (``run_counterfactual_perturbation_sweep``) measuring
     ``delta_failure = failure_rate_without_warning - failure_rate_with_warning``
     to distinguish causal preventive warnings (``delta_failure > 0``) from
     ineffective placebo warnings (``delta_failure == 0``) and regressions
     (``delta_failure < 0``).
"""

from __future__ import annotations

import ast
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.eval.plan_delta_detector import (
    HEEDED_AND_PREVENTED,
    HEEDED_STILL_FAILED,
    IGNORED_FAILED,
    IGNORED_SUCCEEDED,
    NO_WARNING,
    PlanDeltaReceipt,
    is_success_outcome,
)

UNINTERVENED_CLASSES: frozenset[str] = frozenset(
    {NO_WARNING, IGNORED_FAILED, IGNORED_SUCCEEDED}
)
INTERVENED_CLASSES: frozenset[str] = frozenset(
    {HEEDED_AND_PREVENTED, HEEDED_STILL_FAILED}
)


VALID_CLASSES: frozenset[str] = UNINTERVENED_CLASSES | INTERVENED_CLASSES


def _require_finite_float(value: Any, name: str) -> float:
    """Validate that ``value`` is a real, non-boolean, finite number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite numeric value, got {type(value).__name__}")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return result


def _require_int_at_least(value: Any, name: str, minimum: int) -> int:
    """Validate that ``value`` is a non-boolean int >= ``minimum``."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an int >= {minimum}, got {value!r}")
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}")
    return value


def _compute_brier_and_ece(
    probs: Sequence[float],
    labels: Sequence[int],
    *,
    num_bins: int = 10,
) -> tuple[float | None, float | None]:
    bins_count = _require_int_at_least(num_bins, "num_bins", 1)
    if len(probs) != len(labels):
        raise ValueError(
            f"probs and labels must have the same length, got {len(probs)} and {len(labels)}"
        )
    n = len(probs)
    if n == 0:
        return (None, None)

    validated_probs: list[float] = []
    validated_labels: list[int] = []
    for idx, (p, y) in enumerate(zip(probs, labels)):
        validated_probs.append(_require_finite_float(p, f"probs[{idx}]"))
        if isinstance(y, bool) or not isinstance(y, int) or y not in (0, 1):
            raise ValueError(f"labels[{idx}] must be 0 or 1, got {y!r}")
        validated_labels.append(y)

    brier = sum((p - y) ** 2 for p, y in zip(validated_probs, validated_labels)) / n
    bins: list[list[tuple[float, int]]] = [[] for _ in range(bins_count)]
    for p, y in zip(validated_probs, validated_labels):
        idx = min(len(bins) - 1, max(0, int(p * len(bins))))
        bins[idx].append((p, y))

    ece = 0.0
    for bucket in bins:
        if not bucket:
            continue
        avg_conf = sum(p for p, _ in bucket) / len(bucket)
        avg_acc = sum(y for _, y in bucket) / len(bucket)
        ece += (len(bucket) / n) * abs(avg_conf - avg_acc)

    return (round(brier, 6), round(ece, 6))


def compute_dual_axis_calibration(
    receipts: Sequence[PlanDeltaReceipt | Mapping[str, Any]],
    *,
    num_bins: int = 10,
) -> dict[str, Any]:
    """Compute separated Predictive Calibration and Intervention Effectiveness metrics."""
    rows: list[dict[str, Any]] = []
    for idx, r in enumerate(receipts):
        if isinstance(r, PlanDeltaReceipt):
            rows.append(r.to_dict())
        elif isinstance(r, Mapping):
            rows.append(dict(r))
        else:
            raise TypeError(
                f"receipts[{idx}] must be a PlanDeltaReceipt or Mapping, got {type(r).__name__}"
            )

    unintervened_probs: list[float] = []
    unintervened_failure_labels: list[int] = []

    warnings_total = 0
    heeded_total = 0
    prevented_total = 0
    heeded_failed_total = 0
    ignored_failed_total = 0
    cry_wolf_total = 0

    for idx, row in enumerate(rows):
        raw_cls = row.get("classification")
        cls = NO_WARNING if raw_cls is None or raw_cls == "" else str(raw_cls)
        if cls not in VALID_CLASSES:
            raise ValueError(
                f"receipts[{idx}] has unknown classification {cls!r}; "
                f"expected one of {sorted(VALID_CLASSES)}"
            )
        raw_risk = row.get("predicted_risk", 0.5)
        risk = max(0.0, min(1.0, _require_finite_float(raw_risk, f"receipts[{idx}]['predicted_risk']")))
        failed = 0 if is_success_outcome(row.get("outcome", "failure")) else 1

        if cls in UNINTERVENED_CLASSES:
            unintervened_probs.append(risk)
            unintervened_failure_labels.append(failed)

        if cls != NO_WARNING:
            warnings_total += 1
        if cls == HEEDED_AND_PREVENTED:
            heeded_total += 1
            prevented_total += 1
        elif cls == HEEDED_STILL_FAILED:
            heeded_total += 1
            heeded_failed_total += 1
        elif cls == IGNORED_FAILED:
            ignored_failed_total += 1
        elif cls == IGNORED_SUCCEEDED:
            cry_wolf_total += 1

    brier_score, ece = _compute_brier_and_ece(
        unintervened_probs,
        unintervened_failure_labels,
        num_bins=num_bins,
    )

    heed_rate = (heeded_total / warnings_total) if warnings_total > 0 else 0.0
    cry_wolf_rate = (cry_wolf_total / warnings_total) if warnings_total > 0 else 0.0
    prevented_disaster_uplift = (prevented_total / heeded_total) if heeded_total > 0 else 0.0

    # Counterfactual risk reduction: failure rate on ignored warnings minus failure rate on heeded warnings
    ignored_total = ignored_failed_total + cry_wolf_total
    ignored_failure_rate = (ignored_failed_total / ignored_total) if ignored_total > 0 else 0.0
    heeded_failure_rate = (heeded_failed_total / heeded_total) if heeded_total > 0 else 0.0
    counterfactual_risk_reduction = ignored_failure_rate - heeded_failure_rate

    return {
        "total_episodes": len(rows),
        "predictive_calibration": {
            "sample_count": len(unintervened_probs),
            "brier_score": brier_score,
            "ece": ece,
            "excluded_intervened_count": heeded_total,
        },
        "intervention_effectiveness": {
            "warnings_total": warnings_total,
            "heeded_total": heeded_total,
            "prevented_disaster_count": prevented_total,
            "heed_rate": round(heed_rate, 6),
            "prevented_disaster_uplift": round(prevented_disaster_uplift, 6),
            "counterfactual_risk_reduction": round(counterfactual_risk_reduction, 6),
            "cry_wolf_rate": round(cry_wolf_rate, 6),
        },
    }


def discover_invariant_predicates(
    source_or_path: str | Path,
    *,
    prefixes: Sequence[str] = ("check_", "invariant_", "warn_", "guard_"),
) -> list[dict[str, Any]]:
    """AST-discover invariant/warning predicate definitions without hardcoded caps."""
    if isinstance(source_or_path, Path) or (
        isinstance(source_or_path, str)
        and "\n" not in source_or_path
        and Path(source_or_path).is_file()
    ):
        source_text = Path(source_or_path).read_text(encoding="utf-8")
        origin = str(source_or_path)
    else:
        source_text = str(source_or_path)
        origin = "<inline>"

    tree = ast.parse(source_text)
    discovered: list[dict[str, Any]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if any(node.name.startswith(p) for p in prefixes):
                discovered.append(
                    {
                        "name": node.name,
                        "lineno": node.lineno,
                        "args": [arg.arg for arg in node.args.args],
                        "origin": origin,
                    }
                )
    discovered.sort(key=lambda item: (item["lineno"], item["name"]))
    return discovered


@dataclass(frozen=True)
class PerturbationSweepResult:
    """Result of a single warning/invariant counterfactual perturbation sweep."""

    warning_name: str
    trials: int
    failure_rate_with_warning: float
    failure_rate_without_warning: float
    delta_failure: float
    verdict: str
    regression_flagged: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "warning_name": self.warning_name,
            "trials": self.trials,
            "failure_rate_with_warning": round(self.failure_rate_with_warning, 6),
            "failure_rate_without_warning": round(self.failure_rate_without_warning, 6),
            "delta_failure": round(self.delta_failure, 6),
            "verdict": self.verdict,
            "regression_flagged": self.regression_flagged,
        }


def run_counterfactual_perturbation_sweep(
    invariants: Sequence[Mapping[str, Any]],
    *,
    simulator: Callable[[Mapping[str, Any], bool], bool] | None = None,
) -> dict[str, Any]:
    """Run SS-09..SS-11 counterfactual perturbation sweep across warning invariants.

    Each item in ``invariants`` may provide:
    - ``name`` (str)
    - ``failure_rate_with_warning`` / ``failure_rate_without_warning`` (floats), OR
    - ``episodes`` (list of dicts) evaluated with ``simulator(episode, warning_enabled) -> failed``
    """
    results: list[PerturbationSweepResult] = []
    causal_count = 0
    placebo_count = 0
    regression_count = 0

    for idx, item in enumerate(invariants):
        if not isinstance(item, Mapping):
            raise TypeError(
                f"invariants[{idx}] must be a Mapping, got {type(item).__name__}"
            )
        name = str(item.get("name") or "unnamed_invariant")
        episodes = item.get("episodes")
        if simulator is not None and isinstance(episodes, Sequence) and len(episodes) > 0:
            trials = len(episodes)
            with_failures = sum(1 for ep in episodes if simulator(ep, True))
            without_failures = sum(1 for ep in episodes if simulator(ep, False))
            rate_with = with_failures / trials
            rate_without = without_failures / trials
        else:
            raw_trials = item.get("trials", 10)
            trials = _require_int_at_least(raw_trials, f"invariants[{idx}]['trials']", 0)
            raw_with = item.get("failure_rate_with_warning", 0.0)
            raw_without = item.get("failure_rate_without_warning", 0.0)
            rate_with = max(
                0.0,
                min(
                    1.0,
                    _require_finite_float(
                        raw_with, f"invariants[{idx}]['failure_rate_with_warning']"
                    ),
                ),
            )
            rate_without = max(
                0.0,
                min(
                    1.0,
                    _require_finite_float(
                        raw_without, f"invariants[{idx}]['failure_rate_without_warning']"
                    ),
                ),
            )

        delta_failure = rate_without - rate_with
        if delta_failure > 1e-9:
            verdict = "causal_preventive"
            regression_flagged = False
            causal_count += 1
        elif delta_failure < -1e-9:
            verdict = "harmful_regression"
            regression_flagged = True
            regression_count += 1
        else:
            verdict = "ineffective_placebo"
            regression_flagged = False
            placebo_count += 1

        results.append(
            PerturbationSweepResult(
                warning_name=name,
                trials=trials,
                failure_rate_with_warning=rate_with,
                failure_rate_without_warning=rate_without,
                delta_failure=delta_failure,
                verdict=verdict,
                regression_flagged=regression_flagged,
            )
        )

    return {
        "total_invariants": len(results),
        "causal_preventive_count": causal_count,
        "ineffective_placebo_count": placebo_count,
        "regression_count": regression_count,
        "has_regressions": regression_count > 0,
        "results": [r.to_dict() for r in results],
    }
