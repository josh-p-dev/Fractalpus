"""Phase 56-1 (#5377) behavioral tests: LMMS Setup dismissal & strict WAV honesty."""

from __future__ import annotations

import math
import re
import struct
import types
import wave
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands.daw_orchestral_mixer import verify_orchestral_mix_wav
from fractalpus.ghost_hands.real_daw_orchestral_composer import (
    OrchestralNoteEvent,
    OrchestralScoreSpec,
    OrchestralTrackSpec,
    build_lmms_config_xml,
    build_original_orchestral_score,
    render_lmms_mmp_xml,
)
from fractalpus.ghost_hands.real_daw_showcase_driver import (
    AUDIO_QUALITY_GATE_EXIT_CODE,
    run_real_daw_docker_seat,
    validate_real_daw_command,
)
from fractalpus.ghost_hands.studio_pipeline import (
    StudioPipeline,
    create_orchestral_studio_pipeline,
    run_stage_6_audio_render_and_verify,
)


def _write_silent_wav(
    path: Path,
    *,
    duration_s: float = 2.0,
    sample_rate: int = 44100,
    channels: int = 2,
) -> Path:
    """Write a real 16-bit PCM silent WAV file (rms == 0.0)."""
    n_frames = int(duration_s * sample_rate)
    silence_frame = struct.pack("<" + "h" * channels, *([0] * channels))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(silence_frame * n_frames)
    return path


def _write_rich_orchestral_wav(
    path: Path,
    *,
    duration_s: float = 2.0,
    sample_rate: int = 44100,
    channels: int = 2,
) -> Path:
    """Write a real multi-band stereo WAV with dynamic amplitude envelope."""
    n_frames = int(duration_s * sample_rate)
    buf = bytearray()
    for i in range(n_frames):
        t = i / sample_rate
        # Smooth crescendo/decrescendo envelope to guarantee > 3 dB dynamic range
        env = 0.08 + 0.55 * (0.5 * (1.0 - math.cos(2.0 * math.pi * t / duration_s)))
        # Multi-band orchestral spectrum: bass (90 Hz), mid (440/880 Hz), treble (3200/5400 Hz)
        sample = env * (
            0.35 * math.sin(2.0 * math.pi * 90.0 * t)
            + 0.30 * math.sin(2.0 * math.pi * 440.0 * t)
            + 0.20 * math.sin(2.0 * math.pi * 880.0 * t)
            + 0.25 * math.sin(2.0 * math.pi * 3200.0 * t)
            + 0.15 * math.sin(2.0 * math.pi * 5400.0 * t)
        )
        pcm = max(-32767, min(32767, int(sample * 32767)))
        if channels == 2:
            buf.extend(struct.pack("<hh", pcm, pcm))
        else:
            buf.extend(struct.pack("<h", pcm))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(buf))
    return path


def _make_fake_docker_runner(
    out_dir: Path,
    wav_writer: Any,
    captured_cmds: list[list[str]],
) -> Any:
    """Return a fake subprocess runner simulating Docker inspect + LMMS run."""

    def _runner(cmd: list[str], **_kwargs: Any) -> types.SimpleNamespace:
        captured_cmds.append(list(cmd))
        if len(cmd) >= 3 and cmd[1] == "image" and cmd[2] == "inspect":
            return types.SimpleNamespace(returncode=0, stdout="[{}]", stderr="")
        if len(cmd) >= 2 and cmd[1] == "run":
            wav_writer(out_dir / "lmms_orchestral_live.wav")
            return types.SimpleNamespace(
                returncode=0,
                stdout='WM_CLASS(STRING) = "lmms", "LMMS"\n',
                stderr="",
            )
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    return _runner


def test_silent_wav_strictly_fails_verify_orchestral_mix_wav(tmp_path: Path) -> None:
    silent_wav = _write_silent_wav(tmp_path / "silent.wav")

    result = verify_orchestral_mix_wav(silent_wav)

    assert result["passed"] is False
    assert result["ok"] is False
    assert result["rms"] == 0.0
    assert result["failures"]
    assert any("silence" in msg.lower() for msg in result["failures"])


