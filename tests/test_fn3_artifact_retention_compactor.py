"""Behavioral and safety tests for FN-3 (#8987) artifact/log retention compactor."""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from fractalpus.autopilot.artifact_retention_compactor import (
    ArtifactRetentionPolicy,
    ArtifactRetentionSafetyError,
    execute_artifact_compaction,
    plan_artifact_compaction,
)
from fractalpus.autopilot.journal_compactor import (
    ArtifactRetentionPolicy as WiredPolicy,
)
from fractalpus.autopilot.journal_compactor import (
    ArtifactRetentionSafetyError as WiredSafetyError,
)
from fractalpus.autopilot.journal_compactor import (
    compact_autopilot_artifacts,
)
from fractalpus.autopilot.journal_compactor import (
    execute_artifact_compaction as wired_execute,
)
from fractalpus.autopilot.journal_compactor import (
    plan_artifact_compaction as wired_plan,
)


def _write_sized_file(path: Path, size: int, mtime: datetime) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"a" * size)
    ts = mtime.timestamp()
    os.utime(path, (ts, ts))


def test_plan_and_execute_reclaim_only_expired_unpinned_files(tmp_path: Path) -> None:
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    old_time = now - timedelta(hours=48)
    recent_time = now - timedelta(minutes=10)

    old_log = tmp_path / "logs" / "old.log"
    pinned_log = tmp_path / "logs" / "keep.log"
    recent_log = tmp_path / "logs" / "recent.log"
    _write_sized_file(old_log, 128, old_time)
    _write_sized_file(pinned_log, 256, old_time)
    _write_sized_file(recent_log, 64, recent_time)

    policy = ArtifactRetentionPolicy(
        retention_seconds=3600.0,
        include_extensions=(".log",),
        pinned_patterns=("keep.log",),
    )

    plan = plan_artifact_compaction(
        tmp_path,
        policy,
        now_utc=now,
        disk_usage_fn=lambda _p: (10_000, 5_000, 5_000),
    )
    assert plan.dry_run is True
    assert plan.files_scanned == 3
    assert plan.files_planned == 1
    assert plan.files_deleted == 0
    assert plan.bytes_planned == 128
    assert plan.bytes_freed == 0
    assert plan.pinned_skipped == 1
    assert plan.recent_skipped == 1
    assert old_log.exists()
    assert pinned_log.exists()
    assert recent_log.exists()

    receipt_path = tmp_path / "receipts" / "compaction.json"
    receipt = execute_artifact_compaction(
        tmp_path,
        policy,
        receipt_path=receipt_path,
        now_utc=now,
        disk_usage_fn=lambda _p: (10_000, 5_000, 5_000),
    )
    assert receipt.dry_run is False
    assert receipt.files_deleted == 1
    assert receipt.bytes_freed == 128
    assert receipt.free_bytes_before == 5_000
    assert receipt.free_bytes_after == 5_128
    assert receipt.headroom_satisfied is True
    assert not old_log.exists()
    assert pinned_log.exists()
    assert recent_log.exists()

    raw_bytes = receipt_path.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf")
    parsed = json.loads(raw_bytes.decode("utf-8"))
    assert parsed["files_deleted"] == 1
    assert parsed["bytes_freed"] == 128
    assert parsed["pinned_skipped"] == 1
    assert parsed["recent_skipped"] == 1


def test_headroom_driven_compaction_stops_once_target_satisfied(tmp_path: Path) -> None:
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    oldest = tmp_path / "a_oldest.log"
    middle = tmp_path / "b_middle.log"
    newest_expired = tmp_path / "c_newest_expired.log"

    _write_sized_file(oldest, 100, now - timedelta(hours=72))
    _write_sized_file(middle, 150, now - timedelta(hours=48))
    _write_sized_file(newest_expired, 200, now - timedelta(hours=24))

    policy = ArtifactRetentionPolicy(
        retention_seconds=3600.0,
        headroom_target_bytes=1_200,
    )
    receipt = execute_artifact_compaction(
        tmp_path,
        policy,
        now_utc=now,
        disk_usage_fn=lambda _p: (10_000, 9_000, 1_000),
    )
    assert receipt.files_planned == 2
    assert receipt.files_deleted == 2
    assert receipt.bytes_freed == 250
    assert receipt.free_bytes_before == 1_000
    assert receipt.free_bytes_after == 1_250
    assert receipt.headroom_satisfied is True
    assert not oldest.exists()
    assert not middle.exists()
    assert newest_expired.exists()


def test_fail_closed_rejects_worktrees_and_git_file(tmp_path: Path) -> None:
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    policy = ArtifactRetentionPolicy(retention_seconds=0.0)

    wt_root = tmp_path / ".worktrees" / "lane-a"
    wt_file = wt_root / "old.log"
    _write_sized_file(wt_file, 64, now - timedelta(hours=10))
    with pytest.raises(ArtifactRetentionSafetyError):
        execute_artifact_compaction(wt_root, policy, now_utc=now)
    assert wt_file.exists()

    checkout_root = tmp_path / "checkout"
    checkout_file = checkout_root / "old.log"
    _write_sized_file(checkout_file, 64, now - timedelta(hours=10))
    (checkout_root / ".git").write_text("gitdir: ../main/.git/worktrees/lane\n", encoding="utf-8")
    with pytest.raises(ArtifactRetentionSafetyError):
        execute_artifact_compaction(checkout_root, policy, now_utc=now)
    assert checkout_file.exists()


def test_fail_closed_rejects_escaping_symlink(tmp_path: Path) -> None:
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    outside = tmp_path / "outside"
    target = outside / "secret.log"
    _write_sized_file(target, 64, now - timedelta(hours=10))

    root = tmp_path / "artifacts"
    root_old = root / "old.log"
    _write_sized_file(root_old, 64, now - timedelta(hours=10))
    link = root / "escape.log"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("OS does not permit creating symlinks without elevated privileges")

    policy = ArtifactRetentionPolicy(retention_seconds=0.0)
    with pytest.raises(ArtifactRetentionSafetyError):
        execute_artifact_compaction(root, policy, now_utc=now)
    assert root_old.exists()
    assert target.exists()


def test_journal_compactor_reexports_work_and_no_invented_caps(tmp_path: Path) -> None:
    assert WiredPolicy is ArtifactRetentionPolicy
    assert WiredSafetyError is ArtifactRetentionSafetyError
    assert wired_plan is plan_artifact_compaction
    assert wired_execute is execute_artifact_compaction

    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    old_log = tmp_path / "wired.log"
    _write_sized_file(old_log, 42, now - timedelta(hours=5))
    receipt = wired_execute(tmp_path, WiredPolicy(retention_seconds=60.0), now_utc=now)
    assert receipt.files_deleted == 1
    assert receipt.bytes_freed == 42

    delegated_plan = compact_autopilot_artifacts(
        tmp_path,
        WiredPolicy(retention_seconds=60.0, dry_run=True),
        now_utc=now,
    )
    assert delegated_plan.dry_run is True
    assert delegated_plan.files_deleted == 0

    source_path = (
        Path(__file__).resolve().parent.parent
        / "fractalpus"
        / "autopilot"
        / "artifact_retention_compactor.py"
    )
    source = source_path.read_text(encoding="utf-8")
    assert re.search(r"\b(MAX_|HARD_CAP_|clamp_)", source) is None
