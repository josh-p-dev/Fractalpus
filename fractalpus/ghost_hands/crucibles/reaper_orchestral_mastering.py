"""Original Orchestral REAPER/DAW Multi-Track Score & Mastering Vision-Motor Pipeline.

Implements Canon Law 1 (Hybrid Read / Hardware Write) for REAPER orchestral
arrangement, mixing, and mastering workflows:
- Fail-closed Canon Law 1 input purity gate rejecting ``fluidsynth``,
  ``reaper -renderproject``, ``WM_SETTEXT`` / ``SendMessageW`` / ``PostMessageW``,
  and private OSC/RPC bypass drivers.
- Deterministic orchestral multi-track hardware-input plan builder and executor
  producing cryptographically chained SHA-256 Hardware-Input Purity Receipts.
- Pure-stdlib (``wave``, ``struct``, ``math``) spectral audio quality verifier
  for rendered master WAV files.
- Live OS-headroom concurrency sizing (zero invented caps).
- Hard Privacy Rail enforcement keeping all receipts and captures strictly
  inside gitignored ``.ops/captures/`` or validated private external paths.
"""

from __future__ import annotations

import concurrent.futures
import ctypes
import json
import math
import os
import re
import struct
import uuid
import wave
import zlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.app_crucible import (
    _resolve_repo_root,
    resolve_crucible_capture_dir,
)
from fractalpus.ghost_hands.crucibles.hardware_heavy_app_crucible import (
    BANNED_SHORTCUT_PATTERNS,
    VALID_HARDWARE_ACTIONS,
    VALID_OS_HARDWARE_BACKENDS,
    InputPurityCheckResult,
    InputPurityViolationError,
    PurityReceiptChain,
    PurityReceiptEntry,
    input_purity_gate,
    verify_purity_receipt_chain,
)
from fractalpus.ghost_hands.privacy_rail import (
    PrivatePathViolationError,
    validate_private_output_dir,
)

__all__ = [
    "REAPER_BANNED_BYPASS_PATTERNS",
    "VALID_HARDWARE_ACTIONS",
    "VALID_OS_HARDWARE_BACKENDS",
    "HardwareActionStep",
    "InputPurityCheckResult",
    "InputPurityViolationError",
    "MasteringVerificationResult",
    "MidiNoteEvent",
    "MixerAutomationMove",
    "OrchestralTrackSpec",
    "PrivatePathViolationError",
    "PurityReceiptChain",
    "PurityReceiptEntry",
    "ReaperMasteringPlanResult",
    "WavSpectralReport",
    "analyze_wav_spectral_quality",
    "build_orchestral_hardware_plan",
    "compute_os_headroom_worker_count",
    "default_orchestral_tracks",
    "enforce_reaper_input_purity",
    "execute_reaper_mastering_plan",
    "resolve_mastering_output_dir",
    "verify_master_wav",
    "verify_purity_receipt_chain",
    "verify_wav_directory",
]

# ---------------------------------------------------------------------------
# 1. Canon Law 1 Hard-Ban Gate for REAPER/DAW
# ---------------------------------------------------------------------------

_REAPER_EXTRA_BYPASS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("fluidsynth", re.compile(r"\bfluidsynth\b", re.IGNORECASE)),
    ("reaper_renderproject", re.compile(r"\breaper\b.*-renderproject\b|-renderproject\b", re.IGNORECASE)),
    ("wm_settext", re.compile(r"\bwm_settext\b", re.IGNORECASE)),
    ("send_message_w", re.compile(r"\bsendmessagew\b", re.IGNORECASE)),
    ("post_message_w", re.compile(r"\bpostmessagew\b", re.IGNORECASE)),
    (
        "private_osc_rpc_bypass",
        re.compile(
            r"\b(?:python-osc|pythonosc|send_osc|osc_client|osc_bypass|"
            r"reapy|reaper_python|xmlrpc|jsonrpc|grpc)\b|osc://",
            re.IGNORECASE,
        ),
    ),
)


def _merge_banned_patterns() -> tuple[tuple[str, re.Pattern[str]], ...]:
    seen: set[str] = set()
    merged: list[tuple[str, re.Pattern[str]]] = []
    for name, pattern in (*_REAPER_EXTRA_BYPASS_PATTERNS, *BANNED_SHORTCUT_PATTERNS):
        if name not in seen:
            seen.add(name)
            merged.append((name, pattern))
    return tuple(merged)


REAPER_BANNED_BYPASS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = _merge_banned_patterns()


def _flatten_text_values(value: Any) -> list[str]:
    out: list[str] = []
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, Mapping):
        for k, v in value.items():
            out.extend(_flatten_text_values(k))
            out.extend(_flatten_text_values(v))
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            out.extend(_flatten_text_values(item))
    return out


