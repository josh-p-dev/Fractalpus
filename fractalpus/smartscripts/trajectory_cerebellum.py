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
import re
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

# Canon Law 1: reject hollowing shortcuts so only genuine OS hardware-write motifs crystallize.
_CANON_LAW_1_HOLLOWING_RE: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("blender_background", re.compile(r"\bblender(?:\.exe)?\b[^\n]*(?:--background|\s-b\b)", re.IGNORECASE)),
    ("bpy_bypass", re.compile(r"\bbpy\b", re.IGNORECASE)),
    ("fluidsynth", re.compile(r"\bfluidsynth(?:\.exe)?\b", re.IGNORECASE)),
    ("reaper_renderproject", re.compile(r"\breaper(?:\.exe)?\b[^\n]*-renderproject\b", re.IGNORECASE)),
    ("cdp_runtime_evaluate", re.compile(r"\bruntime\.evaluate\b", re.IGNORECASE)),
    ("wm_settext", re.compile(r"\bwm_settext\b", re.IGNORECASE)),
    ("private_osc_rpc_bypass", re.compile(r"\b(?:osc_send|send_osc|osc_bypass|reaper_osc|rpc_bypass|jsonrpc_bypass|private_osc|private_rpc)\b", re.IGNORECASE)),
)


def detect_canon_law_1_hollowing(text: str) -> list[str]:
    """Return Canon Law 1 hollowing shortcut labels found in *text*."""
    blob = str(text or "")
    return [label for label, pat in _CANON_LAW_1_HOLLOWING_RE if pat.search(blob)]


def _trajectory_has_hollowing(traj: LiveTrajectory | Mapping[str, Any]) -> list[str]:
    steps = traj.steps if hasattr(traj, "steps") else (traj.get("steps") if isinstance(traj, Mapping) else ())
    blob_parts: list[str] = []
    for step in steps or ():
        if isinstance(step, Mapping):
            for key in ("action", "command", "cmd", "tool_name", "signature"):
                val = step.get(key)
                if val:
                    blob_parts.append(str(val))
            argv = step.get("argv")
            if isinstance(argv, (list, tuple)):
                blob_parts.append(" ".join(str(a) for a in argv))
            params = step.get("params")
            if isinstance(params, Mapping):
                p_argv = params.get("argv")
                if isinstance(p_argv, (list, tuple)):
                    blob_parts.append(" ".join(str(a) for a in p_argv))
                elif params.get("command"):
                    blob_parts.append(str(params["command"]))
        elif step is not None:
            blob_parts.append(str(step))
    return detect_canon_law_1_hollowing("\n".join(blob_parts))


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
    # Canon Law 1: filter out any trajectory containing hollowing shortcuts before crystallization.
    filtered_trajectories = [t for t in trajectories if not _trajectory_has_hollowing(t)]
    return crystallize_live_trajectories(
        filtered_trajectories,
        store_dir=store_dir,
        repo_root=repo_root,
        ledger_path=ledger_path,
        min_occurrences=checked_min_occurrences,
        min_steps=checked_min_steps,
        shadow_cwd=shadow_cwd,
        timeout_sec=checked_timeout_sec,
        shadow_verifier=shadow_verifier,
    )


