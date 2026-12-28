"""Regression tests for P0 #3615: subprocess-isolated killable lock holders, lock metadata, and Windows atomic replace."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any

import pytest

from fractalpus.autopilot.daemon_supervisor import AutopilotDaemonSupervisor
from fractalpus.plugin_recovery import plugin_lock, plugin_state_dir
from fractalpus.release_train import ReleaseTrainConfig, ReleaseTrainController, release_train_lock
from fractalpus.supervisor import common as supervisor_common


def _spawn_lock_holder_subprocess(code: str, arg: str) -> subprocess.Popen[str]:
    proc = subprocess.Popen(
        [sys.executable, "-c", code, arg],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    assert proc.stdout is not None
    ready = proc.stdout.readline().strip()
    if ready != "LOCKED":
        stderr = proc.stderr.read() if proc.stderr else ""
        proc.kill()
        proc.wait(timeout=3.0)
        raise AssertionError(f"Lock holder subprocess failed to acquire lock: ready={ready!r}, stderr={stderr!r}")
    return proc


def test_expired_lease_eviction_terminates_child_and_releases_plugin_lock(tmp_path: Path) -> None:
    """Evicting an expired in-flight lease kills its child subprocess so the OS reclaims activation.lock."""
    plugins_dir = tmp_path / "plugins"
    live = plugins_dir / "fractalpus"
    live.mkdir(parents=True)

    holder_code = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from fractalpus.plugin_recovery import plugin_lock\n"
        "live = Path(sys.argv[1])\n"
        "with plugin_lock(live, timeout_s=5.0, holder_caller='test_stuck_plugin_holder'):\n"
        "    print('LOCKED', flush=True)\n"
        "    time.sleep(60.0)\n"
    )
    proc = _spawn_lock_holder_subprocess(holder_code, str(live))
    try:
        # While child is alive, plugin_lock must be contested and report structured holder metadata.
        with pytest.raises(OSError) as exc_info:
            with plugin_lock(live, timeout_s=0.1, poll_interval_s=0.02):
                pass
        msg = str(exc_info.value)
        assert f"pid={proc.pid}" in msg
        assert "thread_id=" in msg
        assert "holder_caller=test_stuck_plugin_holder" in msg
        assert "acquired_utc=" in msg

        sup = AutopilotDaemonSupervisor(repo_dir=tmp_path)
        now_mono = time.monotonic()
        with sup._in_flight_lock:
            sup._in_flight["local_self_upgrade"] = {
                "name": "local_self_upgrade",
                "t0_mono": now_mono - 30.0,
                "lease_ttl_s": 5.0,
                "lease_expires_mono": now_mono - 1.0,
                "cancel_event": threading.Event(),
                "evicted": False,
                "process": proc,
                "thread": None,
            }

        evicted = sup.evict_expired_in_flight("local_self_upgrade")
        assert evicted == ["local_self_upgrade"]
        assert proc.poll() is not None
        assert sup._last_eviction["local_self_upgrade"]["terminated_pid"] == proc.pid

        # OS must immediately reclaim the byte-0 lock after child termination.
        with plugin_lock(live, timeout_s=2.0, poll_interval_s=0.02, holder_caller="post_eviction_check"):
            pass
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=3.0)


def test_expired_lease_eviction_terminates_child_and_releases_release_train_lock(tmp_path: Path) -> None:
    """Evicting an expired release_train lease kills its child subprocess so release_train.lock is immediately free."""
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)

    holder_code = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from fractalpus.release_train import release_train_lock\n"
        "ops = Path(sys.argv[1])\n"
        "with release_train_lock(ops, timeout_s=5.0, holder_caller='test_stuck_release_train'):\n"
        "    print('LOCKED', flush=True)\n"
        "    time.sleep(60.0)\n"
    )
    proc = _spawn_lock_holder_subprocess(holder_code, str(ops_dir))
    try:
        with pytest.raises(OSError) as exc_info:
            with release_train_lock(ops_dir, timeout_s=0.1, poll_interval_s=0.02):
                pass
        msg = str(exc_info.value)
        assert f"pid={proc.pid}" in msg
        assert "thread_id=" in msg
        assert "holder_caller=test_stuck_release_train" in msg
        assert "acquired_utc=" in msg

        sup = AutopilotDaemonSupervisor(repo_dir=tmp_path)
        now_mono = time.monotonic()
        with sup._in_flight_lock:
            sup._in_flight["release_train"] = {
                "name": "release_train",
                "t0_mono": now_mono - 30.0,
                "lease_ttl_s": 5.0,
                "lease_expires_mono": now_mono - 1.0,
                "cancel_event": threading.Event(),
                "evicted": False,
                "process": proc,
                "thread": None,
            }

        evicted = sup.evict_expired_in_flight("release_train")
        assert evicted == ["release_train"]
        assert proc.poll() is not None
        assert sup._last_eviction["release_train"]["terminated_pid"] == proc.pid

        with release_train_lock(ops_dir, timeout_s=2.0, poll_interval_s=0.02, holder_caller="post_eviction_rt"):
            pass
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=3.0)


def test_plugin_lock_meta_records_pid_thread_id_holder_caller_and_acquired_utc(tmp_path: Path) -> None:
    """activation.lock.meta contains pid, thread_id, holder_caller, and acquired_utc while held."""
    plugins_dir = tmp_path / "plugins"
    live = plugins_dir / "fractalpus"
    live.mkdir(parents=True)
    meta_path = plugin_state_dir(plugins_dir) / "activation.lock.meta"

    with plugin_lock(live, holder_caller="unit_test:plugin_lock_meta"):
        assert meta_path.is_file()
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        assert data["pid"] == os.getpid()
        assert data["thread_id"] == threading.get_ident()
        assert data["holder_caller"] == "unit_test:plugin_lock_meta"
        assert isinstance(data["acquired_utc"], str) and data["acquired_utc"]

    assert not meta_path.exists()


def test_supervisor_common_atomic_write_text_retries_windows_winerror_32_and_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_atomic_write_text retries transient Windows WinError 32 OSError and PermissionError before succeeding."""
    target = tmp_path / "state.json"
    real_replace = os.replace
    calls: list[int] = []

    def flaky_replace(src: Any, dst: Any) -> None:
        calls.append(len(calls) + 1)
        if len(calls) == 1:
            err = OSError("sharing violation")
            err.winerror = 32  # type: ignore[attr-defined]
            raise err
        if len(calls) == 2:
            raise PermissionError("access denied")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", flaky_replace)
    supervisor_common._atomic_write_text(target, '{"ok": true}\n', base_delay_s=0.001, max_delay_s=0.005)
    assert len(calls) == 3
    assert target.read_text(encoding="utf-8") == '{"ok": true}\n'


def test_release_train_recovers_abandoned_local_branch_and_dirty_worktree(tmp_path: Path) -> None:
    """cut_branch recovers an abandoned local release/vX.Y.Z branch + dirty worktree when tag is absent on origin."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True, capture_output=True)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    # Simulate an abandoned release/v9.9.9 branch with a dirty attached worktree.
    abandoned_wt = tmp_path / "abandoned-wt"
    subprocess.run(
        ["git", "worktree", "add", "-b", "release/v9.9.9", str(abandoned_wt), "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    (abandoned_wt / "README.md").write_text("dirty\n", encoding="utf-8")

    cfg = ReleaseTrainConfig(version="9.9.9", base_ref="HEAD", repo_root=repo, dry_run=False)
    train = ReleaseTrainController(cfg)
    try:
        sha = train.cut_branch()
        assert sha
        assert train.worktree_path is not None and train.worktree_path.is_dir()
    finally:
        train._cleanup_worktree()
        train._rollback_refs()

