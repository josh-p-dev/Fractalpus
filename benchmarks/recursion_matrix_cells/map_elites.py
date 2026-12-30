"""MAP-Elites archive and deceptive landscape ablation."""

from __future__ import annotations

import math
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from .core import DEFAULT_SEEDS, _is_deep_frozen, deep_freeze, thaw
from .matrix import _clamp01

# ---------------------------------------------------------------------------
# §1.6 Pillar 3 — 2D MAP-Elites Archive & Deceptive-Landscape Ablation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ArchiveEntry:
    """Immutable entry stored in a 2D MAP-Elites quality-diversity archive."""

    entry_id: str
    parent_id: str | None
    generation: int
    ancestry_depth: int
    fitness: float
    complexity: float
    recovery_diversity: float
    cell: tuple[int, int]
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
            "complexity": self.complexity,
            "recovery_diversity": self.recovery_diversity,
            "cell": [self.cell[0], self.cell[1]],
            "mutation_diff": self.mutation_diff,
            "resource_cost": self.resource_cost,
            "honest_negative": self.honest_negative,
            "metadata": thaw(self.metadata),
        }


class MapElitesArchive:
    """2D MAP-Elites archive indexed by ``(complexity_bin, diversity_bin)``."""

    def __init__(self, complexity_bins: int = 5, diversity_bins: int = 5) -> None:
        if complexity_bins < 1 or diversity_bins < 1:
            raise ValueError("Archive bin counts must be >= 1")
        self._complexity_bins = int(complexity_bins)
        self._diversity_bins = int(diversity_bins)
        self._cells: dict[tuple[int, int], ArchiveEntry] = {}
        self._history: dict[str, ArchiveEntry] = {}
        self._negative_ledger: list[ArchiveEntry] = []

    def cell_for(self, complexity: float, recovery_diversity: float) -> tuple[int, int]:
        cx = _clamp01(float(complexity))
        dy = _clamp01(float(recovery_diversity))
        bi = min(self._complexity_bins - 1, int(cx * self._complexity_bins))
        bj = min(self._diversity_bins - 1, int(dy * self._diversity_bins))
        return (bi, bj)

    def insert(self, entry: ArchiveEntry) -> bool:
        if entry.entry_id in self._history:
            raise ValueError(f"Duplicate archive entry_id: {entry.entry_id!r}")
        bi, bj = entry.cell
        if not (0 <= bi < self._complexity_bins and 0 <= bj < self._diversity_bins):
            raise ValueError(
                f"Cell {entry.cell!r} out of bounds for "
                f"{self._complexity_bins}x{self._diversity_bins} archive"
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

    def get_elite(self, cell: tuple[int, int]) -> ArchiveEntry | None:
        return self._cells.get(cell)

    def get_lineage(self, entry_id: str) -> list[ArchiveEntry]:
        chain: list[ArchiveEntry] = []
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
    def cells(self) -> Mapping[tuple[int, int], ArchiveEntry]:
        return MappingProxyType(dict(self._cells))

    @property
    def negative_ledger(self) -> tuple[ArchiveEntry, ...]:
        return tuple(self._negative_ledger)

    @property
    def occupied_cells(self) -> int:
        return len(self._cells)

    @property
    def total_cells(self) -> int:
        return self._complexity_bins * self._diversity_bins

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
            "diversity_bins": self._diversity_bins,
            "occupied_cells": self.occupied_cells,
            "total_cells": self.total_cells,
            "niche_coverage": self.niche_coverage,
            "qd_score": self.qd_score,
            "max_fitness": self.max_fitness,
            "max_ancestry_depth": self.max_ancestry_depth,
            "negative_ledger_count": len(self._negative_ledger),
        }


def deceptive_landscape_fitness(
    complexity: float, recovery_diversity: float
) -> float:
    """Deterministic deceptive 2D fitness surface in ``[0.0, 1.0]``.

    Features a local trap near ``(0.18, 0.16)`` (~0.78), a deep valley (~0.18-0.35),
    and the global optimum near ``(0.86, 0.84)`` (~1.00).
    """
    cx = _clamp01(float(complexity))
    dy = _clamp01(float(recovery_diversity))
    trap_d2 = (cx - 0.18) ** 2 + (dy - 0.16) ** 2
    glob_d2 = (cx - 0.86) ** 2 + (dy - 0.84) ** 2
    trap_peak = 0.78 * math.exp(-trap_d2 / (2.0 * (0.14**2)))
    glob_peak = 1.00 * math.exp(-glob_d2 / (2.0 * (0.16**2)))
    valley_floor = 0.18
    return _clamp01(max(valley_floor, trap_peak, glob_peak))


