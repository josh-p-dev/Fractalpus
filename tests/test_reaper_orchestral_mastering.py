"""Behavioral tests for REAPER orchestral mastering crucible and CLI command.

Tests Canon Law 1 hardware-input purity, cryptographic PurityReceiptChain
verification (including tamper detection), real WAV spectral & dynamic quality
verification, OS-headroom worker sizing, Hard Privacy Rail enforcement, and
cellular CLI discovery/execution.
"""

from __future__ import annotations

import argparse
import json
import math
import struct
import wave
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import discover_commands
from fractalpus.commands.gh_reaper_mastering_cmd import COMMAND_SPEC
from fractalpus.ghost_hands.crucibles.hardware_heavy_app_crucible import (
    InputPurityViolationError,
    _encode_rgb_png,
    verify_purity_receipt_chain,
)
from fractalpus.ghost_hands.crucibles.reaper_orchestral_mastering import (
    REAPER_BANNED_BYPASS_PATTERNS,
    analyze_wav_spectral_quality,
    build_orchestral_hardware_plan,
    compute_os_headroom_worker_count,
    default_orchestral_tracks,
    enforce_reaper_input_purity,
    execute_reaper_mastering_plan,
    resolve_mastering_output_dir,
    verify_master_wav,
    verify_wav_directory,
)
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError


def _write_stereo_wav(
    path: Path,
    samples_lr: list[tuple[int, int]],
    *,
    sample_rate: int = 44100,
) -> Path:
    """Write a real 16-bit PCM stereo WAV file using stdlib wave/struct."""
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        frames = bytearray()
        for left, right in samples_lr:
            clamped_l = max(-32768, min(32767, int(left)))
            clamped_r = max(-32768, min(32767, int(right)))
            frames.extend(struct.pack("<hh", clamped_l, clamped_r))
        wf.writeframes(bytes(frames))
    return path


def _make_orchestral_wav(path: Path, *, duration_s: float = 1.0, sample_rate: int = 44100) -> Path:
    """Generate a rich multi-harmonic stereo orchestral-like WAV with dynamic envelope."""
    total_frames = int(duration_s * sample_rate)
    samples: list[tuple[int, int]] = []
    for i in range(total_frames):
        t = i / sample_rate
        # Dynamic crescendo/decrescendo envelope so dynamic range is realistic
        env = 0.25 + 0.65 * (0.5 - 0.5 * math.cos(2.0 * math.pi * t / duration_s))
        # Low bass (110 Hz), mid strings (440 Hz + 660 Hz), high harmonics (3200 Hz + 4800 Hz)
        bass = 0.35 * math.sin(2.0 * math.pi * 110.0 * t)
        mid_l = 0.30 * math.sin(2.0 * math.pi * 440.0 * t) + 0.15 * math.sin(2.0 * math.pi * 660.0 * t)
        mid_r = 0.28 * math.sin(2.0 * math.pi * 440.0 * t + 0.15) + 0.17 * math.sin(2.0 * math.pi * 660.0 * t + 0.25)
        high_l = 0.12 * math.sin(2.0 * math.pi * 3200.0 * t) + 0.08 * math.sin(2.0 * math.pi * 4800.0 * t)
        high_r = 0.11 * math.sin(2.0 * math.pi * 3200.0 * t + 0.2) + 0.09 * math.sin(2.0 * math.pi * 4800.0 * t + 0.3)

        val_l = int(env * 22000.0 * (bass + mid_l + high_l))
        val_r = int(env * 22000.0 * (bass + mid_r + high_r))
        samples.append((val_l, val_r))
    return _write_stereo_wav(path, samples, sample_rate=sample_rate)


def _make_silent_wav(path: Path, *, duration_s: float = 0.5, sample_rate: int = 44100) -> Path:
    total_frames = int(duration_s * sample_rate)
    return _write_stereo_wav(path, [(0, 0)] * total_frames, sample_rate=sample_rate)


def _make_clipped_dc_wav(path: Path, *, duration_s: float = 0.5, sample_rate: int = 44100) -> Path:
    total_frames = int(duration_s * sample_rate)
    # Hard-clipped + heavy DC offset
    samples = [(32767, 32767) if (i % 4 != 0) else (32000, 32000) for i in range(total_frames)]
    return _write_stereo_wav(path, samples, sample_rate=sample_rate)


def _result_ok(result: Any) -> bool:
    if hasattr(result, "ok"):
        return bool(result.ok)
    if hasattr(result, "passed"):
        return bool(result.passed)
    return False


def _make_png_pair() -> tuple[bytes, bytes]:
    before = _encode_rgb_png(8, 8, bytes([10, 20, 30] * 64))
    after = _encode_rgb_png(8, 8, bytes([200, 120, 40] * 64))
    return before, after


def test_cli_discovery_and_dry_run_plan(capsys: pytest.CaptureFixture[str]) -> None:
    specs = discover_commands()
    assert "gh-reaper-mastering" in specs
    assert specs["gh-reaper-mastering"].group == "ghost-hands"

    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    assert COMMAND_SPEC.register_parser is not None
    assert COMMAND_SPEC.handler is not None
    COMMAND_SPEC.register_parser(subparsers)

    args = parser.parse_args(
        ["gh-reaper-mastering", "--dry-run-plan", "--no-write-receipt", "--json"]
    )
    rc = COMMAND_SPEC.handler(args)
    assert rc == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert isinstance(payload, dict)


