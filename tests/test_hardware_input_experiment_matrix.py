"""Behavioral tests for Ghost Hands hardware input experiment matrix."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.ghost_hands.hardware_experiments import (
    Desktop1InterferenceMonitor,
    ExperimentResult,
    HumanPreemptionHarness,
    compute_dynamic_seat_plan,
    compute_pixel_delta,
    generate_bezier_trajectory,
    log_falsification,
    run_experiment_matrix,
    sign_receipt,
)


def test_experiment_result_serialization_and_sign_determinism() -> None:
    res = ExperimentResult(
        experiment_id="exp_test",
        plane="windows_native_plane",
        status="unit_verified",
        measured_hz=120.5,
        pixel_delta_confirmed=True,
        desktop1_interference_count=0,
        gpu_available=False,
        gpu_name="none",
        host_os="test-os",
        metrics={"p50_us": 12.1},
    )
    payload_a = res.to_dict()
    payload_b = dict(reversed(list(payload_a.items())))

    assert payload_a["experiment_id"] == "exp_test"
    assert payload_a["measured_hz"] == 120.5
    assert payload_a["desktop1_interference_count"] == 0

    sig_a = sign_receipt(payload_a)
    sig_b = sign_receipt(payload_b)
    assert len(sig_a) == 64
    assert sig_a == sig_b


def test_log_falsification_writes_jsonl(tmp_path: Path) -> None:
    graveyard = tmp_path / "graveyard.jsonl"
    entry = log_falsification(
        experiment_id="exp_a",
        reason="access_denied",
        detail={"winerror": 5},
        graveyard_path=graveyard,
    )
    assert graveyard.exists()
    lines = graveyard.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    parsed = json.loads(lines[0])
    assert parsed["experiment_id"] == "exp_a"
    assert parsed["reason"] == "access_denied"
    assert parsed["detail"] == {"winerror": 5}
    assert entry["experiment_id"] == "exp_a"


def test_compute_pixel_delta_on_rgb_buffers() -> None:
    buf_a = bytes([10, 20, 30, 40, 50, 60])
    buf_b = bytes([10, 20, 30, 40, 50, 60])
    buf_c = bytes([10, 255, 30, 40, 50, 255])

    assert compute_pixel_delta(buf_a, buf_b) == 0.0
    delta = compute_pixel_delta(buf_a, buf_c)
    assert delta == pytest.approx(2 / 6)

    with pytest.raises(ValueError, match="lengths differ"):
        compute_pixel_delta(buf_a, buf_a[:-1])

    with pytest.raises(ValueError, match="non-empty"):
        compute_pixel_delta(b"", b"")


def test_desktop1_interference_monitor_injected_readers() -> None:
    pos_state = [(100, 100)]
    hwnd_state = [42]

    monitor = Desktop1InterferenceMonitor(move_threshold_px=2)
    monitor.is_windows = True
    monitor._read_cursor_pos = lambda: pos_state[0]  # type: ignore[method-assign]
    monitor._read_foreground_hwnd = lambda: hwnd_state[0]  # type: ignore[method-assign]

    with monitor:
        assert monitor.sample() is False
        assert monitor.interference_count == 0

        pos_state[0] = (150, 100)
        assert monitor.sample() is True
        assert monitor.interference_count == 1

        pos_state[0] = (100, 100)
        hwnd_state[0] = 99
        assert monitor.sample() is True
        assert monitor.interference_count == 2


def test_compute_dynamic_seat_plan_scales_with_headroom() -> None:
    small_plan = compute_dynamic_seat_plan(available_ram_mb=512.0, cpu_count=2)
    large_plan = compute_dynamic_seat_plan(available_ram_mb=32768.0, cpu_count=16)

    assert len(small_plan) >= 1
    assert len(large_plan) >= 1
    assert max(large_plan) > max(small_plan)

    unbounded_plan = compute_dynamic_seat_plan(
        available_ram_mb=65536.0,
        cpu_count=32,
        requested_targets=[10, 50, 200, 500],
    )
    assert 500 in unbounded_plan


def test_generate_bezier_trajectory_and_human_preemption_harness() -> None:
    start = (10, 20)
    end = (210, 120)
    points = generate_bezier_trajectory(start, end, steps=16)
    assert len(points) >= 16
    assert points[0] == start
    assert points[-1] == end
    # Intermediate points should actually traverse between start and end
    mid = points[len(points) // 2]
    assert mid != start and mid != end

    calls = 0

    def moving_cursor() -> tuple[int, int]:
        nonlocal calls
        calls += 1
        if calls >= 3:
            return (start[0] + 100, start[1] + 100)
        return start

    harness = HumanPreemptionHarness(cursor_reader=moving_cursor)
    outcome = harness.execute_trajectory(points)
    assert outcome.preempted is True
    assert outcome.yield_latency_us is not None
    assert outcome.yield_latency_us >= 0.0


def test_run_experiment_matrix_dry_writes_signed_receipt(tmp_path: Path) -> None:
    graveyard = tmp_path / "graveyard.jsonl"
    receipt = run_experiment_matrix(
        output_dir=tmp_path,
        live=False,
        graveyard_path=graveyard,
    )
    receipt_path = tmp_path / "hw_experiment_matrix_receipt.json"
    assert receipt_path.exists()

    on_disk = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert on_disk["mode"] == "dry"
    assert on_disk["receipt_sha256"] == receipt["receipt_sha256"]

    unsigned = dict(on_disk)
    saved_sig = unsigned.pop("receipt_sha256")
    assert saved_sig == sign_receipt(unsigned)

    assert "winner_recommendations" in on_disk
    assert {
        "windows_native_plane",
        "isolated_multiseat_plane",
        "human_cooperative_plane",
    } <= set(on_disk["winner_recommendations"])
    assert "experiments" in on_disk
    assert len(on_disk["experiments"]) == 3


def test_hw_experiments_cli_command_entrypoint(tmp_path: Path, capsys) -> None:
    """Verify fractalpus hw-experiments is registered and produces a signed dry receipt."""
    import argparse

    from fractalpus.commands import get_command_spec

    spec = get_command_spec("hw-experiments")
    assert spec is not None
    assert spec.register_parser is not None
    assert spec.handler is not None

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    spec.register_parser(subparsers)

    args = parser.parse_args(["hw-experiments", "--dry", "--output-dir", str(tmp_path), "--json"])
    rc = spec.handler(args)
    assert rc == 0

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["mode"] == "dry"
    assert len(payload["experiments"]) == 3
    assert (tmp_path / "hw_experiment_matrix_receipt.json").exists()