def run_deceptive_landscape_ablation(
    *,
    seeds: Sequence[int] = DEFAULT_SEEDS,
    budget_evals: int = 240,
    complexity_bins: int = 5,
    diversity_bins: int = 5,
) -> dict[str, Any]:
    """Compare ``qd_archive`` vs ``greedy_no_archive`` at matched evaluation budget."""
    if len(seeds) < 1:
        raise ValueError("seeds must be non-empty")
    if budget_evals < 10:
        raise ValueError("budget_evals must be >= 10")

    per_seed: list[dict[str, Any]] = []
    for seed in seeds:
        # --- Greedy baseline (no archive) ---
        rng_g = random.Random(int(seed) * 17 + 3)
        g_cx, g_dy = 0.18, 0.16
        g_fit = deceptive_landscape_fitness(g_cx, g_dy)
        g_depth = 0
        g_cells: set[tuple[int, int]] = set()
        g_helper = MapElitesArchive(complexity_bins, diversity_bins)
        g_cells.add(g_helper.cell_for(g_cx, g_dy))
        for _ in range(budget_evals - 1):
            n_cx = _clamp01(g_cx + rng_g.gauss(0.0, 0.06))
            n_dy = _clamp01(g_dy + rng_g.gauss(0.0, 0.06))
            n_fit = deceptive_landscape_fitness(n_cx, n_dy)
            if n_fit > g_fit:
                g_cx, g_dy, g_fit = n_cx, n_dy, n_fit
                g_depth += 1
                g_cells.add(g_helper.cell_for(g_cx, g_dy))
        greedy_summary = {
            "max_fitness": g_fit,
            "niche_coverage": float(len(g_cells)) / float(g_helper.total_cells),
            "max_ancestry_depth": g_depth,
            "occupied_cells": len(g_cells),
            "negative_ledger_count": 0,
        }

        # --- MAP-Elites QD archive ---
        rng_q = random.Random(int(seed) * 31 + 7)
        archive = MapElitesArchive(complexity_bins, diversity_bins)
        init_cx, init_dy = 0.18, 0.16
        init_fit = deceptive_landscape_fitness(init_cx, init_dy)
        archive.insert(
            ArchiveEntry(
                entry_id=f"s{seed}_e0",
                parent_id=None,
                generation=0,
                ancestry_depth=0,
                fitness=init_fit,
                complexity=init_cx,
                recovery_diversity=init_dy,
                cell=archive.cell_for(init_cx, init_dy),
                mutation_diff="seed_init",
                resource_cost=1.0,
                honest_negative=False,
                metadata={"seed": int(seed), "kind": "init"},
            )
        )
        for step in range(1, budget_evals):
            elites = list(archive.cells.values())
            parent = rng_q.choice(elites)
            sigma = 0.28 if (step % 3 != 0) else 0.12
            c_cx = _clamp01(parent.complexity + rng_q.gauss(0.0, sigma))
            c_dy = _clamp01(parent.recovery_diversity + rng_q.gauss(0.0, sigma))
            c_fit = deceptive_landscape_fitness(c_cx, c_dy)
            cell = archive.cell_for(c_cx, c_dy)
            existing = archive.get_elite(cell)
            is_negative = existing is not None and c_fit <= existing.fitness
            entry = ArchiveEntry(
                entry_id=f"s{seed}_e{step}",
                parent_id=parent.entry_id,
                generation=step,
                ancestry_depth=parent.ancestry_depth + 1,
                fitness=c_fit,
                complexity=c_cx,
                recovery_diversity=c_dy,
                cell=cell,
                mutation_diff=f"gauss_sigma_{sigma:.2f}",
                resource_cost=1.0,
                honest_negative=is_negative,
                metadata={"seed": int(seed), "step": step},
            )
            archive.insert(entry)

        qd_summary = archive.summary()
        per_seed.append(
            {
                "seed": int(seed),
                "qd_archive": qd_summary,
                "greedy_no_archive": greedy_summary,
            }
        )

    n_seeds = float(len(per_seed))
    agg_qd = {
        "mean_max_fitness": sum(r["qd_archive"]["max_fitness"] for r in per_seed) / n_seeds,
        "mean_niche_coverage": sum(r["qd_archive"]["niche_coverage"] for r in per_seed)
        / n_seeds,
        "mean_max_ancestry_depth": sum(
            r["qd_archive"]["max_ancestry_depth"] for r in per_seed
        )
        / n_seeds,
        "total_negative_ledger_count": sum(
            r["qd_archive"]["negative_ledger_count"] for r in per_seed
        ),
    }
    agg_greedy = {
        "mean_max_fitness": sum(r["greedy_no_archive"]["max_fitness"] for r in per_seed)
        / n_seeds,
        "mean_niche_coverage": sum(
            r["greedy_no_archive"]["niche_coverage"] for r in per_seed
        )
        / n_seeds,
        "mean_max_ancestry_depth": sum(
            r["greedy_no_archive"]["max_ancestry_depth"] for r in per_seed
        )
        / n_seeds,
        "total_negative_ledger_count": 0,
    }

    passed = (
        agg_qd["mean_niche_coverage"] > agg_greedy["mean_niche_coverage"]
        and agg_qd["mean_max_ancestry_depth"] > agg_greedy["mean_max_ancestry_depth"]
        and agg_qd["mean_max_fitness"] >= 0.90
        and agg_greedy["mean_max_fitness"] < 0.85
        and agg_qd["total_negative_ledger_count"] > 0
    )

    return {
        "passed": passed,
        "budget_evals": budget_evals,
        "seeds": [int(s) for s in seeds],
        "per_seed": per_seed,
        "aggregate": {
            "qd_archive": agg_qd,
            "greedy_no_archive": agg_greedy,
        },
    }

