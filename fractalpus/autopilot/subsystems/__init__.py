"""Cellular drop-in autopilot subsystem discovery.

Drop any non-underscore module into ``fractalpus/autopilot/subsystems/<name>.py``
exporting a module-level ``SUBSYSTEM_SPEC`` mapping:

    SUBSYSTEM_SPEC = {
        "name": "my_subsystem",
        "cadence_sec": 60.0,
        "timeout_sec": 30.0,
        "run": run_my_subsystem,  # Callable[[Path, Mapping[str, Any]], dict[str, Any]]
    }

``AutopilotDaemonSupervisor`` discovers and wires these subsystems automatically
with zero edits to ``daemon_supervisor.py``.
"""

from __future__ import annotations

import importlib
import importlib.util
import math
import sys
import uuid
import warnings
from collections.abc import Mapping
from pathlib import Path
from typing import Any

SUBSYSTEM_SPEC_REQUIRED_KEYS: tuple[str, ...] = ("name", "cadence_sec", "timeout_sec", "run")


def validate_subsystem_spec(
    raw: Any,
    *,
    source: str = "<unknown>",
) -> dict[str, Any]:
    """Validate and normalize a drop-in autopilot ``SUBSYSTEM_SPEC`` mapping."""
    if not isinstance(raw, Mapping):
        raise TypeError(
            f"SUBSYSTEM_SPEC in {source} must be a mapping, got {type(raw).__name__}"
        )

    missing = [key for key in SUBSYSTEM_SPEC_REQUIRED_KEYS if key not in raw]
    if missing:
        raise ValueError(
            f"SUBSYSTEM_SPEC in {source} is missing required key(s): {', '.join(missing)}"
        )

    name = raw["name"]
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"SUBSYSTEM_SPEC['name'] in {source} must be a non-empty string")
    name_norm = name.strip()

    cadence_raw = raw["cadence_sec"]
    if isinstance(cadence_raw, bool) or not isinstance(cadence_raw, (int, float)):
        raise ValueError(f"SUBSYSTEM_SPEC['cadence_sec'] in {source} must be a number")  # noqa: TRY004
    cadence_sec = float(cadence_raw)
    if not math.isfinite(cadence_sec) or cadence_sec < 0.0:
        raise ValueError(
            f"SUBSYSTEM_SPEC['cadence_sec'] in {source} must be finite and >= 0"
        )

    timeout_raw = raw["timeout_sec"]
    if isinstance(timeout_raw, bool) or not isinstance(timeout_raw, (int, float)):
        raise ValueError(f"SUBSYSTEM_SPEC['timeout_sec'] in {source} must be a number")  # noqa: TRY004
    timeout_sec = float(timeout_raw)
    if not math.isfinite(timeout_sec) or timeout_sec <= 0.0:
        raise ValueError(
            f"SUBSYSTEM_SPEC['timeout_sec'] in {source} must be finite and > 0"
        )

    run_fn = raw["run"]
    if not callable(run_fn):
        raise ValueError(f"SUBSYSTEM_SPEC['run'] in {source} must be callable")  # noqa: TRY004

    return {
        "name": name_norm,
        "cadence_sec": cadence_sec,
        "timeout_sec": timeout_sec,
        "run": run_fn,
    }


def _load_module_from_path(py_file: Path) -> Any:
    temp_name = f"_fractalpus_autopilot_sub_{py_file.stem}_{uuid.uuid4().hex[:8]}"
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


def discover_autopilot_subsystems(
    package_dir: str | Path | None = None,
    *,
    strict: bool = False,
) -> dict[str, dict[str, Any]]:
    """Discover drop-in autopilot subsystems exporting ``SUBSYSTEM_SPEC``.

    Scans ``fractalpus/autopilot/subsystems/*.py`` (or ``package_dir`` if given),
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
            msg = f"Failed to import autopilot subsystem '{source}': {type(exc).__name__}: {exc}"
            warnings.warn(msg, RuntimeWarning, stacklevel=2)
            if strict:
                raise
            continue

        raw_spec = getattr(mod, "SUBSYSTEM_SPEC", None)
        if raw_spec is None:
            continue

        try:
            spec = validate_subsystem_spec(raw_spec, source=source)
        except Exception as exc:
            msg = f"Invalid SUBSYSTEM_SPEC in '{source}': {type(exc).__name__}: {exc}"
            warnings.warn(msg, RuntimeWarning, stacklevel=2)
            if strict:
                raise
            continue

        name = spec["name"]
        if name in discovered:
            msg = f"Duplicate autopilot subsystem name '{name}' in '{source}'"
            warnings.warn(msg, RuntimeWarning, stacklevel=2)
            if strict:
                raise ValueError(msg)
            continue

        discovered[name] = spec

    return discovered


from . import downstream_auto_upgrade as downstream_auto_upgrade
from . import github_living_sync as github_living_sync
from . import smartscript_crystallizer as smartscript_crystallizer

__all__ = [
    "SUBSYSTEM_SPEC_REQUIRED_KEYS",
    "discover_autopilot_subsystems",
    "validate_subsystem_spec",
]
