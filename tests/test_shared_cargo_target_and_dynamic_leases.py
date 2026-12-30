"""Tests for cross-repo machine pressure broker and shared CARGO_TARGET_DIR."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from fractalpus.bus import resource_leases, worktrees
from fractalpus.bus.machine_pressure_broker import (
    acquire_machine_lease,
    inspect_machine_pressure,
    machine_pressure_lease,
    reclaim_dead_leases,
    release_machine_lease,
    resolve_machine_lease_dir,
    sample_machine_pressure,
)
from fractalpus.bus.worktree_pool import (
    build_shared_cargo_env,
    resolve_shared_cargo_target_dir,
)


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _pythonpath_env(extra: dict[str, str]) -> dict[str, str]:
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    root = str(_repo_root())
    env["PYTHONPATH"] = f"{root}{os.pathsep}{existing}" if existing else root
    env.update(extra)
    return env


def test_cross_repo_visibility_and_shared_ram_reservation(tmp_path: Path) -> None:
    lease_dir = tmp_path / "shared_leases"
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()
    release_flag = tmp_path / "release_a.flag"

    child_a_code = """
import json, os, sys, time
from pathlib import Path
from fractalpus.bus.machine_pressure_broker import acquire_machine_lease, release_machine_lease

repo_a = sys.argv[1]
release_flag = Path(sys.argv[2])
lease = acquire_machine_lease(
    "cargo",
    repo_root=repo_a,
    estimated_ram_mb=256.0,
    ttl_seconds=60.0,
    timeout_seconds=10.0,
    pressure_sampler=lambda: {
        "total_ram_mb": 4096.0,
        "avail_ram_mb": 2048.0,
        "free_ram_ratio": 0.5,
        "cpu_busy_ratio": 0.2,
    },
)
print(json.dumps(lease), flush=True)
while not release_flag.exists():
    time.sleep(0.05)
release_machine_lease(lease["lease_id"])
"""
    env = _pythonpath_env({"FRACTALPUS_MACHINE_LEASE_DIR": str(lease_dir)})
    proc_a = subprocess.Popen(
        [sys.executable, "-c", child_a_code, str(repo_a), str(release_flag)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        assert proc_a.stdout is not None
        line_a = proc_a.stdout.readline().strip()
        assert line_a, f"child A exited early: {proc_a.stderr.read() if proc_a.stderr else ''}"
        lease_a = json.loads(line_a)
        assert lease_a["ok"] is True
        assert lease_a["acquired"] is True

        # Acquire a second lease from a distinct subprocess for repo_b
        child_b_code = """
import json, sys
from fractalpus.bus.machine_pressure_broker import acquire_machine_lease, inspect_machine_pressure

repo_b = sys.argv[1]
sampler = lambda: {
    "total_ram_mb": 4096.0,
    "avail_ram_mb": 2048.0,
    "free_ram_ratio": 0.5,
    "cpu_busy_ratio": 0.2,
}
before = inspect_machine_pressure(pressure_sampler=sampler)
lease_b = acquire_machine_lease(
    "pytest",
    repo_root=repo_b,
    estimated_ram_mb=256.0,
    ttl_seconds=60.0,
    timeout_seconds=10.0,
    pressure_sampler=sampler,
)
after = inspect_machine_pressure(pressure_sampler=sampler)
print(json.dumps({"before": before, "lease_b": lease_b, "after": after}), flush=True)
"""
        proc_b = subprocess.run(
            [sys.executable, "-c", child_b_code, str(repo_b)],
            capture_output=True,
            text=True,
            env=env,
            timeout=15.0,
            check=True,
        )
        payload = json.loads(proc_b.stdout.strip())
        assert payload["before"]["active_lease_count"] == 1
        assert payload["before"]["reserved_ram_mb"] >= 256.0
        assert payload["lease_b"]["ok"] is True
        assert payload["lease_b"]["acquired"] is True

        after = payload["after"]
        assert after["active_lease_count"] == 2
        assert after["reserved_ram_mb"] >= 512.0
        tracked_roots = {row["repo_root"] for row in after["active_leases"]}
        assert str(repo_a) in tracked_roots
        assert str(repo_b) in tracked_roots

        # Cleanly release both and confirm zero active reservations
        release_flag.write_text("go", encoding="utf-8")
        proc_a.wait(timeout=10.0)
        assert proc_a.returncode == 0
        release_machine_lease(payload["lease_b"]["lease_id"], lease_dir=lease_dir)

        final = inspect_machine_pressure(
            lease_dir=lease_dir,
            pressure_sampler=lambda: {
                "total_ram_mb": 4096.0,
                "avail_ram_mb": 2048.0,
                "free_ram_ratio": 0.5,
                "cpu_busy_ratio": 0.2,
            },
        )
        assert final["active_lease_count"] == 0
        assert final["reserved_ram_mb"] == 0.0
    finally:
        if proc_a.poll() is None:
            release_flag.write_text("go", encoding="utf-8")
            proc_a.wait(timeout=5.0)


def test_dead_pid_lease_reclamation(tmp_path: Path) -> None:
    lease_dir = tmp_path / "dead_pid_leases"
    repo_root = tmp_path / "repo_dead"
    repo_root.mkdir()

    child_code = """
