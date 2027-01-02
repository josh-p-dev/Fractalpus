"""Unified Ghost Hands package exports via PEP 562 lazy facade.

Exposes the core modules and symbols on demand without eager top-level
submodule imports, preventing ``_ModuleLock`` 2-cycles during concurrent
cold imports:
- ``seat_runtime``
- ``perception``
- ``world_state``
- ``closed_loop_agent``
- ``browser_farm``
- ``mosaic_recorder``
- ``safety_walls``
- ``orchestrator``
"""

from __future__ import annotations

from types import ModuleType
from typing import Any

_SUBMODULES: frozenset[str] = frozenset(
    {
        "browser_farm",
        "closed_loop_agent",
        "hardware_choreographer",
        "mosaic_recorder",
        "orchestrator",
        "perception",
        "safety_walls",
        "seat_runtime",
        "world_state",
    }
)

_SYMBOL_TO_MODULE: dict[str, str] = {
    # browser_farm
    "BrowserFarm": "browser_farm",
    "BrowserFarmError": "browser_farm",
    "BrowserProfileLease": "browser_farm",
    "HardwareActionReceipt": "browser_farm",
    "HeadroomSnapshot": "browser_farm",
    "TabGroupSpec": "browser_farm",
    "dispatch_browser_farm": "browser_farm",
    "probe_browser_headroom": "browser_farm",
    # closed_loop_agent
    "CLOSED_LOOP_HARD_WALLS": "closed_loop_agent",
    "ClosedLoopAgent": "closed_loop_agent",
    "ClosedLoopStepResult": "closed_loop_agent",
    "DeltaVerificationResult": "closed_loop_agent",
    "InputActionSpec": "closed_loop_agent",
    "ObservationFrame": "closed_loop_agent",
    "PopupDetectionResult": "closed_loop_agent",
    "compute_pixel_delta_ratio": "closed_loop_agent",
    "detect_hard_wall": "closed_loop_agent",
    "detect_unexpected_popup": "closed_loop_agent",
    "redact_png_regions": "closed_loop_agent",
    # hardware_choreographer
    "BANNED_SHORTCUT_PATTERNS": "hardware_choreographer",
    "STAGE_B_ISSUE": "hardware_choreographer",
    "STAGE_B_PAUSED": "hardware_choreographer",
    "VALID_HARDWARE_INPUT_KINDS": "hardware_choreographer",
    "BannedShortcutViolation": "hardware_choreographer",
    "ChoreographyReport": "hardware_choreographer",
    "ChoreographyStatus": "hardware_choreographer",
    "ChoreographyStep": "hardware_choreographer",
    "ChoreographyStepReceipt": "hardware_choreographer",
    "HardwareChoreographer": "hardware_choreographer",
    "HardwareInputKind": "hardware_choreographer",
    "PerceptualDelta": "hardware_choreographer",
    "PerceptualFrame": "hardware_choreographer",
    "StageBPausedError": "hardware_choreographer",
    "assert_stage_b_not_activated": "hardware_choreographer",
    "check_hardware_input_purity": "hardware_choreographer",
    "compute_perceptual_delta": "hardware_choreographer",
    # mosaic_recorder
    "MosaicConfig": "mosaic_recorder",
    "MosaicRecorder": "mosaic_recorder",
    "MosaicRecorderError": "mosaic_recorder",
    "MosaicRecordingReceipt": "mosaic_recorder",
    "PrivacyRailError": "mosaic_recorder",
    "SeatFrameInput": "mosaic_recorder",
    "dispatch_mosaic_recorder": "mosaic_recorder",
    # native_focus_guard_bridge
    "evaluate_focus_guard": "native_focus_guard_bridge",
    "evaluate_focus_guard_stdlib": "native_focus_guard_bridge",
    "find_focus_guard_binary": "native_focus_guard_bridge",
    # native_hdesk_lease_bridge
    "classify_hdesk_lease": "native_hdesk_lease_bridge",
    "find_hdesk_lease_binary": "native_hdesk_lease_bridge",
    "validate_hdesk_leases": "native_hdesk_lease_bridge",
    "validate_hdesk_leases_python": "native_hdesk_lease_bridge",
    # native_yield_gate_bridge
    "evaluate_yield_gate": "native_yield_gate_bridge",
    "evaluate_yield_gate_stdlib": "native_yield_gate_bridge",
    "find_yield_gate_binary": "native_yield_gate_bridge",
    # orchestrator
    "GhostHandsOrchestrator": "orchestrator",
    "OrchestratorConfig": "orchestrator",
    "OrchestratorRunReport": "orchestrator",
    "compute_headroom_budget": "orchestrator",
    "dispatch_orchestrator": "orchestrator",
    "run_multi_agent_task": "orchestrator",
    # perception
    "AxElement": "perception",
    "JevGroundingReceipt": "perception",
    "PixelDeltaResult": "perception",
    "SomAnnotationResult": "perception",
    "SomMark": "perception",
    "build_som_index": "perception",
    "capture_normalized_frame": "perception",
    "compute_pixel_delta": "perception",
    "decode_png": "perception",
    "dispatch_perception": "perception",
    "encode_png": "perception",
    "extract_readonly_ax_elements": "perception",
    "ground_with_hosted_jev": "perception",
    "redact_sensitive_regions": "perception",
    # safety_walls
    "FIVE_IMMUTABLE_HARD_WALLS": "safety_walls",
    "INPUT_PURITY_EXIT_CODE": "safety_walls",
    "ActionTier": "safety_walls",
    "AuthGateError": "safety_walls",
    "BlockedOriginError": "safety_walls",
    "BridgeBackpressureError": "safety_walls",
    "BridgeError": "safety_walls",
    "BridgeFrameSizeError": "safety_walls",
    "BudgetExhaustedError": "safety_walls",
    "GhostHandsError": "safety_walls",
    "InputPurityVerdict": "safety_walls",
    "InputPurityViolation": "safety_walls",
    "KillSwitchError": "safety_walls",
    "PermissionDeniedError": "safety_walls",
    "PolicyDecision": "safety_walls",
    "PrivatePathViolationError": "safety_walls",
    "RetryableUIError": "safety_walls",
    "SafetyWallGate": "safety_walls",
    "StaleLocatorError": "safety_walls",
    "TerminalUIError": "safety_walls",
    "TierPolicy": "safety_walls",
    "TransientUIError": "safety_walls",
    "assert_hardware_input_only": "safety_walls",
    "check_five_immutable_hard_walls": "safety_walls",
    "fence_untrusted_web_content": "safety_walls",
    "is_budget_error": "safety_walls",
    "is_fenced_web_content": "safety_walls",
    "is_inside_git_repo_or_worktree": "safety_walls",
    "is_retryable_error": "safety_walls",
    "is_terminal_error": "safety_walls",
    "redact_sensitive_regions_black": "safety_walls",
    "validate_private_capture_path": "safety_walls",
    "validate_private_output_dir": "safety_walls",
    "verify_input_purity": "safety_walls",
    "verify_redacted_regions_black": "safety_walls",
    # seat_runtime
    "CanonLawViolationError": "seat_runtime",
    "CapturedFrame": "seat_runtime",
    "HardwareInputEvent": "seat_runtime",
    "HardwareInputReceipt": "seat_runtime",
    "IsolatedDisplayContainerSeat": "seat_runtime",
    "NativeWindowsVirtualDesktopSeat": "seat_runtime",
    "SeatRuntimeManager": "seat_runtime",
    "SeatSurface": "seat_runtime",
    "SystemHeadroom": "seat_runtime",
    "dispatch_seat_runtime": "seat_runtime",
    "probe_system_headroom": "seat_runtime",
    # world_state
    "WorldStateEntry": "world_state",
    "WorldStateFabric": "world_state",
    "WorldStateTelemetry": "world_state",
}

