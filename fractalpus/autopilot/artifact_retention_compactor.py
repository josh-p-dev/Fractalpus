"""Autonomous disk-quota and artifact/log retention compactor (FN-3 #8987).

Pure Python 3.10+ standard library implementation using ``fractalpus.fs_atomic``
for atomic UTF-8 JSON receipt persistence (no BOM).

Safety invariants (fail-closed):
- Rejects any target root inside or containing a ``.worktrees`` path segment.
- Rejects any target root or child containing a ``.git`` file or directory
  (including git worktree checkouts where ``.git`` is a file).
- Rejects any symlink at ``root_path`` or inside it whose resolved target
  escapes ``root_path``.
- Never calls ``shutil.rmtree``, ``os.system``, ``subprocess``, or ``rm -rf``.
- Deletes only verified expired regular non-worktree files via ``Path.unlink()``.
"""

from __future__ import annotations

import fnmatch
import math
import os
import shutil
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.autopilot.dr_snapshot_verifier import (
    DRRestoreVerificationReceipt,
    DRSnapshotManifest,
    create_dr_snapshot_manifest,
    verify_point_in_time_restore,
)
from fractalpus.fs_atomic import atomic_write_json

DiskUsageFn = Callable[[Path], tuple[int, int, int]]

_FORBIDDEN_NAMES: frozenset[str] = frozenset({".worktrees", ".git"})


class ArtifactRetentionSafetyError(ValueError):
    """Raised when artifact compaction fails a closed safety check."""


def _utc_now(now_utc: datetime | None = None) -> datetime:
    if now_utc is None:
        return datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        return now_utc.replace(tzinfo=timezone.utc)
    return now_utc.astimezone(timezone.utc)


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _is_within_root(candidate: Path, resolved_root: Path) -> bool:
    try:
        candidate.relative_to(resolved_root)
        return True
    except ValueError:
        return False


def _has_forbidden_segment(path: Path) -> bool:
    return any(part in _FORBIDDEN_NAMES for part in path.parts)


def _normalize_extensions(extensions: tuple[str, ...]) -> frozenset[str]:
    normalized: set[str] = set()
    for ext in extensions:
        item = ext.strip().lower()
        if not item:
            continue
        if not item.startswith("."):
            item = f".{item}"
        normalized.add(item)
    return frozenset(normalized)


def _validate_root(root_path: Path) -> Path:
    if _has_forbidden_segment(root_path):
        raise ArtifactRetentionSafetyError(
            f"Refusing to compact forbidden path segment under {root_path}"
        )
    if root_path.is_symlink():
        raise ArtifactRetentionSafetyError(
            f"Refusing to compact symlinked root path {root_path}"
        )
    if not root_path.exists():
        raise ArtifactRetentionSafetyError(f"Root path does not exist: {root_path}")
    if not root_path.is_dir():
        raise ArtifactRetentionSafetyError(f"Root path is not a directory: {root_path}")

    resolved_root = root_path.resolve(strict=True)
    if _has_forbidden_segment(resolved_root):
        raise ArtifactRetentionSafetyError(
            f"Refusing to compact resolved forbidden path {resolved_root}"
        )

    for forbidden_name in _FORBIDDEN_NAMES:
        marker = resolved_root / forbidden_name
        if marker.exists() or marker.is_symlink():
            raise ArtifactRetentionSafetyError(
                f"Refusing to compact directory containing {forbidden_name}: {resolved_root}"
            )
    return resolved_root


def _read_disk_usage(root: Path, disk_usage_fn: DiskUsageFn | None) -> tuple[int, int, int]:
    usage = disk_usage_fn(root) if disk_usage_fn is not None else shutil.disk_usage(root)
    total, used, free = int(usage[0]), int(usage[1]), int(usage[2])
    return total, used, free


def _matches_any_pattern(rel_posix: str, name: str, patterns: tuple[str, ...]) -> bool:
    for pattern in patterns:
        if fnmatch.fnmatch(rel_posix, pattern) or fnmatch.fnmatch(name, pattern):
            return True
    return False


