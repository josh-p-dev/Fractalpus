"""Fast read-only autopilot tick cell for ``fractalpus.cerebellum``.

Inspects ``.ops/cerebellum/evolution_ledger.jsonl`` safely without creating
``.ledger_key`` or mutating repository state.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from fractalpus.cerebellum import (
    CerebellumDistiller,
    EvolutionLedger,
    MotifMiner,
)

DEFAULT_LEDGER_RELPATH = Path(".ops") / "cerebellum" / "evolution_ledger.jsonl"
DEFAULT_KEY_RELPATH = Path(".ops") / "cerebellum" / ".ledger_key"


def run_cerebellum_tick(
    repo_dir: Path,
    context: Mapping[str, Any],
) -> dict[str, Any]:
    """Summarize cerebellum ledger status safely with zero writes."""
    root = Path(repo_dir).resolve()
    dry_run = bool(context.get("dry_run", False))
    ledger_path = root / DEFAULT_LEDGER_RELPATH
    key_path = root / DEFAULT_KEY_RELPATH
    key_exists = key_path.is_file()

    summary: dict[str, Any] = {
        "dry_run": dry_run,
        "ledger_path": str(ledger_path),
        "ledger_exists": ledger_path.is_file(),
        "hmac_key_present": key_exists,
        "entry_count": 0,
        "counts": {},
        "chain_verified": None,
        "apis_ready": all(
            obj is not None for obj in (EvolutionLedger, MotifMiner, CerebellumDistiller)
        ),
    }

    if not ledger_path.is_file():
        summary["status"] = "uninitialized"
        return summary

    # Never call EvolutionLedger without hmac_key when .ledger_key is absent,
    # otherwise __init__ would create .ledger_key on disk.
    hmac_key: bytes | None = None
    if key_exists:
        raw_key = key_path.read_text(encoding="utf-8").strip()
        if raw_key:
            hmac_key = raw_key.encode("utf-8")
        else:
            hmac_key = b""
    else:
        hmac_key = b""

    ledger = EvolutionLedger(ledger_path, hmac_key=hmac_key, key_path=key_path)
    try:
        agg = ledger.summary()
        summary["entry_count"] = int(agg.get("total_entries", 0))
        summary["counts"] = dict(agg.get("counts") or {})
        summary["total_roi_saved_ms"] = float(agg.get("total_roi_saved_ms", 0.0))
        summary["total_roi_runs"] = int(agg.get("total_roi_runs", 0))
        summary["status"] = "active"
    except Exception as exc:
        summary["status"] = "unreadable"
        summary["parse_error"] = f"{type(exc).__name__}: {exc}"
        return summary

    if key_exists and hmac_key:
        try:
            verified, errors = ledger.verify_chain()
            summary["chain_verified"] = bool(verified)
            if errors:
                summary["chain_errors_count"] = len(errors)
        except Exception as exc:
            summary["chain_verified"] = False
            summary["verify_error"] = f"{type(exc).__name__}: {exc}"

    return summary


TICK_SPEC: dict[str, Any] = {
    "name": "cerebellum",
    "cadence_sec": 120.0,
    "budget_sec": 1.5,
    "run": run_cerebellum_tick,
}

__all__ = ["TICK_SPEC", "run_cerebellum_tick"]
