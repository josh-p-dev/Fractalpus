"""Behavioral tests for Issue #4956: Hardware-Input DAW / Audio GUI Container Crucible."""

from __future__ import annotations

import json
import math
import struct
import wave
import zlib
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import discover_commands, gh_daw_gui_cmd
from fractalpus.ghost_hands.crucibles.daw_gui_hardware_crucible import (
    assert_daw_action_pure,
    run_daw_gui_crucible,
    validate_daw_display,
    validate_daw_output_path,
    verify_wav_audio,
)
from fractalpus.ghost_hands.crucibles.hardware_heavy_app_crucible import (
    InputPurityViolationError,
    verify_purity_receipt_chain,
)
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError


def _write_pcm16_wav(path: Path, samples: list[int], sample_rate: int = 44100) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return path


def _make_sine_chord_wav(
    path: Path,
    *,
    duration_s: float = 0.5,
    sample_rate: int = 44100,
    freqs: tuple[float, ...] = (440.0, 554.37, 659.25),
    amplitude: float = 0.25,
) -> Path:
    n_frames = int(duration_s * sample_rate)
    samples: list[int] = []
    scale = 32767.0 * amplitude
    inv_n = 1.0 / len(freqs)
    for i in range(n_frames):
        t = i / sample_rate
        val = sum(math.sin(2.0 * math.pi * f * t) for f in freqs) * inv_n
        samples.append(max(-32768, min(32767, round(val * scale))))
    return _write_pcm16_wav(path, samples, sample_rate=sample_rate)


def _make_silence_wav(path: Path, *, duration_s: float = 0.5, sample_rate: int = 44100) -> Path:
    return _write_pcm16_wav(path, [0] * int(duration_s * sample_rate), sample_rate=sample_rate)


def _make_dc_wav(
    path: Path,
    *,
    value: int = 16000,
    duration_s: float = 0.5,
    sample_rate: int = 44100,
) -> Path:
    return _write_pcm16_wav(path, [value] * int(duration_s * sample_rate), sample_rate=sample_rate)


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _make_solid_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    raw = b"".join(b"\x00" + bytes(rgb) * width for _ in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(raw))
        + _png_chunk(b"IEND", b"")
    )


def _is_hex_sha256(value: str) -> bool:
    return len(value) == 64 and all(ch in "0123456789abcdef" for ch in value.lower())


def test_verify_wav_audio_sine_chord_passes(tmp_path: Path) -> None:
    wav_path = _make_sine_chord_wav(tmp_path / "chord.wav")
    result = verify_wav_audio(wav_path)
    assert result.valid is True, f"Expected valid sine chord WAV, got reason={result.reason}"
    assert result.rms_dbfs > -60.0
    assert result.peak_amplitude > 0.1
    assert result.spectral_energy_ratio > 0.5
    assert result.duration_seconds == pytest.approx(0.5, abs=0.02)
    assert _is_hex_sha256(result.sha256)


def test_verify_wav_audio_pure_silence_fails(tmp_path: Path) -> None:
    wav_path = _make_silence_wav(tmp_path / "silence.wav")
    result = verify_wav_audio(wav_path)
    assert result.valid is False
    assert result.reason


def test_verify_wav_audio_dc_only_signal_fails(tmp_path: Path) -> None:
    wav_path = _make_dc_wav(tmp_path / "dc_only.wav", value=16000)
    result = verify_wav_audio(wav_path)
    assert result.valid is False
    assert result.reason


def test_verify_wav_audio_corrupt_and_truncated_fails(tmp_path: Path) -> None:
    corrupt = tmp_path / "corrupt.wav"
    corrupt.write_bytes(b"RIFF\x10\x00\x00\x00WAVEfmt truncated!!!")
    result = verify_wav_audio(corrupt)
    assert result.valid is False
    assert result.reason


def test_assert_daw_action_pure_accepts_valid_hardware_action() -> None:
    before = _make_solid_png(16, 16, (10, 20, 30))
    after = _make_solid_png(16, 16, (200, 120, 40))
    res = assert_daw_action_pure(
        input_backend="x11_xtest",
        action_kind="mouse_click",
        before_png=before,
        after_png=after,
        command="reaper",
    )
    assert res is not None


@pytest.mark.parametrize(
    "banned_token",
    [
        "fluidsynth",
        "reaper -renderproject",
        "-renderproject",
        "daw_osc_midi_driver",
        "osc_bypass",
        "pythonosc",
        "rpc_bypass",
    ],
)
def test_assert_daw_action_pure_rejects_banned_shortcuts(banned_token: str) -> None:
    before = _make_solid_png(16, 16, (0, 0, 0))
    after = _make_solid_png(16, 16, (255, 255, 255))
    with pytest.raises(InputPurityViolationError):
        assert_daw_action_pure(
            input_backend="x11_xtest",
            action_kind="mouse_click",
            before_png=before,
            after_png=after,
            command=banned_token,
        )


