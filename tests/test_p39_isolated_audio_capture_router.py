"""Behavioral and live-CLI tests for P39-4 Isolated Audio Capture Router."""

from __future__ import annotations

import argparse
import json
import math
import struct
import wave
from pathlib import Path

import pytest

from fractalpus.commands import gh_audio_gate_cmd
from fractalpus.ghost_hands.audio_quality_gate import (
    RECEIPT_SCHEMA,
    AudioQualityReceipt,
    evaluate_isolated_seat_wav,
    evaluate_wav_file,
)
from fractalpus.ghost_hands.isolated_audio_router import (
    BLEED_CHECK_SCHEMA,
    CROSS_SEAT_BLEED_REASON,
    ROUTER_SCHEMA,
    BleedThresholds,
    CrossSeatBleedReport,
    HostDefaultHijackError,
    IsolatedAudioCaptureRouter,
    LinuxVirtualSinkConfig,
    SeatAudioAllocation,
    SeatIsolationError,
    WasapiProcessLoopbackConfig,
    assert_no_host_default_hijack,
    default_isolated_capture_dir,
    measure_cross_seat_bleed,
    validate_isolated_capture_path,
)
from fractalpus.ghost_hands.privacy_rail import (
    PrivatePathViolationError,
    is_inside_git_repo_or_worktree,
)

WORKTREE_ROOT = Path(__file__).resolve().parents[1]


def _clamp(value: float) -> float:
    return max(-1.0, min(1.0, value))


def _write_mono_16bit_wav(
    path: Path,
    samples: list[float],
    *,
    sample_rate: int = 8000,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = bytearray()
    for s in samples:
        raw.extend(struct.pack("<h", round(_clamp(s) * 32767.0)))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(raw))
    return path


def _harmonic_signal(
    *,
    f1: float,
    f2: float,
    duration: float = 0.5,
    sample_rate: int = 8000,
    amplitude: float = 0.45,
) -> list[float]:
    n = int(duration * sample_rate)
    out: list[float] = []
    for i in range(n):
        t = i / sample_rate
        fade = min(1.0, t / 0.02, (duration - t) / 0.02)
        val = (
            0.65 * math.sin(2.0 * math.pi * f1 * t)
            + 0.35 * math.sin(2.0 * math.pi * f2 * t)
        )
        out.append(amplitude * max(0.0, fade) * val)
    return out


# ---------------------------------------------------------------------------
# 1. Windows WASAPI per-process loopback allocation
# ---------------------------------------------------------------------------


def test_win32_wasapi_per_process_loopback_allocation(tmp_path: Path) -> None:
    capture_root = tmp_path / "win32_captures"
    router = IsolatedAudioCaptureRouter(
        capture_root=capture_root,
        platform_override="win32",
        host_default_output="Speakers (Realtek High Definition Audio)",
        host_default_input="Microphone (USB Audio)",
    )

    seat_a = router.allocate_seat(
        seat_id="seat-daw-a",
        pid=4101,
        process_name="fl64.exe",
    )
    seat_b = router.allocate_seat(
        seat_id="seat-daw-b",
        pid=4102,
        process_name="ableton.exe",
    )

    assert isinstance(seat_a, SeatAudioAllocation)
    assert isinstance(seat_b, SeatAudioAllocation)
    assert isinstance(seat_a.wasapi_config, WasapiProcessLoopbackConfig)
    assert isinstance(seat_b.wasapi_config, WasapiProcessLoopbackConfig)

    assert (
        seat_a.wasapi_config.audioclient_activation_type
        == "AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK"
    )
    assert seat_a.wasapi_config.mutate_host_default_endpoint is False
    assert seat_a.wasapi_config.target_pid == 4101
    assert seat_b.wasapi_config.target_pid == 4102
    assert seat_a.linux_config is None

    # Disjoint sink, monitor source, and capture path
    assert seat_a.sink_name != seat_b.sink_name
    assert seat_a.monitor_source_name != seat_b.monitor_source_name
    assert Path(seat_a.capture_path) != Path(seat_b.capture_path)
    assert not is_inside_git_repo_or_worktree(Path(seat_a.capture_path))

    router_dict = router.to_dict()
    assert router_dict["schema"] == ROUTER_SCHEMA


