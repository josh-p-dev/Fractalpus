"""Behavioral tests for fast spawn, warm worktree pool, and local bus daemon (#3845)."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import math
from pathlib import Path
import subprocess
import threading
import time
from typing import Any

import pytest

from fractalpus.bus import daemon as daemon_mod
from fractalpus.bus import fast_spawn as fast_spawn_mod
from fractalpus.bus import launch as launch_mod
from fractalpus.bus.session_pool import SessionPool
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


def _run_git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run a git command silently in ``cwd`` and assert success."""
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
        **windows_silent_subprocess_kwargs(),
    )


def _create_temp_git_repo(tmp_path: Path, name: str = "repo") -> Path:
    """Create a real temporary git repository with an initial commit."""
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    _run_git(repo, "init")
    _run_git(repo, "config", "user.email", "test@example.com")
    _run_git(repo, "config", "user.name", "Fractalpus Test")
    (repo / "README.md").write_text("# fast-spawn test repo\n", encoding="utf-8")
    _run_git(repo, "add", "README.md")
    _run_git(repo, "commit", "-m", "initial commit")
    return repo


def _percentile(values: list[float], pct: float) -> float:
    """Return the linear-interpolated percentile for a non-empty list of floats."""
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = (pct / 100.0) * (len(ordered) - 1)
    lo = math.floor(rank)
    hi = min(lo + 1, len(ordered) - 1)
    frac = rank - lo
    return ordered[lo] + (ordered[hi] - ordered[lo]) * frac


def test_daemon_auth_nonce_ping_stale_pid_and_shutdown(tmp_path: Path) -> None:
    """Verify fail-closed nonce auth, zero cold start ping, stale PID cleanup, and shutdown."""
    repo = _create_temp_git_repo(tmp_path, "daemon_repo")
    state_path = tmp_path / "runtime" / "bus_daemon.json"
    pool_root = tmp_path / "runtime" / "warm_pool"

    # Stale state file pointing to an exited/non-existent PID must be cleaned up.
    state_path.parent.mkdir(parents=True, exist_ok=True)
    stale_payload = {
        "pid": 99999999,
        "host": "127.0.0.1",
        "port": 1,
        "nonce": "stale-nonce",
        "repo_root": str(repo),
    }
    state_path.write_text(json.dumps(stale_payload), encoding="utf-8")
    assert daemon_mod.is_daemon_alive(state_path=state_path) is False
    assert not state_path.exists()

    daemon = daemon_mod.BusDaemon(
        repo_root=repo,
        state_path=state_path,
        port=0,
        pool_root=pool_root,
        target_warm_size=2,
    )
    state = daemon.start()
    try:
        assert state["port"] > 0
        assert isinstance(state["nonce"], str) and len(state["nonce"]) >= 32
        assert daemon_mod.is_daemon_alive(state_path=state_path) is True

        # Missing/empty nonce must fail closed.
        missing_resp = daemon_mod.send_daemon_request(
            "ping",
            state_path=state_path,
            nonce_override="",
        )
        assert missing_resp == {"ok": False, "error": "unauthorized"}

        # Wrong nonce must fail closed.
        wrong_resp = daemon_mod.send_daemon_request(
            "ping",
            state_path=state_path,
            nonce_override="0" * len(state["nonce"]),
        )
        assert wrong_resp == {"ok": False, "error": "unauthorized"}

        # Valid nonce succeeds with zero cold start.
        ping = daemon_mod.send_daemon_request("ping", state_path=state_path)
        assert ping["ok"] is True
        assert ping["cold_start_ms"] == 0
    finally:
        daemon.stop()

    assert daemon_mod.is_daemon_alive(state_path=state_path) is False


