"""Behavioral tests for live A/V showcase proof bundle assembly & CLI."""

from __future__ import annotations

import hashlib
import json
import math
import struct
import wave
from pathlib import Path

import pytest

from fractalpus.commands import gh_av_showcase_cmd
from fractalpus.ghost_hands.crucibles.hardware_heavy_app_crucible import _encode_rgb_png
from fractalpus.ghost_hands.crucibles.live_av_showcase_bundle import (
    AUDIO_QUALITY_GATE_EXIT_CODE,
    INPUT_PURITY_EXIT_CODE,
    MANIFEST_SCHEMA,
    assemble_live_av_showcase_bundle,
    inspect_av_showcase_manifest,
    validate_showcase_output_dir,
    verify_av_showcase_manifest,
    verify_frame_sequence_coherence,
)
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError
from fractalpus.ghost_hands.purity_auditor import (
    GENESIS_PREV_HASH,
    compute_receipt_chain_hash,
)


def _write_moving_png_frames(frames_dir: Path, *, count: int = 8, width: int = 64, height: int = 48) -> list[Path]:
    """Write real RGB PNG frames with a moving bright rectangle on a textured background."""
    frames_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for idx in range(count):
        buf = bytearray(width * height * 3)
        rect_x = 4 + (idx * 5) % max(1, width - 16)
        rect_y = 6 + (idx * 3) % max(1, height - 16)
        for y in range(height):
            for x in range(width):
                pos = (y * width + x) * 3
                if rect_x <= x < rect_x + 12 and rect_y <= y < rect_y + 10:
                    buf[pos] = 240
                    buf[pos + 1] = 180
                    buf[pos + 2] = 60
                else:
                    buf[pos] = (20 + x * 2 + idx * 7) % 256
                    buf[pos + 1] = (30 + y * 3) % 256
                    buf[pos + 2] = (55 + (x + y)) % 256
        out = frames_dir / f"frame_{idx:04d}.png"
        out.write_bytes(_encode_rgb_png(width, height, bytes(buf)))
        paths.append(out)
    return paths


def _write_identical_png_frames(frames_dir: Path, *, count: int = 6, width: int = 32, height: int = 24) -> list[Path]:
    frames_dir.mkdir(parents=True, exist_ok=True)
    buf = bytearray(width * height * 3)
    for y in range(height):
        for x in range(width):
            pos = (y * width + x) * 3
            buf[pos] = (x * 7) % 256
            buf[pos + 1] = (y * 9) % 256
            buf[pos + 2] = 120
    png = _encode_rgb_png(width, height, bytes(buf))
    paths: list[Path] = []
    for idx in range(count):
        out = frames_dir / f"frame_{idx:04d}.png"
        out.write_bytes(png)
        paths.append(out)
    return paths


def _write_blank_png_frames(frames_dir: Path, *, count: int = 4, width: int = 32, height: int = 24) -> list[Path]:
    frames_dir.mkdir(parents=True, exist_ok=True)
    png = _encode_rgb_png(width, height, bytes(width * height * 3))
    paths: list[Path] = []
    for idx in range(count):
        out = frames_dir / f"frame_{idx:04d}.png"
        out.write_bytes(png)
        paths.append(out)
    return paths


def _write_musical_wav(path: Path, *, sample_rate: int = 22050, duration_s: float = 1.5) -> Path:
    """Write a clean multi-harmonic chord progression WAV with natural envelope dynamics."""
    path.parent.mkdir(parents=True, exist_ok=True)
    n_samples = int(sample_rate * duration_s)
    freqs = (220.0, 277.18, 329.63, 440.0)
    frames = bytearray()
    for i in range(n_samples):
        t = i / sample_rate
        # Gentle envelope with modulation so dynamics & RMS are realistic and non-clipped.
        env = 0.55 * (0.25 + 0.75 * abs(math.sin(math.pi * t / max(duration_s, 0.01))))
        sample = 0.0
        for h_idx, f in enumerate(freqs):
            sample += math.sin(2.0 * math.pi * f * t) * (0.35 / (h_idx + 1))
        sample *= env
        val = max(-32767, min(32767, int(sample * 32767.0)))
        frames.extend(struct.pack("<h", val))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))
    return path


