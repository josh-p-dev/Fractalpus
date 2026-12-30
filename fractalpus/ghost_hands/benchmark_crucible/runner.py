"""Benchmark crucible runner with strict privacy rail, timing, and cost accounting."""

from __future__ import annotations

import json
import tempfile
import time
import uuid
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .scenarios import (
    MultiAppFixtureServer,
    ScenarioContext,
    ScenarioSpec,
    StepExecutionResult,
    capture_focus_snapshot,
    get_scenario,
    is_pid_alive,
    list_scenarios,
    terminate_pid,
)

DEFAULT_CAPTURES_RELPATH = Path(".ops") / "captures" / "benchmark_crucible"


class PrivacyRailError(ValueError):
    """Raised when captures_dir violates the hard local-only privacy rail."""


def resolve_repo_root(repo_root: Path | str | None = None) -> Path:
    """Resolve the repository root directory."""
    if repo_root is not None:
        return Path(repo_root).resolve()

    current = Path(__file__).resolve()
    for parent in (current, *current.parents):
        if (parent / ".git").exists() or (parent / "pyproject.toml").exists():
            return parent
    return Path.cwd().resolve()


def _is_under_ops(candidate: Path, root: Path) -> bool:
    ops_root = (root / ".ops").resolve()
    return candidate == ops_root or ops_root in candidate.parents


def _is_inside_repo(candidate: Path, root: Path) -> bool:
    return candidate == root or root in candidate.parents


def validate_captures_dir(
    captures_dir: Path | str | None,
    repo_root: Path | str | None = None,
    run_id: str | None = None,
) -> Path:
    """Validate and resolve the captures directory against the hard privacy rail.

    Captures inside the repository must live under ``<repo_root>/.ops/``.
    Paths strictly outside the repository (e.g., pytest ``tmp_path``) are allowed.
    """
    root = resolve_repo_root(repo_root)
    if captures_dir is None:
        return root / DEFAULT_CAPTURES_RELPATH / (run_id or "run")

    candidate = Path(captures_dir).resolve()
    if _is_inside_repo(candidate, root) and not _is_under_ops(candidate, root):
        raise PrivacyRailError(
            f"captures_dir inside repository must be under .ops/: {candidate}"
        )
    return candidate


def _interpolate_percentile(sorted_samples: list[float], percentile: float) -> float:
    if not sorted_samples:
        return 0.0
    if len(sorted_samples) == 1:
        return float(sorted_samples[0])
    rank = (percentile / 100.0) * (len(sorted_samples) - 1)
    lower = int(rank)
    upper = min(lower + 1, len(sorted_samples) - 1)
    weight = rank - lower
    return float(sorted_samples[lower] * (1.0 - weight) + sorted_samples[upper] * weight)


def compute_percentiles(samples: Sequence[float]) -> dict[str, Any]:
    """Compute latency summary statistics using linear interpolation."""
    if not samples:
        return {
            "p50_ms": 0.0,
            "p95_ms": 0.0,
            "min_ms": 0.0,
            "max_ms": 0.0,
            "mean_ms": 0.0,
            "samples": 0,
        }

    ordered = sorted(float(s) for s in samples)
    return {
        "p50_ms": round(_interpolate_percentile(ordered, 50.0), 6),
        "p95_ms": round(_interpolate_percentile(ordered, 95.0), 6),
        "min_ms": round(ordered[0], 6),
        "max_ms": round(ordered[-1], 6),
        "mean_ms": round(sum(ordered) / len(ordered), 6),
        "samples": len(ordered),
    }


def _generate_run_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{uuid.uuid4().hex[:8]}"


def _serialize_step_result(result: StepExecutionResult | dict[str, Any]) -> dict[str, Any]:
    if isinstance(result, dict):
        return result
    to_dict = getattr(result, "to_dict", None)
    if callable(to_dict):
        return to_dict()
    return {
        key: getattr(result, key)
        for key in dir(result)
        if not key.startswith("_") and not callable(getattr(result, key))
    }


