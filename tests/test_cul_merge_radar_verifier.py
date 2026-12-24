"""Retirement test for scripts/cul_merge_radar_verifier.py under v3.0.0 purge."""

from __future__ import annotations

from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent


def test_cul_merge_radar_verifier_deleted_under_no_web_cockpit_purge() -> None:
    """Confirm scripts/cul_merge_radar_verifier.py was removed under v3.0.0 NO Web Cockpit UI purge."""
    assert not (_REPO_ROOT / "scripts" / "cul_merge_radar_verifier.py").exists()
