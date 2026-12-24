"""Retirement test for scripts/cul_live_ui_bug_hunter.py under v3.0.0 Borax purge."""

from __future__ import annotations

from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent


def test_cul_live_ui_bug_hunter_deleted_under_borax_purge() -> None:
    """Confirm scripts/cul_live_ui_bug_hunter.py was removed under v3.0.0 Borax purge."""
    assert not (_REPO_ROOT / "scripts" / "cul_live_ui_bug_hunter.py").exists()
