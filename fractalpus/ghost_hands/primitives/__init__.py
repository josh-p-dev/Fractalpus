"""OS-Agnostic Semantic GUI Primitive Library for Ghost Hands."""

from __future__ import annotations

from fractalpus.ghost_hands.primitives.adapters import (
    FrameDelta,
    GhostHandsPrimitiveAdapter,
    PrimitiveBackendAdapter,
    compute_frame_delta,
)
from fractalpus.ghost_hands.primitives.hotkeys import (
    SEMANTIC_ACCELERATORS,
    normalize_hotkey,
    normalize_os_name,
    parse_hotkey_tokens,
    resolve_accelerator,
)
from fractalpus.ghost_hands.primitives.library import (
    PrimitiveSession,
    SemanticPrimitiveLibrary,
)
from fractalpus.ghost_hands.primitives.receipts import (
    PrimitivePipelineResult,
    PrimitiveReceipt,
)
from fractalpus.ghost_hands.primitives.tier_guard import (
    PrimitiveTierGuard,
    TierGuardDecision,
)
from fractalpus.ghost_hands.primitives.verbs import (
    drag_between_windows,
    edit_cell,
    invoke_menu_command,
    open_app,
    submit_form_field,
    switch_tab,
    wait_visual_stable,
)

__all__ = [
    "SEMANTIC_ACCELERATORS",
    "FrameDelta",
    "GhostHandsPrimitiveAdapter",
    "PrimitiveBackendAdapter",
    "PrimitivePipelineResult",
    "PrimitiveReceipt",
    "PrimitiveSession",
    "PrimitiveTierGuard",
    "SemanticPrimitiveLibrary",
    "TierGuardDecision",
    "compute_frame_delta",
    "drag_between_windows",
    "edit_cell",
    "invoke_menu_command",
    "normalize_hotkey",
    "normalize_os_name",
    "open_app",
    "parse_hotkey_tokens",
    "resolve_accelerator",
    "submit_form_field",
    "switch_tab",
    "wait_visual_stable",
]