@dataclass(frozen=True)
class ArtifactRetentionPolicy:
    """Retention and free-disk headroom policy for artifact compaction.

    Governed strictly by retention TTL and real free-disk headroom without
    invented static concurrency or count caps.
    """

    retention_seconds: float = 0.0
    headroom_target_bytes: int | None = None
    only_when_below_headroom: bool = False
    include_extensions: tuple[str, ...] = ()
    include_patterns: tuple[str, ...] = ()
    pinned_patterns: tuple[str, ...] = ()
    pinned_paths: tuple[str, ...] = ()
    dry_run: bool = False

    def __post_init__(self) -> None:
        if isinstance(self.retention_seconds, bool) or not isinstance(
            self.retention_seconds, (int, float)
        ):
            raise TypeError(
                f"retention_seconds must be a finite non-negative number, got {self.retention_seconds!r}"
            )
        ret = float(self.retention_seconds)
        if not math.isfinite(ret) or ret < 0.0:
            raise ValueError(
                f"retention_seconds must be a finite non-negative number, got {self.retention_seconds!r}"
            )
        object.__setattr__(self, "retention_seconds", ret)

        if self.headroom_target_bytes is not None and (
            isinstance(self.headroom_target_bytes, bool)
            or not isinstance(self.headroom_target_bytes, int)
            or self.headroom_target_bytes < 0
        ):
            raise ValueError(
                "headroom_target_bytes must be a non-negative integer or None, "
                f"got {self.headroom_target_bytes!r}"
            )


@dataclass(frozen=True)
class PlannedArtifactAction:
    """Single planned regular-file deletion candidate."""

    path: str
    relative_path: str
    size_bytes: int
    mtime_utc: str
    age_seconds: float
    reason: str


