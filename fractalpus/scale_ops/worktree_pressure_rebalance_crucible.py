"""Worktree disk-floor & multi-volume pressure rebalance crucible (GO-2, #9174).

Pure Python 3.10+ stdlib module. Zero invented upper concurrency caps.
Simulates high-churn worktree creation across multiple volumes under staggered
OS free-space pressure curves, proving:
- 100% active-lease protection even when active worktrees are adversarially
  tagged ``is_merged=True`` and ``is_stale=True`` (plus dirty / ``main``).
- OS-headroom-driven disk-floor recovery strictly via validated
  ``git worktree remove`` and ``git worktree prune`` command plans.
- Deterministic multi-volume rebalance routing toward the highest-headroom
  volume strictly above its disk floor.
- Canonical SHA-384 receipt integrity verification.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.scale_ops.worktree_disk_floor_gc import (
    WorktreeGCCandidate,
    execute_disk_floor_gc,
)
from fractalpus.scale_ops.worktree_shard_manager import (
    _atomic_write_json_utf8,
    validate_safe_git_command,
)

__all__ = [
    "RECEIPT_SCHEMA_VERSION",
    "RebalanceAssignment",
    "SimulatedVolumeSpec",
    "VolumeWaveOutcome",
    "WorktreePressureCrucibleReceipt",
    "compute_receipt_sha384",
    "default_volume_specs",
    "run_worktree_pressure_rebalance_crucible",
    "select_rebalance_target",
    "verify_crucible_receipt_integrity",
    "write_crucible_receipt_json",
]

RECEIPT_SCHEMA_VERSION = "1.0"
_GIB = 1024 * 1024 * 1024
_SHA384_HEX_LEN = 96
_FORBIDDEN_SHELL_TOKENS = (
    "rm " + "-rf",
    "rm " + "-fr",
    "shutil." + "rmtree",
    "rmdir " + "/s",
)


@dataclass(frozen=True)
class SimulatedVolumeSpec:
    """Configuration for a single simulated volume in the pressure crucible."""

    volume_id: str
    total_bytes: int
    initial_free_bytes: int
    disk_floor_bytes: int
    pressure_curve_bytes: tuple[int, ...]
    worktree_bytes: int
    reclaimable_churn_count: int
    active_leased_count: int
    dirty_count: int = 1
    protected_main_count: int = 1


@dataclass(frozen=True)
class RebalanceAssignment:
    """Deterministic placement route from a pressured volume to a healthy one."""

    wave_index: int
    source_volume_id: str
    target_volume_id: str
    worktree_bytes: int
    target_free_bytes_before: int
    target_floor_bytes: int
    headroom_margin_bytes: int


@dataclass(frozen=True)
class VolumeWaveOutcome:
    """Per-volume outcome recorded for a single pressure wave."""

    wave_index: int
    volume_id: str
    free_bytes_before_gc: int
    free_bytes_after_gc: int
    disk_floor_bytes: int
    below_floor_before: bool
    below_floor_after: bool
    gc_triggered: bool
    gc_ok: bool
    reclaimed_count: int
    reclaimed_bytes: int
    active_protected_count: int
    active_deleted: int
    rm_rf_calls: int
    orphans_remaining: int


@dataclass(frozen=True)
class WorktreePressureCrucibleReceipt:
    """Canonical crucible receipt with deterministic SHA-384 integrity digest."""

    schema_version: str
    crucible_id: str
    volume_count: int
    wave_count: int
    total_active_protected: int
    active_deleted: int
    active_protection_rate: float
    rm_rf_calls: int
    orphans_remaining: int
    waves_below_floor_before: int
    waves_below_floor_after: int
    rebalance_count: int
    total_reclaimed_worktrees: int
    total_reclaimed_bytes: int
    passed: bool
    wave_outcomes: tuple[VolumeWaveOutcome, ...]
    rebalance_assignments: tuple[RebalanceAssignment, ...]
    completed_utc: str
    receipt_sha384: str = ""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _require_int(value: Any, label: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label} must be an integer (not bool)")  # noqa: TRY004
    if value < minimum:
        raise ValueError(f"{label} must be >= {minimum}, got {value}")
    return value


def _validate_identifier(value: str, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    if value != value.strip():
        raise ValueError(f"{label} must not have leading/trailing whitespace")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f"{label} contains forbidden control characters")
    if "/" in value or "\\" in value or ".." in value or ":" in value:
        raise ValueError(f"{label} contains forbidden path separator or traversal: {value!r}")
    lowered = value.lower()
    for token in _FORBIDDEN_SHELL_TOKENS:
        if token in lowered:
            raise ValueError(f"{label} contains forbidden shell token: {token!r}")
    return value


def _validate_volume_spec(spec: SimulatedVolumeSpec) -> None:
    _validate_identifier(spec.volume_id, "volume_id")
    total = _require_int(spec.total_bytes, "total_bytes", minimum=1)
    initial_free = _require_int(spec.initial_free_bytes, "initial_free_bytes", minimum=0)
    floor = _require_int(spec.disk_floor_bytes, "disk_floor_bytes", minimum=0)
    if initial_free > total:
        raise ValueError(
            f"initial_free_bytes ({initial_free}) exceeds total_bytes ({total}) "
            f"for {spec.volume_id!r}"
        )
    if floor > total:
        raise ValueError(
            f"disk_floor_bytes ({floor}) exceeds total_bytes ({total}) "
            f"for {spec.volume_id!r}"
        )
    if not spec.pressure_curve_bytes:
        raise ValueError(f"pressure_curve_bytes must not be empty for {spec.volume_id!r}")
    for idx, drop in enumerate(spec.pressure_curve_bytes):
        _require_int(drop, f"pressure_curve_bytes[{idx}]", minimum=0)
    _require_int(spec.worktree_bytes, "worktree_bytes", minimum=1)
    _require_int(spec.reclaimable_churn_count, "reclaimable_churn_count", minimum=0)
    _require_int(spec.active_leased_count, "active_leased_count", minimum=0)
    _require_int(spec.dirty_count, "dirty_count", minimum=0)
    _require_int(spec.protected_main_count, "protected_main_count", minimum=0)


def default_volume_specs() -> tuple[SimulatedVolumeSpec, ...]:
    """Return a deterministic three-volume staggered-pressure default suite."""
    return (
        SimulatedVolumeSpec(
            volume_id="vol-alpha",
            total_bytes=100 * _GIB,
            initial_free_bytes=22 * _GIB,
            disk_floor_bytes=15 * _GIB,
            pressure_curve_bytes=(10 * _GIB, 6 * _GIB, 4 * _GIB),
            worktree_bytes=2 * _GIB,
            reclaimable_churn_count=12,
            active_leased_count=3,
            dirty_count=1,
            protected_main_count=1,
        ),
        SimulatedVolumeSpec(
            volume_id="vol-beta",
            total_bytes=120 * _GIB,
            initial_free_bytes=45 * _GIB,
            disk_floor_bytes=18 * _GIB,
            pressure_curve_bytes=(4 * _GIB, 20 * _GIB, 12 * _GIB),
            worktree_bytes=2 * _GIB,
            reclaimable_churn_count=10,
            active_leased_count=2,
            dirty_count=1,
            protected_main_count=1,
        ),
        SimulatedVolumeSpec(
            volume_id="vol-gamma",
            total_bytes=160 * _GIB,
            initial_free_bytes=95 * _GIB,
            disk_floor_bytes=20 * _GIB,
            pressure_curve_bytes=(2 * _GIB, 3 * _GIB, 5 * _GIB),
            worktree_bytes=2 * _GIB,
            reclaimable_churn_count=8,
            active_leased_count=2,
            dirty_count=1,
            protected_main_count=1,
        ),
    )


def select_rebalance_target(
    *,
    wave_index: int,
    source_volume_id: str,
    volumes: Sequence[SimulatedVolumeSpec],
    free_by_volume: dict[str, int],
    worktree_bytes: int,
) -> RebalanceAssignment | None:
    """Route a new placement to the highest-headroom volume strictly above floor."""
    _validate_identifier(source_volume_id, "source_volume_id")
    _require_int(wave_index, "wave_index", minimum=0)
    _require_int(worktree_bytes, "worktree_bytes", minimum=1)

    best_spec: SimulatedVolumeSpec | None = None
    best_margin = 0
    best_free = 0

    for spec in volumes:
        if spec.volume_id == source_volume_id:
            continue
        free_now = free_by_volume.get(spec.volume_id, 0)
        margin = free_now - spec.disk_floor_bytes
        if margin <= 0:
            continue
        if (margin > best_margin) or (
            margin == best_margin
            and (best_spec is None or spec.volume_id < best_spec.volume_id)
        ):
            best_spec = spec
            best_margin = margin
            best_free = free_now

    if best_spec is None:
        return None

    return RebalanceAssignment(
        wave_index=wave_index,
        source_volume_id=source_volume_id,
        target_volume_id=best_spec.volume_id,
        worktree_bytes=worktree_bytes,
        target_free_bytes_before=best_free,
        target_floor_bytes=best_spec.disk_floor_bytes,
        headroom_margin_bytes=best_margin,
    )


def _canonical_digest_payload(receipt: WorktreePressureCrucibleReceipt) -> dict[str, Any]:
    raw = asdict(receipt)
    raw.pop("receipt_sha384", None)
    raw.pop("completed_utc", None)
    return raw


def compute_receipt_sha384(receipt: WorktreePressureCrucibleReceipt) -> str:
    """Compute the canonical SHA-384 hex digest for *receipt*."""
    payload = _canonical_digest_payload(receipt)
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha384(encoded).hexdigest()


def verify_crucible_receipt_integrity(receipt: WorktreePressureCrucibleReceipt) -> bool:
    """Verify that *receipt.receipt_sha384* is a valid 96-hex SHA-384 digest."""
    if not isinstance(receipt.receipt_sha384, str):
        return False
    digest = receipt.receipt_sha384
    if len(digest) != _SHA384_HEX_LEN:
        return False
    if any(ch not in "0123456789abcdef" for ch in digest):
        return False
    expected = compute_receipt_sha384(receipt)
    return hmac.compare_digest(digest, expected)


def write_crucible_receipt_json(
    path: str | Path,
    receipt: WorktreePressureCrucibleReceipt,
) -> Path:
    """Atomically write *receipt* as UTF-8 JSON without BOM."""
    out_path = Path(path)
    _atomic_write_json_utf8(out_path, asdict(receipt))
    return out_path


def _build_volume_candidates(
    spec: SimulatedVolumeSpec,
    reclaimable_pool_remaining: int,
    wave_index: int,
) -> list[WorktreeGCCandidate]:
    candidates: list[WorktreeGCCandidate] = []
    # Adversarially mark active leased worktrees as BOTH merged and stale.
    for idx in range(spec.active_leased_count):
        candidates.append(
            WorktreeGCCandidate(
                path=f"wt/{spec.volume_id}/active-{idx:02d}",
                branch=f"feat/{spec.volume_id}-active-{idx:02d}",
                slot_key=f"{spec.volume_id}:active:{idx:02d}",
                is_merged=True,
                is_stale=True,
                is_active=True,
                is_dirty=False,
                last_active_utc=f"2027-01-01T00:{idx:02d}:00+00:00",
                estimated_bytes=spec.worktree_bytes,
            )
        )
    for idx in range(spec.dirty_count):
        candidates.append(
            WorktreeGCCandidate(
                path=f"wt/{spec.volume_id}/dirty-{idx:02d}",
                branch=f"feat/{spec.volume_id}-dirty-{idx:02d}",
                slot_key=f"{spec.volume_id}:dirty:{idx:02d}",
                is_merged=True,
                is_stale=True,
                is_active=False,
                is_dirty=True,
                last_active_utc=f"2027-01-01T01:{idx:02d}:00+00:00",
                estimated_bytes=spec.worktree_bytes,
            )
        )
    for idx in range(spec.protected_main_count):
        candidates.append(
            WorktreeGCCandidate(
                path=f"wt/{spec.volume_id}/main-{idx:02d}",
                branch="main",
                slot_key=f"{spec.volume_id}:main:{idx:02d}",
                is_merged=True,
                is_stale=True,
                is_active=False,
                is_dirty=False,
                last_active_utc=f"2027-01-01T02:{idx:02d}:00+00:00",
                estimated_bytes=spec.worktree_bytes,
            )
        )
    for idx in range(reclaimable_pool_remaining):
        candidates.append(
            WorktreeGCCandidate(
                path=f"wt/{spec.volume_id}/reclaim-w{wave_index}-{idx:03d}",
                branch=f"feat/{spec.volume_id}-done-w{wave_index}-{idx:03d}",
                slot_key=f"{spec.volume_id}:reclaim:w{wave_index}:{idx:03d}",
                is_merged=True,
                is_stale=True,
                is_active=False,
                is_dirty=False,
                last_active_utc=f"2027-01-01T03:{idx % 60:02d}:{idx % 60:02d}+00:00",
                estimated_bytes=spec.worktree_bytes,
            )
        )
    return candidates


def run_worktree_pressure_rebalance_crucible(
    volumes: Sequence[SimulatedVolumeSpec] | None = None,
    *,
    repo_root: str | Path = ".",
    crucible_id: str = "go2-worktree-pressure-rebalance-crucible",
    completed_utc: str | None = None,
) -> WorktreePressureCrucibleReceipt:
    """Run the multi-volume worktree disk-floor & pressure rebalance crucible."""
    _validate_identifier(crucible_id, "crucible_id")
    specs = tuple(default_volume_specs() if volumes is None else volumes)
    if not specs:
        raise ValueError("volumes must not be empty")

    seen_ids: set[str] = set()
    for spec in specs:
        _validate_volume_spec(spec)
        if spec.volume_id in seen_ids:
            raise ValueError(f"Duplicate volume_id: {spec.volume_id!r}")
        seen_ids.add(spec.volume_id)

    wave_count = len(specs[0].pressure_curve_bytes)
    free_by_volume = {spec.volume_id: spec.initial_free_bytes for spec in specs}
    pool_by_volume = {spec.volume_id: spec.reclaimable_churn_count for spec in specs}

    wave_outcomes: list[VolumeWaveOutcome] = []
    rebalance_assignments: list[RebalanceAssignment] = []
    total_active_protected = sum(spec.active_leased_count for spec in specs)
    total_active_deleted = 0
    total_rm_rf_calls = 0
    total_orphans_remaining = 0
    waves_below_floor_before = 0
    waves_below_floor_after = 0
    total_reclaimed_worktrees = 0
    total_reclaimed_bytes = 0
    all_gc_ok = True

    def _safe_sim_runner(cmd: Sequence[str], **_kwargs: Any) -> tuple[int, str, str]:
        validate_safe_git_command(cmd)
        return (0, "", "")

    for wave_idx in range(wave_count):
        for spec in specs:
            if wave_idx >= len(spec.pressure_curve_bytes):
                continue
            drop = spec.pressure_curve_bytes[wave_idx]
            free_before = max(0, free_by_volume[spec.volume_id] - drop)
            free_by_volume[spec.volume_id] = free_before
            below_before = free_before < spec.disk_floor_bytes
            if below_before:
                waves_below_floor_before += 1

            candidates = _build_volume_candidates(
                spec,
                pool_by_volume[spec.volume_id],
                wave_idx,
            )

            def _usage_fn(
                _path: str | Path,
                *,
                _total: int = spec.total_bytes,
                _vid: str = spec.volume_id,
            ) -> tuple[int, int, int]:
                free_val = free_by_volume[_vid]
                used_val = max(0, _total - free_val)
                return (_total, used_val, free_val)

            report = execute_disk_floor_gc(
                repo_root,
                candidates,
                disk_floor_bytes=spec.disk_floor_bytes,
                disk_usage_fn=_usage_fn,
                run_cmd=_safe_sim_runner,
                fail_closed_on_insufficient=True,
            )

            reclaimed_count = len(report.plan.selected_paths) if report.ok else 0
            reclaimed_bytes = report.plan.estimated_reclaim_bytes if report.ok else 0
            if report.ok and reclaimed_count > 0:
                pool_by_volume[spec.volume_id] = max(
                    0,
                    pool_by_volume[spec.volume_id] - reclaimed_count,
                )
                free_after = min(spec.total_bytes, free_before + reclaimed_bytes)
                free_by_volume[spec.volume_id] = free_after
                total_reclaimed_worktrees += reclaimed_count
                total_reclaimed_bytes += reclaimed_bytes
            else:
                free_after = free_before

            below_after = free_after < spec.disk_floor_bytes
            if below_after:
                waves_below_floor_after += 1

            total_active_deleted += report.active_deleted
            total_rm_rf_calls += report.rm_rf_calls
            total_orphans_remaining += report.orphans_remaining
            if below_before and not report.ok:
                all_gc_ok = False

            wave_outcomes.append(
                VolumeWaveOutcome(
                    wave_index=wave_idx,
                    volume_id=spec.volume_id,
                    free_bytes_before_gc=free_before,
                    free_bytes_after_gc=free_after,
                    disk_floor_bytes=spec.disk_floor_bytes,
                    below_floor_before=below_before,
                    below_floor_after=below_after,
                    gc_triggered=below_before,
                    gc_ok=report.ok,
                    reclaimed_count=reclaimed_count,
                    reclaimed_bytes=reclaimed_bytes,
                    active_protected_count=spec.active_leased_count,
                    active_deleted=report.active_deleted,
                    rm_rf_calls=report.rm_rf_calls,
                    orphans_remaining=report.orphans_remaining,
                )
            )

            if below_before:
                assignment = select_rebalance_target(
                    wave_index=wave_idx,
                    source_volume_id=spec.volume_id,
                    volumes=specs,
                    free_by_volume=free_by_volume,
                    worktree_bytes=spec.worktree_bytes,
                )
                if assignment is not None:
                    rebalance_assignments.append(assignment)

    if total_active_protected == 0:
        active_protection_rate = 1.0
    else:
        active_protection_rate = (
            total_active_protected - total_active_deleted
        ) / total_active_protected

    passed = (
        all_gc_ok
        and total_active_deleted == 0
        and active_protection_rate == 1.0
        and total_rm_rf_calls == 0
        and total_orphans_remaining == 0
        and waves_below_floor_after == 0
    )

    unsigned = WorktreePressureCrucibleReceipt(
        schema_version=RECEIPT_SCHEMA_VERSION,
        crucible_id=crucible_id,
        volume_count=len(specs),
        wave_count=wave_count,
        total_active_protected=total_active_protected,
        active_deleted=total_active_deleted,
        active_protection_rate=active_protection_rate,
        rm_rf_calls=total_rm_rf_calls,
        orphans_remaining=total_orphans_remaining,
        waves_below_floor_before=waves_below_floor_before,
        waves_below_floor_after=waves_below_floor_after,
        rebalance_count=len(rebalance_assignments),
        total_reclaimed_worktrees=total_reclaimed_worktrees,
        total_reclaimed_bytes=total_reclaimed_bytes,
        passed=passed,
        wave_outcomes=tuple(wave_outcomes),
        rebalance_assignments=tuple(rebalance_assignments),
        completed_utc=completed_utc if completed_utc is not None else _utc_now_iso(),
        receipt_sha384="",
    )
    digest = compute_receipt_sha384(unsigned)
    return WorktreePressureCrucibleReceipt(
        schema_version=unsigned.schema_version,
        crucible_id=unsigned.crucible_id,
        volume_count=unsigned.volume_count,
        wave_count=unsigned.wave_count,
        total_active_protected=unsigned.total_active_protected,
        active_deleted=unsigned.active_deleted,
        active_protection_rate=unsigned.active_protection_rate,
        rm_rf_calls=unsigned.rm_rf_calls,
        orphans_remaining=unsigned.orphans_remaining,
        waves_below_floor_before=unsigned.waves_below_floor_before,
        waves_below_floor_after=unsigned.waves_below_floor_after,
        rebalance_count=unsigned.rebalance_count,
        total_reclaimed_worktrees=unsigned.total_reclaimed_worktrees,
        total_reclaimed_bytes=unsigned.total_reclaimed_bytes,
        passed=unsigned.passed,
        wave_outcomes=unsigned.wave_outcomes,
        rebalance_assignments=unsigned.rebalance_assignments,
        completed_utc=unsigned.completed_utc,
        receipt_sha384=digest,
    )
