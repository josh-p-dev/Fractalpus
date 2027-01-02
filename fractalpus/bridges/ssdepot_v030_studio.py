"""Thin compatibility shim delegating to ``fractalpus.bridges.ssdepot_client``.

Dynamic, fail-open capability bridge for ``smartscript-depot`` Studio (v0.3.0+).
All live implementations now reside in :mod:`fractalpus.bridges.ssdepot_client`.
"""

from __future__ import annotations

from fractalpus.bridges.ssdepot_client import (
    EXPECTED_STUDIO_SYMBOLS,
    MISSING_STUDIO_HINT,
    STUDIO_MODULE_NAME,
    discover_fractalpus_studio_state,
    export_studio_html,
    inspect_studio,
    launch_studio_server,
    probe_studio_capability,
)

__all__ = [
    "EXPECTED_STUDIO_SYMBOLS",
    "MISSING_STUDIO_HINT",
    "STUDIO_MODULE_NAME",
    "discover_fractalpus_studio_state",
    "export_studio_html",
    "inspect_studio",
    "launch_studio_server",
    "probe_studio_capability",
]