def validate_step_graph(
    steps: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Fail-closed validator for a trajectory step DAG."""
    if isinstance(steps, (str, bytes)) or not isinstance(steps, Sequence):
        raise _CerebellumError(
            f"steps must be a non-empty sequence, got {type(steps).__name__}"
        )
    if not steps:
        raise _CerebellumError("steps must be a non-empty sequence")

    normalized: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, step in enumerate(steps):
        if not isinstance(step, Mapping):
            raise _CerebellumError(
                f"steps[{idx}] must be a mapping, got {type(step).__name__}"
            )
        raw_id = step.get("step_id") if "step_id" in step else step.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise _CerebellumError(
                f"steps[{idx}] must have a non-empty string 'step_id' (or 'id')"
            )
        step_id = raw_id.strip()
        if step_id in seen_ids:
            raise _CerebellumError(f"Duplicate step_id {step_id!r}")
        seen_ids.add(step_id)

        raw_deps = step.get("depends_on", ())
        if raw_deps is None:
            deps: tuple[str, ...] = ()
        elif isinstance(raw_deps, (str, bytes)) or not isinstance(raw_deps, Sequence):
            raise _CerebellumError(
                f"steps[{idx}].depends_on must be a sequence of step IDs, got {type(raw_deps).__name__}"
            )
        else:
            dep_list: list[str] = []
            for d_idx, dep in enumerate(raw_deps):
                if not isinstance(dep, str) or not dep.strip():
                    raise _CerebellumError(
                        f"steps[{idx}].depends_on[{d_idx}] must be a non-empty string"
                    )
                dep_id = dep.strip()
                if dep_id == step_id:
                    raise _CerebellumError(
                        f"Self-dependency detected for step_id {step_id!r}"
                    )
                dep_list.append(dep_id)
            deps = tuple(dep_list)

        copied = dict(step)
        copied["step_id"] = step_id
        copied["depends_on"] = deps
        normalized.append(copied)

    # Validate unknown dependencies and cycles via Kahn's topological sort
    in_degree: dict[str, int] = {item["step_id"]: 0 for item in normalized}
    dependents: dict[str, list[str]] = {item["step_id"]: [] for item in normalized}
    for item in normalized:
        sid = item["step_id"]
        for dep_id in item["depends_on"]:
            if dep_id not in seen_ids:
                raise _CerebellumError(
                    f"Step {sid!r} depends on unknown step_id {dep_id!r}"
                )
            dependents[dep_id].append(sid)
            in_degree[sid] += 1

    queue: list[str] = [sid for sid, deg in in_degree.items() if deg == 0]
    visited = 0
    while queue:
        current = queue.pop(0)
        visited += 1
        for nxt in dependents[current]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)

    if visited != len(normalized):
        raise _CerebellumError("Cycle detected in trajectory step graph")

    return normalized


def score_trajectory_replay(
    expected_steps: Sequence[Mapping[str, Any]],
    actual_steps: Sequence[Mapping[str, Any]],
    *,
    step_key: str = "action",
) -> dict[str, Any]:
    """Deterministically score an actual trajectory replay against expected steps."""
    expected_norm = validate_step_graph(expected_steps)
    actual_norm = validate_step_graph(actual_steps)

    expected_by_id = {s["step_id"]: s for s in expected_norm}
    actual_by_id = {s["step_id"]: s for s in actual_norm}

    expected_ids = set(expected_by_id)
    actual_ids = set(actual_by_id)
    shared_ids = expected_ids & actual_ids

    missing_step_ids = sorted(expected_ids - actual_ids)
    extra_step_ids = sorted(actual_ids - expected_ids)
    mismatched_step_ids = sorted(
        sid
        for sid in shared_ids
        if expected_by_id[sid].get(step_key) != actual_by_id[sid].get(step_key)
    )
    matched_count = len(shared_ids) - len(mismatched_step_ids)

    expected_shared_order = [s["step_id"] for s in expected_norm if s["step_id"] in shared_ids]
    actual_shared_order = [s["step_id"] for s in actual_norm if s["step_id"] in shared_ids]
    order_match = expected_shared_order == actual_shared_order

    expected_count = len(expected_norm)
    actual_count = len(actual_norm)
    exact_match = (
        not missing_step_ids
        and not extra_step_ids
        and not mismatched_step_ids
        and order_match
    )

    denom = max(expected_count, actual_count)
    ratio = matched_count / denom if denom > 0 else 0.0
    if not order_match:
        ratio *= 0.8
    replay_score = round(min(1.0, max(0.0, ratio)), 6)

    result: dict[str, Any] = {
        "expected_count": expected_count,
        "actual_count": actual_count,
        "matched_count": matched_count,
        "missing_step_ids": missing_step_ids,
        "extra_step_ids": extra_step_ids,
        "mismatched_step_ids": mismatched_step_ids,
        "order_match": order_match,
        "exact_match": exact_match,
        "replay_score": replay_score,
    }
    return validate_trajectory_metrics(result)


_CRYSTALLIZATION_EXPORTS: tuple[str, ...] = (
    "CrystallizationReceipt",
    "CrystallizationReport",
    "LiveTrajectory",
    "ScrubReport",
    "compute_trajectory_sha256",
    "crystallize_cerebellum_workflows",
    "crystallize_live_trajectories",
    "detect_canon_law_1_hollowing",
    "normalize_trajectory_steps",
    "require_finite_number",
    "require_positive_int",
    "score_trajectory_replay",
    "scrub_trajectory_steps",
    "scrub_trajectory_text",
    "validate_step_graph",
    "validate_trajectory_metrics",
    "verify_zero_leaks",
)

__all__ = list(dict.fromkeys([*_trajectory_cells.__all__, *_CRYSTALLIZATION_EXPORTS]))