def test_session_pool_prewarm_disjoint_concurrent_claims_and_teardown(tmp_path: Path) -> None:
    """Verify warm worktree pool <1s claim, background replenishment, disjointness, and cleanup."""
    repo = _create_temp_git_repo(tmp_path, "pool_repo")
    pool_root = tmp_path / "warm_pool"
    shell_counter_lock = threading.Lock()
    shell_seq = 0

    def make_shell() -> str:
        nonlocal shell_seq
        with shell_counter_lock:
            shell_seq += 1
            return f"conv-test-{shell_seq}"

    pool = SessionPool(
        repo_root=repo,
        pool_root=pool_root,
        target_warm_size=4,
        shell_factory=make_shell,
    )
    claimed_slots: list[Any] = []
    try:
        pool.warm(count=4, wait=True)
        pre_status = pool.status()
        assert pre_status["warm_worktrees"] >= 4
        assert pre_status["idle_shells"] >= 4

        first = pool.claim_warm_slot(slot_name="first")
        claimed_slots.append(first)
        assert first.worktree_pool_hit is True
        assert first.session_shell_hit is True
        assert first.pool_claim_ms < 1000.0
        assert Path(first.worktree_path).is_dir()

        # Concurrent claims must receive strictly disjoint worktree paths and conversation IDs.
        def _claim(idx: int) -> Any:
            return pool.claim_warm_slot(slot_name=f"worker-{idx}")

        with ThreadPoolExecutor(max_workers=6) as executor:
            concurrent_claims = list(executor.map(_claim, range(6)))
        claimed_slots.extend(concurrent_claims)

        wt_paths = [slot.worktree_path for slot in claimed_slots]
        conv_ids = [slot.conversation_id for slot in claimed_slots]
        assert len(wt_paths) == len(set(wt_paths))
        assert len(conv_ids) == len(set(conv_ids))

        # Wait briefly for async replenishment triggered by claims to make progress or settle.
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            st = pool.status()
            if st["warm_worktrees"] >= 1 or st["replenishing"] == 0:
                break
            time.sleep(0.05)

        # Clean release removes each worktree via git worktree remove.
        for slot in claimed_slots:
            released = pool.release_slot(
                worktree_path=slot.worktree_path,
                conversation_id=slot.conversation_id,
            )
            assert released is True
            assert not Path(slot.worktree_path).exists()
        claimed_slots.clear()
    finally:
        for slot in claimed_slots:
            pool.release_slot(
                worktree_path=slot.worktree_path,
                conversation_id=slot.conversation_id,
            )
        pool.shutdown()

    listed = _run_git(repo, "worktree", "list", "--porcelain").stdout
    assert str(pool_root) not in listed


def test_async_enrichment_runs_off_critical_path(tmp_path: Path) -> None:
    """Verify a blocked enrichment callback does not delay fast_spawn return latency."""
    repo = _create_temp_git_repo(tmp_path, "async_repo")
    pool_root = tmp_path / "warm_pool"
    pool = SessionPool(
        repo_root=repo,
        pool_root=pool_root,
        target_warm_size=2,
    )
    queue = fast_spawn_mod.AsyncEnrichmentQueue()
    gate = threading.Event()
    completed = threading.Event()
    receipt = None

    def blocking_enrichment(_payload: dict[str, Any]) -> None:
        gate.wait(timeout=5.0)
        completed.set()

    try:
        pool.warm(count=2, wait=True)
        receipt = fast_spawn_mod.fast_spawn(
            slot="async-probe",
            title="Async enrichment probe",
            prompt="Check off-critical-path behavior",
            repo_root=repo,
            use_daemon=False,
            pool=pool,
            enrichment_queue=queue,
            enrichment_callbacks=[blocking_enrichment],
            allow_synthetic=True,
        )
        assert receipt.async_enrichment_queued is True
        assert receipt.worktree_pool_hit is True
        assert receipt.total_wall_ms < 1000.0
        # Enrichment must still be blocked on gate after fast_spawn returned.
        assert not completed.is_set()

        gate.set()
        assert completed.wait(timeout=5.0) is True
        assert queue.wait_idle(timeout_s=5.0) is True
        stats = queue.stats()
        assert stats["completed"] >= 1
        assert stats["failed"] == 0
    finally:
        gate.set()
        queue.stop(drain=True, timeout_s=2.0)
        if receipt is not None:
            pool.release_slot(
                worktree_path=receipt.worktree_path,
                conversation_id=receipt.conversation_id,
            )
        pool.shutdown()


