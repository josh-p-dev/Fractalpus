"""Default Fleet Starter Pack seeder for Fractalpus SmartScripts.

Pure Python 3.10+ stdlib, zero external dependencies. Materializes all
universal Fleet SmartScripts and (optionally) detected stack SmartScript packs,
refreshes ``capability_index.json``, and emits idempotent ``available`` and
``enabled`` capability ledger lifecycle events.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fractalpus.smartscripts import real_computer_pack_library, stack_packs
from fractalpus.smartscripts.compiler import refresh_capability_index
from fractalpus.smartscripts.fleet_ops import materialize_fleet_scripts
from fractalpus.smartscripts.ledger_bridge import record_seed_lifecycle_events

__all__ = ["seed_default_smartscripts"]


def _dedupe_preserve_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        sid = str(item).strip()
        if not sid or sid in seen:
            continue
        seen.add(sid)
        result.append(sid)
    return result


def seed_default_smartscripts(
    repo_root: Path | str,
    *,
    store_dir: Path | str | None = None,
    overwrite: bool = False,
    include_stack_packs: bool = True,
    include_real_computer_packs: bool = True,
    record_ledger: bool = True,
) -> dict[str, Any]:
    """Seed universal Fleet SmartScripts and detected stack packs into *store_dir*."""
    root = Path(repo_root).expanduser().resolve()
    resolved_store = (
        Path(store_dir).expanduser().resolve()
        if store_dir is not None
        else (root / ".ops" / "smartscripts")
    )

    fleet_summary = materialize_fleet_scripts(
        resolved_store, overwrite=overwrite, refresh_if_stale=True
    )
    universal_seeded = [
        sid for sid, result in fleet_summary.items() if result["changed"] and result["enabled"]
    ]

    detected_stacks: list[str] = []
    stack_seeded: list[str] = []
    if include_stack_packs:
        pack_summary = stack_packs.materialize_stack_packs(
            root,
            store_dir=resolved_store,
            overwrite=overwrite,
        )
        if isinstance(pack_summary, dict):
            detected_stacks = [str(s) for s in (pack_summary.get("detected_stacks") or ())]
            combined: list[str] = []
            for key in ("materialized", "refreshed"):
                values = pack_summary.get(key) or ()
                combined.extend(str(v) for v in values)
            stack_seeded = _dedupe_preserve_order(combined)

    real_computer_seeded: list[str] = []
    if include_real_computer_packs:
        rc_summary = real_computer_pack_library.materialize_real_computer_packs(
            resolved_store,
            overwrite=overwrite,
        )
        if isinstance(rc_summary, dict):
            rc_combined: list[str] = []
            for key in ("materialized", "refreshed"):
                values = rc_summary.get(key) or ()
                rc_combined.extend(str(v) for v in values)
            real_computer_seeded = _dedupe_preserve_order(rc_combined)

    from fractalpus.smartscripts.living_issue_pack_seeder import (
        materialize_living_issue_packs,
    )

    living_issue_summary = materialize_living_issue_packs(resolved_store)
    living_issue_seeded = [str(s) for s in (living_issue_summary.get("seeded") or ())]

    all_seeded = _dedupe_preserve_order(
        [*universal_seeded, *stack_seeded, *real_computer_seeded, *living_issue_seeded]
    )

    index_path = refresh_capability_index(resolved_store)

    ledger_events_emitted = 0
    if record_ledger and all_seeded:
        lifecycle = record_seed_lifecycle_events(
            root,
            all_seeded,
            store_dir=resolved_store,
            ledger_path=resolved_store.parent / "capability_ledger.jsonl",
        )
        ledger_events_emitted = lifecycle["emitted"]

    return {
        "ok": True,
        "store_dir": str(resolved_store),
        "universal_seeded": universal_seeded,
        "detected_stacks": detected_stacks,
        "stack_seeded": stack_seeded,
        "real_computer_seeded": real_computer_seeded,
        "all_seeded": all_seeded,
        "total_seeded": len(all_seeded),
        "capability_index_path": str(index_path),
        "ledger_events_emitted": ledger_events_emitted,
    }
