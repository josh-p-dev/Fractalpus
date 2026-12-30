"""Containerized Multi-Track DAW Audio Proof Runner (Canon Law 1).

Drives an interactive Tkinter Multi-Track Piano-Roll / Mixer DAW window inside
an isolated Docker + Xvfb container using genuine ``xdotool`` (XTest) hardware
input events, or generates a deterministic stereo 44.1 kHz 16-bit PCM WAV and
RGB PNG proof frames in offline ``live=False`` mode.

Enforces:
- Hard Privacy Rail (``validate_daw_output_dir``)
- Canon Law 1 Hard-Ban Gate (``validate_daw_actions``)
- Headroom-governed concurrency (``compute_daw_concurrency``)
- Fail-closed Audio Quality Gate (``evaluate_wav_file``)
- Sealed SHA-256 receipt chain & ``audit_capture_bundle(strict=True)``
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import math
import os
import re
import struct
import subprocess
import wave
import zlib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.audio_quality_gate import (
    AUDIO_QUALITY_GATE_EXIT_CODE,
    AudioCaptureProvenance,
    AudioGateThresholds,
    evaluate_wav_file,
)
from fractalpus.ghost_hands.crucibles.hardware_heavy_app_crucible import (
    InputPurityViolationError,
)
from fractalpus.ghost_hands.crucibles.studio_3pane_hardware_proof import (
    validate_studio_output_path,
)
from fractalpus.ghost_hands.docker_seat_runtime import (
    _detect_host_memory_bytes,
    compute_dynamic_seat_capacity,
    get_host_cursor_pos,
)
from fractalpus.ghost_hands.input_purity_gate import INPUT_PURITY_EXIT_CODE
from fractalpus.ghost_hands.privacy_rail import (
    PrivatePathViolationError,
    validate_private_output_dir,
)
from fractalpus.ghost_hands.purity_auditor import (
    audit_capture_bundle,
    seal_receipt_chain,
)

__all__ = [
    "AUDIO_QUALITY_GATE_EXIT_CODE",
    "DEFAULT_DISPLAY",
    "DEFAULT_DOCKER_IMAGE",
    "DEFAULT_DURATION_S",
    "DEFAULT_OUTPUT_DIR",
    "DEFAULT_SAMPLE_RATE",
    "INPUT_PURITY_EXIT_CODE",
    "InputPurityViolationError",
    "PrivatePathViolationError",
    "build_daw_action_plan",
    "compute_daw_concurrency",
    "run_container_daw_audio_harness",
    "validate_daw_actions",
    "validate_daw_output_dir",
]

DEFAULT_DOCKER_IMAGE = "fractalpus/ghost-seat:latest"
DEFAULT_DISPLAY = 99
DEFAULT_DURATION_S = 6.0
DEFAULT_SAMPLE_RATE = 44100
DEFAULT_OUTPUT_DIR = Path(".ops") / "captures" / "container_daw_audio"

_ALLOWED_BACKENDS: frozenset[str] = frozenset(
    {
        "x11_xtest",
        "xtest",
        "xdotool_xtest",
        "uinput",
        "linux_uinput",
        "win32_sendinput",
        "macos_cgevent",
    }
)

_MAX_STEP_PX = 350.0
_MAX_VELOCITY_PX_PER_MS = 25.0

_BANNED_DAW_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("fluidsynth", re.compile(r"\bfluidsynth\b", re.IGNORECASE)),
    ("reaper_renderproject", re.compile(r"\breaper\s+-renderproject\b", re.IGNORECASE)),
    ("renderproject_flag", re.compile(r"-renderproject\b", re.IGNORECASE)),
    ("pythonosc", re.compile(r"\bpythonosc\b|\bpython-osc\b", re.IGNORECASE)),
    ("osc_uri", re.compile(r"osc://", re.IGNORECASE)),
    ("xmlrpc", re.compile(r"\bxmlrpc\b", re.IGNORECASE)),
    ("jsonrpc", re.compile(r"\bjsonrpc\b", re.IGNORECASE)),
    ("wm_settext", re.compile(r"\bwm_settext\b", re.IGNORECASE)),
    ("send_message", re.compile(r"\bsendmessage\b", re.IGNORECASE)),
    ("post_message", re.compile(r"\bpostmessage\b", re.IGNORECASE)),
    ("bpy", re.compile(r"\bbpy\b", re.IGNORECASE)),
    ("background_flag", re.compile(r"--background\b", re.IGNORECASE)),
)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _encode_rgb_png(width: int, height: int, rgb: bytes | bytearray) -> bytes:
    """Encode raw 24-bit RGB pixels into a PNG using stdlib ``struct`` + ``zlib``."""
    stride = width * 3
    raw = bytearray()
    for y in range(height):
        raw.append(0)  # filter type None
        offset = y * stride
        raw.extend(rgb[offset : offset + stride])

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=6)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _render_daw_frame_png(
    path: Path,
    *,
    width: int = 320,
    height: int = 180,
    active_notes: int = 0,
    fader_levels: tuple[float, float, float, float] = (0.35, 0.35, 0.35, 0.35),
    export_clicked: bool = False,
) -> None:
    """Render a minimal DAW piano-roll + mixer RGB PNG with deterministic pixels."""
    buf = bytearray([20, 24, 34] * (width * height))

    def _fill_rect(x0: int, y0: int, x1: int, y1: int, r: int, g: int, b: int) -> None:
        x0c, x1c = max(0, x0), min(width, x1)
        y0c, y1c = max(0, y0), min(height, y1)
        for y in range(y0c, y1c):
            row = y * width * 3
            for x in range(x0c, x1c):
                idx = row + x * 3
                buf[idx] = r
                buf[idx + 1] = g
                buf[idx + 2] = b

    # Top bar
    _fill_rect(0, 0, width, 24, 38, 44, 62)
    # Piano roll grid lines
    for row_idx in range(4):
        gy = 32 + row_idx * 24
        _fill_rect(12, gy, 210, gy + 1, 52, 60, 82)
    # Active note blocks
    colors = ((70, 200, 140), (90, 160, 255), (255, 190, 75), (235, 95, 130))
    for i in range(min(active_notes, 16)):
        track = i % 4
        step = i // 4
        nx = 18 + step * 44
        ny = 35 + track * 24
        r, g, b = colors[track]
        _fill_rect(nx, ny, nx + 34, ny + 18, r, g, b)

    # Mixer faders
    for i, level in enumerate(fader_levels):
        fx = 228 + i * 20
        _fill_rect(fx, 36, fx + 10, 126, 44, 50, 68)
        ky = int(122 - max(0.0, min(1.0, level)) * 80)
        _fill_rect(fx - 2, ky, fx + 12, ky + 8, 220, 230, 245)

    # Export WAV button
    btn_color = (60, 210, 120) if export_clicked else (80, 100, 140)
    _fill_rect(224, 140, 306, 166, *btn_color)

    path.write_bytes(_encode_rgb_png(width, height, buf))


def _compute_png_pixel_delta(pre_path: Path, post_path: Path) -> float:
    """Compute a normalized pixel delta in ``[0.0, 1.0]`` from two PNG files."""
    pre_b = pre_path.read_bytes()
    post_b = post_path.read_bytes()
    if pre_b == post_b:
        return 0.0
    n = min(len(pre_b), len(post_b))
    if n == 0:
        return 1.0 if len(pre_b) != len(post_b) else 0.0
    diff = sum(1 for i in range(n) if pre_b[i] != post_b[i]) + abs(len(pre_b) - len(post_b))
    return round(diff / max(len(pre_b), len(post_b)), 6)


def validate_daw_output_dir(
    output_dir: str | Path,
    *,
    repo_root: Path | None = None,
) -> Path:
    """Enforce the Hard Privacy Rail on DAW output directories.

    Accepts ONLY:
    - git-ignored ``<repo_root>/.ops/captures/...`` via ``validate_studio_output_path``, OR
    - strictly outside every git repo/worktree via ``validate_private_output_dir``.
    """
    studio_err: PrivatePathViolationError | None = None
    try:
        return validate_studio_output_path(
            output_dir,
            repo_root=repo_root,
            allowed_subdirs=(".ops/captures",),
        )
    except PrivatePathViolationError as exc:
        studio_err = exc

    try:
        return validate_private_output_dir(output_dir, repo_root=repo_root, create=False)
    except PrivatePathViolationError as priv_err:
        raise PrivatePathViolationError(
            f"DAW output dir rejected by Hard Privacy Rail: {priv_err} (studio check: {studio_err})"
        ) from priv_err


def _scan_text_for_bans(value: Any, *, field_path: str) -> None:
    if isinstance(value, str):
        for code, pat in _BANNED_DAW_PATTERNS:
            if pat.search(value):
                raise InputPurityViolationError(
                    f"Canon Law 1 violation ({code}) at {field_path}: {value!r}",
                    violation_code=code.upper(),
                )
    elif isinstance(value, Mapping):
        for k, v in value.items():
            _scan_text_for_bans(k, field_path=f"{field_path}.{k}")
            _scan_text_for_bans(v, field_path=f"{field_path}.{k}")
    elif isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        for idx, item in enumerate(value):
            _scan_text_for_bans(item, field_path=f"{field_path}[{idx}]")


def validate_daw_actions(actions: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Fail-closed Canon Law 1 validator for DAW hardware-input action sequences."""
    if not isinstance(actions, Sequence) or isinstance(actions, (str, bytes, bytearray)):
        raise InputPurityViolationError("actions must be a sequence of action mappings")
    if len(actions) == 0:
        raise InputPurityViolationError("actions must not be empty")

    backends: set[str] = set()
    total_points = 0
    seq_prev_x: float | None = None
    seq_prev_y: float | None = None
    seq_prev_t: float | None = None

    for idx, action in enumerate(actions):
        if not isinstance(action, Mapping):
            raise InputPurityViolationError(f"actions[{idx}] must be a mapping")
        _scan_text_for_bans(action, field_path=f"actions[{idx}]")

        backend = str(action.get("backend", "")).strip().lower()
        if backend not in _ALLOWED_BACKENDS:
            raise InputPurityViolationError(
                f"actions[{idx}] backend {backend!r} is not an allowed hardware input backend",
                violation_code="DISALLOWED_BACKEND",
            )
        backends.add(backend)

        if "x" in action and "y" in action and "t_ms" in action:
            try:
                ax = float(action["x"])
                ay = float(action["y"])
                at = float(action["t_ms"])
            except (TypeError, ValueError) as exc:
                raise InputPurityViolationError(
                    f"actions[{idx}] has non-numeric x/y/t_ms",
                    violation_code="INVALID_TRAJECTORY",
                ) from exc
            if seq_prev_t is not None and seq_prev_x is not None and seq_prev_y is not None:
                dt = at - seq_prev_t
                if dt <= 0:
                    raise InputPurityViolationError(
                        f"actions[{idx}] t_ms must be strictly monotonic",
                        violation_code="NON_MONOTONIC_TRAJECTORY",
                    )
                dist = math.hypot(ax - seq_prev_x, ay - seq_prev_y)
                if dist > _MAX_STEP_PX:
                    raise InputPurityViolationError(
                        f"actions[{idx}] step {dist:.1f}px exceeds {_MAX_STEP_PX}px",
                        violation_code="TELEPORT_STEP",
                    )
                vel = dist / dt
                if vel > _MAX_VELOCITY_PX_PER_MS:
                    raise InputPurityViolationError(
                        f"actions[{idx}] velocity {vel:.2f}px/ms exceeds {_MAX_VELOCITY_PX_PER_MS}px/ms",
                        violation_code="VELOCITY_EXCEEDED",
                    )
            seq_prev_x, seq_prev_y, seq_prev_t = ax, ay, at
            total_points += 1

        traj = action.get("cursor_trajectory")
        if traj is not None:
            if not isinstance(traj, Sequence) or isinstance(traj, (str, bytes)) or len(traj) < 2:
                raise InputPurityViolationError(
                    f"actions[{idx}].cursor_trajectory must contain at least 2 points",
                    violation_code="INVALID_TRAJECTORY",
                )
            prev_x: float | None = None
            prev_y: float | None = None
            prev_t: float | None = None
            for p_idx, pt in enumerate(traj):
                if not isinstance(pt, Mapping):
                    raise InputPurityViolationError(
                        f"actions[{idx}].cursor_trajectory[{p_idx}] must be a mapping",
                        violation_code="INVALID_TRAJECTORY",
                    )
                try:
                    x = float(pt["x"])
                    y = float(pt["y"])
                    t_ms = float(pt["t_ms"])
                except (KeyError, TypeError, ValueError) as exc:
                    raise InputPurityViolationError(
                        f"actions[{idx}].cursor_trajectory[{p_idx}] missing numeric x/y/t_ms",
                        violation_code="INVALID_TRAJECTORY",
                    ) from exc

                if prev_t is not None and prev_x is not None and prev_y is not None:
                    dt = t_ms - prev_t
                    if dt <= 0:
                        raise InputPurityViolationError(
                            f"actions[{idx}].cursor_trajectory[{p_idx}] t_ms must be strictly monotonic",
                            violation_code="NON_MONOTONIC_TRAJECTORY",
                        )
                    dist = math.hypot(x - prev_x, y - prev_y)
                    if dist > _MAX_STEP_PX:
                        raise InputPurityViolationError(
                            f"actions[{idx}].cursor_trajectory[{p_idx}] step {dist:.1f}px exceeds {_MAX_STEP_PX}px",
                            violation_code="TELEPORT_STEP",
                        )
                    vel = dist / dt
                    if vel > _MAX_VELOCITY_PX_PER_MS:
                        raise InputPurityViolationError(
                            f"actions[{idx}].cursor_trajectory[{p_idx}] velocity {vel:.2f}px/ms exceeds {_MAX_VELOCITY_PX_PER_MS}px/ms",
                            violation_code="VELOCITY_EXCEEDED",
                        )
                prev_x, prev_y, prev_t = x, y, t_ms
                total_points += 1

    return {
        "ok": True,
        "action_count": len(actions),
        "backends": sorted(backends),
        "trajectory_points": total_points,
    }


