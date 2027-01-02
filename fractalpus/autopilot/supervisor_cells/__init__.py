"""Cohesive cellular decomposition of ``fractalpus.autopilot.daemon_supervisor``.

SING-37A (#9931, Epic #9928) strangler-fig cells.

Invariants:
- Zero circular imports at module load time: cells resolve patchable collaborators
  dynamically through the ``fractalpus.autopilot.daemon_supervisor`` facade at call
  time (preserving full monkeypatch parity for tests).
- Python 3.10+ stdlib only (no third-party hard dependencies).
- Zero invented concurrency caps (governed strictly by RAM/CPU/429 backpressure).
"""

from __future__ import annotations

import sys
from typing import Any


def get_facade() -> Any:
    """Return the live ``fractalpus.autopilot.daemon_supervisor`` facade module.

    Resolved dynamically from ``sys.modules`` on each call so ``monkeypatch.setattr``
    on ``daemon_supervisor`` takes effect inside every extracted cell.
    """
    mod = sys.modules.get("fractalpus.autopilot.daemon_supervisor")
    if mod is None:
        from fractalpus.autopilot import daemon_supervisor as mod
    return mod


__all__ = ["get_facade"]
