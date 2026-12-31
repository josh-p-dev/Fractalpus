"""Behavioral hardening tests for autopilot heartbeat_supervisor & immortality."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot import heartbeat_supervisor, immortality
from fractalpus.autopilot.immortality import (
    DAEMON_STATE_REL_PATH,
    WATCHDOG_STATE_REL_PATH,
    WIN32_CREATE_NO_WINDOW,
    WatchdogState,
    inspect_autopilot_health,
    is_pid_alive,
    load_watchdog_state,
    quarantine_and_repair_state_file,
    rescue_corrupt_daemon_states,
    save_watchdog_state,
    spawn_immortal_process,
    terminate_process_tree,
)


class TestPidValidation:
    """Exact positive numeric PID validation — reject bool, float, <= 0, non-numeric."""

    @pytest.mark.parametrize(
        "bad_pid",
        [True, False, 0, -1, -999, 1.5, 42.0, "123", "abc", "", None, [123], {"pid": 1}],
    )
    def test_is_pid_alive_rejects_invalid_pids(self, bad_pid: Any) -> None:
        assert is_pid_alive(bad_pid) is False

    @pytest.mark.parametrize(
        "bad_pid",
        [True, False, 0, -1, -42, 3.14, "99", "", None, []],
    )
    def test_terminate_process_tree_rejects_invalid_pids(self, bad_pid: Any) -> None:
        ok, err = terminate_process_tree(bad_pid)
        assert ok is False
        assert err is not None and err.startswith("invalid_pid:")

    def test_terminate_process_tree_refuses_self_pid(self) -> None:
        ok, err = terminate_process_tree(os.getpid())
        assert ok is False
        assert err == "refused_self_pid"


class TestCorruptStateRecovery:
    """Fail-closed recovery on corrupt, truncated, non-UTF-8, or invalid-typed state JSON."""

    def test_inspect_health_handles_invalid_utf8_state(self, tmp_path: Path) -> None:
        state_file = tmp_path / DAEMON_STATE_REL_PATH
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_bytes(b"\xff\xfe\x00\x80invalid")

        report = inspect_autopilot_health(tmp_path)
        assert report.healthy is False
        assert report.status == "corrupt_state"
        assert "daemon_state_unreadable:" in report.reason

    def test_inspect_health_handles_truncated_json(self, tmp_path: Path) -> None:
        state_file = tmp_path / DAEMON_STATE_REL_PATH
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text('{"pid": 123, "status": "run', encoding="utf-8")

        report = inspect_autopilot_health(tmp_path)
        assert report.healthy is False
        assert report.status == "corrupt_state"

    def test_inspect_health_rejects_invalid_pid_types(self, tmp_path: Path) -> None:
        state_file = tmp_path / DAEMON_STATE_REL_PATH
        state_file.parent.mkdir(parents=True, exist_ok=True)
        for bad_pid in (True, 0, -5, "123", 12.5, None):
            state_file.write_text(json.dumps({"pid": bad_pid, "status": "running"}), encoding="utf-8")
            report = inspect_autopilot_health(tmp_path)
            assert report.healthy is False
            assert report.status == "missing_pid"
            assert report.pid is None

    def test_inspect_health_stale_and_healthy_heartbeat(self, tmp_path: Path) -> None:
        state_file = tmp_path / DAEMON_STATE_REL_PATH
        state_file.parent.mkdir(parents=True, exist_ok=True)
        now = 1_700_000_000.0
        state_file.write_text(
            json.dumps({"pid": 4242, "status": "running", "last_heartbeat_epoch": now - 200.0}),
            encoding="utf-8",
        )
        stale = inspect_autopilot_health(
            tmp_path,
            stale_threshold_sec=60.0,
            pid_alive_fn=lambda _p: True,
            now_epoch=now,
        )
        assert stale.healthy is False
        assert stale.status == "stale_heartbeat"

        fresh = inspect_autopilot_health(
            tmp_path,
            stale_threshold_sec=300.0,
            pid_alive_fn=lambda _p: True,
            now_epoch=now,
        )
        assert fresh.healthy is True
        assert fresh.status == "healthy"
        assert fresh.pid == 4242

    def test_load_watchdog_state_fails_closed_on_bad_int_fields(self, tmp_path: Path) -> None:
        wd_file = tmp_path / WATCHDOG_STATE_REL_PATH
        wd_file.parent.mkdir(parents=True, exist_ok=True)
        wd_file.write_text(
            json.dumps({
                "consecutive_failures": "not-an-int",
                "total_restarts": True,
                "total_evictions": -7,
                "restart_timestamps": [100.0, "bad", None, float("nan")],
                "circuit_open": True,
            }),
            encoding="utf-8",
        )
        state = load_watchdog_state(tmp_path)
        assert state.consecutive_failures == 0
        assert state.total_restarts == 0
        assert state.total_evictions == 0
        assert state.restart_timestamps == [100.0]
        assert state.circuit_open is True

    def test_watchdog_state_round_trip(self, tmp_path: Path) -> None:
        original = WatchdogState(
            consecutive_failures=2,
            restart_timestamps=[10.0, 20.0],
            next_allowed_restart_epoch=50.0,
            last_check_epoch=40.0,
            last_action="respawned",
            last_reason="process_dead",
            total_restarts=3,
            total_evictions=1,
            circuit_open=False,
        )
        save_watchdog_state(tmp_path, original)
        loaded = load_watchdog_state(tmp_path)
        assert loaded.to_dict() == original.to_dict()

    def test_quarantine_and_rescue_corrupt_state_files(self, tmp_path: Path) -> None:
        daemon_file = tmp_path / DAEMON_STATE_REL_PATH
        daemon_file.parent.mkdir(parents=True, exist_ok=True)
        daemon_file.write_bytes(b'{"pid": 1}\x00\x00')

        wd_file = tmp_path / WATCHDOG_STATE_REL_PATH
        wd_file.parent.mkdir(parents=True, exist_ok=True)
        wd_file.write_text("[]", encoding="utf-8")

        receipts = rescue_corrupt_daemon_states(tmp_path, now_epoch=1700000123.0)
        assert len(receipts) == 2
        assert all(r.corrupted and r.reconstructed for r in receipts)
        assert all(r.quarantined_path and Path(r.quarantined_path).exists() for r in receipts)

        repaired_daemon = json.loads(daemon_file.read_text(encoding="utf-8"))
        assert repaired_daemon["status"] == "recovered_from_corrupt"
        assert repaired_daemon["pid"] is None

        valid_receipt = quarantine_and_repair_state_file(wd_file, WatchdogState().to_dict())
        assert valid_receipt.corrupted is False
        assert valid_receipt.reason == "valid"


class TestWindowsNoWindowSpawn:
    """Ensure Windows Tier 3 fallback includes WIN32_CREATE_NO_WINDOW."""

    def test_spawn_win32_tier3_includes_create_no_window(self) -> None:
        seen_flags: list[int] = []

        class _FakeProc:
            pid = 54321
            _handle = None

        def _fake_popen(*_args: Any, **kwargs: Any) -> _FakeProc:
            seen_flags.append(int(kwargs.get("creationflags", 0)))
            if len(seen_flags) == 1:
                raise PermissionError("breakaway denied")
            return _FakeProc()

        receipt = spawn_immortal_process(
            ["python", "-c", "pass"],
            platform="win32",
            popen_fn=_fake_popen,
            cim_broker_fn=lambda _cmd, _cwd: None,
            schtasks_broker_fn=lambda _cmd, _cwd: None,
        )
        assert receipt.ok is True
        assert receipt.escape_method == "win32_detached_in_job"
        assert len(seen_flags) == 2
        assert all(flag & WIN32_CREATE_NO_WINDOW for flag in seen_flags)


class TestHeartbeatSupervisorFacade:
    """Verify heartbeat_supervisor facade exposes run_guarded_fast_tick cleanly."""

    def test_facade_exports_and_run_guarded_fast_tick_callable(self) -> None:
        assert callable(heartbeat_supervisor.run_guarded_fast_tick)
        assert isinstance(heartbeat_supervisor.__all__, list)
        assert callable(immortality.inspect_autopilot_health)
