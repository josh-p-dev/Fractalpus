"""Quality-Diversity MAP-Elites Open-Ended Stepping-Stone Archive.

Maintains diverse high-performing stepping stones across a 4D behavioral
descriptor space ``(speed, cost, simplicity, generality)`` normalized to
``[0.0, 1.0]`` so self-evolution escapes local greediness and discovers
radical Box A+Z breakthroughs.

Composes directly with:
- ``fractalpus.arena.pareto_archive`` (``ParetoArchiveNode``, ``ParetoMetrics``)
- ``fractalpus.rsi._io`` (atomic JSON/JSONL persistence, file locking, hashing)

Pure Python 3.10+ standard library only. Deterministic, unkeyed-CI safe, and
free of invented capacity caps.
"""

from __future__ import annotations

import argparse
import hmac
import json
import math
import os
import random
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.arena.pareto_archive import (
    VALID_ARCHIVE_STATUSES,
    VALID_ARTIFACT_KINDS,
    ParetoArchiveNode,
    ParetoMetrics,
)
from fractalpus.rsi._io import (
    file_lock,
    read_jsonl_safe,
    sha256_canonical_json,
    utc_now_iso,
)

SCHEMA_VERSION = "fractalpus.map_elites.archive.v1"
DESCRIPTOR_AXES: tuple[str, str, str, str] = (
    "speed",
    "cost",
    "simplicity",
    "generality",
)
VALID_SAMPLING_STRATEGIES: tuple[str, ...] = (
    "uniform",
    "curiosity",
    "novelty",
    "elite",
    "fitness",
)

_FITNESS_TIE_EPS = 1e-12

CellCoord = tuple[int, int, int, int]


def _require_finite_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number, got {type(value).__name__}")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return result


def _clamp01(value: float) -> float:
    if value <= 0.0:
        return 0.0
    if value >= 1.0:
        return 1.0
    return value


def _require_positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive int, got {value!r}")
    return value


def _normalize_bins(
    bins: int | Sequence[int] | Mapping[str, int],
) -> tuple[int, int, int, int]:
    if isinstance(bins, int) and not isinstance(bins, bool):
        n = _require_positive_int(bins, "bins")
        return (n, n, n, n)
    if isinstance(bins, Mapping):
        resolved: list[int] = []
        for axis in DESCRIPTOR_AXES:
            if axis not in bins:
                raise ValueError(f"bins mapping missing axis {axis!r}")
            resolved.append(_require_positive_int(bins[axis], f"bins[{axis!r}]"))
        return (resolved[0], resolved[1], resolved[2], resolved[3])
    if isinstance(bins, Sequence) and not isinstance(bins, (str, bytes)):
        if len(bins) != 4:
            raise ValueError(f"bins sequence must have length 4, got {len(bins)}")
        resolved = [
            _require_positive_int(bins[i], f"bins[{i}]") for i in range(4)
        ]
        return (resolved[0], resolved[1], resolved[2], resolved[3])
    raise ValueError(f"unsupported bins specification: {bins!r}")


def _coord_to_key(coord: CellCoord) -> str:
    return ",".join(str(c) for c in coord)


def _key_to_coord(key: str) -> CellCoord:
    parts = [int(p.strip()) for p in key.split(",")]
    if len(parts) != 4:
        raise ValueError(f"invalid cell coordinate key: {key!r}")
    return (parts[0], parts[1], parts[2], parts[3])


