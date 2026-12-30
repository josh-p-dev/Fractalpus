"""Tests for LiveHeadroomController and ``fractalpus gh-headroom-ctrl`` CLI."""

from __future__ import annotations

import argparse
import json

import pytest

import fractalpus.commands
from fractalpus.cli import main as cli_main
from fractalpus.ghost_hands.live_headroom_controller import (
    HeadroomDecision,
    HostTelemetry,
    LiveHeadroomController,
    sample_live_telemetry,
)


def _make_telemetry(
    *,
    ram_total_mb: float = 65536.0,
    ram_available_mb: float = 49152.0,
    ram_used_percent: float = 25.0,
    cpu_percent: float = 20.0,
    cpu_count: int = 16,
    prefer_gpu: bool = True,
    gpu_device_index: int | None = 0,
    gpu_backend: str = "nvml",
    cuda_available: bool = True,
    gpu_preference_preserved: bool = True,
    gpu_vram_used_percent: float | None = 30.0,
    gpu_util_percent: float | None = 25.0,
    gpu_temp_c: float | None = 55.0,
    http_429_count: int = 0,
    retry_after_seconds: float | None = None,
    provenance: str = "unit_verified",
) -> HostTelemetry:
    return HostTelemetry(
        ram_total_mb=ram_total_mb,
        ram_available_mb=ram_available_mb,
        ram_used_percent=ram_used_percent,
        cpu_percent=cpu_percent,
        cpu_count=cpu_count,
        prefer_gpu=prefer_gpu,
        gpu_device_index=gpu_device_index,
        gpu_backend=gpu_backend,
        cuda_available=cuda_available,
        gpu_preference_preserved=gpu_preference_preserved,
        gpu_vram_used_percent=gpu_vram_used_percent,
        gpu_util_percent=gpu_util_percent,
        gpu_temp_c=gpu_temp_c,
        http_429_count=http_429_count,
        retry_after_seconds=retry_after_seconds,
        provenance=provenance,
    )


def test_unbounded_additive_scaling_past_500_seats() -> None:
    ctrl = LiveHeadroomController(
        initial_window=1,
        prefer_gpu=True,
        gpu_device_index=0,
        additive_step=5,
    )
    sample = _make_telemetry()

    decision: HeadroomDecision | None = None
    for step_idx in range(120):
        decision = ctrl.step(telemetry=sample, now=1000.0 + step_idx)
        assert decision.action == "scale_up"
        assert decision.limiting_factor == "none"

    assert decision is not None
    assert decision.next_window == 1 + 120 * 5
    assert decision.next_window > 500
    assert ctrl.window == decision.next_window


def test_ram_caution_hold_and_high_backoff() -> None:
    ctrl = LiveHeadroomController(initial_window=40, prefer_gpu=True, gpu_device_index=0)

    hold = ctrl.step(telemetry=_make_telemetry(ram_used_percent=80.0), now=2000.0)
    assert hold.action == "hold"
    assert hold.limiting_factor == "ram"
    assert hold.next_window == 40

    backoff = ctrl.step(telemetry=_make_telemetry(ram_used_percent=92.0), now=2001.0)
    assert backoff.action == "backoff"
    assert backoff.limiting_factor == "ram"
    assert backoff.next_window == 20


def test_cpu_saturation_backoff() -> None:
    ctrl = LiveHeadroomController(initial_window=32, prefer_gpu=True, gpu_device_index=0)

    hold = ctrl.step(telemetry=_make_telemetry(cpu_percent=85.0), now=3000.0)
    assert hold.action == "hold"
    assert hold.limiting_factor == "cpu"
    assert hold.next_window == 32

    backoff = ctrl.step(telemetry=_make_telemetry(cpu_percent=96.0), now=3001.0)
    assert backoff.action == "backoff"
    assert backoff.limiting_factor == "cpu"
    assert backoff.next_window == 16


@pytest.mark.parametrize(
    ("overrides", "expected_factor"),
    [
        ({"gpu_vram_used_percent": 95.0}, "gpu_vram"),
        ({"gpu_temp_c": 88.0}, "gpu_thermal"),
        ({"gpu_util_percent": 98.0}, "gpu_util"),
    ],
)
def test_gpu_backpressure_triggers_backoff(
    overrides: dict[str, float],
    expected_factor: str,
) -> None:
    ctrl = LiveHeadroomController(initial_window=24, prefer_gpu=True, gpu_device_index=0)
    decision = ctrl.step(telemetry=_make_telemetry(**overrides), now=4000.0)

    assert decision.action == "backoff"
    assert decision.limiting_factor == expected_factor
    assert decision.next_window == 12