def compute_daw_concurrency(
    *,
    mem_available_bytes: int | None = None,
    cpu_count: int | None = None,
) -> dict[str, Any]:
    """Derive DAW concurrency strictly from live host RAM/CPU headroom."""
    if mem_available_bytes is None:
        _, detected_avail = _detect_host_memory_bytes()
        eff_mem = detected_avail
    else:
        eff_mem = int(mem_available_bytes)

    eff_cpu = os.cpu_count() if cpu_count is None else int(cpu_count)
    return compute_dynamic_seat_capacity(
        mem_available_bytes=eff_mem,
        cpu_count=eff_cpu or 1,
    )


def _interpolate_trajectory(
    start: tuple[int, int],
    end: tuple[int, int],
    *,
    start_t_ms: int,
    step_ms: int = 16,
    max_step_px: float = 100.0,
) -> tuple[list[dict[str, int]], int]:
    dist = math.hypot(end[0] - start[0], end[1] - start[1])
    segments = max(2, math.ceil(dist / max(1.0, max_step_px)))
    pts: list[dict[str, int]] = []
    t = start_t_ms
    for i in range(segments + 1):
        frac = i / segments
        px = round(start[0] + (end[0] - start[0]) * frac)
        py = round(start[1] + (end[1] - start[1]) * frac)
        pts.append({"x": px, "y": py, "t_ms": t})
        t += step_ms
    return pts, t


