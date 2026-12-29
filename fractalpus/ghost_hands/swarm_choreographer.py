"""Thin compatibility shim delegating 100% to :mod:`fractalpus.ghost_hands.choreographer`."""

from __future__ import annotations

from fractalpus.ghost_hands.choreographer import (
    CheckpointSnapshot,
    ChoreographyCollisionError,
    ChoreographyContext,
    ChoreographyCycleError,
    ChoreographyError,
    ChoreographyGraph,
    ChoreographyNode,
    ChoreographyRunReport,
    ChoreographyTimeoutError,
    IrreversibleActionError,
    NodeExecutionResult,
    ReversibilityClass,
    RollbackReceipt,
    SurfaceSpec,
    SwarmChoreographer,
    VisualAssertionError,
    VisualAssertionReceipt,
    VisualAssertionSpec,
    WatchableVDTelemetry,
    _RunState,  # noqa: F401
    _compute_transitive_dependents,  # noqa: F401
    _emit_swarm_decision_effect as _emit_cul_decision_effect,  # noqa: F401
    _normalize_surface_key,  # noqa: F401
    _verify_artifact_digest,  # noqa: F401
)

__all__ = [
    "ChoreographyError",
    "ChoreographyCycleError",
    "ChoreographyTimeoutError",
    "ChoreographyCollisionError",
    "VisualAssertionError",
    "IrreversibleActionError",
    "ReversibilityClass",
    "VisualAssertionSpec",
    "VisualAssertionReceipt",
    "RollbackReceipt",
    "SurfaceSpec",
    "CheckpointSnapshot",
    "WatchableVDTelemetry",
    "ChoreographyNode",
    "ChoreographyGraph",
    "ChoreographyContext",
    "NodeExecutionResult",
    "ChoreographyRunReport",
    "SwarmChoreographer",
]
