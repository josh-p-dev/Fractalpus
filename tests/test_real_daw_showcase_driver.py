"""Tests for real DAW showcase driver (Canon Law 1) and CLI."""

from __future__ import annotations

import hashlib
import json
import math
import struct
import subprocess
import wave
from pathlib import Path
from typing import Any

import pytest

from fractalpus import commands as fractalpus_commands
from fractalpus.cli import main as cli_main
from fractalpus.ghost_hands.crucibles.hardware_heavy_app_crucible import (
    _encode_rgb_png,
)
from fractalpus.ghost_hands.purity_auditor import (
    GENESIS_PREV_HASH,
    compute_receipt_chain_hash,
)
from fractalpus.ghost_hands.real_daw_showcase_driver import (
    AUDIO_QUALITY_GATE_EXIT_CODE,
    INPUT_PURITY_EXIT_CODE,
    InputPurityViolationError,
    PrivatePathViolationError,
    RealDawWmClassViolationError,
    assemble_real_daw_showcase,
    build_real_daw_action_plan,
    run_real_daw_docker_seat,
    validate_real_daw_actions,
    validate_real_daw_command,
    validate_real_daw_output_dir,
    verify_orchestral_wav_quality,
    verify_real_daw_showcase_manifest,
    verify_real_daw_wm_class,
)


def _write_moving_png_frames(
    frames_dir: Path,
    *,
    count: int = 6,
    width: int = 64,
    height: int = 48,
) -> list[Path]:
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


