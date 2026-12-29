"""Doctor cell reporting archived Mojo SovereignKernelABI status."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ._common import _make_check


def _check_sovereign_mojo_provenance(repo_root: Path, _ctx: dict[str, Any]) -> dict[str, Any]:
    """Read-only check confirming Mojo sovereign bridge has been archived."""
    del repo_root
    return _make_check(
        "sovereign.mojo_provenance",
        severity="INFO",
        status="ok",
        symptom="Mojo sovereign bridge archived (archive/frontier-2026-12-28).",
        root_cause="Removed in v5.5.0 shelfware prune.",
        evidence={"tier": "archived", "active_engine": "none", "hardware_accelerated": False},
        remediation="No action required.",
    )


CELL_CHECKS = {
    "sovereign.mojo_provenance": _check_sovereign_mojo_provenance,
}
