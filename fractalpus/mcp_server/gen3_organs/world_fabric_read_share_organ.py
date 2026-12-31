"""Gen-3 organ cell: ``world_fabric_read_share`` — read-share telemetry & coherency witness."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from fractalpus.world_fabric.read_share_metrics import (
    ReadShareLedger,
    verify_witness_receipt,
)

ORGAN_META: dict[str, Any] = {
    "name": "world_fabric_read_share",
    "description": "Multi-agent World-Fabric read-share telemetry ledger and coherency witness organ",
    "priority": 56,
    "tags": ("world_fabric", "read_share", "coherency_witness"),
}

_REGISTRY_LOCK = threading.RLock()
_LEDGERS: dict[tuple[str, str], ReadShareLedger] = {}


def _get_ledger(repo_root: Path, session_id: str, *, reset: bool = False) -> ReadShareLedger:
    key = (str(repo_root), session_id)
    with _REGISTRY_LOCK:
        if reset or key not in _LEDGERS:
            _LEDGERS[key] = ReadShareLedger()
        return _LEDGERS[key]


def handle(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    """Dispatch World-Fabric read-share telemetry and coherency witness actions."""
    action = str(args.get("action", "status") or "status").strip().lower()
    session_id = str(args.get("session_id", "default") or "default")
    reset = bool(args.get("reset", False))
    ledger = _get_ledger(repo_root, session_id, reset=reset)

    if action == "status":
        summary = ledger.summarize_scaling()
        return {
            "ok": True,
            "organ": ORGAN_META["name"],
            "action": "status",
            "active_agents": summary.active_agents,
            "total_lookups": summary.total_lookups,
            "coherency_verified": summary.coherency_verified,
            "repo_root": str(repo_root),
        }

    if action == "record_lookup":
        agent_id = args.get("agent_id")
        cache_key = args.get("cache_key")
        hit = args.get("hit")
        latency_ms = args.get("latency_ms")
        if not isinstance(agent_id, str) or not agent_id.strip():
            return {
                "ok": False,
                "organ": ORGAN_META["name"],
                "error": "agent_id must be a non-empty string",
                "repo_root": str(repo_root),
            }
        if not isinstance(cache_key, str) or not cache_key.strip():
            return {
                "ok": False,
                "organ": ORGAN_META["name"],
                "error": "cache_key must be a non-empty string",
                "repo_root": str(repo_root),
            }
        if not isinstance(hit, bool):
            return {
                "ok": False,
                "organ": ORGAN_META["name"],
                "error": "hit must be a bool",
                "repo_root": str(repo_root),
            }
        if not isinstance(latency_ms, (int, float)) or isinstance(latency_ms, bool):
            return {
                "ok": False,
                "organ": ORGAN_META["name"],
                "error": "latency_ms must be a number",
                "repo_root": str(repo_root),
            }

        receipt = ledger.record_lookup(
            agent_id,
            cache_key,
            hit=hit,
            latency_ms=float(latency_ms),
            cost_usd=float(args.get("cost_usd", 0.0)),
            cold_baseline_latency_ms=float(args.get("cold_baseline_latency_ms", 0.0)),
            cold_baseline_cost_usd=float(args.get("cold_baseline_cost_usd", 0.0)),
            entry_version=args.get("entry_version"),
            current_version=args.get("current_version"),
            write_back=bool(args.get("write_back", False)),
        )
        return {
            "ok": True,
            "organ": ORGAN_META["name"],
            "action": "record_lookup",
            "receipt": receipt.to_dict(),
            "repo_root": str(repo_root),
        }

    if action == "summarize_scaling":
        verification_level = str(args.get("verification_level", "unit_verified") or "unit_verified")
        summary = ledger.summarize_scaling(verification_level=verification_level)
        witness_receipt = summary.to_witness_receipt()
        return {
            "ok": True,
            "organ": ORGAN_META["name"],
            "action": "summarize_scaling",
            "summary": summary.to_dict(),
            "witness_receipt": witness_receipt,
            "plain_english_summary": summary.plain_english_summary,
            "witness_valid": verify_witness_receipt(witness_receipt),
            "repo_root": str(repo_root),
        }

    return {
        "ok": False,
        "organ": ORGAN_META["name"],
        "error": f"Unknown world_fabric_read_share action: {action!r}",
        "repo_root": str(repo_root),
    }
