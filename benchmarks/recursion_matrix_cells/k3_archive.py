"""3D MAP-Elites archive and descriptor extraction for k=3 cells."""

from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from .core import _is_deep_frozen, deep_freeze, thaw
from .matrix import _clamp01

# ---------------------------------------------------------------------------
# §2.2 3D MAP-Elites Archive & Descriptor Extraction
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ArchiveEntry3D:
    """Immutable entry stored in a 3D MAP-Elites quality-diversity archive."""

    entry_id: str
    parent_id: str | None
    generation: int
    ancestry_depth: int
    fitness: float
    structural_complexity: float
    search_strategy_diversity: float
    error_recovery: float
    cell: tuple[int, int, int]
    mutation_diff: str
    resource_cost: float
    honest_negative: bool
    metadata: Mapping[str, Any]

    def __post_init__(self) -> None:
        if not isinstance(self.metadata, MappingProxyType) or not _is_deep_frozen(
            self.metadata
        ):
            object.__setattr__(self, "metadata", deep_freeze(dict(self.metadata)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "parent_id": self.parent_id,
            "generation": self.generation,
            "ancestry_depth": self.ancestry_depth,
            "fitness": self.fitness,
            "structural_complexity": self.structural_complexity,
            "search_strategy_diversity": self.search_strategy_diversity,
            "error_recovery": self.error_recovery,
            "cell": [self.cell[0], self.cell[1], self.cell[2]],
            "mutation_diff": self.mutation_diff,
            "resource_cost": self.resource_cost,
            "honest_negative": self.honest_negative,
            "metadata": thaw(self.metadata),
        }


class MapElitesArchive3D:
    """3D MAP-Elites archive indexed by ``(complexity, strategy_diversity, recovery)``."""

    def __init__(
        self,
        complexity_bins: int = 4,
        strategy_bins: int = 4,
        recovery_bins: int = 4,
    ) -> None:
        if complexity_bins < 1 or strategy_bins < 1 or recovery_bins < 1:
            raise ValueError("Archive bin counts must be >= 1")
        self._complexity_bins = int(complexity_bins)
        self._strategy_bins = int(strategy_bins)
        self._recovery_bins = int(recovery_bins)
        self._cells: dict[tuple[int, int, int], ArchiveEntry3D] = {}
        self._history: dict[str, ArchiveEntry3D] = {}
        self._negative_ledger: list[ArchiveEntry3D] = []

    def cell_for(
        self,
        structural_complexity: float,
        search_strategy_diversity: float,
        error_recovery: float,
    ) -> tuple[int, int, int]:
        cx = _clamp01(float(structural_complexity))
        sy = _clamp01(float(search_strategy_diversity))
        rz = _clamp01(float(error_recovery))
        bi = min(self._complexity_bins - 1, int(cx * self._complexity_bins))
        bj = min(self._strategy_bins - 1, int(sy * self._strategy_bins))
        bk = min(self._recovery_bins - 1, int(rz * self._recovery_bins))
        return (bi, bj, bk)

    def insert(self, entry: ArchiveEntry3D) -> bool:
        if entry.entry_id in self._history:
            raise ValueError(f"Duplicate archive entry_id: {entry.entry_id!r}")
        bi, bj, bk = entry.cell
        if not (
            0 <= bi < self._complexity_bins
            and 0 <= bj < self._strategy_bins
            and 0 <= bk < self._recovery_bins
        ):
            raise ValueError(
                f"Cell {entry.cell!r} out of bounds for "
                f"{self._complexity_bins}x{self._strategy_bins}x{self._recovery_bins} archive"
            )
        self._history[entry.entry_id] = entry
        if entry.honest_negative:
            self._negative_ledger.append(entry)
            return False
        existing = self._cells.get(entry.cell)
        if existing is None or entry.fitness > existing.fitness:
            self._cells[entry.cell] = entry
            return True
        return False

    def get_elite(self, cell: tuple[int, int, int]) -> ArchiveEntry3D | None:
        return self._cells.get(cell)

    def get_lineage(self, entry_id: str) -> list[ArchiveEntry3D]:
        chain: list[ArchiveEntry3D] = []
        visited: set[str] = set()
        curr_id: str | None = entry_id
        while curr_id is not None and curr_id not in visited:
            node = self._history.get(curr_id)
            if node is None:
                break
            visited.add(curr_id)
            chain.append(node)
            curr_id = node.parent_id
        chain.reverse()
        return chain

    @property
    def cells(self) -> Mapping[tuple[int, int, int], ArchiveEntry3D]:
        return MappingProxyType(dict(self._cells))

    @property
    def negative_ledger(self) -> tuple[ArchiveEntry3D, ...]:
        return tuple(self._negative_ledger)

    @property
    def occupied_cells(self) -> int:
        return len(self._cells)

    @property
    def total_cells(self) -> int:
        return self._complexity_bins * self._strategy_bins * self._recovery_bins

    @property
    def niche_coverage(self) -> float:
        return float(self.occupied_cells) / float(self.total_cells)

    @property
    def qd_score(self) -> float:
        return sum(entry.fitness for entry in self._cells.values())

    @property
    def max_fitness(self) -> float:
        if not self._cells:
            return 0.0
        return max(entry.fitness for entry in self._cells.values())

    @property
    def max_ancestry_depth(self) -> int:
        if not self._cells:
            return 0
        return max(entry.ancestry_depth for entry in self._cells.values())

    def summary(self) -> dict[str, Any]:
        return {
            "complexity_bins": self._complexity_bins,
            "strategy_bins": self._strategy_bins,
            "recovery_bins": self._recovery_bins,
            "occupied_cells": self.occupied_cells,
            "total_cells": self.total_cells,
            "niche_coverage": self.niche_coverage,
            "qd_score": self.qd_score,
            "max_fitness": self.max_fitness,
            "max_ancestry_depth": self.max_ancestry_depth,
            "negative_ledger_count": len(self._negative_ledger),
        }


def extract_k3_descriptors(
    solver_source: str,
    task_results: Sequence[Mapping[str, Any]] = (),
) -> dict[str, float]:
    """Compute 3D MAP-Elites behavioral descriptors in ``[0.0, 1.0]``."""
    node_count = 0
    branch_count = 0
    helper_count = 0
    src_lower = solver_source.lower() if isinstance(solver_source, str) else ""

    if isinstance(solver_source, str) and solver_source.strip():
        try:
            tree = ast.parse(solver_source, filename="<k3_desc>")
            for node in ast.walk(tree):
                node_count += 1
                if isinstance(node, (ast.If, ast.For, ast.While, ast.IfExp)):
                    branch_count += 1
                elif isinstance(node, ast.FunctionDef) and node.name != "solve":
                    helper_count += 1
        except SyntaxError:
            pass

    structural_complexity = _clamp01(
        0.45 * min(1.0, float(node_count) / 1400.0)
        + 0.35 * min(1.0, float(branch_count) / 80.0)
        + 0.20 * min(1.0, float(helper_count) / 6.0)
    )

    ops_seen: set[str] = set()
    for res in task_results:
        raw_ops = res.get("search_ops", []) if isinstance(res, Mapping) else []
        for op in raw_ops:
            ops_seen.add(str(op).lower())
    ops_blob = " ".join(sorted(ops_seen))
    if not ops_blob:
        ops_blob = src_lower

    categories = (
        any(k in ops_blob for k in ("greedy", "construct", "topo")),
        any(k in ops_blob for k in ("lookahead", "slack", "priority", "beam", "critical")),
        any(k in ops_blob for k in ("local_search", "swap", "2opt", "move", "improve")),
        any(k in ops_blob for k in ("repair", "restart", "backtrack", "fallback", "rebalance")),
    )
    search_strategy_diversity = _clamp01(sum(1.0 for hit in categories if hit) / 4.0)

    if not task_results:
        error_recovery = 0.0
    else:
        repaired_ok = 0
        total_ok = 0
        for res in task_results:
            if not isinstance(res, Mapping):
                continue
            if res.get("status") == "ok" and res.get("feasible"):
                total_ok += 1
                if int(res.get("repair_steps", 0)) > 0:
                    repaired_ok += 1
        error_recovery = _clamp01(float(repaired_ok) / float(len(task_results))) if total_ok > 0 else 0.0

    return {
        "structural_complexity": round(structural_complexity, 6),
        "search_strategy_diversity": round(search_strategy_diversity, 6),
        "error_recovery": round(error_recovery, 6),
    }

