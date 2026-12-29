"""Cellular drop-in fast autopilot tick runner.

Drop any non-underscore module into ``fractalpus/autopilot/ticks/<name>.py``
exporting a module-level ``TICK_SPEC`` mapping:

    TICK_SPEC = {
        "name": "my_tick",
        "cadence_sec": 120.0,
        "budget_sec": 1.5,
        "run": run_my_tick,  # Callable[[Path, Mapping[str, Any]], dict[str, Any]]
    }

``run_autopilot_ticks`` discovers and executes tick cells under strict per-cell
and combined pack latency budgets (< 5.0s default) with fail-open isolation.
"""

from __future__ import annotations

import importlib
import importlib.util
import math
from pathlib import Path
import sys
import threading
import time
from typing import Any, Mapping, Sequence
import uuid
import warnings

DEFAULT_CELL_BUDGET_SEC: float = 1.5
DEFAULT_PACK_BUDGET_SEC: float = 4.5
TICK_SPEC_REQUIRED_KEYS: tuple[str, ...] = ("name", "cadence_sec", "budget_sec", "run")


def validate_tick_spec(
    raw: Any,
    *,
    source: str = "<unknown>",
) -> dict[str, Any]:
    """Validate and normalize a drop-in autopilot ``TICK_SPEC`` mapping."""
    if not isinstance(raw, Mapping):
        raise TypeError(
            f"TICK_SPEC in {source} must be a mapping, got {type(raw).__name__}"
        )

    missing = [key for key in TICK_SPEC_REQUIRED_KEYS if key not in raw]
    if missing:
        raise ValueError(
            f"TICK_SPEC in {source} is missing required key(s): {', '.join(missing)}"
        )

    name = raw["name"]
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"TICK_SPEC['name'] in {source} must be a non-empty string")
    name_norm = name.strip()

    cadence_raw = raw["cadence_sec"]
    if isinstance(cadence_raw, bool) or not isinstance(cadence_raw, (int, float)):
        raise ValueError(f"TICK_SPEC['cadence_sec'] in {source} must be a number")
    cadence_sec = float(cadence_raw)
    if not math.isfinite(cadence_sec) or cadence_sec < 0.0:
        raise ValueError(
            f"TICK_SPEC['cadence_sec'] in {source} must be finite and >= 0"
        )

    budget_raw = raw["budget_sec"]
    if isinstance(budget_raw, bool) or not isinstance(budget_raw, (int, float)):
        raise ValueError(f"TICK_SPEC['budget_sec'] in {source} must be a number")
    budget_sec = float(budget_raw)
    if not math.isfinite(budget_sec) or budget_sec <= 0.0:
        raise ValueError(
            f"TICK_SPEC['budget_sec'] in {source} must be finite and > 0"
        )

    run_fn = raw["run"]
    if not callable(run_fn):
        raise ValueError(f"TICK_SPEC['run'] in {source} must be callable")

    return {
        "name": name_norm,
        "cadence_sec": cadence_sec,
        "budget_sec": budget_sec,
        "run": run_fn,
    }


def _load_module_from_path(py_file: Path) -> Any:
    temp_name = f"_fractalpus_autopilot_tick_{py_file.stem}_{uuid.uuid4().hex[:8]}"
    spec_obj = importlib.util.spec_from_file_location(temp_name, py_file)
    if spec_obj is None or spec_obj.loader is None:
        raise ImportError(f"Could not create module spec for {py_file}")
    mod = importlib.util.module_from_spec(spec_obj)
    sys.modules[temp_name] = mod
    try:
        spec_obj.loader.exec_module(mod)
    finally:
        if sys.modules.get(temp_name) is mod:
            sys.modules.pop(temp_name, None)
    return mod


def discover_autopilot_ticks(
    package_dir: str | Path | None = None,
    *,
    strict: bool = False,
) -> dict[str, dict[str, Any]]:
    """Discover drop-in autopilot tick cells exporting ``TICK_SPEC``.

    Scans ``fractalpus/autopilot/ticks/*.py`` (or ``package_dir`` if given),
    ignoring files starting with ``_``, in deterministic sorted filename order.
    """
    is_default = package_dir is None
    scan_dir = Path(__file__).resolve().parent if is_default else Path(package_dir).resolve()
    if not scan_dir.is_dir():
        return {}

    py_files = sorted(
        p
        for p in scan_dir.iterdir()
        if p.is_file() and p.suffix == ".py" and not p.name.startswith("_")
    )

    discovered: dict[str, dict[str, Any]] = {}
    for py_file in py_files:
        stem = py_file.stem
        source = f"{__name__}.{stem}" if is_default else str(py_file)
        try:
            if is_default:
                mod = importlib.import_module(source)
            else:
                mod = _load_module_from_path(py_file)
        except Exception as exc:
            msg = f"Failed to import autopilot tick '{source}': {type(exc).__name__}: {exc}"
            warnings.warn(msg, RuntimeWarning, stacklevel=2)
            if strict:
                raise
            continue

        raw_spec = getattr(mod, "TICK_SPEC", None)
        if raw_spec is None:
            continue

        try:
            spec = validate_tick_spec(raw_spec, source=source)
        except Exception as exc:
            msg = f"Invalid TICK_SPEC in '{source}': {type(exc).__name__}: {exc}"
            warnings.warn(msg, RuntimeWarning, stacklevel=2)
            if strict:
                raise
            continue

        name = spec["name"]
        if name in discovered:
            msg = f"Duplicate autopilot tick name '{name}' in '{source}'"
            warnings.warn(msg, RuntimeWarning, stacklevel=2)
            if strict:
                raise ValueError(msg)
            continue

        discovered[name] = spec

    return discovered


