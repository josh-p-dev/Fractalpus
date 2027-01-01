"""Behavioral tests for FX-2 disk-floor worktree GC and shard manager delegation."""

from __future__ import annotations

import codecs
import json
from collections import namedtuple
from pathlib import Path
from typing import Any

import pytest

from fractalpus.scale_ops.worktree_disk_floor_gc import (
    DiskHeadroomSnapshot,
    OrphanVerificationReport,
    WorktreeGCCandidate,
    WorktreeGCExecutionReport,
    WorktreeGCPlan,
    execute_disk_floor_gc,
    plan_disk_floor_gc,
    sample_disk_headroom,
    verify_zero_orphan_worktrees,
    write_gc_report_json,
)
from fractalpus.scale_ops.worktree_shard_manager import WorktreeShardManager

_Usage = namedtuple("_Usage", ["total", "used", "free"])

_GB = 1024**3


def _make_usage_fn(*, total: int, free: int) -> Any:
    used = max(0, total - free)

    def _usage(_path: str | Path) -> Any:
        return _Usage(total=total, used=used, free=free)

    return _usage


def _make_repo_with_git_dir(root: Path) -> Path:
    repo = root / "repo"
    (repo / ".git" / "worktrees").mkdir(parents=True, exist_ok=True)
    return repo


def _register_worktree_entry(git_dir: Path, name: str, worktree_dir: Path) -> Path:
    entry_dir = git_dir / "worktrees" / name
    entry_dir.mkdir(parents=True, exist_ok=True)
    if worktree_dir.exists():
        (worktree_dir / ".git").write_text(f"gitdir: {entry_dir}\n", encoding="utf-8")
    gitdir_file = entry_dir / "gitdir"
    gitdir_file.write_text(f"{worktree_dir / '.git'}\n", encoding="utf-8")
    return entry_dir


def _assert_no_destructive_commands(commands: Any) -> None:
    forbidden = (
        "rm " + "-rf",
        "rm " + "-fr",
        "shutil." + "rmtree",
        "rmdir " + "/s",
        "powershell",
        "cmd.exe",
    )
    for cmd in commands:
        args = cmd.args if hasattr(cmd, "args") else tuple(cmd)
        assert args[0] == "git"
        joined = " ".join(str(part) for part in args).lower()
        for token in forbidden:
            assert token not in joined, f"Unexpected destructive token {token!r} in {joined!r}"


def _is_path_protected(protected_reasons: Any, target: Path) -> bool:
    reason_map = dict(protected_reasons)
    resolved = str(target.resolve())
    raw = str(target)
    return resolved in reason_map or raw in reason_map


def test_low_disk_pressure_reclaims_oldest_first_and_stops_at_floor(tmp_path: Path) -> None:
    repo = _make_repo_with_git_dir(tmp_path)
    wt_old = tmp_path / "wt-old"
    wt_mid = tmp_path / "wt-mid"
    wt_new = tmp_path / "wt-new"
    for wt in (wt_old, wt_mid, wt_new):
        wt.mkdir(parents=True)

    candidates = [
        WorktreeGCCandidate(
            path=str(wt_new),
            branch="feat/new",
            slot_key="slot-new",
            is_merged=True,
            last_active_utc="2027-01-03T12:00:00+00:00",
            estimated_bytes=5 * _GB,
        ),
        WorktreeGCCandidate(
            path=str(wt_old),
            branch="feat/old",
            slot_key="slot-old",
            is_merged=True,
            last_active_utc="2027-01-01T12:00:00+00:00",
            estimated_bytes=6 * _GB,
        ),
        WorktreeGCCandidate(
            path=str(wt_mid),
            branch="feat/mid",
            slot_key="slot-mid",
            is_stale=True,
            last_active_utc="2027-01-02T12:00:00+00:00",
            estimated_bytes=6 * _GB,
        ),
    ]

    # Free is 10 GiB, floor is 20 GiB -> deficit 10 GiB.
    # wt_old (6 GiB) + wt_mid (6 GiB) = 12 GiB >= 10 GiB; wt_new must NOT be selected.
    plan = plan_disk_floor_gc(
        repo,
        candidates,
        disk_floor_bytes=20 * _GB,
        disk_usage_fn=_make_usage_fn(total=100 * _GB, free=10 * _GB),
    )

    assert isinstance(plan, WorktreeGCPlan)
    assert plan.snapshot.below_floor is True
    assert plan.snapshot.deficit_bytes == 10 * _GB
    assert plan.selected_paths == (str(wt_old.resolve()), str(wt_mid.resolve()))
    assert plan.selected_slot_keys == ("slot-old", "slot-mid")
    assert plan.estimated_reclaim_bytes == 12 * _GB
    assert plan.projected_free_bytes == 22 * _GB
    assert plan.headroom_restored is True
    assert plan.insufficient_reclaimable is False
    assert plan.rm_rf_calls == 0
    assert plan.active_deleted == 0

    remove_actions = [c for c in plan.commands if c.action == "worktree_remove"]
    prune_actions = [c for c in plan.commands if c.action == "worktree_prune"]
    assert len(remove_actions) == 2
    assert len(prune_actions) == 1
    assert str(wt_old.resolve()) in remove_actions[0].args
    assert str(wt_mid.resolve()) in remove_actions[1].args
    _assert_no_destructive_commands(plan.commands)


