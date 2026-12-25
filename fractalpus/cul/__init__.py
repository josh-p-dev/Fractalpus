"""Computer Use Layer (CUL) package public exports.

Includes full-computer actuation and safety primitives (:class:`GhostHands`
with ``computer_do`` / ``desktop_do`` / ``browse_swarm`` / ``act_universal``
and fail-closed :class:`TierPolicy`).
"""

from __future__ import annotations

from fractalpus.cul.choreographer import (
    ChoreographyLaneSpec,
    ChoreographyPlan,
    ChoreographyPlanReport,
    GhostTraceStep,
    GhostTraceV2,
    HUMAN_HANDOFF_REQUIRED,
    LaneExecutionResult,
    MultiAppChoreographer,
    PROVENANCE_LIVE,
    PROVENANCE_SYNTHETIC,
    compute_dynamic_concurrency,
    validate_capture_spec,
    validate_native_executable_path,
)
from fractalpus.cul.element_store import (
    ElementRecord,
    ElementSearchHit,
    ElementStore,
)
from fractalpus.cul.ghost_hands import (
    GhostHands,
    GhostHandsConfig,
)
from fractalpus.cul.tier_policy import (
    ActionTier,
    PolicyDecision,
    TierPolicy,
    fence_untrusted_web_content,
    is_fenced_web_content,
)
from fractalpus.cul.errors import (
    AuthGateError,
    BlockedOriginError,
    BridgeBackpressureError,
    BridgeError,
    BridgeFrameSizeError,
    BudgetExhaustedError,
    CulError,
    KillSwitchError,
    PermissionDeniedError,
    RetryableUIError,
    StaleLocatorError,
    TerminalUIError,
    TransientUIError,
    is_budget_error,
    is_retryable_error,
    is_terminal_error,
)
from fractalpus.cul.jev_vision_pyramid import (
    JevVisualPyramid,
    VisionSearchBudget,
    VisualMatch,
    VisualPyramidResult,
    make_jev_vision_handler,
)
from fractalpus.cul.modality_router import (
    CulModalityRouter,
    CulRouteResult,
    CulRouteStats,
    CulTier,
    make_modality_router_adapters,
)
from fractalpus.cul.native_bridge import (
    DEFAULT_MAX_PENDING,
    FRAME_HEADER_STRUCT,
    MAX_MSG_BYTES,
    NativeBridge,
    decode_frame,
    encode_frame,
    normalize_origin,
)
from fractalpus.cul.pool_scheduler import PoolScheduler, TierLease

__all__ = [
    # errors
    "CulError",
    "RetryableUIError",
    "StaleLocatorError",
    "TransientUIError",
    "TerminalUIError",
    "AuthGateError",
    "BlockedOriginError",
    "PermissionDeniedError",
    "KillSwitchError",
    "BudgetExhaustedError",
    "BridgeError",
    "BridgeFrameSizeError",
    "BridgeBackpressureError",
    "is_terminal_error",
    "is_retryable_error",
    "is_budget_error",
    # element_store
    "ElementRecord",
    "ElementSearchHit",
    "ElementStore",
    # native_bridge
    "MAX_MSG_BYTES",
    "DEFAULT_MAX_PENDING",
    "FRAME_HEADER_STRUCT",
    "normalize_origin",
    "encode_frame",
    "decode_frame",
    "NativeBridge",
    # pool_scheduler
    "TierLease",
    "PoolScheduler",
    # jev_vision_pyramid
    "JevVisualPyramid",
    "VisionSearchBudget",
    "VisualMatch",
    "VisualPyramidResult",
    "make_jev_vision_handler",
    # modality_router
    "CulTier",
    "CulRouteStats",
    "CulRouteResult",
    "CulModalityRouter",
    "make_modality_router_adapters",
    # tier_policy
    "ActionTier",
    "PolicyDecision",
    "TierPolicy",
    "fence_untrusted_web_content",
    "is_fenced_web_content",
    # ghost_hands
    "GhostHandsConfig",
    "GhostHands",
    # choreographer
    "HUMAN_HANDOFF_REQUIRED",
    "PROVENANCE_LIVE",
    "PROVENANCE_SYNTHETIC",
    "compute_dynamic_concurrency",
    "validate_native_executable_path",
    "validate_capture_spec",
    "ChoreographyLaneSpec",
    "ChoreographyPlan",
    "LaneExecutionResult",
    "GhostTraceStep",
    "GhostTraceV2",
    "ChoreographyPlanReport",
    "MultiAppChoreographer",
]
