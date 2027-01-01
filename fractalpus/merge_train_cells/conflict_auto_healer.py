"""Automated merge-conflict classification and healing planner (pure Python stdlib).

Classifies candidate PRs alongside a ZeroStallPlan without stalling green disjoint
trains and emits deterministic healing actions plus optional atomic JSON persistence.
"""

from __future__ import annotations

import fnmatch
import json
import os
import tempfile
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.merge_train_cells.zero_stall_coordinator import (
    DEFAULT_TRAIN_NAMES,
    CandidatePR,
    ZeroStallPlan,
    plan_zero_stall_trains,
)

__all__ = [
    "DEFAULT_HOTFILE_PATTERNS",
    "ConflictHealingPlan",
    "HealingAction",
    "apply_healing_to_plan",
    "plan_conflict_healing",
]

DEFAULT_HOTFILE_PATTERNS: tuple[str, ...] = (
    ".github/workflows/*",
    "pyproject.toml",
    "__init__.py",
    "*/__init__.py",
    "manifest*",
    "*/manifest*",
    "*registry*",
    "AGENTS.md",
)

_BASENAME_HOTFILE_PATTERNS: tuple[str, ...] = (
    "__init__.py",
    "manifest*",
    "*registry*",
    "pyproject.toml",
    "AGENTS.md",
)

_RED_CI_STATES: frozenset[str] = frozenset({"red", "failed", "error"})
_REBASE_CI_STATES: frozenset[str] = frozenset({"conflicting", "conflict", "stale", "behind"})


def _norm_rel(path: str) -> str:
    norm = path.strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm.lstrip("/")


def _is_hotfile(rel_path: str, patterns: Sequence[str], *, check_default_basenames: bool) -> bool:
    norm = _norm_rel(rel_path)
    basename = norm.rsplit("/", 1)[-1]
    for pattern in patterns:
        if fnmatch.fnmatch(norm, pattern):
            return True
        if "/" not in pattern and fnmatch.fnmatch(basename, pattern):
            return True
    if check_default_basenames:
        for base_pat in _BASENAME_HOTFILE_PATTERNS:
            if fnmatch.fnmatch(basename, base_pat):
                return True
    return False


def _unique_preserve_order(items: Sequence[str]) -> list[str]:
    return list(dict.fromkeys(items))