def test_gen3_fm05_top_level_spawn_under_3s_p95(tmp_path: Path) -> None:
    """Verify 24 real local daemon spawns (sequential + parallel) hit p95 < 3000ms."""
    repo = _create_temp_git_repo(tmp_path, "p95_repo")
    state_path = tmp_path / "runtime" / "bus_daemon.json"
    pool_root = tmp_path / "runtime" / "warm_pool"
    daemon = daemon_mod.BusDaemon(
        repo_root=repo,
        state_path=state_path,
        port=0,
        pool_root=pool_root,
        target_warm_size=24,
    )
    receipts: list[fast_spawn_mod.FastSpawnReceipt] = []
    try:
        daemon.start()
        warm_resp = daemon_mod.send_daemon_request(
            "warm_pool",
            {"count": 24, "wait": True},
            state_path=state_path,
            timeout_s=60.0,
        )
        assert warm_resp["ok"] is True

        def _spawn_one(idx: int) -> fast_spawn_mod.FastSpawnReceipt:
            return fast_spawn_mod.fast_spawn(
                slot=f"fm05-{idx}",
                title=f"FM05 Spawn {idx}",
                prompt="benchmark prompt",
                repo_root=repo,
                use_daemon=True,
                state_path=state_path,
                timeout_s=10.0,
                allow_synthetic=True,
            )

        # 14 sequential spawns against pre-warmed pool.
        for i in range(14):
            r = _spawn_one(i)
            receipts.append(r)

        # 10 parallel spawns across 2 waves of 5.
        for wave in range(2):
            with ThreadPoolExecutor(max_workers=5) as executor:
                wave_indices = [14 + wave * 5 + j for j in range(5)]
                wave_receipts = list(executor.map(_spawn_one, wave_indices))
            receipts.extend(wave_receipts)

        assert len(receipts) == 24
        wall_times = [r.total_wall_ms for r in receipts]
        p95_wall_ms = _percentile(wall_times, 95.0)
        assert p95_wall_ms < 3000.0, f"p95_wall_ms={p95_wall_ms:.2f}ms exceeded 3000ms"
        assert all(r.cold_start_ms == 0.0 for r in receipts)
        assert all(r.daemon_hit is True for r in receipts)
        assert all(r.worktree_pool_hit is True for r in receipts)
    finally:
        for r in receipts:
            try:
                daemon_mod.send_daemon_request(
                    "release_slot",
                    {
                        "worktree_path": r.worktree_path,
                        "conversation_id": r.conversation_id,
                    },
                    state_path=state_path,
                    timeout_s=10.0,
                )
            except Exception:
                pass
        daemon.stop()


def test_launch_py_fast_spawn_flag_and_env_delegation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify launch-one delegates cleanly to fast_spawn via --fast-spawn and env var."""
    calls: list[dict[str, Any]] = []

    def fake_handler(args: Any, *, ob: Any = None) -> int:
        calls.append({"slot": getattr(args, "slot", ""), "fast_spawn": getattr(args, "fast_spawn", False), "ob": ob})
        return 0

    monkeypatch.setattr(fast_spawn_mod, "handle_launch_one_fast_spawn", fake_handler)

    # Verify CLI subparser registers --fast-spawn flag.
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="cmd")
    launch_mod.register_launch_commands(subparsers)
    parsed = parser.parse_args(
        ["launch-one", "--slot", "demo-slot", "--title", "Demo", "--fast-spawn"]
    )
    assert parsed.fast_spawn is True

    # Delegation via --fast-spawn flag.
    monkeypatch.delenv("FRACTALPUS_FAST_SPAWN", raising=False)
    rc_flag = launch_mod.cmd_launch_one(parsed)
    assert rc_flag == 0
    assert len(calls) == 1
    assert calls[0]["fast_spawn"] is True

    # Delegation via FRACTALPUS_FAST_SPAWN=1 env var.
    env_args = parser.parse_args(
        ["launch-one", "--slot", "env-slot", "--title", "Env Demo"]
    )
    assert env_args.fast_spawn is False
    monkeypatch.setenv("FRACTALPUS_FAST_SPAWN", "1")
    rc_env = launch_mod.cmd_launch_one(env_args)
    assert rc_env == 0
    assert len(calls) == 2
    assert calls[1]["slot"] == "env-slot"