# ---------------------------------------------------------------------------
# 2. Linux PulseAudio & PipeWire virtual null-sink + monitor source allocation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("linux_backend", "expected_setup_tool"),
    [
        ("pulseaudio_null_sink", "pactl"),
        ("pipewire_null_sink", "pw-cli"),
    ],
)
def test_linux_virtual_null_sink_and_monitor_allocation(
    tmp_path: Path,
    linux_backend: str,
    expected_setup_tool: str,
) -> None:
    router = IsolatedAudioCaptureRouter(
        capture_root=tmp_path / f"linux_{linux_backend}",
        platform_override="linux",
        linux_backend=linux_backend,
    )

    seat = router.allocate_seat(
        seat_id="seat-linux-1",
        pid=9001,
        process_name="chromium",
    )

    assert isinstance(seat.linux_config, LinuxVirtualSinkConfig)
    assert seat.wasapi_config is None
    assert seat.linux_config.backend == linux_backend
    assert seat.linux_config.target_pid == 9001
    assert seat.linux_config.sink_name == seat.sink_name
    assert seat.linux_config.monitor_source_name == seat.monitor_source_name

    setup_joined = " ".join(" ".join(cmd) for cmd in seat.linux_config.setup_commands)
    capture_joined = " ".join(seat.linux_config.capture_command)
    teardown_joined = " ".join(" ".join(cmd) for cmd in seat.linux_config.teardown_commands)

    assert expected_setup_tool in setup_joined
    assert "parec" in capture_joined
    assert seat.monitor_source_name in capture_joined
    assert teardown_joined.strip() != ""

    # Zero host-default mutation tokens anywhere in generated commands
    all_cmds_text = f"{setup_joined} {capture_joined} {teardown_joined}".lower()
    assert "set-default-sink" not in all_cmds_text
    assert "set-default-source" not in all_cmds_text


# ---------------------------------------------------------------------------
# 3. Strict disjoint seat / PID / sink / source enforcement & scalability
# ---------------------------------------------------------------------------


def test_disjoint_seat_pid_sink_source_enforcement_and_release(tmp_path: Path) -> None:
    router = IsolatedAudioCaptureRouter(
        capture_root=tmp_path / "disjoint",
        platform_override="win32",
    )

    first = router.allocate_seat(
        seat_id="seat-1",
        pid=5001,
        process_name="app1.exe",
        sink_name="sink-alpha",
        monitor_source_name="sink-alpha.monitor",
    )
    assert router.get_seat("seat-1") == first

    # Duplicate seat_id
    with pytest.raises(SeatIsolationError):
        router.allocate_seat(seat_id="seat-1", pid=5002, process_name="app2.exe")

    # Overlapping PID across active seats
    with pytest.raises(SeatIsolationError):
        router.allocate_seat(seat_id="seat-2", pid=5001, process_name="app2.exe")

    # Duplicate sink_name
    with pytest.raises(SeatIsolationError):
        router.allocate_seat(
            seat_id="seat-2",
            pid=5002,
            process_name="app2.exe",
            sink_name="sink-alpha",
        )

    # Duplicate monitor_source_name
    with pytest.raises(SeatIsolationError):
        router.allocate_seat(
            seat_id="seat-2",
            pid=5002,
            process_name="app2.exe",
            sink_name="sink-beta",
            monitor_source_name="sink-alpha.monitor",
        )

    # Release frees seat, PID, sink, and monitor source for clean re-allocation
    router.release_seat("seat-1")
    assert router.get_seat("seat-1") is None

    reallocated = router.allocate_seat(
        seat_id="seat-1",
        pid=5001,
        process_name="app1.exe",
        sink_name="sink-alpha",
        monitor_source_name="sink-alpha.monitor",
    )
    assert reallocated.seat_id == "seat-1"
    assert reallocated.pid == 5001


