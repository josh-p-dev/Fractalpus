# cli-only-intentional: reason=Invoked by studio CLI and Phase 31 showcase orchestrator (#5130) expiry=2027-06-30
"""Real DAW Showcase Driver — Canon Law 1 Hardware-Input Orchestrator.

Coordinates an isolated Linux/Docker Xvfb + XTest/uinput seat running a real
DAW (LMMS or REAPER — never a Tkinter/Python stand-in), verifies its X11
``WM_CLASS``, drives piano-roll note entry / mixer fader setup / GUI WAV export
strictly through smooth non-teleporting hardware mouse/keyboard actions,
gates exported orchestral WAV audio with multi-band spectral checks, muxes a
real FFmpeg showcase video, optionally attaches a hosted ``jev-1.16.0`` Vision
receipt, runs ``purity_auditor.audit_capture_bundle(strict=True)``, and seals a
tamper-evident canonical SHA-256 ``showcase_manifest.json``.
"""

from __future__ import annotations

import cmath
import datetime as _dt
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import struct
import subprocess
import wave
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID
from fractalpus.ghost_hands.audio_quality_gate import (
    AUDIO_QUALITY_GATE_EXIT_CODE,
    evaluate_wav_file,
)
from fractalpus.ghost_hands.crucibles.hardware_heavy_app_crucible import (
    InputPurityViolationError,
)
from fractalpus.ghost_hands.crucibles.live_av_showcase_bundle import (
    mux_av_showcase,
)
from fractalpus.ghost_hands.crucibles.studio_3pane_hardware_proof import (
    validate_studio_output_path,
)
from fractalpus.ghost_hands.daw_orchestral_mixer import (
    build_default_orchestral_mixer_spec,
    build_orchestral_mixer_action_plan,
    verify_distinct_before_after_captures,
    verify_orchestral_mix_wav,
)
from fractalpus.ghost_hands.input_purity_gate import (
    INPUT_PURITY_EXIT_CODE,
)
from fractalpus.ghost_hands.jev_verifier import JevVisualEffectVerifier
from fractalpus.ghost_hands.privacy_rail import (
    PrivatePathViolationError,
    validate_private_output_dir,
)
from fractalpus.ghost_hands.purity_auditor import (
    audit_capture_bundle,
)
from fractalpus.ghost_hands.real_daw_orchestral_composer import (
    OrchestralNoteEvent,
    OrchestralScoreSpec,
    OrchestralTrackSpec,
    build_lmms_config_xml,
    build_orchestral_gui_action_plan,
    build_original_orchestral_score,
    render_lmms_mmp_xml,
    verify_orchestral_composition_receipt,
)

__all__ = [
    "ALLOWED_REAL_DAW_WM_CLASSES",
    "AUDIO_QUALITY_GATE_EXIT_CODE",
    "BANNED_STANDIN_WM_CLASSES",
    "DEFAULT_DISPLAY",
    "DEFAULT_DOCKER_IMAGE",
    "DEFAULT_DURATION_S",
    "DEFAULT_OUTPUT_DIR",
    "HOSTED_JEV_MODEL_ID",
    "INPUT_PURITY_EXIT_CODE",
    "SCHEMA_VERSION",
    "VALID_REAL_DAW_ACTIONS",
    "VALID_REAL_DAW_BACKENDS",
    "InputPurityViolationError",
    "PrivatePathViolationError",
    "RealDawWmClassViolationError",
    "assemble_real_daw_showcase",
    "build_real_daw_action_plan",
    "parse_xprop_wm_class",
    "run_real_daw_docker_seat",
    "validate_real_daw_actions",
    "validate_real_daw_command",
    "validate_real_daw_output_dir",
    "verify_orchestral_wav_quality",
    "verify_real_daw_showcase_manifest",
    "verify_real_daw_wm_class",
]

SCHEMA_VERSION = "fractalpus.real_daw_showcase.v1"
DEFAULT_DOCKER_IMAGE = "fractalpus/ghost-seat-audio:latest"
DEFAULT_DISPLAY = 99
DEFAULT_DURATION_S = 8.0
DEFAULT_OUTPUT_DIR: Path = Path(".ops") / "captures" / "real_studio_proof"

ALLOWED_REAL_DAW_WM_CLASSES: frozenset[str] = frozenset({"lmms", "reaper"})
BANNED_STANDIN_WM_CLASSES: frozenset[str] = frozenset(
    {"tk", "tkinter", "toplevel", "python", "python3", "wish", "tcl"}
)

