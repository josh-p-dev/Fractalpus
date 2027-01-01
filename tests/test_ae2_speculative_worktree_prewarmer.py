"""Tests for speculative git worktree pre-warming and eviction (AE2-7955)."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple

from fractalpus.bus.speculative_worktree_prewarmer import (
    claim_prewarmed_slot,
    evict_stale_prewarmed_slots,
    inspect_prewarm_pool,
    prewarm_slots,
)
from fractalpus.bus.worktree_pool import (
    cleanup_retired_lanes,
    provision_ephemeral_worktree,
)

_GIB = 1024**3


class _FakeDiskUsage(NamedTuple):
    total: int
    used: int
    free: int


def _disk_usage_for_free_gb(free_gb: float):
    total = int(100 * _GIB)
    free = int(free_gb * _GIB)
    used = max(0, total - free)
    return lambda _path: _FakeDiskUsage(total=total, used=used, free=free)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )


def _init_repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test Author")
    _git(repo, "config", "user.email", "test@example.invalid")
    (repo / "README.md").write_text("# test repo\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "initial commit")
    return repo


def test_prewarm_creates_clean_linked_worktrees_and_persists_registry(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    ops_dir = repo / ".ops"
    now = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)

    result = prewarm_slots(
        repo,
        count=2,
        base_ref="HEAD",
        ops_dir=ops_dir,
        min_free_gb=10.0,
        estimated_slot_gb=2.0,
        disk_usage_fn=_disk_usage_for_free_gb(50.0),
        now_utc=now,
    )

    assert result["ok"] is True
    assert result["requested"] == 2
    assert result["allowed"] == 2
    assert result["skipped_reason"] in ("", None)
    assert len(result["created"]) == 2
    assert result["errors"] == []

    registry_path = ops_dir / "speculative_prewarm_pool.json"
    assert registry_path.is_file()
    raw_registry = json.loads(registry_path.read_text(encoding="utf-8"))
    assert isinstance(raw_registry, dict)

    pool = inspect_prewarm_pool(repo, ops_dir=ops_dir)
    assert pool["total"] == 2
    assert pool["available"] == 2
    assert pool["claimed"] == 0
    assert len(pool["slots"]) == 2

    wt_list = _git(repo, "worktree", "list", "--porcelain").stdout
    for slot in result["created"]:
        wt_path = Path(slot["worktree_path"])
        assert wt_path.is_dir()
        assert wt_path.is_relative_to(ops_dir / "worktrees")
        assert str(wt_path.resolve()) in str(Path(wt_list).as_posix()) or wt_path.name in wt_list
        status = _git(wt_path, "status", "--porcelain").stdout.strip()
        assert status == ""


def test_claim_prewarmed_slot_checks_out_branch_and_empties_pool(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    ops_dir = repo / ".ops"
    now = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)

    prewarm = prewarm_slots(
        repo,
        count=1,
        ops_dir=ops_dir,
        disk_usage_fn=_disk_usage_for_free_gb(50.0),
        now_utc=now,
    )
    assert prewarm["ok"] is True
    assert len(prewarm["created"]) == 1

    claimed = claim_prewarmed_slot(
        repo,
        branch="feat/claimed-lane",
        target_slot="lane-a",
        base_ref="HEAD",
        ops_dir=ops_dir,
        now_utc=now + timedelta(seconds=10),
    )
    assert claimed is not None
    assert claimed["prewarmed"] is True
    assert claimed["branch"] == "feat/claimed-lane"
    wt_path = Path(claimed["worktree_path"])
    assert wt_path.is_dir()
    assert _git(wt_path, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "feat/claimed-lane"

    pool = inspect_prewarm_pool(repo, ops_dir=ops_dir)
    assert pool["total"] == 1
    assert pool["available"] == 0
    assert pool["claimed"] == 1

    second_claim = claim_prewarmed_slot(
        repo,
        branch="feat/second-lane",
        target_slot="lane-b",
        ops_dir=ops_dir,
        now_utc=now + timedelta(seconds=20),
    )
    assert second_claim is None


def test_disk_floor_backpressure_refuses_and_scales_down(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    ops_dir = repo / ".ops"

    refused = prewarm_slots(
        repo,
        count=3,
        ops_dir=ops_dir,
        min_free_gb=10.0,
        estimated_slot_gb=2.0,
        disk_usage_fn=_disk_usage_for_free_gb(8.0),
    )
    assert refused["created"] == []
    assert refused["allowed"] == 0
    assert refused["skipped_reason"] == "disk_floor_backpressure"

    scaled = prewarm_slots(
        repo,
        count=5,
        ops_dir=ops_dir,
        min_free_gb=10.0,
        estimated_slot_gb=2.0,
        disk_usage_fn=_disk_usage_for_free_gb(15.0),
    )
    assert scaled["ok"] is True
    assert scaled["requested"] == 5
    assert scaled["allowed"] == 2
    assert len(scaled["created"]) == 2

    pool = inspect_prewarm_pool(repo, ops_dir=ops_dir)
    assert pool["available"] == 2


def test_evict_stale_prewarmed_slots_removes_clean_and_skips_dirty(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    ops_dir = repo / ".ops"
    created_at = datetime(2027, 1, 1, 10, 0, tzinfo=timezone.utc)

    prewarm = prewarm_slots(
        repo,
        count=2,
        ops_dir=ops_dir,
        disk_usage_fn=_disk_usage_for_free_gb(50.0),
        now_utc=created_at,
    )
    assert len(prewarm["created"]) == 2
    clean_wt = Path(prewarm["created"][0]["worktree_path"])
    dirty_wt = Path(prewarm["created"][1]["worktree_path"])

    # Make the second slot dirty with an untracked file.
    (dirty_wt / "untracked.txt").write_text("do not delete\n", encoding="utf-8")

    evict_at = created_at + timedelta(seconds=7200)
    evicted = evict_stale_prewarmed_slots(
        repo,
        max_age_seconds=3600.0,
        ops_dir=ops_dir,
        dry_run=False,
        now_utc=evict_at,
    )
    assert evicted["ok"] is True
    assert evicted["errors"] == []
    assert len(evicted["evicted"]) == 1
    assert len(evicted["skipped"]) == 1

    assert not clean_wt.exists()
    assert dirty_wt.exists()
    assert (dirty_wt / "untracked.txt").is_file()

    wt_list = _git(repo, "worktree", "list", "--porcelain").stdout
    assert clean_wt.name not in wt_list
    assert dirty_wt.name in wt_list


def test_worktree_pool_provision_uses_prewarm_and_falls_back_cold(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    ops_dir = repo / ".ops"
    now = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)

    prewarm_slots(
        repo,
        count=1,
        ops_dir=ops_dir,
        disk_usage_fn=_disk_usage_for_free_gb(50.0),
        now_utc=now,
    )

    warm_result = provision_ephemeral_worktree(
        repo,
        slot="lane-warm",
        branch="feat/warm-branch",
        conversation_id="conv-warm-1",
        ops_dir=ops_dir,
    )
    assert warm_result["ok"] is True
    assert warm_result["prewarmed"] is True
    warm_wt = Path(warm_result["worktree_path"])
    assert warm_wt.is_dir()
    assert _git(warm_wt, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "feat/warm-branch"

    cold_result = provision_ephemeral_worktree(
        repo,
        slot="lane-cold",
        branch="feat/cold-branch",
        conversation_id="conv-cold-2",
        ops_dir=ops_dir,
    )
    assert cold_result["ok"] is True
    assert not cold_result.get("prewarmed", False)
    cold_wt = Path(cold_result["worktree_path"])
    assert cold_wt.is_dir()
    assert _git(cold_wt, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "feat/cold-branch"


def test_cleanup_retired_lanes_invokes_stale_prewarm_eviction(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    ops_dir = repo / ".ops"
    old_time = datetime.now(timezone.utc) - timedelta(hours=3)

    prewarm = prewarm_slots(
        repo,
        count=1,
        ops_dir=ops_dir,
        disk_usage_fn=_disk_usage_for_free_gb(50.0),
        now_utc=old_time,
    )
    assert len(prewarm["created"]) == 1
    stale_wt = Path(prewarm["created"][0]["worktree_path"])
    assert stale_wt.is_dir()

    cleanup = cleanup_retired_lanes(
        repo,
        retired_cids=(),
        ops_dir=ops_dir,
        dry_run=False,
        record_telemetry=False,
    )
    assert isinstance(cleanup, dict)
    assert not stale_wt.exists()
