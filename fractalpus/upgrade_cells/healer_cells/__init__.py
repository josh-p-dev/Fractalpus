"""Drop-in cells decomposed from ``fractalpus.upgrade_cells.dirty_install_healer`` (#9938).

Cells:
- ``drift_scanner_cell``: site-packages conflicts, pip debris, dirty-state, and stale MCP PID discovery.
- ``atomic_repair_cell``: atomic file writes, resilient deletion, PID recycling, lockfile & hooks repair,
  upgrade lock acquisition, and tilde temp sweeping.
- ``receipt_verify_cell``: ``heal_dirty_install`` orchestration, zero-touch convergence cycle,
  doctor verification, and post-heal parity receipt delegation.

All cells resolve patchable collaborators dynamically through the
``fractalpus.upgrade_cells.dirty_install_healer`` facade at call time so
``monkeypatch.setattr(dirty_install_healer, ...)`` keeps full parity without
introducing import-time circular dependencies.
"""

from __future__ import annotations

import importlib
import sys
from typing import Any

_FACADE_MODULE = "fractalpus.upgrade_cells.dirty_install_healer"


def get_facade() -> Any:
    """Return the ``dirty_install_healer`` facade module lazily at call time."""
    mod = sys.modules.get(_FACADE_MODULE)
    if mod is not None:
        return mod
    return importlib.import_module(_FACADE_MODULE)


__all__ = ["get_facade"]