@dataclass(frozen=True)
class RetentionCompactionReceipt:
    """Deterministic receipt produced by planning or executing compaction."""

    root_path: str
    files_scanned: int
    files_planned: int
    files_deleted: int
    bytes_planned: int
    bytes_freed: int
    pinned_skipped: int
    recent_skipped: int
    free_bytes_before: int
    free_bytes_after: int
    headroom_target_bytes: int | None
    headroom_satisfied: bool
    deleted_paths: tuple[str, ...]
    planned_actions: tuple[PlannedArtifactAction, ...]
    dry_run: bool
    receipt_path: str | None
    timestamp_utc: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize this receipt into a JSON-compatible dictionary."""
        return asdict(self)


def _scan_and_validate(
    resolved_root: Path,
    policy: ArtifactRetentionPolicy,
    now_dt: datetime,
) -> tuple[int, int, int, list[tuple[float, PlannedArtifactAction]]]:
    extensions = _normalize_extensions(policy.include_extensions)
    pinned_abs: set[Path] = set()
    pinned_rel: set[str] = set()
    for raw_pin in policy.pinned_paths:
        pin_path = Path(raw_pin)
        if pin_path.is_absolute():
            pinned_abs.add(pin_path.resolve(strict=False))
        else:
            pinned_rel.add(pin_path.as_posix())

    files_scanned = 0
    pinned_skipped = 0
    recent_skipped = 0
    now_ts = now_dt.timestamp()
    candidates: list[tuple[float, PlannedArtifactAction]] = []

    for dirpath, dirnames, filenames in os.walk(resolved_root, topdown=True, followlinks=False):
        current_dir = Path(dirpath)
        for dname in dirnames:
            child_dir = current_dir / dname
            if dname in _FORBIDDEN_NAMES:
                raise ArtifactRetentionSafetyError(
                    f"Refusing to compact directory containing {dname}: {child_dir}"
                )
            if child_dir.is_symlink():
                target = child_dir.resolve(strict=False)
                if not _is_within_root(target, resolved_root):
                    raise ArtifactRetentionSafetyError(
                        f"Refusing to traverse symlink directory escaping root: {child_dir}"
                    )

        for fname in filenames:
            child = current_dir / fname
            if fname in _FORBIDDEN_NAMES:
                raise ArtifactRetentionSafetyError(
                    f"Refusing to compact tree containing {fname}: {child}"
                )
            if child.is_symlink():
                target = child.resolve(strict=False)
                if not _is_within_root(target, resolved_root):
                    raise ArtifactRetentionSafetyError(
                        f"Refusing to touch symlink file escaping root: {child}"
                    )
                continue

            if not child.is_file():
                continue

            resolved_child = child.resolve(strict=True)
            if not _is_within_root(resolved_child, resolved_root):
                raise ArtifactRetentionSafetyError(
                    f"Refusing to touch file escaping root: {child}"
                )

            files_scanned += 1
            rel_posix = child.relative_to(resolved_root).as_posix()

            if extensions and child.suffix.lower() not in extensions:
                continue
            if policy.include_patterns and not _matches_any_pattern(
                rel_posix, fname, policy.include_patterns
            ):
                continue

            if (
                rel_posix in pinned_rel
                or resolved_child in pinned_abs
                or (
                    policy.pinned_patterns
                    and _matches_any_pattern(rel_posix, fname, policy.pinned_patterns)
                )
            ):
                pinned_skipped += 1
                continue

            stat = child.stat()
            age_seconds = max(0.0, now_ts - stat.st_mtime)
            if age_seconds < policy.retention_seconds:
                recent_skipped += 1
                continue

            mtime_dt = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
            action = PlannedArtifactAction(
                path=str(resolved_child),
                relative_path=rel_posix,
                size_bytes=int(stat.st_size),
                mtime_utc=_iso_utc(mtime_dt),
                age_seconds=round(age_seconds, 3),
                reason="expired_ttl",
            )
            candidates.append((stat.st_mtime, action))

    candidates.sort(key=lambda item: (item[0], item[1].relative_path))
    return files_scanned, pinned_skipped, recent_skipped, candidates


def plan_artifact_compaction(
    root_path: str | Path,
    policy: ArtifactRetentionPolicy,
    *,
    now_utc: datetime | None = None,
    disk_usage_fn: DiskUsageFn | None = None,
) -> RetentionCompactionReceipt:
    """Build a dry-run retention compaction plan without deleting any files."""
    raw_root = Path(root_path)
    resolved_root = _validate_root(raw_root)
    now_dt = _utc_now(now_utc)
    _, _, free_bytes_before = _read_disk_usage(resolved_root, disk_usage_fn)

    files_scanned, pinned_skipped, recent_skipped, candidates = _scan_and_validate(
        resolved_root, policy, now_dt
    )

    target = policy.headroom_target_bytes
    planned: list[PlannedArtifactAction] = []
    bytes_planned = 0

    if target is not None and policy.only_when_below_headroom and free_bytes_before >= target:
        planned = []
    else:
        stop_at_headroom = target is not None and free_bytes_before < target
        for _, action in candidates:
            if stop_at_headroom and (free_bytes_before + bytes_planned) >= target:
                break
            planned.append(action)
            bytes_planned += action.size_bytes

    headroom_satisfied = (
        True if target is None else (free_bytes_before + bytes_planned) >= target
    )
    return RetentionCompactionReceipt(
        root_path=str(resolved_root),
        files_scanned=files_scanned,
        files_planned=len(planned),
        files_deleted=0,
        bytes_planned=bytes_planned,
        bytes_freed=0,
        pinned_skipped=pinned_skipped,
        recent_skipped=recent_skipped,
        free_bytes_before=free_bytes_before,
        free_bytes_after=free_bytes_before,
        headroom_target_bytes=target,
        headroom_satisfied=headroom_satisfied,
        deleted_paths=(),
        planned_actions=tuple(planned),
        dry_run=True,
        receipt_path=None,
        timestamp_utc=_iso_utc(now_dt),
    )


def execute_artifact_compaction(
    root_path: str | Path,
    policy: ArtifactRetentionPolicy,
    *,
    receipt_path: str | Path | None = None,
    now_utc: datetime | None = None,
    disk_usage_fn: DiskUsageFn | None = None,
) -> RetentionCompactionReceipt:
    """Execute fail-closed artifact/log retention compaction and optionally persist a JSON receipt."""
    plan = plan_artifact_compaction(
        root_path,
        policy,
        now_utc=now_utc,
        disk_usage_fn=disk_usage_fn,
    )
    resolved_root = Path(plan.root_path)

    deleted_paths: list[str] = []
    bytes_freed = 0

    if not policy.dry_run:
        for action in plan.planned_actions:
            candidate = Path(action.path)
            if _has_forbidden_segment(candidate):
                raise ArtifactRetentionSafetyError(
                    f"Refusing to delete forbidden path segment: {candidate}"
                )
            if candidate.is_symlink():
                raise ArtifactRetentionSafetyError(
                    f"Refusing to delete symlink path: {candidate}"
                )
            if not candidate.exists():
                continue
            resolved_candidate = candidate.resolve(strict=True)
            if not _is_within_root(resolved_candidate, resolved_root):
                raise ArtifactRetentionSafetyError(
                    f"Refusing to delete file escaping root: {candidate}"
                )
            if not resolved_candidate.is_file():
                continue
            file_size = int(resolved_candidate.stat().st_size)
            resolved_candidate.unlink()
            deleted_paths.append(str(resolved_candidate))
            bytes_freed += file_size

    free_bytes_after = plan.free_bytes_before + bytes_freed
    headroom_satisfied = (
        True
        if plan.headroom_target_bytes is None
        else free_bytes_after >= plan.headroom_target_bytes
    )

    receipt_path_str = str(Path(receipt_path)) if receipt_path is not None else None
    receipt = RetentionCompactionReceipt(
        root_path=plan.root_path,
        files_scanned=plan.files_scanned,
        files_planned=plan.files_planned,
        files_deleted=len(deleted_paths),
        bytes_planned=plan.bytes_planned,
        bytes_freed=bytes_freed,
        pinned_skipped=plan.pinned_skipped,
        recent_skipped=plan.recent_skipped,
        free_bytes_before=plan.free_bytes_before,
        free_bytes_after=free_bytes_after,
        headroom_target_bytes=plan.headroom_target_bytes,
        headroom_satisfied=headroom_satisfied,
        deleted_paths=tuple(deleted_paths),
        planned_actions=plan.planned_actions,
        dry_run=policy.dry_run,
        receipt_path=receipt_path_str,
        timestamp_utc=plan.timestamp_utc,
    )

    if receipt_path is not None:
        atomic_write_json(receipt_path, receipt.to_dict())

    return receipt


def verify_compaction_dr_snapshot(
    workspaces: dict[str, str | Path],
    staging_root: str | Path,
    *,
    snapshot_id: str | None = None,
    manifest_path: str | Path | None = None,
    receipt_path: str | Path | None = None,
    now_utc: datetime | None = None,
) -> DRRestoreVerificationReceipt:
    """Create a multi-workspace SHA-384 DR snapshot and verify point-in-time restore."""
    manifest: DRSnapshotManifest = create_dr_snapshot_manifest(
        workspaces,
        snapshot_id=snapshot_id,
        created_at_utc=now_utc,
        manifest_path=manifest_path,
    )
    return verify_point_in_time_restore(
        manifest,
        workspaces,
        staging_root,
        receipt_path=receipt_path,
        now_utc=now_utc,
    )


def run_retention_and_dr_verification(
    root_path: str | Path,
    policy: ArtifactRetentionPolicy,
    *,
    workspaces: dict[str, str | Path] | None = None,
    staging_root: str | Path | None = None,
    snapshot_id: str | None = None,
    now_utc: datetime | None = None,
) -> tuple[RetentionCompactionReceipt, DRRestoreVerificationReceipt | None]:
    """Execute artifact compaction planning/execution and optional DR snapshot verification."""
    compaction_receipt = execute_artifact_compaction(
        root_path,
        policy,
        now_utc=now_utc,
    )
    dr_receipt: DRRestoreVerificationReceipt | None = None
    if workspaces and staging_root is not None:
        dr_receipt = verify_compaction_dr_snapshot(
            workspaces,
            staging_root,
            snapshot_id=snapshot_id,
            now_utc=now_utc,
        )
    return compaction_receipt, dr_receipt


__all__ = [
    "ArtifactRetentionPolicy",
    "ArtifactRetentionSafetyError",
    "DRRestoreVerificationReceipt",
    "DRSnapshotManifest",
    "PlannedArtifactAction",
    "RetentionCompactionReceipt",
    "create_dr_snapshot_manifest",
    "execute_artifact_compaction",
    "plan_artifact_compaction",
    "run_retention_and_dr_verification",
    "verify_compaction_dr_snapshot",
    "verify_point_in_time_restore",
]