@dataclass
class HealingAction:
    """Deterministic healing action for a single candidate PR."""

    pr_ref: str
    classification: str
    recommended_action: str
    target_train: str
    target_wave: int
    blocking_prs: list[str] = field(default_factory=list)
    overlapping_files: list[str] = field(default_factory=list)
    steps: list[str] = field(default_factory=list)
    rationale: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ConflictHealingPlan:
    """Aggregate healing plan across all evaluated candidate PRs."""

    actions: list[HealingAction] = field(default_factory=list)
    unstalled_green_prs: list[str] = field(default_factory=list)
    quarantined_prs: list[str] = field(default_factory=list)
    escalated_prs: list[str] = field(default_factory=list)
    auto_rebase_prs: list[str] = field(default_factory=list)
    serialized_prs: list[str] = field(default_factory=list)
    verification_tier: str = "unit_verified"
    total_evaluated: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def plan_conflict_healing(
    candidates: Sequence[CandidatePR],
    *,
    base_plan: ZeroStallPlan | None = None,
    train_names: Sequence[str] | None = None,
    hotfile_patterns: Sequence[str] | None = None,
) -> ConflictHealingPlan:
    """Classify candidate PRs and produce a deterministic ConflictHealingPlan."""
    names = tuple(train_names) if train_names else DEFAULT_TRAIN_NAMES
    plan = (
        base_plan
        if base_plan is not None
        else plan_zero_stall_trains(candidates, train_names=names)
    )
    use_default_patterns = hotfile_patterns is None
    patterns = tuple(hotfile_patterns) if hotfile_patterns is not None else DEFAULT_HOTFILE_PATTERNS

    # Map PR ref -> (train_name, wave_index) from the base plan.
    train_by_pr: dict[str, tuple[str, int]] = {}
    green_file_owners: dict[str, list[str]] = {}
    max_green_wave = 0
    for train in plan.trains:
        max_green_wave = max(max_green_wave, train.wave_index)
        for pr_ref in train.pr_refs:
            train_by_pr[pr_ref] = (train.train_name, train.wave_index)
        for rel_path in train.touched_files:
            norm = _norm_rel(rel_path)
            owners = green_file_owners.setdefault(norm, [])
            for pr_ref in train.pr_refs:
                if pr_ref not in owners:
                    owners.append(pr_ref)

    serialized_by_pr: dict[str, dict[str, Any]] = {
        entry["pr_ref"]: entry for entry in plan.serialized_prs
    }

    actions: list[HealingAction] = []
    unstalled_green_prs: list[str] = []
    quarantined_prs: list[str] = []
    escalated_prs: list[str] = []
    auto_rebase_prs: list[str] = []
    serialized_prs: list[str] = []

    for cand in candidates:
        state = (cand.ci_state or "unknown").strip().lower()
        norm_files = sorted({_norm_rel(p) for p in cand.touched_files if p and p.strip()})

        # Compute overlaps against active green PRs other than self.
        overlap_files: list[str] = []
        blocking_prs: list[str] = []
        for path in norm_files:
            other_owners = [owner for owner in green_file_owners.get(path, ()) if owner != cand.pr_ref]
            if other_owners:
                overlap_files.append(path)
                blocking_prs.extend(other_owners)
        blocking_unique = _unique_preserve_order(blocking_prs)
        hotfile_overlaps = [
            path
            for path in overlap_files
            if _is_hotfile(path, patterns, check_default_basenames=use_default_patterns)
        ]

        assigned_train, assigned_wave = train_by_pr.get(cand.pr_ref, ("", 0))

        if state in _RED_CI_STATES:
            quarantined_prs.append(cand.pr_ref)
            actions.append(
                HealingAction(
                    pr_ref=cand.pr_ref,
                    classification="red_ci_quarantine",
                    recommended_action="quarantine_and_fix_ci",
                    target_train="",
                    target_wave=assigned_wave,
                    blocking_prs=blocking_unique,
                    overlapping_files=overlap_files,
                    steps=[
                        f"Quarantine {cand.pr_ref} from active green merge trains.",
                        "Inspect failing CI logs and push a targeted fix.",
                        "Re-enter the zero-stall coordinator once ci_state is green.",
                    ],
                    rationale=cand.reason.strip() if cand.reason else f"ci_state={state}",
                )
            )
            continue

        if state == "green":
            ser_entry = serialized_by_pr.get(cand.pr_ref)
            if hotfile_overlaps:
                target_wave = max(1, ser_entry["wave_index"] if ser_entry else assigned_wave)
                escalated_prs.append(cand.pr_ref)
                actions.append(
                    HealingAction(
                        pr_ref=cand.pr_ref,
                        classification="shared_registry_hotfile",
                        recommended_action="serialize_after_owner_review",
                        target_train=assigned_train,
                        target_wave=target_wave,
                        blocking_prs=blocking_unique,
                        overlapping_files=hotfile_overlaps,
                        steps=[
                            f"Serialize {cand.pr_ref} into wave {target_wave} behind {', '.join(blocking_unique)}.",
                            f"Require hotfile review for: {', '.join(hotfile_overlaps)}.",
                            "Rebase onto updated base branch before merging.",
                        ],
                        rationale=f"Overlaps shared hotfile(s): {', '.join(hotfile_overlaps)}",
                    )
                )
            elif ser_entry is not None:
                target_wave = max(1, int(ser_entry["wave_index"]))
                ser_blockers = _unique_preserve_order(
                    [ser_entry["blocking_pr"], *blocking_unique]
                )
                ser_overlaps = sorted(
                    set(ser_entry.get("overlapping_files", ())) | set(overlap_files)
                )
                serialized_prs.append(cand.pr_ref)
                actions.append(
                    HealingAction(
                        pr_ref=cand.pr_ref,
                        classification="overlapping_serialize",
                        recommended_action="serialize_in_followup_wave",
                        target_train=assigned_train,
                        target_wave=target_wave,
                        blocking_prs=ser_blockers,
                        overlapping_files=ser_overlaps,
                        steps=[
                            f"Keep blocking PR(s) ({', '.join(ser_blockers)}) unstalled in earlier wave.",
                            f"Schedule {cand.pr_ref} in wave {target_wave} on train {assigned_train}.",
                            "Rebase automatically after blocking PR merges.",
                        ],
                        rationale=(
                            f"Overlaps {', '.join(ser_overlaps)} with "
                            f"{', '.join(ser_blockers)}"
                        ),
                    )
                )
            else:
                unstalled_green_prs.append(cand.pr_ref)
            continue

        if state in _REBASE_CI_STATES:
            if hotfile_overlaps:
                target_wave = max(1, max_green_wave + 1)
                escalated_prs.append(cand.pr_ref)
                actions.append(
                    HealingAction(
                        pr_ref=cand.pr_ref,
                        classification="shared_registry_hotfile",
                        recommended_action="escalate_hotfile_rebase",
                        target_train="",
                        target_wave=target_wave,
                        blocking_prs=blocking_unique,
                        overlapping_files=hotfile_overlaps,
                        steps=[
                            f"Hold {cand.pr_ref} from auto-rebase due to shared hotfile overlap.",
                            f"Coordinate changes for: {', '.join(hotfile_overlaps)}.",
                            "Rebase after blocking PR(s) merge and re-verify CI.",
                        ],
                        rationale=f"ci_state={state} with hotfile overlap: {', '.join(hotfile_overlaps)}",
                    )
                )
            elif not overlap_files:
                auto_rebase_prs.append(cand.pr_ref)
                actions.append(
                    HealingAction(
                        pr_ref=cand.pr_ref,
                        classification="disjoint_auto_rebase",
                        recommended_action="auto_rebase_and_requeue",
                        target_train="",
                        target_wave=0,
                        blocking_prs=[],
                        overlapping_files=[],
                        steps=[
                            f"Auto-rebase {cand.pr_ref} onto latest base branch (disjoint from active green trains).",
                            "Re-run CI checks on the rebased head.",
                            "Re-queue into wave 0 once ci_state returns to green.",
                        ],
                        rationale=cand.reason.strip() if cand.reason else f"ci_state={state}, disjoint files",
                    )
                )
            elif len(blocking_unique) > 1:
                target_wave = max(1, max_green_wave + 1)
                escalated_prs.append(cand.pr_ref)
                actions.append(
                    HealingAction(
                        pr_ref=cand.pr_ref,
                        classification="manual_escalation",
                        recommended_action="escalate_multi_blocker_conflict",
                        target_train="",
                        target_wave=target_wave,
                        blocking_prs=blocking_unique,
                        overlapping_files=overlap_files,
                        steps=[
                            f"Escalate {cand.pr_ref}: blocked by multiple active PRs ({', '.join(blocking_unique)}).",
                            "Wait for blocking PRs to land or assign an owner to resolve conflicts.",
                            "Re-run CI after manual conflict resolution.",
                        ],
                        rationale=f"ci_state={state} with {len(blocking_unique)} blocking PRs",
                    )
                )
            else:
                target_wave = max(1, max_green_wave + 1)
                serialized_prs.append(cand.pr_ref)
                actions.append(
                    HealingAction(
                        pr_ref=cand.pr_ref,
                        classification="overlapping_serialize",
                        recommended_action="serialize_after_blocking_pr",
                        target_train="",
                        target_wave=target_wave,
                        blocking_prs=blocking_unique,
                        overlapping_files=overlap_files,
                        steps=[
                            f"Wait for {blocking_unique[0]} to merge without stalling wave 0.",
                            f"Rebase {cand.pr_ref} onto updated base in wave {target_wave}.",
                            "Re-run CI and merge once green.",
                        ],
                        rationale=f"ci_state={state}, overlaps {blocking_unique[0]}",
                    )
                )
            continue

        # Ambiguous / unknown / pending state.
        if hotfile_overlaps:
            escalated_prs.append(cand.pr_ref)
            actions.append(
                HealingAction(
                    pr_ref=cand.pr_ref,
                    classification="shared_registry_hotfile",
                    recommended_action="escalate_hotfile_unknown_state",
                    target_train="",
                    target_wave=max(1, max_green_wave + 1),
                    blocking_prs=blocking_unique,
                    overlapping_files=hotfile_overlaps,
                    steps=[
                        f"Hold {cand.pr_ref} (ci_state={state}) due to shared hotfile overlap.",
                        f"Verify status and coordinate hotfile review for: {', '.join(hotfile_overlaps)}.",
                    ],
                    rationale=f"ci_state={state} with hotfile overlap",
                )
            )
        else:
            escalated_prs.append(cand.pr_ref)
            actions.append(
                HealingAction(
                    pr_ref=cand.pr_ref,
                    classification="manual_escalation",
                    recommended_action="manual_triage",
                    target_train="",
                    target_wave=max(1, max_green_wave + 1),
                    blocking_prs=blocking_unique,
                    overlapping_files=overlap_files,
                    steps=[
                        f"Triage {cand.pr_ref}: ambiguous ci_state={state}.",
                        "Confirm CI checks have completed before re-queuing.",
                    ],
                    rationale=cand.reason.strip() if cand.reason else f"ambiguous ci_state={state}",
                )
            )

    return ConflictHealingPlan(
        actions=actions,
        unstalled_green_prs=unstalled_green_prs,
        quarantined_prs=quarantined_prs,
        escalated_prs=escalated_prs,
        auto_rebase_prs=auto_rebase_prs,
        serialized_prs=serialized_prs,
        verification_tier="unit_verified",
        total_evaluated=len(candidates),
    )


def _write_json_atomic(target: Path, payload: dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent),
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_name, target)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def apply_healing_to_plan(
    plan: ZeroStallPlan,
    healing_plan: ConflictHealingPlan,
    *,
    output_path: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Merge a ZeroStallPlan and ConflictHealingPlan into a deterministic report."""
    report: dict[str, Any] = {
        "plan": plan.to_dict(),
        "healing_plan": healing_plan.to_dict(),
        "verification_tier": healing_plan.verification_tier,
        "unstalled_green_prs": list(healing_plan.unstalled_green_prs),
        "quarantined_prs": list(healing_plan.quarantined_prs),
        "escalated_prs": list(healing_plan.escalated_prs),
        "auto_rebase_prs": list(healing_plan.auto_rebase_prs),
        "serialized_prs": list(healing_plan.serialized_prs),
    }
    if output_path is not None:
        _write_json_atomic(Path(output_path), report)
    return report
