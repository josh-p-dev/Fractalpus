"""Behavioral edge-case tests for autopilot daemon_supervisor and immortality fail-closed guards."""

from __future__ import annotations

import math
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from fractalpus.autopilot import daemon_supervisor, immortality


class TestDaemonSupervisorFailClosed:
    """Fail-closed validation tests for AutopilotDaemonSupervisor and helpers."""

    @pytest.mark.parametrize(
        "bad_value",
        [float("nan"), float("inf"), float("-inf"), True, False, "bad"],
    )
    def test_init_rejects_non_finite_interval(self, tmp_path: Path, bad_value: object) -> None:
        with pytest.raises(ValueError, match="interval_seconds"):
            daemon_supervisor.AutopilotDaemonSupervisor(
                repo_dir=tmp_path,
                interval_seconds=bad_value,  # type: ignore[arg-type]
                subsystems=("heartbeat",),
            )

    @pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf")])
    def test_init_rejects_non_finite_cadence_and_timeout(
        self, tmp_path: Path, bad_value: float
    ) -> None:
        with pytest.raises(ValueError, match="cadences"):
            daemon_supervisor.AutopilotDaemonSupervisor(
                repo_dir=tmp_path,
                cadences={"heartbeat": bad_value},
                subsystems=("heartbeat",),
            )
        with pytest.raises(ValueError, match="subsystem_timeout_seconds"):
            daemon_supervisor.AutopilotDaemonSupervisor(
                repo_dir=tmp_path,
                subsystem_timeout_seconds=bad_value,
                subsystems=("heartbeat",),
            )
        with pytest.raises(ValueError, match="subsystem_timeouts"):
            daemon_supervisor.AutopilotDaemonSupervisor(
                repo_dir=tmp_path,
                subsystem_timeouts={"heartbeat": bad_value},
                subsystems=("heartbeat",),
            )
        with pytest.raises(ValueError, match="subsystem_lease_ttl_seconds"):
            daemon_supervisor.AutopilotDaemonSupervisor(
                repo_dir=tmp_path,
                subsystem_lease_ttl_seconds=bad_value,
                subsystems=("heartbeat",),
            )
        with pytest.raises(ValueError, match="subsystem_lease_ttls"):
            daemon_supervisor.AutopilotDaemonSupervisor(
                repo_dir=tmp_path,
                subsystem_lease_ttls={"heartbeat": bad_value},
                subsystems=("heartbeat",),
            )
        with pytest.raises(ValueError, match="local_upgrade_debounce_seconds"):
            daemon_supervisor.AutopilotDaemonSupervisor(
                repo_dir=tmp_path,
                local_upgrade_debounce_seconds=bad_value,
                subsystems=("heartbeat",),
            )

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (None, None),
            (True, None),
            (False, None),
            (0, None),
            (-1, None),
            (0x7FFFFFFF + 1, None),
            ("", None),
            ("abc", None),
            ("123", 123),
            (456, 456),
            (0x7FFFFFFF, 0x7FFFFFFF),
        ],
    )
    def test_parse_valid_pid_boundaries(self, raw: object, expected: int | None) -> None:
        assert daemon_supervisor._parse_valid_pid(raw) == expected

    def test_read_json_fails_closed_on_truncated_json(self, tmp_path: Path) -> None:
        corrupt = tmp_path / "state.json"
        corrupt.write_text('{"pid": 123', encoding="utf-8")
        sentinel = {"fallback": True}
        assert daemon_supervisor._read_json(corrupt, sentinel) is sentinel
        assert daemon_supervisor._read_json(tmp_path / "missing.json", sentinel) is sentinel


class TestImmortalityFailClosed:
    """Fail-closed validation tests for immortality timers, backoffs, and PIDs."""

    @pytest.mark.parametrize("bad_pid", [None, True, False, 0, -42, "123"])
    def test_terminate_process_tree_rejects_invalid_pid(self, bad_pid: object) -> None:
        ok, err = immortality.terminate_process_tree(bad_pid, platform="win32")
        assert ok is False
        assert err is not None

    def test_terminate_process_tree_rejects_self_pid(self) -> None:
        ok, err = immortality.terminate_process_tree(os.getpid(), platform="win32")
        assert ok is False
        assert err is not None

    @pytest.mark.parametrize("bad_timeout", [float("nan"), float("inf"), float("-inf")])
    def test_terminate_process_tree_sanitizes_non_finite_timeout(self, bad_timeout: float) -> None:
        seen: list[float] = []

        def fake_runner(cmd: list[str], timeout: float) -> SimpleNamespace:
            seen.append(timeout)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        fake_pid = os.getpid() + 100000
        ok, err = immortality.terminate_process_tree(
            fake_pid,
            platform="win32",
            runner_fn=fake_runner,
            timeout=bad_timeout,
        )
        assert ok is True
        assert err is None
        assert len(seen) == 1
        assert math.isfinite(seen[0])
        assert seen[0] == pytest.approx(5.0)

    def test_resolve_gh_timeout_seconds_sanitizes_non_finite_config(self) -> None:
        cfg = immortality.LoadAwareTimeoutConfig(
            base_timeout_sec=float("nan"),
            load_floor_sec=float("inf"),
        )
        resolved = immortality.resolve_gh_timeout_seconds(
            {"cpu_percent": 0.0, "free_ram_gb": 64.0},
            config=cfg,
        )
        assert math.isfinite(resolved)
        assert resolved > 0.0

    def test_inspect_autopilot_health_handles_corrupt_json_and_non_finite_thresholds(
        self, tmp_path: Path
    ) -> None:
        state_file = tmp_path / ".ops" / "autopilot_daemon.json"
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text("{corrupt", encoding="utf-8")

        report = immortality.inspect_autopilot_health(
            tmp_path,
            now_epoch=float("nan"),
            stale_threshold_sec=float("inf"),
        )
        assert report.healthy is False
        assert math.isfinite(report.stale_threshold_sec)
        assert report.stale_threshold_sec == pytest.approx(immortality.DEFAULT_STALE_THRESHOLD_SEC)

    def test_ensure_autopilot_alive_survives_huge_consecutive_failures_and_non_finite_params(
        self, tmp_path: Path
    ) -> None:
        watchdog_path = tmp_path / immortality.WATCHDOG_STATE_REL_PATH
        immortality.atomic_write_json(
            watchdog_path,
            {
                "consecutive_failures": 10000,
                "restart_timestamps": [],
                "next_allowed_restart_epoch": 0.0,
                "last_check_epoch": 0.0,
                "last_action": "restart",
                "last_reason": "test",
                "total_restarts": 10000,
                "total_evictions": 0,
                "circuit_open": False,
            },
        )
        result = immortality.ensure_autopilot_alive(
            tmp_path,
            respawn_cmd=["python", "-c", "pass"],
            now_epoch=float("nan"),
            window_sec=float("inf"),
            backoff_base_sec=float("nan"),
            backoff_max_sec=float("inf"),
            spawn_fn=lambda *a, **kw: immortality.SpawnReceipt(
                ok=False,
                pid=None,
                escape_method="none",
                breakaway_requested=False,
                breakaway_applied=False,
                job_independent=False,
                error="simulated_failure",
            ),
        )
        assert isinstance(result, dict)
        state = result.get("state") or result
        if isinstance(state, dict) and "next_allowed_restart_epoch" in state:
            assert math.isfinite(float(state["next_allowed_restart_epoch"]))