def _build_cost_accounting(
    steps_total: int,
    tasks_total: int,
    jev_usage: dict[str, Any] | None,
) -> dict[str, Any]:
    usage = jev_usage or {}
    s0_tokens = 0
    s0_cost_usd = 0.0
    s1_calls = int(usage.get("calls", 0) or 0)
    s1_input_tokens = int(usage.get("input_tokens", 0) or 0)
    s1_output_tokens = int(usage.get("output_tokens", 0) or 0)
    s1_cost_usd = float(usage.get("cost_usd", 0.0) or 0.0)
    s1_provider = str(usage.get("provider", "hosted_jev_api"))

    total_cost_usd = round(s0_cost_usd + s1_cost_usd, 8)
    cost_per_task_usd = round(total_cost_usd / tasks_total, 8) if tasks_total > 0 else 0.0

    return {
        "s0_deterministic_steps": steps_total,
        "s0_tokens": s0_tokens,
        "s0_cost_usd": s0_cost_usd,
        "s1_hosted_jev_calls": s1_calls,
        "s1_input_tokens": s1_input_tokens,
        "s1_output_tokens": s1_output_tokens,
        "s1_cost_usd": s1_cost_usd,
        "s1_provider": s1_provider,
        "total_cost_usd": total_cost_usd,
        "cost_per_task_usd": cost_per_task_usd,
        "honesty_note": (
            "System-0 steps execute deterministically locally with zero tokens/cost. "
            "System-1 Jev Vision/triage calls (when invoked) route to the hosted jev-1.16.0 "
            "API and are accounted separately; this runner never claims local-only or fake "
            "Jev execution."
        ),
    }


