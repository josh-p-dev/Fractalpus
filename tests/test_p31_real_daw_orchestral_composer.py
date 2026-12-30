"""Behavioral tests for real DAW orchestral composer and driver integration (Canon Law 1)."""

from __future__ import annotations

import hashlib
import json
import math
import struct
import subprocess
import wave
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands.crucibles.hardware_heavy_app_crucible import (
    _encode_rgb_png,
)
from fractalpus.ghost_hands.purity_auditor import (
    GENESIS_PREV_HASH,
    compute_receipt_chain_hash,
)
from fractalpus.ghost_hands.real_daw_orchestral_composer import (
    DEFAULT_GM_SOUNDFONT_PATHS,
    build_live_pulse_recording_command,
    build_lmms_config_xml,
    build_orchestral_gui_action_plan,
    build_original_orchestral_score,
    render_lmms_mmp_xml,
    verify_orchestral_composition_receipt,
)
from fractalpus.ghost_hands.real_daw_showcase_driver import (
    AUDIO_QUALITY_GATE_EXIT_CODE,
    InputPurityViolationError,
    RealDawWmClassViolationError,
    assemble_real_daw_showcase,
    build_real_daw_action_plan,
    run_real_daw_docker_seat,
    validate_real_daw_actions,
    validate_real_daw_command,
    verify_real_daw_showcase_manifest,
)