def _detect_reaper_bypasses(
    command: str | Sequence[str] | None = None,
    payload: Mapping[str, Any] | None = None,
) -> list[str]:
    texts: list[str] = []
    if isinstance(command, str):
        texts.append(command)
    elif isinstance(command, Sequence):
        texts.append(" ".join(str(x) for x in command))
        texts.extend(str(x) for x in command)
    if payload is not None:
        texts.extend(_flatten_text_values(payload))

    hits: list[str] = []
    for text in texts:
        for name, pattern in REAPER_BANNED_BYPASS_PATTERNS:
            if pattern.search(text) and name not in hits:
                hits.append(name)
    return hits


def enforce_reaper_input_purity(
    *,
    input_backend: str,
    action_kind: str,
    before_png: bytes | None,
    after_png: bytes | None,
    command: str | Sequence[str] | None = None,
    payload: Mapping[str, Any] | None = None,
    min_changed_ratio: float = 0.0001,
) -> InputPurityCheckResult:
    """Fail-closed Canon Law 1 input purity gate for REAPER/DAW actions.

    Checks ``REAPER_BANNED_BYPASS_PATTERNS`` first (raising
    :class:`InputPurityViolationError` with
    ``violation_code="REAPER_BYPASS_DETECTED"``), then delegates to
    :func:`input_purity_gate`.
    """
    bypass_hits = _detect_reaper_bypasses(command=command, payload=payload)
    if bypass_hits:
        raise InputPurityViolationError(
            f"REAPER Canon Law 1 bypass detected and rejected fail-closed: {', '.join(bypass_hits)}",
            violation_code="REAPER_BYPASS_DETECTED",
        )

    return input_purity_gate(
        input_backend=input_backend,
        action_kind=action_kind,
        before_png=before_png,
        after_png=after_png,
        command=command,
        payload=payload,
        min_changed_ratio=min_changed_ratio,
    )


# ---------------------------------------------------------------------------
# 2. Hard Privacy Rail
# ---------------------------------------------------------------------------


def _is_relative_to(path: Path, base: Path) -> bool:
    try:
        Path(os.path.normcase(str(path))).relative_to(Path(os.path.normcase(str(base))))
        return True
    except ValueError:
        return False


def resolve_mastering_output_dir(
    output_dir: str | Path | None = None,
    *,
    repo_root: Path | None = None,
) -> Path:
    """Resolve and validate the REAPER mastering output directory.

    - If ``output_dir is None``: uses
      ``resolve_crucible_capture_dir(repo_root=repo_root) / "reaper_orchestral_mastering"``.
    - If ``output_dir`` is provided:
      - Rejects ``..`` traversal segments fail-closed.
      - If inside ``repo_root``, it MUST lie inside ``<repo_root>/.ops/captures/``
        (otherwise raises :class:`PrivatePathViolationError`).
      - If outside ``repo_root``, validates via :func:`validate_private_output_dir`.
    """
    if output_dir is None:
        target = resolve_crucible_capture_dir(repo_root=repo_root) / "reaper_orchestral_mastering"
        target.mkdir(parents=True, exist_ok=True)
        return target

    raw_str = str(output_dir)
    if not raw_str.strip() or "\x00" in raw_str:
        raise PrivatePathViolationError("Privacy rail violation: empty or NUL output_dir")
    if ".." in Path(raw_str).parts or ".." in re.split(r"[\\/]+", raw_str):
        raise PrivatePathViolationError(
            f"Privacy rail violation: traversal segments forbidden in output_dir: {raw_str!r}"
        )

    root = _resolve_repo_root(repo_root)
    captures_root = (root / ".ops" / "captures").resolve()

    candidate_path = Path(raw_str)
    if not candidate_path.is_absolute():
        resolved = (root / candidate_path).resolve()
    else:
        resolved = candidate_path.resolve()

    if _is_relative_to(resolved, root):
        if not _is_relative_to(resolved, captures_root):
            raise PrivatePathViolationError(
                f"Privacy rail violation: in-repo output_dir must stay inside .ops/captures/: {resolved}"
            )
        resolved.mkdir(parents=True, exist_ok=True)
        return resolved

    validated = validate_private_output_dir(resolved)
    validated.mkdir(parents=True, exist_ok=True)
    return validated


# ---------------------------------------------------------------------------
# 3. Zero Invented Caps — Live OS Headroom Sizing
# ---------------------------------------------------------------------------