def test_concurrent_multi_seat_scalability_no_invented_cap(tmp_path: Path) -> None:
    router = IsolatedAudioCaptureRouter(
        capture_root=tmp_path / "scale16",
        platform_override="win32",
    )

    allocations = [
        router.allocate_seat(
            seat_id=f"seat-{i:02d}",
            pid=7000 + i,
            process_name=f"worker_{i}.exe",
        )
        for i in range(16)
    ]

    assert len(allocations) == 16
    assert len(router.list_active_seats()) == 16
    assert len({a.sink_name for a in allocations}) == 16
    assert len({a.monitor_source_name for a in allocations}) == 16
    assert len({str(a.capture_path) for a in allocations}) == 16


# ---------------------------------------------------------------------------
# 4. Zero host default audio hijack
# ---------------------------------------------------------------------------


def test_assert_no_host_default_hijack_rejects_mutations() -> None:
    with pytest.raises(HostDefaultHijackError):
        assert_no_host_default_hijack([["pactl", "set-default-sink", "fp_sink_1"]])

    with pytest.raises(HostDefaultHijackError):
        assert_no_host_default_hijack([["pactl", "set-default-source", "fp_sink_1.monitor"]])

    bad_wasapi = WasapiProcessLoopbackConfig(
        target_pid=123,
        mutate_host_default_endpoint=True,
    )
    with pytest.raises(HostDefaultHijackError):
        assert_no_host_default_hijack(wasapi_config=bad_wasapi)


def test_router_verify_host_default_unchanged(tmp_path: Path) -> None:
    router = IsolatedAudioCaptureRouter(
        capture_root=tmp_path / "host_default_guard",
        platform_override="win32",
        host_default_output="Host Speakers",
        host_default_input="Host Mic",
    )

    # Unchanged passes cleanly
    router.verify_host_default_unchanged("Host Speakers", "Host Mic")

    # Mutated output or input raises HostDefaultHijackError
    with pytest.raises(HostDefaultHijackError):
        router.verify_host_default_unchanged("Hijacked Virtual Sink", "Host Mic")

    with pytest.raises(HostDefaultHijackError):
        router.verify_host_default_unchanged("Host Speakers", "Hijacked Virtual Mic")


# ---------------------------------------------------------------------------
# 5. Hard Privacy Rail (git-ignored local capture storage)
# ---------------------------------------------------------------------------


def test_hard_privacy_rail_default_dir_and_repo_rejection() -> None:
    default_dir = default_isolated_capture_dir()
    normalized = str(default_dir).replace("\\", "/")
    assert normalized.endswith(".ops/captures/isolated_audio")
    assert not is_inside_git_repo_or_worktree(default_dir)

    repo_capture_path = WORKTREE_ROOT / "leak_capture.wav"
    with pytest.raises(PrivatePathViolationError):
        validate_isolated_capture_path(repo_capture_path)

    with pytest.raises(PrivatePathViolationError):
        IsolatedAudioCaptureRouter(
            capture_root=WORKTREE_ROOT / "forbidden_captures",
            platform_override="win32",
        )


# ---------------------------------------------------------------------------
# 6. Zero cross-seat bleed verification & audio_quality_gate.py wiring
# ---------------------------------------------------------------------------