__all__ = [
    "BANNED_SHORTCUT_PATTERNS",
    "CLOSED_LOOP_HARD_WALLS",
    "FIVE_IMMUTABLE_HARD_WALLS",
    "INPUT_PURITY_EXIT_CODE",
    "STAGE_B_ISSUE",
    "STAGE_B_PAUSED",
    "VALID_HARDWARE_INPUT_KINDS",
    "ActionTier",
    "AuthGateError",
    "AxElement",
    "BannedShortcutViolation",
    "BlockedOriginError",
    "BridgeBackpressureError",
    "BridgeError",
    "BridgeFrameSizeError",
    "BrowserFarm",
    "BrowserFarmError",
    "BrowserProfileLease",
    "BudgetExhaustedError",
    "CanonLawViolationError",
    "CapturedFrame",
    "ChoreographyReport",
    "ChoreographyStatus",
    "ChoreographyStep",
    "ChoreographyStepReceipt",
    "ClosedLoopAgent",
    "ClosedLoopStepResult",
    "DeltaVerificationResult",
    "GhostHandsError",
    "GhostHandsOrchestrator",
    "HardwareActionReceipt",
    "HardwareChoreographer",
    "HardwareInputEvent",
    "HardwareInputKind",
    "HardwareInputReceipt",
    "HeadroomSnapshot",
    "InputActionSpec",
    "InputPurityVerdict",
    "InputPurityViolation",
    "IsolatedDisplayContainerSeat",
    "JevGroundingReceipt",
    "KillSwitchError",
    "MosaicConfig",
    "MosaicRecorder",
    "MosaicRecorderError",
    "MosaicRecordingReceipt",
    "NativeWindowsVirtualDesktopSeat",
    "ObservationFrame",
    "OrchestratorConfig",
    "OrchestratorRunReport",
    "PerceptualDelta",
    "PerceptualFrame",
    "PermissionDeniedError",
    "PixelDeltaResult",
    "PolicyDecision",
    "PopupDetectionResult",
    "PrivacyRailError",
    "PrivatePathViolationError",
    "RetryableUIError",
    "SafetyWallGate",
    "SeatFrameInput",
    "SeatRuntimeManager",
    "SeatSurface",
    "SomAnnotationResult",
    "SomMark",
    "StageBPausedError",
    "StaleLocatorError",
    "SystemHeadroom",
    "TabGroupSpec",
    "TerminalUIError",
    "TierPolicy",
    "TransientUIError",
    "WorldStateEntry",
    "WorldStateFabric",
    "WorldStateTelemetry",
    "assert_hardware_input_only",
    "assert_stage_b_not_activated",
    "browser_farm",
    "build_som_index",
    "capture_normalized_frame",
    "check_five_immutable_hard_walls",
    "check_hardware_input_purity",
    "classify_hdesk_lease",
    "closed_loop_agent",
    "compute_headroom_budget",
    "compute_perceptual_delta",
    "compute_pixel_delta",
    "compute_pixel_delta_ratio",
    "decode_png",
    "detect_hard_wall",
    "detect_unexpected_popup",
    "dispatch_browser_farm",
    "dispatch_mosaic_recorder",
    "dispatch_orchestrator",
    "dispatch_perception",
    "dispatch_seat_runtime",
    "encode_png",
    "evaluate_focus_guard",
    "evaluate_focus_guard_stdlib",
    "evaluate_yield_gate",
    "evaluate_yield_gate_stdlib",
    "extract_readonly_ax_elements",
    "fence_untrusted_web_content",
    "find_focus_guard_binary",
    "find_hdesk_lease_binary",
    "find_yield_gate_binary",
    "ground_with_hosted_jev",
    "hardware_choreographer",
    "is_budget_error",
    "is_fenced_web_content",
    "is_inside_git_repo_or_worktree",
    "is_retryable_error",
    "is_terminal_error",
    "mosaic_recorder",
    "orchestrator",
    "perception",
    "probe_browser_headroom",
    "probe_system_headroom",
    "redact_png_regions",
    "redact_sensitive_regions",
    "redact_sensitive_regions_black",
    "run_multi_agent_task",
    "safety_walls",
    "seat_runtime",
    "validate_hdesk_leases",
    "validate_hdesk_leases_python",
    "validate_private_capture_path",
    "validate_private_output_dir",
    "verify_input_purity",
    "verify_redacted_regions_black",
    "world_state",
]


