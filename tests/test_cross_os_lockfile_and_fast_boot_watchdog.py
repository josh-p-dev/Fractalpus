"""Behavioral tests for resilient atomic lockfiles, off-cloud daemon paths, and fast boot stall watchdog."""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot.cross_os_proc import (
    atomic_write_lockfile,
    resolve_daemon_lock_path,
    resolve_daemon_state_dir,
)
from fractalpus.autopilot.fast_boot_watchdog import (
    BootStallDirective,
    BootWatchdogReport,
    scan_boot_stalls,
)


def _make_winerror_permission_error(winerror: int, msg: str = "locked") -> PermissionError:
    exc = PermissionError(errno.EACCES, msg)
    exc.winerror = winerror  # type: ignore[attr-defined]
    return exc


def _tmp_orphans(directory: Path) -> list[Path]:
    return [p for p in directory.iterdir() if p.name.endswith(".tmp")]


class TestAtomicWriteLockfile:
    def test_retries_transient_winerror_5_and_32_then_succeeds(self, tmp_path: Path) -> None:
        target = tmp_path / "autopilot.pid"
        payload = {"pid": 12345, "repo_dir": "D:/repo", "status": "active"}
        attempts = 0
        delays: list[float] = []
        max_delay_sec = 0.1

        def flaky_replace(src: Path | str, dst: Path | str) -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise _make_winerror_permission_error(5, "Access is denied")
            if attempts == 2:
                raise _make_winerror_permission_error(32, "Sharing violation")
            if attempts == 3:
                raise _make_winerror_permission_error(5, "Access is denied again")
            os.replace(src, dst)

        result = atomic_write_lockfile(
            target,
            payload,
            max_retries=5,
            base_delay_sec=0.01,
            max_delay_sec=max_delay_sec,
            replace_fn=flaky_replace,
            sleep_fn=delays.append,
        )

        assert result == target
        assert attempts == 4
        assert len(delays) == 3
        assert all(0.0 < d <= max_delay_sec * 1.25 for d in delays)
        assert json.loads(target.read_text(encoding="utf-8")) == payload
        assert _tmp_orphans(tmp_path) == []

    def test_exhausted_retries_falls_back_to_direct_write(self, tmp_path: Path) -> None:
        target = tmp_path / "autopilot.pid"
        payload = {"pid": 54321, "mode": "fallback"}
        attempts = 0
        delays: list[float] = []

        def always_locked_replace(src: Path | str, dst: Path | str) -> None:
            nonlocal attempts
            attempts += 1
            raise _make_winerror_permission_error(5, "Access is denied")

        result = atomic_write_lockfile(
            target,
            payload,
            max_retries=3,
            base_delay_sec=0.01,
            max_delay_sec=0.05,
            replace_fn=always_locked_replace,
            sleep_fn=delays.append,
        )

        assert result == target
        assert attempts >= 3
        assert json.loads(target.read_text(encoding="utf-8")) == payload
        assert _tmp_orphans(tmp_path) == []

    def test_non_transient_oserror_reraises_immediately_and_cleans_tmp(
        self, tmp_path: Path
    ) -> None:
        target = tmp_path / "autopilot.pid"
        payload = {"pid": 999}
        attempts = 0
        delays: list[float] = []

        def fatal_replace(src: Path | str, dst: Path | str) -> None:
            nonlocal attempts
            attempts += 1
            raise OSError(errno.ENOSPC, "No space left on device")

        with pytest.raises(OSError) as exc_info:
            atomic_write_lockfile(
                target,
                payload,
                max_retries=5,
                base_delay_sec=0.01,
                max_delay_sec=0.05,
                replace_fn=fatal_replace,
                sleep_fn=delays.append,
            )

        assert exc_info.value.errno == errno.ENOSPC
        assert attempts == 1
        assert delays == []
        assert not target.exists()
        assert _tmp_orphans(tmp_path) == []


