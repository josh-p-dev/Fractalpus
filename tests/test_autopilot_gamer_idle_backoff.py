"""Tests for F2-1 (#7086): adaptive idle backoff, Windows background priority, and game-detect auto-pause."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from fractalpus.autopilot.adaptive_scheduler import (
    GAME_PAUSE_INTERVAL_SECONDS,
    IDLE_BACKOFF_SCHEDULE,
    QUNS_BUSY,
    QUNS_PRESENTATION_MODE,
    QUNS_RUNNING_D3D_FULL_SCREEN,
    AdaptiveScheduler,
    compute_idle_backoff_interval,
    is_fullscreen_or_game_active,
)
from fractalpus.autopilot.daemon_supervisor import (
    WIN32_BELOW_NORMAL_PRIORITY_CLASS,
    WIN32_PROCESS_MODE_BACKGROUND_BEGIN,
    apply_windows_background_priority,
)
from fractalpus.autopilot.multi_repo_hub import (
    MultiRepoAutopilotHub,
    enroll_repo,
)


class TestAdaptiveIdleBackoff:
    """Verify progressive 0.25 -> 5 -> 30 -> 60 backoff and immediate active reset."""

    def test_schedule_ramp_and_cap(self) -> None:
        assert IDLE_BACKOFF_SCHEDULE == (0.25, 5.0, 30.0, 60.0)
        assert compute_idle_backoff_interval(0, 0) == 0.25
        assert compute_idle_backoff_interval(0, 1) == 5.0
        assert compute_idle_backoff_interval(0, 2) == 30.0
        assert compute_idle_backoff_interval(0, 3) == 60.0
        assert compute_idle_backoff_interval(0, 10) == 60.0

    def test_active_resets_immediately(self) -> None:
        assert compute_idle_backoff_interval(3, 5, base_interval=0.25) == 0.25
        sched = AdaptiveScheduler(backoff_schedule=IDLE_BACKOFF_SCHEDULE)
        assert sched.current_interval == 0.25
        assert sched.record_idle() == 5.0
        assert sched.record_idle() == 30.0
        assert sched.record_idle() == 60.0
        assert sched.record_idle() == 60.0
        assert sched.record_activity() == 0.25
        assert sched.idle_streak == 0

    def test_game_active_clamps_to_ceiling(self) -> None:
        assert (
            compute_idle_backoff_interval(2, 0, base_interval=0.25, game_active=True)
            >= GAME_PAUSE_INTERVAL_SECONDS
        )


class TestWindowsBackgroundPriority:
    """Verify stdlib ctypes priority lowering and safe fallbacks."""

    def test_non_windows_skips_gracefully(self) -> None:
        res = apply_windows_background_priority(platform="linux")
        assert res["applied"] is False
        assert res["reason"] == "non_windows"
        assert res["priority_class"] is None
        assert res["background_mode"] is False

    def test_background_begin_success(self) -> None:
        calls: list[tuple[int, int]] = []

        def _set_prio(handle: int, cls: int) -> int:
            calls.append((handle, cls))
            return 1

        fake_k32 = SimpleNamespace(GetCurrentProcess=lambda: 99, SetPriorityClass=_set_prio)
        res = apply_windows_background_priority(platform="win32", kernel32=fake_k32)
        assert res == {
            "applied": True,
            "reason": "process_mode_background_begin",
            "priority_class": WIN32_PROCESS_MODE_BACKGROUND_BEGIN,
            "background_mode": True,
        }
        assert calls == [(99, WIN32_PROCESS_MODE_BACKGROUND_BEGIN)]

    def test_fallback_to_below_normal(self) -> None:
        calls: list[int] = []

        def _set_prio(_handle: int, cls: int) -> int:
            calls.append(cls)
            return 1 if cls == WIN32_BELOW_NORMAL_PRIORITY_CLASS else 0

        fake_k32 = SimpleNamespace(GetCurrentProcess=lambda: 42, SetPriorityClass=_set_prio)
        res = apply_windows_background_priority(platform="win32", kernel32=fake_k32)
        assert res == {
            "applied": True,
            "reason": "below_normal_fallback",
            "priority_class": WIN32_BELOW_NORMAL_PRIORITY_CLASS,
            "background_mode": False,
        }
        assert calls == [WIN32_PROCESS_MODE_BACKGROUND_BEGIN, WIN32_BELOW_NORMAL_PRIORITY_CLASS]

    def test_exception_handled_gracefully(self) -> None:
        def _boom() -> int:
            raise OSError("access denied")

        fake_k32 = SimpleNamespace(GetCurrentProcess=_boom)
        res = apply_windows_background_priority(platform="win32", kernel32=fake_k32)
        assert res["applied"] is False
        assert res["reason"] == "error:OSError"


class TestGameDetectionAutoPause:
    """Verify injectable probe and SHQueryUserNotificationState handling."""

    @pytest.mark.parametrize(
        "quns_state,expected",
        [
            (1, False),
            (QUNS_BUSY, True),
            (QUNS_RUNNING_D3D_FULL_SCREEN, True),
            (QUNS_PRESENTATION_MODE, True),
            (None, False),
        ],
    )
    def test_sh_query_states(self, quns_state: int | None, expected: bool) -> None:
        assert is_fullscreen_or_game_active(sh_query_fn=lambda: quns_state) is expected

    def test_non_windows_returns_false(self) -> None:
        assert is_fullscreen_or_game_active(platform="darwin") is False

    def test_probe_error_returns_false(self) -> None:
        def _raise() -> int | None:
            raise ValueError("bad state")

        assert is_fullscreen_or_game_active(sh_query_fn=_raise) is False

    def test_scheduler_auto_pauses_and_resumes(self) -> None:
        flag = {"gaming": True}
        sched = AdaptiveScheduler(
            backoff_schedule=IDLE_BACKOFF_SCHEDULE,
            game_state_probe=lambda: flag["gaming"],
            game_pause_interval=60.0,
            wall_clock=lambda: 10.0,
            cpu_clock=lambda: 0.0,
            rss_sampler=lambda: 50.0,
        )
        assert sched._effective_interval_seconds() == 60.0
        assert sched.is_game_pause_active is True
        assert sched.snapshot()["game_pause_active"] is True

        flag["gaming"] = False
        assert sched._effective_interval_seconds() == 0.25
        assert sched.is_game_pause_active is False


class TestMultiRepoHubIntegration:
    """Verify MultiRepoAutopilotHub integrates idle backoff, priority lowering, and timeout clamp."""

    def test_hub_uses_idle_schedule_and_priority_status(self, tmp_path: Path) -> None:
        state_path = tmp_path / "hub" / "autopilot_hub.json"
        hub = MultiRepoAutopilotHub(
            state_path=state_path,
            poll_interval=0.25,
            tick_fn=lambda _r, _e: {"status": "running"},
            game_state_probe=lambda: False,
            enable_rsi_flywheel=False,
            enable_cross_repo_smartscript_sync=False,
        )
        assert hub.scheduler is not None
        assert hub.scheduler.config.backoff_schedule == IDLE_BACKOFF_SCHEDULE

        with patch(
            "fractalpus.autopilot.daemon_supervisor.apply_windows_background_priority",
            return_value={
                "applied": True,
                "reason": "below_normal_fallback",
                "priority_class": WIN32_BELOW_NORMAL_PRIORITY_CLASS,
                "background_mode": False,
            },
        ):
            summary = hub.run_forever(max_cycles=2)

        assert summary["ok"] is True
        assert summary["cycles"] == 2
        assert summary["priority_status"]["applied"] is True
        assert summary["idle_streak"] == 2
        assert summary["current_interval"] == 30.0

    def test_timeout_backs_off_at_least_effective_timeout(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo_a"
        repo.mkdir()
        state_path = tmp_path / "hub" / "autopilot_hub.json"
        enroll_repo(repo, interval=5.0, state_path=state_path)

        hub = MultiRepoAutopilotHub(
            state_path=state_path,
            repo_tick_timeout=30.0,
            enable_rsi_flywheel=False,
            enable_cross_repo_smartscript_sync=False,
        )
        with patch.object(
            hub,
            "_invoke_repo_tick_isolated",
            return_value=(None, TimeoutError("previous repo tick still running (> 30.000s)"), True),
        ):
            receipts = hub.run_once()

        assert len(receipts) == 1
        assert receipts[0]["timed_out"] is True
        assert receipts[0]["next_delay_s"] >= 30.0
