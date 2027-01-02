"""Strangler-Fig cells for ``fractalpus.bridges.ssdepot_client``.

Cells MUST NOT import ``fractalpus.bridges.ssdepot_client`` at top level to
guarantee zero circular imports.
"""

from __future__ import annotations

from fractalpus.bridges.ssdepot_cells import dispatch_ops, envelope_ops

__all__ = [
    "dispatch_ops",
    "envelope_ops",
]
