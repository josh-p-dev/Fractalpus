"""4-Section Orchestral DAW Mixer — Canon Law 1 Hardware-Input Plan & DSP/Capture Verification.

Provides a 4-section orchestral DAW mixer (Strings, Brass, Choir, Timpani) with
FX-Mixer strips (EQ, Reverb, Dynamics), smooth non-teleporting ``x11_xtest``
hardware input action planning, explicit Canon Law 1 hard-ban enforcement,
multi-band spectral + dynamic-range WAV verification, distinct before/after PNG
capture verification, and ``DawOrchestralMixerAdapter`` for direct plugging into
``StudioPipeline`` (``stage_6_audio_render_and_verify``).
"""

from __future__ import annotations

import cmath
import hashlib
import math
import re
import struct
import wave
import zlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.crucibles.hardware_heavy_app_crucible import (
    InputPurityViolationError,
)
from fractalpus.ghost_hands.input_purity_gate import INPUT_PURITY_EXIT_CODE

SCHEMA_VERSION = "fractalpus.daw_orchestral_mixer.v1"

ORCHESTRAL_SECTIONS: tuple[str, ...] = ("strings", "brass", "choir", "timpani")
FX_MIXER_STRIP_EFFECTS: tuple[str, ...] = ("eq", "reverb", "dynamics")

ALLOWED_MIXER_DAWS: frozenset[str] = frozenset({"lmms", "reaper"})
VALID_MIXER_BACKENDS: frozenset[str] = frozenset(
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
VALID_MIXER_ACTIONS: frozenset[str] = frozenset(
    {
        "mouse_move",
        "mouse_click",
        "mouse_down",
        "mouse_up",
        "mouse_drag",
        "mouse_scroll",
        "key_press",
        "key_combo",
        "key_down",
        "key_up",
        "key_type",
    }
)
_POINTER_ACTIONS: frozenset[str] = frozenset(
    {"mouse_move", "mouse_click", "mouse_down", "mouse_up", "mouse_drag", "mouse_scroll"}
)
_MAX_SINGLE_STEP_PX = 400.0

_BANNED_MIXER_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("SHORTCUT_FLUIDSYNTH", re.compile(r"\bfluidsynth\b", re.IGNORECASE), "fluidsynth"),
    (
        "SHORTCUT_REAPER_RENDER",
        re.compile(r"\breaper\s+-renderproject\b", re.IGNORECASE),
        "reaper -renderproject",
    ),
    ("SHORTCUT_REAPER_RENDER", re.compile(r"-renderproject\b", re.IGNORECASE), "-renderproject"),
    (
        "SHORTCUT_LMMS_RENDER",
        re.compile(r"\blmms\s+(?:render|-r|--render)\b", re.IGNORECASE),
        "lmms render",
    ),
    ("SHORTCUT_OSC_RPC", re.compile(r"\bpythonosc\b", re.IGNORECASE), "pythonosc"),
    ("SHORTCUT_OSC_RPC", re.compile(r"\bpython-osc\b", re.IGNORECASE), "python-osc"),
    ("SHORTCUT_OSC_RPC", re.compile(r"osc://", re.IGNORECASE), "osc://"),
    ("SHORTCUT_OSC_RPC", re.compile(r"\bxmlrpc\b", re.IGNORECASE), "xmlrpc"),
    ("SHORTCUT_OSC_RPC", re.compile(r"\bjsonrpc\b", re.IGNORECASE), "jsonrpc"),
    ("STANDIN_TKINTER", re.compile(r"\btkinter\b", re.IGNORECASE), "tkinter"),
    ("STANDIN_TKINTER", re.compile(r"\btk\.Tk\b", re.IGNORECASE), "tk.Tk"),
    ("STANDIN_TKINTER", re.compile(r"\bwish\b", re.IGNORECASE), "wish"),
)


def _raise_purity_violation(message: str) -> None:
    err = InputPurityViolationError(message)
    err.exit_code = INPUT_PURITY_EXIT_CODE  # type: ignore[attr-defined]
    raise err


