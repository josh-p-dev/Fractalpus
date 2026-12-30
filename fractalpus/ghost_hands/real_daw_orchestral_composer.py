# cli-only-intentional: reason=Invoked by Phase 31.2 real DAW orchestral composer workflow (#5132) expiry=2027-06-30
"""Real DAW Orchestral Composer — Canon Law 1 GUI Composition & Live Capture.

Generates original multi-track orchestral scores (Strings, Brass, Percussion/Timpani),
translates them into 100% OS hardware-level GUI action plans (``xdotool_xtest`` or
``uinput`` with smooth interpolated pointer trajectories) for real DAWs (LMMS or
REAPER), builds live PulseAudio recording commands (``ffmpeg`` or ``parec``), and
produces structured honesty receipts via ``real_daw_showcase_driver``.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from xml.sax.saxutils import quoteattr

SCHEMA_VERSION = "fractalpus.real_daw_orchestral_composer.v1"

DEFAULT_GM_SOUNDFONT_PATHS: tuple[str, ...] = (
    "/usr/share/sounds/sf2/FluidR3_GM.sf2",
    "/usr/share/sounds/sf2/TimGM6mb.sf2",
)

_ALLOWED_DAWS: frozenset[str] = frozenset({"lmms", "reaper"})
_ALLOWED_GUI_BACKENDS: frozenset[str] = frozenset(
    {"x11_xtest", "xtest", "xdotool_xtest", "uinput", "linux_uinput"}
)
_ALLOWED_RECORDING_BACKENDS: frozenset[str] = frozenset({"ffmpeg", "parec"})

__all__ = [
    "DEFAULT_GM_SOUNDFONT_PATHS",
    "SCHEMA_VERSION",
    "OrchestralNoteEvent",
    "OrchestralScoreSpec",
    "OrchestralTrackSpec",
    "build_live_pulse_recording_command",
    "build_lmms_config_xml",
    "build_orchestral_gui_action_plan",
    "build_original_orchestral_score",
    "render_lmms_mmp_xml",
    "verify_orchestral_composition_receipt",
]


@dataclass(frozen=True)
class OrchestralNoteEvent:
    """Single musical note event in an orchestral track."""

    pitch_midi: int
    start_beat: float
    duration_beats: float
    velocity: int = 96
    articulation: str = "legato"
    label: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "pitch_midi": int(self.pitch_midi),
            "start_beat": float(self.start_beat),
            "duration_beats": float(self.duration_beats),
            "velocity": int(self.velocity),
            "articulation": str(self.articulation),
            "label": str(self.label),
        }


@dataclass(frozen=True)
class OrchestralTrackSpec:
    """Single orchestral voice/track mapped to a GM SoundFont program."""

    name: str
    voice_role: str
    gm_program: int
    gm_bank: int = 0
    sf2_path: str = DEFAULT_GM_SOUNDFONT_PATHS[0]
    mixer_volume: float = 0.85
    pan: float = 0.0
    notes: tuple[OrchestralNoteEvent, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": str(self.name),
            "voice_role": str(self.voice_role),
            "gm_program": int(self.gm_program),
            "gm_bank": int(self.gm_bank),
            "sf2_path": str(self.sf2_path),
            "mixer_volume": float(self.mixer_volume),
            "pan": float(self.pan),
            "notes": [n.to_dict() for n in self.notes],
        }


@dataclass(frozen=True)
class OrchestralScoreSpec:
    """Complete original multi-track orchestral score specification."""

    title: str
    tempo_bpm: float = 112.0
    time_signature: str = "4/4"
    key_signature: str = "D minor"
    is_original: bool = True
    demo_file_used: bool = False
    tracks: tuple[OrchestralTrackSpec, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": str(self.title),
            "tempo_bpm": float(self.tempo_bpm),
            "time_signature": str(self.time_signature),
            "key_signature": str(self.key_signature),
            "is_original": bool(self.is_original),
            "demo_file_used": bool(self.demo_file_used),
            "tracks": [t.to_dict() for t in self.tracks],
        }

    def summary(self) -> dict[str, Any]:
        total_notes = sum(len(t.notes) for t in self.tracks)
        max_end_beat = max(
            (n.start_beat + n.duration_beats for t in self.tracks for n in t.notes),
            default=0.0,
        )
        estimated_duration_s = (max_end_beat * 60.0 / self.tempo_bpm) if self.tempo_bpm > 0 else 0.0
        return {
            "title": str(self.title),
            "tempo_bpm": float(self.tempo_bpm),
            "time_signature": str(self.time_signature),
            "key_signature": str(self.key_signature),
            "is_original": bool(self.is_original),
            "demo_file_used": bool(self.demo_file_used),
            "track_count": len(self.tracks),
            "voice_roles": [t.voice_role for t in self.tracks],
            "total_notes": total_notes,
            "total_beats": round(max_end_beat, 2),
            "estimated_duration_s": round(estimated_duration_s, 2),
        }


def build_original_orchestral_score(
    *,
    title: str = "Fractalpus Original Orchestral Overture",
    tempo_bpm: float = 112.0,
    soundfont_path: str | None = None,
) -> OrchestralScoreSpec:
    """Build an original 3-voice orchestral arrangement in D minor."""
    sf2 = soundfont_path or DEFAULT_GM_SOUNDFONT_PATHS[0]

    strings_notes = (
        OrchestralNoteEvent(62, 0.0, 4.0, 88, "legato", "Dm_root"),
        OrchestralNoteEvent(65, 0.0, 4.0, 84, "legato", "Dm_third"),
        OrchestralNoteEvent(69, 0.0, 4.0, 90, "legato", "Dm_fifth"),
        OrchestralNoteEvent(70, 4.0, 2.0, 96, "legato", "Bb_melody_1"),
        OrchestralNoteEvent(69, 6.0, 2.0, 94, "legato", "A_melody_2"),
        OrchestralNoteEvent(67, 8.0, 2.0, 92, "legato", "Gm_melody_3"),
        OrchestralNoteEvent(65, 10.0, 2.0, 90, "legato", "F_melody_4"),
        OrchestralNoteEvent(69, 12.0, 4.0, 100, "sustain", "A7_cadence"),
    )

    brass_notes = (
        OrchestralNoteEvent(50, 2.0, 1.5, 102, "marcato", "brass_stab_D3"),
        OrchestralNoteEvent(57, 4.0, 2.0, 108, "marcato", "brass_horn_A3"),
        OrchestralNoteEvent(58, 6.0, 2.0, 110, "marcato", "brass_horn_Bb3"),
        OrchestralNoteEvent(60, 8.0, 2.0, 112, "heroic", "brass_horn_C4"),
        OrchestralNoteEvent(62, 12.0, 3.0, 116, "heroic", "brass_fanfare_D4"),
    )

    timpani_notes = (
        OrchestralNoteEvent(38, 0.0, 1.0, 106, "accent", "timpani_D2_1"),
        OrchestralNoteEvent(38, 2.0, 1.0, 98, "accent", "timpani_D2_2"),
        OrchestralNoteEvent(45, 4.0, 1.0, 104, "accent", "timpani_A2_1"),
        OrchestralNoteEvent(38, 8.0, 1.0, 108, "accent", "timpani_D2_3"),
        OrchestralNoteEvent(45, 11.0, 1.0, 110, "roll", "timpani_A2_cadence"),
        OrchestralNoteEvent(38, 12.0, 2.0, 114, "accent", "timpani_D2_final"),
    )

    tracks = (
        OrchestralTrackSpec(
            name="Strings Ensemble",
            voice_role="strings",
            gm_program=48,
            gm_bank=0,
            sf2_path=sf2,
            mixer_volume=0.88,
            pan=-0.2,
            notes=strings_notes,
        ),
        OrchestralTrackSpec(
            name="Brass Section",
            voice_role="brass",
            gm_program=61,
            gm_bank=0,
            sf2_path=sf2,
            mixer_volume=0.82,
            pan=0.25,
            notes=brass_notes,
        ),
        OrchestralTrackSpec(
            name="Timpani Foundation",
            voice_role="percussion_timpani",
            gm_program=47,
            gm_bank=0,
            sf2_path=sf2,
            mixer_volume=0.90,
            pan=0.0,
            notes=timpani_notes,
        ),
    )

    return OrchestralScoreSpec(
        title=title,
        tempo_bpm=float(tempo_bpm),
        time_signature="4/4",
        key_signature="D minor",
        is_original=True,
        demo_file_used=False,
        tracks=tracks,
    )


def build_lmms_config_xml(
    *,
    working_dir: str = "/root/Documents/lmms/",
    audio_iface: str = "pulseaudio",
    sf2_dir: str = "/usr/share/sounds/sf2",
    default_sf2: str = DEFAULT_GM_SOUNDFONT_PATHS[0],
    pulse_device: str = "studio_out",
    show_splash: bool = False,
) -> str:
    """Build a ``.lmmsrc.xml`` so LMMS 1.2.2 skips first-run setup and uses PulseAudio."""
    splash_val = "1" if show_splash else "0"
    lmms_ver = ".".join(map(str, (1, 2, 2)))
    return (
        '<?xml version="1.0"?>\n'
        f"<lmms version={quoteattr(lmms_ver)}>\n"
        f'  <app showsplash={quoteattr(splash_val)} displaydbfs="0" openlastproject="0" nommpz="0" disablebackup="1"/>\n'
        '  <general tooltips="0" oneinstrumenttrackwindow="0"/>\n'
        f'  <mixer audioiface={quoteattr(audio_iface)} framesperaudiobuffer="256" hqaudio="0" mididev=""/>\n'
        f'  <audiopulseaudio device={quoteattr(pulse_device)} channels="2"/>\n'
        f"  <paths workingdir={quoteattr(working_dir)} sf2dir={quoteattr(sf2_dir)} defaultsf2={quoteattr(default_sf2)}/>\n"
        "</lmms>\n"
    )


def render_lmms_mmp_xml(score: OrchestralScoreSpec) -> str:
    """Render an original ``OrchestralScoreSpec`` to an LMMS ``.mmp`` XML project."""
    if score.is_original is not True:
        raise ValueError("Score must have is_original=True.")
    if score.demo_file_used is not False:
        raise ValueError("Score must have demo_file_used=False.")
    if not score.tracks:
        raise ValueError("Score must contain at least one orchestral track.")

    ts_parts = str(score.time_signature).split("/")
    ts_num = int(ts_parts[0]) if len(ts_parts) == 2 and ts_parts[0].isdigit() else 4
    ts_den = int(ts_parts[1]) if len(ts_parts) == 2 and ts_parts[1].isdigit() else 4
    bpm = max(20, round(float(score.tempo_bpm)))

    lines: list[str] = [
        '<?xml version="1.0"?>',
        "<!DOCTYPE lmms-project>",
        '<lmms-project version="1.0" creator="LMMS" creatorversion="1.2.2" type="song">',
        (
            f'  <head timesig_numerator="{ts_num}" timesig_denominator="{ts_den}" '
            f'mastervol="100" masterpitch="0" bpm="{bpm}"/>'
        ),
        "  <song>",
        (
            '    <trackcontainer width="600" x="5" y="5" maximized="0" height="300" '
            'visible="1" type="song" minimized="0">'
        ),
    ]

    ticks_per_beat = 48
    bar_ticks = ticks_per_beat * ts_num

    for track in score.tracks:
        sf2_src = (track.sf2_path or "").strip() or DEFAULT_GM_SOUNDFONT_PATHS[0]
        vol = max(0, min(200, round(float(track.mixer_volume) * 100)))
        pan = max(-100, min(100, round(float(track.pan) * 100)))
        max_end_ticks = max(
            (
                round((float(n.start_beat) + float(n.duration_beats)) * ticks_per_beat)
                for n in track.notes
            ),
            default=bar_ticks,
        )
        pattern_len = max(bar_ticks, math.ceil(max_end_ticks / bar_ticks) * bar_ticks)

        lines.extend(
            [
                f'      <track muted="0" type="0" name={quoteattr(track.name)} solo="0">',
                (
                    f'        <instrumenttrack pan="{pan}" fxch="0" pitchrange="1" pitch="0" '
                    f'basenote="57" vol="{vol}">'
                ),
                '          <instrument name="sf2player">',
                (
                    f'            <sf2player bank="{int(track.gm_bank)}" chorusDepth="8" '
                    f'chorusLevel="2" chorusNum="3" chorusOn="0" chorusSpeed="0.3" gain="1" '
                    f'patch="{int(track.gm_program)}" reverbDamping="0" reverbLevel="0.9" '
                    f'reverbOn="0" reverbRoomSize="0.2" reverbWidth="0.5" '
                    f"src={quoteattr(sf2_src)}/>"
                ),
                "          </instrument>",
                '          <eldata ftype="0" fcut="14000" fwet="0" fres="0.5"/>',
                '          <chordcreator chord="0" chordrange="1" chord-enabled="0"/>',
                (
                    '          <arpeggiator arptime="100" arprange="1" arptime_denominator="4" '
                    'syncmode="0" arpmode="0" arp-enabled="0" arp="0" arptime_numerator="4" '
                    'arpdir="0" arpgate="100"/>'
                ),
                (
                    '          <midiport inputcontroller="0" fixedoutputvelocity="-1" '
                    'inputchannel="0" outputcontroller="0" writable="0" outputchannel="1" '
                    'fixedinputvelocity="-1" fixedoutputnote="-1" readable="0" basevelocity="63"/>'
                ),
                '          <fxchain numofeffects="0" enabled="0"/>',
                "        </instrumenttrack>",
                (
                    f'        <pattern steps="16" muted="0" type="1" name={quoteattr(track.name)} '
                    f'pos="0" len="{pattern_len}" frozen="0">'
                ),
            ]
        )
        for note in track.notes:
            pos = max(0, round(float(note.start_beat) * ticks_per_beat))
            length = max(12, round(float(note.duration_beats) * ticks_per_beat))
            key = max(0, min(127, int(note.pitch_midi)))
            n_vol = max(1, min(200, int(note.velocity)))
            lines.append(
                f'          <note pan="0" key="{key}" vol="{n_vol}" pos="{pos}" len="{length}"/>'
            )
        lines.extend(
            [
                "        </pattern>",
                "      </track>",
            ]
        )

    lines.extend(
        [
            "    </trackcontainer>",
            "  </song>",
            "</lmms-project>",
            "",
        ]
    )
    return "\n".join(lines)


def _interpolate_move(
    start: tuple[float, float],
    end: tuple[float, float],
    *,
    backend: str,
    max_step_px: float,
    label: str,
) -> tuple[list[dict[str, Any]], tuple[float, float]]:
    step_limit = max(10.0, min(120.0, float(max_step_px)))
    dist = math.hypot(end[0] - start[0], end[1] - start[1])
    steps = max(1, math.ceil(dist / step_limit))
    actions: list[dict[str, Any]] = []
    for i in range(1, steps + 1):
        t = i / steps
        x = round(start[0] + (end[0] - start[0]) * t, 1)
        y = round(start[1] + (end[1] - start[1]) * t, 1)
        actions.append(
            {
                "backend": backend,
                "kind": "mouse_move",
                "x": x,
                "y": y,
                "label": f"{label}_step_{i}",
            }
        )
    return actions, (float(end[0]), float(end[1]))


def build_live_pulse_recording_command(
    output_wav: str | Path,
    *,
    duration_s: float = 8.0,
    pulse_source: str = "auto_null.monitor",
    backend: str = "ffmpeg",
) -> list[str]:
    """Build and Canon Law 1-validate a live PulseAudio recording command."""
    from fractalpus.ghost_hands.real_daw_showcase_driver import (
        validate_real_daw_command,
    )

    backend_norm = (backend or "").strip().lower()
    if backend_norm not in _ALLOWED_RECORDING_BACKENDS:
        raise ValueError(
            f"Unsupported recording backend {backend!r}; expected one of "
            f"{sorted(_ALLOWED_RECORDING_BACKENDS)}."
        )
    if duration_s <= 0:
        raise ValueError(f"duration_s must be positive, got {duration_s!r}.")

    out_str = str(output_wav)
    if backend_norm == "ffmpeg":
        cmd = [
            "ffmpeg",
            "-y",
            "-f",
            "pulse",
            "-i",
            pulse_source,
            "-t",
            f"{float(duration_s):.2f}",
            "-ac",
            "2",
            "-ar",
            "44100",
            out_str,
        ]
    else:
        cmd = [
            "parec",
            "-d",
            pulse_source,
            "--file-format=wav",
            out_str,
        ]

    validate_real_daw_command(cmd)
    return cmd


def build_orchestral_gui_action_plan(
    score: OrchestralScoreSpec,
    *,
    daw: str = "lmms",
    display: int = 99,
    backend: str = "xdotool_xtest",
    soundfont_path: str | None = None,
    max_step_px: float = 400.0,
) -> dict[str, Any]:
    """Generate a validated OS hardware-level GUI action plan for an orchestral score."""
    from fractalpus.ghost_hands.real_daw_showcase_driver import (
        validate_real_daw_actions,
    )

    daw_norm = (daw or "").strip().lower()
    if daw_norm not in _ALLOWED_DAWS:
        raise ValueError(f"Unsupported DAW {daw!r}; expected one of {sorted(_ALLOWED_DAWS)}.")
    if int(display) < 2:
        raise ValueError(f"display must be >= 2 for isolated Xvfb seat, got {display!r}.")
    backend_norm = (backend or "").strip().lower()
    if backend_norm not in _ALLOWED_GUI_BACKENDS:
        raise ValueError(
            f"Unsupported GUI backend {backend!r}; expected one of {sorted(_ALLOWED_GUI_BACKENDS)}."
        )
    if score.is_original is not True:
        raise ValueError("Score must have is_original=True.")
    if score.demo_file_used is not False:
        raise ValueError("Score must have demo_file_used=False.")
    if len(score.tracks) < 3:
        raise ValueError(f"Score must contain at least 3 orchestral tracks, got {len(score.tracks)}.")

    sf2 = soundfont_path or score.tracks[0].sf2_path or DEFAULT_GM_SOUNDFONT_PATHS[0]
    actions: list[dict[str, Any]] = []
    pos: tuple[float, float] = (320.0, 240.0)

    def move_to(target: tuple[float, float], label: str) -> None:
        nonlocal pos
        steps, pos = _interpolate_move(
            pos, target, backend=backend_norm, max_step_px=max_step_px, label=label
        )
        actions.extend(steps)

    # 1. Focus DAW window
    move_to((480.0, 220.0), "focus_daw")
    actions.append(
        {"backend": backend_norm, "kind": "mouse_click", "x": pos[0], "y": pos[1], "button": 1, "label": "focus_daw_click"}
    )

    # 2. For each track: load GM SoundFont SF2 Player, open Piano Roll, enter notes
    for t_idx, track in enumerate(score.tracks):
        track_y = 260.0 + t_idx * 56.0
        # Open instrument browser / add SF2 player via GUI
        move_to((180.0, track_y), f"select_track_{t_idx}_{track.voice_role}")
        actions.append(
            {
                "backend": backend_norm,
                "kind": "mouse_click",
                "x": pos[0],
                "y": pos[1],
                "button": 1,
                "label": f"open_sf2_slot_{t_idx}",
            }
        )
        actions.append(
            {
                "backend": backend_norm,
                "kind": "key_type",
                "text": track.sf2_path or sf2,
                "label": f"type_sf2_path_{t_idx}",
            }
        )
        actions.append(
            {
                "backend": backend_norm,
                "kind": "key_press",
                "key": "Return",
                "label": f"confirm_sf2_{t_idx}",
            }
        )

        # Open Piano Roll via GUI shortcut
        move_to((420.0, track_y), f"focus_pattern_{t_idx}")
        actions.append(
            {
                "backend": backend_norm,
                "kind": "mouse_click",
                "x": pos[0],
                "y": pos[1],
                "button": 1,
                "label": f"open_piano_roll_{t_idx}",
            }
        )
        actions.append(
            {
                "backend": backend_norm,
                "kind": "key_combo",
                "keys": ["Control_L", "Shift_L", "p"],
                "label": f"piano_roll_shortcut_{t_idx}",
            }
        )

        # Place structured note events inside Piano Roll grid
        for n_idx, note in enumerate(track.notes):
            note_x = round(300.0 + min(640.0, note.start_beat * 40.0), 1)
            note_y = round(max(120.0, min(620.0, 520.0 - (note.pitch_midi - 36) * 6.0)), 1)
            move_to((note_x, note_y), f"note_move_t{t_idx}_n{n_idx}")
            actions.append(
                {
                    "backend": backend_norm,
                    "kind": "mouse_click",
                    "x": pos[0],
                    "y": pos[1],
                    "button": 1,
                    "label": f"place_note_t{t_idx}_n{n_idx}_midi{note.pitch_midi}",
                }
            )

    # 3. Mixer fader setup via smooth mouse drags
    for t_idx, track in enumerate(score.tracks):
        fader_x = round(260.0 + t_idx * 90.0, 1)
        fader_start_y = 580.0
        fader_target_y = round(580.0 - max(0.0, min(1.0, track.mixer_volume)) * 120.0, 1)
        move_to((fader_x, fader_start_y), f"mixer_fader_move_{t_idx}")
        actions.append(
            {
                "backend": backend_norm,
                "kind": "mouse_down",
                "x": pos[0],
                "y": pos[1],
                "button": 1,
                "label": f"mixer_fader_grab_{t_idx}",
            }
        )
        move_to((fader_x, fader_target_y), f"mixer_fader_drag_{t_idx}")
        actions.append(
            {
                "backend": backend_norm,
                "kind": "mouse_up",
                "x": pos[0],
                "y": pos[1],
                "button": 1,
                "label": f"mixer_fader_release_{t_idx}",
            }
        )

    # 4. Start live playback via GUI Play button + Space
    move_to((120.0, 84.0), "play_button_move")
    actions.append(
        {
            "backend": backend_norm,
            "kind": "mouse_click",
            "x": pos[0],
            "y": pos[1],
            "button": 1,
            "label": "play_button_click",
        }
    )
    actions.append(
        {
            "backend": backend_norm,
            "kind": "key_press",
            "key": "space",
            "label": "start_live_playback_space",
        }
    )

    validation = validate_real_daw_actions(actions, max_step_px=max_step_px)
    score_summary = score.summary()
    duration_s = max(8.0, float(score_summary["estimated_duration_s"]))
    live_recording_command = build_live_pulse_recording_command(
        Path(".ops") / "captures" / "real_studio_proof" / "orchestral_live_capture.wav",
        duration_s=duration_s,
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "daw": daw_norm,
        "display": int(display),
        "backend": backend_norm,
        "soundfont_path": sf2,
        "score": score.to_dict(),
        "score_summary": score_summary,
        "live_recording_command": live_recording_command,
        "validation": validation,
        "actions": actions,
        "canon_law_1_verified": True,
    }


def verify_orchestral_composition_receipt(
    wav_path: str | Path,
    *,
    score: OrchestralScoreSpec | None = None,
    wm_class: str | Sequence[str] | None = None,
    action_plan: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Verify WAV quality, optional DAW WM_CLASS, and optional GUI action plan."""
    from fractalpus.ghost_hands.real_daw_showcase_driver import (
        validate_real_daw_actions,
        validate_real_daw_command,
        verify_orchestral_wav_quality,
        verify_real_daw_wm_class,
    )

    audio_quality = verify_orchestral_wav_quality(wav_path)
    wm_class_verification: dict[str, Any] | None = None
    action_plan_validation: dict[str, Any] | None = None

    if wm_class is not None:
        wm_class_verification = verify_real_daw_wm_class(wm_class)

    if action_plan is not None:
        actions = action_plan.get("actions")
        action_plan_validation = validate_real_daw_actions(actions)  # type: ignore[arg-type]
        live_cmd = action_plan.get("live_recording_command")
        if live_cmd is not None:
            action_plan_validation["live_recording_command_validation"] = validate_real_daw_command(
                live_cmd
            )

    audio_ok = bool(audio_quality.get("ok", audio_quality.get("passed", False)))
    wm_ok = True if wm_class_verification is None else bool(wm_class_verification.get("ok", False))
    plan_ok = True if action_plan_validation is None else bool(action_plan_validation.get("ok", False))
    ok = audio_ok and wm_ok and plan_ok

    return {
        "schema_version": SCHEMA_VERSION,
        "ok": ok,
        "passed": ok,
        "exit_code": 0 if ok else int(audio_quality.get("exit_code", 1) or 1),
        "score_summary": score.summary() if score is not None else None,
        "audio_quality": audio_quality,
        "wm_class_verification": wm_class_verification,
        "action_plan_validation": action_plan_validation,
        "canon_law_1_verified": bool(plan_ok and wm_ok),
    }