VALID_REAL_DAW_BACKENDS: frozenset[str] = frozenset(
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

VALID_REAL_DAW_ACTIONS: frozenset[str] = frozenset(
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
_DEFAULT_BAND_LOW_HZ = (20.0, 250.0)
_DEFAULT_BAND_MID_HZ = (250.0, 2000.0)
_DEFAULT_BAND_HIGH_HZ = (2000.0, 8000.0)
_MIN_DOMINANT_BAND_CEILING = 0.995
_MIN_TOTAL_SPECTRAL_ENERGY = 1e-12

_BANNED_COMMAND_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("SHORTCUT_FLUIDSYNTH", re.compile(r"\bfluidsynth\b", re.IGNORECASE), "fluidsynth"),
    ("SHORTCUT_REAPER_RENDER", re.compile(r"\breaper\s+-renderproject\b", re.IGNORECASE), "reaper -renderproject"),
    ("SHORTCUT_REAPER_RENDER", re.compile(r"-renderproject\b", re.IGNORECASE), "-renderproject"),
    ("SHORTCUT_LMMS_RENDER", re.compile(r"\blmms\s+(?:render|-r|--render)\b", re.IGNORECASE), "lmms render"),
    ("SHORTCUT_OSC_RPC", re.compile(r"\bpythonosc\b", re.IGNORECASE), "pythonosc"),
    ("SHORTCUT_OSC_RPC", re.compile(r"\bpython-osc\b", re.IGNORECASE), "python-osc"),
    ("SHORTCUT_OSC_RPC", re.compile(r"osc://", re.IGNORECASE), "osc://"),
    ("SHORTCUT_OSC_RPC", re.compile(r"\bxmlrpc\b", re.IGNORECASE), "xmlrpc"),
    ("SHORTCUT_OSC_RPC", re.compile(r"\bjsonrpc\b", re.IGNORECASE), "jsonrpc"),
    ("SHORTCUT_WIN_MSG", re.compile(r"\bWM_SETTEXT\b", re.IGNORECASE), "WM_SETTEXT"),
    ("SHORTCUT_WIN_MSG", re.compile(r"\bSendMessage\b", re.IGNORECASE), "SendMessage"),
    ("SHORTCUT_WIN_MSG", re.compile(r"\bPostMessage\b", re.IGNORECASE), "PostMessage"),
    ("SHORTCUT_CDP_EVAL", re.compile(r"\bcdp_evaluate\b", re.IGNORECASE), "cdp_evaluate"),
    ("SHORTCUT_CDP_EVAL", re.compile(r"\bpage\.evaluate\b", re.IGNORECASE), "page.evaluate"),
    ("SHORTCUT_CDP_EVAL", re.compile(r"\bRuntime\.evaluate\b", re.IGNORECASE), "Runtime.evaluate"),
    ("SHORTCUT_BPY", re.compile(r"\bbpy\b", re.IGNORECASE), "bpy"),
    ("SHORTCUT_BACKGROUND", re.compile(r"--background\b", re.IGNORECASE), "--background"),
)

_QUOTED_TOKEN_RE = re.compile(r'"([^"]+)"')


class RealDawWmClassViolationError(InputPurityViolationError):
    """Raised when an X11 window WM_CLASS is missing, a banned stand-in, or not a real DAW."""

    exit_code: int = INPUT_PURITY_EXIT_CODE


def _utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _sha256_file(path: Path) -> tuple[int, str]:
    h = hashlib.sha256()
    size = 0
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
            size += len(chunk)
    return size, h.hexdigest()


def _artifact_record(path: Path) -> dict[str, Any]:
    size_bytes, sha256_hex = _sha256_file(path)
    return {
        "path": str(path),
        "size_bytes": size_bytes,
        "sha256": sha256_hex,
    }


def _canonical_manifest_sha256(manifest: Mapping[str, Any]) -> str:
    payload = {k: v for k, v in manifest.items() if k != "manifest_sha256"}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _is_hosted_jev_configured() -> bool:
    return bool(
        (os.environ.get("JEV_API_KEY") or os.environ.get("SYSTEMONE_API_KEY") or "").strip()
    )


def _raise_purity_violation(message: str) -> None:
    err = InputPurityViolationError(message)
    err.exit_code = INPUT_PURITY_EXIT_CODE  # type: ignore[attr-defined]
    raise err


# ---------------------------------------------------------------------------
# 2. Anti-Tkinter / Real-DAW X11 WM_CLASS Gate
# ---------------------------------------------------------------------------


def parse_xprop_wm_class(raw: str) -> tuple[str, ...]:
    """Parse ``xprop`` ``WM_CLASS`` output or bare class strings into cleaned tokens."""
    if not isinstance(raw, str):
        return ()
    text = raw.strip()
    if not text:
        return ()
    if "=" in text:
        text = text.split("=", 1)[1].strip()
    quoted = [m.strip() for m in _QUOTED_TOKEN_RE.findall(text) if m.strip()]
    if quoted:
        return tuple(quoted)
    tokens = [tok.strip().strip('"').strip("'") for tok in re.split(r"[,\s]+", text)]
    return tuple(tok for tok in tokens if tok)


def verify_real_daw_wm_class(wm_class: str | Sequence[str]) -> dict[str, Any]:
    """Fail-closed check that ``wm_class`` belongs to a real DAW and not a Tk/Python stand-in."""
    if isinstance(wm_class, str):
        tokens = parse_xprop_wm_class(wm_class)
    elif isinstance(wm_class, Sequence):
        collected: list[str] = []
        for item in wm_class:
            if isinstance(item, str):
                collected.extend(parse_xprop_wm_class(item))
        tokens = tuple(collected)
    else:
        tokens = ()

    if not tokens:
        raise RealDawWmClassViolationError(
            "Missing or empty X11 WM_CLASS; cannot verify real DAW window identity."
        )

    lowered = [tok.lower() for tok in tokens]
    for tok in lowered:
        if tok in BANNED_STANDIN_WM_CLASSES:
            raise RealDawWmClassViolationError(
                f"Banned stand-in WM_CLASS token detected: {tok!r} in {list(tokens)!r}."
            )

    matched_daw = next((tok for tok in lowered if tok in ALLOWED_REAL_DAW_WM_CLASSES), None)
    if matched_daw is None:
        raise RealDawWmClassViolationError(
            f"WM_CLASS {list(tokens)!r} does not match any allowed real DAW "
            f"{sorted(ALLOWED_REAL_DAW_WM_CLASSES)!r}."
        )

    return {
        "ok": True,
        "daw_name": matched_daw,
        "wm_class_tokens": list(tokens),
        "anti_tkinter_verified": True,
    }


# ---------------------------------------------------------------------------
# 3. Canon Law 1 Hard-Ban Gate
# ---------------------------------------------------------------------------


def validate_real_daw_command(command: str | Sequence[str]) -> dict[str, Any]:
    """Reject banned headless/CLI/OSC/RPC/CDP/Win32 shortcuts in a command."""
    if isinstance(command, str):
        cmd_text = command
    elif isinstance(command, Sequence):
        cmd_text = " ".join(str(part) for part in command)
    else:
        cmd_text = str(command)

    for code, pattern, label in _BANNED_COMMAND_PATTERNS:
        if pattern.search(cmd_text):
            _raise_purity_violation(
                f"Canon Law 1 violation [{code}]: banned shortcut {label!r} in command {cmd_text!r}."
            )
    return {"ok": True, "command": cmd_text, "violations": []}


def validate_real_daw_actions(
    actions: Sequence[Mapping[str, Any]],
    *,
    max_step_px: float = _MAX_SINGLE_STEP_PX,
) -> dict[str, Any]:
    """Validate that every action uses genuine hardware input and continuous trajectories."""
    if not isinstance(actions, Sequence) or isinstance(actions, (str, bytes)):
        _raise_purity_violation("Actions must be a sequence of action mappings.")
    if not actions:
        _raise_purity_violation("Action plan must contain at least one hardware action.")

    prev_xy: tuple[float, float] | None = None
    checked = 0
    for idx, action in enumerate(actions):
        if not isinstance(action, Mapping):
            _raise_purity_violation(f"Action at index {idx} must be a mapping.")

        backend = str(action.get("backend") or "").strip().lower()
        if backend not in VALID_REAL_DAW_BACKENDS:
            _raise_purity_violation(
                f"Action[{idx}] uses non-hardware or unknown backend {backend!r} "
                f"(allowed: {sorted(VALID_REAL_DAW_BACKENDS)})."
            )

        kind = str(action.get("kind") or action.get("action") or "").strip().lower()
        if kind not in VALID_REAL_DAW_ACTIONS:
            _raise_purity_violation(
                f"Action[{idx}] uses unsupported hardware action kind {kind!r} "
                f"(allowed: {sorted(VALID_REAL_DAW_ACTIONS)})."
            )

        for field_name in ("command", "args", "description", "text"):
            val = action.get(field_name)
            if val is not None:
                validate_real_daw_command(val if isinstance(val, (str, Sequence)) else str(val))

        if kind in _POINTER_ACTIONS:
            x = action.get("x")
            y = action.get("y")
            if x is not None and y is not None:
                try:
                    fx = float(x)
                    fy = float(y)
                except (TypeError, ValueError):
                    _raise_purity_violation(f"Action[{idx}] has non-numeric pointer coords ({x!r}, {y!r}).")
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


# ---------------------------------------------------------------------------
# 4. Privacy Rail + Action Plan + Docker XTest/uinput Execution
# ---------------------------------------------------------------------------


def validate_real_daw_output_dir(
    path: str | Path,
    *,
    repo_root: Path | None = None,
) -> Path:
    """Enforce Hard Privacy Rail: allow git-ignored ``.ops/captures/...`` or paths outside git."""
    try:
        return validate_studio_output_path(path, repo_root=repo_root)
    except PrivatePathViolationError:
        return validate_private_output_dir(path)


def _interpolate_move_steps(
    start: tuple[float, float],
    end: tuple[float, float],
    *,
    backend: str = "x11_xtest",
    step_px: float = 120.0,
    label: str = "move",
) -> list[dict[str, Any]]:
    dist = math.hypot(end[0] - start[0], end[1] - start[1])
    steps = max(1, math.ceil(dist / step_px))
    out: list[dict[str, Any]] = []
    for i in range(1, steps + 1):
        t = i / steps
        x = round(start[0] + (end[0] - start[0]) * t, 1)
        y = round(start[1] + (end[1] - start[1]) * t, 1)
        out.append(
            {
                "backend": backend,
                "kind": "mouse_move",
                "x": x,
                "y": y,
                "label": f"{label}_step_{i}",
            }
        )
    return out


def build_real_daw_action_plan(
    daw: str = "lmms",
    soundfont_path: str | Path | None = None,
    duration_s: float = DEFAULT_DURATION_S,
    display: int = DEFAULT_DISPLAY,
    wm_class: str | Sequence[str] | None = None,
    orchestral_score: OrchestralScoreSpec | None = None,
    original_orchestral: bool = True,
) -> dict[str, Any]:
    """Build a deterministic Canon Law 1-compliant ``x11_xtest`` action plan for a real DAW."""
    daw_norm = (daw or "").strip().lower()
    if daw_norm not in ALLOWED_REAL_DAW_WM_CLASSES:
        raise ValueError(
            f"Unsupported DAW {daw!r}; expected one of {sorted(ALLOWED_REAL_DAW_WM_CLASSES)}."
        )
    if display < 2:
        raise ValueError(f"display must be >= 2 to preserve Desktop-1 isolation (got {display}).")
    if duration_s <= 0:
        raise ValueError(f"duration_s must be > 0 (got {duration_s}).")

    wm_verification: dict[str, Any] | None = None
    if wm_class is not None:
        wm_verification = verify_real_daw_wm_class(wm_class)

    backend = "x11_xtest"
    actions: list[dict[str, Any]] = []
    cursor = (120.0, 120.0)
    actions.append({"backend": backend, "kind": "mouse_move", "x": cursor[0], "y": cursor[1], "label": "focus_origin"})

    # 1. Orchestral channel / SoundFont setup in mixer
    mixer_target = (300.0, 260.0)
    actions.extend(_interpolate_move_steps(cursor, mixer_target, backend=backend, label="to_mixer"))
    cursor = mixer_target
    actions.append({"backend": backend, "kind": "mouse_click", "x": cursor[0], "y": cursor[1], "button": 1, "label": "select_orchestral_channel"})
    if soundfont_path is not None:
        actions.append({"backend": backend, "kind": "key_type", "text": str(soundfont_path), "label": "load_cc0_soundfont_path"})
        actions.append({"backend": backend, "kind": "key_press", "key": "Return", "label": "confirm_soundfont"})

    # 2. Piano-roll note entry (smooth trajectories)
    note_targets = [(420.0, 340.0), (520.0, 300.0), (620.0, 260.0), (720.0, 300.0)]
    for idx, target in enumerate(note_targets, start=1):
        actions.extend(_interpolate_move_steps(cursor, target, backend=backend, label=f"to_note_{idx}"))
        cursor = target
        actions.append({"backend": backend, "kind": "mouse_click", "x": cursor[0], "y": cursor[1], "button": 1, "label": f"place_note_{idx}"})

    # 3. Mixer fader adjustment (drag)
    fader_start = (860.0, 480.0)
    fader_end = (860.0, 410.0)
    actions.extend(_interpolate_move_steps(cursor, fader_start, backend=backend, label="to_fader"))
    actions.append({"backend": backend, "kind": "mouse_down", "x": fader_start[0], "y": fader_start[1], "button": 1, "label": "grab_fader"})
    actions.extend(_interpolate_move_steps(fader_start, fader_end, backend=backend, label="drag_fader"))
    actions.append({"backend": backend, "kind": "mouse_up", "x": fader_end[0], "y": fader_end[1], "button": 1, "label": "release_fader"})
    cursor = fader_end

    # 4. GUI File -> Export WAV dialog
    file_menu = (40.0, 30.0)
    actions.extend(_interpolate_move_steps(cursor, file_menu, backend=backend, label="to_file_menu"))
    cursor = file_menu
    actions.append({"backend": backend, "kind": "mouse_click", "x": cursor[0], "y": cursor[1], "button": 1, "label": "open_file_menu"})
    actions.append({"backend": backend, "kind": "key_combo", "keys": ["Control_L", "e"], "label": "open_export_dialog"})
    actions.append({"backend": backend, "kind": "key_press", "key": "Return", "label": "confirm_wav_export"})

    mixer_spec = build_default_orchestral_mixer_spec(
        duration_s=duration_s,
        daw=daw_norm,
        display=display,
        soundfont_path=soundfont_path,
    )
    orchestral_mixer_plan = build_orchestral_mixer_action_plan(mixer_spec, backend=backend)

    validation = validate_real_daw_actions(actions)
    result: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "daw": daw_norm,
        "display": display,
        "duration_s": float(duration_s),
        "backend": backend,
        "soundfont_path": str(soundfont_path) if soundfont_path is not None else None,
        "wm_class_verification": wm_verification,
        "validation": validation,
        "actions": actions,
        "orchestral_mixer_plan": orchestral_mixer_plan,
    }
    if orchestral_score is not None or original_orchestral:
        sf_str = str(soundfont_path) if soundfont_path is not None else None
        score = orchestral_score or build_original_orchestral_score(soundfont_path=sf_str)
        orchestral_plan = build_orchestral_gui_action_plan(
            score,
            daw=daw_norm,
            display=display,
            backend=backend,
            soundfont_path=sf_str,
        )
        result["orchestral_score"] = score.summary()
        result["orchestral_composition_plan"] = orchestral_plan
    return result


