"""Drop-in autopilot subsystem for autonomic constitutional evolution (6h cadence).

Discovered automatically via ``SUBSYSTEM_SPEC`` with zero edits to
``daemon_supervisor.py``. Uses ``smartscript_depot``'s S0 zero-delta
short-circuit (<50ms, 0 LLM calls) so autopilot ticks stay well under 2s.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SUBSYSTEM_NAME = "constitution_evolve"
DEFAULT_CADENCE_SEC = 21600.0  # 6 hours
DEFAULT_TIMEOUT_SEC = 30.0


def _utc_iso(ts: float | None = None) -> str:
    """Return an ISO-8601 UTC timestamp string ending in ``Z``."""
    dt = (
        datetime.now(timezone.utc)
        if ts is None
        else datetime.fromtimestamp(ts, tz=timezone.utc)
    )
    return dt.isoformat().replace("+00:00", "Z")


def run_constitution_evolve_tick(
    repo_root: Path | str,
    config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute one ``constitution-evolve`` autopilot tick (<50ms on zero-delta)."""
    repo_path = Path(repo_root)
    try:
        from fractalpus.smartscripts.constitution_kernel import run_constitution_evolve

        receipt = run_constitution_evolve(repo_path)
        receipt.setdefault("subsystem", SUBSYSTEM_NAME)
        receipt.setdefault("timestamp_utc", _utc_iso())
        return receipt
    except Exception as exc:
        return {
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
            "subsystem": SUBSYSTEM_NAME,
            "timestamp_utc": _utc_iso(),
        }


SUBSYSTEM_SPEC: dict[str, Any] = {
    "name": SUBSYSTEM_NAME,
    "cadence_sec": DEFAULT_CADENCE_SEC,
    "timeout_sec": DEFAULT_TIMEOUT_SEC,
    "run": run_constitution_evolve_tick,
}

__all__ = [
    "DEFAULT_CADENCE_SEC",
    "DEFAULT_TIMEOUT_SEC",
    "SUBSYSTEM_NAME",
    "SUBSYSTEM_SPEC",
    "run_constitution_evolve_tick",
]
