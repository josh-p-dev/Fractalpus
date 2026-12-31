"""Living MCP parity verifier for Wave-4C drop-in Gen-3 organs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.mcp_server.discovery import discover_gen3_organs
from fractalpus.recover_intent.session_trigger import score_intent_drift

REQUIRED_WAVE4_ORGANS: tuple[str, ...] = (
    "truth_check",
    "handoff_capsule",
)


def verify_wave4_mcp_parity(organs_dir: Path | None = None) -> dict[str, Any]:
    """Verify live dynamic discovery of Wave-4C Gen-3 MCP organs with zero errors."""
    errors: list[dict[str, str]] = []
    organs = discover_gen3_organs(organs_dir=organs_dir, record_errors=errors)
    discovered_names = [str(o["name"]) for o in organs]
    missing = [name for name in REQUIRED_WAVE4_ORGANS if name not in discovered_names]
    ok = len(missing) == 0 and len(errors) == 0
    return {
        "schema_version": "Wave4McpParityReceiptV1",
        "ok": ok,
        "required_organs": list(REQUIRED_WAVE4_ORGANS),
        "discovered_organs": discovered_names,
        "missing_organs": missing,
        "discovery_errors": errors,
        "total_organs_discovered": len(organs),
    }


def build_intent_drift_mcp_payload(
    repo_root: str | Path,
    *,
    intent_items: Sequence[Mapping[str, Any]] | None = None,
    code_paths: Sequence[str] | None = None,
    max_files: int = 200,
    max_bytes_per_file: int = 65536,
    stale_after_days: float = 30.0,
    now_epoch: float | None = None,
) -> dict[str, Any]:
    """Build a redacted MCP parity payload for intent-drift recovery."""
    report = score_intent_drift(
        repo_root,
        intent_items=intent_items,
        code_paths=code_paths,
        max_files=max_files,
        max_bytes_per_file=max_bytes_per_file,
        stale_after_days=stale_after_days,
        now_epoch=now_epoch,
    )
    data = report.to_dict()
    return {
        "schema_version": "IntentDriftMcpPayloadV1",
        "ok": data["ok"],
        "repo_root_label": data["repo_root_label"],
        "overall_drift_score": data["overall_drift_score"],
        "goals_evaluated": data["goals_evaluated"],
        "aligned_count": data["aligned_count"],
        "drifted_count": data["drifted_count"],
        "stale_goals": data["stale_goals"],
        "findings": data["findings"],
        "files_scanned": data["files_scanned"],
        "bytes_read": data["bytes_read"],
        "truncated_files": data["truncated_files"],
        "drift_report": data,
    }


def verify_intent_drift_mcp_parity(
    repo_root: str | Path,
    *,
    organs_dir: Path | None = None,
    intent_items: Sequence[Mapping[str, Any]] | None = None,
    code_paths: Sequence[str] | None = None,
    max_files: int = 200,
    max_bytes_per_file: int = 65536,
    stale_after_days: float = 30.0,
    now_epoch: float | None = None,
) -> dict[str, Any]:
    """Verify MCP organ discovery and intent-drift payload parity."""
    wave4 = verify_wave4_mcp_parity(organs_dir=organs_dir)
    direct = score_intent_drift(
        repo_root,
        intent_items=intent_items,
        code_paths=code_paths,
        max_files=max_files,
        max_bytes_per_file=max_bytes_per_file,
        stale_after_days=stale_after_days,
        now_epoch=now_epoch,
    ).to_dict()
    mcp_payload = build_intent_drift_mcp_payload(
        repo_root,
        intent_items=intent_items,
        code_paths=code_paths,
        max_files=max_files,
        max_bytes_per_file=max_bytes_per_file,
        stale_after_days=stale_after_days,
        now_epoch=now_epoch,
    )
    parity_ok = (
        mcp_payload["overall_drift_score"] == direct["overall_drift_score"]
        and mcp_payload["goals_evaluated"] == direct["goals_evaluated"]
        and len(mcp_payload["stale_goals"]) == len(direct["stale_goals"])
        and mcp_payload["aligned_count"] == direct["aligned_count"]
        and mcp_payload["drifted_count"] == direct["drifted_count"]
    )
    return {
        "schema_version": "IntentDriftMcpParityReceiptV1",
        "ok": bool(wave4["ok"] and parity_ok),
        "wave4_parity": wave4,
        "drift_parity_ok": parity_ok,
        "mcp_payload": mcp_payload,
    }


__all__ = [
    "REQUIRED_WAVE4_ORGANS",
    "build_intent_drift_mcp_payload",
    "verify_intent_drift_mcp_parity",
    "verify_wave4_mcp_parity",
]
