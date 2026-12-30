"""Phase 33 Lane 4 (#5170) — Adversarial Anti-Hollowing Critic & Live Seam Tests.

Anti-cement pytest suite proving:
1. Fail-closed rejection (exit_code == 3) via both `multimodal_critic` and
   `purity_auditor` on Tkinter stand-ins, flat/blank PNGs, frozen PNGs,
   silent WAVs, clipped WAVs, and Canon Law 1 shortcut violations.
2. Cross-family model routing (hosted Jev Stage 1 + DeepSeek `:floor` Stage 2)
   with zero invented token or USD caps.
3. Live end-to-end runtime seam: `studio_hardware_workflow` -> `purity_auditor`
   -> `multimodal_critic` (both passing genuine hardware artifacts and
   fail-closed rejection on hollowed/Tkinter/silent artifacts).
"""

from __future__ import annotations

import json
import math
import struct
import wave
import zlib
from collections.abc import Callable, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    OPENROUTER_DEEPSEEK_V41_1214_MODEL,
)
from fractalpus.ghost_hands.input_purity_gate import INPUT_PURITY_EXIT_CODE
from fractalpus.ghost_hands.multimodal_critic import (
    build_s2_critic_request,
    compute_png_shannon_entropy,
    detect_tkinter_standin,
    run_adversarial_anti_hollowing_critic,
)
from fractalpus.ghost_hands.purity_auditor import (
    audit_capture_bundle,
    seal_receipt_chain,
)
from fractalpus.ghost_hands.studio_hardware_workflow import (
    StudioWorkflowStep,
    run_studio_hardware_workflow,
)

try:
    from scripts.config_loader import MODEL_SLUG_JEV_1_16_0
except ImportError:
    MODEL_SLUG_JEV_1_16_0 = HOSTED_JEV_MODEL_ID


# ---------------------------------------------------------------------------
# Pure-stdlib real PNG & WAV generators (strictly inside tmp_path)
# ---------------------------------------------------------------------------


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _encode_rgb_png(
    width: int,
    height: int,
    pixel_fn: Callable[[int, int], tuple[int, int, int]],
) -> bytes:
    """Encode a real 8-bit RGB PNG image using pure stdlib `zlib` + `struct`."""
    raw = bytearray()
    for y in range(height):
        raw.append(0)  # Filter type 0 (None)
        for x in range(width):
            r, g, b = pixel_fn(x, y)
            raw.extend((r & 0xFF, g & 0xFF, b & 0xFF))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def _make_textured_png_bytes(seed: int = 1, width: int = 32, height: int = 24) -> bytes:
    """Generate a high-entropy non-flat 8-bit RGB PNG."""
    return _encode_rgb_png(
        width,
        height,
        lambda x, y: (
            (x * 17 + y * 31 + seed * 53) % 256,
            (x * 29 + y * 13 + seed * 71) % 256,
            (x * 43 + y * 19 + seed * 97) % 256,
        ),
    )


def _make_solid_png_bytes(
    rgb: tuple[int, int, int] = (24, 24, 24),
    width: int = 32,
    height: int = 24,
) -> bytes:
    """Generate a completely flat solid-color 8-bit RGB PNG (0.0 bits entropy)."""
    return _encode_rgb_png(width, height, lambda _x, _y: rgb)


