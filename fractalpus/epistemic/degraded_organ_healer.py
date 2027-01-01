"""Self-healing reconciler for persisted degraded organ entries.

Probes recorded degraded organ modules via ``importlib.import_module``,
clears stale entries that now import cleanly, refreshes diagnostics on
entries that still fail, and persists updates atomically.
"""

from __future__ import annotations

import importlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from fractalpus.fs_atomic import atomic_write_json

__all__ = [
    "DegradedOrganReconcileReport",
    "OrganHealProbeResult",
    "reconcile_degraded_organs",
]

ProbeStatus = Literal["healed", "still_degraded"]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class OrganHealProbeResult:
    """Outcome of probing a single degraded organ entry."""

    organ_id: str
    module_path: str
    status: ProbeStatus
    cleared: bool
    checked_utc: str
    exception_type: str | None = None
    exception_message: str | None = None
    previous_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize probe result to a JSON-compatible dictionary."""
        return {
            "organ_id": self.organ_id,
            "module_path": self.module_path,
            "status": self.status,
            "cleared": self.cleared,
            "checked_utc": self.checked_utc,
            "exception_type": self.exception_type,
            "exception_message": self.exception_message,
            "previous_error": self.previous_error,
        }


@dataclass(frozen=True)
class DegradedOrganReconcileReport:
    """Aggregate report returned by ``reconcile_degraded_organs``."""

    state_path: str
    checked_utc: str
    total_checked: int
    healed_count: int
    still_degraded_count: int
    results: tuple[OrganHealProbeResult, ...]
    persisted: bool

    def to_dict(self) -> dict[str, Any]:
        """Serialize reconcile report to a JSON-compatible dictionary."""
        return {
            "state_path": self.state_path,
            "checked_utc": self.checked_utc,
            "total_checked": self.total_checked,
            "healed_count": self.healed_count,
            "still_degraded_count": self.still_degraded_count,
            "results": [item.to_dict() for item in self.results],
            "persisted": self.persisted,
        }


def _extract_previous_error(entry: Any) -> str | None:
    if not isinstance(entry, dict):
        return None
    for key in ("exception_message", "error", "reason", "last_error"):
        val = entry.get(key)
        if isinstance(val, str) and val:
            return val
    return None


def _resolve_module_path(organ_id: str, entry: Any) -> str:
    if isinstance(entry, dict):
        for key in ("module_path", "module", "import_path"):
            val = entry.get(key)
            if isinstance(val, str) and val:
                return val
    elif isinstance(entry, str) and entry:
        return entry
    return organ_id


def _probe_organ(
    organ_id: str,
    module_path: str,
    previous_error: str | None,
    checked_utc: str,
) -> OrganHealProbeResult:
    try:
        importlib.import_module(module_path)
    except Exception as exc:  # noqa: BLE001
        return OrganHealProbeResult(
            organ_id=organ_id,
            module_path=module_path,
            status="still_degraded",
            cleared=False,
            checked_utc=checked_utc,
            exception_type=type(exc).__name__,
            exception_message=str(exc),
            previous_error=previous_error,
        )
    return OrganHealProbeResult(
        organ_id=organ_id,
        module_path=module_path,
        status="healed",
        cleared=True,
        checked_utc=checked_utc,
        previous_error=previous_error,
    )


def _updated_entry(
    entry: Any,
    organ_id: str,
    module_path: str,
    result: OrganHealProbeResult,
) -> dict[str, Any]:
    updated = dict(entry) if isinstance(entry, dict) else {"organ_id": organ_id, "module_path": module_path}
    updated["exception_type"] = result.exception_type
    updated["exception_message"] = result.exception_message
    updated["last_probed_utc"] = result.checked_utc
    return updated


def reconcile_degraded_organs(
    state_path: Path | str,
    *,
    entries_key: str = "degraded_organs",
    dry_run: bool = False,
) -> DegradedOrganReconcileReport:
    """Probe persisted degraded organ entries and reconcile state on disk.

    Args:
        state_path: Path to the JSON state file containing degraded organs.
        entries_key: Top-level JSON key holding degraded organ entries as
            either a ``dict[str, Any]`` or a ``list[Any]`` of dicts/strings.
        dry_run: When True, probe all entries without writing back to disk.

    Returns:
        A ``DegradedOrganReconcileReport`` summarizing probe outcomes.
    """
    path = Path(state_path)
    checked_utc = _utc_now_iso()
    if not path.exists():
        return DegradedOrganReconcileReport(
            state_path=str(path),
            checked_utc=checked_utc,
            total_checked=0,
            healed_count=0,
            still_degraded_count=0,
            results=(),
            persisted=False,
        )

    state = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(state, dict):
        return DegradedOrganReconcileReport(
            state_path=str(path),
            checked_utc=checked_utc,
            total_checked=0,
            healed_count=0,
            still_degraded_count=0,
            results=(),
            persisted=False,
        )

    raw_entries = state.get(entries_key)
    results: list[OrganHealProbeResult] = []
    healed_count = 0
    still_degraded_count = 0

    if isinstance(raw_entries, dict):
        remaining_dict: dict[str, Any] = {}
        for organ_id, entry in raw_entries.items():
            key = str(organ_id)
            module_path = _resolve_module_path(key, entry)
            previous_error = _extract_previous_error(entry)
            result = _probe_organ(key, module_path, previous_error, checked_utc)
            results.append(result)
            if result.cleared:
                healed_count += 1
            else:
                still_degraded_count += 1
                remaining_dict[key] = _updated_entry(entry, key, module_path, result)
        state[entries_key] = remaining_dict
    elif isinstance(raw_entries, list):
        remaining_list: list[Any] = []
        for entry in raw_entries:
            if isinstance(entry, dict):
                organ_id = str(
                    entry.get("organ_id")
                    or entry.get("module_path")
                    or entry.get("module")
                    or ""
                )
            elif isinstance(entry, str):
                organ_id = entry
            else:
                remaining_list.append(entry)
                continue
            module_path = _resolve_module_path(organ_id, entry)
            previous_error = _extract_previous_error(entry)
            result = _probe_organ(organ_id, module_path, previous_error, checked_utc)
            results.append(result)
            if result.cleared:
                healed_count += 1
            else:
                still_degraded_count += 1
                remaining_list.append(_updated_entry(entry, organ_id, module_path, result))
        state[entries_key] = remaining_list
    else:
        return DegradedOrganReconcileReport(
            state_path=str(path),
            checked_utc=checked_utc,
            total_checked=0,
            healed_count=0,
            still_degraded_count=0,
            results=(),
            persisted=False,
        )

    persisted = False
    if not dry_run:
        atomic_write_json(path, state)
        persisted = True

    return DegradedOrganReconcileReport(
        state_path=str(path),
        checked_utc=checked_utc,
        total_checked=len(results),
        healed_count=healed_count,
        still_degraded_count=still_degraded_count,
        results=tuple(results),
        persisted=persisted,
    )
