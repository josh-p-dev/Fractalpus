"""Compatibility shim for :mod:`fractalpus.ghost_hands.choreographer` plus collaborative scene assembly orchestration."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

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
    _compute_transitive_dependents,  # noqa: F401
    _normalize_surface_key,  # noqa: F401
    _RunState,  # noqa: F401
    _verify_artifact_digest,  # noqa: F401
)
from fractalpus.ghost_hands.choreographer import (
    _emit_swarm_decision_effect as _emit_ghost_hands_decision_effect,  # noqa: F401
)
from fractalpus.ghost_hands.collaborative_scene_graph import (
    CANONICAL_SCENE_LAYERS,
    CanonLawViolationError,
    CollaborativeSceneError,
    CollaborativeSceneGraph,
    LayerLease,
    LayerLockConflictError,
    SceneHandoffIntegrityError,
    SceneHandoffReceipt,
    SceneLayerContribution,
    validate_hardware_input_purity,
)


@dataclass(frozen=True)
class CollaborativeSceneTask:
    """Declarative unit of collaborative scene work owned by one seat on one layer."""

    layer: str
    seat_id: str
    owner_id: str
    hardware_actions: tuple[str, ...] = ()
    asset_files: tuple[str, ...] = ()
    asset_digests: dict[str, str] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)


class CollaborativeSceneAssembler:
    """Coordinates disjoint multi-seat scene assembly and crash-safe handoff receipts."""

    def __init__(self, scene_id: str, state_dir: Path | str) -> None:
        self.scene_id = scene_id
        self.state_dir = Path(state_dir)
        self.graph = CollaborativeSceneGraph(scene_id=scene_id, state_dir=self.state_dir)

    def _default_receipt_path(self) -> Path:
        return Path(
            getattr(
                self.graph,
                "default_receipt_path",
                self.state_dir / f"{self.scene_id}.handoff.json",
            )
        )

    def assemble(
        self,
        tasks: Sequence[CollaborativeSceneTask],
        *,
        release_locks_on_complete: bool = True,
    ) -> SceneHandoffReceipt:
        """Validate hardware input purity, acquire disjoint locks, record contributions, and emit a handoff receipt."""
        for task in tasks:
            validate_hardware_input_purity(task.hardware_actions)

        acquired: list[tuple[str, str, str]] = []
        try:
            for task in tasks:
                self.graph.acquire_layer_lock(
                    layer=task.layer,
                    seat_id=task.seat_id,
                    owner_id=task.owner_id,
                )
                acquired.append((task.layer, task.seat_id, task.owner_id))

            for task in tasks:
                self.graph.record_layer_contribution(
                    layer=task.layer,
                    seat_id=task.seat_id,
                    owner_id=task.owner_id,
                    asset_files=task.asset_files,
                    asset_digests=task.asset_digests,
                    hardware_actions=task.hardware_actions,
                    metadata=task.metadata,
                )

            receipt = self.graph.write_handoff_receipt(
                receipt_path=self._default_receipt_path()
            )
        except Exception:
            for layer, seat_id, owner_id in reversed(acquired):
                self.graph.release_layer_lock(layer=layer, seat_id=seat_id, owner_id=owner_id)
            raise

        if release_locks_on_complete:
            for layer, seat_id, owner_id in reversed(acquired):
                self.graph.release_layer_lock(layer=layer, seat_id=seat_id, owner_id=owner_id)

        return receipt

    def resume_and_verify(
        self,
        receipt_path: Path | str | None = None,
        *,
        verify_asset_files: bool = False,
    ) -> SceneHandoffReceipt:
        """Load, verify, and restore collaborative scene state from a handoff receipt."""
        resolved_path = (
            receipt_path if receipt_path is not None else self._default_receipt_path()
        )
        return self.graph.resume_from_receipt(
            resolved_path,
            verify_asset_files=verify_asset_files,
        )


def assemble_collaborative_scene(
    scene_id: str,
    state_dir: Path | str,
    tasks: Sequence[CollaborativeSceneTask],
    *,
    release_locks_on_complete: bool = True,
) -> SceneHandoffReceipt:
    """Convenience entrypoint to assemble a collaborative scene and return its verified handoff receipt."""
    assembler = CollaborativeSceneAssembler(scene_id=scene_id, state_dir=state_dir)
    return assembler.assemble(tasks, release_locks_on_complete=release_locks_on_complete)


__all__ = [
    "CANONICAL_SCENE_LAYERS",
    "CanonLawViolationError",
    "CheckpointSnapshot",
    "ChoreographyCollisionError",
    "ChoreographyContext",
    "ChoreographyCycleError",
    "ChoreographyError",
    "ChoreographyGraph",
    "ChoreographyNode",
    "ChoreographyRunReport",
    "ChoreographyTimeoutError",
    "CollaborativeSceneAssembler",
    "CollaborativeSceneError",
    "CollaborativeSceneGraph",
    "CollaborativeSceneTask",
    "IrreversibleActionError",
    "LayerLease",
    "LayerLockConflictError",
    "NodeExecutionResult",
    "ReversibilityClass",
    "RollbackReceipt",
    "SceneHandoffIntegrityError",
    "SceneHandoffReceipt",
    "SceneLayerContribution",
    "SurfaceSpec",
    "SwarmChoreographer",
    "VisualAssertionError",
    "VisualAssertionReceipt",
    "VisualAssertionSpec",
    "WatchableVDTelemetry",
    "assemble_collaborative_scene",
    "validate_hardware_input_purity",
]