def _write_silent_wav(path: Path, *, sample_rate: int = 22050, duration_s: float = 1.0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    n_samples = int(sample_rate * duration_s)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x00\x00" * n_samples)
    return path


def _write_clipped_wav(path: Path, *, sample_rate: int = 22050, duration_s: float = 1.0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    n_samples = int(sample_rate * duration_s)
    frames = bytearray()
    for i in range(n_samples):
        val = 32767 if (i % 40) < 20 else -32768
        frames.extend(struct.pack("<h", val))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))
    return path


def _write_sealed_purity_receipts(
    receipts_dir: Path,
    *,
    backend: str = "win32_sendinput",
    extra_text: str | None = None,
    break_chain: bool = False,
) -> Path:
    """Write a chained JSONL purity receipt bundle that passes/fails ``audit_purity_directory``."""
    receipts_dir.mkdir(parents=True, exist_ok=True)
    entries = []
    prev_hash = GENESIS_PREV_HASH
    base_ts = 1_700_000_000_000
    for idx in range(3):
        entry: dict[str, object] = {
            "seq": idx,
            "action": "mouse_move",
            "backend": backend,
            "timestamp_ms": base_ts + idx * 50,
            "hardware_input_events": [
                {
                    "backend": backend,
                    "action": "mouse_move",
                    "timestamp_ms": base_ts + idx * 50,
                }
            ],
            "pre_capture_sha256": hashlib.sha256(f"pre-{idx}".encode()).hexdigest(),
            "post_capture_sha256": hashlib.sha256(f"post-{idx}".encode()).hexdigest(),
            "trajectory": [
                {"x": 100 + idx * 20, "y": 100, "t_ms": base_ts + idx * 50},
                {"x": 110 + idx * 20, "y": 105, "t_ms": base_ts + idx * 50 + 16},
                {"x": 120 + idx * 20, "y": 110, "t_ms": base_ts + idx * 50 + 32},
            ],
            "pixel_delta": 0.12 + idx * 0.02,
            "visual_delta_pct": 12.0 + idx * 2.0,
            "prev_hash": prev_hash,
        }
        if extra_text and idx == 1:
            entry["notes"] = extra_text
        chain_hash = compute_receipt_chain_hash(entry, prev_hash=prev_hash)
        if break_chain and idx == 1:
            chain_hash = "deadbeef" * 8
        entry["chain_hash"] = chain_hash
        prev_hash = chain_hash
        entries.append(entry)

    receipt_file = receipts_dir / "receipts.jsonl"
    receipt_file.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
    return receipts_dir


def test_end_to_end_bundle_assembly_and_tamper_detection(tmp_path: Path) -> None:
    frames_dir = tmp_path / "frames"
    audio_path = _write_musical_wav(tmp_path / "audio.wav")
    receipts_dir = _write_sealed_purity_receipts(tmp_path / "receipts")
    out_dir = tmp_path / "showcase_out"
    _write_moving_png_frames(frames_dir, count=6)

    result = assemble_live_av_showcase_bundle(
        audio_path=audio_path,
        receipts_dir=receipts_dir,
        output_dir=out_dir,
        frames_dir=frames_dir,
        fps=12,
        live=False,
        run_jev_vision=False,
    )

    assert result["ok"] is True, result
    assert result["exit_code"] == 0
    manifest_path = Path(result.get("manifest_path") or (out_dir / "showcase_proof_manifest.json"))
    assert manifest_path.exists()

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["schema"] == MANIFEST_SCHEMA
    assert verify_av_showcase_manifest(manifest_path) is True

    # Tamper manifest JSON -> verification must fail.
    tampered_path = tmp_path / "tampered_manifest.json"
    tampered = dict(manifest)
    tampered["status"] = "forged_status"
    tampered_path.write_text(json.dumps(tampered, indent=2), encoding="utf-8")
    assert verify_av_showcase_manifest(tampered_path) is False

    # Modify an artifact byte on disk -> verification must fail.
    artifacts = manifest.get("artifacts", {})
    wav_entry = artifacts.get("wav") if isinstance(artifacts, dict) else None
    target_to_corrupt = Path(wav_entry["path"]) if isinstance(wav_entry, dict) and wav_entry.get("path") else audio_path
    data = bytearray(target_to_corrupt.read_bytes())
    data[-1] ^= 0xFF
    target_to_corrupt.write_bytes(bytes(data))
    assert verify_av_showcase_manifest(manifest_path) is False