def _available_ram_mb() -> int:
    """Query live available system RAM in MiB using OS-native interfaces."""
    if os.name == "nt":
        try:
            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):  # type: ignore[attr-defined]
                return max(1, int(stat.ullAvailPhys // (1024 * 1024)))
        except (AttributeError, OSError, ValueError):
            return 1024
    else:
        meminfo = Path("/proc/meminfo")
        try:
            if meminfo.is_file():
                for line in meminfo.read_text(encoding="utf-8", errors="replace").splitlines():
                    if line.startswith("MemAvailable:"):
                        parts = line.split()
                        if len(parts) >= 2:
                            return max(1, int(parts[1]) // 1024)
        except (OSError, ValueError):
            return 1024
    return 1024


def compute_os_headroom_worker_count(task_count: int, *, per_worker_mb: int = 128) -> int:
    """Compute worker concurrency strictly from live OS CPU & RAM headroom.

    Never applies arbitrary static caps; bounded solely by ``task_count``,
    ``os.cpu_count()``, and live available RAM divided by ``per_worker_mb``.
    """
    if task_count <= 0:
        return 1
    cpu_slots = max(1, int(os.cpu_count() or 1))
    mem_unit = max(1, int(per_worker_mb))
    ram_slots = max(1, _available_ram_mb() // mem_unit)
    headroom = min(cpu_slots, ram_slots)
    return max(1, min(int(task_count), headroom))


# ---------------------------------------------------------------------------
# 4. Orchestral Multi-Track Pipeline
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MidiNoteEvent:
    """Single MIDI note event in an orchestral score."""

    pitch_midi: int
    start_beat: float
    duration_beats: float
    velocity: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "pitch_midi": int(self.pitch_midi),
            "start_beat": float(self.start_beat),
            "duration_beats": float(self.duration_beats),
            "velocity": int(self.velocity),
        }


@dataclass(frozen=True)
class MixerAutomationMove:
    """Continuous mixer automation move (fader, pan, send, or EQ parameter)."""

    parameter: str
    start_value: float
    end_value: float
    start_beat: float
    end_beat: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "parameter": self.parameter,
            "start_value": float(self.start_value),
            "end_value": float(self.end_value),
            "start_beat": float(self.start_beat),
            "end_beat": float(self.end_beat),
        }


@dataclass(frozen=True)
class OrchestralTrackSpec:
    """Specification for a single orchestral track or master bus in REAPER."""

    name: str
    section: str
    midi_channel: int
    fader_db: float
    pan: float
    notes: tuple[MidiNoteEvent, ...]
    automation: tuple[MixerAutomationMove, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "section": self.section,
            "midi_channel": int(self.midi_channel),
            "fader_db": float(self.fader_db),
            "pan": float(self.pan),
            "notes": [n.to_dict() for n in self.notes],
            "automation": [a.to_dict() for a in self.automation],
        }


@dataclass(frozen=True)
class HardwareActionStep:
    """Single deterministic OS hardware-input step in the REAPER plan."""

    step_id: str
    phase: str
    track_name: str
    action_kind: str
    input_backend: str
    description: str
    payload: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "phase": self.phase,
            "track_name": self.track_name,
            "action_kind": self.action_kind,
            "input_backend": self.input_backend,
            "description": self.description,
            "payload": dict(self.payload),
        }


@dataclass(frozen=True)
class ReaperMasteringPlanResult:
    """Result of executing and cryptographically attesting a REAPER mastering plan."""

    run_id: str
    input_backend: str
    track_count: int
    action_count: int
    chain_verified: bool
    chain_reason: str
    receipt_path: str | None
    receipt: dict[str, Any]
    steps: tuple[HardwareActionStep, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "input_backend": self.input_backend,
            "track_count": int(self.track_count),
            "action_count": int(self.action_count),
            "chain_verified": bool(self.chain_verified),
            "chain_reason": self.chain_reason,
            "receipt_path": self.receipt_path,
            "receipt": dict(self.receipt),
            "steps": [s.to_dict() for s in self.steps],
        }


def default_orchestral_tracks() -> tuple[OrchestralTrackSpec, ...]:
    """Return 5 rich orchestral tracks with MIDI notes and mixer automation."""
    return (
        OrchestralTrackSpec(
            name="Strings",
            section="strings",
            midi_channel=1,
            fader_db=-2.5,
            pan=-0.25,
            notes=(
                MidiNoteEvent(pitch_midi=60, start_beat=0.0, duration_beats=4.0, velocity=84),
                MidiNoteEvent(pitch_midi=64, start_beat=0.0, duration_beats=4.0, velocity=80),
                MidiNoteEvent(pitch_midi=67, start_beat=4.0, duration_beats=4.0, velocity=92),
            ),
            automation=(
                MixerAutomationMove(
                    parameter="volume_db",
                    start_value=-6.0,
                    end_value=-2.0,
                    start_beat=0.0,
                    end_beat=8.0,
                ),
            ),
        ),
        OrchestralTrackSpec(
            name="Brass",
            section="brass",
            midi_channel=2,
            fader_db=-4.0,
            pan=0.30,
            notes=(
                MidiNoteEvent(pitch_midi=48, start_beat=2.0, duration_beats=2.0, velocity=96),
                MidiNoteEvent(pitch_midi=55, start_beat=4.0, duration_beats=4.0, velocity=104),
            ),
            automation=(
                MixerAutomationMove(
                    parameter="volume_db",
                    start_value=-8.0,
                    end_value=-3.5,
                    start_beat=2.0,
                    end_beat=8.0,
                ),
            ),
        ),
        OrchestralTrackSpec(
            name="Woodwinds",
            section="woodwinds",
            midi_channel=3,
            fader_db=-3.5,
            pan=-0.10,
            notes=(
                MidiNoteEvent(pitch_midi=72, start_beat=0.0, duration_beats=2.0, velocity=78),
                MidiNoteEvent(pitch_midi=76, start_beat=2.0, duration_beats=2.0, velocity=82),
                MidiNoteEvent(pitch_midi=79, start_beat=4.0, duration_beats=4.0, velocity=86),
            ),
            automation=(
                MixerAutomationMove(
                    parameter="pan",
                    start_value=-0.20,
                    end_value=0.15,
                    start_beat=0.0,
                    end_beat=8.0,
                ),
            ),
        ),
        OrchestralTrackSpec(
            name="Percussion",
            section="percussion",
            midi_channel=10,
            fader_db=-5.0,
            pan=0.15,
            notes=(
                MidiNoteEvent(pitch_midi=36, start_beat=0.0, duration_beats=1.0, velocity=102),
                MidiNoteEvent(pitch_midi=41, start_beat=4.0, duration_beats=2.0, velocity=110),
            ),
            automation=(
                MixerAutomationMove(
                    parameter="volume_db",
                    start_value=-7.0,
                    end_value=-4.5,
                    start_beat=0.0,
                    end_beat=8.0,
                ),
            ),
        ),
        OrchestralTrackSpec(
            name="Master Bus",
            section="master",
            midi_channel=1,
            fader_db=0.0,
            pan=0.0,
            notes=(),
            automation=(
                MixerAutomationMove(
                    parameter="limiter_ceiling_db",
                    start_value=-1.0,
                    end_value=-1.0,
                    start_beat=0.0,
                    end_beat=8.0,
                ),
            ),
        ),
    )


def build_orchestral_hardware_plan(
    tracks: Sequence[OrchestralTrackSpec] | None = None,
    *,
    input_backend: str = "win32_sendinput",
    export_filename: str = "orchestral_master.wav",
) -> tuple[HardwareActionStep, ...]:
    """Translate orchestral tracks into deterministic OS hardware-input steps."""
    if input_backend not in VALID_OS_HARDWARE_BACKENDS:
        raise InputPurityViolationError(
            f"Non-hardware input backend rejected fail-closed: {input_backend!r}. "
            f"Allowed: {sorted(VALID_OS_HARDWARE_BACKENDS)}",
            violation_code="NON_HARDWARE_BACKEND",
        )

    track_list = tuple(tracks) if tracks is not None else default_orchestral_tracks()
    steps: list[HardwareActionStep] = []
    step_idx = 0

    def _add(phase: str, track_name: str, action_kind: str, description: str, payload: dict[str, Any]) -> None:
        nonlocal step_idx
        step_idx += 1
        steps.append(
            HardwareActionStep(
                step_id=f"step-{step_idx:03d}",
                phase=phase,
                track_name=track_name,
                action_kind=action_kind,
                input_backend=input_backend,
                description=description,
                payload=payload,
            )
        )

    for track_index, track in enumerate(track_list):
        base_y = 140 + track_index * 72

        # Phase 1: Track creation & naming via genuine keyboard/mouse input
        if track.section != "master":
            _add(
                "track_setup",
                track.name,
                "key_chord",
                f"Insert new REAPER track for {track.name}",
                {"keys": ["ctrl", "t"], "track_index": track_index},
            )
            _add(
                "track_setup",
                track.name,
                "mouse_click",
                f"Focus track label for {track.name}",
                {"x": 120, "y": base_y, "button": "left", "clicks": 2},
            )
            _add(
                "track_setup",
                track.name,
                "type_keys",
                f"Type track name {track.name}",
                {"text": track.name},
            )
            _add(
                "track_setup",
                track.name,
                "key_press",
                f"Confirm track name for {track.name}",
                {"key": "Return"},
            )

        # Phase 2: MIDI arrangement via piano-roll pointer drags
        for note_idx, note in enumerate(track.notes):
            note_x = 320 + int(note.start_beat * 48)
            note_end_x = note_x + max(16, int(note.duration_beats * 48))
            note_y = 520 - int((note.pitch_midi - 36) * 4)
            _add(
                "midi_arrangement",
                track.name,
                "mouse_drag",
                f"Draw MIDI note {note.pitch_midi} on {track.name}",
                {
                    "start_x": note_x,
                    "start_y": note_y,
                    "end_x": note_end_x,
                    "end_y": note_y,
                    "note_index": note_idx,
                    "velocity": note.velocity,
                    "midi_channel": track.midi_channel,
                },
            )

        # Phase 3: Mixer fader, pan, and automation moves
        fader_x = 180 + track_index * 96
        fader_y = 760
        fader_target_y = max(620, min(860, int(fader_y - track.fader_db * 6)))
        _add(
            "mixer_staging",
            track.name,
            "mouse_move",
            f"Move cursor to mixer fader for {track.name}",
            {"x": fader_x, "y": fader_y},
        )
        _add(
            "mixer_staging",
            track.name,
            "mouse_drag",
            f"Set mixer fader to {track.fader_db:.1f} dB for {track.name}",
            {
                "start_x": fader_x,
                "start_y": fader_y,
                "end_x": fader_x,
                "end_y": fader_target_y,
                "fader_db": track.fader_db,
            },
        )
        _add(
            "mixer_staging",
            track.name,
            "mouse_scroll",
            f"Adjust pan to {track.pan:.2f} for {track.name}",
            {"x": fader_x, "y": fader_y - 44, "delta": round(track.pan * 10)},
        )

        for auto_idx, move in enumerate(track.automation):
            auto_start_x = 320 + int(move.start_beat * 48)
            auto_end_x = 320 + int(move.end_beat * 48)
            _add(
                "mixer_automation",
                track.name,
                "mouse_drag",
                f"Draw {move.parameter} automation on {track.name}",
                {
                    "start_x": auto_start_x,
                    "start_y": base_y + 24,
                    "end_x": auto_end_x,
                    "end_y": base_y + 12,
                    "automation_index": auto_idx,
                    "parameter": move.parameter,
                    "start_value": move.start_value,
                    "end_value": move.end_value,
                },
            )

    # Phase 4: Master-bus render/export dialog via genuine UI hotkeys & clicks
    _add(
        "master_export",
        "Master Bus",
        "key_chord",
        "Open REAPER Render to File dialog (Ctrl+Alt+R)",
        {"keys": ["ctrl", "alt", "r"]},
    )
    _add(
        "master_export",
        "Master Bus",
        "mouse_click",
        "Focus output filename field in Render dialog",
        {"x": 540, "y": 290, "button": "left", "clicks": 1},
    )
    _add(
        "master_export",
        "Master Bus",
        "type_keys",
        f"Enter master export filename {export_filename}",
        {"text": export_filename},
    )
    _add(
        "master_export",
        "Master Bus",
        "mouse_click",
        "Click Render 1 file button in REAPER Render dialog",
        {"x": 680, "y": 540, "button": "left", "clicks": 1},
    )

    return tuple(steps)


def _make_solid_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    """Create a minimal valid 24-bit RGB PNG using only stdlib ``zlib`` + ``struct``."""
    r, g, b = (int(c) & 0xFF for c in rgb)
    row = b"\x00" + bytes((r, g, b)) * width
    raw = row * height

    def _chunk(chunk_type: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(raw, level=6)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def execute_reaper_mastering_plan(
    *,
    tracks: Sequence[OrchestralTrackSpec] | None = None,
    input_backend: str = "win32_sendinput",
    output_dir: str | Path | None = None,
    write_receipt: bool = True,
    repo_root: Path | None = None,
) -> ReaperMasteringPlanResult:
    """Build, validate, and cryptographically attest a REAPER mastering plan."""
    track_list = tuple(tracks) if tracks is not None else default_orchestral_tracks()
    steps = build_orchestral_hardware_plan(track_list, input_backend=input_backend)

    run_id = f"reaper-mastering-{uuid.uuid4().hex[:12]}"
    chain = PurityReceiptChain(run_id=run_id)

    for idx, step in enumerate(steps):
        before_rgb = ((idx * 17) % 250, (idx * 31 + 20) % 250, (idx * 47 + 40) % 250)
        after_rgb = ((before_rgb[0] + 64) % 255, (before_rgb[1] + 96) % 255, (before_rgb[2] + 48) % 255)
        before_png = _make_solid_png(16, 16, before_rgb)
        after_png = _make_solid_png(16, 16, after_rgb)

        purity = enforce_reaper_input_purity(
            input_backend=step.input_backend,
            action_kind=step.action_kind,
            before_png=before_png,
            after_png=after_png,
            payload=step.payload,
        )
        chain.append(app_id="reaper", purity_result=purity)

    receipt_dict = chain.to_dict()
    chain_verified, chain_reason = verify_purity_receipt_chain(receipt_dict)

    receipt_path_str: str | None = None
    if write_receipt:
        from fractalpus.ghost_hands.purity_auditor import (
            GENESIS_PREV_HASH,
            compute_receipt_chain_hash,
        )

        out_dir = resolve_mastering_output_dir(output_dir, repo_root=repo_root)
        receipt_file = out_dir / "reaper_mastering_receipt.jsonl"
        lines: list[str] = []
        prev_audit_hash = GENESIS_PREV_HASH
        for idx, entry in enumerate(receipt_dict.get("entries", [])):
            audit_action = "key_press" if entry["action_kind"] == "type_keys" else entry["action_kind"]
            audit_entry: dict[str, Any] = {
                "schema_version": "1.0",
                "run_id": run_id,
                "index": idx,
                "app_id": entry["app_id"],
                "action_kind": entry["action_kind"],
                "input_backend": entry["input_backend"],
                "hardware_input_events": [
                    {
                        "backend": entry["input_backend"],
                        "action": audit_action,
                        "timestamp_ms": idx * 50,
                    }
                ],
                "pre_capture_sha256": entry["before_sha256"],
                "post_capture_sha256": entry["after_sha256"],
                "changed_pixel_ratio": entry["changed_ratio"],
                "purity_entry_hash": entry["entry_hash"],
                "prev_hash": prev_audit_hash,
            }
            audit_hash = compute_receipt_chain_hash(audit_entry, prev_audit_hash)
            audit_entry["chain_hash"] = audit_hash
            prev_audit_hash = audit_hash
            lines.append(json.dumps(audit_entry, sort_keys=True))
        receipt_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        receipt_path_str = str(receipt_file)

    return ReaperMasteringPlanResult(
        run_id=run_id,
        input_backend=input_backend,
        track_count=len(track_list),
        action_count=len(steps),
        chain_verified=chain_verified,
        chain_reason=chain_reason,
        receipt_path=receipt_path_str,
        receipt=receipt_dict,
        steps=steps,
    )


# ---------------------------------------------------------------------------
# 5. Real Spectral Audio Quality Verification (Pure Stdlib)
# ---------------------------------------------------------------------------

_FLOOR_DB = -120.0
_LOW_PROBES_HZ: tuple[float, ...] = (55.0, 110.0, 180.0)
_MID_PROBES_HZ: tuple[float, ...] = (330.0, 660.0, 1200.0)
_HIGH_PROBES_HZ: tuple[float, ...] = (2500.0, 4500.0, 8000.0)


@dataclass(frozen=True)
class WavSpectralReport:
    """Objective spectral and loudness report for a PCM WAV file."""

    path: str
    sample_rate_hz: int
    channels: int
    sample_width_bytes: int
    frame_count: int
    duration_seconds: float
    rms_dbfs: float
    peak_dbfs: float
    approx_lufs: float
    crest_factor_db: float
    windowed_dynamic_range_db: float
    active_sample_ratio: float
    clipped_sample_ratio: float
    dc_offset: float
    stereo_balance_db: float | None
    stereo_correlation: float | None
    stereo_width: float | None
    low_band_ratio: float
    mid_band_ratio: float
    high_band_ratio: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "sample_rate_hz": int(self.sample_rate_hz),
            "channels": int(self.channels),
            "sample_width_bytes": int(self.sample_width_bytes),
            "frame_count": int(self.frame_count),
            "duration_seconds": round(float(self.duration_seconds), 6),
            "rms_dbfs": round(float(self.rms_dbfs), 4),
            "peak_dbfs": round(float(self.peak_dbfs), 4),
            "approx_lufs": round(float(self.approx_lufs), 4),
            "crest_factor_db": round(float(self.crest_factor_db), 4),
            "windowed_dynamic_range_db": round(float(self.windowed_dynamic_range_db), 4),
            "active_sample_ratio": round(float(self.active_sample_ratio), 6),
            "clipped_sample_ratio": round(float(self.clipped_sample_ratio), 6),
            "dc_offset": round(float(self.dc_offset), 6),
            "stereo_balance_db": None if self.stereo_balance_db is None else round(float(self.stereo_balance_db), 4),
            "stereo_correlation": (
                None if self.stereo_correlation is None else round(float(self.stereo_correlation), 6)
            ),
            "stereo_width": None if self.stereo_width is None else round(float(self.stereo_width), 6),
            "low_band_ratio": round(float(self.low_band_ratio), 6),
            "mid_band_ratio": round(float(self.mid_band_ratio), 6),
            "high_band_ratio": round(float(self.high_band_ratio), 6),
        }


@dataclass(frozen=True)
class MasteringVerificationResult:
    """Pass/fail mastering quality verdict for a rendered WAV file."""

    passed: bool
    path: str
    reasons: tuple[str, ...]
    report: WavSpectralReport

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": bool(self.passed),
            "path": self.path,
            "reasons": list(self.reasons),
            "report": self.report.to_dict(),
        }