def _write_orchestral_chord_wav(
    path: Path,
    *,
    sample_rate: int = 22050,
    duration_s: float = 1.5,
) -> Path:
    """Synthesize a multi-band orchestral chord (low bass + mid strings + high harmonics)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    n_samples = int(sample_rate * duration_s)
    # Low (110 Hz), mid (440/660 Hz), high (3300/4400 Hz)
    partials = (
        (110.0, 0.30),
        (440.0, 0.25),
        (660.0, 0.20),
        (3300.0, 0.12),
        (4400.0, 0.10),
    )
    frames = bytearray()
    for i in range(n_samples):
        t = i / sample_rate
        env = 0.55 * (0.25 + 0.75 * abs(math.sin(math.pi * t / max(duration_s, 0.01))))
        sample = sum(amp * math.sin(2.0 * math.pi * freq * t) for freq, amp in partials) * env
        val = max(-32767, min(32767, int(sample * 32767.0)))
        frames.extend(struct.pack("<h", val))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))
    return path


def _write_sealed_purity_receipts(receipts_dir: Path, *, backend: str = "x11_xtest") -> Path:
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
        chain_hash = compute_receipt_chain_hash(entry, prev_hash=prev_hash)
        entry["chain_hash"] = chain_hash
        prev_hash = chain_hash
        entries.append(entry)

    receipt_file = receipts_dir / "receipts.jsonl"
    receipt_file.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
    return receipts_dir


# ---------------------------------------------------------------------------
# 1. Anti-Tkinter / Real-DAW WM_CLASS Gate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_wm_class", "expected_daw"),
    [
        ("LMMS", "lmms"),
        ("lmms", "lmms"),
        ("REAPER", "reaper"),
        ("reaper", "reaper"),
        ('WM_CLASS(STRING) = "lmms", "LMMS"', "lmms"),
        ('WM_CLASS(STRING) = "reaper", "REAPER"', "reaper"),
    ],
)
def test_wm_class_gate_accepts_real_daws(raw_wm_class: str, expected_daw: str) -> None:
    res = verify_real_daw_wm_class(raw_wm_class)
    assert res["ok"] is True
    assert res["daw_name"] == expected_daw
    assert res["anti_tkinter_verified"] is True


@pytest.mark.parametrize(
    "bad_wm_class",
    [
        "Tk",
        "tkinter",
        "Toplevel",
        "python3",
        "wish",
        "",
        "   ",
        "notepad",
        'WM_CLASS(STRING) = "tk", "LMMS"',
    ],
)
def test_wm_class_gate_rejects_standins_and_unknown_apps(bad_wm_class: str) -> None:
    with pytest.raises(RealDawWmClassViolationError) as exc_info:
        verify_real_daw_wm_class(bad_wm_class)
    assert exc_info.value.exit_code == INPUT_PURITY_EXIT_CODE


# ---------------------------------------------------------------------------
# 2. Canon Law 1 Hard-Ban Gate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "banned_cmd",
    [
        "fluidsynth -ni font.sf2 song.mid",
        "reaper -renderproject session.rpp",
        "lmms render project.mmpz -o out.wav",
        "lmms -r project.mmpz -o out.wav",
        "python -c 'import pythonosc'",
        "send osc://localhost:9000/play",
        "python -c 'import xmlrpc.client'",
        "SendMessage hwnd WM_SETTEXT 0 text",
        "blender --python-expr 'import bpy'",
        "blender --background scene.blend",
    ],
)
def test_command_hard_ban_gate_rejects_shortcuts(banned_cmd: str) -> None:
    with pytest.raises(InputPurityViolationError):
        validate_real_daw_command(banned_cmd)


def test_actions_gate_rejects_mock_backend_and_teleport_jumps() -> None:
    with pytest.raises(InputPurityViolationError):
        validate_real_daw_actions([{"backend": "mock_backend", "kind": "mouse_click", "x": 10, "y": 10}])

    with pytest.raises(InputPurityViolationError):
        validate_real_daw_actions(
            [
                {"backend": "x11_xtest", "kind": "mouse_move", "x": 100, "y": 100},
                {"backend": "x11_xtest", "kind": "mouse_move", "x": 600, "y": 100},
            ]
        )


@pytest.mark.parametrize("daw", ["lmms", "reaper"])
def test_build_real_daw_action_plan_passes_validation(daw: str) -> None:
    plan = build_real_daw_action_plan(daw=daw)
    assert plan["daw"] == daw
    assert plan["validation"]["ok"] is True
    assert len(plan["actions"]) > 0


# ---------------------------------------------------------------------------
# 3. Real WAV Spectral Quality Gate
# ---------------------------------------------------------------------------


def test_wav_quality_gate_rejects_silence_and_clipping(tmp_path: Path) -> None:
    silence = _write_silent_wav(tmp_path / "silence.wav")
    silence_res = verify_orchestral_wav_quality(silence)
    assert silence_res["passed"] is False
    assert silence_res["exit_code"] == AUDIO_QUALITY_GATE_EXIT_CODE

    clipped = _write_clipped_wav(tmp_path / "clipped.wav")
    clipped_res = verify_orchestral_wav_quality(clipped)
    assert clipped_res["passed"] is False
    assert clipped_res["exit_code"] == AUDIO_QUALITY_GATE_EXIT_CODE


def test_wav_quality_gate_accepts_orchestral_multiband_chord(tmp_path: Path) -> None:
    chord = _write_orchestral_chord_wav(tmp_path / "orchestral_chord.wav")
    res = verify_orchestral_wav_quality(chord)
    assert res["passed"] is True
    assert res["exit_code"] == 0
    bands = res["band_energy_ratios"]
    assert bands["low"] > 0.0
    assert bands["mid"] > 0.0
    assert bands["high"] > 0.0


# ---------------------------------------------------------------------------
# 4. Hard Privacy Rail
# ---------------------------------------------------------------------------


def test_output_dir_privacy_rail(tmp_path: Path) -> None:
    fake_repo = tmp_path / "repo"
    (fake_repo / ".git").mkdir(parents=True)
    tracked_dir = fake_repo / "fractalpus" / "out"
    with pytest.raises(PrivatePathViolationError):
        validate_real_daw_output_dir(tracked_dir, repo_root=fake_repo)

    with pytest.raises(PrivatePathViolationError):
        validate_real_daw_output_dir(tmp_path / "a" / ".." / "b")

    with pytest.raises(PrivatePathViolationError):
        validate_real_daw_output_dir(r"\\server\share\captures")

    ignored_dir = fake_repo / ".ops" / "captures" / "real_studio_proof"
    assert validate_real_daw_output_dir(ignored_dir, repo_root=fake_repo) == ignored_dir.resolve()
    assert validate_real_daw_output_dir(tmp_path / "outside_out") == (tmp_path / "outside_out").resolve()


# ---------------------------------------------------------------------------
# 5. Showcase Manifest Assembly & Cryptographic Tamper Detection
# ---------------------------------------------------------------------------


def test_assemble_and_verify_manifest_and_tamper_detection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    monkeypatch.delenv("SYSTEMONE_API_KEY", raising=False)

    wav_path = _write_orchestral_chord_wav(tmp_path / "score.wav")
    receipts_dir = _write_sealed_purity_receipts(tmp_path / "receipts")
    frames_dir = tmp_path / "frames"
    _write_moving_png_frames(frames_dir, count=6)
    out_dir = tmp_path / "showcase_out"

    manifest = assemble_real_daw_showcase(
        audio_path=wav_path,
        receipts_dir=receipts_dir,
        output_dir=out_dir,
        frames_dir=frames_dir,
        fps=12,
        daw="lmms",
        wm_class='WM_CLASS(STRING) = "lmms", "LMMS"',
        run_jev_vision=True,
        live=True,
    )
    manifest_path = Path(manifest["manifest_path"])
    assert manifest["jev_vision"]["status"] == "skipped_unconfigured"
    assert manifest["jev_vision"]["verified"] is False
    # Without verified hosted Jev Vision, live=True must not claim live_verified
    assert manifest["verification_level"] != "live_verified"
    if manifest["ok"]:
        assert manifest["verification_level"] == "unit_verified"

    verify_ok = verify_real_daw_showcase_manifest(manifest_path)
    assert verify_ok["ok"] is True

    # Tamper with WAV byte -> must fail closed
    orig_wav = wav_path.read_bytes()
    wav_path.write_bytes(orig_wav[:-1] + bytes([orig_wav[-1] ^ 0xFF]))
    verify_wav_tamper = verify_real_daw_showcase_manifest(manifest_path)
    assert verify_wav_tamper["ok"] is False

    # Restore WAV, tamper with manifest -> must fail closed
    wav_path.write_bytes(orig_wav)
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    data["daw"] = "reaper"
    manifest_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    verify_manifest_tamper = verify_real_daw_showcase_manifest(manifest_path)
    assert verify_manifest_tamper["ok"] is False


# ---------------------------------------------------------------------------
# 6. Live CLI Entrypoint Dispatch (ORGAN_WIRING_GATE)
# ---------------------------------------------------------------------------


def test_commands_registry_live_entrypoint_dispatch(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fractalpus_commands.discover_commands()
    spec = fractalpus_commands.get_command_spec("gh-real-daw-showcase")
    assert spec is not None
    assert spec.dispatch is not None

    rc_plan = spec.dispatch(["--plan", "--json"])
    assert rc_plan == 0
    plan_payload = json.loads(capsys.readouterr().out)
    assert plan_payload["daw"] == "lmms"
    assert plan_payload["validation"]["ok"] is True

    wav_path = _write_orchestral_chord_wav(tmp_path / "cmd_chord.wav")
    rc_wav = spec.dispatch(["--verify-wav", str(wav_path), "--json"])
    assert rc_wav == 0
    wav_payload = json.loads(capsys.readouterr().out)
    assert wav_payload["passed"] is True
    assert wav_payload["exit_code"] == 0


def test_cli_dispatch_plan_verify_wav_and_manifest(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc_plan = cli_main(["gh-real-daw-showcase", "--plan", "--json"])
    assert rc_plan == 0
    plan_payload = json.loads(capsys.readouterr().out)
    assert plan_payload["daw"] == "lmms"
    assert plan_payload["validation"]["ok"] is True

    wav_path = _write_orchestral_chord_wav(tmp_path / "cli_chord.wav")
    rc_wav = cli_main(["gh-real-daw-showcase", "--verify-wav", str(wav_path), "--json"])
    assert rc_wav == 0
    wav_payload = json.loads(capsys.readouterr().out)
    assert wav_payload["passed"] is True
    assert wav_payload["exit_code"] == 0

    receipts_dir = _write_sealed_purity_receipts(tmp_path / "cli_receipts")
    frames_dir = tmp_path / "cli_frames"
    _write_moving_png_frames(frames_dir, count=6)
    out_dir = tmp_path / "cli_out"
    manifest = assemble_real_daw_showcase(
        audio_path=wav_path,
        receipts_dir=receipts_dir,
        output_dir=out_dir,
        frames_dir=frames_dir,
        fps=12,
        daw="lmms",
    )
    manifest_path = Path(manifest["manifest_path"])
    rc_manifest = cli_main(["gh-real-daw-showcase", "--verify-manifest", str(manifest_path), "--json"])
    assert rc_manifest == 0
    manifest_payload = json.loads(capsys.readouterr().out)
    assert manifest_payload["ok"] is True


# ---------------------------------------------------------------------------
# 7. Live Docker Seat (Openbox + PulseAudio + 30x0.5s WM_CLASS + XTest + WAV/PNG)
# ---------------------------------------------------------------------------


def test_run_real_daw_docker_seat_live_openbox_pulse_xtest_and_captures(tmp_path: Path) -> None:
    out_dir = tmp_path / "live_seat_out"
    seen_commands: list[list[str]] = []

    def fake_runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen_commands.append(cmd)
        if "inspect" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="[]\n", stderr="")
        # Simulate container writing before/after PNGs and live PulseAudio WAV
        (out_dir / "lmms_before.png").write_bytes(b"\x89PNG\r\n\x1a\nbefore")
        (out_dir / "lmms_after.png").write_bytes(b"\x89PNG\r\n\x1a\nafter")
        _write_orchestral_chord_wav(out_dir / "lmms_orchestral_live.wav")
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout='WM_CLASS(STRING) = "lmms", "LMMS"\n',
            stderr="",
        )

    res = run_real_daw_docker_seat(
        output_dir=out_dir,
        daw="lmms",
        duration_s=8.0,
        display=99,
        live=True,
        runner=fake_runner,
    )

    assert res["ok"] is True
    assert res["verification_level"] == "live_verified"
    assert res["wm_class_verification"]["daw_name"] == "lmms"

    # Verify container shell script contains Openbox, PulseAudio null sink, 30x0.5s loop, x11grab, pulse monitor
    docker_run_cmd = seen_commands[-1]
    shell_script = docker_run_cmd[-1]
    assert "Xvfb :99 -screen 0 1280x720x24" in shell_script
    assert "openbox >/dev/null 2>&1 &" in shell_script
    assert "pulseaudio --start --exit-idle-time=-1" in shell_script
    assert "pactl load-module module-null-sink sink_name=studio_out" in shell_script
    assert "mkdir -p /root/Documents/lmms/projects /root/Documents/lmms/samples" in shell_script
    assert "cp /workspace/out/lmmsrc.xml /root/.lmmsrc.xml" in shell_script
    assert "lmms --allowroot /workspace/out/original_orchestral_score.mmp" in shell_script
    assert "for i in $(seq 1 30)" in shell_script
    assert "wmctrl -lx" in shell_script
    assert "xdotool search --class lmms" in shell_script
    assert 'xprop -id "$wid" WM_CLASS' in shell_script
    assert "ffmpeg -y -f x11grab" in shell_script
    assert "ffmpeg -y -f pulse -i studio_out.monitor -t 8" in shell_script
    assert "xdotool key space" in shell_script
    assert "fluidsynth" not in shell_script.lower()
    assert "lmms -r" not in shell_script.lower()
    assert "lmms render" not in shell_script.lower()
    assert "reaper -renderproject" not in shell_script.lower()

    # Verify generated .lmmsrc.xml and original 3-track .mmp project
    lmmsrc_raw = Path(res["lmmsrc_path"]).read_bytes()
    assert b"\r" not in lmmsrc_raw
    lmmsrc_text = lmmsrc_raw.decode("utf-8")
    assert 'workingdir="/root/Documents/lmms/"' in lmmsrc_text
    assert 'configured="1"' in lmmsrc_text
    assert 'audiodev="PulseAudio"' in lmmsrc_text
    assert 'audioiface="pulseaudio"' in lmmsrc_text
    assert 'sf2dir="/usr/share/sounds/sf2"' in lmmsrc_text
    assert 'showsplash="0"' in lmmsrc_text
    assert 'mididev="Dummy (no MIDI support)"' in lmmsrc_text

    mmp_text = Path(res["mmp_project_path"]).read_text(encoding="utf-8")
    assert 'patch="48"' in mmp_text
    assert 'patch="61"' in mmp_text
    assert 'patch="47"' in mmp_text
    assert "FluidR3_GM.sf2" in mmp_text

    # Verify generated XTest script (no --sync, no CRLF, Canon Law 1 clean)
    xtest_raw = Path(res["xtest_script_path"]).read_bytes()
    assert b"\r" not in xtest_raw
    xtest_script = xtest_raw.decode("utf-8")
    assert "xdotool mousemove " in xtest_script
    assert "mousemove --sync" not in xtest_script
    assert "--sync" not in shell_script
    assert "fluidsynth" not in xtest_script.lower()

    # Verify captured WAV/PNG paths and WAV quality gate
    assert res["captured_wav_exists"] is True
    assert res["before_png_exists"] is True
    assert res["after_png_exists"] is True
    assert Path(res["captured_wav_path"]) == out_dir / "lmms_orchestral_live.wav"
    assert Path(res["before_png_path"]) == out_dir / "lmms_before.png"
    assert Path(res["after_png_path"]) == out_dir / "lmms_after.png"
    assert res["wav_quality"] is not None
    assert res["wav_quality"]["passed"] is True
    assert res["wav_quality"]["exit_code"] == 0