def test_silent_wav_strictly_fails_run_real_daw_docker_seat(tmp_path: Path) -> None:
    out_dir = tmp_path / ".ops" / "captures" / "p56_silent"
    captured: list[list[str]] = []
    runner = _make_fake_docker_runner(out_dir, _write_silent_wav, captured)

    driver_result = run_real_daw_docker_seat(
        out_dir,
        daw="lmms",
        duration_s=2.0,
        display=99,
        live=True,
        repo_root=tmp_path,
        runner=runner,
    )

    assert driver_result["passed"] is False
    assert driver_result["ok"] is False
    assert driver_result["exit_code"] != 0
    assert driver_result["exit_code"] == AUDIO_QUALITY_GATE_EXIT_CODE
    assert driver_result["verification_level"] == "failed"
    failure_reason = str(driver_result.get("failure_reason", "")).lower()
    assert "silent" in failure_reason or "silence" in failure_reason or "flat" in failure_reason


def test_silent_wav_strictly_fails_stage_6_and_studio_pipeline(tmp_path: Path) -> None:
    silent_wav = _write_silent_wav(tmp_path / "silent_stage6.wav")

    # 1. Direct run_stage_6_audio_render_and_verify with orchestral pipeline must fail closed
    orchestral_pipe = create_orchestral_studio_pipeline(repo_root=tmp_path)
    with pytest.raises(RuntimeError) as exc_info:
        run_stage_6_audio_render_and_verify(
            context={"wav_path": str(silent_wav)},
            pipeline=orchestral_pipe,
        )
    assert "silence" in str(exc_info.value).lower()

    # 2. Full StudioPipeline.run() with silent WAV must record an error receipt and fail closed
    pipe = StudioPipeline(repo_root=tmp_path)
    receipts, _ctx = pipe.run(initial_context={"wav_path": str(silent_wav)})
    stage_6_receipts = [r for r in receipts if r.stage_id == "stage_6_audio_render_and_verify"]
    assert stage_6_receipts
    stage_6 = stage_6_receipts[0]
    assert stage_6.status == "error"
    assert stage_6.errors
    assert any("silence" in err.lower() for err in stage_6.errors)


def test_rich_orchestral_wav_passes_verify_orchestral_mix_wav(tmp_path: Path) -> None:
    rich_wav = _write_rich_orchestral_wav(tmp_path / "rich_orchestral.wav")

    result = verify_orchestral_mix_wav(rich_wav)

    assert result["passed"] is True
    assert result["ok"] is True
    assert result["rms"] > 0.01
    assert result["active_bands"] >= 3
    assert result["dynamic_range_db"] >= 3.0
    assert result["failures"] == []


def test_rich_orchestral_wav_passes_run_real_daw_docker_seat(tmp_path: Path) -> None:
    out_dir = tmp_path / ".ops" / "captures" / "p56_rich"
    captured: list[list[str]] = []
    runner = _make_fake_docker_runner(out_dir, _write_rich_orchestral_wav, captured)

    driver_result = run_real_daw_docker_seat(
        out_dir,
        daw="lmms",
        duration_s=2.0,
        display=99,
        live=True,
        repo_root=tmp_path,
        runner=runner,
    )

    assert driver_result["passed"] is True
    assert driver_result["ok"] is True
    assert driver_result["exit_code"] == 0
    assert driver_result["verification_level"] == "live_verified"


def test_rich_orchestral_wav_passes_stage_6_orchestral_studio_pipeline(tmp_path: Path) -> None:
    rich_wav = _write_rich_orchestral_wav(tmp_path / "rich_stage6.wav")
    pipe = create_orchestral_studio_pipeline(repo_root=tmp_path)

    receipt = run_stage_6_audio_render_and_verify(
        context={"wav_path": str(rich_wav)},
        pipeline=pipe,
    )

    assert receipt.status == "ok"
    wav_check = receipt.outputs.get("wav_verification")
    assert isinstance(wav_check, dict)
    assert wav_check["passed"] is True
    assert wav_check["rms"] > 0.01
    assert wav_check["active_bands"] >= 3
    assert wav_check["dynamic_range_db"] >= 3.0


