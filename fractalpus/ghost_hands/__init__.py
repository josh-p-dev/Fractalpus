"""Computer Use Layer (Ghost Hands) package public exports.

Includes full-computer actuation and safety primitives (:class:`GhostHands`
with ``computer_do`` / ``desktop_do`` / ``browse_swarm`` / ``act_universal``
and fail-closed :class:`TierPolicy`).
"""

from __future__ import annotations

from fractalpus.ghost_hands.bloodshot_ux_crucible import (
    ActionGatewayAdapter,
    CrucibleReport,
    FIVE_REQUIRED_HARD_WALLS,
    InvariantCheckResult,
    SpatialMemoryAdapter,
    SyntheticUIScene,
    SyntheticVideoSequence,
    SyntheticWidget,
    UXJudgeAdapter,
    VALID_PERTURBATIONS,
    VALID_SUITES,
    VALID_TEMPORAL_MODES,
    apply_adversarial_perturbation,
    compute_ece,
    compute_iou_milli,
    encode_png_rgb,
    generate_synthetic_scene,
    generate_temporal_sequence,
    perturb_future_frames_with_noise,
    run_crucible_suite,
    run_falsification_gate,
)
from fractalpus.ghost_hands.choreographer import (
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
from fractalpus.ghost_hands.element_store import (
    ElementRecord,
    ElementSearchHit,
    ElementStore,
)
from fractalpus.ghost_hands.gta1_grounding_judge import (
    Gta1Candidate,
    Gta1GroundingJudge,
    Gta1JudgeConfig,
    Gta1JudgeResult,
    MonitorDpiGeometry,
    RoiNormMilli,
    ScreenSeekerZoomPlan,
    build_screenseeker_zoom_plan,
    judge_candidates_gta1,
    px_box_to_roi_norm_milli,
    roi_norm_milli_to_px_box,
    verify_redacted_regions_black,
)
from fractalpus.ghost_hands.a11y_cells import (
    A11yExtractorCell,
    A11yNode,
    A11yTreeSnapshot,
    discover_a11y_cells,
    get_active_a11y_cell,
    register_a11y_cell,
)
from fractalpus.ghost_hands.grounding_fusion import (
    GROUNDING_SOURCE_A11Y,
    GROUNDING_SOURCE_JEV_FUSION,
    GroundingFusionConfig,
    GroundingFusionEngine,
    HybridGroundingReceipt,
    ground_target_hybrid,
)
from fractalpus.ghost_hands.ghost_hands import (
    GhostHands,
    GhostHandsConfig,
)
from fractalpus.ghost_hands.primitives import (
    FrameDelta,
    GhostHandsPrimitiveAdapter,
    PrimitiveBackendAdapter,
    PrimitivePipelineResult,
    PrimitiveReceipt,
    PrimitiveSession,
    PrimitiveTierGuard,
    SEMANTIC_ACCELERATORS,
    SemanticPrimitiveLibrary,
    TierGuardDecision,
    compute_frame_delta,
    drag_between_windows,
    edit_cell,
    invoke_menu_command,
    normalize_hotkey,
    normalize_os_name,
    open_app,
    parse_hotkey_tokens,
    resolve_accelerator,
    submit_form_field,
    switch_tab,
    wait_visual_stable,
)
from fractalpus.ghost_hands.tier_policy import (
    ActionTier,
    PolicyDecision,
    TierPolicy,
    fence_untrusted_web_content,
    is_fenced_web_content,
)
from fractalpus.ghost_hands.errors import (
    AuthGateError,
    BlockedOriginError,
    BridgeBackpressureError,
    BridgeError,
    BridgeFrameSizeError,
    BudgetExhaustedError,
    GhostHandsError,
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
from fractalpus.ghost_hands.jev_vision_pyramid import (
    JevVisualPyramid,
    VisionSearchBudget,
    VisualMatch,
    VisualPyramidResult,
    make_jev_vision_handler,
)
from fractalpus.ghost_hands.modality_router import (
    GhostHandsModalityRouter,
    CulRouteResult,
    GhostHandsRouteStats,
    GhostHandsTier,
    make_modality_router_adapters,
)
from fractalpus.ghost_hands.native_bridge import (
    DEFAULT_MAX_PENDING,
    FRAME_HEADER_STRUCT,
    MAX_MSG_BYTES,
    NativeBridge,
    decode_frame,
    encode_frame,
    normalize_origin,
)
from fractalpus.ghost_hands.pool_scheduler import PoolScheduler, TierLease
from fractalpus.ghost_hands.spatial_ui_memory import (
    ALLOWED_VISION_PROVENANCES,
    ActionAnchorBinding,
    ActionGateway,
    ActionGatewayDecision,
    AnchorQueryResult,
    FIVE_IMMUTABLE_HARD_WALLS,
    OcclusionLayer,
    SpatialElementAnchor,
    SpatialObservationEvent,
    SpatialUIMemoryGraph,
    VALID_MODALITIES,
)
from fractalpus.ghost_hands.defect_board_filer import (
    labels_for_severity,
    triage_and_file_defect,
)
from fractalpus.ghost_hands.defect_emitter import (
    append_defect_jsonl,
    build_dogfood_defect_record,
    deduplicate_defects,
    load_defects_jsonl,
)
from fractalpus.ghost_hands.dogfood_browser_swarm import (
    run_browser_dogfood_gauntlet,
    run_public_surface_audit,
)
from fractalpus.ghost_hands.dogfood_chaos_probes import (
    FocusClipboardMonitor,
    detect_opaque_black_frame,
    probe_copilot_preemption,
    probe_daemon_crash_recovery,
    probe_uia_timeout_and_fallback,
)
from fractalpus.ghost_hands.dogfood_fixtures import (
    FIXTURE_SPECS,
    assert_safe_non_msix,
    is_msix_or_reparse_stub,
    launch_fixture_command,
    resolve_fixture_contract,
)
from fractalpus.ghost_hands.dogfood_fixtures.tk_form_grid import run_form_grid
from fractalpus.ghost_hands.dogfood_fixtures.win32_modal_bleed import (
    build_modal_bleed_spec,
    run_modal_bleed,
)
from fractalpus.ghost_hands.dogfood_fixtures.zero_uia_canvas import hit_test_target
from fractalpus.ghost_hands.dogfood_loopback_server import DogfoodLoopbackServer
from fractalpus.ghost_hands.dogfood_native_gui import (
    BudgetLedger,
    PrivateArtifactRingBuffer,
    run_native_gui_gauntlet,
)
from fractalpus.ghost_hands.dogfood_rate_limiter import (
    DomainRateLimiter,
    DomainRateRule,
    extract_domain,
)
from fractalpus.ghost_hands.dogfood_redactor import (
    RedactionResult,
    compute_defect_fingerprint,
    run_public_hygiene_scan,
    sanitize_public_issue_payload,
    scan_for_leaks,
    scrub_text,
    strip_forbidden_keys,
)
from fractalpus.ghost_hands.privacy_rail import (
    PrivatePathViolationError,
    is_inside_git_repo_or_worktree,
    validate_private_capture_path,
    validate_private_output_dir,
)
from fractalpus.ghost_hands.dogfood_reporter import (
    render_public_issue_markdown,
    summarize_triage_queue,
    write_draft_or_blocked,
)
from fractalpus.ghost_hands.trajectory_compiler_v2 import (
    CompiledSmartScriptV2,
    ReplayParityReceipt,
    TrajectoryCompilerV2,
    compile_trajectory_v2,
    verify_trajectory_replay_v2,
)

__all__ = [
    # errors
    "GhostHandsError",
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
    # gta1_grounding_judge
    "RoiNormMilli",
    "MonitorDpiGeometry",
    "px_box_to_roi_norm_milli",
    "roi_norm_milli_to_px_box",
    "verify_redacted_regions_black",
    "Gta1Candidate",
    "Gta1JudgeConfig",
    "ScreenSeekerZoomPlan",
    "Gta1JudgeResult",
    "build_screenseeker_zoom_plan",
    "judge_candidates_gta1",
    "Gta1GroundingJudge",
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
    "GhostHandsTier",
    "GhostHandsRouteStats",
    "CulRouteResult",
    "GhostHandsModalityRouter",
    "make_modality_router_adapters",
    # tier_policy
    "ActionTier",
    "PolicyDecision",
    "TierPolicy",
    "fence_untrusted_web_content",
    "is_fenced_web_content",
    # a11y_cells & grounding_fusion
    "A11yNode",
    "A11yTreeSnapshot",
    "A11yExtractorCell",
    "discover_a11y_cells",
    "get_active_a11y_cell",
    "register_a11y_cell",
    "GROUNDING_SOURCE_A11Y",
    "GROUNDING_SOURCE_JEV_FUSION",
    "GroundingFusionConfig",
    "GroundingFusionEngine",
    "HybridGroundingReceipt",
    "ground_target_hybrid",
    # ghost_hands
    "GhostHandsConfig",
    "GhostHands",
    # semantic GUI primitives
    "FrameDelta",
    "GhostHandsPrimitiveAdapter",
    "PrimitiveBackendAdapter",
    "PrimitivePipelineResult",
    "PrimitiveReceipt",
    "PrimitiveSession",
    "PrimitiveTierGuard",
    "SEMANTIC_ACCELERATORS",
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
    # dogfood & defect triage
    "labels_for_severity",
    "triage_and_file_defect",
    "append_defect_jsonl",
    "build_dogfood_defect_record",
    "deduplicate_defects",
    "load_defects_jsonl",
    "run_browser_dogfood_gauntlet",
    "run_public_surface_audit",
    "FocusClipboardMonitor",
    "detect_opaque_black_frame",
    "probe_copilot_preemption",
    "probe_daemon_crash_recovery",
    "probe_uia_timeout_and_fallback",
    "FIXTURE_SPECS",
    "assert_safe_non_msix",
    "build_modal_bleed_spec",
    "is_msix_or_reparse_stub",
    "launch_fixture_command",
    "resolve_fixture_contract",
    "run_form_grid",
    "run_modal_bleed",
    "hit_test_target",
    "DogfoodLoopbackServer",
    "BudgetLedger",
    "PrivateArtifactRingBuffer",
    "run_native_gui_gauntlet",
    "DomainRateLimiter",
    "DomainRateRule",
    "extract_domain",
    "RedactionResult",
    "compute_defect_fingerprint",
    "run_public_hygiene_scan",
    "sanitize_public_issue_payload",
    "scan_for_leaks",
    "scrub_text",
    "strip_forbidden_keys",
    "render_public_issue_markdown",
    "summarize_triage_queue",
    "write_draft_or_blocked",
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
    # privacy_rail & axis_b_gauntlet
    "PrivatePathViolationError",
    "is_inside_git_repo_or_worktree",
    "validate_private_output_dir",
    "validate_private_capture_path",
    "run_axis_b_gauntlet",
    # spatial_ui_memory
    "ALLOWED_VISION_PROVENANCES",
    "VALID_MODALITIES",
    "FIVE_IMMUTABLE_HARD_WALLS",
    "SpatialElementAnchor",
    "SpatialObservationEvent",
    "OcclusionLayer",
    "ActionAnchorBinding",
    "AnchorQueryResult",
    "ActionGatewayDecision",
    "SpatialUIMemoryGraph",
    "ActionGateway",
    # bloodshot_ux_crucible
    "ActionGatewayAdapter",
    "CrucibleReport",
    "FIVE_REQUIRED_HARD_WALLS",
    "InvariantCheckResult",
    "SpatialMemoryAdapter",
    "SyntheticUIScene",
    "SyntheticVideoSequence",
    "SyntheticWidget",
    "UXJudgeAdapter",
    "VALID_PERTURBATIONS",
    "VALID_SUITES",
    "VALID_TEMPORAL_MODES",
    "apply_adversarial_perturbation",
    "compute_ece",
    "compute_iou_milli",
    "encode_png_rgb",
    "generate_synthetic_scene",
    "generate_temporal_sequence",
    "perturb_future_frames_with_noise",
    "run_crucible_suite",
    "run_falsification_gate",
    # trajectory compiler v2
    "CompiledSmartScriptV2",
    "ReplayParityReceipt",
    "TrajectoryCompilerV2",
    "compile_trajectory_v2",
    "verify_trajectory_replay_v2",
    # runtime coordinator
    "GhostHandsRuntime",
    "create_runtime",
    "get_ghost_hands_runtime",
]


def get_ghost_hands_runtime(
    repo_root: object | None = None,
    **kwargs: object,
) -> object:
    """Instantiate the unified :class:`GhostHandsRuntime` coordinator."""
    from fractalpus.ghost_hands.runtime import GhostHandsRuntime

    return GhostHandsRuntime(repo_root=repo_root, **kwargs)


def __getattr__(name: str) -> object:
    if name == "run_axis_b_gauntlet":
        from fractalpus.ghost_hands.axis_b_gauntlet import run_axis_b_gauntlet

        return run_axis_b_gauntlet
    if name == "GhostHandsRuntime":
        from fractalpus.ghost_hands.runtime import GhostHandsRuntime

        return GhostHandsRuntime
    if name == "create_runtime":
        from fractalpus.ghost_hands.runtime import create_runtime

        return create_runtime
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