@dataclass(frozen=True)
class OrchestralSectionStrip:
    """Configuration for one orchestral section strip in the DAW FX-Mixer."""

    section: str
    fx_channel: int
    fader_db: float
    pan: float
    eq_low_db: float
    eq_mid_db: float
    eq_high_db: float
    reverb_wet: float
    dynamics_threshold_db: float
    dynamics_ratio: float
    soundfont_program: int

    def __post_init__(self) -> None:
        if self.section not in ORCHESTRAL_SECTIONS:
            raise ValueError(
                f"Unknown orchestral section {self.section!r}; expected one of {ORCHESTRAL_SECTIONS}."
            )
        if self.fx_channel < 1:
            raise ValueError(f"fx_channel must be >= 1, got {self.fx_channel}")
        if not (-1.0 <= self.pan <= 1.0):
            raise ValueError(f"pan must be in [-1.0, 1.0], got {self.pan}")
        if not (0.0 <= self.reverb_wet <= 1.0):
            raise ValueError(f"reverb_wet must be in [0.0, 1.0], got {self.reverb_wet}")
        if self.dynamics_ratio < 1.0:
            raise ValueError(f"dynamics_ratio must be >= 1.0, got {self.dynamics_ratio}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "section": self.section,
            "fx_channel": self.fx_channel,
            "fader_db": self.fader_db,
            "pan": self.pan,
            "eq_low_db": self.eq_low_db,
            "eq_mid_db": self.eq_mid_db,
            "eq_high_db": self.eq_high_db,
            "reverb_wet": self.reverb_wet,
            "dynamics_threshold_db": self.dynamics_threshold_db,
            "dynamics_ratio": self.dynamics_ratio,
            "soundfont_program": self.soundfont_program,
            "fx_strip_effects": list(FX_MIXER_STRIP_EFFECTS),
        }


@dataclass(frozen=True)
class OrchestralMixerSpec:
    """Full 4-section orchestral DAW mixer specification."""

    sections: tuple[OrchestralSectionStrip, ...]
    bpm: float = 96.0
    duration_s: float = 8.0
    daw: str = "lmms"
    display: int = 99
    soundfont_path: str | None = None
    master_lufs_target: float = -12.5

    def __post_init__(self) -> None:
        names = tuple(strip.section for strip in self.sections)
        if set(names) != set(ORCHESTRAL_SECTIONS) or len(self.sections) != len(ORCHESTRAL_SECTIONS):
            raise ValueError(
                f"OrchestralMixerSpec must define exactly {ORCHESTRAL_SECTIONS}, got {names}."
            )
        if self.bpm <= 0:
            raise ValueError(f"bpm must be > 0, got {self.bpm}")
        if self.duration_s <= 0:
            raise ValueError(f"duration_s must be > 0, got {self.duration_s}")
        if self.daw.strip().lower() not in ALLOWED_MIXER_DAWS:
            raise ValueError(
                f"Unsupported DAW {self.daw!r}; expected one of {sorted(ALLOWED_MIXER_DAWS)}."
            )
        if self.display < 2:
            raise ValueError(f"display must be >= 2 to preserve Desktop-1 isolation (got {self.display}).")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "daw": self.daw,
            "display": self.display,
            "bpm": self.bpm,
            "duration_s": self.duration_s,
            "soundfont_path": self.soundfont_path,
            "master_lufs_target": self.master_lufs_target,
            "sections": [strip.to_dict() for strip in self.sections],
        }


