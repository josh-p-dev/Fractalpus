"""Behavioral tests for the 4-section orchestral DAW mixer and StudioPipeline wiring."""

from __future__ import annotations

import math
import struct
import wave
import zlib
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands.crucibles.hardware_heavy_app_crucible import (
    InputPurityViolationError,
)
from fractalpus.ghost_hands.daw_orchestral_mixer import (
    FX_MIXER_STRIP_EFFECTS,
    ORCHESTRAL_SECTIONS,
    DawOrchestralMixerAdapter,
    build_default_orchestral_mixer_spec,
    build_orchestral_mixer_action_plan,
    validate_mixer_actions,
    validate_mixer_command,
    verify_distinct_before_after_captures,
    verify_orchestral_mix_wav,
)
from fractalpus.ghost_hands.real_daw_showcase_driver import (
    build_real_daw_action_plan,
    run_real_daw_docker_seat,
)
from fractalpus.ghost_hands.studio_pipeline import (
    AssetStagingReceipt,
    FrameSyncSpec,
    StudioStage,
    create_orchestral_studio_pipeline,
    run_stage_6_audio_render_and_verify,
    run_studio_pipeline,
)


def _write_wav(path: Path, samples: list[float], sample_rate: int = 44100) -> Path:
    pcm = bytearray()
    for val in samples:
        clamped = max(-1.0, min(1.0, val))
        pcm.extend(struct.pack("<h", int(clamped * 32767)))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(pcm))
    return path


def _make_png(path: Path, width: int, height: int, rgb: tuple[int, int, int]) -> Path:
    """Write a minimal valid RGB PNG file using stdlib zlib."""

    def _chunk(chunk_type: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)

    raw_rows = bytearray()
    row = bytes([0]) + bytes(rgb) * width
    for _ in range(height):
        raw_rows.extend(row)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    png_bytes = (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(bytes(raw_rows)))
        + _chunk(b"IEND", b"")
    )
    path.write_bytes(png_bytes)
    return path


class _StubStageAdapter:
    def __init__(self, adapter_id: str, role: str, payload: dict[str, Any]) -> None:
        self.adapter_id = adapter_id
        self.role = role
        self._payload = payload

    def execute(self, stage: StudioStage, context: dict[str, Any]) -> dict[str, Any]:
        return dict(self._payload)


def test_orchestral_mixer_spec_and_action_plan_cover_all_sections_and_fx() -> None:
    spec = build_default_orchestral_mixer_spec(daw="lmms", duration_s=8.0, display=99)
    assert tuple(s.section for s in spec.sections) == ORCHESTRAL_SECTIONS
    assert ORCHESTRAL_SECTIONS == ("strings", "brass", "choir", "timpani")
    assert FX_MIXER_STRIP_EFFECTS == ("eq", "reverb", "dynamics")

    plan = build_orchestral_mixer_action_plan(spec, backend="x11_xtest")
    assert plan["validation"]["ok"] is True
    assert plan["sections"] == list(ORCHESTRAL_SECTIONS)
    assert plan["fx_strip_effects"] == list(FX_MIXER_STRIP_EFFECTS)

    actions = plan["actions"]
    assert len(actions) > 20
    configured_pairs = {
        (a.get("section"), a.get("effect"))
        for a in actions
        if a.get("section") and a.get("effect")
    }
    for section in ORCHESTRAL_SECTIONS:
        for effect in FX_MIXER_STRIP_EFFECTS:
            assert (section, effect) in configured_pairs


@pytest.mark.parametrize(
    "banned_cmd",
    [
        "fluidsynth -F out.wav soundfont.sf2 score.mid",
        "reaper -renderproject orchestral.rpp",
        "lmms render score.mmp -o out.wav",
        "lmms -r score.mmp",
        "python -m pythonosc.udp_client osc://127.0.0.1:9000",
        "xmlrpc.client.ServerProxy('http://127.0.0.1:8000')",
        "python -c 'import tkinter; tkinter.Tk()'",
    ],
)
def test_canon_law_1_hard_bans_reject_shortcuts_and_standins(banned_cmd: str) -> None:
    with pytest.raises(InputPurityViolationError):
        validate_mixer_command(banned_cmd)


def test_validate_mixer_actions_rejects_teleport_and_non_hardware_backend() -> None:
    with pytest.raises(InputPurityViolationError):
        validate_mixer_actions(
            [
                {"backend": "x11_xtest", "kind": "mouse_move", "x": 10, "y": 10},
                {"backend": "x11_xtest", "kind": "mouse_move", "x": 900, "y": 700},
            ]
        )

    with pytest.raises(InputPurityViolationError):
        validate_mixer_actions(
            [{"backend": "osc_rpc", "kind": "mouse_click", "x": 50, "y": 50}]
        )


