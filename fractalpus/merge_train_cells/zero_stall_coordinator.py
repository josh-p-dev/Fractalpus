"""Zero-Stall Multi-Train Speculative Merge Coordinator (pure Python stdlib).

Partitions candidate PRs into disjoint parallel merge trains across waves so that:
- Non-green PRs (red, pending, conflicting, unknown) are deferred and never stall green PRs.
- Disjoint green PRs execute in parallel in wave 0 across Alpha, Beta, Gamma, Train-4, ...
  with dynamic scaling and zero invented caps.
- Overlapping green PRs are serialized into subsequent waves (wave_index >= 1) with explicit
  overlap and blocking-PR provenance.
"""
from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

__all__ = [
    "DEFAULT_TRAIN_NAMES",
    "CandidatePR",
    "TrainAssignment",
    "ZeroStallPlan",
    "ZeroStallReceipt",
    "build_zero_stall_receipt",
    "plan_zero_stall_trains",
    "plan_zero_stall_with_healing",
]

DEFAULT_TRAIN_NAMES: tuple[str, ...] = ("Alpha", "Beta", "Gamma")


def _norm_rel(path: str) -> str:
    norm = path.strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm.lstrip("/")


def _train_name_for_index(index: int, base_names: Sequence[str]) -> str:
    if index < len(base_names):
        return base_names[index]
    return f"Train-{index + 1}"


@dataclass
class CandidatePR:
    """Candidate pull request considered by the zero-stall coordinator."""

    pr_ref: str
    touched_files: list[str]
    ci_state: str
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TrainAssignment:
    """A single merge train scheduled within a wave."""

    train_name: str
    pr_refs: list[str]
    touched_files: list[str]
    wave_index: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ZeroStallPlan:
    """Deterministic multi-train, multi-wave execution plan."""

    trains: list[TrainAssignment] = field(default_factory=list)
    streamable_prs: list[str] = field(default_factory=list)
    deferred_prs: list[dict[str, Any]] = field(default_factory=list)
    serialized_prs: list[dict[str, Any]] = field(default_factory=list)
    merge_order: list[str] = field(default_factory=list)
    total_candidates: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ZeroStallReceipt:
    """Outcome receipt for a zero-stall multi-train execution."""

    ok: bool
    plan: ZeroStallPlan
    merged_trains: list[str] = field(default_factory=list)
    quarantined_prs: list[str] = field(default_factory=list)
    bypassed_prs: list[str] = field(default_factory=list)
    duration_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def plan_zero_stall_trains(
    candidates: Sequence[CandidatePR],
    train_names: Sequence[str] | None = None,
) -> ZeroStallPlan:
    """Partition candidate PRs into non-blocking parallel trains and serialized waves."""
    base_names = tuple(train_names) if train_names else DEFAULT_TRAIN_NAMES
    deferred_prs: list[dict[str, Any]] = []
    green_candidates: list[tuple[CandidatePR, set[str]]] = []

    for cand in candidates:
        state = (cand.ci_state or "unknown").strip().lower()
        if state != "green":
            reason = cand.reason.strip() if cand.reason else f"ci_state={state}"
            deferred_prs.append(
                {
                    "pr_ref": cand.pr_ref,
                    "ci_state": state,
                    "reason": reason,
                }
            )
            continue
        norm_files = {_norm_rel(p) for p in cand.touched_files if p and p.strip()}
        green_candidates.append((cand, norm_files))

    # Each wave maps normalized file path -> first PR ref that claimed it in that wave.
    wave_claims: list[dict[str, str]] = []
    wave_trains: list[list[TrainAssignment]] = []
    serialized_prs: list[dict[str, Any]] = []
    streamable_prs: list[str] = []
    for next_train_idx, (cand, norm_files) in enumerate(green_candidates):
        streamable_prs.append(cand.pr_ref)
        placed_wave: int | None = None
        first_blocking_pr = ""
        first_overlap: list[str] = []

        for wave_idx, claimed in enumerate(wave_claims):
            overlap = sorted(norm_files & claimed.keys())
            if not overlap:
                placed_wave = wave_idx
                break
            if wave_idx == 0:
                first_overlap = overlap
                first_blocking_pr = claimed[overlap[0]]

        if placed_wave is None:
            placed_wave = len(wave_claims)
            wave_claims.append({})
            wave_trains.append([])

        for path in sorted(norm_files):
            wave_claims[placed_wave][path] = cand.pr_ref

        train_name = _train_name_for_index(next_train_idx, base_names)
        wave_trains[placed_wave].append(
            TrainAssignment(
                train_name=train_name,
                pr_refs=[cand.pr_ref],
                touched_files=sorted(norm_files),
                wave_index=placed_wave,
            )
        )

        if placed_wave >= 1:
            serialized_prs.append(
                {
                    "pr_ref": cand.pr_ref,
                    "wave_index": placed_wave,
                    "blocking_pr": first_blocking_pr,
                    "overlapping_files": first_overlap,
                }
            )

    trains: list[TrainAssignment] = []
    merge_order: list[str] = []
    for wave_group in wave_trains:
        for train in wave_group:
            trains.append(train)
            merge_order.extend(train.pr_refs)

    return ZeroStallPlan(
        trains=trains,
        streamable_prs=streamable_prs,
        deferred_prs=deferred_prs,
        serialized_prs=serialized_prs,
        merge_order=merge_order,
        total_candidates=len(candidates),
    )