import json, os, sys
from fractalpus.bus.machine_pressure_broker import acquire_machine_lease

lease = acquire_machine_lease(
    "cargo",
    repo_root=sys.argv[1],
    estimated_ram_mb=512.0,
    ttl_seconds=600.0,
    timeout_seconds=10.0,
    pressure_sampler=lambda: {
        "total_ram_mb": 4096.0,
        "avail_ram_mb": 2048.0,
        "free_ram_ratio": 0.5,
        "cpu_busy_ratio": 0.2,
    },
)
sys.stdout.write(json.dumps(lease) + "\\n")
sys.stdout.flush()
os._exit(0)
"""
    env = _pythonpath_env({"FRACTALPUS_MACHINE_LEASE_DIR": str(lease_dir)})
    proc = subprocess.Popen(
        [sys.executable, "-c", child_code, str(repo_root)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    stdout, stderr = proc.communicate(timeout=15.0)
    assert proc.returncode == 0, stderr
    lease = json.loads(stdout.strip())
    assert lease["ok"] is True
    assert lease["acquired"] is True

    reclaimed = reclaim_dead_leases(lease_dir=lease_dir)
    assert reclaimed["reclaimed_count"] >= 1
    assert lease["lease_id"] in reclaimed["reclaimed_lease_ids"]
    assert reclaimed["remaining_count"] == 0

    state = inspect_machine_pressure(
        lease_dir=lease_dir,
        pressure_sampler=lambda: {
            "total_ram_mb": 4096.0,
            "avail_ram_mb": 2048.0,
            "free_ram_ratio": 0.5,
            "cpu_busy_ratio": 0.2,
        },
    )
    assert state["active_lease_count"] == 0
    assert state["reserved_ram_mb"] == 0.0


def test_dynamic_admission_and_graceful_backpressure(tmp_path: Path) -> None:
    lease_dir = tmp_path / "pressure_leases"
    repo_root = tmp_path / "repo"
    repo_root.mkdir()

    def fixed_ram_sampler() -> dict[str, float]:
        return {
            "total_ram_mb": 4096.0,
            "avail_ram_mb": 2048.0,
            "free_ram_ratio": 0.5,
            "cpu_busy_ratio": 0.2,
        }

    # Acquire 3 concurrent 512 MB leases (1536 MB reserved, leaving 512 MB = 12.5% >= 10%)
    leases = []
    for i in range(3):
        lease = acquire_machine_lease(
            f"cargo-{i}",
            repo_root=repo_root,
            estimated_ram_mb=512.0,
            timeout_seconds=1.0,
            min_free_ram_ratio=0.10,
            max_cpu_busy_ratio=0.95,
            lease_dir=lease_dir,
            pressure_sampler=fixed_ram_sampler,
        )
        assert lease["ok"] is True
        assert lease["acquired"] is True
        leases.append(lease)

    # 4th lease would leave 0 MB free (< 10%) -> graceful backpressure timeout
    denied = acquire_machine_lease(
        "cargo-3",
        repo_root=repo_root,
        estimated_ram_mb=512.0,
        timeout_seconds=0.3,
        min_free_ram_ratio=0.10,
        max_cpu_busy_ratio=0.95,
        lease_dir=lease_dir,
        pressure_sampler=fixed_ram_sampler,
    )
    assert denied["ok"] is False
    assert denied["acquired"] is False
    assert denied["reason"] == "pressure_timeout"

    with pytest.raises(TimeoutError), machine_pressure_lease(
        "cargo-ctx",
        repo_root=repo_root,
        estimated_ram_mb=512.0,
        timeout_seconds=0.25,
        min_free_ram_ratio=0.10,
        max_cpu_busy_ratio=0.95,
        lease_dir=lease_dir,
        pressure_sampler=fixed_ram_sampler,
    ):
        pass

    # Release one lease after ~0.15s while 4th acquire waits with timeout_seconds=3.0
    def _release_later() -> None:
        time.sleep(0.15)
        release_machine_lease(leases[0]["lease_id"], lease_dir=lease_dir)

    releaser = threading.Thread(target=_release_later, daemon=True)
    releaser.start()
    admitted = acquire_machine_lease(
        "cargo-waiter",
        repo_root=repo_root,
        estimated_ram_mb=512.0,
        timeout_seconds=3.0,
        min_free_ram_ratio=0.10,
        max_cpu_busy_ratio=0.95,
        lease_dir=lease_dir,
        pressure_sampler=fixed_ram_sampler,
    )
    releaser.join(timeout=2.0)
    assert admitted["ok"] is True
    assert admitted["acquired"] is True
    assert admitted["attempts"] >= 2

    # Clean up remaining leases
    for lease in leases[1:] + [admitted]:
        release_machine_lease(lease["lease_id"], lease_dir=lease_dir)

    # CPU pressure backpressure: 0.99 > 0.95 times out, then admits when CPU drops
    cpu_state = {"ratio": 0.99}

    def dynamic_cpu_sampler() -> dict[str, float]:
        return {
            "total_ram_mb": 4096.0,
            "avail_ram_mb": 2048.0,
            "free_ram_ratio": 0.5,
            "cpu_busy_ratio": cpu_state["ratio"],
        }

    cpu_denied = acquire_machine_lease(
        "pytest-cpu",
        repo_root=repo_root,
        estimated_ram_mb=256.0,
        timeout_seconds=0.25,
        max_cpu_busy_ratio=0.95,
        lease_dir=lease_dir,
        pressure_sampler=dynamic_cpu_sampler,
    )
    assert cpu_denied["ok"] is False
    assert cpu_denied["acquired"] is False
    assert cpu_denied["reason"] == "pressure_timeout"

    def _drop_cpu_later() -> None:
        time.sleep(0.15)
        cpu_state["ratio"] = 0.40

    cpu_thread = threading.Thread(target=_drop_cpu_later, daemon=True)
    cpu_thread.start()
    cpu_admitted = acquire_machine_lease(
        "pytest-cpu",
        repo_root=repo_root,
        estimated_ram_mb=256.0,
        timeout_seconds=3.0,
        max_cpu_busy_ratio=0.95,
        lease_dir=lease_dir,
        pressure_sampler=dynamic_cpu_sampler,
    )
    cpu_thread.join(timeout=2.0)
    assert cpu_admitted["ok"] is True
    assert cpu_admitted["acquired"] is True
    release_machine_lease(cpu_admitted["lease_id"], lease_dir=lease_dir)


def test_live_os_sample_machine_pressure_sanity() -> None:
    sample = sample_machine_pressure(cpu_sample_seconds=0.02)
    assert sample["total_ram_mb"] > 0.0
    assert sample["avail_ram_mb"] > 0.0
    assert 0.0 <= sample["free_ram_ratio"] <= 1.0
    assert 0.0 <= sample["cpu_busy_ratio"] <= 1.0
    assert sample["cpu_count"] >= 1


def test_shared_cargo_target_dir_and_override_preservation(tmp_path: Path) -> None:
    main_repo = tmp_path / "main_repo"
    main_repo.mkdir()
    wt_1 = tmp_path / "wt_1"
    wt_2 = tmp_path / "wt_2"
    custom_dir = tmp_path / "custom_cargo_target"

    subprocess.run(["git", "init"], cwd=main_repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=main_repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=main_repo,
        check=True,
        capture_output=True,
    )
    (main_repo / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=main_repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "initial"],
        cwd=main_repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "worktree", "add", str(wt_1), "-b", "wt-1"],
        cwd=main_repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "worktree", "add", str(wt_2), "-b", "wt-2"],
        cwd=main_repo,
        check=True,
        capture_output=True,
    )

    expected = (main_repo / ".ops" / "cargo_target").resolve()
    resolved_main = resolve_shared_cargo_target_dir(main_repo, env={}).resolve()
    resolved_wt1 = resolve_shared_cargo_target_dir(wt_1, env={}).resolve()
    resolved_wt2 = resolve_shared_cargo_target_dir(wt_2, env={}).resolve()

    assert resolved_main == expected
    assert resolved_wt1 == expected
    assert resolved_wt2 == expected

    built_env = build_shared_cargo_env(wt_1, base_env={})
    assert Path(built_env["CARGO_TARGET_DIR"]).resolve() == expected

    # Strict user override preservation
    override_env = {"CARGO_TARGET_DIR": str(custom_dir)}
    assert resolve_shared_cargo_target_dir(wt_1, env=override_env) == custom_dir
    assert (
        build_shared_cargo_env(wt_1, base_env=override_env)["CARGO_TARGET_DIR"]
        == str(custom_dir)
    )

    # Verify re-exports on resource_leases and worktrees
    assert resource_leases.acquire_machine_lease is acquire_machine_lease
    assert resource_leases.inspect_machine_pressure is inspect_machine_pressure
    assert resource_leases.machine_pressure_lease is machine_pressure_lease
    assert resource_leases.reclaim_dead_leases is reclaim_dead_leases
    assert resource_leases.release_machine_lease is release_machine_lease
    assert resource_leases.resolve_machine_lease_dir is resolve_machine_lease_dir
    assert resource_leases.sample_machine_pressure is sample_machine_pressure
    assert worktrees.resolve_shared_cargo_target_dir is resolve_shared_cargo_target_dir
    assert worktrees.build_shared_cargo_env is build_shared_cargo_env
