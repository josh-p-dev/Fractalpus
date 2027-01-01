"""Strangler-fig cellular helper subpackage for extracted pure utilities.

Contains cohesive, zero-circular-import helper cells extracted from large
monoliths (such as ``fractalpus.local_self_upgrade`` and
``fractalpus.capability_discovery``) while preserving 100% backward-compatible
delegation in the original modules.
"""

from __future__ import annotations

from fractalpus.strangler_cells import upgrade_and_capability_helpers

__all__ = ["upgrade_and_capability_helpers"]
