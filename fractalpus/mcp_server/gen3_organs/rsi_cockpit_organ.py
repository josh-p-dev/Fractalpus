"""Gen-3 organ cell: ``rsi_cockpit`` — RSI cockpit metrics and live proof observer."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fractalpus.rsi_cockpit.live_proof_observer import observe_live_rsi_proof

ORGAN_META: dict[str, Any] = {
    "name": "rsi_cockpit",
    "description": "RSI cockpit status, live 60-min proof observer, and compounding snapshot.",
    "priority": 30,
    "tags": ("rsi", "cockpit", "metrics", "proof"),
}


def handle(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    """Observe ``.ops/rsi/`` proof receipts and return live RSI cockpit snapshot."""
    proof_dir_arg = args.get("proof_dir") if isinstance(args, dict) else None
    rsi_dir = Path(proof_dir_arg).resolve() if proof_dir_arg else (repo_root / ".ops" / "rsi")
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

    snapshot = observe_live_rsi_proof(repo_root, proof_dir=rsi_dir if proof_dir_arg else None)
    return {
        "ok": True,
        "organ": "rsi_cockpit",
        "available": True,
        "status": "ready",
        "module_loaded": True,
        "rsi_dir_present": rsi_dir.is_dir(),
        "rsi_files": rsi_files,
        "active_wave": mission_wave,
        "snapshot": snapshot,
        "plain_english_summary": snapshot["plain_english_summary"],
        "repo_root": str(repo_root),
    }