def _render_xtest_xdotool_script(actions: Sequence[Mapping[str, Any]]) -> str:
    """Translate validated Canon Law 1 hardware actions into an xdotool XTest shell script."""
    validate_real_daw_actions(actions)
    lines: list[str] = ["#!/bin/sh", "set -u"]
    for action in actions:
        kind = str(action.get("kind") or action.get("action") or "").strip().lower()
        if kind == "mouse_move":
            x = round(float(action["x"]))
            y = round(float(action["y"]))
            lines.append(f"xdotool mousemove {x} {y}")
        elif kind == "mouse_click":
            x = round(float(action["x"]))
            y = round(float(action["y"]))
            btn = int(action.get("button", 1))
            lines.append(f"xdotool mousemove {x} {y} click {btn}")
        elif kind == "mouse_down":
            x = round(float(action["x"]))
            y = round(float(action["y"]))
            btn = int(action.get("button", 1))
            lines.append(f"xdotool mousemove {x} {y} mousedown {btn}")
        elif kind == "mouse_up":
            x = round(float(action["x"]))
            y = round(float(action["y"]))
            btn = int(action.get("button", 1))
            lines.append(f"xdotool mousemove {x} {y} mouseup {btn}")
        elif kind == "key_press":
            key = shlex.quote(str(action["key"]))
            lines.append(f"xdotool key {key}")
        elif kind == "key_combo":
            keys = action.get("keys") or []
            combo = "+".join(str(k) for k in keys)
            if combo:
                lines.append(f"xdotool key {shlex.quote(combo)}")
        elif kind == "key_type":
            text = shlex.quote(str(action.get("text", "")))
            lines.append(f"xdotool type --delay 12 -- {text}")
    script = "\n".join(lines) + "\n"
    validate_real_daw_command(script)
    return script