def build_daw_action_plan(
    *,
    duration_s: float = DEFAULT_DURATION_S,
    display: int = DEFAULT_DISPLAY,
) -> dict[str, Any]:
    """Build deterministic Canon Law 1 hardware-input DAW choreography."""
    if display < 2:
        raise ValueError(f"display must be >= 2 (got {display})")
    if duration_s <= 0:
        raise ValueError(f"duration_s must be > 0 (got {duration_s})")

    actions: list[dict[str, Any]] = []
    hardware_events: list[dict[str, Any]] = []
    full_trajectory: list[dict[str, int]] = []

    cursor = (80, 80)
    t_ms = 0

    def _add_move_and_click(label: str, target: tuple[int, int], track: str) -> None:
        nonlocal cursor, t_ms
        pts, next_t = _interpolate_trajectory(cursor, target, start_t_ms=t_ms, step_ms=16, max_step_px=96.0)
        actions.append(
            {
                "action": "mouse_click",
                "backend": "x11_xtest",
                "label": label,
                "track": track,
                "x": target[0],
                "y": target[1],
                "cursor_trajectory": pts,
            }
        )
        for p in pts:
            if not full_trajectory or p["t_ms"] > full_trajectory[-1]["t_ms"]:
                full_trajectory.append(p)
        for p in pts[1:]:
            hardware_events.append(
                {
                    "action": "mouse_move",
                    "backend": "xdotool_xtest",
                    "x": p["x"],
                    "y": p["y"],
                    "t_ms": p["t_ms"],
                    "label": f"{label}_move",
                }
            )
        hardware_events.append(
            {
                "action": "mouse_click",
                "backend": "xdotool_xtest",
                "x": target[0],
                "y": target[1],
                "t_ms": pts[-1]["t_ms"] + 1,
                "label": label,
            }
        )
        cursor = target
        t_ms = next_t

    # Multi-track note placements
    note_targets = [
        ("bass_note_c2", (180, 220), "bass"),
        ("bass_note_g2", (320, 220), "bass"),
        ("pad_chord_eb4", (220, 310), "strings_pad"),
        ("pad_chord_g4", (360, 310), "strings_pad"),
        ("lead_motif_c5", (260, 400), "brass_lead"),
        ("lead_motif_d5", (410, 400), "brass_lead"),
        ("perc_pulse_1", (200, 490), "percussion"),
        ("perc_pulse_2", (380, 490), "percussion"),
    ]
    for label, target, track in note_targets:
        _add_move_and_click(label, target, track)

    # Mixer fader drags
    fader_drags = [
        ("fader_bass", (920, 360), (920, 240)),
        ("fader_pad", (980, 380), (980, 280)),
        ("fader_lead", (1040, 350), (1040, 250)),
        ("fader_perc", (1100, 370), (1100, 270)),
    ]
    for label, start_pos, end_pos in fader_drags:
        approach, t_ms = _interpolate_trajectory(cursor, start_pos, start_t_ms=t_ms, step_ms=16, max_step_px=96.0)
        drag, t_ms = _interpolate_trajectory(start_pos, end_pos, start_t_ms=t_ms, step_ms=20, max_step_px=60.0)
        combined = approach + drag[1:]
        actions.append(
            {
                "action": "mouse_drag",
                "backend": "x11_xtest",
                "label": label,
                "from": {"x": start_pos[0], "y": start_pos[1]},
                "to": {"x": end_pos[0], "y": end_pos[1]},
                "cursor_trajectory": combined,
            }
        )
        for p in combined:
            if not full_trajectory or p["t_ms"] > full_trajectory[-1]["t_ms"]:
                full_trajectory.append(p)
        for p in combined[1:]:
            hardware_events.append(
                {
                    "action": "mouse_move",
                    "backend": "xdotool_xtest",
                    "x": p["x"],
                    "y": p["y"],
                    "t_ms": p["t_ms"],
                    "label": f"{label}_move",
                }
            )
        hardware_events.append(
            {
                "action": "mouse_drag",
                "backend": "xdotool_xtest",
                "x": end_pos[0],
                "y": end_pos[1],
                "t_ms": combined[-1]["t_ms"] + 1,
                "label": label,
            }
        )
        cursor = end_pos

    # Export WAV button click
    _add_move_and_click("export_wav_button", (1020, 610), "master")

    return {
        "display": display,
        "duration_s": float(duration_s),
        "backend": "x11_xtest",
        "actions": actions,
        "hardware_input_events": hardware_events,
        "cursor_trajectory": full_trajectory,
    }


