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
    """Inspect ``.ops/rsi/`` state (``fractalpus.rsi_cockpit`` archived in v5.5.0)."""
    del args
    rsi_dir = repo_root / ".ops" / "rsi"
    rsi_files: list[str] = []
    if rsi_dir.is_dir():
        try:
            rsi_files = sorted(p.name for p in rsi_dir.iterdir() if p.is_file())[:25]
        except OSError:
            rsi_files = []

    mission_wave: Any = None
    mission_path = repo_root / ".ops" / "MISSION.json"
    if mission_path.is_file():
        try:
            mission_data = json.loads(mission_path.read_text(encoding="utf-8-sig"))
            if isinstance(mission_data, dict):
                mission_wave = mission_data.get("active_wave") or mission_data.get("wave_id")
        except Exception:  # noqa: BLE001
            mission_wave = None

    available = rsi_dir.is_dir()
    return {
        "ok": True,
        "organ": "rsi_cockpit",
        "available": available,
        "status": "ready" if available else "archived",
        "module_loaded": False,
        "rsi_dir_present": rsi_dir.is_dir(),
        "rsi_files": rsi_files,
        "active_wave": mission_wave,
        "snapshot": None,
        "repo_root": str(repo_root),
    }