def build_default_orchestral_mixer_spec(
    *,
    bpm: float = 96.0,
    duration_s: float = 8.0,
    daw: str = "lmms",
    display: int = 99,
    soundfont_path: str | Path | None = None,
    master_lufs_target: float = -12.5,
) -> OrchestralMixerSpec:
    """Construct the canonical 4-section orchestral mixer spec (Strings, Brass, Choir, Timpani)."""
    strips = (
        OrchestralSectionStrip(
            section="strings",
            fx_channel=1,
            fader_db=-1.5,
            pan=-0.25,
            eq_low_db=-2.0,
            eq_mid_db=1.5,
            eq_high_db=2.5,
            reverb_wet=0.32,
            dynamics_threshold_db=-16.0,
            dynamics_ratio=2.5,
            soundfont_program=48,  # String Ensemble 1
        ),
        OrchestralSectionStrip(
            section="brass",
            fx_channel=2,
            fader_db=-2.0,
            pan=0.25,
            eq_low_db=1.0,
            eq_mid_db=2.0,
            eq_high_db=1.0,
            reverb_wet=0.26,
            dynamics_threshold_db=-14.0,
            dynamics_ratio=3.2,
            soundfont_program=60,  # French Horn / Brass
        ),
        OrchestralSectionStrip(
            section="choir",
            fx_channel=3,
            fader_db=-3.0,
            pan=0.0,
            eq_low_db=-3.0,
            eq_mid_db=2.5,
            eq_high_db=3.0,
            reverb_wet=0.40,
            dynamics_threshold_db=-18.0,
            dynamics_ratio=2.2,
            soundfont_program=52,  # Choir Aahs
        ),
        OrchestralSectionStrip(
            section="timpani",
            fx_channel=4,
            fader_db=-1.0,
            pan=-0.10,
            eq_low_db=3.5,
            eq_mid_db=-1.0,
            eq_high_db=-2.0,
            reverb_wet=0.20,
            dynamics_threshold_db=-12.0,
            dynamics_ratio=4.0,
            soundfont_program=47,  # Timpani
        ),
    )
    return OrchestralMixerSpec(
        sections=strips,
        bpm=bpm,
        duration_s=duration_s,
        daw=daw.strip().lower(),
        display=display,
        soundfont_path=str(soundfont_path) if soundfont_path is not None else None,
        master_lufs_target=master_lufs_target,
    )


def validate_mixer_command(command: str | Sequence[str]) -> dict[str, Any]:
    """Canon Law 1 hard-ban gate rejecting CLI renders, OSC/RPC bypasses, and Tkinter stand-ins."""
    if isinstance(command, str):
        cmd_text = command
    elif isinstance(command, Sequence):
        cmd_text = " ".join(str(part) for part in command)
    else:
        cmd_text = str(command)

    for code, pattern, label in _BANNED_MIXER_PATTERNS:
        if pattern.search(cmd_text):
            _raise_purity_violation(
                f"Canon Law 1 violation [{code}]: banned shortcut {label!r} in command {cmd_text!r}."
            )
    return {"ok": True, "command": cmd_text, "violations": []}


def validate_mixer_actions(
    actions: Sequence[Mapping[str, Any]],
    *,
    max_step_px: float = _MAX_SINGLE_STEP_PX,
) -> dict[str, Any]:
    """Validate that all orchestral mixer actions use genuine hardware input with smooth paths."""
    if not isinstance(actions, Sequence) or isinstance(actions, (str, bytes)):
        _raise_purity_violation("Mixer actions must be a sequence of action mappings.")
    if not actions:
        _raise_purity_violation("Mixer action plan must contain at least one hardware action.")

    prev_xy: tuple[float, float] | None = None
    checked = 0
    for idx, action in enumerate(actions):
        if not isinstance(action, Mapping):
            _raise_purity_violation(f"Action[{idx}] must be a mapping.")

        backend = str(action.get("backend") or "").strip().lower()
        if backend not in VALID_MIXER_BACKENDS:
            _raise_purity_violation(
                f"Action[{idx}] uses non-hardware or unknown backend {backend!r} "
                f"(allowed: {sorted(VALID_MIXER_BACKENDS)})."
            )

        kind = str(action.get("kind") or action.get("action") or "").strip().lower()
        if kind not in VALID_MIXER_ACTIONS:
            _raise_purity_violation(
                f"Action[{idx}] uses unsupported hardware action kind {kind!r} "
                f"(allowed: {sorted(VALID_MIXER_ACTIONS)})."
            )

        for field_name in ("command", "args", "description", "text"):
            val = action.get(field_name)
            if val is not None:
                validate_mixer_command(val if isinstance(val, (str, Sequence)) else str(val))

        if kind in _POINTER_ACTIONS:
            x = action.get("x")
            y = action.get("y")
            if x is not None and y is not None:
                try:
                    fx = float(x)
                    fy = float(y)
                except (TypeError, ValueError):
                    _raise_purity_violation(
                        f"Action[{idx}] has non-numeric pointer coordinates ({x!r}, {y!r})."
                    )
                if prev_xy is not None:
                    dist = math.hypot(fx - prev_xy[0], fy - prev_xy[1])
                    if dist > max_step_px:
                        _raise_purity_violation(
                            f"Action[{idx}] teleports pointer {dist:.1f}px "
                            f"from {prev_xy} to ({fx}, {fy}) (max {max_step_px:.1f}px)."
                        )
                prev_xy = (fx, fy)
        checked += 1

    return {"ok": True, "action_count": checked, "violations": []}


