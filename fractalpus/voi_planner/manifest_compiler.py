"""Compile VoI scout allocations into ``fractalpus bus launch --manifest`` payloads."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Sequence


def compile_voi_scout_manifest(
    repo_root: str | Path,
    *,
    paths: Sequence[str | Path] | None = None,
    parent_cid: str = "",
    epic_issue: int | None = None,
    ticket_issue: int | None = None,
    budget_tokens: int | None = None,
    use_jev: bool = False,
) -> dict[str, Any]:
    """Scan ``repo_root``, run VoI allocation, and emit a bus launch manifest dict.

    Emits ``"parallelism_mode": "unlimited"`` with zero invented slot caps: every
    positive-net-VoI target fitting the optional caller ``budget_tokens`` receives
    a read-only L3 researcher conversation entry ranked by VoI-per-cost.
    """
    from .allocator import VoIScoutAllocator, scan_repo_targets

    targets = scan_repo_targets(repo_root, paths=paths)
    allocator = VoIScoutAllocator(targets, use_jev=use_jev)
    decision = allocator.select_next_batch(budget_tokens=budget_tokens)

    conversations: list[dict[str, Any]] = []
    for idx, val in enumerate(decision.selected, start=1):
        entry: dict[str, Any] = {
            "slot": f"voi-scout-{idx}",
            "title": f"VoI Scout: {val.target_id}",
            "level": "L3",
            "role": "researcher",
            "read_only": True,
            "owned_globs": [val.target_id],
            "target_id": val.target_id,
            "voi_per_token": round(val.voi_per_token, 8),
            "net_voi": round(val.net_voi, 6),
            "estimated_tokens": val.estimated_tokens,
        }
        if parent_cid:
            entry["parent_conversation_id"] = parent_cid
        if epic_issue is not None:
            entry["epic_issue"] = epic_issue
        if ticket_issue is not None:
            entry["ticket_issue"] = ticket_issue
        conversations.append(entry)

    summary = decision.to_dict()
    summary["selected_count"] = len(decision.selected)
    summary["skipped_count"] = len(decision.skipped)

    return {
        "conversations": conversations,
        "allocator_summary": summary,
        "calibration_mode": decision.calibration_mode,
        "parallelism_mode": "unlimited",
    }


__all__ = ["compile_voi_scout_manifest"]
