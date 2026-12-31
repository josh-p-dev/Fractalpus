"""Behavioral tests for the Cross-Project Live OS Headroom Broker."""

from __future__ import annotations

import inspect
import json
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.commands import host_governor_cmd
from fractalpus.runtime import headroom_broker
from fractalpus.runtime.headroom_broker import (
    DEFAULT_CPU_DEFER_PCT,
    DEFAULT_CPU_PACE_PCT,
    DEFAULT_GPU_DEFER_PCT,
    DEFAULT_GPU_PACE_PCT,
    DEFAULT_RAM_DEFER_PCT,
    DEFAULT_RAM_PACE_PCT,
    DEFAULT_VRAM_DEFER_PCT,
    DEFAULT_VRAM_PACE_PCT,
    CrossProjectHeadroomBroker,
    GpuHeadroomReading,
    HeadroomBroker,
    HeadroomBrokerDecision,
    MachineHeadroomSample,
    RetryAfterWindow,
    evaluate_headroom_decision,
    sample_machine_headroom,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


def _make_sample(
    *,
    cpu_pct: float = 20.0,
    ram_pct: float = 35.0,
    ram_available_mb: float = 16384.0,
    ram_total_mb: float = 32768.0,
    source: str = "win32",
    timestamp: float = 1000.0,
    gpu: GpuHeadroomReading | None = None,
    active_429_windows: tuple[RetryAfterWindow, ...] = (),
) -> MachineHeadroomSample:
    return MachineHeadroomSample(
        cpu_pct=cpu_pct,
        ram_pct=ram_pct,
        ram_available_mb=ram_available_mb,
        ram_total_mb=ram_total_mb,
        source=source,
        timestamp=timestamp,
        gpu=gpu,
        active_429_windows=active_429_windows,
    )


def _make_gpu(
    *,
    utilization_pct: float = 20.0,
    vram_used_mb: float = 2048.0,
    vram_total_mb: float = 16384.0,
) -> GpuHeadroomReading:
    vram_pct = (vram_used_mb / vram_total_mb * 100.0) if vram_total_mb > 0 else 0.0
    return GpuHeadroomReading(
        utilization_pct=utilization_pct,
        vram_used_mb=vram_used_mb,
        vram_total_mb=vram_total_mb,
        vram_utilization_pct=vram_pct,
    )


def test_live_os_telemetry_sampling() -> None:
    sample = sample_machine_headroom(sample_interval_seconds=0.02)
    assert isinstance(sample, MachineHeadroomSample)
    assert 0.0 <= sample.cpu_pct <= 100.0
    assert 0.0 <= sample.ram_pct <= 100.0
    assert sample.ram_total_mb > 0.0
    assert sample.ram_available_mb >= 0.0
    assert sample.source in ("win32", "procfs", "psutil")
    assert sample.timestamp > 0.0
    if sample.gpu is not None:
        assert isinstance(sample.gpu, GpuHeadroomReading)
        assert 0.0 <= sample.gpu.utilization_pct <= 100.0
        assert sample.gpu.vram_total_mb >= 0.0
        assert sample.gpu.vram_used_mb >= 0.0
        assert 0.0 <= sample.gpu.vram_utilization_pct <= 100.0


def test_429_retry_after_persistence_and_expiry_recovery(tmp_path: Path) -> None:
    state_file = tmp_path / "broker_state.json"
    now = [1000.0]

    def clock() -> float:
        return now[0]

    def green_sampler(windows: object) -> MachineHeadroomSample:
        return _make_sample(
            cpu_pct=15.0,
            ram_pct=25.0,
            timestamp=now[0],
            active_429_windows=tuple(windows),  # type: ignore[arg-type]
        )

    broker_a = CrossProjectHeadroomBroker(
        state_file=state_file,
        clock=clock,
        headroom_sampler=green_sampler,
    )
    broker_b = HeadroomBroker(
        state_file=state_file,
        clock=clock,
        headroom_sampler=green_sampler,
    )

    window = broker_a.record_rate_limit(
        provider="gemini",
        retry_after_seconds=30.0,
        reason="HTTP 429 quota spike",
        workspace="ws-alpha",
    )
    assert isinstance(window, RetryAfterWindow)
    assert window.retry_after_until == pytest.approx(1030.0)
    assert state_file.is_file()

    # Sibling broker sharing the same state file observes the 429 window.
    active = broker_b.active_rate_limits()
    assert any(w.provider == "gemini" for w in active)

    deferred = broker_b.request_admission(workspace="ws-beta", provider="gemini")
    assert isinstance(deferred, HeadroomBrokerDecision)
    assert deferred.action == "defer_with_retry_after"
    assert deferred.admitted is False
    assert deferred.retry_after_seconds > 0.0
    assert deferred.retry_after_seconds <= 30.0

    # A different provider is unaffected while gemini is in backoff.
    other_provider = broker_b.request_admission(
        workspace="ws-beta",
        provider="openai",
        acquire_lease=False,
    )
    assert other_provider.action == "admit"
    assert other_provider.admitted is True

    # Advance clock past retry_after_until -> recovery.
    now[0] = 1031.0
    assert broker_b.active_rate_limits() == ()
    recovered = broker_b.request_admission(workspace="ws-beta", provider="gemini")
    assert recovered.action == "admit"
    assert recovered.admitted is True
    assert recovered.retry_after_seconds == 0.0


def test_high_pressure_deferral_and_moderate_pressure_pace() -> None:
    cpu_high = _make_sample(cpu_pct=max(DEFAULT_CPU_DEFER_PCT + 5.0, 90.0), ram_pct=30.0)
    dec_cpu = evaluate_headroom_decision(cpu_high, workspace="ws-cpu")
    assert dec_cpu.action == "defer_with_retry_after"
    assert dec_cpu.admitted is False
    assert dec_cpu.retry_after_seconds > 0.0

    ram_high = _make_sample(cpu_pct=20.0, ram_pct=max(DEFAULT_RAM_DEFER_PCT + 5.0, 88.0))
    dec_ram = evaluate_headroom_decision(ram_high, workspace="ws-ram")
    assert dec_ram.action == "defer_with_retry_after"
    assert dec_ram.admitted is False
    assert dec_ram.retry_after_seconds > 0.0

    gpu_high = _make_sample(
        cpu_pct=20.0,
        ram_pct=30.0,
        gpu=_make_gpu(
            utilization_pct=max(DEFAULT_GPU_DEFER_PCT + 4.0, 95.0),
            vram_used_mb=4096.0,
            vram_total_mb=16384.0,
        ),
    )
    dec_gpu = evaluate_headroom_decision(gpu_high, workspace="ws-gpu")
    assert dec_gpu.action == "defer_with_retry_after"
    assert dec_gpu.admitted is False
    assert dec_gpu.retry_after_seconds > 0.0

    vram_high = _make_sample(
        cpu_pct=20.0,
        ram_pct=30.0,
        gpu=_make_gpu(
            utilization_pct=30.0,
            vram_used_mb=15360.0,
            vram_total_mb=16384.0,
        ),
    )
    assert vram_high.gpu is not None
    assert vram_high.gpu.vram_utilization_pct >= DEFAULT_VRAM_DEFER_PCT
    dec_vram = evaluate_headroom_decision(vram_high, workspace="ws-vram")
    assert dec_vram.action == "defer_with_retry_after"
    assert dec_vram.admitted is False
    assert dec_vram.retry_after_seconds > 0.0

    # Moderate pressure pacing scales smoothly with utilization.
    cpu_low_mod = _make_sample(
        cpu_pct=DEFAULT_CPU_PACE_PCT + 2.0,
        ram_pct=30.0,
    )
    cpu_high_mod = _make_sample(
        cpu_pct=DEFAULT_CPU_DEFER_PCT - 2.0,
        ram_pct=30.0,
    )
    pace_low = evaluate_headroom_decision(cpu_low_mod, workspace="ws-mod")
    pace_high = evaluate_headroom_decision(cpu_high_mod, workspace="ws-mod")
    assert pace_low.action == "pace"
    assert pace_low.admitted is False
    assert pace_low.retry_after_seconds > 0.0
    assert pace_high.action == "pace"
    assert pace_high.admitted is False
    assert pace_high.retry_after_seconds > pace_low.retry_after_seconds

    # Moderate GPU/VRAM pressure also paces rather than deferring.
    gpu_mod = _make_sample(
        cpu_pct=20.0,
        ram_pct=30.0,
        gpu=_make_gpu(
            utilization_pct=(DEFAULT_GPU_PACE_PCT + DEFAULT_GPU_DEFER_PCT) / 2.0,
            vram_used_mb=4096.0,
            vram_total_mb=16384.0,
        ),
    )
    pace_gpu = evaluate_headroom_decision(gpu_mod, workspace="ws-gpu-mod")
    assert pace_gpu.action == "pace"
    assert pace_gpu.admitted is False
    assert pace_gpu.retry_after_seconds > 0.0

    vram_mod = _make_sample(
        cpu_pct=20.0,
        ram_pct=30.0,
        gpu=_make_gpu(
            utilization_pct=25.0,
            vram_used_mb=(DEFAULT_VRAM_PACE_PCT + DEFAULT_VRAM_DEFER_PCT) / 2.0 * 163.84,
            vram_total_mb=16384.0,
        ),
    )
    pace_vram = evaluate_headroom_decision(vram_mod, workspace="ws-vram-mod")
    assert pace_vram.action == "pace"
    assert pace_vram.admitted is False
    assert pace_vram.retry_after_seconds > 0.0


def test_unbounded_admit_over_60_leases_and_no_invented_caps(tmp_path: Path) -> None:
    source_text = inspect.getsource(headroom_broker)
    for forbidden in ("HARD_CAP_", "MAX_WORKERS", "MAX_TABS", "clamp_"):
        assert forbidden not in source_text, f"Forbidden cap token {forbidden!r} found"

    state_file = tmp_path / "unbounded_state.json"
    now = [2000.0]
    broker = CrossProjectHeadroomBroker(
        state_file=state_file,
        clock=lambda: now[0],
        headroom_sampler=lambda windows: _make_sample(
            cpu_pct=12.0,
            ram_pct=28.0,
            timestamp=now[0],
            active_429_windows=tuple(windows),
        ),
    )

    lease_ids: list[str] = []
    for i in range(65):
        decision = broker.request_admission(workspace=f"ws-{i % 4}", acquire_lease=True)
        assert decision.action == "admit"
        assert decision.admitted is True
        assert decision.retry_after_seconds == 0.0
        assert decision.lease_id
        lease_ids.append(decision.lease_id)

    snapshot = broker.snapshot_state()
    assert snapshot["total_active_leases"] >= 65
    assert set(lease_ids).issubset(snapshot["leases"].keys())


def test_cross_project_fair_share_ttl_heartbeat_and_release(tmp_path: Path) -> None:
    state_file = tmp_path / "fair_share_state.json"
    now = [3000.0]
    current_sample = [_make_sample(cpu_pct=15.0, ram_pct=25.0, timestamp=now[0])]

    broker = CrossProjectHeadroomBroker(
        state_file=state_file,
        ttl_seconds=60.0,
        clock=lambda: now[0],
        headroom_sampler=lambda windows: MachineHeadroomSample(
            cpu_pct=current_sample[0].cpu_pct,
            ram_pct=current_sample[0].ram_pct,
            ram_available_mb=current_sample[0].ram_available_mb,
            ram_total_mb=current_sample[0].ram_total_mb,
            source=current_sample[0].source,
            timestamp=current_sample[0].timestamp,
            gpu=current_sample[0].gpu,
            active_429_windows=tuple(windows),
        ),
    )

    # Workspace A acquires 2 leases while headroom is green.
    dec_a1 = broker.request_admission(workspace="ws-a", acquire_lease=True)
    dec_a2 = broker.request_admission(workspace="ws-a", acquire_lease=True)
    assert dec_a1.admitted is True and dec_a1.lease_id is not None
    assert dec_a2.admitted is True and dec_a2.lease_id is not None

    # Move into moderate CPU pressure.
    now[0] = 3010.0
    current_sample[0] = _make_sample(
        cpu_pct=DEFAULT_CPU_PACE_PCT + 5.0,
        ram_pct=DEFAULT_RAM_PACE_PCT - 10.0,
        timestamp=now[0],
    )

    # Workspace B has 0 active leases while A holds 2 -> starved sibling admitted.
    dec_b = broker.request_admission(workspace="ws-b", acquire_lease=False)
    assert dec_b.action == "admit"
    assert dec_b.admitted is True
    assert dec_b.reason == "fair_share_starved_workspace_admit"
    assert dec_b.retry_after_seconds == 0.0

    # Workspace A already holds active leases -> paced.
    dec_a_mod = broker.request_admission(workspace="ws-a", acquire_lease=False)
    assert dec_a_mod.action == "pace"
    assert dec_a_mod.admitted is False
    assert dec_a_mod.retry_after_seconds > 0.0

    # Heartbeat lease 1 at t=3040; lease 2 stays at t=3000.
    now[0] = 3040.0
    assert broker.heartbeat_lease(dec_a1.lease_id) is True
    assert broker.heartbeat_lease("missing-lease-id") is False

    # Advance to t=3065: lease 2 has exceeded ttl=60s and expires; lease 1 stays alive.
    now[0] = 3065.0
    snap = broker.snapshot_state()
    active_ids = set(snap["leases"].keys())
    assert dec_a1.lease_id in active_ids
    assert dec_a2.lease_id not in active_ids
    assert snap["total_active_leases"] == 1

    # Release lease 1 explicitly.
    assert broker.release_lease(dec_a1.lease_id) is True
    assert broker.release_lease(dec_a1.lease_id) is False
    snap_after = broker.snapshot_state()
    assert snap_after["total_active_leases"] == 0


def test_host_governor_cli_broker_and_default_check_regression(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state_file = tmp_path / "cli_broker_state.json"
    exit_code = host_governor_cmd.main(
        [
            "--broker",
            "--json",
            "--workspace",
            "ws-cli",
            "--state-file",
            str(state_file),
            "--sample-interval",
            "0.02",
        ]
    )
    captured = capsys.readouterr()
    payload = json.loads(captured.out)

    required_fields = {
        "action",
        "admitted",
        "retry_after_seconds",
        "reason",
        "workspace",
        "cpu_pct",
        "ram_pct",
        "ram_available_mb",
        "gpu_utilization_pct",
        "vram_utilization_pct",
        "active_429_count",
        "active_workspace_leases",
        "total_active_leases",
        "source",
    }
    assert required_fields.issubset(payload.keys())
    assert payload["workspace"] == "ws-cli"
    assert payload["action"] in ("admit", "pace", "defer_with_retry_after")
    assert payload["source"] in ("win32", "procfs", "psutil")
    assert exit_code == (0 if payload["action"] == "admit" else 1)

    # Regression: default --check mode without --broker still works cleanly.
    check_exit = host_governor_cmd.main(
        ["--check", "--json", "--sample-interval", "0.02"]
    )
    check_captured = capsys.readouterr()
    check_payload = json.loads(check_captured.out)
    assert "admitted" in check_payload
    assert "cpu_pct" in check_payload
    assert "ram_pct" in check_payload
    assert "source" in check_payload
    assert check_exit == (0 if check_payload["admitted"] else 1)


def test_no_circular_import_from_subprocess_utils() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import fractalpus.subprocess_utils; "
                "import fractalpus.runtime; "
                "import fractalpus.runtime.headroom_broker; "
                "import fractalpus.effective_work"
            ),
        ],
        check=False,
        capture_output=True,
        text=True,
        cwd=str(repo_root),
        **windows_silent_subprocess_kwargs(),
    )
    assert proc.returncode == 0, f"stderr: {proc.stderr}\nstdout: {proc.stdout}"


def test_runtime_package_lazy_headroom_broker_exports() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    script = (
        "import sys\n"
        "import fractalpus.runtime as rt\n"
        "assert 'fractalpus.runtime.headroom_broker' not in sys.modules, "
        "'headroom_broker was eagerly imported'\n"
        "from fractalpus.runtime import ("
        "CrossProjectHeadroomBroker, HeadroomBroker, sample_machine_headroom"
        ")\n"
        "assert 'fractalpus.runtime.headroom_broker' in sys.modules\n"
        "assert CrossProjectHeadroomBroker is rt.CrossProjectHeadroomBroker\n"
        "assert HeadroomBroker is rt.HeadroomBroker\n"
        "assert sample_machine_headroom is rt.sample_machine_headroom\n"
        "try:\n"
        "    getattr(rt, 'nonexistent_runtime_attr')\n"
        "except AttributeError:\n"
        "    pass\n"
        "else:\n"
        "    raise AssertionError('Expected AttributeError for unknown attribute')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        capture_output=True,
        text=True,
        cwd=str(repo_root),
        **windows_silent_subprocess_kwargs(),
    )
    assert proc.returncode == 0, f"stderr: {proc.stderr}\nstdout: {proc.stdout}"