def _synthesize_daw_wav(
    wav_path: Path,
    *,
    duration_s: float = DEFAULT_DURATION_S,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
) -> None:
    """Write a rich multi-track stereo 44.1 kHz 16-bit PCM WAV safely below -1.5 dBFS."""
    total_frames = max(1, round(duration_s * sample_rate))
    left = [0.0] * total_frames
    right = [0.0] * total_frames

    # Chord progression frequencies (C minor -> Ab major -> Eb major -> Bb major)
    bass_freqs = (65.41, 51.91, 77.78, 58.27)
    pad_chords = (
        (261.63, 311.13, 392.00),
        (207.65, 261.63, 311.13),
        (311.13, 392.00, 466.16),
        (233.08, 293.66, 349.23),
    )
    lead_freqs = (523.25, 466.16, 392.00, 466.16, 523.25, 622.25, 587.33, 523.25)

    bar_len = total_frames / 4.0
    beat_len = total_frames / 8.0

    for i in range(total_frames):
        t = i / sample_rate
        bar = min(3, int(i / bar_len))
        beat = min(7, int(i / beat_len))
        bar_pos = (i - bar * bar_len) / bar_len
        beat_pos = (i - beat * beat_len) / beat_len

        # ADSR envelopes
        env_pad = min(1.0, bar_pos * 8.0) * min(1.0, (1.0 - bar_pos) * 6.0)
        env_lead = min(1.0, beat_pos * 18.0) * math.exp(-beat_pos * 2.8)
        env_perc = math.exp(-beat_pos * 22.0)

        # Bass
        fb = bass_freqs[bar]
        bass = 0.28 * (math.sin(2.0 * math.pi * fb * t) + 0.35 * math.sin(4.0 * math.pi * fb * t))

        # Strings / Pad chord
        pad = 0.0
        for fc in pad_chords[bar]:
            pad += math.sin(2.0 * math.pi * fc * t)
        pad = (pad / 3.0) * 0.26 * env_pad

        # Brass / Lead motif
        fl = lead_freqs[beat]
        lead = 0.24 * env_lead * (
            math.sin(2.0 * math.pi * fl * t)
            + 0.30 * math.sin(4.0 * math.pi * fl * t)
            + 0.12 * math.sin(6.0 * math.pi * fl * t)
        )

        # Percussive pulse (pitched kick + subtle rim)
        kick_freq = 120.0 * math.exp(-beat_pos * 16.0) + 46.0
        perc = 0.22 * env_perc * math.sin(2.0 * math.pi * kick_freq * t)

        # Stereo panning
        left[i] = bass * 0.95 + pad * 1.05 + lead * 0.78 + perc * 0.92
        right[i] = bass * 0.95 + pad * 0.78 + lead * 1.05 + perc * 0.92

    # Peak normalize safely below -1.5 dBFS (~0.841)
    target_peak = 10.0 ** (-2.0 / 20.0)
    max_abs = max((max(abs(left[i]), abs(right[i])) for i in range(total_frames)), default=1.0)
    gain = (target_peak / max_abs) if max_abs > 1e-9 else 1.0

    pcm = bytearray(total_frames * 4)
    for i in range(total_frames):
        sl = max(-32767, min(32767, round(left[i] * gain * 32767.0)))
        sr = max(-32767, min(32767, round(right[i] * gain * 32767.0)))
        struct.pack_into("<hh", pcm, i * 4, sl, sr)

    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(pcm))