def test_verify_orchestral_mix_wav_passes_multiband_and_rejects_silence_and_sine(
    tmp_path: Path,
) -> None:
    sr = 44100
    duration_s = 1.5
    n = int(sr * duration_s)

    # 1. Multi-band orchestral-like WAV (bass 110Hz + mid 660Hz + treble 3200Hz + amplitude envelope)
    orchestral_samples = []
    for i in range(n):
        t = i / sr
        env = 0.15 + 0.85 * (0.5 - 0.5 * math.cos(2.0 * math.pi * 1.0 * t))
        sig = (
            0.35 * math.sin(2.0 * math.pi * 110.0 * t)
            + 0.35 * math.sin(2.0 * math.pi * 660.0 * t)
            + 0.25 * math.sin(2.0 * math.pi * 3200.0 * t)
        )
        orchestral_samples.append(env * sig * 0.6)
    orch_wav = _write_wav(tmp_path / "orchestral_mix.wav", orchestral_samples, sample_rate=sr)
    orch_result = verify_orchestral_mix_wav(orch_wav)
    assert orch_result["passed"] is True
    assert orch_result["active_bands"] >= 2
    assert orch_result["dynamic_range_db"] >= 3.0

    # 2. Silence WAV fails closed
    silence_wav = _write_wav(tmp_path / "silence.wav", [0.0] * n, sample_rate=sr)
    silence_result = verify_orchestral_mix_wav(silence_wav)
    assert silence_result["passed"] is False
    assert silence_result["failures"]

    # 3. Single-sine-wave WAV fails closed
    sine_samples = [0.5 * math.sin(2.0 * math.pi * 440.0 * (i / sr)) for i in range(n)]
    sine_wav = _write_wav(tmp_path / "single_sine.wav", sine_samples, sample_rate=sr)
    sine_result = verify_orchestral_mix_wav(sine_wav)
    assert sine_result["passed"] is False
    assert sine_result["failures"]


def test_verify_distinct_before_after_captures_passes_distinct_and_fails_identical(
    tmp_path: Path,
) -> None:
    before_png = _make_png(tmp_path / "before.png", 16, 16, (20, 30, 40))
    after_png = _make_png(tmp_path / "after.png", 16, 16, (180, 90, 45))
    identical_png = _make_png(tmp_path / "identical.png", 16, 16, (20, 30, 40))

    distinct_res = verify_distinct_before_after_captures(before_png, after_png)
    assert distinct_res["passed"] is True
    assert distinct_res["before_sha256"] != distinct_res["after_sha256"]
    assert distinct_res["pixel_delta"] > 0

    identical_res = verify_distinct_before_after_captures(before_png, identical_png)
    assert identical_res["passed"] is False
    assert identical_res["before_sha256"] == identical_res["after_sha256"]
    assert identical_res["pixel_delta"] == 0


def test_studio_pipeline_and_real_daw_driver_live_entrypoint_dispatch(tmp_path: Path) -> None:
    pipeline = create_orchestral_studio_pipeline()
    assert isinstance(pipeline.resolve_adapter("audio_render"), DawOrchestralMixerAdapter)

    # Single-stage execution of stage_6_audio_render_and_verify
    stage6_receipt = run_stage_6_audio_render_and_verify(
        context={"observed_onsets_ms": {"cue_1": 1000.0}},
        pipeline=pipeline,
    )
    assert stage6_receipt.status == "ok"
    assert stage6_receipt.adapter_id == "daw_orchestral_mixer"
    assert stage6_receipt.outputs["orchestral_mixer_plan"]["sections"] == list(ORCHESTRAL_SECTIONS)

    # Full 7-stage run_studio_pipeline dispatch
    pipeline.register_adapter(
        _StubStageAdapter(
            "asset-stub",
            "asset_staging",
            {
                "assets": [
                    AssetStagingReceipt(
                        asset_id="sf2_cc0",
                        source_url="https://example.org/orchestra.sf2",
                        local_path="assets/orchestra.sf2",
                        sha256="d" * 64,
                    )
                ]
            },
        )
    )
    pipeline.register_adapter(
        _StubStageAdapter("critique-stub", "visual_critique", {"passed": True, "score": 0.94})
    )
    pipeline.register_adapter(
        _StubStageAdapter(
            "mux-stub",
            "mux_and_qa",
            {"output_path": "out/orchestral_showcase.mp4", "output_sha256": "e" * 64},
        )
    )

    qa_receipt = run_studio_pipeline(
        initial_context={
            "sync_specs": [FrameSyncSpec(event_id="cue_1", frame=24, fps=24.0)],
            "observed_onsets_ms": {"cue_1": 1002.0},
        },
        pipeline=pipeline,
    )
    assert qa_receipt.passed is True
    assert qa_receipt.lufs_ok is True
    assert qa_receipt.sync_ok is True

    # Real DAW showcase driver action plan & plan-only docker seat
    daw_plan = build_real_daw_action_plan(daw="lmms", duration_s=8.0, display=99)
    assert daw_plan["orchestral_mixer_plan"]["sections"] == list(ORCHESTRAL_SECTIONS)
    assert daw_plan["orchestral_mixer_plan"]["fx_strip_effects"] == list(FX_MIXER_STRIP_EFFECTS)

    seat_res = run_real_daw_docker_seat(
        output_dir=tmp_path / "real_daw_out",
        daw="lmms",
        duration_s=8.0,
        display=99,
        live=False,
    )
    assert seat_res["ok"] is True
    assert seat_res["hardware_input_telemetry"]["orchestral_sections"] == list(ORCHESTRAL_SECTIONS)
    assert seat_res["hardware_input_telemetry"]["mixer_action_count"] > 0