@dataclass(frozen=True)
class BehavioralDescriptor:
    """4D behavioral descriptor normalized to ``[0.0, 1.0]`` per axis.

    Higher values represent:
    - ``speed``: faster execution / lower latency
    - ``cost``: higher cost-efficiency / lower spend
    - ``simplicity``: lower complexity / smaller footprint
    - ``generality``: broader cross-task transferability
    """

    speed: float
    cost: float
    simplicity: float
    generality: float

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "speed", _clamp01(_require_finite_float(self.speed, "speed"))
        )
        object.__setattr__(
            self, "cost", _clamp01(_require_finite_float(self.cost, "cost"))
        )
        object.__setattr__(
            self,
            "simplicity",
            _clamp01(_require_finite_float(self.simplicity, "simplicity")),
        )
        object.__setattr__(
            self,
            "generality",
            _clamp01(_require_finite_float(self.generality, "generality")),
        )

    def as_tuple(self) -> tuple[float, float, float, float]:
        return (self.speed, self.cost, self.simplicity, self.generality)

    def to_cell_coord(self, bins: tuple[int, int, int, int]) -> CellCoord:
        """Map continuous ``[0.0, 1.0]`` descriptor into discrete 4D bin indices."""
        vals = self.as_tuple()
        indices: list[int] = []
        for val, n_bins in zip(vals, bins):
            clamped = _clamp01(val)
            idx = int(math.floor(clamped * n_bins))
            if idx >= n_bins:
                idx = n_bins - 1
            elif idx < 0:
                idx = 0
            indices.append(idx)
        return (indices[0], indices[1], indices[2], indices[3])

    def to_dict(self) -> dict[str, float]:
        return {
            "speed": self.speed,
            "cost": self.cost,
            "simplicity": self.simplicity,
            "generality": self.generality,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BehavioralDescriptor:
        if not isinstance(data, Mapping):
            raise ValueError(
                f"descriptor must be a mapping, got {type(data).__name__}"
            )
        return cls(
            speed=data["speed"],
            cost=data["cost"],
            simplicity=data["simplicity"],
            generality=data["generality"],
        )


@dataclass(frozen=True)
class EliteEntry:
    """Immutable stepping-stone candidate stored in the MAP-Elites archive."""

    candidate_id: str
    payload_ref: str
    fitness: float
    descriptor: BehavioralDescriptor
    parent_id: str | None = None
    generation: int = 0
    mutation_operator: str = "seed"
    timestamp_utc: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    entry_sha256: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.candidate_id, str) or not self.candidate_id.strip():
            raise ValueError("candidate_id must be a non-empty string")
        if not isinstance(self.payload_ref, str) or not self.payload_ref.strip():
            raise ValueError("payload_ref must be a non-empty string")
        object.__setattr__(
            self, "fitness", _require_finite_float(self.fitness, "fitness")
        )
        if not isinstance(self.descriptor, BehavioralDescriptor):
            raise ValueError("descriptor must be a BehavioralDescriptor instance")
        if self.parent_id is not None and (
            not isinstance(self.parent_id, str) or not self.parent_id.strip()
        ):
            raise ValueError("parent_id must be None or a non-empty string")
        if (
            isinstance(self.generation, bool)
            or not isinstance(self.generation, int)
            or self.generation < 0
        ):
            raise ValueError(
                f"generation must be a non-negative int, got {self.generation!r}"
            )
        if not isinstance(self.mutation_operator, str) or not self.mutation_operator.strip():
            raise ValueError("mutation_operator must be a non-empty string")
        ts = self.timestamp_utc.strip() if isinstance(self.timestamp_utc, str) else ""
        if not ts:
            ts = utc_now_iso()
        object.__setattr__(self, "timestamp_utc", ts)
        if not isinstance(self.metadata, Mapping):
            raise ValueError("metadata must be a mapping")
        object.__setattr__(self, "metadata", dict(self.metadata))
        if not isinstance(self.entry_sha256, str):
            raise ValueError("entry_sha256 must be a string")
        if not self.entry_sha256:
            object.__setattr__(self, "entry_sha256", self.compute_sha256())

    def canonical_payload(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "candidate_id": self.candidate_id,
            "payload_ref": self.payload_ref,
            "fitness": self.fitness,
            "descriptor": self.descriptor.to_dict(),
            "parent_id": self.parent_id,
            "generation": self.generation,
            "mutation_operator": self.mutation_operator,
            "timestamp_utc": self.timestamp_utc,
            "metadata": self.metadata,
        }

    def compute_sha256(self) -> str:
        return sha256_canonical_json(self.canonical_payload())

    def to_dict(self) -> dict[str, Any]:
        payload = self.canonical_payload()
        payload["entry_sha256"] = self.entry_sha256
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EliteEntry:
        if not isinstance(data, Mapping):
            raise ValueError(f"entry must be a mapping, got {type(data).__name__}")
        raw_sha = data.get("entry_sha256")
        provided_sha = raw_sha.strip() if isinstance(raw_sha, str) else ""
        entry = cls(
            candidate_id=str(data["candidate_id"]),
            payload_ref=str(data["payload_ref"]),
            fitness=data["fitness"],
            descriptor=BehavioralDescriptor.from_dict(data["descriptor"]),
            parent_id=data.get("parent_id"),
            generation=int(data.get("generation", 0)),
            mutation_operator=str(data.get("mutation_operator", "seed")),
            timestamp_utc=str(data.get("timestamp_utc", "")),
            metadata=dict(data.get("metadata") or {}),
            entry_sha256=provided_sha,
        )
        if provided_sha:
            expected = entry.compute_sha256()
            if not hmac.compare_digest(provided_sha, expected):
                raise ValueError(
                    f"EliteEntry entry_sha256 tamper detected for {entry.candidate_id!r}: "
                    f"expected {expected}, got {provided_sha}"
                )
        return entry