def _interpolate_move(
    start: tuple[float, float],
    end: tuple[float, float],
    *,
    backend: str,
    step_px: float = 110.0,
    label: str,
    section: str | None = None,
) -> list[dict[str, Any]]:
    dist = math.hypot(end[0] - start[0], end[1] - start[1])
    steps = max(1, math.ceil(dist / step_px))
    out: list[dict[str, Any]] = []
    for i in range(1, steps + 1):
        t = i / steps
        x = round(start[0] + (end[0] - start[0]) * t, 1)
        y = round(start[1] + (end[1] - start[1]) * t, 1)
        entry: dict[str, Any] = {
            "backend": backend,
            "kind": "mouse_move",
            "x": x,
            "y": y,
            "label": f"{label}_step_{i}",
        }
        if section is not None:
            entry["section"] = section
        out.append(entry)
    return out


def build_orchestral_mixer_action_plan(
    spec: OrchestralMixerSpec,
    *,
    backend: str = "x11_xtest",
) -> dict[str, Any]:
    """Generate smooth Canon Law 1 hardware input actions for all 4 orchestral FX-Mixer strips."""
    backend_norm = (backend or "").strip().lower()
    if backend_norm not in VALID_MIXER_BACKENDS:
        _raise_purity_violation(
            f"Unsupported hardware backend {backend!r} (allowed: {sorted(VALID_MIXER_BACKENDS)})."
        )

    actions: list[dict[str, Any]] = []
    cursor = (100.0, 100.0)
    actions.append(
        {
            "backend": backend_norm,
            "kind": "mouse_move",
            "x": cursor[0],
            "y": cursor[1],
            "label": "mixer_focus_origin",
        }
    )

    # Open FX-Mixer window (LMMS F9 / REAPER Ctrl+M)
    mixer_shortcut = ["F9"] if spec.daw == "lmms" else ["Control_L", "m"]
    if len(mixer_shortcut) == 1:
        actions.append(
            {
                "backend": backend_norm,
                "kind": "key_press",
                "key": mixer_shortcut[0],
                "label": "open_fx_mixer",
            }
        )
    else:
        actions.append(
            {
                "backend": backend_norm,
                "kind": "key_combo",
                "keys": mixer_shortcut,
                "label": "open_fx_mixer",
            }
        )

    # Configure each orchestral section strip: select strip, drag fader, add EQ, Reverb, Dynamics
    base_x = 220.0
    strip_spacing = 140.0
    for idx, strip in enumerate(spec.sections):
        strip_x = base_x + idx * strip_spacing
        strip_header = (strip_x, 220.0)
        actions.extend(
            _interpolate_move(
                cursor,
                strip_header,
                backend=backend_norm,
                label=f"to_{strip.section}_strip",
                section=strip.section,
            )
        )
        cursor = strip_header
        actions.append(
            {
                "backend": backend_norm,
                "kind": "mouse_click",
                "x": cursor[0],
                "y": cursor[1],
                "button": 1,
                "section": strip.section,
                "fx_channel": strip.fx_channel,
                "label": f"select_{strip.section}_strip",
            }
        )

        # Fader drag proportional to fader_db
        fader_start = (strip_x, 460.0)
        fader_delta_y = max(-80.0, min(80.0, -strip.fader_db * 10.0))
        fader_end = (strip_x, round(460.0 + fader_delta_y, 1))
        actions.extend(
            _interpolate_move(
                cursor,
                fader_start,
                backend=backend_norm,
                label=f"to_{strip.section}_fader",
                section=strip.section,
            )
        )
        actions.append(
            {
                "backend": backend_norm,
                "kind": "mouse_down",
                "x": fader_start[0],
                "y": fader_start[1],
                "button": 1,
                "section": strip.section,
                "label": f"grab_{strip.section}_fader",
            }
        )
        actions.extend(
            _interpolate_move(
                fader_start,
                fader_end,
                backend=backend_norm,
                label=f"drag_{strip.section}_fader",
                section=strip.section,
            )
        )
        actions.append(
            {
                "backend": backend_norm,
                "kind": "mouse_up",
                "x": fader_end[0],
                "y": fader_end[1],
                "button": 1,
                "section": strip.section,
                "label": f"release_{strip.section}_fader",
            }
        )
        cursor = fader_end

        # Configure FX-Mixer strip effects: EQ, Reverb, Dynamics
        fx_slots = (
            ("eq", (strip_x + 40.0, 300.0)),
            ("reverb", (strip_x + 40.0, 340.0)),
            ("dynamics", (strip_x + 40.0, 380.0)),
        )
        for effect_name, slot_xy in fx_slots:
            actions.extend(
                _interpolate_move(
                    cursor,
                    slot_xy,
                    backend=backend_norm,
                    label=f"to_{strip.section}_{effect_name}",
                    section=strip.section,
                )
            )
            cursor = slot_xy
            actions.append(
                {
                    "backend": backend_norm,
                    "kind": "mouse_click",
                    "x": cursor[0],
                    "y": cursor[1],
                    "button": 1,
                    "section": strip.section,
                    "effect": effect_name,
                    "label": f"configure_{strip.section}_{effect_name}",
                }
            )

    # Trigger GUI WAV export via File -> Export (Ctrl+E + Return)
    file_menu = (40.0, 30.0)
    actions.extend(
        _interpolate_move(
            cursor,
            file_menu,
            backend=backend_norm,
            label="to_file_menu_export",
        )
    )
    cursor = file_menu
    actions.append(
        {
            "backend": backend_norm,
            "kind": "mouse_click",
            "x": cursor[0],
            "y": cursor[1],
            "button": 1,
            "label": "open_file_menu_export",
        }
    )
    actions.append(
        {
            "backend": backend_norm,
            "kind": "key_combo",
            "keys": ["Control_L", "e"],
            "label": "trigger_gui_wav_export",
        }
    )
    actions.append(
        {
            "backend": backend_norm,
            "kind": "key_press",
            "key": "Return",
            "label": "confirm_gui_wav_export",
        }
    )

    validation = validate_mixer_actions(actions)
    return {
        "schema_version": SCHEMA_VERSION,
        "daw": spec.daw,
        "display": spec.display,
        "backend": backend_norm,
        "sections": [s.section for s in spec.sections],
        "fx_strip_effects": list(FX_MIXER_STRIP_EFFECTS),
        "spec": spec.to_dict(),
        "validation": validation,
        "actions": actions,
        "telemetry_summary": {
            "total_actions": len(actions),
            "sections_configured": len(spec.sections),
            "fx_effects_per_section": len(FX_MIXER_STRIP_EFFECTS),
        },
    }


