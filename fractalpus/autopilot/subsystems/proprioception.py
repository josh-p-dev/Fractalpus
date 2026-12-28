"""Drop-in autopilot subsystem for autonomic org proprioception.

Discovered automatically via ``SUBSYSTEM_SPEC`` with zero edits to
``daemon_supervisor.py``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime, timezone
import importlib
import inspect
import json
import os
from pathlib import Path
import tempfile
import time
from typing import Any

SUBSYSTEM_NAME = "proprioception"
LATEST_REL_PATH = ".ops/proprioception_latest.json"
DEFAULT_CADENCE_SEC = 60.0
DEFAULT_TIMEOUT_SEC = 25.0

_DEPENDENCY_SPECS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "fractalpus.autopilot.proprioception.probes",
        ("collect_proprioception_snapshot", "run_probes"),
    ),
    (
        "fractalpus.autopilot.proprioception.critic",
        ("evaluate_proprioception", "critique_snapshot"),
    ),
    (
        "fractalpus.autopilot.proprioception.reflexes",
        ("execute_reflexes", "apply_reflexes"),
    ),
)


def _utc_iso(ts: float | None = None) -> str:
    """Return an ISO-8601 UTC timestamp string ending in ``Z``."""
    dt = (
        datetime.now(timezone.utc)
        if ts is None
        else datetime.fromtimestamp(ts, tz=timezone.utc)
    )
    return dt.isoformat().replace("+00:00", "Z")


def load_latest_proprioception(repo_root: Path | str) -> dict[str, Any] | None:
    """Safely load ``<repo_root>/.ops/proprioception_latest.json``.

    Returns ``None`` if the file is absent, unreadable, invalid JSON, or not a
    JSON object.
    """
    path = Path(repo_root) / LATEST_REL_PATH
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return data


def _persist_latest(repo_root: Path, payload: Mapping[str, Any]) -> str | None:
    """Atomically write ``payload`` to ``<repo_root>/.ops/proprioception_latest.json``.

    Returns an error string on failure or ``None`` on success.
    """
    target = repo_root / LATEST_REL_PATH
    tmp_path: Path | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=".proprioception_latest_",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            json.dump(dict(payload), handle, indent=2, sort_keys=True, default=str)
            handle.write("\n")
            handle.flush()
        os.replace(tmp_path, target)
        tmp_path = None
        return None
    except (OSError, TypeError, ValueError) as exc:
        return f"{type(exc).__name__}: {exc}"
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _resolve_dependencies() -> tuple[dict[str, Callable[..., Any]], list[str]]:
    """Lazily import proprioception dependency modules and resolve entrypoints."""
    resolved: dict[str, Callable[..., Any]] = {}
    missing: list[str] = []

    for module_name, entrypoints in _DEPENDENCY_SPECS:
        try:
            module = importlib.import_module(module_name)
        except (ImportError, ModuleNotFoundError):
            missing.append(module_name)
            continue

        chosen: Callable[..., Any] | None = None
        for attr in entrypoints:
            candidate = getattr(module, attr, None)
            if callable(candidate):
                chosen = candidate
                break

        if chosen is None:
            missing.append(f"{module_name} ({'|'.join(entrypoints)})")
        else:
            resolved[module_name] = chosen

    return resolved, missing


def _call_adapted(
    fn: Callable[..., Any],
    candidates: tuple[tuple[tuple[Any, ...], dict[str, Any]], ...],
) -> Any:
    """Invoke ``fn`` using the first compatible ``(args, kwargs)`` candidate."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        last_type_error: TypeError | None = None
        for args, kwargs in candidates:
            try:
                return fn(*args, **kwargs)
            except TypeError as exc:
                last_type_error = exc
        if last_type_error is not None:
            raise last_type_error
        raise TypeError(f"Could not bind arguments for {fn!r}")

    for args, kwargs in candidates:
        try:
            sig.bind(*args, **kwargs)
        except TypeError:
            continue
        return fn(*args, **kwargs)

    # Fallback: attempt the primary candidate so callers see a clear TypeError.
    primary_args, primary_kwargs = candidates[0]
    return fn(*primary_args, **primary_kwargs)


def _extract_classification(verdict: Any) -> str:
    if isinstance(verdict, Mapping):
        for key in ("classification", "status", "state"):
            value = verdict.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    elif isinstance(verdict, str) and verdict.strip():
        return verdict.strip()
    return "unknown"


def _extract_founder_interventions(snapshot: Any, verdict: Any) -> float | int | None:
    for source in (verdict, snapshot):
        if not isinstance(source, Mapping):
            continue
        val = source.get("founder_interventions_per_shift")
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return val
        metrics = source.get("metrics")
        if isinstance(metrics, Mapping):
            nested = metrics.get("founder_interventions_per_shift")
            if isinstance(nested, (int, float)) and not isinstance(nested, bool):
                return nested
    return None


