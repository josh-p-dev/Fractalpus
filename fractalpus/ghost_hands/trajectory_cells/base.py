"""Base protocol, context, and registry for drop-in trajectory compiler cells."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from fractalpus.ghost_hands.trajectory_recorder import TrajectoryRecord

VALID_CELL_STAGES: tuple[str, ...] = (
    "parameterize",
    "synthesize_loops",
    "fallback_hooks",
    "verify_replay",
)


@dataclass
class CellContext:
    """Shared mutable pipeline context passed sequentially through cells."""

    trajectory: TrajectoryRecord
    pack_name: str
    parameters: dict[str, dict[str, Any]] = field(default_factory=dict)
    steps: list[dict[str, Any]] = field(default_factory=list)
    loop_specs: list[dict[str, Any]] = field(default_factory=list)
    fallback_hooks: dict[str, dict[str, Any]] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    extra_params: dict[str, Any] = field(default_factory=dict)


class TrajectoryCell(ABC):
    """Abstract base class for self-registering trajectory compiler cells."""

    cell_id: str = ""
    stage: str = ""
    priority: int = 100

    @abstractmethod
    def apply(self, context: CellContext) -> CellContext:
        """Transform ``context`` for this cell's stage and return it."""


def _instantiate_cell(cell_cls_or_instance: type[TrajectoryCell] | TrajectoryCell) -> TrajectoryCell:
    if isinstance(cell_cls_or_instance, type):
        instance = cell_cls_or_instance()
    else:
        instance = cell_cls_or_instance
    if not isinstance(instance, TrajectoryCell):
        raise TypeError(
            f"Trajectory cell must subclass TrajectoryCell, got {type(instance).__name__}"
        )
    if not getattr(instance, "cell_id", ""):
        raise ValueError(f"Trajectory cell {type(instance).__name__} must define non-empty cell_id")
    if getattr(instance, "stage", "") not in VALID_CELL_STAGES:
        raise ValueError(
            f"Trajectory cell {instance.cell_id!r} has invalid stage {instance.stage!r}; "
            f"expected one of {VALID_CELL_STAGES}"
        )
    return instance


class CellRegistry:
    """Registry holding trajectory compiler cells ordered by ``(priority, cell_id)``."""

    def __init__(self) -> None:
        self._cells: dict[str, TrajectoryCell] = {}

    def register_cell(
        self, cell_cls_or_instance: type[TrajectoryCell] | TrajectoryCell
    ) -> TrajectoryCell:
        """Register a cell class or instance, replacing any existing entry with the same id."""
        cell = _instantiate_cell(cell_cls_or_instance)
        self._cells[cell.cell_id] = cell
        return cell

    def list_cells(self, stage: str | None = None) -> list[TrajectoryCell]:
        """Return registered cells sorted by ``(priority, cell_id)``, optionally filtered by stage."""
        cells = list(self._cells.values())
        if stage is not None:
            cells = [cell for cell in cells if cell.stage == stage]
        cells.sort(key=lambda cell: (int(cell.priority), str(cell.cell_id)))
        return cells

    def get_cell(self, cell_id: str) -> TrajectoryCell:
        """Return the registered cell with ``cell_id`` or raise ``KeyError``."""
        if cell_id not in self._cells:
            raise KeyError(f"Unknown trajectory cell: {cell_id!r}")
        return self._cells[cell_id]

    def unregister(self, cell_id: str) -> None:
        """Remove ``cell_id`` from the registry if present."""
        self._cells.pop(cell_id, None)

    def clear(self) -> None:
        """Remove all registered cells."""
        self._cells.clear()


_DEFAULT_REGISTRY = CellRegistry()


def get_default_registry() -> CellRegistry:
    """Return the process-wide default ``CellRegistry``."""
    return _DEFAULT_REGISTRY


def register_cell(
    cell_cls_or_instance: type[TrajectoryCell] | TrajectoryCell,
) -> TrajectoryCell:
    """Register a cell class or instance in the default registry."""
    return _DEFAULT_REGISTRY.register_cell(cell_cls_or_instance)


def list_cells(stage: str | None = None) -> list[TrajectoryCell]:
    """List cells registered in the default registry, sorted by ``(priority, cell_id)``."""
    return _DEFAULT_REGISTRY.list_cells(stage=stage)


def get_cell(cell_id: str) -> TrajectoryCell:
    """Retrieve a cell by id from the default registry."""
    return _DEFAULT_REGISTRY.get_cell(cell_id)


def register_trajectory_cell(cls: type[TrajectoryCell]) -> type[TrajectoryCell]:
    """Class decorator that registers a ``TrajectoryCell`` subclass in the default registry."""
    _DEFAULT_REGISTRY.register_cell(cls)
    return cls


__all__ = [
    "VALID_CELL_STAGES",
    "CellContext",
    "CellRegistry",
    "TrajectoryCell",
    "get_cell",
    "get_default_registry",
    "list_cells",
    "register_cell",
    "register_trajectory_cell",
]