def run_benchmark(
    scenario_ids: Sequence[str] | None = None,
    captures_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
    jev_usage: dict[str, Any] | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Run the benchmark crucible scenarios and return a structured report."""
    effective_run_id = run_id or _generate_run_id()
    timestamp_utc = datetime.now(timezone.utc).isoformat()
    root = resolve_repo_root(repo_root)

    # Validate privacy rail BEFORE creating directories or starting fixture server.
    captures_root = validate_captures_dir(
        captures_dir,
        repo_root=root,
        run_id=effective_run_id,
    )
    captures_root.mkdir(parents=True, exist_ok=True)

    specs: list[ScenarioSpec]
    if scenario_ids is None:
        specs = list(list_scenarios())
    else:
        specs = [get_scenario(sid) for sid in scenario_ids]

    grounding_samples: list[float] = []
    action_samples: list[float] = []
    step_samples: list[float] = []
    scenario_reports: list[dict[str, Any]] = []

    focus_stolen_total = 0
    leaked_processes_total = 0
    tracked_pids_total = 0
    focus_probe_platform = "unknown"
    focus_probe_supported = False
    steps_passed_total = 0
    steps_total = 0
    tasks_passed_total = 0

    with MultiAppFixtureServer() as server:
        for spec in specs:
            scenario_dir = captures_root / spec.scenario_id
            scenario_dir.mkdir(parents=True, exist_ok=True)

            step_records: list[dict[str, Any]] = []
            scenario_passed = True
            scenario_focus_stolen = 0
            scenario_leaked_pids = 0
            scenario_tracked_pids = 0

            with tempfile.TemporaryDirectory(prefix=f"ghost_hands-{spec.scenario_id}-") as tmp_dir:
                ctx = ScenarioContext(
                    base_url=server.base_url,
                    temp_dir=Path(tmp_dir),
                )
                try:
                    for step in spec.steps:
                        steps_total += 1
                        focus_before = capture_focus_snapshot()
                        focus_probe_platform = getattr(focus_before, "platform", focus_probe_platform)
                        focus_probe_supported = bool(
                            focus_probe_supported or getattr(focus_before, "supported", False)
                        )

                        grounding_latency_ms = 0.0
                        action_latency_ms = 0.0
                        ground_data: Any = None
                        action_data: Any = None
                        step_passed = False
                        error_msg: str | None = None

                        try:
                            t0 = time.perf_counter()
                            ground_data = step.ground(ctx)
                            t1 = time.perf_counter()
                            grounding_latency_ms = max((t1 - t0) * 1000.0, 1e-6)

                            t2 = time.perf_counter()
                            action_data = step.act(ctx, ground_data)
                            t3 = time.perf_counter()
                            action_latency_ms = max((t3 - t2) * 1000.0, 1e-6)

                            step_passed = True
                        except Exception as exc:  # noqa: BLE001
                            error_msg = f"{type(exc).__name__}: {exc}"
                            step_passed = False
                        finally:
                            focus_after = capture_focus_snapshot()
                            focus_probe_platform = getattr(focus_after, "platform", focus_probe_platform)
                            focus_probe_supported = bool(
                                focus_probe_supported or getattr(focus_after, "supported", False)
                            )

                        step_latency_ms = grounding_latency_ms + action_latency_ms
                        grounding_samples.append(grounding_latency_ms)
                        action_samples.append(action_latency_ms)
                        step_samples.append(step_latency_ms)

                        before_supported = bool(getattr(focus_before, "supported", False))
                        after_supported = bool(getattr(focus_after, "supported", False))
                        before_handle = getattr(focus_before, "handle", None)
                        after_handle = getattr(focus_after, "handle", None)
                        focus_stolen = bool(
                            before_supported
                            and after_supported
                            and before_handle is not None
                            and after_handle is not None
                            and before_handle != after_handle
                        )
                        if focus_stolen:
                            focus_stolen_total += 1
                            scenario_focus_stolen += 1

                        if step_passed:
                            steps_passed_total += 1
                        else:
                            scenario_passed = False

                        step_result = StepExecutionResult(
                            step_id=step.step_id,
                            description=step.description,
                            passed=step_passed,
                            grounding_latency_ms=round(grounding_latency_ms, 6),
                            action_latency_ms=round(action_latency_ms, 6),
                            step_latency_ms=round(step_latency_ms, 6),
                            focus_before=focus_before,
                            focus_after=focus_after,
                            focus_stolen=focus_stolen,
                            error=error_msg,
                        )
                        step_payload = _serialize_step_result(step_result)
                        capture_payload = {
                            "run_id": effective_run_id,
                            "scenario_id": spec.scenario_id,
                            "step_id": step.step_id,
                            "result": step_payload,
                            "ground_data": ground_data,
                            "action_data": action_data,
                        }
                        capture_path = scenario_dir / f"{step.step_id}.json"
                        capture_path.write_text(
                            json.dumps(capture_payload, indent=2, default=str),
                            encoding="utf-8",
                        )
                        step_records.append(step_payload)
                finally:
                    tracked_pids = list(getattr(ctx, "tracked_pids", ()))
                    scenario_tracked_pids = len(tracked_pids)
                    tracked_pids_total += scenario_tracked_pids
                    for pid in tracked_pids:
                        if is_pid_alive(pid):
                            scenario_leaked_pids += 1
                            terminate_pid(pid)
                    leaked_processes_total += scenario_leaked_pids

            if scenario_passed:
                tasks_passed_total += 1

            scenario_reports.append(
                {
                    "scenario_id": spec.scenario_id,
                    "title": getattr(spec, "title", spec.scenario_id),
                    "passed": scenario_passed,
                    "steps_total": len(spec.steps),
                    "steps_passed": sum(1 for r in step_records if r.get("passed")),
                    "focus_stolen": scenario_focus_stolen,
                    "leaked_processes": scenario_leaked_pids,
                    "tracked_pids_count": scenario_tracked_pids,
                    "steps": step_records,
                }
            )

    tasks_total = len(specs)
    task_success_rate = round(tasks_passed_total / tasks_total, 6) if tasks_total > 0 else 0.0
    all_passed = tasks_passed_total == tasks_total

    raw_captures_gitignored = (
        _is_under_ops(captures_root, root) or not _is_inside_repo(captures_root, root)
    )

    return {
        "run_id": effective_run_id,
        "timestamp_utc": timestamp_utc,
        "summary": {
            "status": "pass" if all_passed else "fail",
            "task_success_rate": task_success_rate,
            "tasks_passed": tasks_passed_total,
            "tasks_total": tasks_total,
            "steps_passed": steps_passed_total,
            "steps_total": steps_total,
        },
        "latency": {
            "grounding_latency_ms": compute_percentiles(grounding_samples),
            "action_latency_ms": compute_percentiles(action_samples),
            "step_latency_ms": compute_percentiles(step_samples),
        },
        "isolation": {
            "focus_stolen": focus_stolen_total,
            "leaked_processes": leaked_processes_total,
            "focus_probe_platform": focus_probe_platform,
            "focus_probe_supported": focus_probe_supported,
            "tracked_pids_count": tracked_pids_total,
        },
        "cost_accounting": _build_cost_accounting(steps_total, tasks_total, jev_usage),
        "scenarios": scenario_reports,
        "privacy": {
            "captures_local_only": True,
            "captures_dir": str(captures_root),
            "raw_captures_gitignored": raw_captures_gitignored,
        },
    }