def test_docker_seat_pulse_sink_setup_dismissal_and_canon_law_1(tmp_path: Path) -> None:
    out_dir = tmp_path / ".ops" / "captures" / "p56_inspect"
    captured: list[list[str]] = []
    runner = _make_fake_docker_runner(out_dir, _write_rich_orchestral_wav, captured)

    run_real_daw_docker_seat(
        out_dir,
        daw="lmms",
        duration_s=2.0,
        display=99,
        live=True,
        repo_root=tmp_path,
        runner=runner,
    )

    run_cmds = [cmd for cmd in captured if len(cmd) >= 2 and cmd[1] == "run"]
    assert len(run_cmds) == 1
    probe_cmd = run_cmds[0]
    container_script = probe_cmd[-1]

    # -e PULSE_SINK=studio_out must be passed to docker run
    env_pairs = [
        (probe_cmd[i], probe_cmd[i + 1])
        for i in range(len(probe_cmd) - 1)
        if probe_cmd[i] == "-e"
    ]
    assert ("-e", "PULSE_SINK=studio_out") in env_pairs
    assert "export PULSE_SINK=studio_out" in container_script

    # Setup LMMS dismissal must use XTest window search, geometry, mousemove+click, and loop
    assert 'xdotool search --onlyvisible --name "Setup LMMS"' in container_script
    assert "xdotool getwindowgeometry --shell" in container_script
    assert re.search(r"xdotool\s+mousemove\s+--sync\b.*\bclick\s+1\b", container_script)
    assert container_script.count('xdotool search --onlyvisible --name "Setup LMMS"') >= 2

    # Canon Law 1: zero fluidsynth CLI bypass, zero lmms -r headless render
    validate_real_daw_command(container_script)
    assert "fluidsynth" not in container_script.lower()
    assert not re.search(r"\blmms\s+(?:-r|--render|render)\b", container_script, re.IGNORECASE)


def test_lmms_config_and_mmp_xml_configure_pulseaudio_and_fluidr3_sf2() -> None:
    cfg_xml = build_lmms_config_xml()
    cfg_root = ET.fromstring(cfg_xml)

    app_el = cfg_root.find("app")
    assert app_el is not None
    assert app_el.attrib.get("showsplash") == "0"

    mixer_el = cfg_root.find("mixer")
    assert mixer_el is not None
    assert "pulseaudio" in mixer_el.attrib.get("audioiface", "").lower()

    pulse_el = cfg_root.find("audiopulseaudio")
    assert pulse_el is not None
    assert pulse_el.attrib.get("device") == "studio_out"

    paths_el = cfg_root.find("paths")
    assert paths_el is not None
    assert paths_el.attrib.get("workingdir")
    assert paths_el.attrib.get("sf2dir")
    assert "FluidR3_GM.sf2" in paths_el.attrib.get("defaultsf2", "")

    # Default orchestral score MMP XML must wire every sf2player to FluidR3_GM.sf2
    score = build_original_orchestral_score()
    mmp_xml = render_lmms_mmp_xml(score)
    mmp_root = ET.fromstring(mmp_xml.replace("<!DOCTYPE lmms-project>", ""))
    sf2_nodes = mmp_root.findall(".//sf2player")
    assert len(sf2_nodes) == len(score.tracks)
    for node in sf2_nodes:
        assert "FluidR3_GM.sf2" in node.attrib.get("src", "")

    # Empty sf2_path on a track must still fall back to FluidR3_GM.sf2
    fallback_score = OrchestralScoreSpec(
        title="Fallback Test",
        tracks=(
            OrchestralTrackSpec(
                name="Strings",
                voice_role="strings",
                gm_program=48,
                sf2_path="",
                notes=(OrchestralNoteEvent(62, 0.0, 2.0),),
            ),
        ),
    )
    fallback_mmp = render_lmms_mmp_xml(fallback_score)
    fallback_root = ET.fromstring(fallback_mmp.replace("<!DOCTYPE lmms-project>", ""))
    fallback_sf2 = fallback_root.find(".//sf2player")
    assert fallback_sf2 is not None
    assert "FluidR3_GM.sf2" in fallback_sf2.attrib.get("src", "")