def build_zero_stall_receipt(
    plan: ZeroStallPlan,
    *,
    train_results: Mapping[str, Any] | None = None,
    duration_ms: int = 0,
) -> ZeroStallReceipt:
    """Build a ZeroStallReceipt from a plan and optional per-train gate results."""
    bypassed_prs = [entry["pr_ref"] for entry in plan.deferred_prs]
    merged_trains: list[str] = []
    quarantined_prs: list[str] = []
    all_ok = True

    if train_results is None:
        merged_trains = [t.train_name for t in plan.trains]
    else:
        for train in plan.trains:
            raw = train_results.get(train.train_name)
            if raw is None:
                continue
            if isinstance(raw, Mapping):
                ok = bool(raw.get("ok", False))
                q_prs = list(raw.get("quarantined_prs") or ())
            elif hasattr(raw, "ok"):
                ok = bool(raw.ok)
                q_prs = list(getattr(raw, "quarantined_prs", ()) or ())
            else:
                ok = bool(raw)
                q_prs = []

            if ok:
                merged_trains.append(train.train_name)
            else:
                all_ok = False
                if q_prs:
                    quarantined_prs.extend(q_prs)
                else:
                    quarantined_prs.extend(train.pr_refs)

    quarantined_unique = list(dict.fromkeys(quarantined_prs))
    return ZeroStallReceipt(
        ok=all_ok and len(quarantined_unique) == 0,
        plan=plan,
        merged_trains=merged_trains,
        quarantined_prs=quarantined_unique,
        bypassed_prs=bypassed_prs,
        duration_ms=max(0, int(duration_ms)),
    )


def plan_zero_stall_with_healing(
    candidates: Sequence[CandidatePR],
    train_names: Sequence[str] | None = None,
    *,
    hotfile_patterns: Sequence[str] | None = None,
    output_path: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Plan zero-stall trains and attach a deterministic conflict healing plan."""
    from fractalpus.merge_train_cells.conflict_auto_healer import (
        apply_healing_to_plan,
        plan_conflict_healing,
    )

    plan = plan_zero_stall_trains(candidates, train_names=train_names)
    healing_plan = plan_conflict_healing(
        candidates,
        base_plan=plan,
        train_names=train_names,
        hotfile_patterns=hotfile_patterns,
    )
    return apply_healing_to_plan(plan, healing_plan, output_path=output_path)