def test_http_429_retry_after_burst_and_recovery() -> None:
    ctrl = LiveHeadroomController(
        initial_window=64,
        prefer_gpu=True,
        gpu_device_index=0,
        additive_step=2,
        multiplicative_factor=0.5,
    )
    calm = _make_telemetry()

    # Initial 429 burst with Retry-After=30s
    burst = ctrl.step(
        telemetry=calm,
        http_429_count=2,
        retry_after_seconds=30.0,
        now=5000.0,
    )
    assert burst.action == "backoff"
    assert burst.limiting_factor == "http_429"
    assert burst.next_window == 32
    assert burst.retry_after_until == pytest.approx(5030.0)

    # During cooldown window, controller continues backing off even with 0 new 429s
    during = ctrl.step(telemetry=_make_telemetry(), now=5010.0)
    assert during.action == "backoff"
    assert during.limiting_factor == "http_429"
    assert during.next_window == 16
    assert during.retry_after_until == pytest.approx(5030.0)

    # After cooldown expires, additive recovery resumes
    recovered = ctrl.step(telemetry=_make_telemetry(), now=5035.0)
    assert recovered.action == "scale_up"
    assert recovered.limiting_factor == "none"
    assert recovered.next_window == 18
    assert recovered.retry_after_until is None


@pytest.mark.parametrize("prefer_gpu", [True, False])
def test_gpu_preference_preserved_across_transitions(prefer_gpu: bool) -> None:
    device_index = 1 if prefer_gpu else None
    backend = "nvml" if prefer_gpu else "none"
    cuda_avail = prefer_gpu

    ctrl = LiveHeadroomController(
        initial_window=10,
        prefer_gpu=prefer_gpu,
        gpu_device_index=device_index,
    )

    sample = _make_telemetry(
        prefer_gpu=prefer_gpu,
        gpu_device_index=device_index,
        gpu_backend=backend,
        cuda_available=cuda_avail,
        gpu_vram_used_percent=30.0 if prefer_gpu else None,
        gpu_util_percent=20.0 if prefer_gpu else None,
        gpu_temp_c=52.0 if prefer_gpu else None,
    )

    d1 = ctrl.step(telemetry=sample, now=6000.0)
    assert d1.prefer_gpu is prefer_gpu
    assert d1.gpu_device_index == device_index
    assert d1.gpu_backend == backend
    assert d1.cuda_available is cuda_avail
    assert d1.gpu_preference_preserved is True

    # Trigger backoff and verify preference remains preserved
    hot_sample = _make_telemetry(
        ram_used_percent=95.0,
        prefer_gpu=prefer_gpu,
        gpu_device_index=device_index,
        gpu_backend=backend,
        cuda_available=cuda_avail,
    )
    d2 = ctrl.step(telemetry=hot_sample, now=6001.0)
    assert d2.action == "backoff"
    assert d2.prefer_gpu is prefer_gpu
    assert d2.gpu_device_index == device_index
    assert d2.gpu_preference_preserved is True


def test_sample_live_telemetry_smoke() -> None:
    snap = sample_live_telemetry(prefer_gpu=True, gpu_device_index=0)
    assert snap.provenance == "live_verified"
    assert snap.cpu_count >= 1
    assert snap.ram_total_mb >= 0.0
    assert 0.0 <= snap.ram_used_percent <= 100.0
    assert 0.0 <= snap.cpu_percent <= 100.0
    assert snap.gpu_backend in {"nvml", "nvidia-smi", "torch_cuda", "none"}
    assert isinstance(snap.cuda_available, bool)
    assert isinstance(snap.gpu_preference_preserved, bool)


def test_cli_gh_headroom_ctrl_json_entrypoint(capsys: pytest.CaptureFixture[str]) -> None:
    rc = cli_main(
        [
            "gh-headroom-ctrl",
            "--current-window",
            "16",
            "--http-429-count",
            "1",
            "--retry-after",
            "12.5",
            "--no-prefer-gpu",
            "--gpu-device",
            "0",
            "--json",
        ]
    )
    assert rc == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)

    required_fields = {
        "previous_window",
        "next_window",
        "action",
        "limiting_factor",
        "reason",
        "telemetry",
        "gpu_preference_preserved",
        "prefer_gpu",
        "gpu_device_index",
        "gpu_backend",
        "cuda_available",
        "retry_after_until",
        "provenance",
    }
    assert required_fields.issubset(payload)
    assert payload["previous_window"] == 16
    assert payload["next_window"] == 8
    assert payload["action"] == "backoff"
    assert payload["limiting_factor"] == "http_429"
    assert payload["prefer_gpu"] is False
    assert payload["gpu_device_index"] == 0
    assert payload["retry_after_until"] is not None
    assert payload["provenance"] == "live_verified"


def test_commands_entrypoint_discovers_and_runs_gh_headroom_ctrl(
    capsys: pytest.CaptureFixture[str],
) -> None:
    specs = fractalpus.commands.discover_commands()
    assert "gh-headroom-ctrl" in specs
    spec = specs["gh-headroom-ctrl"]
    assert spec.group == "ghost-hands"

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command", required=True)
    fractalpus.commands.register_all_commands(subparsers)

    args = parser.parse_args(
        [
            "gh-headroom-ctrl",
            "--current-window",
            "20",
            "--http-429-count",
            "2",
            "--retry-after",
            "15.0",
            "--no-prefer-gpu",
            "--gpu-device",
            "0",
            "--json",
        ]
    )
    rc = args.func(args)
    assert rc == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["previous_window"] == 20
    assert payload["next_window"] == 10
    assert payload["action"] == "backoff"
    assert payload["limiting_factor"] == "http_429"
    assert payload["prefer_gpu"] is False
    assert payload["gpu_device_index"] == 0
    assert payload["retry_after_until"] is not None
    assert payload["provenance"] == "live_verified"