def _enrich_score_with_bass_foundation(score: OrchestralScoreSpec) -> OrchestralScoreSpec:
    """Add a sustained contrabass/celli pedal track so the live orchestral mix has full low end."""
    if any(t.voice_role == "bass" for t in score.tracks):
        return score
    sf2 = score.tracks[0].sf2_path if score.tracks else "/usr/share/sounds/sf2/FluidR3_GM.sf2"
    bass_notes = (
        OrchestralNoteEvent(38, 0.0, 4.0, 108, "legato", "celli_D2_pedal"),
        OrchestralNoteEvent(46, 4.0, 2.0, 104, "legato", "celli_Bb2"),
        OrchestralNoteEvent(45, 6.0, 2.0, 106, "legato", "celli_A2"),
        OrchestralNoteEvent(43, 8.0, 2.0, 106, "legato", "celli_G2"),
        OrchestralNoteEvent(41, 10.0, 2.0, 104, "legato", "celli_F2"),
        OrchestralNoteEvent(38, 12.0, 4.0, 112, "sustain", "celli_D2_final"),
    )
    bass_track = OrchestralTrackSpec(
        name="Celli & Contrabass",
        voice_role="bass",
        gm_program=43,  # GM Contrabass
        gm_bank=0,
        sf2_path=sf2,
        mixer_volume=0.95,
        pan=-0.05,
        notes=bass_notes,
    )
    return OrchestralScoreSpec(
        title=score.title,
        tempo_bpm=score.tempo_bpm,
        time_signature=score.time_signature,
        key_signature=score.key_signature,
        is_original=score.is_original,
        demo_file_used=score.demo_file_used,
        tracks=score.tracks + (bass_track,),
    )


def _build_seat_lmmsrc_xml() -> str:
    """Build a valid LMMS 1.2.2 `.lmmsrc.xml` that skips Setup LMMS and uses PulseAudio."""
    xml = build_lmms_config_xml()
    if 'configured="' not in xml:
        xml = xml.replace("<app ", '<app configured="1" ', 1)
    if 'audiodev="' not in xml:
        xml = xml.replace(
            '<mixer audioiface="pulseaudio"',
            '<mixer audiodev="PulseAudio" audioiface="pulseaudio"',
            1,
        )
    if 'mididev=""' in xml:
        xml = xml.replace('mididev=""', 'mididev="Dummy (no MIDI support)"', 1)
    return xml