def _write_wav(
    path: Path,
    samples: Sequence[int],
    *,
    sample_rate: int = 16000,
) -> Path:
    """Write a real 16-bit signed PCM mono WAV file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return path


def _write_valid_tone_wav(path: Path, *, sample_rate: int = 16000, duration_s: float = 0.15) -> Path:
    n = int(sample_rate * duration_s)
    samples = [
        int(0.4 * 32767 * math.sin(2.0 * math.pi * 440.0 * i / sample_rate))
        for i in range(n)
    ]
    return _write_wav(path, samples, sample_rate=sample_rate)


def _write_silent_wav(path: Path, *, sample_rate: int = 16000, duration_s: float = 0.15) -> Path:
    n = int(sample_rate * duration_s)
    return _write_wav(path, [0] * n, sample_rate=sample_rate)


def _write_clipped_wav(path: Path, *, sample_rate: int = 16000, duration_s: float = 0.15) -> Path:
    n = int(sample_rate * duration_s)
    samples = [32767 if (i % 4) < 2 else -32767 for i in range(n)]
    return _write_wav(path, samples, sample_rate=sample_rate)


def _make_captures_dir(tmp_path: Path) -> Path:
    captures = tmp_path / ".ops" / "captures"
    captures.mkdir(parents=True, exist_ok=True)
    return captures


def _base_valid_entry(
    *,
    pre_name: str,
    post_name: str,
    audio_name: str | None = None,
    wm_class: str = "Blender.Blender",
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "step_id": "step_001",
        "app_id": "blender",
        "hardware_input_events": [
            {"action": "mouse_move", "backend": "win32_sendinput", "x": 100, "y": 100, "t_ms": 0},
            {"action": "mouse_move", "backend": "win32_sendinput", "x": 140, "y": 120, "t_ms": 16},
            {"action": "mouse_click", "backend": "win32_sendinput", "x": 180, "y": 140, "t_ms": 32},
        ],
        "cursor_trajectory": [
            {"x": 100, "y": 100, "t_ms": 0},
            {"x": 140, "y": 120, "t_ms": 16},
            {"x": 180, "y": 140, "t_ms": 32},
        ],
        "visual_delta": {
            "changed_pixels": 640,
            "total_pixels": 768,
            "changed_ratio": 0.8333,
        },
        "pre_capture_path": pre_name,
        "post_capture_path": post_name,
        "window_meta": {"wm_class": wm_class},
        "shortcut_bypass_detected": False,
    }
    if audio_name is not None:
        entry["audio_clip_path"] = audio_name
    if extra:
        entry.update(extra)
    return entry


def _write_sealed_bundle(captures_dir: Path, entries: list[dict[str, Any]]) -> Path:
    sealed = seal_receipt_chain(entries)
    bundle_path = captures_dir / "purity_bundle.json"
    bundle_path.write_text(json.dumps(sealed, indent=2), encoding="utf-8")
    return bundle_path


# ---------------------------------------------------------------------------
# 1. Fail-closed rejection (exit_code == 3)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("hollow_class", ["Tk", "Toplevel", "tkinter"])
def test_rejects_tkinter_standin_window_classes(tmp_path: Path, hollow_class: str) -> None:
    captures = _make_captures_dir(tmp_path)
    pre_path = captures / "pre.png"
    post_path = captures / "post.png"
    pre_path.write_bytes(_make_textured_png_bytes(seed=1))
    post_path.write_bytes(_make_textured_png_bytes(seed=2))

    detected, reason = detect_tkinter_standin({"window_class": hollow_class})
    assert detected is True
    assert reason is not None

    verdict = run_adversarial_anti_hollowing_critic(
        before_frame=pre_path,
        after_frame=post_path,
        window_meta={"wm_class": hollow_class},
        enforce_privacy_rail=False,
    )
    assert verdict.ok is False
    assert verdict.tkinter_standin_detected is True
    assert "TKINTER_STANDIN_DETECTED" in verdict.defects

    bundle = _write_sealed_bundle(
        captures,
        [_base_valid_entry(pre_name="pre.png", post_name="post.png", wm_class=hollow_class)],
    )
    report = audit_capture_bundle(bundle)
    assert report.ok is False
    assert report.exit_code == INPUT_PURITY_EXIT_CODE == 3
    assert any("TKINTER_STANDIN_DETECTED" in v for v in report.violations)


def test_rejects_flat_color_blank_after_frame(tmp_path: Path) -> None:
    captures = _make_captures_dir(tmp_path)
    pre_path = captures / "pre.png"
    post_path = captures / "post_flat.png"
    pre_path.write_bytes(_make_textured_png_bytes(seed=1))
    post_path.write_bytes(_make_solid_png_bytes((40, 40, 40)))

    entropy = compute_png_shannon_entropy(post_path, enforce_privacy_rail=False)
    assert entropy == 0.0

    verdict = run_adversarial_anti_hollowing_critic(
        before_frame=pre_path,
        after_frame=post_path,
        window_meta={"wm_class": "Blender.Blender"},
        enforce_privacy_rail=False,
    )
    assert verdict.ok is False
    assert "FLAT_COLOR_FRAME" in verdict.defects
    assert "LOW_ENTROPY_RENDER" in verdict.defects

    bundle = _write_sealed_bundle(
        captures,
        [_base_valid_entry(pre_name="pre.png", post_name="post_flat.png")],
    )
    report = audit_capture_bundle(bundle)
    assert report.ok is False
    assert report.exit_code == INPUT_PURITY_EXIT_CODE == 3
    assert any(
        ("FLAT_COLOR_FRAME" in v or "LOW_ENTROPY_RENDER" in v)
        for v in report.violations
    )


def test_rejects_frozen_identical_before_after_frames(tmp_path: Path) -> None:
    captures = _make_captures_dir(tmp_path)
    same_png = _make_textured_png_bytes(seed=7)
    pre_path = captures / "pre_frozen.png"
    post_path = captures / "post_frozen.png"
    pre_path.write_bytes(same_png)
    post_path.write_bytes(same_png)

    verdict = run_adversarial_anti_hollowing_critic(
        before_frame=pre_path,
        after_frame=post_path,
        window_meta={"wm_class": "Blender.Blender"},
        enforce_privacy_rail=False,
    )
    assert verdict.ok is False
    assert "FROZEN_VISUAL_FRAME" in verdict.defects

    bundle = _write_sealed_bundle(
        captures,
        [_base_valid_entry(pre_name="pre_frozen.png", post_name="post_frozen.png")],
    )
    report = audit_capture_bundle(bundle)
    assert report.ok is False
    assert report.exit_code == INPUT_PURITY_EXIT_CODE == 3
    assert any("FROZEN_VISUAL_FRAME" in v for v in report.violations)


def test_rejects_silent_wav_audio_clip(tmp_path: Path) -> None:
    captures = _make_captures_dir(tmp_path)
    pre_path = captures / "pre.png"
    post_path = captures / "post.png"
    pre_path.write_bytes(_make_textured_png_bytes(seed=1))
    post_path.write_bytes(_make_textured_png_bytes(seed=2))
    silent_wav = _write_silent_wav(captures / "silent.wav")

    verdict = run_adversarial_anti_hollowing_critic(
        before_frame=pre_path,
        after_frame=post_path,
        audio_clip=silent_wav,
        window_meta={"wm_class": "REAPER.REAPER"},
        enforce_privacy_rail=False,
    )
    assert verdict.ok is False
    assert "SILENT_AUDIO_CLIP" in verdict.defects

    bundle = _write_sealed_bundle(
        captures,
        [
            _base_valid_entry(
                pre_name="pre.png",
                post_name="post.png",
                audio_name="silent.wav",
                wm_class="REAPER.REAPER",
            )
        ],
    )
    report = audit_capture_bundle(bundle)
    assert report.ok is False
    assert report.exit_code == INPUT_PURITY_EXIT_CODE == 3
    assert any("SILENT_AUDIO_CLIP" in v for v in report.violations)


def test_rejects_clipped_wav_audio_clip(tmp_path: Path) -> None:
    captures = _make_captures_dir(tmp_path)
    pre_path = captures / "pre.png"
    post_path = captures / "post.png"
    pre_path.write_bytes(_make_textured_png_bytes(seed=1))
    post_path.write_bytes(_make_textured_png_bytes(seed=2))
    clipped_wav = _write_clipped_wav(captures / "clipped.wav")

    verdict = run_adversarial_anti_hollowing_critic(
        before_frame=pre_path,
        after_frame=post_path,
        audio_clip=clipped_wav,
        window_meta={"wm_class": "REAPER.REAPER"},
        reject_clipping=True,
        enforce_privacy_rail=False,
    )
    assert verdict.ok is False
    assert "CLIPPED_AUDIO_CLIP" in verdict.defects

    bundle = _write_sealed_bundle(
        captures,
        [
            _base_valid_entry(
                pre_name="pre.png",
                post_name="post.png",
                audio_name="clipped.wav",
                wm_class="REAPER.REAPER",
            )
        ],
    )
    report = audit_capture_bundle(bundle)
    assert report.ok is False
    assert report.exit_code == INPUT_PURITY_EXIT_CODE == 3
    assert any("CLIPPED_AUDIO_CLIP" in v for v in report.violations)


@pytest.mark.parametrize(
    "banned_shortcut",
    [
        "blender --background --python render_scene.py",
        "WM_SETTEXT",
        "cdp_evaluate",
    ],
)
def test_rejects_canon_law_1_shortcut_violations(
    tmp_path: Path,
    banned_shortcut: str,
) -> None:
    captures = _make_captures_dir(tmp_path)
    pre_path = captures / "pre.png"
    post_path = captures / "post.png"
    pre_path.write_bytes(_make_textured_png_bytes(seed=1))
    post_path.write_bytes(_make_textured_png_bytes(seed=2))

    verdict = run_adversarial_anti_hollowing_critic(
        before_frame=pre_path,
        after_frame=post_path,
        window_meta={"wm_class": "Blender.Blender"},
        payload={"command": banned_shortcut},
        enforce_privacy_rail=False,
    )
    assert verdict.ok is False
    assert verdict.shortcut_bypass_detected is True

    bundle = _write_sealed_bundle(
        captures,
        [
            _base_valid_entry(
                pre_name="pre.png",
                post_name="post.png",
                extra={"command": banned_shortcut},
            )
        ],
    )
    report = audit_capture_bundle(bundle)
    assert report.ok is False
    assert report.shortcut_bypass_detected is True
    assert report.exit_code == INPUT_PURITY_EXIT_CODE == 3


# ---------------------------------------------------------------------------
# 2. Cross-family model routing & zero invented caps
# ---------------------------------------------------------------------------


def test_cross_family_model_routing_and_zero_invented_caps(tmp_path: Path) -> None:
    captures = _make_captures_dir(tmp_path)
    pre_path = captures / "pre.png"
    post_path = captures / "post.png"
    pre_path.write_bytes(_make_textured_png_bytes(seed=11))
    post_path.write_bytes(_make_textured_png_bytes(seed=22))
    tone_wav = _write_valid_tone_wav(captures / "tone.wav")

    verdict = run_adversarial_anti_hollowing_critic(
        before_frame=pre_path,
        after_frame=post_path,
        audio_clip=tone_wav,
        window_meta={"wm_class": "Blender.Blender"},
        enforce_privacy_rail=False,
    )
    assert verdict.ok is True

    stage1 = verdict.stage1_jev
    assert stage1["model"] == MODEL_SLUG_JEV_1_16_0
    assert stage1["hosted"] is True
    assert stage1["local_execution"] is False
    assert stage1["zero_cost_claim"] is False

    stage2 = verdict.stage2_s2
    assert stage2["model"].startswith(OPENROUTER_DEEPSEEK_V41_1214_MODEL)
    assert stage2["model"].endswith(":floor")

    s2_request = build_s2_critic_request(
        "Verify genuine hardware-driven visual/audio output",
        before_frame=pre_path,
        after_frame=post_path,
        audio_clip=tone_wav,
        frame_diff=verdict.frame_diff,
        audio_forensics=verdict.audio_forensics,
    )
    assert s2_request["model"].startswith(OPENROUTER_DEEPSEEK_V41_1214_MODEL)
    assert s2_request["model"].endswith(":floor")
    assert "max_tokens" not in s2_request
    assert "max_completion_tokens" not in s2_request
    for key in s2_request:
        lowered = key.lower()
        assert "usd" not in lowered
        assert "cap" not in lowered


# ---------------------------------------------------------------------------
# 3. Live end-to-end seam: studio_hardware_workflow -> purity_auditor -> critic
# ---------------------------------------------------------------------------


def _synthetic_binary_detector(apps: Sequence[str]) -> dict[str, Any]:
    return {
        app_id: SimpleNamespace(
            app_id=app_id,
            installed=True,
            binary_path=f"/opt/studio/{app_id}",
            executable_path=f"/opt/studio/{app_id}",
        )
        for app_id in apps
    }


def test_studio_workflow_end_to_end_passes_with_genuine_artifacts(tmp_path: Path) -> None:
    captures = _make_captures_dir(tmp_path)
    valid_wav = _write_valid_tone_wav(captures / "studio_tone.wav")
    step_counter = {"n": 0}

    def _step_executor(step: StudioWorkflowStep, _info: Any) -> dict[str, Any]:
        step_counter["n"] += 1
        n = step_counter["n"]
        return {
            "before_png": _make_textured_png_bytes(seed=n * 10 + 1),
            "after_png": _make_textured_png_bytes(seed=n * 10 + 2),
            "audio_clip_path": str(valid_wav),
            "wm_class": "Blender.Blender",
            "live_verified": True,
        }

    result = run_studio_hardware_workflow(
        apps=("chrome", "blender"),
        plane="desktop2_windows",
        isolated=True,
        repo_root=tmp_path,
        binary_detector=_synthetic_binary_detector,
        step_executor=_step_executor,
    )

    assert result["ok"] is True
    assert result["purity_audit"] is not None
    assert result["purity_audit"]["ok"] is True
    assert result["purity_audit"]["exit_code"] == 0
    assert len(result["purity_audit"]["multimodal_critic_verdicts"]) >= 1


@pytest.mark.parametrize("failure_mode", ["tkinter", "silent_wav"])
def test_studio_workflow_end_to_end_fails_closed_on_hollow_artifacts(
    tmp_path: Path,
    failure_mode: str,
) -> None:
    captures = _make_captures_dir(tmp_path)
    silent_wav = _write_silent_wav(captures / "studio_silent.wav")
    valid_wav = _write_valid_tone_wav(captures / "studio_valid.wav")
    step_counter = {"n": 0}

    def _step_executor(step: StudioWorkflowStep, _info: Any) -> dict[str, Any]:
        step_counter["n"] += 1
        n = step_counter["n"]
        return {
            "before_png": _make_textured_png_bytes(seed=n * 10 + 1),
            "after_png": _make_textured_png_bytes(seed=n * 10 + 2),
            "audio_clip_path": str(silent_wav if failure_mode == "silent_wav" else valid_wav),
            "wm_class": "Tk" if failure_mode == "tkinter" else "Blender.Blender",
            "live_verified": True,
        }

    result = run_studio_hardware_workflow(
        apps=("chrome", "blender"),
        plane="desktop2_windows",
        isolated=True,
        repo_root=tmp_path,
        binary_detector=_synthetic_binary_detector,
        step_executor=_step_executor,
    )

    assert result["ok"] is False
    assert result["purity_audit"] is not None
    assert result["purity_audit"]["ok"] is False
    assert result["purity_audit"]["exit_code"] == INPUT_PURITY_EXIT_CODE == 3
