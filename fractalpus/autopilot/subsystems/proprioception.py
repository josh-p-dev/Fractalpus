# cli-only-intentional: reason=dynamically discovered by daemon_supervisor via SUBSYSTEM_SPEC and re-checked by deferring top-level CLI import in proprioception_cmd.py (#5694) expiry=2027-03-31
"""Drop-in autopilot subsystem for autonomic org proprioception.

Discovered automatically via ``SUBSYSTEM_SPEC`` with zero edits to
``daemon_supervisor.py``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
import importlib
import inspect
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from typing import Any

from fractalpus.autopilot.proprioception.critic import evaluate_snapshot
from fractalpus.autopilot.proprioception.probes import collect_proprioception_snapshot
from fractalpus.autopilot.proprioception.reflexes import apply_reflexes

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
        ("evaluate_snapshot", "evaluate_proprioception", "critique_snapshot"),
    ),
    (
        "fractalpus.autopilot.proprioception.reflexes",
        ("apply_reflexes", "execute_reflexes"),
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
    """Resolve proprioception dependencies, honoring monkeypatched sys.modules entries."""
    resolved: dict[str, Callable[..., Any]] = {}
    missing: list[str] = []

    static_defaults: dict[str, Callable[..., Any]] = {
        "fractalpus.autopilot.proprioception.probes": collect_proprioception_snapshot,
        "fractalpus.autopilot.proprioception.critic": evaluate_snapshot,
        "fractalpus.autopilot.proprioception.reflexes": apply_reflexes,
    }

    for module_name, entrypoints in _DEPENDENCY_SPECS:
        in_sys_modules = module_name in sys.modules
        mod_entry = sys.modules.get(module_name) if in_sys_modules else None

        if in_sys_modules and mod_entry is None:
            missing.append(module_name)
            continue

        if mod_entry is not None and module_name in static_defaults:
            chosen: Callable[..., Any] | None = None
            for attr in entrypoints:
                candidate = getattr(mod_entry, attr, None)
                if callable(candidate):
                    chosen = candidate
                    break
            resolved[module_name] = chosen if chosen is not None else static_defaults[module_name]
            continue

        if module_name in static_defaults:
            resolved[module_name] = static_defaults[module_name]
            continue

        try:
            module = importlib.import_module(module_name)
        except (ImportError, ModuleNotFoundError):
            missing.append(module_name)
            continue

        chosen = None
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


def _to_mapping(obj: Any) -> dict[str, Any] | None:
    """Normalize a ``Mapping`` or dataclass/object exposing ``.to_dict()``."""
    if isinstance(obj, Mapping):
        return dict(obj)
    to_dict = getattr(obj, "to_dict", None)
    if callable(to_dict):
        converted = to_dict()
        if isinstance(converted, Mapping):
            return dict(converted)
    return None


def _to_jsonable(obj: Any) -> Any:
    """Recursively convert nested dataclass/``to_dict()`` outputs to JSON-safe values."""
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    to_dict = getattr(obj, "to_dict", None)
    if callable(to_dict):
        converted = to_dict()
        if isinstance(converted, Mapping):
            return {str(k): _to_jsonable(v) for k, v in converted.items()}
    if is_dataclass(obj) and not isinstance(obj, type):
        return _to_jsonable(asdict(obj))
    if isinstance(obj, Mapping):
        return {str(k): _to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_to_jsonable(item) for item in obj]
    return str(obj)


def _extract_classification(verdict: Any) -> str:
    data = _to_mapping(verdict)
    if data is not None:
        for key in ("health_state", "classification", "status", "state"):
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    elif isinstance(verdict, str) and verdict.strip():
        return verdict.strip()
    return "unknown"


def _extract_founder_interventions(
    snapshot: Any,
    verdict: Any,
    reflexes: Any = None,
) -> int | float | None:
    for source in (verdict, snapshot, reflexes):
        data = _to_mapping(source)
        if data is None:
            continue
        val = data.get("founder_interventions_per_shift")
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return int(val) if isinstance(val, float) and val.is_integer() else val
        metrics = data.get("metrics")
        if isinstance(metrics, Mapping):
            nested = metrics.get("founder_interventions_per_shift")
            if isinstance(nested, (int, float)) and not isinstance(nested, bool):
                return (
                    int(nested)
                    if isinstance(nested, float) and nested.is_integer()
                    else nested
                )
    return None


def _extract_signals_count(snapshot: Any, verdict: Any) -> int:
    for source in (verdict, snapshot):
        data = _to_mapping(source)
        if data is None:
            continue
        count = data.get("signals_count")
        if isinstance(count, int) and not isinstance(count, bool):
            return count
        if isinstance(count, float) and not isinstance(count, bool):
            return int(count)
    for source in (snapshot, verdict):
        data = _to_mapping(source)
        if data is None:
            continue
        signals = data.get("signals")
        if isinstance(signals, (list, tuple, set, Mapping)):
            return len(signals)
    return 0


def _extract_actions_taken(reflexes: Any) -> list[Any]:
    if isinstance(reflexes, (list, tuple)):
        return list(reflexes)
    data = _to_mapping(reflexes)
    if data is not None:
        for key in ("actions_taken", "actions", "executed"):
            value = data.get(key)
            if isinstance(value, (list, tuple)):
                return list(value)
    return []


def _extract_latencies(snapshot: Any, verdict: Any, reflexes: Any) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for source in (snapshot, verdict, reflexes):
        data = _to_mapping(source)
        if data is None:
            continue
        latencies = data.get("latencies")
        if isinstance(latencies, Mapping):
            merged.update(latencies)
        elif isinstance(latencies, (list, tuple)):
            for item in latencies:
                entry = _to_mapping(item)
                if entry is None:
                    continue
                op = entry.get("operation")
                if isinstance(op, str) and op.strip():
                    merged[op.strip()] = entry
    return merged


def _extract_model_receipts(verdict: Any) -> list[dict[str, Any]]:
    data = _to_mapping(verdict)
    if data is None:
        return []
    existing = data.get("model_receipts")
    if isinstance(existing, (list, tuple)):
        return [dict(item) for item in existing if isinstance(item, Mapping)]
    receipts: list[dict[str, Any]] = []
    model_s1 = data.get("model_s1")
    if isinstance(model_s1, str) and model_s1.strip():
        receipts.append(
            {
                "stage": "s1",
                "model": model_s1.strip(),
                "confidence": data.get("confidence"),
                "degraded_reason": data.get("degraded_reason"),
            }
        )
    model_s2 = data.get("model_s2")
    if isinstance(model_s2, str) and model_s2.strip():
        receipts.append(
            {
                "stage": "s2",
                "model": model_s2.strip(),
                "cache_hit": bool(data.get("cache_hit", False)),
            }
        )
    return receipts


def _extract_degraded_reason(verdict: Any) -> str | None:
    data = _to_mapping(verdict)
    if data is None:
        return None
    reason = data.get("degraded_reason")
    if isinstance(reason, str) and reason.strip():
        return reason.strip()
    return None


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
                    (snapshot, verdict),
                    {"ops_dir": repo_path / ".ops", "dry_run": effective_dry_run},
                ),
                (
                    (verdict, snapshot),
                    {"repo_root": repo_path, "dry_run": effective_dry_run},
                ),
                ((verdict, snapshot), {"dry_run": effective_dry_run}),
                ((verdict,), {"dry_run": effective_dry_run}),
                ((verdict,), {}),
            ),
        )

        classification = _extract_classification(verdict)
        snap_map = _to_mapping(snapshot) or {}
        metrics_map = snap_map.get("metrics") if isinstance(snap_map.get("metrics"), Mapping) else {}
        raw_counts_map = snap_map.get("raw_counts") if isinstance(snap_map.get("raw_counts"), Mapping) else {}
        ci_map = snap_map.get("ci") if isinstance(snap_map.get("ci"), Mapping) else {}
        active_shifts = snap_map.get(
            "active_shifts",
            raw_counts_map.get("active_shifts", metrics_map.get("active_shifts")),
        )
        telemetry_records = snap_map.get(
            "telemetry_records",
            raw_counts_map.get("telemetry_records", metrics_map.get("telemetry_records")),
        )
        if classification == "drift_warning":
            max_pr_gate_s = snap_map.get("max_pr_gate_s", ci_map.get("max_pr_gate_s", metrics_map.get("max_pr_gate_s")))
            if (
                max_pr_gate_s is None
                and (active_shifts is None or active_shifts == 0)
                and (telemetry_records is None or telemetry_records == 0)
            ):
                classification = "insufficient_telemetry"
        receipt = {
            "status": "ok",
            "classification": classification,
            "health_state": classification,
            "active_shifts": active_shifts,
            "raw_counts": {
                **dict(raw_counts_map),
                **({"active_shifts": active_shifts} if active_shifts is not None else {}),
            },
            "probe_elapsed_ms": probe_elapsed_ms,
            "founder_interventions_per_shift": _extract_founder_interventions(
                snapshot, verdict, reflexes_result
            ),
            "signals_count": _extract_signals_count(snapshot, verdict),
            "actions_taken": _extract_actions_taken(reflexes_result),
            "latencies": _extract_latencies(snapshot, verdict, reflexes_result),
            "model_receipts": _extract_model_receipts(verdict),
            "degraded_reason": _extract_degraded_reason(verdict),
            "timestamp_utc": _utc_iso(),
            "dry_run": effective_dry_run,
            "snapshot": _to_jsonable(snapshot),
            "verdict": _to_jsonable(verdict),
            "reflexes": _to_jsonable(reflexes_result),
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