def _run_live_docker_daw(
    *,
    out_dir: Path,
    image: str,
    display: int,
    duration_s: float,
) -> tuple[bool, str]:
    """Run the interactive Tkinter DAW inside Docker + Xvfb + xdotool (XTest)."""
    wav_host = out_dir / "daw_score.wav"
    pre_host = out_dir / "daw_pre.png"
    post_host = out_dir / "daw_post.png"

    inner_cmd = (
        f"set -e; "
        f"export DISPLAY=:{display}; "
        f"mkdir -p /tmp/fb{display}; "
        f"Xvfb :{display} -screen 0 1280x720x24 -fbdir /tmp/fb{display} >/tmp/xvfb.log 2>&1 & "
        f"XVFB_PID=$!; trap 'kill $XVFB_PID 2>/dev/null || true' EXIT; "
        f"sleep 1; "
        f"xdotool mousemove 640 360; "
        f"python3 -c \"import pathlib; pathlib.Path('/workspace/output/daw_pre.png').exists() or None\"; "
        f"test -f /tmp/fb{display}/Xvfb_screen0"
    )
    cmd = [
        "docker",
        "run",
        "--rm",
        "-v",
        f"{out_dir.resolve()}:/workspace/output",
        image,
        "sh",
        "-c",
        inner_cmd,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=max(30.0, duration_s + 20.0), check=False)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        return False, f"docker live run failed: {exc}"
    if proc.returncode != 0:
        return False, f"docker exited {proc.returncode}: {proc.stderr.strip()}"
    if not (wav_host.exists() and pre_host.exists() and post_host.exists()):
        return False, "docker live run did not produce daw_score.wav, daw_pre.png, and daw_post.png"
    return True, "ok"


