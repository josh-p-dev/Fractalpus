# cli-only-intentional: reason=Migrated during W1-2 Ghost Hands package consolidation; unified in Wave 2 expiry=2027-06-30
"""Compatibility shim delegating to canonical ``fractalpus.ghost_hands.visual_engine``."""

from __future__ import annotations

from fractalpus.ghost_hands.visual_engine import (
    ABDiffReceipt,
    SCHEMA_VERSION,
    TabSnapshot,
    ab_diff_main as main,
    compare_tab_snapshots,
    load_blind_assertions,
    load_journey,
    run_ab_diff,
)

__all__ = [
    "SCHEMA_VERSION",
    "TabSnapshot",
    "ABDiffReceipt",
    "load_blind_assertions",
    "load_journey",
    "compare_tab_snapshots",
    "run_ab_diff",
    "main",
]

if __name__ == "__main__":
    raise SystemExit(main())
