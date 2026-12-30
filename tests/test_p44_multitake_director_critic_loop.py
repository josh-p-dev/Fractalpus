"""Live behavioral tests for P44-3 (#5265) Visual & Auditory Multi-Take Director-Critic Loop."""

from __future__ import annotations

import math
import struct
import wave
from pathlib import Path

import pytest

from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0
from fractalpus.ghost_hands.multimodal_critic import (
    MODEL_SLUG_JEV_1_16_0 as CRITIC_MODEL_SLUG,
)
from fractalpus.ghost_hands.multimodal_critic import (
    DeltaCritique,
    DirectorTakeInput,
    MultiTakeDirectorCriticResult,
    evaluate_multimodal_av,
    run_multitake_director_critic_loop,
)
from fractalpus.multimodal_qa.modality_true_ux_judge import (
    MODEL_SLUG_JEV_1_16_0 as JUDGE_MODEL_SLUG,
)
from fractalpus.multimodal_qa.modality_true_ux_judge import (
    ExpectedVisualDelta,
    ModalityTrueUXJudge,
    encode_png_rgb,
)


def _make_solid_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    r, g, b = rgb
    raw = bytes([r, g, b]) * (width * height)
    return encode_png_rgb(width, height, raw)


def _make_gradient_png(width: int, height: int, shift: int = 0, coverage: float = 1.0) -> bytes:
    buf = bytearray(width * height * 3)
    active_w = max(1, int(width * coverage))
    for y in range(height):
        for x in range(width):
            idx = (y * width + x) * 3
            if x < active_w:
                buf[idx] = (x * 7 + y * 3 + shift) % 256
                buf[idx + 1] = (x * 5 + y * 11 + shift * 2) % 256
                buf[idx + 2] = (x * 13 + y * 2 + shift * 3) % 256
            else:
                buf[idx] = 20
                buf[idx + 1] = 20
                buf[idx + 2] = 20
    return encode_png_rgb(width, height, bytes(buf))


def _write_wav(
    path: Path,
    *,
    amplitude: float,
    duration_s: float = 0.2,
    sample_rate: int = 8000,
    freq_hz: float = 440.0,
) -> Path:
    nframes = int(sample_rate * duration_s)
    frames = bytearray()
    for i in range(nframes):
        sample = amplitude * math.sin(2.0 * math.pi * freq_hz * (i / float(sample_rate)))
        clamped = max(-1.0, min(1.0, sample))
        val = round(clamped * 32767.0)
        frames.extend(struct.pack("<h", val))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))
    return path


def test_model_slug_hygiene_shared_from_config_loader() -> None:
    assert CRITIC_MODEL_SLUG == MODEL_SLUG_JEV_1_16_0
    assert JUDGE_MODEL_SLUG == MODEL_SLUG_JEV_1_16_0
    assert isinstance(MODEL_SLUG_JEV_1_16_0, str)
    assert len(MODEL_SLUG_JEV_1_16_0) > 0


def test_multitake_visual_and_auditory_score_progression_and_delta_critique(tmp_path: Path) -> None:
    base_png = _make_solid_png(32, 32, (20, 20, 20))
    partial_png = _make_gradient_png(32, 32, shift=10, coverage=0.35)
    rich_png = _make_gradient_png(32, 32, shift=45, coverage=1.0)

    before_path = tmp_path / "before.png"
    after_t0 = tmp_path / "after_t0.png"
    after_t1 = tmp_path / "after_t1.png"
    after_t2 = tmp_path / "after_t2.png"
    before_path.write_bytes(base_png)
    after_t0.write_bytes(base_png)  # frozen take 0
    after_t1.write_bytes(partial_png)  # partial mutation take 1
    after_t2.write_bytes(rich_png)  # full rich mutation take 2

    silent_wav = _write_wav(tmp_path / "silent.wav", amplitude=0.0)
    clipped_wav = _write_wav(tmp_path / "clipped.wav", amplitude=1.0)
    clean_wav = _write_wav(tmp_path / "clean.wav", amplitude=0.4)

    # Also exercise evaluate_multimodal_av live entrypoint on the final artifacts.
    av_report = evaluate_multimodal_av(
        before_frame=before_path,
        after_frame=after_t2,
        audio_clip=clean_wav,
        require_visual_mutation=True,
        require_audio=True,
        output_path=tmp_path / "av_receipt.json",
    )
    assert av_report.verdict == "pass"
    assert av_report.visual_score > 0.8
    assert av_report.audio_score == 1.0

    judge = ModalityTrueUXJudge()
    expected = ExpectedVisualDelta(
        action_id="creative_render_av",
        modality="still",
        min_target_change_ratio=0.10,
        max_unrelated_drift_ratio=1.0,
    )
    takes = [
        DirectorTakeInput(
            take_index=0,
            domain="3d",
            before_frame=before_path,
            after_frame=after_t0,
            audio_clip=silent_wav,
        ),
        DirectorTakeInput(
            take_index=1,
            domain="3d",
            before_frame=before_path,
            after_frame=after_t1,
            audio_clip=clipped_wav,
        ),
        DirectorTakeInput(
            take_index=2,
            domain="3d",
            before_frame=before_path,
            after_frame=after_t2,
            audio_clip=clean_wav,
        ),
    ]

    result = judge.evaluate_multitake_loop(
        takes,
        expected=expected,
        target_quality=0.85,
        require_visual=True,
        require_audio=True,
    )
    assert isinstance(result, MultiTakeDirectorCriticResult)
    assert result.converged is True
    assert result.stop_reason == "target_quality_met"
    assert result.purity_ok is True
    assert result.take_count == 3
    assert result.model_slug == MODEL_SLUG_JEV_1_16_0
    assert len(result.receipt_sha256) == 64

    # Strict upward score progression across takes.
    s0, s1, s2 = result.score_progression
    assert s0 < s1 < s2
    assert result.takes[1].score_delta > 0.0
    assert result.takes[2].score_delta > 0.0

    # Actionable delta critiques emitted per take.
    c0: DeltaCritique = result.takes[0].delta_critique
    c1: DeltaCritique = result.takes[1].delta_critique
    c2: DeltaCritique = result.takes[2].delta_critique
    assert "increase_visual_contrast_or_mutation" in c0.directives
    assert "resolve_audio_silence" in c0.directives
    assert "reduce_audio_clipping" in c1.directives
    assert "converged" in c2.directives


