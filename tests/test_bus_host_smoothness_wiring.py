"""Behavioral tests for bus host-smoothness wiring (Issue #4798, Epic #4797)."""

from __future__ import annotations

import sys
import time
from types import SimpleNamespace

import pytest

from fractalpus.bus import launch as bus_launch
from fractalpus.runtime.host_smoothness_governor import (
    BELOW_NORMAL_PRIORITY_CLASS,
    HeadroomSnapshot,
    get_process_priority_class,
)
from fractalpus.subprocess_utils import (
    WIN32_BELOW_NORMAL_PRIORITY_CLASS,
    WIN32_CREATE_NEW_CONSOLE,
    WIN32_CREATE_NO_WINDOW,
    WIN32_DETACHED_PROCESS,
    spawn_managed_subprocess,
    windows_silent_subprocess_kwargs,
)


def _make_sampler(readings: list[tuple[float, float]]):
    """Return a deterministic HeadroomSnapshot sampler cycling through readings."""
    iterator = iter(readings)
    last = readings[-1]

    def _sample() -> HeadroomSnapshot:
        nonlocal last
        try:
            cpu_pct, ram_pct = next(iterator)
            last = (cpu_pct, ram_pct)
        except StopIteration:
            cpu_pct, ram_pct = last
        return HeadroomSnapshot(
            cpu_pct=cpu_pct,
            ram_pct=ram_pct,
            source="test_deterministic_sampler",
            timestamp=time.monotonic(),
        )

    return _sample


# ---------------------------------------------------------------------------
# 1. windows_silent_subprocess_kwargs()
# ---------------------------------------------------------------------------