@pytest.mark.parametrize(
    ("extra_text", "break_chain"),
    [
        ("shortcut: import bpy", False),
        ("rendered via fluidsynth", False),
        (None, True),
    ],
)
def test_purity_gate_rejects_violations_fail_closed(
    tmp_path: Path,
    extra_text: str | None,
    break_chain: bool,
) -> None:
    frames_dir = tmp_path / "frames"
    audio_path = _write_musical_wav(tmp_path / "audio.wav")
    receipts_dir = _write_sealed_purity_receipts(
        tmp_path / "receipts",
        extra_text=extra_text,
        break_chain=break_chain,
    )
    _write_moving_png_frames(frames_dir, count=4)

    result = assemble_live_av_showcase_bundle(
        audio_path=audio_path,
        receipts_dir=receipts_dir,
        output_dir=tmp_path / "out",
        frames_dir=frames_dir,
        fps=12,
    )
    assert result["ok"] is False
    assert result["exit_code"] == INPUT_PURITY_EXIT_CODE


@pytest.mark.parametrize("wav_kind", ["silent", "clipped"])
def test_audio_quality_gate_rejects_silent_and_clipped_wav(tmp_path: Path, wav_kind: str) -> None:
    frames_dir = tmp_path / "frames"
    audio_path = (
        _write_silent_wav(tmp_path / "silent.wav")
        if wav_kind == "silent"
        else _write_clipped_wav(tmp_path / "clipped.wav")
    )
    receipts_dir = _write_sealed_purity_receipts(tmp_path / "receipts")
    _write_moving_png_frames(frames_dir, count=4)

    result = assemble_live_av_showcase_bundle(
        audio_path=audio_path,
        receipts_dir=receipts_dir,
        output_dir=tmp_path / "out",
        frames_dir=frames_dir,
        fps=12,
    )
    assert result["ok"] is False
    assert result["exit_code"] == AUDIO_QUALITY_GATE_EXIT_CODE


def test_frame_coherence_rejects_frozen_and_blank_frames(tmp_path: Path) -> None:
    moving_dir = tmp_path / "moving"
    frozen_dir = tmp_path / "frozen"
    blank_dir = tmp_path / "blank"
    _write_moving_png_frames(moving_dir, count=5)
    _write_identical_png_frames(frozen_dir, count=5)
    _write_blank_png_frames(blank_dir, count=4)

    assert verify_frame_sequence_coherence(moving_dir)["ok"] is True
    assert verify_frame_sequence_coherence(frozen_dir)["ok"] is False
    assert verify_frame_sequence_coherence(blank_dir)["ok"] is False


def test_hard_privacy_rail_output_dir_validation(tmp_path: Path) -> None:
    # Outside-git tmp_path is allowed.
    accepted_tmp = validate_showcase_output_dir(tmp_path / "showcase_proof")
    assert accepted_tmp.is_absolute()

    # Fake repo root with .ops/captures/ is allowed.
    fake_repo = tmp_path / "repo"
    (fake_repo / ".git").mkdir(parents=True)
    ignored_dir = fake_repo / ".ops" / "captures" / "showcase_proof"
    accepted_ops = validate_showcase_output_dir(ignored_dir, repo_root=fake_repo)
    assert accepted_ops == ignored_dir.resolve()

    # Traversal with '..' is rejected fail-closed.
    with pytest.raises(PrivatePathViolationError):
        validate_showcase_output_dir(fake_repo / ".ops" / "captures" / ".." / ".." / "escape", repo_root=fake_repo)

    # Tracked-looking path inside repo root is rejected fail-closed.
    with pytest.raises(PrivatePathViolationError):
        validate_showcase_output_dir(fake_repo / "docs" / "showcase_proof", repo_root=fake_repo)