class TestDaemonStateAndLockPaths:
    def test_windows_uses_localappdata_and_avoids_onedrive_repo(self, tmp_path: Path) -> None:
        localappdata = str(tmp_path / "AppData" / "Local")
        onedrive_repo = str(tmp_path / "OneDrive" / "repo")
        other_repo = str(tmp_path / "OneDrive" / "other-repo")
        env = {"LOCALAPPDATA": localappdata}

        state_a1 = resolve_daemon_state_dir(onedrive_repo, platform="win32", env=env)
        state_a2 = resolve_daemon_state_dir(onedrive_repo, platform="win32", env=env)
        state_b = resolve_daemon_state_dir(other_repo, platform="win32", env=env)
        lock_a = resolve_daemon_lock_path(
            "autopilot.pid", repo_root=onedrive_repo, platform="win32", env=env
        )

        assert str(state_a1).startswith(localappdata)
        assert "fractalpus" in state_a1.parts
        assert "repos" in state_a1.parts
        assert state_a1 == state_a2
        assert state_a1 != state_b
        assert lock_a == state_a1 / "autopilot.pid"
        assert "onedrive" not in str(lock_a).lower()

    def test_windows_fallback_when_localappdata_unset_or_empty(self) -> None:
        for env in ({}, {"LOCALAPPDATA": ""}):
            state_dir = resolve_daemon_state_dir(platform="win32", env=env)
            assert state_dir.name == "fractalpus"
            assert "onedrive" not in str(state_dir).lower()

    def test_posix_prefers_xdg_runtime_dir_then_xdg_state_home(self) -> None:
        repo = "/srv/runner/work/repo"
        xdg_state = "/srv/runner/.local/state"
        env_both = {
            "XDG_RUNTIME_DIR": "/run/user/1000",
            "XDG_STATE_HOME": xdg_state,
        }
        state_runtime = resolve_daemon_state_dir(repo, platform="linux", env=env_both)
        state_runtime_2 = resolve_daemon_state_dir(repo, platform="linux", env=env_both)
        assert state_runtime.as_posix().startswith("/run/user/1000")
        assert "fractalpus" in state_runtime.parts
        assert state_runtime == state_runtime_2

        env_state_only = {"XDG_STATE_HOME": xdg_state}
        state_home = resolve_daemon_state_dir(repo, platform="linux", env=env_state_only)
        assert state_home.as_posix().startswith(xdg_state)
        assert "fractalpus" in state_home.parts
        assert state_home.name == state_runtime.name


class TestFastBootWatchdog:
    def test_nudge_180s_idle_and_restart_400s_idle_under_1s(self) -> None:
        now = 1_700_000_000.0
        cards: list[dict[str, Any]] = [
            {
                "conversation_id": "cid-nudge",
                "status": "running",
                "launched_at": now - 180.0,
                "file_activity_count": 0,
            },
            {
                "conversation_id": "cid-restart",
                "status": "running",
                "launched_at": now - 400.0,
                "file_activity_count": 0,
            },
        ]

        report = scan_boot_stalls(cards, stall_threshold_sec=180.0, now=now)

        assert isinstance(report, BootWatchdogReport)
        assert report.elapsed_ms < 1000.0
        assert report.scanned_count == 2
        assert report.stalled_count == 2
        assert report.active_count == 0

        by_cid = {d.conversation_id: d for d in report.directives}
        assert isinstance(by_cid["cid-nudge"], BootStallDirective)
        assert by_cid["cid-nudge"].action == "nudge"
        assert by_cid["cid-nudge"].idle_sec >= 180.0
        assert by_cid["cid-restart"].action == "restart"
        assert by_cid["cid-restart"].idle_sec >= 400.0

    def test_fresh_active_and_terminal_cards_are_untouched(self) -> None:
        now = 1_700_000_000.0
        cards: list[dict[str, Any]] = [
            {
                "conversation_id": "cid-fresh",
                "status": "running",
                "launched_at": now - 60.0,
                "file_activity_count": 0,
            },
            {
                "conversation_id": "cid-active-files",
                "status": "running",
                "launched_at": now - 300.0,
                "file_activity_count": 3,
            },
            {
                "conversation_id": "cid-active-ts",
                "status": "running",
                "launched_at": now - 300.0,
                "last_activity_at": now - 30.0,
            },
            {
                "conversation_id": "cid-done",
                "status": "completed",
                "launched_at": now - 600.0,
                "file_activity_count": 0,
            },
        ]

        report = scan_boot_stalls(cards, stall_threshold_sec=180.0, now=now)

        assert report.stalled_count == 0
        assert report.directives == ()
        assert report.active_count >= 3

    def test_directory_scan_and_json_serializable_report(self, tmp_path: Path) -> None:
        now = 1_700_000_000.0
        (tmp_path / "stalled.json").write_text(
            json.dumps(
                {
                    "conversation_id": "cid-dir-stalled",
                    "status": "running",
                    "launched_at": now - 250.0,
                    "file_activity_count": 0,
                }
            ),
            encoding="utf-8",
        )
        (tmp_path / "healthy.json").write_text(
            json.dumps(
                {
                    "conversation_id": "cid-dir-healthy",
                    "status": "running",
                    "launched_at": now - 45.0,
                    "file_activity_count": 0,
                }
            ),
            encoding="utf-8",
        )

        report = scan_boot_stalls(tmp_path, stall_threshold_sec=180.0, now=now)

        assert report.elapsed_ms < 1000.0
        assert report.scanned_count == 2
        assert report.stalled_count == 1
        assert report.directives[0].conversation_id == "cid-dir-stalled"
        assert report.directives[0].action == "nudge"

        serialized = json.dumps(report.to_dict())
        roundtrip = json.loads(serialized)
        assert roundtrip["stalled_count"] == 1
        assert roundtrip["directives"][0]["conversation_id"] == "cid-dir-stalled"