class TestWindowsSilentSubprocessKwargs:
    def test_win32_defaults_include_below_normal_and_no_window_and_strip_conflicts(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("FRACTALPUS_SUBPROCESS_NORMAL_PRIORITY", raising=False)
        conflicting = WIN32_DETACHED_PROCESS | WIN32_CREATE_NEW_CONSOLE
        kwargs = windows_silent_subprocess_kwargs(
            creationflags=conflicting,
            platform="win32",
        )
        flags = kwargs["creationflags"]

        assert flags & WIN32_BELOW_NORMAL_PRIORITY_CLASS == WIN32_BELOW_NORMAL_PRIORITY_CLASS
        assert WIN32_BELOW_NORMAL_PRIORITY_CLASS == 0x00004000
        assert flags & WIN32_CREATE_NO_WINDOW == WIN32_CREATE_NO_WINDOW
        assert flags & WIN32_DETACHED_PROCESS == 0
        assert flags & WIN32_CREATE_NEW_CONSOLE == 0

    def test_win32_explicit_below_normal_false_opts_out_priority_keeps_no_window(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("FRACTALPUS_SUBPROCESS_NORMAL_PRIORITY", raising=False)
        kwargs = windows_silent_subprocess_kwargs(
            platform="win32",
            below_normal=False,
        )
        flags = kwargs["creationflags"]

        assert flags & WIN32_BELOW_NORMAL_PRIORITY_CLASS == 0
        assert flags & WIN32_CREATE_NO_WINDOW == WIN32_CREATE_NO_WINDOW

    def test_win32_env_opt_out_and_explicit_override(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FRACTALPUS_SUBPROCESS_NORMAL_PRIORITY", "1")

        env_opt_out = windows_silent_subprocess_kwargs(platform="win32")
        assert env_opt_out["creationflags"] & WIN32_BELOW_NORMAL_PRIORITY_CLASS == 0
        assert env_opt_out["creationflags"] & WIN32_CREATE_NO_WINDOW == WIN32_CREATE_NO_WINDOW

        explicit_override = windows_silent_subprocess_kwargs(
            platform="win32",
            below_normal=True,
        )
        assert (
            explicit_override["creationflags"] & WIN32_BELOW_NORMAL_PRIORITY_CLASS
            == WIN32_BELOW_NORMAL_PRIORITY_CLASS
        )

    def test_non_win32_does_not_inject_win32_flags(self) -> None:
        kwargs = windows_silent_subprocess_kwargs(platform="linux")
        assert kwargs == {}


# ---------------------------------------------------------------------------
# 2. Real OS child subprocess priority & Job Object isolation (Windows)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    sys.platform != "win32",
    reason="Windows-only priority & Job Object test",
)
class TestRealManagedSubprocessWindows:
    def test_default_spawn_sets_below_normal_and_job_object_kills_child(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("FRACTALPUS_SUBPROCESS_NORMAL_PRIORITY", raising=False)
        monkeypatch.delenv("FRACTALPUS_SUBPROCESS_NO_JOB_OBJECT", raising=False)

        managed = spawn_managed_subprocess(
            [sys.executable, "-c", "import time; time.sleep(30)"]
        )
        try:
            priority = get_process_priority_class(managed.pid)
            assert priority == BELOW_NORMAL_PRIORITY_CLASS
            assert BELOW_NORMAL_PRIORITY_CLASS == 0x00004000

            assert managed.job_guard is not None
            assert managed.job_guard.handle is not None

            managed.job_guard.close()
            exit_code = managed.wait(timeout=5.0)
            assert exit_code is not None
            assert managed.poll() is not None
        finally:
            if managed.poll() is None:
                managed.terminate()
                managed.wait(timeout=5.0)
            managed.close()

    def test_explicit_below_normal_false_spawns_without_below_normal_priority(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("FRACTALPUS_SUBPROCESS_NORMAL_PRIORITY", raising=False)
        monkeypatch.delenv("FRACTALPUS_SUBPROCESS_NO_JOB_OBJECT", raising=False)

        managed = spawn_managed_subprocess(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            below_normal=False,
        )
        try:
            priority = get_process_priority_class(managed.pid)
            assert priority != BELOW_NORMAL_PRIORITY_CLASS
            assert managed.job_guard is not None
            assert managed.job_guard.handle is not None

            managed.close()
            exit_code = managed.wait(timeout=5.0)
            assert exit_code is not None
            assert managed.poll() is not None
        finally:
            if managed.poll() is None:
                managed.terminate()
                managed.wait(timeout=5.0)
            managed.close()


# ---------------------------------------------------------------------------
# 3. fractalpus/bus/launch.py live OS headroom admission
# ---------------------------------------------------------------------------


class TestBusLaunchHeadroomAdmission:
    def test_admit_launch_headroom_waits_under_cpu_pressure_then_admits(self) -> None:
        sleeps: list[float] = []
        sampler = _make_sampler([(88.5, 45.0), (84.0, 45.0), (42.0, 45.0)])

        decision = bus_launch._admit_launch_headroom(
            sampler=sampler,
            sleep_fn=sleeps.append,
        )

        assert decision is not None
        assert decision.admitted is True
        assert decision.cpu_pct == pytest.approx(42.0)
        assert len(sleeps) == 2
        assert all(duration > 0 for duration in sleeps)

    def test_admit_launch_headroom_waits_under_ram_pressure_then_admits(self) -> None:
        sleeps: list[float] = []
        sampler = _make_sampler([(20.0, 89.0), (20.0, 60.0)])

        decision = bus_launch._admit_launch_headroom(
            sampler=sampler,
            sleep_fn=sleeps.append,
        )

        assert decision is not None
        assert decision.admitted is True
        assert decision.ram_pct == pytest.approx(60.0)
        assert len(sleeps) == 1
        assert sleeps[0] > 0

    def test_cmd_launch_invokes_headroom_admission_before_delegating(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        events: list[str] = []
        sleeps: list[float] = []
        sampler = _make_sampler([(91.0, 40.0), (35.0, 40.0)])
        sentinel_args = SimpleNamespace(manifest="dummy.json")

        def _sleep_and_record(seconds: float) -> None:
            sleeps.append(seconds)
            events.append("backoff")

        def _fake_cmd_launch_impl(args: object) -> str:
            events.append("delegate")
            assert args is sentinel_args
            return "launched-batch"

        monkeypatch.setattr(bus_launch, "_cmd_launch_impl", _fake_cmd_launch_impl)

        result = bus_launch.cmd_launch(
            sentinel_args,
            sampler=sampler,
            sleep_fn=_sleep_and_record,
        )

        assert result == "launched-batch"
        assert len(sleeps) == 1
        assert sleeps[0] > 0
        assert events == ["backoff", "delegate"]

    def test_cmd_launch_one_invokes_headroom_admission_before_delegating(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        events: list[str] = []
        sleeps: list[float] = []
        sampler = _make_sampler([(25.0, 90.0), (25.0, 50.0)])
        sentinel_args = SimpleNamespace(role="worker")

        def _sleep_and_record(seconds: float) -> None:
            sleeps.append(seconds)
            events.append("backoff")

        def _fake_cmd_launch_one_runner(args: object) -> str:
            events.append("delegate")
            assert args is sentinel_args
            return "launched-one"

        monkeypatch.setattr(
            bus_launch, "_cmd_launch_one_runner", _fake_cmd_launch_one_runner
        )

        result = bus_launch.cmd_launch_one(
            sentinel_args,
            sampler=sampler,
            sleep_fn=_sleep_and_record,
        )

        assert result == "launched-one"
        assert len(sleeps) == 1
        assert sleeps[0] > 0
        assert events == ["backoff", "delegate"]

    def test_env_disable_headroom_admission_opts_out_when_uninjected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FRACTALPUS_DISABLE_HEADROOM_ADMISSION", "1")
        decision = bus_launch._admit_launch_headroom()
        assert decision is None