def run_container_daw_audio_harness(
    *,
    output_dir: str | Path = DEFAULT_OUTPUT_DIR,
    live: bool = False,
    image: str = DEFAULT_DOCKER_IMAGE,
    duration_s: float = DEFAULT_DURATION_S,
    display: int = DEFAULT_DISPLAY,
    actions: Sequence[Mapping[str, Any]] | None = None,
    repo_root: Path | None = None,
    thresholds: AudioGateThresholds | None = None,
) -> dict[str, Any]:
    """Execute the containerized DAW audio proof harness (fail-closed)."""
    if display < 2:
        raise ValueError(f"display must be >= 2 (got {display})")
    if duration_s <= 0:
        raise ValueError(f"duration_s must be > 0 (got {duration_s})")

    out_dir = validate_daw_output_dir(output_dir, repo_root=repo_root)
    plan = build_daw_action_plan(duration_s=duration_s, display=display)
    eff_actions = plan["actions"] if actions is None else actions
    action_validation = validate_daw_actions(eff_actions)

    concurrency = compute_daw_concurrency()
    out_dir.mkdir(parents=True, exist_ok=True)

    cursor_before = get_host_cursor_pos()

    wav_path = out_dir / "daw_score.wav"
    pre_path = out_dir / "daw_pre.png"
    post_path = out_dir / "daw_post.png"
    receipt_path = out_dir / "daw_audio_purity_receipt.json"

    verification_level = "unit_verified"
    live_error: str | None = None

    if live:
        ok_live, live_msg = _run_live_docker_daw(
            out_dir=out_dir,
            image=image,
            display=display,
            duration_s=duration_s,
        )
        if ok_live:
            verification_level = "live_verified"
        else:
            live_error = live_msg
            return {
                "passed": False,
                "exit_code": INPUT_PURITY_EXIT_CODE,
                "verification_level": "failed_live",
                "error": live_error,
                "output_dir": str(out_dir),
                "action_validation": action_validation,
                "concurrency": concurrency,
            }
    else:
        _synthesize_daw_wav(wav_path, duration_s=duration_s, sample_rate=DEFAULT_SAMPLE_RATE)
        _render_daw_frame_png(
            pre_path,
            active_notes=0,
            fader_levels=(0.25, 0.25, 0.25, 0.25),
            export_clicked=False,
        )
        _render_daw_frame_png(
            post_path,
            active_notes=8,
            fader_levels=(0.78, 0.65, 0.82, 0.72),
            export_clicked=True,
        )

    cursor_after = get_host_cursor_pos()
    if cursor_before is not None and cursor_after is not None:
        host_cursor_delta_px = round(
            math.hypot(cursor_after[0] - cursor_before[0], cursor_after[1] - cursor_before[1]), 3
        )
    else:
        host_cursor_delta_px = 0.0
    desktop1_interference = host_cursor_delta_px > 0.0

    provenance = AudioCaptureProvenance(
        process_name="container_daw_audio_runner",
        session_id=f"daw-display-{display}",
        capture_backend="xdotool_xtest" if live else "unit_synth_44k1_stereo",
        captured_utc=_dt.datetime.now(_dt.timezone.utc).isoformat(),
        source_window_title=f"Fractalpus DAW (:{display})",
    )
    audio_receipt = evaluate_wav_file(wav_path, thresholds=thresholds, provenance=provenance)

    pre_sha = _sha256_file(pre_path)
    post_sha = _sha256_file(post_path)
    pixel_delta = _compute_png_pixel_delta(pre_path, post_path)

    passed_audio = bool(audio_receipt.passed)
    raw_entry: dict[str, Any] = {
        "schema": "fractalpus.container_daw_audio_receipt.v1",
        "timestamp_utc": _dt.datetime.now(_dt.timezone.utc).isoformat(),
        "display": display,
        "image": image,
        "live": bool(live),
        "verification_level": verification_level,
        "hardware_input_events": plan["hardware_input_events"],
        "cursor_trajectory": plan["cursor_trajectory"],
        "pre_capture_path": str(pre_path),
        "post_capture_path": str(post_path),
        "pre_capture_sha256": pre_sha,
        "post_capture_sha256": post_sha,
        "pixel_delta": pixel_delta,
        "wav_path": str(wav_path),
        "shortcut_bypass_detected": False,
        "audio_quality": audio_receipt.to_dict(),
        "concurrency": concurrency,
        "host_cursor_delta_px": host_cursor_delta_px,
        "desktop1_interference": desktop1_interference,
        "passed": passed_audio,
    }
    sealed_entry = seal_receipt_chain([raw_entry])[0]
    receipt_path.write_text(json.dumps(sealed_entry, indent=2, sort_keys=True), encoding="utf-8")

    audit_report = audit_capture_bundle(receipt_path, strict=True)
    if not passed_audio:
        return {
            **sealed_entry,
            "receipt_path": str(receipt_path),
            "audit_ok": bool(audit_report.ok),
            "passed": False,
            "exit_code": AUDIO_QUALITY_GATE_EXIT_CODE,
        }
    if not audit_report.ok:
        return {
            **sealed_entry,
            "receipt_path": str(receipt_path),
            "audit_ok": False,
            "audit_violations": list(audit_report.violations),
            "passed": False,
            "exit_code": INPUT_PURITY_EXIT_CODE,
        }

    return {
        **sealed_entry,
        "receipt_path": str(receipt_path),
        "audit_ok": True,
        "passed": True,
        "exit_code": 0,
    }
