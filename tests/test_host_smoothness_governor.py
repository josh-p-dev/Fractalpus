"""Behavioral verification tests for Host-Smoothness OS Governor (Issue #4779)."""

from __future__ import annotations

import inspect
import sys
import time

import pytest

import fractalpus.runtime.host_smoothness_governor as governor_module
from fractalpus.runtime import (
    BELOW_NORMAL_PRIORITY_CLASS,
    DEFAULT_CPU_THRESHOLD_PCT,
    DEFAULT_RAM_THRESHOLD_PCT,
    HeadroomSnapshot,
    HostSmoothnessGovernor,
    JobObjectGuard,
    get_process_priority_class,
    sample_os_headroom,
)


def test_zero_invented_slot_caps_in_module_source() -> None:
    """Governor must rely strictly on live OS headroom with zero arbitrary slot caps."""
    source = inspect.getsource(governor_module)
    for forbidden in ("HARD_CAP_", "MAX_WORKERS", "clamp_worker_concurrency"):
        assert forbidden not in source


def test_live_os_headroom_snapshot_sanity() -> None:
    """Real live OS headroom reading returns valid percentages."""
    snap = sample_os_headroom(sample_interval_seconds=0.02)
    assert 0.0 <= snap.cpu_pct <= 100.0
    assert 0.0 <= snap.ram_pct <= 100.0
    assert snap.timestamp > 0.0
    if sys.platform == "win32":
        assert snap.source == "win32"


def test_admission_thresholds_deterministic() -> None:
    """Admits strictly when CPU < 80.0% AND RAM < 78.0%; otherwise returns backpressure."""
    gov = HostSmoothnessGovernor()
    assert gov.cpu_threshold_pct == DEFAULT_CPU_THRESHOLD_PCT == 80.0
    assert gov.ram_threshold_pct == DEFAULT_RAM_THRESHOLD_PCT == 78.0

    # Admitted below both thresholds
    ok = gov.evaluate_snapshot(
        HeadroomSnapshot(cpu_pct=42.5, ram_pct=61.0, source="test", timestamp=1.0)
    )
    assert ok.admitted is True
    assert ok.wait_seconds == 0.0
    assert ok.reason == "ok"

    # Rejected at CPU boundary (80.0%)
    cpu_hit = gov.evaluate_snapshot(
        HeadroomSnapshot(cpu_pct=80.0, ram_pct=50.0, source="test", timestamp=2.0)
    )
    assert cpu_hit.admitted is False
    assert cpu_hit.reason == "cpu_pressure"
    assert cpu_hit.wait_seconds > 0.0

    # Rejected at RAM boundary (78.0%)
    ram_hit = gov.evaluate_snapshot(
        HeadroomSnapshot(cpu_pct=30.0, ram_pct=78.0, source="test", timestamp=3.0)
    )
    assert ram_hit.admitted is False
    assert ram_hit.reason == "ram_pressure"
    assert ram_hit.wait_seconds > 0.0

    # Rejected when both are over threshold
    both_hit = gov.evaluate_snapshot(
        HeadroomSnapshot(cpu_pct=95.0, ram_pct=91.0, source="test", timestamp=4.0)
    )
    assert both_hit.admitted is False
    assert both_hit.reason == "cpu_and_ram_pressure"
    assert both_hit.wait_seconds >= cpu_hit.wait_seconds


def test_wait_for_admission_recovers_on_headroom_relief() -> None:
    """wait_for_admission backs off until live headroom drops below thresholds."""
    readings = iter(
        [
            HeadroomSnapshot(cpu_pct=90.0, ram_pct=60.0, source="test", timestamp=1.0),
            HeadroomSnapshot(cpu_pct=85.0, ram_pct=60.0, source="test", timestamp=2.0),
            HeadroomSnapshot(cpu_pct=45.0, ram_pct=60.0, source="test", timestamp=3.0),
        ]
    )
    slept: list[float] = []
    gov = HostSmoothnessGovernor(headroom_reader=lambda: next(readings))
    decision = gov.wait_for_admission(timeout_seconds=5.0, sleep_fn=slept.append)

    assert decision.admitted is True
    assert decision.reason == "ok"
    assert len(slept) == 2
    assert all(s > 0.0 for s in slept)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only Win32 Job Object & priority test")
def test_windows_live_subprocess_priority_and_job_object_kill() -> None:
    """Real live Windows subprocess: verifies BELOW_NORMAL_PRIORITY_CLASS and Job Object teardown."""
    gov = HostSmoothnessGovernor()
    managed = gov.spawn(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        no_window=True,
    )
    try:
        assert managed.poll() is None
        assert managed.job_guard is not None
        assert managed.job_guard.handle is not None

        # (a) Verify Win32 GetPriorityClass equals BELOW_NORMAL_PRIORITY_CLASS (0x00004000)
        priority = get_process_priority_class(managed.pid)
        assert priority == BELOW_NORMAL_PRIORITY_CLASS

        # (b) Closing the Job Object handle deterministically kills the live child
        managed.job_guard.close()
        assert managed.job_guard.closed is True

        exit_code = managed.wait(timeout=5.0)
        assert exit_code is not None
        assert managed.poll() is not None
    finally:
        managed.close()


def test_job_object_guard_idempotent_close() -> None:
    """JobObjectGuard can be closed multiple times safely."""
    with JobObjectGuard() as guard:
        if sys.platform == "win32":
            assert guard.handle is not None
    assert guard.closed is True
    guard.close()
    assert guard.closed is True


def test_managed_subprocess_context_manager_terminates_live_child() -> None:
    """Cross-platform context manager kills a sleeping child cleanly on exit."""
    gov = HostSmoothnessGovernor()
    start = time.monotonic()
    with gov.spawn([sys.executable, "-c", "import time; time.sleep(30)"]) as proc:
        assert proc.poll() is None
    elapsed = time.monotonic() - start
    assert proc.poll() is not None
    assert elapsed < 10.0


def test_host_governor_cli_cell_live_json_and_discovery(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Drop-in CLI cell ``host-governor`` is auto-discovered and emits live headroom telemetry."""
    import json

    from fractalpus.commands import get_command_spec
    from fractalpus.commands.host_governor_cmd import main as host_governor_main

    spec = get_command_spec("host-governor")
    assert spec is not None
    assert spec.name == "host-governor"

    rc = host_governor_main(["--check", "--json", "--sample-interval", "0.02"])
    assert rc in (0, 1)

    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert isinstance(data["admitted"], bool)
    assert 0.0 <= data["cpu_pct"] <= 100.0
    assert 0.0 <= data["ram_pct"] <= 100.0
    assert data["source"] in ("win32", "procfs", "psutil")
    assert (rc == 0) is data["admitted"]