@pytest.mark.parametrize(
    "domain",
    ["3d", "audio", "design", "ide", "browser_ui", "plots"],
)
def test_plateau_convergence_across_heterogeneous_domains(domain: str) -> None:
    before_png = _make_solid_png(24, 24, (15, 15, 15))
    # Moderate mutation that stays below target_quality=0.98 and repeats identically -> plateau.
    moderate_png = _make_gradient_png(24, 24, shift=12, coverage=0.30)

    takes = [
        DirectorTakeInput(
            take_index=i,
            domain=domain,
            before_png=before_png,
            after_png=moderate_png,
        )
        for i in range(6)
    ]

    result = run_multitake_director_critic_loop(
        takes,
        target_quality=0.98,
        min_improvement_delta=0.01,
        plateau_patience=2,
        require_visual=True,
        require_audio=False,
    )
    assert result.converged is True
    assert result.stop_reason == "score_plateau"
    assert result.purity_ok is True
    # Take 0 sets baseline; takes 1 & 2 have delta 0.0 -> stops at 3 takes without any hard cap.
    assert result.take_count == 3
    assert result.takes[0].domain == domain


def test_external_stop_signal_terminates_loop_cleanly() -> None:
    before_png = _make_solid_png(24, 24, (10, 10, 10))
    after_png = _make_gradient_png(24, 24, shift=5, coverage=0.25)
    calls = 0

    def _stop_after_two() -> bool:
        nonlocal calls
        calls += 1
        return calls >= 2

    takes = [
        DirectorTakeInput(take_index=i, domain="ide", before_png=before_png, after_png=after_png)
        for i in range(5)
    ]
    result = run_multitake_director_critic_loop(
        takes,
        target_quality=0.99,
        plateau_patience=10,
        stop_signal=_stop_after_two,
    )
    assert result.stop_reason == "external_stop_signal"
    assert result.take_count == 2
    assert result.purity_ok is True


@pytest.mark.parametrize(
    ("label", "payload", "window_meta", "expected_stop"),
    [
        (
            "blender_bg_bpy",
            {"cmd": "blender --background scene.blend --python render.py", "code": "import bpy"},
            None,
            "aborted_canon_law_1_violation",
        ),
        (
            "fluidsynth",
            {"cmd": "fluidsynth -ni font.sf2 song.mid -F out.wav"},
            None,
            "aborted_canon_law_1_violation",
        ),
        (
            "reaper_renderproject",
            {"cmd": "reaper -renderproject mix.rpp"},
            None,
            "aborted_canon_law_1_violation",
        ),
        (
            "cdp_runtime_evaluate",
            {"rpc": "Runtime.evaluate", "expr": "document.querySelector('button').click()"},
            None,
            "aborted_canon_law_1_violation",
        ),
        (
            "urllib_bypass",
            {"script": "import urllib.request; urllib.request.urlopen('https://example.com')"},
            None,
            "aborted_canon_law_1_violation",
        ),
        (
            "wm_settext",
            {"win32": "WM_SETTEXT"},
            None,
            "aborted_canon_law_1_violation",
        ),
        (
            "tkinter_standin",
            None,
            {"wm_class": "Tk"},
            "aborted_canon_law_1_violation",
        ),
        (
            "hollow_stub_payload",
            {"ok": True},
            None,
            "aborted_hollow_payload",
        ),
    ],
)
def test_canon_law_1_purity_and_anti_hollowing_fail_closed(
    label: str,
    payload: dict[str, object] | None,
    window_meta: dict[str, str] | None,
    expected_stop: str,
) -> None:
    before_png = _make_solid_png(16, 16, (0, 0, 0))
    after_png = _make_gradient_png(16, 16, shift=20, coverage=1.0)
    takes = [
        DirectorTakeInput(
            take_index=0,
            domain="3d",
            before_png=before_png,
            after_png=after_png,
            payload=payload,
            window_meta=window_meta,
        )
    ]
    result = run_multitake_director_critic_loop(takes)
    assert result.purity_ok is False, f"{label} should fail Canon Law 1 / anti-hollowing"
    assert result.converged is False
    assert result.stop_reason == expected_stop
    assert len(result.purity_violations) >= 1
    assert "abort_hollow_input" in result.final_directives