@dataclass(frozen=True)
class DisplacementEvent:
    """Audit record emitted whenever a candidate claims or displaces a niche cell."""

    cell: CellCoord
    new_candidate_id: str
    new_fitness: float
    previous_candidate_id: str | None
    previous_fitness: float | None
    reason: str
    timestamp_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "cell": list(self.cell),
            "new_candidate_id": self.new_candidate_id,
            "new_fitness": self.new_fitness,
            "previous_candidate_id": self.previous_candidate_id,
            "previous_fitness": self.previous_fitness,
            "reason": self.reason,
            "timestamp_utc": self.timestamp_utc,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DisplacementEvent:
        raw_cell = data["cell"]
        if not isinstance(raw_cell, Sequence) or len(raw_cell) != 4:
            raise ValueError(f"invalid cell in displacement event: {raw_cell!r}")
        cell: CellCoord = (
            int(raw_cell[0]),
            int(raw_cell[1]),
            int(raw_cell[2]),
            int(raw_cell[3]),
        )
        prev_fit = data.get("previous_fitness")
        return cls(
            cell=cell,
            new_candidate_id=str(data["new_candidate_id"]),
            new_fitness=float(data["new_fitness"]),
            previous_candidate_id=data.get("previous_candidate_id"),
            previous_fitness=float(prev_fit) if prev_fit is not None else None,
            reason=str(data.get("reason", "")),
            timestamp_utc=str(data.get("timestamp_utc", "")),
        )


@dataclass(frozen=True)
class InsertResult:
    """Result returned by :meth:`MapElitesArchive.insert`."""

    accepted: bool
    cell: CellCoord
    displaced_id: str | None = None
    event: DisplacementEvent | None = None


@dataclass(frozen=True)
class CoverageMetrics:
    """Quality-Diversity summary metrics for a MAP-Elites archive."""

    filled_cells: int
    total_cells: int
    coverage_ratio: float
    qd_score: float
    max_fitness: float | None
    mean_fitness: float | None
    niche_entropy: float
    per_axis_spread: dict[str, dict[str, float]]
    total_insertions: int
    total_displacements: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "filled_cells": self.filled_cells,
            "total_cells": self.total_cells,
            "coverage_ratio": self.coverage_ratio,
            "qd_score": self.qd_score,
            "max_fitness": self.max_fitness,
            "mean_fitness": self.mean_fitness,
            "niche_entropy": self.niche_entropy,
            "per_axis_spread": self.per_axis_spread,
            "total_insertions": self.total_insertions,
            "total_displacements": self.total_displacements,
        }