def test_healthy_disk_above_floor_produces_noop_plan(tmp_path: Path) -> None:
    repo = _make_repo_with_git_dir(tmp_path)
    wt = tmp_path / "wt-merged"
    wt.mkdir(parents=True)

    candidates = [
        WorktreeGCCandidate(
            path=str(wt),
            branch="feat/merged",
            slot_key="slot-merged",
            is_merged=True,
            last_active_utc="2027-01-01T00:00:00+00:00",
            estimated_bytes=10 * _GB,
        )
    ]

    plan = plan_disk_floor_gc(
        repo,
        candidates,
        disk_floor_bytes=20 * _GB,
        disk_usage_fn=_make_usage_fn(total=100 * _GB, free=35 * _GB),
    )

    assert plan.snapshot.below_floor is False
    assert plan.snapshot.deficit_bytes == 0
    assert plan.selected_paths == ()
    assert plan.selected_slot_keys == ()
    assert plan.commands == ()
    assert plan.headroom_restored is True
    assert plan.insufficient_reclaimable is False
    assert plan.rm_rf_calls == 0
    assert plan.active_deleted == 0


def test_protected_worktree_categories_are_never_selected(tmp_path: Path) -> None:
    repo = _make_repo_with_git_dir(tmp_path)
    specs = [
        ("wt-active", {"branch": "feat/a", "is_active": True, "is_merged": True}),
        ("wt-dirty", {"branch": "feat/d", "is_dirty": True, "is_merged": True}),
        ("wt-detached", {"branch": "feat/det", "is_detached": True, "is_merged": True}),
        ("wt-fresh", {"branch": "feat/fresh", "is_merged": False, "is_stale": False}),
        ("wt-main", {"branch": "main", "is_merged": True, "is_stale": True}),
        ("wt-master", {"branch": "master", "is_merged": True, "is_stale": True}),
        ("wt-custom", {"branch": "release/v2", "is_merged": True, "is_stale": True}),
        (
            "wt-custom-ref",
            {"branch": "refs/heads/release/v2", "is_merged": True, "is_stale": True},
        ),
    ]

    candidates: list[WorktreeGCCandidate] = []
    wt_paths: list[Path] = []
    for name, kwargs in specs:
        wt = tmp_path / name
        wt.mkdir(parents=True)
        wt_paths.append(wt)
        candidates.append(
            WorktreeGCCandidate(
                path=str(wt),
                slot_key=name,
                last_active_utc="2027-01-01T00:00:00+00:00",
                estimated_bytes=50 * _GB,
                **kwargs,
            )
        )

    plan = plan_disk_floor_gc(
        repo,
        candidates,
        disk_floor_bytes=20 * _GB,
        disk_usage_fn=_make_usage_fn(total=100 * _GB, free=1 * _GB),
        protected_branches=("release/v2",),
    )

    assert plan.selected_paths == ()
    assert plan.selected_slot_keys == ()
    assert plan.active_deleted == 0
    assert plan.rm_rf_calls == 0
    assert plan.headroom_restored is False
    assert plan.insufficient_reclaimable is True
    for wt in wt_paths:
        assert _is_path_protected(plan.protected_reasons, wt)


