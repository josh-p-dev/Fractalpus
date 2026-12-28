"""Gen-3 organ cell: ``rsi_cockpit`` — RSI cockpit metrics and wave snapshot."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

ORGAN_META: dict[str, Any] = {
    "name": "rsi_cockpit",
    "description": "RSI cockpit status, wave metrics, and compounding snapshot.",
    "priority": 30,
    "tags": ("rsi", "cockpit", "metrics"),
}


def handle(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    """Lazily inspect ``fractalpus.rsi_cockpit`` or ``.ops/rsi/`` state."""
    cockpit_mod = None
    try:
        from fractalpus import rsi_cockpit as cockpit_mod  # type: ignore[assignment]
    except Exception:  # noqa: BLE001 - fail-open optional organ
        cockpit_mod = None

    rsi_dir = repo_root / ".ops" / "rsi"
    rsi_files: list[str] = []
    if rsi_dir.is_dir():
        try:
            rsi_files = sorted(p.name for p in rsi_dir.iterdir() if p.is_file())[:25]
        except OSError:
            rsi_files = []

    snapshot: dict[str, Any] | None = None
    if cockpit_mod is not None:
        for fn_name in ("build_snapshot", "get_snapshot", "read_snapshot", "snapshot"):
            fn = getattr(cockpit_mod, fn_name, None)
            if callable(fn):
                try:
                    raw = fn(repo_root)
                    if isinstance(raw, dict):
                        snapshot = raw
                        break
                except Exception:  # noqa: BLE001 - tolerate signature/runtime variance
                    continue

    # Fallback: read MISSION.json wave info if present
    mission_wave: Any = None
    mission_path = repo_root / ".ops" / "MISSION.json"
    if mission_path.is_file():
        try:
            mission_data = json.loads(mission_path.read_text(encoding="utf-8-sig"))
            if isinstance(mission_data, dict):
                mission_wave = mission_data.get("active_wave") or mission_data.get("wave_id")
        except Exception:  # noqa: BLE001
            mission_wave = None

    available = cockpit_mod is not None or rsi_dir.is_dir()
    return {
        "ok": True,
        "organ": "rsi_cockpit",
        "available": available,
        "status": "ready" if available else "unavailable",
        "module_loaded": cockpit_mod is not None,
        "rsi_dir_present": rsi_dir.is_dir(),
        "rsi_files": rsi_files,
        "active_wave": mission_wave,
        "snapshot": snapshot,
        "repo_root": str(repo_root),
    }