def test_assert_daw_action_pure_rejects_synthetic_backend() -> None:
    before = _make_solid_png(16, 16, (0, 0, 0))
    after = _make_solid_png(16, 16, (255, 255, 255))
    with pytest.raises(InputPurityViolationError):
        assert_daw_action_pure(
            input_backend="synthetic",
            action_kind="mouse_click",
            before_png=before,
            after_png=after,
        )


def test_run_daw_gui_crucible_receipt_chain_integrity_and_tamper_detection(tmp_path: Path) -> None:
    wav_path = _make_sine_chord_wav(tmp_path / "render.wav")
    output_path = tmp_path / "receipt.json"
    capture_dir = tmp_path / "captures"
    step_counter = {"i": 0}

    def _step_executor(*_args: Any, **_kwargs: Any) -> tuple[bytes, bytes]:
        i = step_counter["i"]
        step_counter["i"] = i + 1
        before = _make_solid_png(16, 16, (i * 15 % 256, 20, 40))
        after = _make_solid_png(16, 16, ((i * 15 + 120) % 256, 200, 180))
        return before, after

    receipt = run_daw_gui_crucible(
        daw="reaper",
        display=2,
        output_path=output_path,
        capture_dir=capture_dir,
        wav_path=wav_path,
        step_executor=_step_executor,
        input_backend="x11_xtest",
    )

    assert output_path.is_file()
    chain = receipt["purity_chain"]
    ok, msg = verify_purity_receipt_chain(chain)
    assert ok is True, f"Expected intact receipt chain, got: {msg}"

    tampered = json.loads(json.dumps(chain))
    assert len(tampered["entries"]) >= 1
    tampered["entries"][0]["app_id"] = "daw:tampered"
    tampered_ok, _ = verify_purity_receipt_chain(tampered)
    assert tampered_ok is False


def test_validate_daw_display_desktop_1_isolation() -> None:
    with pytest.raises(ValueError):
        validate_daw_display(0)
    with pytest.raises(ValueError):
        validate_daw_display(1)
    assert validate_daw_display(2) == 2


def test_validate_daw_output_path_privacy_rail(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]

    with pytest.raises(PrivatePathViolationError):
        validate_daw_output_path(repo_root / "fractalpus" / "leak.json", repo_root=repo_root)

    capture_path = validate_daw_output_path(
        repo_root / ".ops" / "captures" / "daw_gui_crucible" / "shot.png",
        repo_root=repo_root,
    )
    assert ".ops" in capture_path.parts and "captures" in capture_path.parts

    receipt_path = validate_daw_output_path(
        repo_root / ".ops" / "receipts" / "daw_gui_crucible_receipt.json",
        repo_root=repo_root,
    )
    assert ".ops" in receipt_path.parts and "receipts" in receipt_path.parts

    outside_path = validate_daw_output_path(tmp_path / "out.json", repo_root=repo_root)
    assert outside_path == (tmp_path / "out.json").resolve()


def test_cli_command_discovery() -> None:
    specs = discover_commands()
    assert "gh-daw-gui" in specs


def test_cli_probe_only_json(capsys: pytest.CaptureFixture[str]) -> None:
    exit_code = gh_daw_gui_cmd.main(["--probe-only", "--json"])
    assert exit_code == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert isinstance(payload, dict)
    assert "dynamic_seat_capacity" in payload
    assert isinstance(payload["dynamic_seat_capacity"], dict)


def test_cli_verify_wav_sine_and_silence(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    sine_wav = _make_sine_chord_wav(tmp_path / "sine.wav")
    silence_wav = _make_silence_wav(tmp_path / "silence.wav")

    rc_sine = gh_daw_gui_cmd.main(["--verify-wav", str(sine_wav), "--json"])
    out_sine = capsys.readouterr().out
    assert rc_sine == 0
    assert json.loads(out_sine)["valid"] is True

    rc_silence = gh_daw_gui_cmd.main(["--verify-wav", str(silence_wav), "--json"])
    out_silence = capsys.readouterr().out
    assert rc_silence == 1
    assert json.loads(out_silence)["valid"] is False


def test_cli_display_1_rejected_exit_2() -> None:
    rc = gh_daw_gui_cmd.main(["--probe-only", "--display", "1"])
    assert rc == 2