def test_execute_emits_zero_destructive_shell_tokens(tmp_path: Path) -> None:
    repo = _make_repo_with_git_dir(tmp_path)
    wt = tmp_path / "wt-clean"
    wt.mkdir(parents=True)
    recorded: list[list[str]] = []

    def _run_cmd(args: list[str]) -> tuple[int, str, str]:
        recorded.append(list(args))
        return (0, "", "")

    usage_calls = {"count": 0}

    def _usage(_path: str | Path) -> Any:
        usage_calls["count"] += 1
        free = 5 * _GB if usage_calls["count"] == 1 else 25 * _GB
        return _Usage(total=100 * _GB, used=100 * _GB - free, free=free)

    report = execute_disk_floor_gc(
        repo,
        [
            WorktreeGCCandidate(
                path=str(wt),
                branch="feat/clean",
                slot_key="slot-clean",
                is_merged=True,
                last_active_utc="2027-01-01T00:00:00+00:00",
                estimated_bytes=20 * _GB,
            )
        ],
        disk_floor_bytes=20 * _GB,
        disk_usage_fn=_usage,
        run_cmd=_run_cmd,
    )

    assert isinstance(report, WorktreeGCExecutionReport)
    assert report.ok is True
    assert report.rm_rf_calls == 0
    assert report.active_deleted == 0
    assert report.failed_commands == ()
    assert len(recorded) == 2
    _assert_no_destructive_commands(recorded)
    assert report.executed_commands[0][0] == "git"
    assert "worktree" in report.executed_commands[0]
    assert "remove" in report.executed_commands[0]
    assert "prune" in report.executed_commands[1]


def test_verify_zero_orphan_worktrees_detects_and_clears_orphans(tmp_path: Path) -> None:
    repo = _make_repo_with_git_dir(tmp_path)
    git_dir = repo / ".git"
    live_wt = tmp_path / "wt-live"
    live_wt.mkdir(parents=True)
    missing_wt = tmp_path / "wt-missing"

    _register_worktree_entry(git_dir, "live-entry", live_wt)
    orphan_entry = _register_worktree_entry(git_dir, "orphan-entry", missing_wt)

    dirty_report = verify_zero_orphan_worktrees(repo)
    assert isinstance(dirty_report, OrphanVerificationReport)
    assert dirty_report.orphans_remaining == 1
    assert dirty_report.verified_zero_orphans is False
    assert len(dirty_report.orphan_entries) == 1
    assert len(dirty_report.live_entries) == 1

    (orphan_entry / "gitdir").unlink()
    orphan_entry.rmdir()

    clean_report = verify_zero_orphan_worktrees(repo)
    assert clean_report.orphans_remaining == 0
    assert clean_report.verified_zero_orphans is True
    assert clean_report.orphan_entries == ()
    assert len(clean_report.live_entries) == 1


def test_verify_zero_orphan_worktrees_resolves_linked_gitdir_pointer(tmp_path: Path) -> None:
    common_git_dir = tmp_path / "common-git"
    (common_git_dir / "worktrees").mkdir(parents=True)
    live_wt = tmp_path / "wt-live"
    live_wt.mkdir(parents=True)
    _register_worktree_entry(common_git_dir, "live-entry", live_wt)

    linked_repo = tmp_path / "linked-repo"
    linked_repo.mkdir(parents=True)
    (linked_repo / ".git").write_text(f"gitdir: {common_git_dir}\n", encoding="utf-8")

    report = verify_zero_orphan_worktrees(linked_repo)
    assert report.verified_zero_orphans is True
    assert report.orphans_remaining == 0
    assert len(report.live_entries) == 1