def test_cross_seat_bleed_clean_orthogonal_passes_and_contaminated_fails_closed(
    tmp_path: Path,
) -> None:
    router = IsolatedAudioCaptureRouter(
        capture_root=tmp_path / "bleed_test",
        platform_override="win32",
    )
    seat_a = router.allocate_seat(seat_id="seat-a", pid=8101, process_name="synth_a.exe")
    seat_b = router.allocate_seat(seat_id="seat-b", pid=8102, process_name="synth_b.exe")

    sig_a = _harmonic_signal(f1=220.0, f2=440.0)
    sig_b = _harmonic_signal(f1=733.0, f2=1466.0)
    sig_contaminated = [a + 0.35 * b for a, b in zip(sig_a, sig_b)]

    wav_a = _write_mono_16bit_wav(Path(seat_a.capture_path), sig_a)
    wav_b = _write_mono_16bit_wav(Path(seat_b.capture_path), sig_b)
    wav_bleed = _write_mono_16bit_wav(tmp_path / "bleed_test" / "seat_a_contaminated.wav", sig_contaminated)

    # Clean orthogonal signals PASS measure_cross_seat_bleed
    clean_report = measure_cross_seat_bleed(
        wav_a,
        {"seat-b": wav_b},
        target_seat_id="seat-a",
        thresholds=BleedThresholds(),
    )
    assert isinstance(clean_report, CrossSeatBleedReport)
    assert clean_report.schema == BLEED_CHECK_SCHEMA
    assert clean_report.passed is True
    assert clean_report.verdict == "PASS"
    assert clean_report.failure_reasons == []
    assert clean_report.max_cross_correlation < 0.25
    assert clean_report.min_isolation_db >= 18.0

    # Clean orthogonal signals PASS evaluate_wav_file(..., reference_wavs=...)
    clean_gate_receipt = evaluate_wav_file(
        wav_a,
        reference_wavs={"seat-b": wav_b},
        target_seat_id="seat-a",
    )
    assert isinstance(clean_gate_receipt, AudioQualityReceipt)
    assert clean_gate_receipt.passed is True
    assert clean_gate_receipt.verdict == "PASS"
    assert clean_gate_receipt.bleed_report is not None
    assert clean_gate_receipt.bleed_report["passed"] is True

    # Clean orthogonal signals PASS evaluate_isolated_seat_wav(...)
    seat_receipt = evaluate_isolated_seat_wav(
        seat_a,
        reference_wavs={"seat-b": wav_b},
    )
    assert seat_receipt.passed is True
    assert seat_receipt.verdict == "PASS"
    assert seat_receipt.provenance is not None
    assert seat_receipt.provenance.pid == 8101
    assert seat_receipt.provenance.process_name == "synth_a.exe"

    # Bleed-contaminated signal FAILS CLOSED in measure_cross_seat_bleed
    bleed_report = measure_cross_seat_bleed(
        wav_bleed,
        {"seat-b": wav_b},
        target_seat_id="seat-a",
    )
    assert bleed_report.passed is False
    assert bleed_report.verdict == "FAIL_CLOSED"
    assert CROSS_SEAT_BLEED_REASON in bleed_report.failure_reasons

    # Bleed-contaminated signal FAILS CLOSED in evaluate_wav_file
    bleed_gate_receipt = evaluate_wav_file(
        wav_bleed,
        reference_wavs={"seat-b": wav_b},
        target_seat_id="seat-a",
    )
    assert bleed_gate_receipt.passed is False
    assert bleed_gate_receipt.verdict == "FAIL_CLOSED"
    assert CROSS_SEAT_BLEED_REASON in bleed_gate_receipt.failure_reasons
    assert bleed_gate_receipt.bleed_report is not None
    assert bleed_gate_receipt.bleed_report["passed"] is False


# ---------------------------------------------------------------------------
# 7. Real live CLI entrypoint test (COMMAND_SPEC -> gh-audio-gate check)
# ---------------------------------------------------------------------------


def test_live_cli_gh_audio_gate_check_on_isolated_seat_capture(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    router = IsolatedAudioCaptureRouter(
        capture_root=tmp_path / "cli_live",
        platform_override="win32",
    )
    seat = router.allocate_seat(
        seat_id="seat-cli-live",
        pid=9912,
        process_name="reaper.exe",
    )
    wav_path = _write_mono_16bit_wav(
        Path(seat.capture_path),
        _harmonic_signal(f1=220.0, f2=440.0),
    )

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command", required=True)
    gh_audio_gate_cmd.COMMAND_SPEC.register_parser(subparsers)

    ns = parser.parse_args(
        [
            "gh-audio-gate",
            "check",
            str(wav_path),
            "--json",
            "--process-name",
            seat.process_name,
            "--pid",
            str(seat.pid),
            "--session-id",
            seat.seat_id,
        ]
    )
    exit_code = ns.func(ns)
    captured = capsys.readouterr()

    assert exit_code == 0
    payload = json.loads(captured.out)
    assert payload["schema"] == RECEIPT_SCHEMA
    assert payload["passed"] is True
    assert payload["verdict"] == "PASS"
    assert payload["provenance"]["process_name"] == "reaper.exe"
    assert payload["provenance"]["pid"] == 9912
    assert payload["provenance"]["session_id"] == "seat-cli-live"