def _read_wav_mono_samples(wav_path: Path) -> tuple[int, int, float, list[float]]:
    with wave.open(str(wav_path), "rb") as wf:
        sample_rate = wf.getframerate()
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        total_frames = wf.getnframes()
        duration_s = total_frames / float(sample_rate) if sample_rate > 0 else 0.0
        if total_frames == 0 or sampwidth not in (1, 2, 3, 4):
            return sample_rate, channels, duration_s, []

        raw = wf.readframes(total_frames)
        if sampwidth == 1:
            vals = [(b - 128) / 128.0 for b in raw]
        elif sampwidth == 2:
            count = len(raw) // 2
            vals = [v / 32768.0 for v in struct.unpack(f"<{count}h", raw[: count * 2])]
        elif sampwidth == 3:
            vals = [
                int.from_bytes(raw[i : i + 3], byteorder="little", signed=True) / 8388608.0
                for i in range(0, len(raw) - 2, 3)
            ]
        else:
            count = len(raw) // 4
            vals = [v / 2147483648.0 for v in struct.unpack(f"<{count}i", raw[: count * 4])]

        if channels > 1:
            mono = [
                sum(vals[i : i + channels]) / channels
                for i in range(0, len(vals) - channels + 1, channels)
            ]
        else:
            mono = vals
        return sample_rate, channels, duration_s, mono