def test_cli_verify_wav_pass_and_fail(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    good_wav = _make_orchestral_wav(tmp_path / "orchestral_master.wav")
    silent_wav = _make_silent_wav(tmp_path / "silent.wav")

    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    assert COMMAND_SPEC.register_parser is not None
    assert COMMAND_SPEC.handler is not None
    COMMAND_SPEC.register_parser(subparsers)

    args_good = parser.parse_args(
        ["gh-reaper-mastering", "--verify-wav", str(good_wav), "--json"]
    )
    assert COMMAND_SPEC.handler(args_good) == 0
    good_payload = json.loads(capsys.readouterr().out)
    assert good_payload.get("ok", good_payload.get("passed")) is True

    args_bad = parser.parse_args(
        ["gh-reaper-mastering", "--verify-wav", str(silent_wav), "--json"]
    )
    assert COMMAND_SPEC.handler(args_bad) != 0
    bad_payload = json.loads(capsys.readouterr().out)
    assert bad_payload.get("ok", bad_payload.get("passed")) is False


def test_hardware_plan_and_receipt_chain_tamper_detection() -> None:
    tracks = default_orchestral_tracks()
    assert len(tracks) >= 1

    steps = build_orchestral_hardware_plan(tracks=tracks, input_backend="win32_sendinput")
    assert len(steps) >= 1
    for step in steps:
        assert step.input_backend == "win32_sendinput"

    plan_result = execute_reaper_mastering_plan(
        tracks=tracks,
        input_backend="win32_sendinput",
        write_receipt=False,
    )
    assert plan_result.chain_verified is True
    receipt = plan_result.receipt
    assert len(receipt["entries"]) >= 1
    ok, _reason = verify_purity_receipt_chain(receipt)
    assert ok is True

    # Mutate an entry to verify cryptographic tamper detection fails closed
    tampered = json.loads(json.dumps(receipt))
    tampered["entries"][0]["action_kind"] = "tampered_action"
    tampered_ok, _tampered_reason = verify_purity_receipt_chain(tampered)
    assert tampered_ok is False


@pytest.mark.parametrize(
    "banned_cmd",
    [
        "fluidsynth -ni soundfont.sf2 score.mid -F out.wav",
        "reaper -renderproject orchestral.rpp",
        "WM_SETTEXT 0x1234 'bypass'",
        "python-osc --send /track/1/volume",
        "osc://127.0.0.1:8000/track/1/volume",
        "import reapy; reapy.Project()",
        "xmlrpc.client.ServerProxy('http://127.0.0.1:9000')",
        "jsonrpc call reaper.render",
        "grpc.insecure_channel('127.0.0.1:50051')",
    ],
)
def test_canon_law_1_bans_daw_shortcuts(banned_cmd: str) -> None:
    assert len(REAPER_BANNED_BYPASS_PATTERNS) >= 1
    before_png, after_png = _make_png_pair()
    with pytest.raises(InputPurityViolationError):
        enforce_reaper_input_purity(
            input_backend="win32_sendinput",
            action_kind="mouse_click",
            before_png=before_png,
            after_png=after_png,
            command=banned_cmd,
        )


def test_canon_law_1_rejects_non_hardware_backend_and_action() -> None:
    before_png, after_png = _make_png_pair()
    with pytest.raises(InputPurityViolationError):
        enforce_reaper_input_purity(
            input_backend="osc",
            action_kind="mouse_click",
            before_png=before_png,
            after_png=after_png,
        )

    with pytest.raises(InputPurityViolationError):
        enforce_reaper_input_purity(
            input_backend="win32_sendinput",
            action_kind="rpc_render",
            before_png=before_png,
            after_png=after_png,
        )


def test_wav_spectral_verification_pass_silent_and_clipped(tmp_path: Path) -> None:
    good_wav = _make_orchestral_wav(tmp_path / "good_orchestral.wav")
    silent_wav = _make_silent_wav(tmp_path / "silent.wav")
    clipped_wav = _make_clipped_dc_wav(tmp_path / "clipped_dc.wav")

    report = analyze_wav_spectral_quality(good_wav)
    assert report.channels == 2
    assert report.sample_rate_hz == 44100

    good_res = verify_master_wav(good_wav)
    assert _result_ok(good_res) is True

    silent_res = verify_master_wav(silent_wav)
    assert _result_ok(silent_res) is False

    clipped_res = verify_master_wav(clipped_wav)
    assert _result_ok(clipped_res) is False


def test_verify_wav_directory_multiple_files(tmp_path: Path) -> None:
    _make_orchestral_wav(tmp_path / "01_good.wav")
    _make_silent_wav(tmp_path / "02_silent.wav")

    results = verify_wav_directory(tmp_path)
    assert len(results) == 2
    outcomes = [_result_ok(r) for r in results]
    assert True in outcomes
    assert False in outcomes


def test_compute_os_headroom_worker_count_positive_and_bounded() -> None:
    assert compute_os_headroom_worker_count(0) >= 1
    for task_count in (1, 4, 16, 64):
        workers = compute_os_headroom_worker_count(task_count)
        assert 1 <= workers <= task_count


def test_hard_privacy_rail_output_dir(tmp_path: Path) -> None:
    repo_root = tmp_path / "fake_repo"
    (repo_root / ".git").mkdir(parents=True)
    tracked_dir = repo_root / "src" / "audio_exports"
    tracked_dir.mkdir(parents=True)

    with pytest.raises(PrivatePathViolationError):
        resolve_mastering_output_dir(tracked_dir, repo_root=repo_root)

    captures_dir = repo_root / ".ops" / "captures" / "reaper_mastering"
    resolved = resolve_mastering_output_dir(captures_dir, repo_root=repo_root)
    assert resolved == captures_dir.resolve()
