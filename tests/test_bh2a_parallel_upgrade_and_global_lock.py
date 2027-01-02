"""Behavioral tests for BH-2A (#9476): parallel multi-Python upgrade, wheel SHA-256 skip, and user-global lock."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus import local_self_upgrade as lsu


def test_parallel_worker_count_uses_os_headroom_no_invented_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "cpu_count", lambda: 16)
    monkeypatch.setattr(lsu, "_available_ram_mb", lambda: 16384.0)
    assert lsu._compute_parallel_worker_count(1) == 1
    assert lsu._compute_parallel_worker_count(4) == 4
    assert lsu._compute_parallel_worker_count(12) == 12
    assert lsu._compute_parallel_worker_count(24) == 16

    monkeypatch.setattr(lsu, "_available_ram_mb", lambda: 256.0)
    assert lsu._compute_parallel_worker_count(8) == 2

    monkeypatch.setattr(lsu, "_available_ram_mb", lambda: None)
    assert lsu._compute_parallel_worker_count(8) == 8


def test_install_wheel_across_interpreters_runs_in_parallel_and_preserves_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wheel_file = tmp_path / "fractalpus-0.0.1-py3-none-any.whl"
    wheel_file.write_bytes(b"fake-wheel-bytes")

    monkeypatch.setattr(lsu, "_extract_wheel_verification_digests", lambda _w: {})
    monkeypatch.setattr(os, "cpu_count", lambda: 8)
    monkeypatch.setattr(lsu, "_available_ram_mb", lambda: 8192.0)

    interpreters = [f"py_{idx}" for idx in range(3)]
    barrier = threading.Barrier(len(interpreters), timeout=3.0)
    thread_ids: list[int] = []
    lock = threading.Lock()

    def _fake_install(exe: str, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        with lock:
            thread_ids.append(threading.get_ident())
        barrier.wait()
        return {"interpreter": exe, "ok": True, "skipped": False, "reason": ""}

    monkeypatch.setattr(lsu, "_install_single_wheel_and_verify", _fake_install)

    results = lsu.install_wheel_across_interpreters(wheel_file, interpreters)
    assert [r["interpreter"] for r in results] == interpreters
    assert all(r["ok"] is True for r in results)
    assert len(set(thread_ids)) == len(interpreters)


def test_wheel_sha256_skip_avoids_pip_install_when_matching_and_reinstalls_on_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wheel_file = tmp_path / "fractalpus-5.21.77-py3-none-any.whl"
    wheel_file.write_bytes(b"matching-wheel-content")
    wheel_sha = lsu._sha256_file(wheel_file)

    pip_calls: list[list[str]] = []

    def _fake_probe(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {
            "pkg_dir": str(tmp_path / "site-packages" / "fractalpus"),
            "meta": {
                "wheel_sha256": wheel_sha,
                "version": "5.21.77",
            },
        }

    def _fake_run(cmd: list[str], *_args: Any, **_kwargs: Any) -> Any:
        pip_calls.append(cmd)
        raise AssertionError("pip install should have been skipped when wheel SHA-256 matches")

    monkeypatch.setattr(lsu, "_probe_installed_wheel_meta", _fake_probe)
    monkeypatch.setattr(lsu.subprocess, "run", _fake_run)

    skipped_row = lsu._install_single_wheel_and_verify(
        "fake-python",
        wheel_file,
        str(tmp_path),
        {},
        "5.21.77",
        10.0,
        expected_commit_sha="abc123",
        expected_wheel_sha256=wheel_sha,
        expected_digests={},
    )
    assert skipped_row["ok"] is True
    assert skipped_row["skipped"] is True
    assert skipped_row["reason"] == "wheel_sha256_match"
    assert pip_calls == []

    # Now mismatch the SHA-256 and verify pip install IS invoked.
    def _fake_run_mismatch(cmd: list[str], *_args: Any, **_kwargs: Any) -> Any:
        pip_calls.append(cmd)

        class _Proc:
            returncode = 1
            stderr = "boom"
            stdout = ""

        return _Proc()

    monkeypatch.setattr(lsu.subprocess, "run", _fake_run_mismatch)

    reinstall_row = lsu._install_single_wheel_and_verify(
        "fake-python",
        wheel_file,
        str(tmp_path),
        {},
        "5.21.77",
        10.0,
        expected_commit_sha="abc123",
        expected_wheel_sha256="0" * 64,
        expected_digests={},
    )
    assert reinstall_row["skipped"] is False
    assert len(pip_calls) == 1
    assert "pip" in pip_calls[0] and "install" in pip_calls[0]


def test_user_global_upgrade_lock_reentrancy_and_cleanup_on_exception(tmp_path: Path) -> None:
    lock_file = tmp_path / ".fractalpus" / ".upgrade_in_progress.lock"

    with lsu.user_global_upgrade_lock(lock_file, timeout_s=2.0) as acquired_path:
        assert acquired_path == lock_file.resolve()
        assert lock_file.is_file()
        payload = json.loads(lock_file.read_text(encoding="utf-8"))
        assert payload["pid"] == os.getpid()
        assert "timestamp_utc" in payload

        # Nested same-process acquisition must not deadlock.
        with lsu.user_global_upgrade_lock(lock_file, timeout_s=0.5):
            assert lock_file.is_file()

        assert lock_file.is_file()

    assert not lock_file.exists()

    with pytest.raises(RuntimeError, match="boom"), lsu.user_global_upgrade_lock(lock_file, timeout_s=2.0):
        assert lock_file.is_file()
        raise RuntimeError("boom")

    assert not lock_file.exists()


def test_user_global_upgrade_lock_recovers_stale_pid_and_ttl(tmp_path: Path) -> None:
    lock_file = tmp_path / ".upgrade_in_progress.lock"
    # Dead PID (very high unlikely PID).
    lock_file.write_text(
        json.dumps({"pid": 999999, "started_epoch": time.time(), "token": "stale"}),
        encoding="utf-8",
    )
    with lsu.user_global_upgrade_lock(lock_file, timeout_s=1.0, stale_ttl_s=600.0):
        payload = json.loads(lock_file.read_text(encoding="utf-8"))
        assert payload["pid"] == os.getpid()
    assert not lock_file.exists()

    # Live PID (current process) but expired TTL.
    lock_file.write_text(
        json.dumps({"pid": os.getpid(), "started_epoch": time.time() - 1200.0, "token": "expired"}),
        encoding="utf-8",
    )
    with lsu.user_global_upgrade_lock(lock_file, timeout_s=1.0, stale_ttl_s=60.0):
        payload = json.loads(lock_file.read_text(encoding="utf-8"))
        assert payload["token"] != "expired"
    assert not lock_file.exists()


def test_no_invented_caps_in_modified_files() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    targets = [
        repo_root / "fractalpus" / "local_self_upgrade.py",
        repo_root / "fractalpus" / "upgrade_cells" / "local_main_sync.py",
        repo_root / "fractalpus" / "commands" / "cli_cells" / "upgrade_github_cell.py",
    ]
    forbidden_tokens = ("HARD_CAP_", "MAX_PYTHON_WORKERS", "MAX_WORKERS")
    for path in targets:
        text = path.read_text(encoding="utf-8")
        for token in forbidden_tokens:
            assert token not in text, f"Found invented cap token {token!r} in {path}"
