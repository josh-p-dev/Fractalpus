"""Procedural Cerebellum — backward-compatible dynamic facade.

All implementations live in modular cells under
``fractalpus.smartscripts.cerebellum_cells.trajectory``. This facade dynamically
re-exports the full public API and internal monkeypatchable seam helpers so
existing imports and ``monkeypatch.setattr`` hooks continue to work unchanged.

Honesty Ladder:
- Compiled steady-state playbooks execute locally at $0 token cost
  (``tokens_used == 0``, ``estimated_cost_usd == 0.0``,
  ``execution_tier == "local_deterministic_smartscript"``) targeting ``<50ms`` SLA.
- Drift escalation invokes a pluggable resolver supporting the hosted Jev
  Vision API (``resolver_kind == "hosted_api"``, TypeSafe Std 2027 hosted
  pricing imported from ``fractalpus.budget.ledger``).
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.smartscripts.cerebellum_cells import trajectory as _trajectory_cells
from fractalpus.smartscripts.graduation_pipeline import (
    CrystallizationReceipt,  # noqa: F401
    CrystallizationReport,
    LiveTrajectory,
    ScrubReport,  # noqa: F401
    compute_trajectory_sha256,  # noqa: F401
    crystallize_live_trajectories,
    normalize_trajectory_steps,  # noqa: F401
    scrub_trajectory_steps,  # noqa: F401
    scrub_trajectory_text,  # noqa: F401
    verify_zero_leaks,  # noqa: F401
)

_EXPORTS = _trajectory_cells.collect_all_exports()
globals().update(_EXPORTS)

_CerebellumError = _EXPORTS["CerebellumError"]


def require_finite_number(
    value: Any,
    name: str,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
) -> float:
    """Validate that *value* is a finite non-bool int/float within optional bounds."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _CerebellumError(f"{name} must be a finite non-bool number, got {value!r}")
    try:
        numeric = float(value)
    except OverflowError as exc:
        raise _CerebellumError(f"{name} overflows float range, got {value!r}") from exc
    if not math.isfinite(numeric):
        raise _CerebellumError(f"{name} must be finite (no NaN/Inf), got {value!r}")
    if minimum is not None and numeric < minimum:
        raise _CerebellumError(f"{name} must be >= {minimum}, got {numeric!r}")
    if maximum is not None and numeric > maximum:
        raise _CerebellumError(f"{name} must be <= {maximum}, got {numeric!r}")
    return numeric


def require_positive_int(
    value: Any,
    name: str,
    *,
    minimum: int = 1,
) -> int:
    """Validate that *value* is an exact non-bool int >= *minimum*."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise _CerebellumError(f"{name} must be an exact non-bool int, got {value!r}")
    if value < minimum:
        raise _CerebellumError(f"{name} must be >= {minimum}, got {value!r}")
    return value


def _validate_metric_value(value: Any, name: str) -> Any:
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        try:
            numeric = float(value)
        except OverflowError as exc:
            raise _CerebellumError(f"{name} overflows float range, got {value!r}") from exc
        if not math.isfinite(numeric):
            raise _CerebellumError(f"{name} must be finite (no NaN/Inf), got {value!r}")
        return value
    if isinstance(value, Mapping):
        return validate_trajectory_metrics(value, _prefix=f"{name}.")
    if isinstance(value, (list, tuple)):
        return [
            _validate_metric_value(item, f"{name}[{idx}]")
            for idx, item in enumerate(value)
        ]
    raise _CerebellumError(f"{name} has unsupported metric type {type(value).__name__}")


def validate_trajectory_metrics(
    metrics: Mapping[str, Any],
    *,
    _prefix: str = "",
) -> dict[str, Any]:
    """Fail-closed validator for trajectory metric mappings."""
    if not isinstance(metrics, Mapping):
        raise _CerebellumError(
            f"trajectory metrics must be a mapping, got {type(metrics).__name__}"
        )
    validated: dict[str, Any] = {}
    for key, val in metrics.items():
        if not isinstance(key, str) or not key.strip():
            raise _CerebellumError(
                f"trajectory metric key must be a non-empty string, got {key!r}"
            )
        field_name = f"{_prefix}{key}"
        if isinstance(val, bool) and (
            key.endswith(("_ms", "_sec", "_count", "_score", "_ratio", "_threshold"))
            or key in {"score", "duration", "duration_ms", "threshold", "confidence"}
        ):
            raise _CerebellumError(
                f"{field_name} must be numeric, not bool ({val!r})"
            )
        checked_val = _validate_metric_value(val, field_name)
        if (
            not isinstance(checked_val, bool)
            and isinstance(checked_val, (int, float))
            and (
                key.endswith(("_ms", "_sec", "_count"))
                or key in {"duration", "duration_ms"}
            )
            and checked_val < 0
        ):
            raise _CerebellumError(
                f"{field_name} must be non-negative, got {checked_val!r}"
            )
        validated[key] = checked_val
    return validated


def crystallize_cerebellum_workflows(
    trajectories: Sequence[LiveTrajectory | Mapping[str, Any]],
    *,
    store_dir: Path | str,
    repo_root: Path | str,
    ledger_path: Path | str | None = None,
    min_occurrences: int = 2,
    min_steps: int = 2,
    shadow_cwd: Path | str | None = None,
    timeout_sec: float = 30.0,
    shadow_verifier: Callable[..., Any] | None = None,
) -> CrystallizationReport:
    """Facade entrypoint for autonomous end-to-end workflow crystallization."""
    if isinstance(trajectories, (str, bytes)) or not isinstance(trajectories, Sequence):
        raise _CerebellumError(
            f"trajectories must be a sequence, got {type(trajectories).__name__}"
        )
    if not isinstance(store_dir, (Path, str)) or (
        isinstance(store_dir, str) and not store_dir.strip()
    ):
        raise _CerebellumError("store_dir must be a non-empty path")
    if not isinstance(repo_root, (Path, str)) or (
        isinstance(repo_root, str) and not repo_root.strip()
    ):
        raise _CerebellumError("repo_root must be a non-empty path")
    checked_min_occurrences = require_positive_int(min_occurrences, "min_occurrences", minimum=1)
    checked_min_steps = require_positive_int(min_steps, "min_steps", minimum=1)
    checked_timeout_sec = require_finite_number(timeout_sec, "timeout_sec", minimum=1e-9)
    return crystallize_live_trajectories(
        trajectories,
        store_dir=store_dir,
        repo_root=repo_root,
        ledger_path=ledger_path,
        min_occurrences=checked_min_occurrences,
        min_steps=checked_min_steps,
        shadow_cwd=shadow_cwd,
        timeout_sec=checked_timeout_sec,
        shadow_verifier=shadow_verifier,
    )


_CRYSTALLIZATION_EXPORTS: tuple[str, ...] = (
    "CrystallizationReceipt",
    "CrystallizationReport",
    "LiveTrajectory",
    "ScrubReport",
    "compute_trajectory_sha256",
    "crystallize_cerebellum_workflows",
    "crystallize_live_trajectories",
    "normalize_trajectory_steps",
    "require_finite_number",
    "require_positive_int",
    "scrub_trajectory_steps",
    "scrub_trajectory_text",
    "validate_trajectory_metrics",
    "verify_zero_leaks",
)

__all__ = list(dict.fromkeys([*_trajectory_cells.__all__, *_CRYSTALLIZATION_EXPORTS]))