def _load_submodule(mod_name: str) -> ModuleType:
    """Lazily import a sibling submodule using static AST-visible imports.

    Uses ``import pkg.submod as mod`` (never ``from pkg import submod``) so
    Python does not recursively re-enter ``__getattr__`` while the submodule is
    not yet bound in package globals.
    """
    if mod_name == "browser_farm":
        import fractalpus.ghost_hands.browser_farm as mod
    elif mod_name == "closed_loop_agent":
        import fractalpus.ghost_hands.closed_loop_agent as mod
    elif mod_name == "hardware_choreographer":
        import fractalpus.ghost_hands.hardware_choreographer as mod
    elif mod_name == "mosaic_recorder":
        import fractalpus.ghost_hands.mosaic_recorder as mod
    elif mod_name == "native_focus_guard_bridge":
        import fractalpus.ghost_hands.native_focus_guard_bridge as mod
    elif mod_name == "native_hdesk_lease_bridge":
        import fractalpus.ghost_hands.native_hdesk_lease_bridge as mod
    elif mod_name == "native_yield_gate_bridge":
        import fractalpus.ghost_hands.native_yield_gate_bridge as mod
    elif mod_name == "orchestrator":
        import fractalpus.ghost_hands.orchestrator as mod
    elif mod_name == "perception":
        import fractalpus.ghost_hands.perception as mod
    elif mod_name == "safety_walls":
        import fractalpus.ghost_hands.safety_walls as mod
    elif mod_name == "seat_runtime":
        import fractalpus.ghost_hands.seat_runtime as mod
    elif mod_name == "world_state":
        import fractalpus.ghost_hands.world_state as mod
    else:
        raise AttributeError(f"module {__name__!r} has no submodule {mod_name!r}")
    return mod


def __getattr__(name: str) -> Any:
    if name in _SUBMODULES:
        mod = _load_submodule(name)
        globals()[name] = mod
        return mod
    mod_name = _SYMBOL_TO_MODULE.get(name)
    if mod_name is not None:
        mod = _load_submodule(mod_name)
        val = getattr(mod, name)
        globals()[name] = val
        return val
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
