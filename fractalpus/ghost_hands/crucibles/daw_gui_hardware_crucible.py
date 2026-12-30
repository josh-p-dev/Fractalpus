"""Canon Law 1 Hardware-Input DAW / Audio GUI Container Crucible (#4956).

Drives real installed DAW / audio GUI applications (REAPER, Ardour, LMMS)
purely via genuine OS hardware input inside isolated displays (``display >= 2``)
with fail-closed input purity verification, SHA-256 chained receipts, and
pure-stdlib WAV spectral/AC-RMS audio verification.

Reuses directly:
- ``PurityReceiptChain``, ``PurityReceiptEntry``, ``verify_purity_receipt_chain``,
  ``input_purity_gate``, ``InputPurityViolationError``, ``render_hud_proof_frame``,
  ``HudAnnotation`` from ``hardware_heavy_app_crucible``.
- ``INPUT_PURITY_EXIT_CODE``, ``VALID_HARDWARE_ACTIONS``, ``VALID_HARDWARE_BACKENDS``
  from ``input_purity_gate``.
- ``compute_dynamic_seat_capacity``, ``HostResourceTelemetry``, ``get_host_cursor_pos``,
  ``_detect_host_memory_bytes``, ``_probe_gpu`` from ``docker_seat_runtime``.
- ``PrivatePathViolationError`` from ``privacy_rail``.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import math
import os
import re
import shutil
import struct
import wave
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.crucibles.hardware_heavy_app_crucible import (
    HudAnnotation,
    InputPurityCheckResult,
    InputPurityViolationError,
    PurityReceiptChain,
    PurityReceiptEntry,
    input_purity_gate,
    render_hud_proof_frame,
    verify_purity_receipt_chain,
)
from fractalpus.ghost_hands.docker_seat_runtime import (
    HostResourceTelemetry,
    _detect_host_memory_bytes,
    _probe_gpu,
    compute_dynamic_seat_capacity,
    get_host_cursor_pos,
)
from fractalpus.ghost_hands.input_purity_gate import (
    INPUT_PURITY_EXIT_CODE,
    VALID_HARDWARE_ACTIONS,
    VALID_HARDWARE_BACKENDS,
)
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError

__all__ = [
    "BANNED_DAW_SHORTCUT_PATTERNS",
    "DEFAULT_CAPTURE_DIR",
    "DEFAULT_RECEIPT_PATH",
    "INPUT_PURITY_EXIT_CODE",
    "SUPPORTED_DAWS",
    "VALID_HARDWARE_ACTIONS",
    "VALID_HARDWARE_BACKENDS",
    "DawGuiAction",
    "HostResourceTelemetry",
    "HudAnnotation",
    "InputPurityCheckResult",
    "InputPurityViolationError",
    "PrivatePathViolationError",
    "PurityReceiptChain",
    "PurityReceiptEntry",
    "WavAnalysisResult",
    "assert_daw_action_pure",
    "build_standard_daw_workflow",
    "probe_daw_gui_host",
    "render_hud_proof_frame",
    "run_daw_gui_crucible",
    "validate_daw_display",
    "validate_daw_output_path",
    "verify_purity_receipt_chain",
    "verify_wav_audio",
]

SUPPORTED_DAWS: tuple[str, ...] = ("reaper", "ardour", "lmms")
DEFAULT_CAPTURE_DIR = Path(".ops/captures/daw_gui_crucible")
DEFAULT_RECEIPT_PATH = Path(".ops/receipts/daw_gui_crucible_receipt.json")

_TRAVERSAL_SPLIT_RE = re.compile(r"[\\/]+")

BANNED_DAW_SHORTCUT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("fluidsynth", re.compile(r"\bfluidsynth\b", re.IGNORECASE)),
    ("reaper_renderproject", re.compile(r"\breaper\s+-renderproject\b", re.IGNORECASE)),
    ("renderproject_flag", re.compile(r"-renderproject\b", re.IGNORECASE)),
    ("pythonosc", re.compile(r"\bpythonosc\b", re.IGNORECASE)),
    ("python_osc", re.compile(r"\bpython-osc\b", re.IGNORECASE)),
    ("daw_osc_midi_driver", re.compile(r"\bdaw_osc_midi_driver\b", re.IGNORECASE)),
    ("osc_bypass", re.compile(r"\bosc_bypass\b", re.IGNORECASE)),
    ("rpc_bypass", re.compile(r"\brpc_bypass\b", re.IGNORECASE)),
    ("private_osc", re.compile(r"\bprivate_osc\b", re.IGNORECASE)),
    ("private_rpc", re.compile(r"\bprivate_rpc\b", re.IGNORECASE)),
    ("send_osc", re.compile(r"\bsend_osc\b", re.IGNORECASE)),
    ("osc_client", re.compile(r"\bosc_client\b", re.IGNORECASE)),
    ("osc_uri", re.compile(r"osc://", re.IGNORECASE)),
    ("wm_settext", re.compile(r"\bwm_settext\b", re.IGNORECASE)),
    ("bpy_bypass", re.compile(r"\bbpy\b", re.IGNORECASE)),
    ("runtime_evaluate", re.compile(r"runtime\.evaluate", re.IGNORECASE)),
)


def _utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _flatten_strings(value: Any) -> list[str]:
    out: list[str] = []
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, Mapping):
        for k, v in value.items():
            out.extend(_flatten_strings(k))
            out.extend(_flatten_strings(v))
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            out.extend(_flatten_strings(item))
    return out


def _detect_banned_daw_shortcuts(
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
        texts.extend(_flatten_strings(payload))

    hits: list[str] = []
    for text in texts:
        for name, pattern in BANNED_DAW_SHORTCUT_PATTERNS:
            if pattern.search(text) and name not in hits:
                hits.append(name)
    return hits


def validate_daw_display(display: int) -> int:
    """Enforce Desktop-1 isolation: display index must be >= 2."""
    if isinstance(display, bool) or not isinstance(display, int):
        raise TypeError(f"display must be an integer >= 2, got {display!r}")
    if display < 2:
        raise ValueError(
            f"display must be >= 2 to preserve Desktop-1 isolation, got {display}"
        )
    return display


def _find_enclosing_git_root(path: Path) -> Path | None:
    cur = path
    for anc in (cur, *cur.parents):
        marker = anc / ".git"
        try:
            if marker.exists() or os.path.lexists(marker):
                return anc
        except OSError:
            continue
    return None


def validate_daw_output_path(
    path: str | Path,
    *,
    repo_root: str | Path | None = None,
) -> Path:
    """Enforce privacy rail on DAW output/capture paths.

    - Rejects any ``..`` path traversal segment with ``PrivatePathViolationError``.
    - Any path inside a git repository or worktree MUST reside under
      ``.ops/captures/`` or ``.ops/receipts/``.
    - Paths completely outside git repos (e.g., pytest ``tmp_path``) are allowed.
    """
    raw = str(path)
    if not raw.strip():
        raise PrivatePathViolationError("Output path must not be empty")
    if ".." in _TRAVERSAL_SPLIT_RE.split(raw) or ".." in Path(raw).parts:
        raise PrivatePathViolationError(
            f"Path traversal '..' is forbidden in DAW output path: {raw!r}"
        )

    base = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    candidate = Path(path)
    resolved = candidate.resolve() if candidate.is_absolute() else (base / candidate).resolve()

    git_root = _find_enclosing_git_root(resolved)
    if git_root is not None:
        try:
            rel = resolved.relative_to(git_root)
        except ValueError:
            rel = None
        if rel is not None:
            parts = rel.parts
            allowed = len(parts) >= 2 and parts[0] == ".ops" and parts[1] in ("captures", "receipts")
            if not allowed:
                raise PrivatePathViolationError(
                    f"DAW output path inside git repo must be under .ops/captures/ or "
                    f".ops/receipts/, got: {resolved}"
                )
    return resolved


def assert_daw_action_pure(
    *,
    input_backend: str,
    action_kind: str,
    before_png: bytes | None,
    after_png: bytes | None,
    command: str | Sequence[str] | None = None,
    payload: Mapping[str, Any] | None = None,
    min_changed_ratio: float = 0.0001,
) -> InputPurityCheckResult:
    """Fail-closed DAW Canon Law 1 purity check.

    Checks ``BANNED_DAW_SHORTCUT_PATTERNS`` first and delegates to
    :func:`input_purity_gate` for backend, action, and pixel-delta verification.
    """
    hits = _detect_banned_daw_shortcuts(command=command, payload=payload)
    if hits:
        raise InputPurityViolationError(
            f"Banned DAW shortcut(s) detected and rejected fail-closed: {', '.join(hits)}",
            violation_code="BANNED_DAW_SHORTCUT_DETECTED",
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


@dataclass(frozen=True)
class WavAnalysisResult:
    """Result of pure-stdlib WAV audio integrity and spectral verification."""

    valid: bool
    reason: str
    sample_rate: int
    channels: int
    sample_width: int
    frame_count: int
    duration_seconds: float
    rms_dbfs: float
    peak_amplitude: float
    dc_offset: float
    spectral_energy_ratio: float
    dominant_freq_hz: float
    sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": bool(self.valid),
            "reason": self.reason,
            "sample_rate": int(self.sample_rate),
            "channels": int(self.channels),
            "sample_width": int(self.sample_width),
            "frame_count": int(self.frame_count),
            "duration_seconds": round(float(self.duration_seconds), 6),
            "rms_dbfs": round(float(self.rms_dbfs), 4) if math.isfinite(self.rms_dbfs) else float("-inf"),
            "peak_amplitude": round(float(self.peak_amplitude), 6),
            "dc_offset": round(float(self.dc_offset), 6),
            "spectral_energy_ratio": round(float(self.spectral_energy_ratio), 6),
            "dominant_freq_hz": round(float(self.dominant_freq_hz), 3),
            "sha256": self.sha256,
        }


def _decode_mono_samples(raw_frames: bytes, channels: int, sample_width: int) -> list[float]:
    """Decode PCM frames into normalized mono samples in [-1.0, 1.0]."""
    if sample_width == 1:
        total = len(raw_frames)
        step = channels
        return [((raw_frames[i] - 128) / 128.0) for i in range(0, total - (total % step), step)]
    if sample_width == 2:
        sample_count = len(raw_frames) // 2
        unpacked = struct.unpack(f"<{sample_count}h", raw_frames[: sample_count * 2])
        return [unpacked[i] / 32768.0 for i in range(0, sample_count - (sample_count % channels), channels)]
    if sample_width == 3:
        frame_bytes = 3 * channels
        n_frames = len(raw_frames) // frame_bytes
        out: list[float] = []
        for idx in range(n_frames):
            base = idx * frame_bytes
            b0, b1, b2 = raw_frames[base], raw_frames[base + 1], raw_frames[base + 2]
            val = b0 | (b1 << 8) | (b2 << 16)
            if val & 0x800000:
                val -= 0x1000000
            out.append(val / 8388608.0)
        return out
    if sample_width == 4:
        sample_count = len(raw_frames) // 4
        unpacked = struct.unpack(f"<{sample_count}i", raw_frames[: sample_count * 4])
        return [unpacked[i] / 2147483648.0 for i in range(0, sample_count - (sample_count % channels), channels)]
    return []


def _compute_dft_spectrum(
    samples: Sequence[float],
    sample_rate: int,
    max_bins_samples: int = 512,
) -> tuple[float, float]:
    """Compute (spectral_energy_ratio, dominant_freq_hz) using pure-stdlib DFT.

    ``spectral_energy_ratio`` is the ratio of non-DC AC spectral energy to total
    energy (DC + AC) over the analyzed window.
    """
    n = min(len(samples), max_bins_samples)
    if n < 2 or sample_rate <= 0:
        return (0.0, 0.0)
    window = samples[:n]

    dc_energy = 0.0
    ac_energy = 0.0
    dominant_mag_sq = 0.0
    dominant_bin = 0
    half = n // 2
    two_pi_over_n = 2.0 * math.pi / n

    for k in range(half + 1):
        re_sum = 0.0
        im_sum = 0.0
        angle_step = two_pi_over_n * k
        for t, s in enumerate(window):
            angle = angle_step * t
            re_sum += s * math.cos(angle)
            im_sum -= s * math.sin(angle)
        mag_sq = re_sum * re_sum + im_sum * im_sum
        if k == 0:
            dc_energy += mag_sq
        else:
            weight = 2.0 if (k < half or n % 2 == 1) else 1.0
            weighted = mag_sq * weight
            ac_energy += weighted
            if weighted > dominant_mag_sq:
                dominant_mag_sq = weighted
                dominant_bin = k

    total_energy = dc_energy + ac_energy
    if total_energy <= 0.0:
        return (0.0, 0.0)
    ratio = ac_energy / total_energy
    dom_freq = (dominant_bin * sample_rate) / n
    return (ratio, dom_freq)


def _invalid_wav_result(reason: str, sha256: str = "") -> WavAnalysisResult:
    return WavAnalysisResult(
        valid=False,
        reason=reason,
        sample_rate=0,
        channels=0,
        sample_width=0,
        frame_count=0,
        duration_seconds=0.0,
        rms_dbfs=float("-inf"),
        peak_amplitude=0.0,
        dc_offset=0.0,
        spectral_energy_ratio=0.0,
        dominant_freq_hz=0.0,
        sha256=sha256,
    )


def verify_wav_audio(
    wav_path: str | Path,
    *,
    min_duration_s: float = 0.05,
    max_duration_s: float = 600.0,
    min_rms_dbfs: float = -60.0,
    min_spectral_energy_ratio: float = 0.05,
) -> WavAnalysisResult:
    """Verify a WAV file contains real, non-silent, non-DC audio using pure stdlib."""
    path = Path(wav_path)
    if not path.is_file():
        return _invalid_wav_result(f"wav_file_not_found: {path}")

    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        return _invalid_wav_result(f"wav_read_error: {exc}")

    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    if len(raw_bytes) < 44 or raw_bytes[:4] != b"RIFF" or raw_bytes[8:12] != b"WAVE":
        return _invalid_wav_result("invalid_riff_wave_header", sha256=sha256)

    try:
        with wave.open(str(path), "rb") as wf:
            channels = int(wf.getnchannels())
            sample_width = int(wf.getsampwidth())
            sample_rate = int(wf.getframerate())
            frame_count = int(wf.getnframes())
            raw_frames = wf.readframes(frame_count)
    except (wave.Error, EOFError, OSError, struct.error) as exc:
        return _invalid_wav_result(f"corrupt_wav: {exc}", sha256=sha256)

    if sample_rate <= 0:
        return _invalid_wav_result(f"invalid_sample_rate: {sample_rate}", sha256=sha256)
    if channels < 1:
        return _invalid_wav_result(f"invalid_channels: {channels}", sha256=sha256)
    if sample_width not in (1, 2, 3, 4):
        return _invalid_wav_result(f"unsupported_sample_width: {sample_width}", sha256=sha256)
    if frame_count <= 0:
        return _invalid_wav_result("empty_frame_count", sha256=sha256)

    expected_min_bytes = frame_count * channels * sample_width
    if len(raw_frames) < expected_min_bytes:
        return _invalid_wav_result(
            f"truncated_wav_data: got {len(raw_frames)} bytes, expected {expected_min_bytes}",
            sha256=sha256,
        )

    duration_s = frame_count / float(sample_rate)
    samples = _decode_mono_samples(raw_frames, channels, sample_width)
    if not samples:
        return _invalid_wav_result("no_decoded_samples", sha256=sha256)

    n = len(samples)
    dc_offset = sum(samples) / n
    peak = max(abs(s) for s in samples)
    ac_sq_sum = sum((s - dc_offset) ** 2 for s in samples)
    ac_rms = math.sqrt(ac_sq_sum / n)
    rms_dbfs = 20.0 * math.log10(ac_rms) if ac_rms > 0.0 else float("-inf")
    spectral_ratio, dominant_freq = _compute_dft_spectrum(samples, sample_rate)

    valid = True
    reason = "verified"
    if duration_s < min_duration_s:
        valid = False
        reason = f"duration_too_short: {duration_s:.4f}s < {min_duration_s:.4f}s"
    elif duration_s > max_duration_s:
        valid = False
        reason = f"duration_too_long: {duration_s:.4f}s > {max_duration_s:.4f}s"
    elif rms_dbfs < min_rms_dbfs:
        valid = False
        reason = f"audio_silent_or_dc_only: rms_dbfs={rms_dbfs:.2f} < {min_rms_dbfs:.2f}"
    elif spectral_ratio < min_spectral_energy_ratio:
        valid = False
        reason = (
            f"insufficient_spectral_energy: ratio={spectral_ratio:.4f} "
            f"< {min_spectral_energy_ratio:.4f}"
        )

    return WavAnalysisResult(
        valid=valid,
        reason=reason,
        sample_rate=sample_rate,
        channels=channels,
        sample_width=sample_width,
        frame_count=frame_count,
        duration_seconds=duration_s,
        rms_dbfs=rms_dbfs,
        peak_amplitude=peak,
        dc_offset=dc_offset,
        spectral_energy_ratio=spectral_ratio,
        dominant_freq_hz=dominant_freq,
        sha256=sha256,
    )


@dataclass(frozen=True)
class DawGuiAction:
    """Single pure OS hardware-input action in a DAW GUI crucible workflow."""

    step_name: str
    action_kind: str
    input_backend: str
    description: str
    hotkey_or_coords: str
    payload: dict[str, Any]


def build_standard_daw_workflow(
    daw: str = "reaper",
    input_backend: str = "x11_xtest",
) -> list[DawGuiAction]:
    """Build the canonical 5-step pure hardware-input DAW workflow."""
    daw_key = daw.lower().strip()
    if daw_key not in SUPPORTED_DAWS:
        raise ValueError(f"Unsupported DAW {daw!r}; expected one of {SUPPORTED_DAWS}")

    return [
        DawGuiAction(
            step_name="new_track",
            action_kind="key_chord",
            input_backend=input_backend,
            description=f"Create new track in {daw_key} via Ctrl+T",
            hotkey_or_coords="Ctrl+T",
            payload={"daw": daw_key, "keys": ["ctrl", "t"]},
        ),
        DawGuiAction(
            step_name="midi_piano_roll_click",
            action_kind="mouse_click",
            input_backend=input_backend,
            description=f"Insert MIDI note in {daw_key} piano roll via hardware click",
            hotkey_or_coords="click(480,320)",
            payload={"daw": daw_key, "x": 480, "y": 320, "button": "left"},
        ),
        DawGuiAction(
            step_name="fader_drag",
            action_kind="mouse_drag",
            input_backend=input_backend,
            description=f"Adjust mixer fader in {daw_key} via hardware drag",
            hotkey_or_coords="drag(120,420->120,360)",
            payload={"daw": daw_key, "from": [120, 420], "to": [120, 360]},
        ),
        DawGuiAction(
            step_name="transport_play",
            action_kind="key_press",
            input_backend=input_backend,
            description=f"Start/stop transport playback in {daw_key} via Space",
            hotkey_or_coords="Space",
            payload={"daw": daw_key, "key": "space"},
        ),
        DawGuiAction(
            step_name="render_dialog_open",
            action_kind="key_chord",
            input_backend=input_backend,
            description=f"Open render dialog in {daw_key} via Ctrl+Alt+R",
            hotkey_or_coords="Ctrl+Alt+R",
            payload={"daw": daw_key, "keys": ["ctrl", "alt", "r"]},
        ),
    ]


def probe_daw_gui_host(
    *,
    daw: str = "reaper",
    display: int = 2,
) -> dict[str, Any]:
    """Probe host OS RAM/CPU/GPU headroom, dynamic seat capacity, cursor, and DAW binaries."""
    validate_daw_display(display)
    daw_key = daw.lower().strip()
    if daw_key not in SUPPORTED_DAWS:
        raise ValueError(f"Unsupported DAW {daw!r}; expected one of {SUPPORTED_DAWS}")

    cpu_count = os.cpu_count() or 1
    mem_total, mem_avail = _detect_host_memory_bytes()
    gpu_available, gpu_details = _probe_gpu()
    telemetry = HostResourceTelemetry(
        docker_version=None,
        cpu_count=cpu_count,
        mem_total_bytes=mem_total,
        mem_available_bytes=mem_avail,
        gpu_available=gpu_available,
        gpu_details=gpu_details,
    )
    capacity = compute_dynamic_seat_capacity(
        mem_available_bytes=mem_avail,
        cpu_count=cpu_count,
    )
    installed_daws = {name: shutil.which(name) for name in SUPPORTED_DAWS}
    return {
        "daw": daw_key,
        "display": display,
        "desktop1_isolated": True,
        "telemetry": telemetry.to_dict(),
        "dynamic_seat_capacity": capacity,
        "installed_daws": installed_daws,
        "selected_daw_binary": installed_daws.get(daw_key),
        "host_cursor_pos": get_host_cursor_pos(),
        "timestamp_utc": _utc_now_iso(),
    }


def run_daw_gui_crucible(
    *,
    daw: str = "reaper",
    display: int = 2,
    output_path: str | Path = DEFAULT_RECEIPT_PATH,
    capture_dir: str | Path = DEFAULT_CAPTURE_DIR,
    wav_path: str | Path | None = None,
    step_executor: Callable[..., tuple[bytes, bytes]] | None = None,
    input_backend: str = "x11_xtest",
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Run the fail-closed Canon Law 1 DAW GUI hardware-input crucible."""
    validate_daw_display(display)
    daw_key = daw.lower().strip()
    if daw_key not in SUPPORTED_DAWS:
        raise ValueError(f"Unsupported DAW {daw!r}; expected one of {SUPPORTED_DAWS}")

    resolved_output = validate_daw_output_path(output_path, repo_root=repo_root)
    resolved_capture = validate_daw_output_path(capture_dir, repo_root=repo_root)
    resolved_output.parent.mkdir(parents=True, exist_ok=True)
    resolved_capture.mkdir(parents=True, exist_ok=True)

    probe = probe_daw_gui_host(daw=daw_key, display=display)
    workflow = build_standard_daw_workflow(daw=daw_key, input_backend=input_backend)
    chain = PurityReceiptChain(run_id=f"daw-gui-{daw_key}-d{display}")

    steps_completed: list[str] = []
    passed = True
    failure_reason: str | None = None

    if step_executor is None:
        passed = False
        failure_reason = "no_step_executor_provided"
    else:
        for action in workflow:
            before_png, after_png = step_executor(action)
            purity_result = assert_daw_action_pure(
                input_backend=action.input_backend,
                action_kind=action.action_kind,
                before_png=before_png,
                after_png=after_png,
                payload=action.payload,
            )
            chain.append(
                app_id=f"daw:{daw_key}",
                purity_result=purity_result,
                preemption_state={
                    "preempted": False,
                    "focus_stolen": False,
                    "cursor_stolen": False,
                    "display": display,
                },
            )
            steps_completed.append(action.step_name)

    chain_dict = chain.to_dict()
    chain_verified, chain_reason = verify_purity_receipt_chain(chain_dict)
    if not chain_verified:
        passed = False
        failure_reason = f"purity_chain_verification_failed: {chain_reason}"

    wav_result: dict[str, Any] | None = None
    if wav_path is not None:
        analysis = verify_wav_audio(wav_path)
        wav_result = analysis.to_dict()
        if not analysis.valid:
            passed = False
            failure_reason = failure_reason or f"wav_verification_failed: {analysis.reason}"

    receipt: dict[str, Any] = {
        "schema_version": "1.0",
        "daw": daw_key,
        "display": display,
        "desktop1_isolated": True,
        "input_backend": input_backend,
        "passed": bool(passed),
        "failure_reason": failure_reason,
        "steps_completed": steps_completed,
        "steps_expected": [a.step_name for a in workflow],
        "purity_chain": chain_dict,
        "purity_chain_verified": chain_verified,
        "purity_chain_reason": chain_reason,
        "wav_verification": wav_result,
        "host_probe": probe,
        "capture_dir": str(resolved_capture),
        "output_path": str(resolved_output),
        "timestamp_utc": _utc_now_iso(),
    }

    resolved_output.write_text(json.dumps(receipt, indent=2, sort_keys=True), encoding="utf-8")
    return receipt