def test_execute_fails_closed_when_reclaimable_headroom_insufficient(tmp_path: Path) -> None:
    repo = _make_repo_with_git_dir(tmp_path)
    wt_small = tmp_path / "wt-small"
    wt_small.mkdir(parents=True)
    executed: list[list[str]] = []

    def _run_cmd(args: list[str]) -> tuple[int, str, str]:
        executed.append(list(args))
        return (0, "", "")

    report = execute_disk_floor_gc(
        repo,
        [
            WorktreeGCCandidate(
                path=str(wt_small),
                branch="feat/small",
                slot_key="slot-small",
                is_merged=True,
                last_active_utc="2027-01-01T00:00:00+00:00",
                estimated_bytes=2 * _GB,
            )
        ],
        disk_floor_bytes=20 * _GB,
        disk_usage_fn=_make_usage_fn(total=100 * _GB, free=5 * _GB),
        run_cmd=_run_cmd,
        fail_closed_on_insufficient=True,
    )

    assert report.plan.insufficient_reclaimable is True
    assert report.plan.headroom_restored is False
    assert report.ok is False
    assert executed == []
    assert report.executed_commands == ()
    assert report.released_slot_keys == ()
    assert report.active_deleted == 0
    assert report.rm_rf_calls == 0


def test_shard_manager_delegation_releases_only_removed_leases(tmp_path: Path) -> None:
    repo = _make_repo_with_git_dir(tmp_path)
    pool_root = tmp_path / "pool"
    manager = WorktreeShardManager(pool_root, shard_count=4)

    lease_old = manager.acquire_lease("slot-old", branch="feat/old", owner_id="w1")
    lease_new = manager.acquire_lease("slot-new", branch="feat/new", owner_id="w2")
    lease_active = manager.acquire_lease("slot-active", branch="feat/active", owner_id="w3")

    for lease in (lease_old, lease_new, lease_active):
        Path(lease.worktree_path).mkdir(parents=True, exist_ok=True)

    candidates = [
        WorktreeGCCandidate(
            path=lease_old.worktree_path,
            branch=lease_old.branch,
            slot_key=lease_old.slot_key,
            is_merged=True,
            last_active_utc="2027-01-01T00:00:00+00:00",
            estimated_bytes=10 * _GB,
        ),
        WorktreeGCCandidate(
            path=lease_new.worktree_path,
            branch=lease_new.branch,
            slot_key=lease_new.slot_key,
            is_merged=True,
            last_active_utc="2027-01-05T00:00:00+00:00",
            estimated_bytes=10 * _GB,
        ),
        WorktreeGCCandidate(
            path=lease_active.worktree_path,
            branch=lease_active.branch,
            slot_key=lease_active.slot_key,
            is_active=True,
            is_merged=True,
            last_active_utc="2026-12-01T00:00:00+00:00",
            estimated_bytes=10 * _GB,
        ),
    ]

    plan = manager.plan_disk_floor_gc(
        repo,
        candidates,
        disk_floor_bytes=20 * _GB,
        disk_usage_fn=_make_usage_fn(total=100 * _GB, free=12 * _GB),
    )
    assert plan.selected_slot_keys == ("slot-old",)

    orphan_report = manager.verify_zero_orphans(repo)
    assert orphan_report.verified_zero_orphans is True

    calls = {"n": 0}

    def _usage(_path: str | Path) -> Any:
        calls["n"] += 1
        free = 12 * _GB if calls["n"] == 1 else 22 * _GB
        return _Usage(total=100 * _GB, used=100 * _GB - free, free=free)

    report = manager.run_disk_floor_gc(
        repo,
        candidates,
        disk_floor_bytes=20 * _GB,
        disk_usage_fn=_usage,
        run_cmd=lambda _args: (0, "", ""),
    )

    assert report.ok is True
    assert report.released_slot_keys == ("slot-old",)
    remaining_keys = [lease.slot_key for lease in manager.list_leases()]
    assert remaining_keys == ["slot-active", "slot-new"]