def _run_cell_isolated(
    name: str,
    run_fn: Any,
    repo_path: Path,
    ctx: Mapping[str, Any],
    timeout_sec: float,
) -> dict[str, Any]:
    """Run a single tick cell inside a daemon thread with a soft deadline."""
    t0 = time.perf_counter()
    box: dict[str, Any] = {"summary": None, "error": None}

    def _target() -> None:
        try:
            res = run_fn(repo_path, ctx)
            box["summary"] = dict(res) if isinstance(res, Mapping) else {"result": res}
        except Exception as exc:
            box["error"] = f"{type(exc).__name__}: {exc}"

    worker = threading.Thread(
        target=_target,
        name=f"autopilot-tick-{name}",
        daemon=True,
    )
    worker.start()
    worker.join(timeout=max(0.0, timeout_sec))
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    if worker.is_alive():
        return {
            "cell": name,
            "status": "timeout",
            "elapsed_ms": elapsed_ms,
            "summary": {"timeout_sec": round(timeout_sec, 3)},
            "error": f"tick_timeout:{round(timeout_sec, 3)}s",
        }

    err = box["error"]
    if err is not None:
        return {
            "cell": name,
            "status": "error",
            "elapsed_ms": elapsed_ms,
            "summary": {},
            "error": str(err),
        }

    summary = box["summary"] if isinstance(box["summary"], dict) else {}
    return {
        "cell": name,
        "status": "ok",
        "elapsed_ms": elapsed_ms,
        "summary": summary,
        "error": None,
    }


def run_autopilot_ticks(
    repo_dir: str | Path,
    *,
    context: Mapping[str, Any] | None = None,
    package_dir: str | Path | None = None,
    cell_budget_sec: float = DEFAULT_CELL_BUDGET_SEC,
    pack_budget_sec: float = DEFAULT_PACK_BUDGET_SEC,
    last_run_ts: Mapping[str, float] | None = None,
    now_ts: float | None = None,
    force: bool = True,
    only: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Discover and execute fast autopilot tick cells under strict budgets.

    Each cell executes in a daemon thread capped at
    ``min(spec['budget_sec'], cell_budget_sec, remaining_pack_budget)``.
    Failures and timeouts are isolated fail-open so sibling cells still execute.
    """
    pack_start = time.perf_counter()
    eff_now = time.time() if now_ts is None else float(now_ts)
    repo_path = Path(repo_dir).expanduser().resolve()
    ctx: dict[str, Any] = dict(context) if context is not None else {}
    ctx.setdefault("now_ts", eff_now)
    ctx.setdefault("dry_run", False)

    eff_cell_budget = max(0.0, float(cell_budget_sec))
    eff_pack_budget = max(0.0, float(pack_budget_sec))

    discovered = discover_autopilot_ticks(package_dir=package_dir)
    if only is not None:
        allowed = {str(item).strip() for item in only if str(item).strip()}
        selected = {name: spec for name, spec in discovered.items() if name in allowed}
    else:
        selected = discovered

    updated_last_run: dict[str, float] = {
        str(k): float(v) for k, v in (last_run_ts or {}).items()
    }

    cells_out: dict[str, dict[str, Any]] = {}
    receipts: list[dict[str, Any]] = []
    ran_count = 0
    error_count = 0
    timeout_count = 0
    skipped_count = 0

    for name, spec in selected.items():
        cadence = float(spec["cadence_sec"])
        prev_ts = updated_last_run.get(name)
        if not force and prev_ts is not None and (eff_now - prev_ts) < cadence:
            receipt = {
                "cell": name,
                "status": "skipped",
                "elapsed_ms": 0.0,
                "summary": {"reason": "cadence_not_elapsed", "cadence_sec": cadence},
                "error": None,
            }
            cells_out[name] = receipt
            receipts.append(receipt)
            skipped_count += 1
            continue

        remaining_pack = eff_pack_budget - (time.perf_counter() - pack_start)
        if remaining_pack <= 0.0:
            receipt = {
                "cell": name,
                "status": "skipped_budget",
                "elapsed_ms": 0.0,
                "summary": {
                    "reason": "pack_budget_exhausted",
                    "pack_budget_sec": eff_pack_budget,
                },
                "error": None,
            }
            cells_out[name] = receipt
            receipts.append(receipt)
            skipped_count += 1
            continue

        cell_deadline = min(float(spec["budget_sec"]), eff_cell_budget, remaining_pack)
        receipt = _run_cell_isolated(name, spec["run"], repo_path, ctx, cell_deadline)
        cells_out[name] = receipt
        receipts.append(receipt)
        updated_last_run[name] = eff_now
        ran_count += 1

        st = receipt["status"]
        if st == "error":
            error_count += 1
        elif st == "timeout":
            timeout_count += 1

    total_elapsed_ms = round((time.perf_counter() - pack_start) * 1000.0, 2)
    overall_status = "degraded" if (error_count > 0 or timeout_count > 0) else "ok"

    return {
        "status": overall_status,
        "elapsed_ms": total_elapsed_ms,
        "pack_budget_sec": eff_pack_budget,
        "cell_budget_sec": eff_cell_budget,
        "cells": cells_out,
        "receipts": receipts,
        "ran_count": ran_count,
        "error_count": error_count,
        "timeout_count": timeout_count,
        "skipped_count": skipped_count,
        "last_run_ts": updated_last_run,
    }


__all__ = [
    "DEFAULT_CELL_BUDGET_SEC",
    "DEFAULT_PACK_BUDGET_SEC",
    "TICK_SPEC_REQUIRED_KEYS",
    "discover_autopilot_ticks",
    "run_autopilot_ticks",
    "validate_tick_spec",
]
