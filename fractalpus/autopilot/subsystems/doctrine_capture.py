"""Drop-in autopilot subsystem for incremental doctrine candidate capture.

Discovered automatically via ``SUBSYSTEM_SPEC`` with zero edits to
``daemon_supervisor.py``.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SUBSYSTEM_NAME = "doctrine_capture"
DEFAULT_CADENCE_SEC = 3600.0
DEFAULT_TIMEOUT_SEC = 120.0


def _utc_iso(ts: float | None = None) -> str:
    """Return an ISO-8601 UTC timestamp string ending in ``Z``."""
    dt = (
        datetime.now(timezone.utc)
        if ts is None
        else datetime.fromtimestamp(ts, tz=timezone.utc)
    )
    return dt.isoformat().replace("+00:00", "Z")


def run_doctrine_capture_tick(
    repo_root: Path | str,
    config: Mapping[str, Any] | None = None,
    *,
    dry_run: bool | None = None,
) -> dict[str, Any]:
    """Execute one incremental doctrine capture autopilot tick."""
    repo_path = Path(repo_root)
    if dry_run is not None:
        effective_dry_run = bool(dry_run)
    elif isinstance(config, Mapping):
        effective_dry_run = bool(config.get("dry_run", False))
    else:
        effective_dry_run = False

    sources = (
        str(config.get("sources") or "auto")
        if isinstance(config, Mapping)
        else "auto"
    )

    try:
        from fractalpus.doctrine.capture import run_doctrine_capture

        result = run_doctrine_capture(
            repo_path,
            sources=sources,
            dry_run=effective_dry_run,
        )
        if isinstance(result, Mapping):
            receipt = dict(result)
        else:
            to_dict = getattr(result, "to_dict", None)
            if callable(to_dict):
                converted = to_dict()
                receipt = dict(converted) if isinstance(converted, Mapping) else {"result": converted}
            else:
                receipt = {"status": "ok", "result": str(result)}
        receipt.setdefault("timestamp_utc", _utc_iso())
        receipt.setdefault("dry_run", effective_dry_run)
        return receipt
    except Exception as exc:
        return {
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
            "subsystem": SUBSYSTEM_NAME,
            "timestamp_utc": _utc_iso(),
            "dry_run": effective_dry_run,
        }


SUBSYSTEM_SPEC: dict[str, Any] = {
    "name": SUBSYSTEM_NAME,
    "cadence_sec": DEFAULT_CADENCE_SEC,
    "timeout_sec": DEFAULT_TIMEOUT_SEC,
    "run": run_doctrine_capture_tick,
}

__all__ = [
    "DEFAULT_CADENCE_SEC",
    "DEFAULT_TIMEOUT_SEC",
    "SUBSYSTEM_NAME",
    "SUBSYSTEM_SPEC",
    "run_doctrine_capture_tick",
]