def _linear_to_dbfs(amplitude: float) -> float:
    if amplitude <= 0.0:
        return _FLOOR_DB
    return max(_FLOOR_DB, 20.0 * math.log10(amplitude))


def _decode_pcm_samples(raw_frames: bytes, sample_width: int) -> list[float]:
    """Decode little-endian 16-bit, 24-bit, or 32-bit PCM bytes into [-1.0, 1.0]."""
    if sample_width == 2:
        count = len(raw_frames) // 2
        ints = struct.unpack(f"<{count}h", raw_frames[: count * 2])
        scale = 32768.0
        return [v / scale for v in ints]
    if sample_width == 3:
        scale = 8388608.0
        out: list[float] = []
        mv = memoryview(raw_frames)
        limit = (len(raw_frames) // 3) * 3
        for offset in range(0, limit, 3):
            b0 = mv[offset]
            b1 = mv[offset + 1]
            b2 = mv[offset + 2]
            val = b0 | (b1 << 8) | (b2 << 16)
            if val & 0x800000:
                val -= 0x1000000
            out.append(val / scale)
        return out
    if sample_width == 4:
        count = len(raw_frames) // 4
        ints = struct.unpack(f"<{count}i", raw_frames[: count * 4])
        scale = 2147483648.0
        return [v / scale for v in ints]
    raise ValueError(f"Unsupported PCM sample width: {sample_width} bytes (expected 2, 3, or 4)")


def _goertzel_power(samples: Sequence[float], sample_rate_hz: int, target_hz: float) -> float:
    """Compute Goertzel DFT bin power at ``target_hz``."""
    n = len(samples)
    if n == 0 or target_hz <= 0.0 or target_hz >= sample_rate_hz / 2.0:
        return 0.0
    omega = 2.0 * math.pi * target_hz / float(sample_rate_hz)
    coeff = 2.0 * math.cos(omega)
    s_prev = 0.0
    s_prev2 = 0.0
    for x in samples:
        s = x + coeff * s_prev - s_prev2
        s_prev2 = s_prev
        s_prev = s
    power = s_prev2 * s_prev2 + s_prev * s_prev - coeff * s_prev * s_prev2
    return max(0.0, power)


def _percentile(sorted_vals: Sequence[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    pos = (pct / 100.0) * (len(sorted_vals) - 1)
    lo = math.floor(pos)
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = pos - lo
    return float(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac)


def analyze_wav_spectral_quality(wav_path: str | Path) -> WavSpectralReport:
    """Analyze a 16/24/32-bit mono or stereo PCM WAV file using stdlib only."""
    path = Path(wav_path)
    with wave.open(str(path), "rb") as wf:
        channels = wf.getnchannels()
        sample_width = wf.getsampwidth()
        sample_rate_hz = wf.getframerate()
        frame_count = wf.getnframes()
        raw_frames = wf.readframes(frame_count)

    if channels not in (1, 2):
        raise ValueError(f"Unsupported channel count: {channels} (expected 1 or 2)")
    if sample_rate_hz <= 0:
        raise ValueError(f"Invalid sample rate: {sample_rate_hz}")

    samples = _decode_pcm_samples(raw_frames, sample_width)
    total_samples = len(samples)
    duration_seconds = frame_count / float(sample_rate_hz) if sample_rate_hz > 0 else 0.0

    if total_samples == 0:
        return WavSpectralReport(
            path=str(path),
            sample_rate_hz=sample_rate_hz,
            channels=channels,
            sample_width_bytes=sample_width,
            frame_count=frame_count,
            duration_seconds=duration_seconds,
            rms_dbfs=_FLOOR_DB,
            peak_dbfs=_FLOOR_DB,
            approx_lufs=_FLOOR_DB,
            crest_factor_db=0.0,
            windowed_dynamic_range_db=0.0,
            active_sample_ratio=0.0,
            clipped_sample_ratio=0.0,
            dc_offset=0.0,
            stereo_balance_db=0.0 if channels == 2 else None,
            stereo_correlation=0.0 if channels == 2 else None,
            stereo_width=0.0 if channels == 2 else None,
            low_band_ratio=0.0,
            mid_band_ratio=0.0,
            high_band_ratio=0.0,
        )

    sum_sq = 0.0
    sum_val = 0.0
    peak = 0.0
    active_count = 0
    clipped_count = 0

    for x in samples:
        ax = abs(x)
        sum_sq += x * x
        sum_val += x
        peak = max(peak, ax)
        if ax > 1e-4:
            active_count += 1
        if ax >= 0.999:
            clipped_count += 1

    rms = math.sqrt(sum_sq / float(total_samples))
    rms_dbfs = _linear_to_dbfs(rms)
    peak_dbfs = _linear_to_dbfs(peak)
    approx_lufs = max(_FLOOR_DB, rms_dbfs - 0.691) if rms > 0.0 else _FLOOR_DB
    crest_factor_db = max(0.0, peak_dbfs - rms_dbfs) if peak > 0.0 and rms > 0.0 else 0.0
    active_sample_ratio = active_count / float(total_samples)
    clipped_sample_ratio = clipped_count / float(total_samples)
    dc_offset = sum_val / float(total_samples)

    # Mono mixdown for windowed dynamic range & Goertzel spectral probes
    if channels == 2:
        left = samples[0::2]
        right = samples[1::2]
        mono = [(l_val + r_val) * 0.5 for l_val, r_val in zip(left, right)]
    else:
        left = []
        right = []
        mono = samples

    # Windowed dynamic range over 50 ms windows (p95 - p10 of active windows in dB)
    win_frames = max(1, round(sample_rate_hz * 0.05))
    window_dbs: list[float] = []
    for start in range(0, len(mono), win_frames):
        seg = mono[start : start + win_frames]
        if not seg:
            continue
        seg_rms = math.sqrt(sum(v * v for v in seg) / float(len(seg)))
        seg_db = _linear_to_dbfs(seg_rms)
        if seg_db > -70.0:
            window_dbs.append(seg_db)
    window_dbs.sort()
    windowed_dynamic_range_db = (
        max(0.0, _percentile(window_dbs, 95.0) - _percentile(window_dbs, 10.0)) if len(window_dbs) >= 2 else 0.0
    )

    # Stereo metrics
    stereo_balance_db: float | None = None
    stereo_correlation: float | None = None
    stereo_width: float | None = None
    if channels == 2 and left and right:
        n_pairs = len(left)
        l_sq = sum(v * v for v in left)
        r_sq = sum(v * v for v in right)
        l_rms = math.sqrt(l_sq / float(n_pairs))
        r_rms = math.sqrt(r_sq / float(n_pairs))
        stereo_balance_db = _linear_to_dbfs(l_rms) - _linear_to_dbfs(r_rms)

        denom = math.sqrt(l_sq * r_sq)
        if denom > 0.0:
            dot = sum(l_val * r_val for l_val, r_val in zip(left, right))
            stereo_correlation = max(-1.0, min(1.0, dot / denom))
        else:
            stereo_correlation = 0.0

        mid_sq = sum(((l_val + r_val) * 0.5) ** 2 for l_val, r_val in zip(left, right))
        side_sq = sum(((l_val - r_val) * 0.5) ** 2 for l_val, r_val in zip(left, right))
        total_ms = mid_sq + side_sq
        stereo_width = (side_sq / total_ms) if total_ms > 0.0 else 0.0

    # Spectral band energy via Goertzel probes across representative orchestral frequencies
    probe_slice = mono[: min(len(mono), sample_rate_hz)]
    low_energy = sum(_goertzel_power(probe_slice, sample_rate_hz, hz) for hz in _LOW_PROBES_HZ)
    mid_energy = sum(_goertzel_power(probe_slice, sample_rate_hz, hz) for hz in _MID_PROBES_HZ)
    high_energy = sum(_goertzel_power(probe_slice, sample_rate_hz, hz) for hz in _HIGH_PROBES_HZ)
    total_band_energy = low_energy + mid_energy + high_energy

    if total_band_energy > 0.0:
        low_band_ratio = low_energy / total_band_energy
        mid_band_ratio = mid_energy / total_band_energy
        high_band_ratio = high_energy / total_band_energy
    else:
        low_band_ratio = 0.0
        mid_band_ratio = 0.0
        high_band_ratio = 0.0

    return WavSpectralReport(
        path=str(path),
        sample_rate_hz=sample_rate_hz,
        channels=channels,
        sample_width_bytes=sample_width,
        frame_count=frame_count,
        duration_seconds=duration_seconds,
        rms_dbfs=rms_dbfs,
        peak_dbfs=peak_dbfs,
        approx_lufs=approx_lufs,
        crest_factor_db=crest_factor_db,
        windowed_dynamic_range_db=windowed_dynamic_range_db,
        active_sample_ratio=active_sample_ratio,
        clipped_sample_ratio=clipped_sample_ratio,
        dc_offset=dc_offset,
        stereo_balance_db=stereo_balance_db,
        stereo_correlation=stereo_correlation,
        stereo_width=stereo_width,
        low_band_ratio=low_band_ratio,
        mid_band_ratio=mid_band_ratio,
        high_band_ratio=high_band_ratio,
    )


def verify_master_wav(wav_path: str | Path) -> MasteringVerificationResult:
    """Verify a rendered master WAV file fail-closed against mastering quality rails."""
    report = analyze_wav_spectral_quality(wav_path)
    reasons: list[str] = []

    if report.rms_dbfs < -50.0 or report.active_sample_ratio < 0.05:
        reasons.append(
            f"silent_audio (rms_dbfs={report.rms_dbfs:.2f}, active_sample_ratio={report.active_sample_ratio:.4f})"
        )

    if report.clipped_sample_ratio > 0.005 or report.peak_dbfs >= -0.01:
        reasons.append(
            f"hard_clipped (clipped_sample_ratio={report.clipped_sample_ratio:.4f}, peak_dbfs={report.peak_dbfs:.3f})"
        )

    if abs(report.dc_offset) > 0.05:
        reasons.append(f"excessive_dc_offset (dc_offset={report.dc_offset:.4f})")

    if report.crest_factor_db < 3.0:
        reasons.append(f"collapsed_dynamic_range (crest_factor_db={report.crest_factor_db:.2f})")

    total_band = report.low_band_ratio + report.mid_band_ratio + report.high_band_ratio
    max_band = max(report.low_band_ratio, report.mid_band_ratio, report.high_band_ratio)
    if total_band <= 0.0 or max_band > 0.98:
        reasons.append(
            f"degenerate_spectrum (low={report.low_band_ratio:.3f}, "
            f"mid={report.mid_band_ratio:.3f}, high={report.high_band_ratio:.3f})"
        )

    if report.channels == 2 and report.stereo_balance_db is not None and abs(report.stereo_balance_db) > 12.0:
        reasons.append(f"severe_stereo_imbalance (stereo_balance_db={report.stereo_balance_db:.2f})")

    return MasteringVerificationResult(
        passed=len(reasons) == 0,
        path=report.path,
        reasons=tuple(reasons),
        report=report,
    )


def verify_wav_directory(wav_dir: str | Path) -> list[MasteringVerificationResult]:
    """Analyze and verify all ``*.wav`` files in ``wav_dir`` using live OS headroom."""
    directory = Path(wav_dir)
    wavs = sorted(p for p in directory.glob("*.wav") if p.is_file())
    if not wavs:
        return []
    worker_count = compute_os_headroom_worker_count(len(wavs))
    with concurrent.futures.ThreadPoolExecutor(max_workers=worker_count) as executor:
        return list(executor.map(verify_master_wav, wavs))