def _atomic_write_text_retry(target: Path, text: str, max_attempts: int = 5) -> Path:
    """Windows-safe UTF-8 atomic write with transient ``os.replace`` retry."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            tmp.write(text)
            tmp.flush()
            os.fsync(tmp.fileno())
        for attempt in range(max_attempts):
            try:
                os.replace(tmp_path, str(target))
                tmp_path = None
                return target
            except (PermissionError, OSError):
                if attempt + 1 >= max_attempts:
                    raise
                time.sleep(0.01 * (2**attempt))
        return target
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


class MapElitesArchive:
    """4D Quality-Diversity MAP-Elites stepping-stone archive."""

    def __init__(
        self,
        bins: int | Sequence[int] | Mapping[str, int] = (5, 5, 5, 5),
    ) -> None:
        self._bins: tuple[int, int, int, int] = _normalize_bins(bins)
        self._cells: dict[CellCoord, EliteEntry] = {}
        self._lineage_store: dict[str, EliteEntry] = {}
        self._selection_counts: dict[CellCoord, int] = {}
        self._displacements: list[DisplacementEvent] = []
        self._total_insertions: int = 0

    @property
    def bins(self) -> tuple[int, int, int, int]:
        return self._bins

    @property
    def total_cells(self) -> int:
        b0, b1, b2, b3 = self._bins
        return b0 * b1 * b2 * b3

    @property
    def cells(self) -> dict[CellCoord, EliteEntry]:
        return dict(self._cells)

    @property
    def displacements(self) -> list[DisplacementEvent]:
        return list(self._displacements)

    def __len__(self) -> int:
        return len(self._cells)

    def cell_for(self, descriptor: BehavioralDescriptor) -> CellCoord:
        return descriptor.to_cell_coord(self._bins)

    def get_cell(self, coord: CellCoord) -> EliteEntry | None:
        return self._cells.get(coord)

    def get_entry(self, candidate_id: str) -> EliteEntry | None:
        return self._lineage_store.get(candidate_id)

    def insert(self, entry: EliteEntry) -> InsertResult:
        """Insert a candidate into its 4D behavioral niche.

        Replaces an incumbent if the cell is empty, if ``entry.fitness`` is
        strictly greater than the incumbent's fitness, or on an exact fitness
        tie using a deterministic tie-break ``(generation, candidate_id)``.
        """
        if not isinstance(entry, EliteEntry):
            raise ValueError("entry must be an EliteEntry instance")

        coord = self.cell_for(entry.descriptor)
        incumbent = self._cells.get(coord)
        self._total_insertions += 1

        if incumbent is None:
            self._cells[coord] = entry
            self._lineage_store[entry.candidate_id] = entry
            self._selection_counts.setdefault(coord, 0)
            event = DisplacementEvent(
                cell=coord,
                new_candidate_id=entry.candidate_id,
                new_fitness=entry.fitness,
                previous_candidate_id=None,
                previous_fitness=None,
                reason="new_niche",
                timestamp_utc=utc_now_iso(),
            )
            self._displacements.append(event)
            return InsertResult(
                accepted=True, cell=coord, displaced_id=None, event=event
            )

        diff = entry.fitness - incumbent.fitness
        wins = False
        reason = ""
        if diff > _FITNESS_TIE_EPS:
            wins = True
            reason = "higher_fitness"
        elif abs(diff) <= _FITNESS_TIE_EPS:
            if (entry.generation, entry.candidate_id) > (
                incumbent.generation,
                incumbent.candidate_id,
            ):
                wins = True
                reason = "deterministic_tie_break"

        if not wins:
            return InsertResult(
                accepted=False, cell=coord, displaced_id=None, event=None
            )

        self._cells[coord] = entry
        self._lineage_store[entry.candidate_id] = entry
        self._selection_counts[coord] = 0
        event = DisplacementEvent(
            cell=coord,
            new_candidate_id=entry.candidate_id,
            new_fitness=entry.fitness,
            previous_candidate_id=incumbent.candidate_id,
            previous_fitness=incumbent.fitness,
            reason=reason,
            timestamp_utc=utc_now_iso(),
        )
        self._displacements.append(event)
        return InsertResult(
            accepted=True,
            cell=coord,
            displaced_id=incumbent.candidate_id,
            event=event,
        )

    def _local_density(self, coord: CellCoord) -> int:
        """Count occupied Manhattan-1 neighbors in 4D cell space."""
        neighbors = 0
        for axis in range(4):
            for delta in (-1, 1):
                nxt = list(coord)
                nxt[axis] += delta
                if 0 <= nxt[axis] < self._bins[axis]:
                    if (nxt[0], nxt[1], nxt[2], nxt[3]) in self._cells:
                        neighbors += 1
        return neighbors

    def sample_parents(
        self,
        k: int,
        *,
        strategy: str = "uniform",
        rng: random.Random | None = None,
        replace: bool = False,
    ) -> list[EliteEntry]:
        """Sample ``k`` parent elites using ``uniform``, ``curiosity``/``novelty``,
        or ``elite``/``fitness`` selection."""
        if isinstance(k, bool) or not isinstance(k, int) or k < 0:
            raise ValueError(f"k must be a non-negative int, got {k!r}")
        if strategy not in VALID_SAMPLING_STRATEGIES:
            raise ValueError(
                f"strategy must be one of {VALID_SAMPLING_STRATEGIES}, got {strategy!r}"
            )
        if k == 0 or not self._cells:
            return []

        rand = rng if rng is not None else random.Random()
        coords = sorted(self._cells.keys())
        entries = [self._cells[c] for c in coords]

        if strategy == "uniform":
            weights = [1.0] * len(coords)
        elif strategy in ("curiosity", "novelty"):
            weights = [
                1.0 / (1.0 + self._selection_counts.get(c, 0) + 0.5 * self._local_density(c))
                for c in coords
            ]
        else:  # "elite" or "fitness"
            min_fit = min(e.fitness for e in entries)
            shift = (-min_fit + 1e-3) if min_fit <= 0.0 else 0.0
            weights = [max(e.fitness + shift, 1e-6) for e in entries]

        selected_coords: list[CellCoord] = []
        if replace:
            chosen = rand.choices(coords, weights=weights, k=k)
            selected_coords.extend(chosen)
        else:
            count = min(k, len(coords))
            pool_coords = list(coords)
            pool_weights = list(weights)
            for _ in range(count):
                total_w = sum(pool_weights)
                if total_w <= 0.0:
                    idx = rand.randrange(len(pool_coords))
                else:
                    pick = rand.random() * total_w
                    acc = 0.0
                    idx = len(pool_coords) - 1
                    for i, w in enumerate(pool_weights):
                        acc += w
                        if pick <= acc:
                            idx = i
                            break
                selected_coords.append(pool_coords.pop(idx))
                pool_weights.pop(idx)

        for c in selected_coords:
            self._selection_counts[c] = self._selection_counts.get(c, 0) + 1

        return [self._cells[c] for c in selected_coords]

    def stepping_stone_path(self, entry_id: str) -> list[EliteEntry]:
        """Reconstruct full stepping-stone lineage chain from root to ``entry_id``."""
        if entry_id not in self._lineage_store:
            raise KeyError(f"unknown candidate_id: {entry_id!r}")

        chain: list[EliteEntry] = []
        visited: set[str] = set()
        current_id: str | None = entry_id
        while current_id is not None:
            if current_id in visited:
                break
            entry = self._lineage_store.get(current_id)
            if entry is None:
                break
            visited.add(current_id)
            chain.append(entry)
            current_id = entry.parent_id
        chain.reverse()
        return chain

    def cell_digest(self) -> str:
        """Identify the current winners, excluding bookkeeping and rejected attempts."""
        return sha256_canonical_json({
            _coord_to_key(coord): entry.entry_sha256 for coord, entry in self._cells.items()
        })

    def top_elites(self, limit: int | None = None) -> list[EliteEntry]:
        """Return occupied-cell elites sorted by descending fitness."""
        ordered = sorted(
            self._cells.values(),
            key=lambda e: (-e.fitness, -e.generation, e.candidate_id),
        )
        if limit is not None:
            if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
                raise ValueError(f"limit must be None or a non-negative int, got {limit!r}")
            return ordered[:limit]
        return ordered

    def coverage_metrics(self) -> CoverageMetrics:
        """Compute QD-score, coverage ratio, niche entropy, and per-axis spread."""
        filled = len(self._cells)
        total = self.total_cells
        coverage_ratio = filled / total if total > 0 else 0.0

        if filled == 0:
            per_axis_empty = {
                axis: {
                    "min": 0.0,
                    "max": 0.0,
                    "span": 0.0,
                    "unique_bins": 0.0,
                    "bin_coverage": 0.0,
                }
                for axis in DESCRIPTOR_AXES
            }
            return CoverageMetrics(
                filled_cells=0,
                total_cells=total,
                coverage_ratio=0.0,
                qd_score=0.0,
                max_fitness=None,
                mean_fitness=None,
                niche_entropy=0.0,
                per_axis_spread=per_axis_empty,
                total_insertions=self._total_insertions,
                total_displacements=len(self._displacements),
            )

        entries = list(self._cells.values())
        fitnesses = [e.fitness for e in entries]
        qd_score = sum(fitnesses)
        max_fitness = max(fitnesses)
        mean_fitness = qd_score / filled

        per_axis_spread: dict[str, dict[str, float]] = {}
        axis_entropies: list[float] = []
        for idx, axis in enumerate(DESCRIPTOR_AXES):
            vals = [e.descriptor.as_tuple()[idx] for e in entries]
            bin_counts: dict[int, int] = {}
            for coord in self._cells:
                b = coord[idx]
                bin_counts[b] = bin_counts.get(b, 0) + 1
            n_bins = self._bins[idx]
            min_v = min(vals)
            max_v = max(vals)
            per_axis_spread[axis] = {
                "min": min_v,
                "max": max_v,
                "span": max_v - min_v,
                "unique_bins": float(len(bin_counts)),
                "bin_coverage": len(bin_counts) / n_bins,
            }
            if n_bins > 1 and filled > 1:
                h = -sum(
                    (c / filled) * math.log(c / filled)
                    for c in bin_counts.values()
                    if c > 0
                )
                axis_entropies.append(h / math.log(n_bins))
            else:
                axis_entropies.append(0.0)

        niche_entropy = sum(axis_entropies) / len(axis_entropies)

        return CoverageMetrics(
            filled_cells=filled,
            total_cells=total,
            coverage_ratio=coverage_ratio,
            qd_score=qd_score,
            max_fitness=max_fitness,
            mean_fitness=mean_fitness,
            niche_entropy=niche_entropy,
            per_axis_spread=per_axis_spread,
            total_insertions=self._total_insertions,
            total_displacements=len(self._displacements),
        )

    def export_pareto_bridge(
        self,
        *,
        limit: int | None = None,
        artifact_kind: str = "prompt_cell",
        status: str = "archived_frontier",
    ) -> list[ParetoArchiveNode]:
        """Export top diverse elites as ``ParetoArchiveNode`` instances compatible
        with ``fractalpus.arena.pareto_archive``."""
        if artifact_kind not in VALID_ARTIFACT_KINDS:
            raise ValueError(
                f"artifact_kind must be one of {VALID_ARTIFACT_KINDS}, got {artifact_kind!r}"
            )
        if status not in VALID_ARCHIVE_STATUSES:
            raise ValueError(
                f"status must be one of {VALID_ARCHIVE_STATUSES}, got {status!r}"
            )

        selected = self.top_elites(limit=limit)
        nodes: list[ParetoArchiveNode] = []
        for rank, entry in enumerate(selected):
            desc = entry.descriptor
            coord = self.cell_for(desc)
            metrics = ParetoMetrics(
                holdout_pass_rate=_clamp01(entry.fitness),
                median_latency_ms=round((1.0 - desc.speed) * 1000.0, 4),
                est_cost_usd=round(1.0 - desc.cost, 6),
                anti_fossilization_score=_clamp01(
                    0.5 * (desc.simplicity + desc.generality)
                ),
            )
            meta = dict(entry.metadata)
            meta["map_elites"] = {
                "cell": list(coord),
                "bins": list(self._bins),
                "fitness": entry.fitness,
                "descriptor": desc.to_dict(),
                "mutation_operator": entry.mutation_operator,
            }
            nodes.append(
                ParetoArchiveNode(
                    candidate_id=entry.candidate_id,
                    parent_id=entry.parent_id,
                    artifact_kind=artifact_kind,
                    target_path=entry.payload_ref,
                    patch_sha256=entry.entry_sha256,
                    metrics=metrics,
                    pareto_rank=rank,
                    status=status,
                    jev_call_id=entry.metadata.get("jev_call_id")
                    if isinstance(entry.metadata.get("jev_call_id"), str)
                    else None,
                    timestamp_utc=entry.timestamp_utc,
                    rationale=f"MAP-Elites niche {coord} via {entry.mutation_operator}",
                    generation=entry.generation,
                    children_count=0,
                    metadata=meta,
                )
            )
        return nodes

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "bins": list(self._bins),
            "total_insertions": self._total_insertions,
            "cells": {
                _coord_to_key(coord): entry.to_dict()
                for coord, entry in sorted(self._cells.items())
            },
            "lineage_store": {
                cid: entry.to_dict()
                for cid, entry in sorted(self._lineage_store.items())
            },
            "selection_counts": {
                _coord_to_key(coord): count
                for coord, count in sorted(self._selection_counts.items())
            },
            "displacements": [ev.to_dict() for ev in self._displacements],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> MapElitesArchive:
        if not isinstance(data, Mapping):
            raise ValueError(
                f"archive snapshot must be a mapping, got {type(data).__name__}"
            )
        archive = cls(bins=data.get("bins", (5, 5, 5, 5)))
        archive._total_insertions = int(data.get("total_insertions", 0))

        raw_lineage = data.get("lineage_store") or {}
        if isinstance(raw_lineage, Mapping):
            for cid, raw_entry in raw_lineage.items():
                entry = EliteEntry.from_dict(raw_entry)
                archive._lineage_store[str(cid)] = entry

        raw_cells = data.get("cells") or {}
        if isinstance(raw_cells, Mapping):
            for key, raw_entry in raw_cells.items():
                coord = _key_to_coord(str(key))
                entry = EliteEntry.from_dict(raw_entry)
                archive._cells[coord] = entry
                archive._lineage_store.setdefault(entry.candidate_id, entry)

        raw_counts = data.get("selection_counts") or {}
        if isinstance(raw_counts, Mapping):
            for key, count in raw_counts.items():
                archive._selection_counts[_key_to_coord(str(key))] = int(count)

        raw_displacements = data.get("displacements") or []
        if isinstance(raw_displacements, Sequence):
            archive._displacements = [
                DisplacementEvent.from_dict(ev) for ev in raw_displacements
            ]

        return archive

    def save(self, path: str | Path) -> Path:
        """Atomically persist the archive to a ``.json`` or ``.jsonl`` file."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        lock_path = target.with_suffix(target.suffix + ".lock")
        with file_lock(lock_path):
            if target.suffix.lower() == ".jsonl":
                lines: list[str] = [
                    json.dumps(
                        {
                            "record_type": "header",
                            "schema_version": SCHEMA_VERSION,
                            "bins": list(self._bins),
                            "total_insertions": self._total_insertions,
                            "selection_counts": {
                                _coord_to_key(c): n
                                for c, n in sorted(self._selection_counts.items())
                            },
                        },
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                ]
                for cid, entry in sorted(self._lineage_store.items()):
                    lines.append(
                        json.dumps(
                            {
                                "record_type": "lineage",
                                "candidate_id": cid,
                                "entry": entry.to_dict(),
                            },
                            sort_keys=True,
                            separators=(",", ":"),
                        )
                    )
                for coord, entry in sorted(self._cells.items()):
                    lines.append(
                        json.dumps(
                            {
                                "record_type": "cell",
                                "cell": list(coord),
                                "entry": entry.to_dict(),
                            },
                            sort_keys=True,
                            separators=(",", ":"),
                        )
                    )
                for ev in self._displacements:
                    lines.append(
                        json.dumps(
                            {
                                "record_type": "displacement",
                                "event": ev.to_dict(),
                            },
                            sort_keys=True,
                            separators=(",", ":"),
                        )
                    )
                _atomic_write_text_retry(target, "\n".join(lines) + "\n")
            else:
                payload = json.dumps(self.to_dict(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"
                _atomic_write_text_retry(target, payload)
        return target

    @classmethod
    def load(cls, path: str | Path) -> MapElitesArchive:
        """Load a previously saved ``.json`` or ``.jsonl`` archive."""
        target = Path(path)
        if not target.exists():
            raise FileNotFoundError(f"MAP-Elites archive not found: {target}")

        if target.suffix.lower() == ".jsonl":
            records = read_jsonl_safe(target)
            bins: Any = (5, 5, 5, 5)
            total_insertions = 0
            selection_counts: dict[str, int] = {}
            cells: dict[str, Any] = {}
            lineage_store: dict[str, Any] = {}
            displacements: list[dict[str, Any]] = []
            for rec in records:
                rtype = rec.get("record_type")
                if rtype == "header":
                    bins = rec.get("bins", bins)
                    total_insertions = int(rec.get("total_insertions", 0))
                    raw_sc = rec.get("selection_counts") or {}
                    if isinstance(raw_sc, Mapping):
                        selection_counts = {str(k): int(v) for k, v in raw_sc.items()}
                elif rtype == "lineage":
                    lineage_store[str(rec["candidate_id"])] = rec["entry"]
                elif rtype == "cell":
                    raw_c = rec["cell"]
                    key = _coord_to_key(
                        (int(raw_c[0]), int(raw_c[1]), int(raw_c[2]), int(raw_c[3]))
                    )
                    cells[key] = rec["entry"]
                elif rtype == "displacement":
                    displacements.append(rec["event"])
            return cls.from_dict(
                {
                    "schema_version": SCHEMA_VERSION,
                    "bins": bins,
                    "total_insertions": total_insertions,
                    "cells": cells,
                    "lineage_store": lineage_store,
                    "selection_counts": selection_counts,
                    "displacements": displacements,
                }
            )

        raw = json.loads(target.read_text(encoding="utf-8"))
        return cls.from_dict(raw)


DEFAULT_ARCHIVE_PATH = Path(".ops") / "map_elites_archive.json"


def initialize_archive(
    repo_root: Path | str, *, execution_id: str = "", emit_ledger: bool = True,
) -> MapElitesArchive:
    """Open the session archive, creating and verifying it only on first use."""
    from fractalpus.map_elites.runtime import DecisionReceipt

    root = Path(repo_root)
    path = root / DEFAULT_ARCHIVE_PATH
    decision = DecisionReceipt(
        root, "map_elites", surface="session_start", event="map_elites_archive_initialized",
        consumer="fractalpus.map_elites.runtime.update_archive_from_outcomes",
        execution_id=execution_id, emit_ledger=emit_ledger,
    )
    with file_lock(path.with_suffix(".init")):
        if path.exists():
            return MapElitesArchive.load(path)
        MapElitesArchive().save(path)
        archive = MapElitesArchive.load(path)
        decision.verify_change(None, archive.cell_digest())
        return archive


def _load_or_empty(archive_path: Path) -> MapElitesArchive:
    if archive_path.is_file():
        return MapElitesArchive.load(archive_path)
    return MapElitesArchive()


def build_cli_parser(
    parser: argparse.ArgumentParser | None = None,
) -> argparse.ArgumentParser:
    """Build CLI argument parser for ``map-elites`` (stats, top, lineage)."""
    p = parser or argparse.ArgumentParser(
        prog="map-elites",
        description="Inspect Quality-Diversity MAP-Elites stepping-stone archives",
    )
    p.add_argument(
        "--archive-path",
        default=str(DEFAULT_ARCHIVE_PATH),
        help="Path to MAP-Elites archive (.json or .jsonl)",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output",
    )
    sub = p.add_subparsers(dest="map_elites_action", required=True)
    sub.add_parser("stats", help="Show coverage, QD-score, and entropy")
    p_top = sub.add_parser("top", help="List top-fitness elites across niches")
    p_top.add_argument("--limit", type=int)
    p_lin = sub.add_parser("lineage", help="Reconstruct stepping-stone lineage")
    p_lin.add_argument("entry_id", help="Candidate ID to trace back to root")
    return p


def run_cli(argv: Sequence[str] | None = None) -> int:
    """Execute the MAP-Elites CLI (``stats``, ``top``, ``lineage``)."""
    args = build_cli_parser().parse_args(list(argv) if argv is not None else None)
    archive_path = Path(args.archive_path).expanduser()
    archive = _load_or_empty(archive_path)

    if args.map_elites_action == "stats":
        metrics = archive.coverage_metrics()
        if args.json:
            payload = metrics.to_dict()
            payload["archive_path"] = str(archive_path)
            payload["bins"] = list(archive.bins)
            print(json.dumps(payload, indent=2))
            return 0
        print(f"MAP-Elites Archive: {archive_path}")
        print(
            f"  Coverage: {metrics.filled_cells}/{metrics.total_cells} "
            f"({metrics.coverage_ratio:.1%}), QD-Score: {metrics.qd_score:.4f}"
        )
        return 0

    if args.map_elites_action == "top":
        elites = archive.top_elites(limit=args.limit)
        if args.json:
            print(
                json.dumps(
                    {
                        "archive_path": str(archive_path),
                        "count": len(elites),
                        "elites": [e.to_dict() for e in elites],
                    },
                    indent=2,
                )
            )
            return 0
        for idx, entry in enumerate(elites, start=1):
            print(f"{idx}. {entry.candidate_id} fitness={entry.fitness:.4f}")
        return 0

    try:
        chain = archive.stepping_stone_path(args.entry_id)
    except KeyError:
        if args.json:
            print(
                json.dumps(
                    {
                        "archive_path": str(archive_path),
                        "entry_id": args.entry_id,
                        "error": "not_found",
                    },
                    indent=2,
                )
            )
        else:
            print(f"Entry not found in archive: {args.entry_id}")
        return 1

    if args.json:
        print(
            json.dumps(
                {
                    "archive_path": str(archive_path),
                    "entry_id": args.entry_id,
                    "depth": len(chain),
                    "lineage": [e.to_dict() for e in chain],
                },
                indent=2,
            )
        )
        return 0
    for entry in chain:
        print(f"{entry.candidate_id} (gen={entry.generation}, fitness={entry.fitness:.4f})")
    return 0


__all__ = [
    "BehavioralDescriptor",
    "CellCoord",
    "CoverageMetrics",
    "DEFAULT_ARCHIVE_PATH",
    "DESCRIPTOR_AXES",
    "DisplacementEvent",
    "EliteEntry",
    "InsertResult",
    "MapElitesArchive",
    "SCHEMA_VERSION",
    "VALID_SAMPLING_STRATEGIES",
    "build_cli_parser",
    "initialize_archive",
    "run_cli",
]

