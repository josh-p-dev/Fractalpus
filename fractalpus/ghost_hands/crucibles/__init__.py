"""Ghost Hands live crucible missions and verification harnesses."""

from __future__ import annotations

from fractalpus.ghost_hands.crucibles.productivity_mission import (
    CaptureResult,
    ProductivityMissionConfig,
    ProductivityMissionReceipt,
    capture_hwnd_resilient,
    compute_interior_pixel_diff,
    probe_warm_daemon_rtt,
    run_productivity_mission,
    verify_with_jev_vision,
)

__all__ = [
    "CaptureResult",
    "ProductivityMissionConfig",
    "ProductivityMissionReceipt",
    "capture_hwnd_resilient",
    "compute_interior_pixel_diff",
    "probe_warm_daemon_rtt",
    "run_productivity_mission",
    "verify_with_jev_vision",
]