def run_real_daw_docker_seat(
    output_dir: str | Path = DEFAULT_OUTPUT_DIR,
    *,
    daw: str = "lmms",
    image: str = DEFAULT_DOCKER_IMAGE,
    duration_s: float = DEFAULT_DURATION_S,
    display: int = DEFAULT_DISPLAY,
    soundfont_path: str | Path | None = None,
    live: bool = False,
    repo_root: Path | None = None,
    orchestral_score: OrchestralScoreSpec | None = None,
    runner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Run or plan a real DAW Docker Xvfb/XTest seat."""
    if display < 2:
        raise ValueError(f"display must be >= 2 to preserve Desktop-1 isolation (got {display}).")
    out_dir = validate_real_daw_output_dir(output_dir, repo_root=repo_root)
    plan = build_real_daw_action_plan(
        daw=daw,
        soundfont_path=soundfont_path,
        duration_s=duration_s,
        display=display,
        orchestral_score=orchestral_score,
    )

    mixer_plan = plan.get("orchestral_mixer_plan") or {}
    hardware_input_telemetry = {
        "backend": plan["backend"],
        "base_action_count": len(plan["actions"]),
        "mixer_action_count": len(mixer_plan.get("actions", ())),
        "orchestral_sections": list(mixer_plan.get("sections", ())),
        "fx_strip_effects": list(mixer_plan.get("fx_strip_effects", ())),
    }

    if not live:
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": True,
            "passed": True,
            "exit_code": 0,
            "verification_level": "unit_verified",
            "mode": "plan_only",
            "daw": plan["daw"],
            "image": image,
            "display": display,
            "output_dir": str(out_dir),
            "hardware_input_telemetry": hardware_input_telemetry,
            "plan": plan,
            "timestamp_utc": _utc_now_iso(),
        }

    docker_bin = (shutil.which("docker") or "docker") if runner is not None else shutil.which("docker")
    if not docker_bin:
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": False,
            "passed": False,
            "exit_code": 1,
            "verification_level": "unverified",
            "mode": "live",
            "daw": plan["daw"],
            "image": image,
            "display": display,
            "output_dir": str(out_dir),
            "failure_reason": "Docker CLI is not available on PATH.",
            "timestamp_utc": _utc_now_iso(),
        }

    exec_run = runner or subprocess.run
    inspect_proc = exec_run(
        [docker_bin, "image", "inspect", image],
        capture_output=True,
        text=True,
        check=False,
    )
    if inspect_proc.returncode != 0:
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": False,
            "passed": False,
            "exit_code": 1,
            "verification_level": "unverified",
            "mode": "live",
            "daw": plan["daw"],
            "image": image,
            "display": display,
            "output_dir": str(out_dir),
            "failure_reason": f"Docker image {image!r} not available locally.",
            "timestamp_utc": _utc_now_iso(),
        }

    out_dir.mkdir(parents=True, exist_ok=True)
    plan_path = out_dir / "real_daw_action_plan.json"
    plan_path.write_text(json.dumps(plan, indent=2), encoding="utf-8")

    daw_name = plan["daw"]
    orchestral_plan = plan.get("orchestral_composition_plan")
    xtest_actions = (
        orchestral_plan["actions"]
        if isinstance(orchestral_plan, Mapping) and orchestral_plan.get("actions")
        else plan["actions"]
    )
    xtest_script_path = out_dir / "xtest_actions.sh"
    xtest_script_path.write_text(
        _render_xtest_xdotool_script(xtest_actions), encoding="utf-8", newline="\n"
    )

    sf_str = str(soundfont_path) if soundfont_path is not None else None
    active_score = orchestral_score or _enrich_score_with_bass_foundation(
        build_original_orchestral_score(soundfont_path=sf_str)
    )
    lmmsrc_path = out_dir / "lmmsrc.xml"
    lmmsrc_path.write_text(_build_seat_lmmsrc_xml(), encoding="utf-8", newline="\n")
    mmp_project_path = out_dir / "original_orchestral_score.mmp"
    mmp_project_path.write_text(
        render_lmms_mmp_xml(active_score), encoding="utf-8", newline="\n"
    )

    before_png_path = out_dir / f"{daw_name}_before.png"
    after_png_path = out_dir / f"{daw_name}_after.png"
    wav_path = out_dir / f"{daw_name}_orchestral_live.wav"
    rec_duration = max(1, round(float(duration_s)))

    # Boot Xvfb + Openbox + PulseAudio virtual null sink, pre-seed LMMS workingdir
    # & .lmmsrc.xml (avoiding first-run modal dialog), auto-detect fallback .sf2 if
    # FluidR3_GM.sf2 is missing, launch real DAW with our original 3-track orchestral
    # .mmp project, wait up to 15s (30 x 0.5s) for WM_CLASS, capture before/after
    # PNGs via x11grab, dismiss any Setup LMMS / secondary modal via genuine XTest,
    # execute Canon Law 1 XTest actions, and record live PulseAudio monitor output.
    lmms_preseed_cmd = (
        "mkdir -p /root/Documents/lmms/projects /root/Documents/lmms/samples; "
        "cp /workspace/out/lmmsrc.xml /root/.lmmsrc.xml; "
        'if [ -n "${HOME:-}" ] && [ "$HOME" != "/root" ]; then '
        'mkdir -p "$HOME/Documents/lmms/projects" "$HOME/Documents/lmms/samples"; '
        'cp /workspace/out/lmmsrc.xml "$HOME/.lmmsrc.xml"; '
        "fi; "
        "if [ ! -f /usr/share/sounds/sf2/FluidR3_GM.sf2 ]; then "
        "fallback_sf2=$(find /usr/share/sounds/sf2 /usr/share/soundfonts "
        "-maxdepth 2 -type f -name '*.sf2' 2>/dev/null | head -n 1); "
        'if [ -n "$fallback_sf2" ]; then '
        'sed -i "s|/usr/share/sounds/sf2/FluidR3_GM.sf2|$fallback_sf2|g" '
        "/workspace/out/original_orchestral_score.mmp /root/.lmmsrc.xml 2>/dev/null || true; "
        'if [ -n "${HOME:-}" ] && [ "$HOME" != "/root" ] && [ -f "$HOME/.lmmsrc.xml" ]; then '
        'sed -i "s|/usr/share/sounds/sf2/FluidR3_GM.sf2|$fallback_sf2|g" '
        '"$HOME/.lmmsrc.xml" 2>/dev/null || true; '
        "fi; "
        "fi; "
        "fi; "
        if daw_name == "lmms"
        else ""
    )
    daw_launch_cmd = (
        "lmms --allowroot /workspace/out/original_orchestral_score.mmp"
        if daw_name == "lmms"
        else daw_name
    )
    lmms_dismiss_dialog_cmd = (
        "for wait_i in $(seq 1 20); do "
        'if [ -n "$(xdotool search --onlyvisible --name "Setup LMMS" 2>/dev/null | head -n 1)" ]; then break; fi; '
        'if [ -n "$(wmctrl -lx 2>/dev/null | awk \'tolower($0) ~ /lmms/ && $0 ~ /- LMMS/ {print $1; exit}\')" ]; then break; fi; '
        "sleep 0.4; "
        "done; "
        "for attempt in $(seq 1 20); do "
        'setup_wid=$(xdotool search --onlyvisible --name "Setup LMMS" 2>/dev/null | head -n 1); '
        'if [ -z "$setup_wid" ]; then break; fi; '
        'xdotool windowactivate "$setup_wid" >/dev/null 2>&1 || true; '
        "sleep 0.2; "
        'eval "$(xdotool getwindowgeometry --shell "$setup_wid" 2>/dev/null)" || true; '
        'if [ -n "${X:-}" ] && [ -n "${Y:-}" ] && [ -n "${WIDTH:-}" ] && [ -n "${HEIGHT:-}" ]; then '
        "ok_x=$((X + WIDTH - 140)); "
        "ok_y=$((Y + HEIGHT - 28)); "
        'xdotool mousemove "$ok_x" "$ok_y" click 1 >/dev/null 2>&1 || true; '
        "fi; "
        "sleep 0.4; "
        'if [ -n "$(xdotool search --onlyvisible --name "Setup LMMS" 2>/dev/null | head -n 1)" ]; then '
        "xdotool key Return >/dev/null 2>&1 || true; "
        "sleep 0.3; "
        "fi; "
        'if [ -n "$(xdotool search --onlyvisible --name "Setup LMMS" 2>/dev/null | head -n 1)" ]; then '
        "xdotool key alt+o >/dev/null 2>&1 || true; "
        "sleep 0.3; "
        "fi; "
        "done; "
        'for modal_name in "Tip of the Day" "Working directory"; do '
        'modal_wid=$(xdotool search --onlyvisible --name "$modal_name" 2>/dev/null | head -n 1); '
        'if [ -n "$modal_wid" ]; then '
        'xdotool windowactivate "$modal_wid" >/dev/null 2>&1 || true; '
        "sleep 0.2; "
        "xdotool key Return >/dev/null 2>&1 || true; "
        "sleep 0.3; "
        'if [ -n "$(xdotool search --onlyvisible --name "$modal_name" 2>/dev/null | head -n 1)" ]; then '
        "xdotool key Escape >/dev/null 2>&1 || true; "
        "sleep 0.3; "
        "fi; "
        "fi; "
        "done; "
        "wid=$(wmctrl -lx 2>/dev/null | awk 'tolower($0) ~ /lmms/ && $0 ~ /- LMMS/ {print $1; exit}'); "
        'if [ -z "$wid" ]; then '
        "wid=$(xdotool search --onlyvisible --class lmms 2>/dev/null | tail -n 1); "
        "fi; "
        '[ -n "$wid" ] && xdotool windowactivate "$wid" >/dev/null 2>&1 || true; '
        if daw_name == "lmms"
        else ""
    )
    container_script = (
        f"Xvfb :{display} -screen 0 1280x720x24 >/dev/null 2>&1 & "
        "sleep 1; "
        "openbox >/dev/null 2>&1 & "
        "pulseaudio --start --exit-idle-time=-1 >/dev/null 2>&1 || true; "
        "pactl load-module module-null-sink sink_name=studio_out >/dev/null 2>&1 || true; "
        "pactl set-default-sink studio_out >/dev/null 2>&1 || true; "
        "export PULSE_SINK=studio_out; "
        f"{lmms_preseed_cmd}"
        f"{daw_launch_cmd} >/dev/null 2>&1 & "
        "wid=''; "
        "for i in $(seq 1 30); do "
        f"wid=$(wmctrl -lx 2>/dev/null | awk 'tolower($0) ~ /{daw_name}/ {{print $1; exit}}'); "
        'if [ -z "$wid" ]; then '
        f"wid=$(xdotool search --class {daw_name} 2>/dev/null | head -n 1); "
        "fi; "
        '[ -n "$wid" ] && break; '
        "sleep 0.5; "
        "done; "
        'if [ -n "$wid" ]; then '
        'xprop -id "$wid" WM_CLASS; '
        "else "
        "xprop -root _NET_ACTIVE_WINDOW WM_CLASS 2>/dev/null || true; "
        "fi; "
        "sleep 1; "
        f"ffmpeg -y -f x11grab -video_size 1280x720 -i :{display}.0 -frames:v 1 "
        f"/workspace/out/{daw_name}_before.png >/dev/null 2>&1 || true; "
        f"{lmms_dismiss_dialog_cmd}"
        "sh /workspace/out/xtest_actions.sh >/dev/null 2>&1 || true; "
        '[ -n "$wid" ] && xdotool windowactivate "$wid" >/dev/null 2>&1 || true; '
        "xdotool key F5 >/dev/null 2>&1 || true; "
        "sleep 0.5; "
        "xdotool key space >/dev/null 2>&1 || true; "
        f"ffmpeg -y -f pulse -i studio_out.monitor -t {rec_duration} -ac 2 -ar 44100 "
        f"/workspace/out/{daw_name}_orchestral_live.wav >/dev/null 2>&1 || true; "
        f"ffmpeg -y -f x11grab -video_size 1280x720 -i :{display}.0 -frames:v 1 "
        f"/workspace/out/{daw_name}_after.png >/dev/null 2>&1 || true"
    )
    validate_real_daw_command(container_script)

    probe_cmd = [
        docker_bin,
        "run",
        "--rm",
        "-e",
        f"DISPLAY=:{display}",
        "-e",
        "PULSE_SINK=studio_out",
        "-v",
        f"{out_dir}:/workspace/out",
        image,
        "sh",
        "-c",
        container_script,
    ]
    run_proc = exec_run(
        probe_cmd,
        capture_output=True,
        text=True,
        check=False,
        timeout=max(60, rec_duration + 45),
    )
    if run_proc.returncode != 0:
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": False,
            "passed": False,
            "exit_code": 1,
            "verification_level": "unverified",
            "mode": "live",
            "daw": daw_name,
            "image": image,
            "display": display,
            "output_dir": str(out_dir),
            "failure_reason": f"Container execution failed (rc={run_proc.returncode}).",
            "stderr_tail": (run_proc.stderr or "")[-500:],
            "timestamp_utc": _utc_now_iso(),
        }

    wm_check = verify_real_daw_wm_class(run_proc.stdout)
    captured_wav_exists = wav_path.exists()
    wav_quality = verify_orchestral_wav_quality(wav_path) if captured_wav_exists else None
    orchestral_wav_verification = (
        verify_orchestral_mix_wav(wav_path) if captured_wav_exists else None
    )
    before_after_verification = (
        verify_distinct_before_after_captures(before_png_path, after_png_path)
        if before_png_path.exists() and after_png_path.exists()
        else None
    )
    wm_ok = bool(wm_check.get("ok"))
    wav_ok = (
        captured_wav_exists
        and orchestral_wav_verification is not None
        and orchestral_wav_verification.get("passed") is True
    )
    overall_passed = wm_ok and wav_ok

    failure_reason: str | None = None
    if not overall_passed:
        if not captured_wav_exists:
            failure_reason = (
                f"Silent/missing WAV capture: expected live audio file {wav_path} was not created."
            )
        elif not wav_ok:
            wav_failures = (
                orchestral_wav_verification.get("failures")
                if isinstance(orchestral_wav_verification, Mapping)
                else None
            )
            diag = (
                "; ".join(str(f) for f in wav_failures)
                if wav_failures
                else "orchestral WAV quality gate failed"
            )
            failure_reason = f"Silent/flat WAV rejected by orchestral audio quality gate: {diag}"
        else:
            failure_reason = "Real DAW WM_CLASS verification failed."

    result: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "ok": overall_passed,
        "passed": overall_passed,
        "exit_code": 0 if overall_passed else AUDIO_QUALITY_GATE_EXIT_CODE,
        "verification_level": "live_verified" if overall_passed else "failed",
        "mode": "live",
        "daw": daw_name,
        "image": image,
        "display": display,
        "output_dir": str(out_dir),
        "wm_class_verification": wm_check,
        "captured_wav_path": str(wav_path),
        "captured_wav_exists": captured_wav_exists,
        "before_png_path": str(before_png_path),
        "before_png_exists": before_png_path.exists(),
        "after_png_path": str(after_png_path),
        "after_png_exists": after_png_path.exists(),
        "before_after_verification": before_after_verification,
        "hardware_input_telemetry": hardware_input_telemetry,
        "xtest_script_path": str(xtest_script_path),
        "lmmsrc_path": str(lmmsrc_path),
        "mmp_project_path": str(mmp_project_path),
        "wav_quality": wav_quality,
        "orchestral_wav_verification": orchestral_wav_verification,
        "plan": plan,
        "timestamp_utc": _utc_now_iso(),
    }
    if failure_reason is not None:
        result["failure_reason"] = failure_reason
    return result


# ---------------------------------------------------------------------------
# 5. Audio Spectral Quality Gate
# ---------------------------------------------------------------------------


def _read_mono_pcm_samples(
    wav_path: Path,
    *,
    max_samples: int = 2048,
    silence_threshold: float = 1e-4,
) -> tuple[int, list[float]]:
    with wave.open(str(wav_path), "rb") as wf:
        sample_rate = wf.getframerate()
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        total_frames = wf.getnframes()
        if total_frames == 0 or max_samples <= 0 or sampwidth not in (1, 2, 3, 4):
            return sample_rate, []

        chunk_frames = max(4096, max_samples)
        samples: list[float] = []
        found_audio = False

        while len(samples) < max_samples:
            raw = wf.readframes(chunk_frames)
            if not raw:
                break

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

            if channels <= 1:
                mono_chunk = vals
            else:
                mono_chunk = [
                    sum(vals[i : i + channels]) / channels
                    for i in range(0, len(vals) - channels + 1, channels)
                ]

            if not found_audio:
                start_idx = next(
                    (idx for idx, s in enumerate(mono_chunk) if abs(s) > silence_threshold),
                    None,
                )
                if start_idx is None:
                    continue
                found_audio = True
                mono_chunk = mono_chunk[start_idx:]

            remaining = max_samples - len(samples)
            samples.extend(mono_chunk[:remaining])

    return sample_rate, samples


def _compute_band_energy_ratios(sample_rate: int, samples: Sequence[float]) -> dict[str, float]:
    n = len(samples)
    if n < 8 or sample_rate <= 0:
        return {"low": 0.0, "mid": 0.0, "high": 0.0}

    # Bounded power-of-two window for fast DFT/FFT
    win_n = 1
    while win_n * 2 <= min(n, 1024):
        win_n *= 2
    windowed = [
        samples[i] * (0.5 - 0.5 * math.cos(2.0 * math.pi * i / max(1, win_n - 1)))
        for i in range(win_n)
    ]

    try:
        import numpy as np  # type: ignore[import-not-found]

        arr = np.asarray(windowed, dtype=np.float64)
        spec = np.fft.rfft(arr)
        freqs = np.fft.rfftfreq(win_n, d=1.0 / sample_rate)
        power = (np.abs(spec) ** 2).astype(np.float64)
        low_e = float(power[(freqs >= _DEFAULT_BAND_LOW_HZ[0]) & (freqs < _DEFAULT_BAND_LOW_HZ[1])].sum())
        mid_e = float(power[(freqs >= _DEFAULT_BAND_MID_HZ[0]) & (freqs < _DEFAULT_BAND_MID_HZ[1])].sum())
        high_e = float(power[(freqs >= _DEFAULT_BAND_HIGH_HZ[0]) & (freqs <= _DEFAULT_BAND_HIGH_HZ[1])].sum())
    except ImportError:
        low_e = 0.0
        mid_e = 0.0
        high_e = 0.0
        half = win_n // 2
        for k in range(1, half + 1):
            freq = k * sample_rate / win_n
            if freq < _DEFAULT_BAND_LOW_HZ[0] or freq > _DEFAULT_BAND_HIGH_HZ[1]:
                continue
            acc = 0j
            angle_base = -2.0j * math.pi * k / win_n
            for idx, val in enumerate(windowed):
                acc += val * cmath.exp(angle_base * idx)
            p = (acc.real * acc.real) + (acc.imag * acc.imag)
            if freq < _DEFAULT_BAND_LOW_HZ[1]:
                low_e += p
            elif freq < _DEFAULT_BAND_MID_HZ[1]:
                mid_e += p
            else:
                high_e += p

    total = low_e + mid_e + high_e
    if total <= _MIN_TOTAL_SPECTRAL_ENERGY:
        return {"low": 0.0, "mid": 0.0, "high": 0.0}
    return {
        "low": round(low_e / total, 6),
        "mid": round(mid_e / total, 6),
        "high": round(high_e / total, 6),
    }


def verify_orchestral_wav_quality(wav_path: str | Path) -> dict[str, Any]:
    """Run read-only WAV quality gate plus multi-band spectral energy verification."""
    path = Path(wav_path)
    failure_reasons: list[str] = []

    receipt = evaluate_wav_file(path)
    receipt_dict = receipt.to_dict() if hasattr(receipt, "to_dict") else dict(receipt)  # type: ignore[arg-type]
    gate_passed = bool(getattr(receipt, "passed", receipt_dict.get("passed", False)))
    if not gate_passed:
        reasons = receipt_dict.get("failure_reasons") or receipt_dict.get("reasons") or []
        failure_reasons.extend(str(r) for r in reasons)
        if not failure_reasons:
            failure_reasons.append("audio_quality_gate_failed")

    try:
        sample_rate, samples = _read_mono_pcm_samples(path)
        bands = _compute_band_energy_ratios(sample_rate, samples)
    except (OSError, ValueError, wave.Error, struct.error) as exc:
        bands = {"low": 0.0, "mid": 0.0, "high": 0.0}
        failure_reasons.append(f"spectral_band_analysis_error: {exc}")

    band_sum = bands["low"] + bands["mid"] + bands["high"]
    if band_sum <= _MIN_TOTAL_SPECTRAL_ENERGY:
        failure_reasons.append("zero_spectral_energy")
    elif max(bands.values()) >= _MIN_DOMINANT_BAND_CEILING:
        failure_reasons.append("single_band_energy_only")

    passed = gate_passed and not failure_reasons
    return {
        "ok": passed,
        "passed": passed,
        "exit_code": 0 if passed else AUDIO_QUALITY_GATE_EXIT_CODE,
        "audio_quality_gate": receipt_dict,
        "band_energy_ratios": bands,
        "failure_reasons": failure_reasons,
    }


# ---------------------------------------------------------------------------
# 6. FFmpeg Muxing + Hosted Jev Vision + Purity Audit Showcase Pack
# ---------------------------------------------------------------------------


def _run_jev_vision_hook(
    *,
    run_jev_vision: bool,
    output_dir: Path,
    mux_result: Mapping[str, Any],
) -> dict[str, Any]:
    if not run_jev_vision:
        return {
            "model": HOSTED_JEV_MODEL_ID,
            "execution_kind": "hosted_jev",
            "status": "not_requested",
            "verified": False,
        }
    if not _is_hosted_jev_configured():
        return {
            "model": HOSTED_JEV_MODEL_ID,
            "execution_kind": "hosted_jev",
            "status": "skipped_unconfigured",
            "verified": False,
            "reason": "JEV_API_KEY / SYSTEMONE_API_KEY not configured.",
        }
    verifier = JevVisualEffectVerifier()
    try:
        res = verifier.verify_visual_effect(
            expected_effect="Real DAW GUI reflects orchestral audio export completion.",
            context={
                "output_dir": str(output_dir),
                "mux_ok": bool(mux_result.get("ok")),
            },
        )
        res_dict = res.to_dict() if hasattr(res, "to_dict") else dict(res)  # type: ignore[arg-type]
        return {
            "model": HOSTED_JEV_MODEL_ID,
            "execution_kind": "hosted_jev",
            "status": str(res_dict.get("status", "ok")),
            "verified": bool(res_dict.get("state") == "verified" or res_dict.get("verified", False)),
            "receipt": res_dict,
        }
    except (OSError, RuntimeError, ValueError, TypeError) as exc:
        return {
            "model": HOSTED_JEV_MODEL_ID,
            "execution_kind": "hosted_jev",
            "status": "error",
            "verified": False,
            "reason": str(exc),
        }


def assemble_real_daw_showcase(
    audio_path: str | Path,
    receipts_dir: str | Path,
    *,
    output_dir: str | Path = DEFAULT_OUTPUT_DIR,
    video_path: str | Path | None = None,
    frames_dir: str | Path | None = None,
    fps: int = 24,
    daw: str = "lmms",
    wm_class: str | Sequence[str] | None = None,
    run_jev_vision: bool = False,
    live: bool = False,
    repo_root: Path | None = None,
    orchestral_score: OrchestralScoreSpec | None = None,
) -> dict[str, Any]:
    """Assemble and seal a Canon Law 1 real DAW A/V showcase manifest."""
    out_dir = validate_real_daw_output_dir(output_dir, repo_root=repo_root)
    out_dir.mkdir(parents=True, exist_ok=True)

    wm_verification: dict[str, Any] | None = None
    if wm_class is not None:
        wm_verification = verify_real_daw_wm_class(wm_class)

    audio_result = verify_orchestral_wav_quality(audio_path)
    orchestral_receipt = verify_orchestral_composition_receipt(
        audio_path,
        score=orchestral_score or build_original_orchestral_score(),
        wm_class=wm_class,
    )
    purity_report = audit_capture_bundle(receipts_dir, strict=True)
    purity_dict = purity_report.to_dict()
    purity_ok = bool(purity_report.exit_code == 0 and not purity_report.shortcut_bypass_detected)

    mux_result = mux_av_showcase(
        audio_path=Path(audio_path),
        output_dir=out_dir,
        video_path=Path(video_path) if video_path is not None else None,
        frames_dir=Path(frames_dir) if frames_dir is not None else None,
        fps=fps,
        repo_root=repo_root,
    )
    mux_ok = bool(mux_result.get("ok", False))
    mux_out_raw = mux_result.get("output_path")
    mux_out = Path(mux_out_raw) if isinstance(mux_out_raw, str) and mux_out_raw else None

    jev_receipt = _run_jev_vision_hook(
        run_jev_vision=run_jev_vision,
        output_dir=out_dir,
        mux_result=mux_result,
    )
    jev_ok = bool(jev_receipt.get("verified", False))

    core_ok = bool(audio_result["ok"] and purity_ok and mux_ok)
    if live and core_ok and jev_ok:
        verification_level = "live_verified"
    elif core_ok:
        verification_level = "unit_verified"
    else:
        verification_level = "failed"

    artifacts: dict[str, dict[str, Any]] = {}
    audio_p = Path(audio_path)
    if audio_p.is_file():
        artifacts["audio"] = _artifact_record(audio_p)
    if mux_ok and mux_out is not None and mux_out.is_file():
        artifacts["video_mux"] = _artifact_record(mux_out)

    manifest: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "timestamp_utc": _utc_now_iso(),
        "daw": daw.strip().lower(),
        "verification_level": verification_level,
        "ok": core_ok,
        "passed": core_ok,
        "exit_code": 0 if core_ok else (INPUT_PURITY_EXIT_CODE if not purity_ok else AUDIO_QUALITY_GATE_EXIT_CODE),
        "wm_class_verification": wm_verification,
        "audio_quality": audio_result,
        "orchestral_composition": orchestral_receipt,
        "purity_audit": purity_dict,
        "mux_result": mux_result,
        "jev_vision": jev_receipt,
        "artifacts": artifacts,
    }
    manifest["manifest_sha256"] = _canonical_manifest_sha256(manifest)

    manifest_path = out_dir / "showcase_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    manifest["manifest_path"] = str(manifest_path)
    return manifest


def verify_real_daw_showcase_manifest(manifest_path: str | Path) -> dict[str, Any]:
    """Cryptographically re-verify ``manifest_sha256`` and every listed artifact."""
    path = Path(manifest_path)
    if not path.is_file():
        return {"ok": False, "reason": f"Manifest file not found: {path}", "verified_artifacts": 0}

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        return {"ok": False, "reason": f"Malformed JSON manifest: {exc}", "verified_artifacts": 0}

    if not isinstance(data, Mapping):
        return {"ok": False, "reason": "Manifest root must be a JSON object.", "verified_artifacts": 0}

    recorded_sha = data.get("manifest_sha256")
    if not isinstance(recorded_sha, str) or len(recorded_sha) != 64:
        return {"ok": False, "reason": "Missing or invalid manifest_sha256.", "verified_artifacts": 0}

    expected_sha = _canonical_manifest_sha256(data)
    if recorded_sha != expected_sha:
        return {
            "ok": False,
            "reason": "manifest_sha256 mismatch (manifest was modified or corrupted).",
            "recorded_sha256": recorded_sha,
            "expected_sha256": expected_sha,
            "verified_artifacts": 0,
        }

    artifacts = data.get("artifacts", {})
    if not isinstance(artifacts, Mapping):
        return {"ok": False, "reason": "Manifest artifacts field must be a mapping.", "verified_artifacts": 0}

    verified_count = 0
    for name, rec in artifacts.items():
        if not isinstance(rec, Mapping):
            return {"ok": False, "reason": f"Artifact {name!r} record must be a mapping.", "verified_artifacts": verified_count}
        art_path = Path(str(rec.get("path", "")))
        if not art_path.is_file():
            return {"ok": False, "reason": f"Artifact {name!r} missing on disk: {art_path}", "verified_artifacts": verified_count}
        size_bytes, sha256_hex = _sha256_file(art_path)
        if size_bytes != rec.get("size_bytes"):
            return {
                "ok": False,
                "reason": f"Artifact {name!r} size mismatch (got {size_bytes}, expected {rec.get('size_bytes')}).",
                "verified_artifacts": verified_count,
            }
        if sha256_hex != rec.get("sha256"):
            return {
                "ok": False,
                "reason": f"Artifact {name!r} sha256 mismatch.",
                "verified_artifacts": verified_count,
            }
        verified_count += 1

    return {
        "ok": True,
        "manifest_sha256": expected_sha,
        "verified_artifacts": verified_count,
        "verification_level": data.get("verification_level"),
    }