def test_honesty_ladder_jev_vision_and_live_provenance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    monkeypatch.delenv("SYSTEMONE_API_KEY", raising=False)

    frames_dir = tmp_path / "frames"
    audio_path = _write_musical_wav(tmp_path / "audio.wav")
    receipts_dir = _write_sealed_purity_receipts(tmp_path / "receipts")
    _write_moving_png_frames(frames_dir, count=4)

    unit_result = assemble_live_av_showcase_bundle(
        audio_path=audio_path,
        receipts_dir=receipts_dir,
        output_dir=tmp_path / "out_unit",
        frames_dir=frames_dir,
        fps=12,
        live=False,
        run_jev_vision=False,
    )
    assert unit_result["ok"] is True
    assert unit_result.get("jev_vision_status") in {"not_requested", "skipped_unconfigured"}
    assert unit_result.get("verification_level") != "live_verified"

    live_result = assemble_live_av_showcase_bundle(
        audio_path=audio_path,
        receipts_dir=receipts_dir,
        output_dir=tmp_path / "out_live",
        frames_dir=frames_dir,
        fps=12,
        live=True,
        run_jev_vision=True,
    )
    assert live_result["ok"] is True
    assert live_result.get("jev_vision_status") in {"skipped_unconfigured", "not_requested"}
    assert (live_result.get("jev_vision_receipt") or {}).get("verified") is not True


def test_cli_exit_codes_and_json_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # Exit 2 on missing required args.
    rc = gh_av_showcase_cmd.main(["--assemble", "--json"])
    assert rc == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["exit_code"] == 2

    # Exit 0 on valid --assemble and --verify.
    frames_dir = tmp_path / "frames"
    audio_path = _write_musical_wav(tmp_path / "audio.wav")
    receipts_dir = _write_sealed_purity_receipts(tmp_path / "receipts")
    _write_moving_png_frames(frames_dir, count=5)
    out_dir = tmp_path / "cli_out"

    rc = gh_av_showcase_cmd.main(
        [
            "--assemble",
            "--frames-dir",
            str(frames_dir),
            "--audio",
            str(audio_path),
            "--receipts-dir",
            str(receipts_dir),
            "--output-dir",
            str(out_dir),
            "--fps",
            "12",
            "--json",
        ]
    )
    assert rc == 0
    assemble_payload = json.loads(capsys.readouterr().out)
    assert assemble_payload["ok"] is True
    manifest_path = Path(assemble_payload.get("manifest_path") or (out_dir / "showcase_proof_manifest.json"))

    rc = gh_av_showcase_cmd.main(["--verify", str(manifest_path), "--json"])
    assert rc == 0
    verify_payload = json.loads(capsys.readouterr().out)
    assert verify_payload["ok"] is True

    # Exit 1 on tampered manifest --verify.
    tampered = json.loads(manifest_path.read_text(encoding="utf-8"))
    tampered["status"] = "tampered"
    tampered_path = tmp_path / "bad_manifest.json"
    tampered_path.write_text(json.dumps(tampered), encoding="utf-8")
    rc = gh_av_showcase_cmd.main(["--verify", str(tampered_path), "--json"])
    assert rc == 1
    assert inspect_av_showcase_manifest(tampered_path)["ok"] is False

    # Exit 3 on purity violation.
    bad_receipts = _write_sealed_purity_receipts(tmp_path / "bad_receipts", extra_text="import bpy")
    rc = gh_av_showcase_cmd.main(
        [
            "--assemble",
            "--frames-dir",
            str(frames_dir),
            "--audio",
            str(audio_path),
            "--receipts-dir",
            str(bad_receipts),
            "--output-dir",
            str(tmp_path / "cli_bad_out"),
            "--json",
        ]
    )
    assert rc == INPUT_PURITY_EXIT_CODE