def test_write_gc_report_json_writes_utf8_without_bom(tmp_path: Path) -> None:
    repo = _make_repo_with_git_dir(tmp_path)
    out_path = tmp_path / "reports" / "gc_report.json"

    report = execute_disk_floor_gc(
        repo,
        (),
        disk_floor_bytes=10 * _GB,
        disk_usage_fn=_make_usage_fn(total=100 * _GB, free=50 * _GB),
    )

    written = write_gc_report_json(out_path, report)
    assert written == out_path
    raw_bytes = out_path.read_bytes()
    assert not raw_bytes.startswith(codecs.BOM_UTF8)
    parsed = json.loads(raw_bytes.decode("utf-8"))
    assert parsed["ok"] is True
    assert parsed["rm_rf_calls"] == 0
    assert parsed["active_deleted"] == 0
    assert parsed["orphans_remaining"] == 0


@pytest.mark.parametrize("bad_floor", [True, False, -1, -100, 1.5, "1024", None])
def test_sample_disk_headroom_rejects_invalid_floor_bytes(tmp_path: Path, bad_floor: Any) -> None:
    with pytest.raises(ValueError):
        sample_disk_headroom(
            tmp_path,
            disk_floor_bytes=bad_floor,
            disk_usage_fn=_make_usage_fn(total=100 * _GB, free=50 * _GB),
        )


def test_sample_disk_headroom_computes_deficit_and_flag(tmp_path: Path) -> None:
    snap = sample_disk_headroom(
        tmp_path,
        disk_floor_bytes=20 * _GB,
        disk_usage_fn=_make_usage_fn(total=100 * _GB, free=14 * _GB),
    )
    assert isinstance(snap, DiskHeadroomSnapshot)
    assert snap.below_floor is True
    assert snap.deficit_bytes == 6 * _GB
    assert snap.free_bytes == 14 * _GB
    assert snap.total_bytes == 100 * _GB
    assert snap.used_bytes == 86 * _GB


def test_missing_and_unparseable_timestamps_sort_after_valid_utc(tmp_path: Path) -> None:
    repo = _make_repo_with_git_dir(tmp_path)
    wt_valid_old = tmp_path / "wt-valid-old"
    wt_valid_new = tmp_path / "wt-valid-new"
    wt_missing = tmp_path / "wt-missing"
    wt_garbage = tmp_path / "wt-garbage"
    for wt in (wt_valid_old, wt_valid_new, wt_missing, wt_garbage):
        wt.mkdir(parents=True)

    candidates = [
        WorktreeGCCandidate(
            path=str(wt_missing),
            slot_key="missing",
            is_merged=True,
            last_active_utc="",
            estimated_bytes=2 * _GB,
        ),
        WorktreeGCCandidate(
            path=str(wt_garbage),
            slot_key="garbage",
            is_merged=True,
            last_active_utc="not-a-timestamp",
            estimated_bytes=2 * _GB,
        ),
        WorktreeGCCandidate(
            path=str(wt_valid_new),
            slot_key="valid-new",
            is_merged=True,
            last_active_utc="2027-01-02T00:00:00+00:00",
            estimated_bytes=2 * _GB,
        ),
        WorktreeGCCandidate(
            path=str(wt_valid_old),
            slot_key="valid-old",
            is_merged=True,
            last_active_utc="2027-01-01T00:00:00+00:00",
            estimated_bytes=2 * _GB,
        ),
    ]

    plan_a = plan_disk_floor_gc(
        repo,
        candidates,
        disk_floor_bytes=18 * _GB,
        disk_usage_fn=_make_usage_fn(total=100 * _GB, free=10 * _GB),
    )
    plan_b = plan_disk_floor_gc(
        repo,
        list(reversed(candidates)),
        disk_floor_bytes=18 * _GB,
        disk_usage_fn=_make_usage_fn(total=100 * _GB, free=10 * _GB),
    )

    assert plan_a.selected_slot_keys == plan_b.selected_slot_keys
    assert plan_a.selected_slot_keys[:2] == ("valid-old", "valid-new")
    assert set(plan_a.selected_slot_keys[2:]) == {"missing", "garbage"}
