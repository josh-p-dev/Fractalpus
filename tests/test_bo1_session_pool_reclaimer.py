"""Behavioral tests for SessionPoolReclaimer and SessionPool runtime wiring."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.bus.session_pool import SessionPool
from fractalpus.bus.session_pool_reclaimer import SessionPoolReclaimer


def _make_fake_worktree(root: Path, name: str) -> str:
    wt = root / name
    wt.mkdir(parents=True, exist_ok=True)
    (wt / ".git").write_text("gitdir: /dev/null\n", encoding="utf-8")
    return str(wt)


def test_reclaims_only_expired_heartbeats_and_writes_atomic_receipt(tmp_path: Path) -> None:
    pool_root = tmp_path / "pool"
    wt_old = _make_fake_worktree(pool_root, "wt-old")
    wt_fresh = _make_fake_worktree(pool_root, "wt-fresh")

    reclaimer = SessionPoolReclaimer(
        pool_root=pool_root,
        min_free_ram_mb=512.0,
        max_cpu_load_ratio=0.90,
        heartbeat_ttl_s=60.0,
    )
    reclaimer.record_heartbeat("worktree", wt_old, now=10.0)
    reclaimer.record_heartbeat("worktree", wt_fresh, now=95.0)
    reclaimer.record_heartbeat("shell", "sh-old", now=5.0)
    reclaimer.record_heartbeat("shell", "sh-fresh", now=90.0)

    removed_wt: list[str] = []
    released_sh: list[str] = []

    receipt = reclaimer.reclaim(
        warm_worktrees=[wt_old, wt_fresh],
        idle_shells=["sh-old", "sh-fresh"],
        remove_worktree=lambda wt: (removed_wt.append(wt), True)[1],
        release_shell=lambda sh: (released_sh.append(sh), True)[1],
        now=100.0,
        free_ram_mb=2048.0,
        cpu_load_ratio=0.25,
    )

    assert receipt.reclaimed_worktrees == [wt_old]
    assert receipt.reclaimed_shells == ["sh-old"]
    assert receipt.zombie_worktrees == []
    assert "heartbeat_expired" in receipt.trigger_reasons
    assert removed_wt == [wt_old]
    assert released_sh == ["sh-old"]

    persisted = json.loads(reclaimer.receipt_path.read_text(encoding="utf-8"))
    assert persisted["reclaimed_worktrees"] == [wt_old]
    assert persisted["reclaimed_shells"] == ["sh-old"]
    assert persisted["trigger_reasons"] == receipt.trigger_reasons


def test_reclaims_zombie_worktree_even_when_fresh(tmp_path: Path) -> None:
    pool_root = tmp_path / "pool"
    zombie_wt = str(pool_root / "wt-missing")

    reclaimer = SessionPoolReclaimer(pool_root=pool_root, heartbeat_ttl_s=300.0)
    reclaimer.record_heartbeat("worktree", zombie_wt, now=100.0)

    removed: list[str] = []
    receipt = reclaimer.reclaim(
        warm_worktrees=[zombie_wt],
        idle_shells=[],
        remove_worktree=lambda wt: (removed.append(wt), True)[1],
        now=101.0,
        free_ram_mb=4096.0,
        cpu_load_ratio=0.10,
    )

    assert receipt.reclaimed_worktrees == [zombie_wt]
    assert receipt.zombie_worktrees == [zombie_wt]
    assert "zombie_worktree" in receipt.trigger_reasons
    assert removed == [zombie_wt]


def test_reclaims_under_live_ram_and_cpu_pressure(tmp_path: Path) -> None:
    pool_root = tmp_path / "pool"
    wt_a = _make_fake_worktree(pool_root, "wt-a")

    reclaimer = SessionPoolReclaimer(
        pool_root=pool_root,
        min_free_ram_mb=1024.0,
        max_cpu_load_ratio=0.80,
        heartbeat_ttl_s=900.0,
    )
    reclaimer.record_heartbeat("worktree", wt_a, now=100.0)
    reclaimer.record_heartbeat("shell", "sh-a", now=100.0)

    receipt = reclaimer.reclaim(
        warm_worktrees=[wt_a],
        idle_shells=["sh-a"],
        remove_worktree=lambda _wt: True,
        release_shell=lambda _sh: True,
        now=101.0,
        free_ram_mb=256.0,
        cpu_load_ratio=0.95,
    )

    assert receipt.reclaimed_worktrees == [wt_a]
    assert receipt.reclaimed_shells == ["sh-a"]
    assert "low_ram" in receipt.trigger_reasons
    assert "high_cpu" in receipt.trigger_reasons


def test_session_pool_reclaim_idle_integration(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    pool_root = tmp_path / "pool"
    repo_root.mkdir()
    wt_path = _make_fake_worktree(pool_root, "wt-1")

    released_shells: list[str] = []
    pool = SessionPool(
        repo_root=repo_root,
        pool_root=pool_root,
        target_warm_size=2,
        shell_releaser=released_shells.append,
        min_free_ram_mb=1024.0,
    )
    pool._warm_worktrees.append(wt_path)
    pool._idle_shells.append("sh-1")
    pool._reclaimer.record_heartbeat("worktree", wt_path, now=10.0)
    pool._reclaimer.record_heartbeat("shell", "sh-1", now=10.0)
    pool._remove_worktree = lambda _wt: True  # type: ignore[method-assign]

    result = pool.reclaim_idle(now=20.0, free_ram_mb=128.0, cpu_load_ratio=0.10)

    assert result["reclaimed_worktrees"] == [wt_path]
    assert result["reclaimed_shells"] == ["sh-1"]
    assert released_shells == ["sh-1"]
    status = pool.status()
    assert status["warm_worktrees"] == 0
    assert status["idle_shells"] == 0
    assert Path(status["reclaimer_receipt_path"]).is_file()