def _extract_signals_count(snapshot: Any, verdict: Any) -> int:
    for source in (verdict, snapshot):
        if not isinstance(source, Mapping):
            continue
        count = source.get("signals_count")
        if isinstance(count, int) and not isinstance(count, bool):
            return count
        if isinstance(count, float) and not isinstance(count, bool):
            return int(count)
    for source in (snapshot, verdict):
        if not isinstance(source, Mapping):
            continue
        signals = source.get("signals")
        if isinstance(signals, (list, tuple, set, Mapping)):
            return len(signals)
    return 0


def _extract_actions_taken(reflexes: Any) -> list[Any]:
    if isinstance(reflexes, (list, tuple)):
        return list(reflexes)
    if isinstance(reflexes, Mapping):
        for key in ("actions_taken", "actions", "executed"):
            value = reflexes.get(key)
            if isinstance(value, (list, tuple)):
                return list(value)
    return []


def _extract_latencies(snapshot: Any, verdict: Any, reflexes: Any) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for source in (snapshot, verdict, reflexes):
        if not isinstance(source, Mapping):
            continue
        latencies = source.get("latencies")
        if isinstance(latencies, Mapping):
            merged.update(latencies)
    return merged


def run_proprioception(
    repo_root: Path | str,
    config: Mapping[str, Any] | None = None,
    *,
    dry_run: bool | None = None,
) -> dict[str, Any]:
    """Execute one autonomic org proprioception tick and persist its receipt."""
    repo_path = Path(repo_root)
    if dry_run is not None:
        effective_dry_run = bool(dry_run)
    elif isinstance(config, Mapping):
        effective_dry_run = bool(config.get("dry_run", False))
    else:
        effective_dry_run = False

    resolved, missing = _resolve_dependencies()
    if missing:
        receipt: dict[str, Any] = {
            "status": "waiting_for_dependencies",
            "classification": "waiting_for_dependencies",
            "probe_elapsed_ms": 0.0,
            "founder_interventions_per_shift": None,
            "signals_count": 0,
            "actions_taken": [],
            "latencies": {},
            "missing_dependencies": missing,
            "timestamp_utc": _utc_iso(),
            "dry_run": effective_dry_run,
        }
        persist_error = _persist_latest(repo_path, receipt)
        if persist_error is not None:
            receipt["persist_error"] = persist_error
        return receipt

    probe_fn = resolved["fractalpus.autopilot.proprioception.probes"]
    critic_fn = resolved["fractalpus.autopilot.proprioception.critic"]
    reflexes_fn = resolved["fractalpus.autopilot.proprioception.reflexes"]

    try:
        t0 = time.perf_counter()
        snapshot = _call_adapted(
            probe_fn,
            (
                ((repo_path,), {"config": config}),
                ((repo_path,), {}),
                ((), {}),
            ),
        )
        probe_elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

        verdict = _call_adapted(
            critic_fn,
            (
                ((snapshot,), {"config": config}),
                ((snapshot,), {}),
                ((repo_path, snapshot), {}),
            ),
        )

        reflexes_result = _call_adapted(
            reflexes_fn,
            (
                (
                    (verdict, snapshot),
                    {"repo_root": repo_path, "dry_run": effective_dry_run},
                ),
                ((verdict, snapshot), {"dry_run": effective_dry_run}),
                ((verdict,), {"dry_run": effective_dry_run}),
                ((verdict,), {}),
            ),
        )

        receipt = {
            "status": "ok",
            "classification": _extract_classification(verdict),
            "probe_elapsed_ms": probe_elapsed_ms,
            "founder_interventions_per_shift": _extract_founder_interventions(
                snapshot, verdict
            ),
            "signals_count": _extract_signals_count(snapshot, verdict),
            "actions_taken": _extract_actions_taken(reflexes_result),
            "latencies": _extract_latencies(snapshot, verdict, reflexes_result),
            "timestamp_utc": _utc_iso(),
            "dry_run": effective_dry_run,
            "snapshot": snapshot,
            "verdict": verdict,
            "reflexes": reflexes_result,
        }
    except Exception as exc:
        receipt = {
            "status": "error",
            "classification": "error",
            "error": f"{type(exc).__name__}: {exc}",
            "probe_elapsed_ms": 0.0,
            "founder_interventions_per_shift": None,
            "signals_count": 0,
            "actions_taken": [],
            "latencies": {},
            "timestamp_utc": _utc_iso(),
            "dry_run": effective_dry_run,
        }

    persist_error = _persist_latest(repo_path, receipt)
    if persist_error is not None:
        receipt["persist_error"] = persist_error
    return receipt


SUBSYSTEM_SPEC: dict[str, Any] = {
    "name": SUBSYSTEM_NAME,
    "cadence_sec": DEFAULT_CADENCE_SEC,
    "timeout_sec": DEFAULT_TIMEOUT_SEC,
    "run": run_proprioception,
}

__all__ = [
    "DEFAULT_CADENCE_SEC",
    "DEFAULT_TIMEOUT_SEC",
    "LATEST_REL_PATH",
    "SUBSYSTEM_NAME",
    "SUBSYSTEM_SPEC",
    "load_latest_proprioception",
    "run_proprioception",
]