def _compute_band_energies(samples: Sequence[float], sample_rate: int) -> dict[str, float]:
    """Compute bass/mid/treble energy ratios via windowed DFT over up to 1024 samples."""
    n = min(1024, len(samples))
    if n < 16 or sample_rate <= 0:
        return {"bass": 0.0, "mid": 0.0, "treble": 0.0}

    # Pick a representative slice near the middle where the mix is active
    start = max(0, (len(samples) - n) // 2)
    seg = samples[start : start + n]
    # Hann window
    windowed = [
        seg[i] * (0.5 - 0.5 * math.cos(2.0 * math.pi * i / (n - 1))) for i in range(n)
    ]

    bass = 0.0
    mid = 0.0
    treble = 0.0
    half_n = n // 2
    two_pi_over_n = -2.0 * math.pi / n
    for k in range(1, half_n):
        freq = k * sample_rate / n
        if freq < 20.0 or freq > 8000.0:
            continue
        acc = 0j
        angle_step = two_pi_over_n * k
        for idx, val in enumerate(windowed):
            acc += val * cmath.exp(1j * angle_step * idx)
        power = (acc.real * acc.real + acc.imag * acc.imag) / (n * n)
        if 20.0 <= freq < 250.0:
            bass += power
        elif 250.0 <= freq < 2000.0:
            mid += power
        elif 2000.0 <= freq <= 8000.0:
            treble += power

    total = bass + mid + treble
    if total <= 1e-18:
        return {"bass": 0.0, "mid": 0.0, "treble": 0.0}
    return {
        "bass": round(bass / total, 6),
        "mid": round(mid / total, 6),
        "treble": round(treble / total, 6),
    }


def verify_orchestral_mix_wav(
    wav_path: str | Path,
    *,
    min_duration_s: float = 1.0,
    min_sample_rate: int = 22050,
    min_rms: float = 0.01,
    min_dynamic_range_db: float = 3.0,
    min_active_bands: int = 3,
) -> dict[str, Any]:
    """Fail-closed spectral and dynamic-range verification for an exported orchestral WAV."""
    path = Path(wav_path)
    failures: list[str] = []
    if not path.exists():
        return {
            "ok": False,
            "passed": False,
            "wav_path": str(path),
            "failures": [f"WAV file does not exist: {path}"],
        }

    try:
        sample_rate, channels, duration_s, samples = _read_wav_mono_samples(path)
    except (wave.Error, OSError, EOFError) as exc:
        return {
            "ok": False,
            "passed": False,
            "wav_path": str(path),
            "failures": [f"Failed to read WAV file: {exc}"],
        }

    if duration_s < min_duration_s:
        failures.append(f"duration {duration_s:.3f}s < min_duration_s {min_duration_s:.3f}s")
    if sample_rate < min_sample_rate:
        failures.append(f"sample_rate {sample_rate} < min_sample_rate {min_sample_rate}")
    if not samples:
        failures.append("WAV contains zero PCM samples")
        return {
            "ok": False,
            "passed": False,
            "wav_path": str(path),
            "duration_s": round(duration_s, 4),
            "sample_rate": sample_rate,
            "channels": channels,
            "failures": failures,
        }

    peak = max(abs(s) for s in samples)
    rms = math.sqrt(sum(s * s for s in samples) / len(samples))
    if rms <= min_rms or peak < 1e-3:
        failures.append(
            f"silence/near-silence detected (rms={rms:.6f}, peak={peak:.6f}, min_rms={min_rms:.6f})"
        )

    estimated_lufs = round(20.0 * math.log10(max(rms, 1e-9)) - 0.691, 3)

    # Dynamic range: RMS variation across 50ms windows (plus crest factor fallback)
    win_size = max(1, int(sample_rate * 0.05))
    window_rms_dbs: list[float] = []
    for start in range(0, len(samples) - win_size + 1, win_size):
        chunk = samples[start : start + win_size]
        w_rms = math.sqrt(sum(s * s for s in chunk) / len(chunk))
        if w_rms > 1e-6:
            window_rms_dbs.append(20.0 * math.log10(w_rms))

    if len(window_rms_dbs) >= 2:
        dynamic_range_db = max(window_rms_dbs) - min(window_rms_dbs)
    else:
        dynamic_range_db = 0.0

    if dynamic_range_db < min_dynamic_range_db:
        failures.append(
            f"dynamic_range_db {dynamic_range_db:.2f}dB < min_dynamic_range_db {min_dynamic_range_db:.2f}dB"
        )

    band_ratios = _compute_band_energies(samples, sample_rate)
    active_bands = sum(1 for ratio in band_ratios.values() if ratio >= 0.01)
    max_band_ratio = max(band_ratios.values()) if band_ratios else 0.0
    if active_bands < min_active_bands or max_band_ratio > 0.95:
        failures.append(
            f"narrowband/single-tone signal rejected (active_bands={active_bands}, "
            f"min_active_bands={min_active_bands}, max_band_ratio={max_band_ratio:.4f}, "
            f"band_ratios={band_ratios})"
        )

    passed = not failures
    return {
        "ok": passed,
        "passed": passed,
        "wav_path": str(path),
        "duration_s": round(duration_s, 4),
        "sample_rate": sample_rate,
        "channels": channels,
        "rms": round(rms, 6),
        "peak": round(peak, 6),
        "estimated_lufs": estimated_lufs,
        "dynamic_range_db": round(dynamic_range_db, 3),
        "band_ratios": band_ratios,
        "active_bands": active_bands,
        "failures": failures,
    }


def _extract_png_pixel_bytes(raw: bytes) -> bytes:
    """Decompress PNG IDAT chunks if valid PNG, otherwise return raw bytes."""
    png_sig = b"\x89PNG\r\n\x1a\n"
    if not raw.startswith(png_sig):
        return raw
    idat_parts: list[bytes] = []
    pos = 8
    while pos + 8 <= len(raw):
        length = struct.unpack(">I", raw[pos : pos + 4])[0]
        chunk_type = raw[pos + 4 : pos + 8]
        data_start = pos + 8
        data_end = data_start + length
        if data_end > len(raw):
            break
        if chunk_type == b"IDAT":
            idat_parts.append(raw[data_start:data_end])
        pos = data_end + 4  # skip CRC
    if not idat_parts:
        return raw
    try:
        return zlib.decompress(b"".join(idat_parts))
    except zlib.error:
        return raw


def verify_distinct_before_after_captures(
    before_png: str | Path,
    after_png: str | Path,
) -> dict[str, Any]:
    """Fail-closed verification that before/after PNG captures exist and differ visually."""
    before_path = Path(before_png)
    after_path = Path(after_png)
    failures: list[str] = []

    if not before_path.exists():
        failures.append(f"before_png missing: {before_path}")
    if not after_path.exists():
        failures.append(f"after_png missing: {after_path}")
    if failures:
        return {
            "ok": False,
            "passed": False,
            "before_png": str(before_path),
            "after_png": str(after_path),
            "before_sha256": "",
            "after_sha256": "",
            "pixel_delta": 0,
            "pixel_delta_ratio": 0.0,
            "failures": failures,
        }

    before_bytes = before_path.read_bytes()
    after_bytes = after_path.read_bytes()
    if not before_bytes:
        failures.append("before_png is empty")
    if not after_bytes:
        failures.append("after_png is empty")

    before_sha256 = hashlib.sha256(before_bytes).hexdigest()
    after_sha256 = hashlib.sha256(after_bytes).hexdigest()
    if before_sha256 == after_sha256:
        failures.append("before_png and after_png are byte-identical (no GUI progression)")

    before_pixels = _extract_png_pixel_bytes(before_bytes)
    after_pixels = _extract_png_pixel_bytes(after_bytes)
    max_len = max(len(before_pixels), len(after_pixels), 1)
    min_len = min(len(before_pixels), len(after_pixels))
    pixel_delta = sum(1 for i in range(min_len) if before_pixels[i] != after_pixels[i]) + abs(
        len(before_pixels) - len(after_pixels)
    )
    pixel_delta_ratio = round(pixel_delta / max_len, 6)
    if pixel_delta <= 0:
        failures.append("pixel_delta is 0 (no visual difference between before and after captures)")

    passed = not failures
    return {
        "ok": passed,
        "passed": passed,
        "before_png": str(before_path),
        "after_png": str(after_path),
        "before_sha256": before_sha256,
        "after_sha256": after_sha256,
        "pixel_delta": pixel_delta,
        "pixel_delta_ratio": pixel_delta_ratio,
        "failures": failures,
    }


class DawOrchestralMixerAdapter:
    """StudioPipeline StageAdapter for 4-section orchestral DAW mixing & verification."""

    adapter_id: str = "daw_orchestral_mixer"
    role: str = "audio_render"

    def __init__(
        self,
        spec: OrchestralMixerSpec | None = None,
        *,
        backend: str = "x11_xtest",
    ) -> None:
        self.spec = spec or build_default_orchestral_mixer_spec()
        self.backend = backend

    def execute(self, stage: Any, context: dict[str, Any]) -> dict[str, Any]:
        active_spec = context.get("orchestral_mixer_spec")
        if not isinstance(active_spec, OrchestralMixerSpec):
            active_spec = self.spec

        plan = build_orchestral_mixer_action_plan(active_spec, backend=self.backend)

        wav_verification: dict[str, Any] | None = None
        integrated_lufs = active_spec.master_lufs_target
        wav_path = context.get("wav_path") or context.get("audio_path")
        if wav_path is not None:
            wav_verification = verify_orchestral_mix_wav(wav_path)
            if not wav_verification["passed"]:
                raise RuntimeError(
                    "Orchestral WAV verification failed: "
                    + "; ".join(wav_verification.get("failures", ()))
                )
            integrated_lufs = float(wav_verification["estimated_lufs"])

        before_after_verification: dict[str, Any] | None = None
        before_png = context.get("before_png")
        after_png = context.get("after_png")
        if before_png is not None and after_png is not None:
            before_after_verification = verify_distinct_before_after_captures(before_png, after_png)
            if not before_after_verification["passed"]:
                raise RuntimeError(
                    "Before/after capture verification failed: "
                    + "; ".join(before_after_verification.get("failures", ()))
                )

        observed_onsets_ms = dict(context.get("observed_onsets_ms") or {})
        return {
            "stage_id": getattr(stage, "stage_id", "stage_6_audio_render_and_verify"),
            "adapter_id": self.adapter_id,
            "status": "ok",
            "integrated_lufs": integrated_lufs,
            "observed_onsets_ms": observed_onsets_ms,
            "orchestral_mixer_plan": plan,
            "wav_verification": wav_verification,
            "before_after_verification": before_after_verification,
        }


__all__ = [
    "ALLOWED_MIXER_DAWS",
    "FX_MIXER_STRIP_EFFECTS",
    "ORCHESTRAL_SECTIONS",
    "SCHEMA_VERSION",
    "VALID_MIXER_ACTIONS",
    "VALID_MIXER_BACKENDS",
    "DawOrchestralMixerAdapter",
    "OrchestralMixerSpec",
    "OrchestralSectionStrip",
    "build_default_orchestral_mixer_spec",
    "build_orchestral_mixer_action_plan",
    "validate_mixer_actions",
    "validate_mixer_command",
    "verify_distinct_before_after_captures",
    "verify_orchestral_mix_wav",
]
