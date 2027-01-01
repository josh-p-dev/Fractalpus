"""Tests for ET-1 (#8842): 500-Worktree & Git Object-Pool Shard Manager."""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest

from fractalpus.bus.worktree_pool import resolve_worktree_pool_plan
from fractalpus.scale_ops.worktree_shard_manager import (
    WorktreeShardManager,
    build_worktree_add_plan,
    build_worktree_remove_plan,
    compute_shard_bucket,
    execute_git_command_plan,
    validate_relative_path,
    validate_safe_git_command,
)


def test_allocate_500_synthetic_slots_even_deterministic_collision_free(tmp_path: Path) -> None:
    shard_count = 16
    mgr = WorktreeShardManager(tmp_path / "pool", shard_count=shard_count)
    allocations_a = [mgr.allocate_slot(f"worker-slot-{i:04d}") for i in range(500)]
    allocations_b = [mgr.allocate_slot(f"worker-slot-{i:04d}") for i in range(500)]

    assert allocations_a == allocations_b
    assert len({a.worktree_path for a in allocations_a}) == len(allocations_a)
    assert len({a.slot_key for a in allocations_a}) == len(allocations_a)

    counts = Counter(a.shard_id for a in allocations_a)
    assert len(counts) == shard_count
    assert min(counts.values()) >= 15
    assert max(counts.values()) <= 50


def test_cleanup_and_prune_emit_only_git_worktree_commands(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    pool = tmp_path / "pool"
    repo.mkdir()
    mgr = WorktreeShardManager(pool, shard_count=16)

    remove_plan = mgr.plan_cleanup(repo, slot_key="lane-01")
    prune_plan = mgr.plan_prune(repo, dry_run=True)

    assert remove_plan.args[0] == "git"
    assert "worktree" in remove_plan.args
    assert "remove" in remove_plan.args
    assert "rm" not in remove_plan.args
    assert "-rf" not in remove_plan.args
    assert "shutil.rmtree" not in " ".join(remove_plan.args)

    assert prune_plan.args[0] == "git"
    assert prune_plan.args[-3:] == ("worktree", "prune", "--dry-run")

    add_plan = build_worktree_add_plan(
        repo,
        worktree_path=pool / "worktrees" / "shard-00" / "lane-01",
        branch="feat/lane-01",
    )
    assert add_plan.args[0] == "git"
    assert "worktree" in add_plan.args
    assert "add" in add_plan.args

    captured: list[list[str]] = []

    def fake_run(cmd: list[str]) -> tuple[int, str, str]:
        captured.append(cmd)
        return 0, "ok", ""

    rc, out, err = execute_git_command_plan(remove_plan, run_cmd=fake_run)
    assert (rc, out, err) == (0, "ok", "")
    assert captured == [list(remove_plan.args)]


@pytest.mark.parametrize(
    "bad_cmd",
    [
        [],
        ["rm", "-rf", "some-dir"],
        ["git", "rm", "-rf", "some-dir"],
        ["git", "shutil.rmtree", "some-dir"],
        ["powershell", "-Command", "Remove-Item"],
        ["cmd.exe", "/c", "rd", "/s", "/q", "x"],
    ],
)
def test_rejects_forbidden_cleanup_commands(bad_cmd: list[str]) -> None:
    with pytest.raises(ValueError):
        validate_safe_git_command(bad_cmd)


@pytest.mark.parametrize(
    "bad_path",
    [
        "",
        "   ",
        "../escape",
        "a/../../escape",
        "/abs/path",
        "\\abs\\path",
        "bad\x00path",
        "bad\npath",
        "rm -rf target",
        "shutil.rmtree(target)",
    ],
)
def test_rejects_traversal_and_control_char_paths(bad_path: str) -> None:
    with pytest.raises(ValueError):
        validate_relative_path(bad_path)


def test_rejects_invalid_shard_bucket_inputs() -> None:
    with pytest.raises(ValueError):
        compute_shard_bucket("", 16)
    with pytest.raises(ValueError):
        compute_shard_bucket("a\x00b", 16)
    with pytest.raises(ValueError):
        compute_shard_bucket("valid", 0)


def test_lease_persistence_atomic_bomless_utf8_round_trip(tmp_path: Path) -> None:
    store_path = tmp_path / "leases.json"
    mgr = WorktreeShardManager(tmp_path / "pool", shard_count=16, lease_store_path=store_path)

    lease = mgr.acquire_lease("lane-alpha", branch="feat/alpha", owner_id="worker-1")
    assert lease.slot_key == "lane-alpha"
    assert store_path.is_file()

    raw_bytes = store_path.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf")

    reloaded = WorktreeShardManager(tmp_path / "pool", shard_count=16, lease_store_path=store_path)
    leases = reloaded.list_leases()
    assert len(leases) == 1
    assert leases[0].slot_key == "lane-alpha"
    assert leases[0].branch == "feat/alpha"
    assert leases[0].owner_id == "worker-1"

    assert reloaded.release_lease("lane-alpha") is True
    assert reloaded.release_lease("lane-alpha") is False
    assert reloaded.list_leases() == []


def test_worktree_pool_plan_exposes_shard_fields(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    pool_root = tmp_path / "pool"
    repo.mkdir()
    pool_root.mkdir()

    plan = resolve_worktree_pool_plan(
        repo,
        slot="et1-test",
        worker_id="worker-et1-42",
        default_pool_root=pool_root,
        record_telemetry=False,
    )
    expected_shard, expected_digest = compute_shard_bucket("worker-et1-42", 16)
    assert plan["shard_id"] == expected_shard
    assert plan["shard_digest"] == expected_digest

    remove_plan = build_worktree_remove_plan(repo, worktree_path=pool_root / "wt")
    assert remove_plan.args[:4] == ("git", "-C", str(repo.resolve()), "worktree")
    assert remove_plan.args[4] == "remove"
