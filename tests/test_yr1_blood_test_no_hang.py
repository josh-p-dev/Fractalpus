"""Behavioral tests for YR-1 (#7649): Blood build hang prevention & stale lock recovery."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus import blood_build_cache as bbc


def _make_target(tmp_path: Path, name: str = "demo") -> bbc.TargetInfo:
    target_dir = tmp_path / name
    target_dir.mkdir(parents=True, exist_ok=True)
    return bbc.TargetInfo(
        name=name,
        rel_dir=name,
        abs_dir=target_dir,
        manifest_path=None,
        local_deps=(),
        source_files=(),
        ffi_files=(),
    )


def test_default_blood_runner_closes_stdin_and_sets_no_window(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = _make_target(tmp_path)
    captured: dict[str, Any] = {}

    monkeypatch.setattr(
        "fractalpus.native_cutover.blood_path.locate_blood",
        lambda: Path("blood"),
    )

    def fake_run(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        captured["cmd"] = cmd
        captured.update(kwargs)
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    rc, stdout, stderr = bbc._default_blood_runner(
        target,
        tmp_path,
        tmp_path / "artifact.bin",
        "debug",
        (),
    )

    assert rc == 0
    assert stdout == "ok"
    assert stderr == ""
    assert captured["stdin"] is subprocess.DEVNULL
    assert captured["timeout"] == bbc.DEFAULT_BLOOD_BUILD_TIMEOUT_SECONDS
    if os.name == "nt":
        assert captured["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        assert captured["creationflags"] == 0


def test_default_blood_runner_timeout_returns_124(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = _make_target(tmp_path)
    monkeypatch.setenv(bbc.BLOOD_BUILD_TIMEOUT_ENV_VAR, "1.5")
    monkeypatch.setattr(
        "fractalpus.native_cutover.blood_path.locate_blood",
        lambda: Path("blood"),
    )

    def fake_timeout(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        assert kwargs["timeout"] == 1.5
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=1.5, output=b"partial")

    monkeypatch.setattr(subprocess, "run", fake_timeout)

    rc, stdout, stderr = bbc._default_blood_runner(
        target,
        tmp_path,
        tmp_path / "artifact.bin",
        "debug",
        (),
    )

    assert rc == 124
    assert stdout == "partial"
    assert "timed out after 1.5s" in stderr


def test_stale_lock_by_age_is_reclaimed_and_released(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    lock_path = cache_dir / bbc._BUILD_LOCK_FILENAME
    lock_path.write_text(json.dumps({"pid": os.getpid(), "created_at": 0.0}), encoding="utf-8")
    old_time = time.time() - 1200.0
    os.utime(lock_path, (old_time, old_time))

    acquired, returned_path, reason = bbc._acquire_target_build_lock(cache_dir, stale_seconds=60.0)
    assert acquired is True
    assert returned_path == lock_path
    assert reason == "acquired"
    assert lock_path.is_file()

    bbc._release_target_build_lock(returned_path)
    assert not lock_path.exists()


def test_stale_lock_by_dead_pid_is_reclaimed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    lock_path = cache_dir / bbc._BUILD_LOCK_FILENAME
    lock_path.write_text(json.dumps({"pid": 999999, "created_at": time.time()}), encoding="utf-8")

    monkeypatch.setattr(bbc, "_pid_is_alive", lambda pid: False)

    acquired, returned_path, _ = bbc._acquire_target_build_lock(cache_dir, stale_seconds=600.0)
    assert acquired is True
    assert returned_path == lock_path
    bbc._release_target_build_lock(returned_path)


def test_live_fresh_lock_is_respected(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    lock_path = cache_dir / bbc._BUILD_LOCK_FILENAME
    lock_path.write_text(json.dumps({"pid": os.getpid(), "created_at": time.time()}), encoding="utf-8")

    acquired, returned_path, reason = bbc._acquire_target_build_lock(cache_dir, stale_seconds=600.0)
    assert acquired is False
    assert returned_path is None
    assert "active process" in reason
    assert lock_path.is_file()


def test_pid_is_alive_never_calls_os_kill_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_kill(pid: int, sig: int) -> None:
        raise AssertionError(f"os.kill({pid}, {sig}) must not be called on Windows")

    if os.name == "nt":
        monkeypatch.setattr(os, "kill", fail_kill)
        assert bbc._pid_is_alive(os.getpid()) is True
        assert bbc._pid_is_alive(0) is False
    else:
        assert bbc._pid_is_alive(os.getpid()) is True
        assert bbc._pid_is_alive(0) is False