BANNED_SHORTCUT_TOKENS = (
    "fluidsynth",
    "lmms -r",
    "reaper -renderproject",
    "pythonosc",
    "WM_SETTEXT",
    "bpy",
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


def _write_single_tone_wav(
    path: Path,
    *,
    freq_hz: float = 440.0,
    sample_rate: int = 22050,
    duration_s: float = 1.5,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    n_samples = int(sample_rate * duration_s)
    frames = bytearray()
    for i in range(n_samples):
        t = i / sample_rate
        sample = 0.5 * math.sin(2.0 * math.pi * freq_hz * t)
        val = max(-32767, min(32767, int(sample * 32767.0)))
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
    """Synthesize a multi-band orchestral chord (low 110 + mid 440/660 + high 3300/4400 Hz)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    n_samples = int(sample_rate * duration_s)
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


def _write_sealed_purity_receipts(receipts_dir: Path, *, count: int = 2) -> Path:
    receipts_dir.mkdir(parents=True, exist_ok=True)
    prev_hash = GENESIS_PREV_HASH
    lines: list[str] = []
    for i in range(count):
        before_path = receipts_dir / f"before_{i}.png"
        after_path = receipts_dir / f"after_{i}.png"
        before_bytes = f"frame-before-{i}".encode()
        after_bytes = f"frame-after-{i}-mutated".encode()
        before_path.write_bytes(before_bytes)
        after_path.write_bytes(after_bytes)
        record: dict[str, Any] = {
            "action_index": i,
            "action_type": "mouse_click",
            "source_backend": "x11_xtest",
            "prev_hash": prev_hash,
            "before_sha256": hashlib.sha256(before_bytes).hexdigest(),
            "after_sha256": hashlib.sha256(after_bytes).hexdigest(),
        }
        record["chain_hash"] = compute_receipt_chain_hash(record)
        prev_hash = record["chain_hash"]
        lines.append(json.dumps(record, sort_keys=True))
    (receipts_dir / "receipts.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return receipts_dir


# ---------------------------------------------------------------------------
# 1. Original Multi-Track Orchestral Score Specification
# ---------------------------------------------------------------------------


def test_build_original_orchestral_score_structure() -> None:
    score = build_original_orchestral_score()
    assert score.is_original is True
    assert score.demo_file_used is False
    assert len(score.tracks) >= 3

    programs = {t.gm_program for t in score.tracks}
    assert {48, 61, 47}.issubset(programs)

    by_program = {t.gm_program: t for t in score.tracks}
    assert by_program[48].voice_role == "strings"
    assert len(by_program[48].notes) >= 6
    assert by_program[61].voice_role == "brass"
    assert len(by_program[61].notes) >= 4
    assert by_program[47].voice_role == "percussion_timpani"
    assert len(by_program[47].notes) >= 4

    for track in score.tracks:
        assert len(track.notes) > 0
        assert track.sf2_path in DEFAULT_GM_SOUNDFONT_PATHS


def test_build_lmms_config_xml_structure() -> None:
    xml_text = build_lmms_config_xml()
    root = ET.fromstring(xml_text)
    assert root.tag == "lmms"
    app = root.find("app")
    mixer = root.find("mixer")
    paths = root.find("paths")
    assert app is not None and app.attrib["showsplash"] == "0"
    assert mixer is not None and mixer.attrib["audioiface"] == "pulseaudio"
    assert paths is not None
    assert paths.attrib["workingdir"] == "/root/Documents/lmms/"
    assert paths.attrib["sf2dir"] == "/usr/share/sounds/sf2"


def test_render_lmms_mmp_xml_original_three_track_score() -> None:
    score = build_original_orchestral_score()
    mmp_xml = render_lmms_mmp_xml(score)

    root = ET.fromstring(mmp_xml)
    assert root.tag == "lmms-project"
    assert root.attrib["type"] == "song"

    sf2_nodes = root.findall(".//sf2player")
    assert len(sf2_nodes) == 3
    patches = {int(node.attrib["patch"]) for node in sf2_nodes}
    assert patches == {48, 61, 47}
    for node in sf2_nodes:
        assert node.attrib["src"] == "/usr/share/sounds/sf2/FluidR3_GM.sf2"

    note_nodes = root.findall(".//note")
    expected_notes = sum(len(t.notes) for t in score.tracks)
    assert len(note_nodes) == expected_notes

    lower_xml = mmp_xml.lower()
    for token in BANNED_SHORTCUT_TOKENS:
        assert token.lower() not in lower_xml


# ---------------------------------------------------------------------------
# 2. Hardware Action Plan Generation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("backend", ["xdotool_xtest", "uinput"])
def test_build_orchestral_gui_action_plan_smooth_and_pure(backend: str) -> None:
    score = build_original_orchestral_score()
    plan = build_orchestral_gui_action_plan(score, daw="lmms", display=99, backend=backend)

    assert plan["backend"] == backend
    assert plan["canon_law_1_verified"] is True
    assert plan["validation"]["ok"] is True

    actions = plan["actions"]
    assert len(actions) > 0
    val = validate_real_daw_actions(actions, max_step_px=400.0)
    assert val["ok"] is True

    prev_xy: tuple[float, float] | None = None
    for action in actions:
        if action.get("action") == "mouse_move":
            x, y = float(action["x"]), float(action["y"])
            if prev_xy is not None:
                dist = math.hypot(x - prev_xy[0], y - prev_xy[1])
                assert dist <= 400.0
            prev_xy = (x, y)

    serialized = json.dumps(plan).lower()
    for token in BANNED_SHORTCUT_TOKENS:
        assert token.lower() not in serialized


# ---------------------------------------------------------------------------
# 3. Live PulseAudio Recording Command Builder
# ---------------------------------------------------------------------------


def test_build_live_pulse_recording_command_ffmpeg_and_parec(tmp_path: Path) -> None:
    out_wav = tmp_path / "live_capture.wav"

    ffmpeg_cmd = build_live_pulse_recording_command(out_wav, duration_s=6.0, backend="ffmpeg")
    assert ffmpeg_cmd[0] == "ffmpeg"
    assert "-f" in ffmpeg_cmd and "pulse" in ffmpeg_cmd
    validate_real_daw_command(ffmpeg_cmd)

    parec_cmd = build_live_pulse_recording_command(out_wav, duration_s=6.0, backend="parec")
    assert parec_cmd[0] == "parec"
    validate_real_daw_command(parec_cmd)

    with pytest.raises((ValueError, InputPurityViolationError)):
        build_live_pulse_recording_command(out_wav, backend="invalid_backend")


# ---------------------------------------------------------------------------
# 4. Multi-Band Spectral Quality Gate Verification
# ---------------------------------------------------------------------------


def test_verify_orchestral_composition_receipt_audio_quality(tmp_path: Path) -> None:
    score = build_original_orchestral_score()

    chord_wav = _write_orchestral_chord_wav(tmp_path / "chord.wav")
    ok_res = verify_orchestral_composition_receipt(chord_wav, score=score)
    assert ok_res["ok"] is True
    assert ok_res["passed"] is True
    assert ok_res["exit_code"] == 0
    assert ok_res["audio_quality"]["passed"] is True

    silent_wav = _write_silent_wav(tmp_path / "silent.wav")
    silent_res = verify_orchestral_composition_receipt(silent_wav, score=score)
    assert silent_res["ok"] is False
    assert silent_res["passed"] is False
    assert silent_res["exit_code"] == AUDIO_QUALITY_GATE_EXIT_CODE

    tone_wav = _write_single_tone_wav(tmp_path / "single_tone.wav", freq_hz=440.0)
    tone_res = verify_orchestral_composition_receipt(tone_wav, score=score)
    assert tone_res["ok"] is False
    assert tone_res["passed"] is False
    assert tone_res["exit_code"] == AUDIO_QUALITY_GATE_EXIT_CODE


# ---------------------------------------------------------------------------
# 5. Real X11 WM_CLASS Verification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("wm_class", ["lmms", "reaper"])
def test_verify_orchestral_composition_receipt_allows_real_daws(
    tmp_path: Path,
    wm_class: str,
) -> None:
    chord_wav = _write_orchestral_chord_wav(tmp_path / f"{wm_class}.wav")
    res = verify_orchestral_composition_receipt(chord_wav, wm_class=wm_class)
    assert res["ok"] is True
    assert res["wm_class_verification"]["ok"] is True


@pytest.mark.parametrize("wm_class", ["Tk", "tkinter", "python3"])
def test_verify_orchestral_composition_receipt_rejects_standins(
    tmp_path: Path,
    wm_class: str,
) -> None:
    chord_wav = _write_orchestral_chord_wav(tmp_path / f"{wm_class}.wav")
    with pytest.raises(RealDawWmClassViolationError):
        verify_orchestral_composition_receipt(chord_wav, wm_class=wm_class)


# ---------------------------------------------------------------------------
# 6. Integration Through real_daw_showcase_driver
# ---------------------------------------------------------------------------


def test_build_real_daw_action_plan_includes_orchestral_fields() -> None:
    plan = build_real_daw_action_plan(daw="lmms", display=99)
    assert "orchestral_score" in plan
    assert "orchestral_composition_plan" in plan
    assert plan["orchestral_score"]["is_original"] is True
    assert plan["orchestral_score"]["demo_file_used"] is False
    assert plan["orchestral_composition_plan"]["canon_law_1_verified"] is True


def test_run_real_daw_docker_seat_live_with_injected_runner(tmp_path: Path) -> None:
    out_dir = tmp_path / "orchestral_seat_out"
    captured_cmds: list[list[str]] = []

    def fake_runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured_cmds.append(cmd)
        if "inspect" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="[]\n", stderr="")
        (out_dir / "lmms_before.png").write_bytes(b"\x89PNG\r\n\x1a\nbefore")
        (out_dir / "lmms_after.png").write_bytes(b"\x89PNG\r\n\x1a\nafter")
        _write_orchestral_chord_wav(out_dir / "lmms_orchestral_live.wav")
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout='WM_CLASS(STRING) = "lmms", "LMMS"\n',
            stderr="",
        )

    res = run_real_daw_docker_seat(output_dir=out_dir, daw="lmms", live=True, runner=fake_runner)
    assert res["ok"] is True
    assert res["verification_level"] == "live_verified"
    assert res["captured_wav_exists"] is True
    assert res["before_png_exists"] is True
    assert res["after_png_exists"] is True
    assert res["wav_quality"] is not None
    assert res["wav_quality"]["passed"] is True

    shell_script = captured_cmds[-1][-1]
    assert "openbox" in shell_script
    assert "pulseaudio --start --exit-idle-time=-1" in shell_script
    assert "module-null-sink sink_name=studio_out" in shell_script
    assert "seq 1 30" in shell_script
    assert "xtest_actions.sh" in shell_script


def test_assemble_real_daw_showcase_seals_orchestral_composition(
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
        run_jev_vision=False,
        live=False,
    )
    assert "orchestral_composition" in manifest
    assert manifest["orchestral_composition"]["ok"] is True
    assert manifest["orchestral_composition"]["passed"] is True

    verified = verify_real_daw_showcase_manifest(manifest["manifest_path"])
    assert verified["ok"] is True
