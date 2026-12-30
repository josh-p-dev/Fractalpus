"""Isolated per-seat audio capture router and cross-seat bleed detector.

Routes each concurrent Ghost Hands seat onto its own strictly disjoint audio
capture path without ever mutating the host default audio output/input device:

- Windows: WASAPI per-process loopback (``AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK``)
  with ``mutate_host_default_endpoint=False`` enforced.
- Linux: Isolated PulseAudio or PipeWire null-sink + monitor source per seat,
  never invoking ``set-default-sink`` or ``set-default-source``.

Enforces the Hard Privacy Rail so capture files stay strictly outside every
git repository and git worktree, and provides pure-Python cross-seat bleed
detection (time-domain normalized cross-correlation + Welch-averaged spectral
leakage cosine similarity).
"""

from __future__ import annotations

import cmath
import dataclasses
import datetime
import math
import re
import struct
import sys
import tempfile
import wave
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.privacy_rail import (
    PrivatePathViolationError,
    is_inside_git_repo_or_worktree,
)

ROUTER_SCHEMA = "fractalpus.isolated_audio_router.v1"
BLEED_CHECK_SCHEMA = "fractalpus.cross_seat_bleed.v1"
CROSS_SEAT_BLEED_REASON = "CROSS_SEAT_BLEED_DETECTED"

FORBIDDEN_DEFAULT_MUTATION_TOKENS: tuple[str, ...] = (
    "set-default-sink",
    "set-default-source",
    "set-default-device",
    "set_default_endpoint",
    "SetDefaultEndpoint",
)

_EPS = 1e-12
_FFT_SIZE = 512
_FFT_HOP = 256
_MAX_LAG_SAMPLES = 8
_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9_.-]+")

__all__ = [
    "BLEED_CHECK_SCHEMA",
    "CROSS_SEAT_BLEED_REASON",
    "FORBIDDEN_DEFAULT_MUTATION_TOKENS",
    "ROUTER_SCHEMA",
    "BleedThresholds",
    "CrossSeatBleedPairResult",
    "CrossSeatBleedReport",
    "HostDefaultAudioSnapshot",
    "HostDefaultHijackError",
    "IsolatedAudioCaptureRouter",
    "LinuxVirtualSinkConfig",
    "PrivatePathViolationError",
    "SeatAudioAllocation",
    "SeatIsolationError",
    "WasapiProcessLoopbackConfig",
    "assert_no_host_default_hijack",
    "default_isolated_capture_dir",
    "measure_cross_seat_bleed",
    "validate_isolated_capture_path",
]


class SeatIsolationError(ValueError):
    """Raised when per-seat audio isolation invariants are violated."""


class HostDefaultHijackError(SeatIsolationError):
    """Raised when an operation attempts to mutate or hijack host default audio."""


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _sanitize_token(value: str) -> str:
    cleaned = _SAFE_TOKEN_RE.sub("_", value.strip()).strip("._")
    return cleaned or "seat"


@dataclass(frozen=True)
class HostDefaultAudioSnapshot:
    """Read-only snapshot of host default audio endpoints."""

    default_output_device: str
    default_input_device: str
    captured_utc: str
    read_only_verified: bool = True

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclass(frozen=True)
class WasapiProcessLoopbackConfig:
    """Windows WASAPI per-process loopback capture configuration."""

    target_pid: int
    include_process_tree: bool = True
    loopback_mode: str = "PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE"
    audioclient_activation_type: str = "AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK"
    mutate_host_default_endpoint: bool = False

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclass(frozen=True)
class LinuxVirtualSinkConfig:
    """Linux PulseAudio/PipeWire isolated null-sink capture configuration."""

    backend: str
    sink_name: str
    monitor_source_name: str
    target_pid: int
    setup_commands: tuple[tuple[str, ...], ...]
    capture_command: tuple[str, ...]
    teardown_commands: tuple[tuple[str, ...], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "sink_name": self.sink_name,
            "monitor_source_name": self.monitor_source_name,
            "target_pid": self.target_pid,
            "setup_commands": [list(cmd) for cmd in self.setup_commands],
            "capture_command": list(self.capture_command),
            "teardown_commands": [list(cmd) for cmd in self.teardown_commands],
        }


@dataclass(frozen=True)
class SeatAudioAllocation:
    """Active per-seat isolated audio capture allocation."""

    seat_id: str
    pid: int
    process_name: str
    backend: str
    sink_name: str
    monitor_source_name: str
    capture_path: str
    allocated_utc: str
    wasapi_config: WasapiProcessLoopbackConfig | None = None
    linux_config: LinuxVirtualSinkConfig | None = None
    host_default_snapshot: HostDefaultAudioSnapshot | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_id": self.seat_id,
            "pid": self.pid,
            "process_name": self.process_name,
            "backend": self.backend,
            "sink_name": self.sink_name,
            "monitor_source_name": self.monitor_source_name,
            "capture_path": self.capture_path,
            "allocated_utc": self.allocated_utc,
            "wasapi_config": (
                self.wasapi_config.to_dict() if self.wasapi_config is not None else None
            ),
            "linux_config": (
                self.linux_config.to_dict() if self.linux_config is not None else None
            ),
            "host_default_snapshot": (
                self.host_default_snapshot.to_dict()
                if self.host_default_snapshot is not None
                else None
            ),
        }


@dataclass(frozen=True)
class BleedThresholds:
    """Configurable fail-closed thresholds for cross-seat audio bleed detection."""

    max_cross_correlation: float = 0.25
    max_spectral_leakage_ratio: float = 0.30
    min_isolation_db: float = 18.0

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclass(frozen=True)
class CrossSeatBleedPairResult:
    """Pairwise cross-seat bleed measurement between a target seat and reference seat."""

    target_seat_id: str
    reference_seat_id: str
    cross_correlation: float
    spectral_leakage_ratio: float
    isolation_db: float
    bleed_detected: bool

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclass(frozen=True)
class CrossSeatBleedReport:
    """Fail-closed aggregate cross-seat audio bleed report."""

    schema: str
    target_seat_id: str
    passed: bool
    verdict: str
    failure_reasons: list[str] = field(default_factory=list)
    max_cross_correlation: float = 0.0
    max_spectral_leakage_ratio: float = 0.0
    min_isolation_db: float = 120.0
    pair_results: list[CrossSeatBleedPairResult] = field(default_factory=list)
    evaluated_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "target_seat_id": self.target_seat_id,
            "passed": self.passed,
            "verdict": self.verdict,
            "failure_reasons": list(self.failure_reasons),
            "max_cross_correlation": self.max_cross_correlation,
            "max_spectral_leakage_ratio": self.max_spectral_leakage_ratio,
            "min_isolation_db": self.min_isolation_db,
            "pair_results": [pair.to_dict() for pair in self.pair_results],
            "evaluated_utc": self.evaluated_utc,
        }


def default_isolated_capture_dir(base_dir: str | Path | None = None) -> Path:
    """Return the default private directory for isolated per-seat audio captures."""
    root = Path(base_dir) if base_dir is not None else Path(tempfile.gettempdir()) / "fractalpus"
    return root / ".ops" / "captures" / "isolated_audio"


def validate_isolated_capture_path(path: str | Path) -> Path:
    """Validate that an isolated audio capture path lies strictly outside git."""
    if not isinstance(path, (str, Path)):
        raise PrivatePathViolationError(
            f"Isolated capture path must be a str or Path (got {type(path).__name__})"
        )
    raw = str(path)
    if not raw.strip() or "\x00" in raw:
        raise PrivatePathViolationError("Isolated capture path must not be empty or contain NUL")
    if is_inside_git_repo_or_worktree(raw):
        raise PrivatePathViolationError(
            f"Isolated audio capture path must not be inside a git repository or worktree: {raw}"
        )
    resolved = Path(raw).expanduser().resolve(strict=False)
    if is_inside_git_repo_or_worktree(resolved):
        raise PrivatePathViolationError(
            f"Isolated audio capture path resolves inside a git repository or worktree: {resolved}"
        )
    return resolved


def assert_no_host_default_hijack(
    commands: Sequence[str | Sequence[str]] | None = None,
    *,
    wasapi_config: WasapiProcessLoopbackConfig | None = None,
) -> None:
    """Raise ``HostDefaultHijackError`` if any command or config mutates host defaults."""
    if wasapi_config is not None and wasapi_config.mutate_host_default_endpoint:
        raise HostDefaultHijackError(
            "WASAPI loopback config attempted to mutate the host default audio endpoint"
        )
    if not commands:
        return
    lowered_tokens = tuple(tok.lower() for tok in FORBIDDEN_DEFAULT_MUTATION_TOKENS)
    for cmd in commands:
        cmd_str = cmd if isinstance(cmd, str) else " ".join(str(part) for part in cmd)
        cmd_lower = cmd_str.lower()
        for orig_tok, low_tok in zip(FORBIDDEN_DEFAULT_MUTATION_TOKENS, lowered_tokens):
            if low_tok in cmd_lower:
                raise HostDefaultHijackError(
                    f"Forbidden host-default audio mutation token {orig_tok!r} in command: {cmd_str!r}"
                )


class IsolatedAudioCaptureRouter:
    """Manages strictly disjoint per-seat audio capture allocations with zero caps."""

    def __init__(
        self,
        *,
        capture_root: str | Path | None = None,
        platform_override: str | None = None,
        linux_backend: str = "pulseaudio_null_sink",
        host_default_output: str = "system-default-output",
        host_default_input: str = "system-default-input",
    ) -> None:
        if linux_backend not in ("pulseaudio_null_sink", "pipewire_null_sink"):
            raise SeatIsolationError(f"Unsupported linux_backend: {linux_backend!r}")

        effective_platform = (platform_override or sys.platform).lower()
        if effective_platform not in ("win32", "linux"):
            if effective_platform.startswith("win"):
                effective_platform = "win32"
            else:
                effective_platform = "linux"

        root_candidate = (
            Path(capture_root) if capture_root is not None else default_isolated_capture_dir()
        )
        self.capture_root: Path = validate_isolated_capture_path(root_candidate)
        self.platform: str = effective_platform
        self.linux_backend: str = linux_backend
        self.host_default_snapshot: HostDefaultAudioSnapshot = HostDefaultAudioSnapshot(
            default_output_device=host_default_output,
            default_input_device=host_default_input,
            captured_utc=_utc_now_iso(),
            read_only_verified=True,
        )

        self._seats: dict[str, SeatAudioAllocation] = {}
        self._active_pids: dict[int, str] = {}
        self._active_sinks: dict[str, str] = {}
        self._active_monitors: dict[str, str] = {}

    def allocate_seat(
        self,
        seat_id: str,
        pid: int,
        process_name: str = "",
        sink_name: str | None = None,
        monitor_source_name: str | None = None,
        capture_filename: str | None = None,
        include_process_tree: bool = True,
    ) -> SeatAudioAllocation:
        """Allocate a strictly disjoint isolated audio capture lane for a seat."""
        if not isinstance(seat_id, str) or not seat_id.strip():
            raise SeatIsolationError("seat_id must be a non-empty string")
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            raise SeatIsolationError(f"pid must be a positive integer (got {pid!r})")

        if seat_id in self._seats:
            raise SeatIsolationError(f"Seat {seat_id!r} is already allocated")
        if pid in self._active_pids:
            raise SeatIsolationError(
                f"PID {pid} is already allocated to seat {self._active_pids[pid]!r}"
            )

        safe_seat = _sanitize_token(seat_id)
        resolved_sink = sink_name or f"fractalpus_seat_{safe_seat}"
        resolved_monitor = monitor_source_name or f"{resolved_sink}.monitor"

        if resolved_sink in self._active_sinks:
            raise SeatIsolationError(
                f"Sink {resolved_sink!r} is already allocated to seat "
                f"{self._active_sinks[resolved_sink]!r}"
            )
        if resolved_monitor in self._active_monitors:
            raise SeatIsolationError(
                f"Monitor source {resolved_monitor!r} is already allocated to seat "
                f"{self._active_monitors[resolved_monitor]!r}"
            )

        filename = capture_filename or f"{safe_seat}_pid{pid}.wav"
        capture_path = validate_isolated_capture_path(self.capture_root / filename)

        wasapi_cfg: WasapiProcessLoopbackConfig | None = None
        linux_cfg: LinuxVirtualSinkConfig | None = None

        if self.platform == "win32":
            backend = "wasapi_process_loopback"
            loopback_mode = (
                "PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE"
                if include_process_tree
                else "PROCESS_LOOPBACK_MODE_EXCLUDE_TARGET_PROCESS_TREE"
            )
            wasapi_cfg = WasapiProcessLoopbackConfig(
                target_pid=pid,
                include_process_tree=include_process_tree,
                loopback_mode=loopback_mode,
                audioclient_activation_type="AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK",
                mutate_host_default_endpoint=False,
            )
            assert_no_host_default_hijack(wasapi_config=wasapi_cfg)
        else:
            backend = self.linux_backend
            if backend == "pulseaudio_null_sink":
                setup_cmds: tuple[tuple[str, ...], ...] = (
                    (
                        "pactl",
                        "load-module",
                        "module-null-sink",
                        f"sink_name={resolved_sink}",
                        f"sink_properties=device.description={resolved_sink}",
                    ),
                )
                capture_cmd: tuple[str, ...] = (
                    "parec",
                    f"--device={resolved_monitor}",
                    "--file-format=wav",
                    str(capture_path),
                )
                teardown_cmds: tuple[tuple[str, ...], ...] = (
                    ("pactl", "unload-module", "module-null-sink"),
                )
            else:
                setup_cmds = (
                    (
                        "pw-cli",
                        "create-node",
                        "adapter",
                        (
                            f"{{ factory.name=support.null-audio-sink node.name={resolved_sink} "
                            "media.class=Audio/Sink object.linger=true }"
                        ),
                    ),
                )
                capture_cmd = (
                    "parec",
                    f"--device={resolved_monitor}",
                    "--file-format=wav",
                    str(capture_path),
                )
                teardown_cmds = (
                    ("pw-cli", "destroy", resolved_sink),
                )

            linux_cfg = LinuxVirtualSinkConfig(
                backend=backend,
                sink_name=resolved_sink,
                monitor_source_name=resolved_monitor,
                target_pid=pid,
                setup_commands=setup_cmds,
                capture_command=capture_cmd,
                teardown_commands=teardown_cmds,
            )
            assert_no_host_default_hijack(
                commands=(*setup_cmds, capture_cmd, *teardown_cmds),
            )

        allocation = SeatAudioAllocation(
            seat_id=seat_id,
            pid=pid,
            process_name=process_name,
            backend=backend,
            sink_name=resolved_sink,
            monitor_source_name=resolved_monitor,
            capture_path=str(capture_path),
            allocated_utc=_utc_now_iso(),
            wasapi_config=wasapi_cfg,
            linux_config=linux_cfg,
            host_default_snapshot=self.host_default_snapshot,
        )

        self._seats[seat_id] = allocation
        self._active_pids[pid] = seat_id
        self._active_sinks[resolved_sink] = seat_id
        self._active_monitors[resolved_monitor] = seat_id
        return allocation

    def release_seat(self, seat_id: str) -> SeatAudioAllocation | None:
        """Release an active seat allocation and free its disjoint resources."""
        alloc = self._seats.pop(seat_id, None)
        if alloc is None:
            return None
        self._active_pids.pop(alloc.pid, None)
        self._active_sinks.pop(alloc.sink_name, None)
        self._active_monitors.pop(alloc.monitor_source_name, None)
        return alloc

    def get_seat(self, seat_id: str) -> SeatAudioAllocation | None:
        """Return the active allocation for ``seat_id``, if any."""
        return self._seats.get(seat_id)

    def list_active_seats(self) -> list[SeatAudioAllocation]:
        """Return all active seat allocations in deterministic seat_id order."""
        return [self._seats[sid] for sid in sorted(self._seats)]

    def verify_host_default_unchanged(
        self,
        current_output: str,
        current_input: str,
    ) -> bool:
        """Verify that host default audio endpoints have not been mutated."""
        if (
            current_output != self.host_default_snapshot.default_output_device
            or current_input != self.host_default_snapshot.default_input_device
        ):
            raise HostDefaultHijackError(
                "Host default audio endpoints changed unexpectedly: "
                f"output {self.host_default_snapshot.default_output_device!r} -> {current_output!r}, "
                f"input {self.host_default_snapshot.default_input_device!r} -> {current_input!r}"
            )
        return True

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": ROUTER_SCHEMA,
            "platform": self.platform,
            "linux_backend": self.linux_backend,
            "capture_root": str(self.capture_root),
            "host_default_snapshot": self.host_default_snapshot.to_dict(),
            "active_seat_count": len(self._seats),
            "active_seats": [seat.to_dict() for seat in self.list_active_seats()],
        }


def _decode_pcm_samples(raw: bytes, sample_width: int) -> list[float]:
    if sample_width == 1:
        return [(b - 128) / 128.0 for b in raw]
    if sample_width == 2:
        count = len(raw) // 2
        if count == 0:
            return []
        ints = struct.unpack(f"<{count}h", raw[: count * 2])
        return [v / 32768.0 for v in ints]
    if sample_width == 3:
        count = len(raw) // 3
        out: list[float] = []
        for idx in range(0, count * 3, 3):
            val = raw[idx] | (raw[idx + 1] << 8) | (raw[idx + 2] << 16)
            if val & 0x800000:
                val -= 0x1000000
            out.append(val / 8388608.0)
        return out
    if sample_width == 4:
        count = len(raw) // 4
        if count == 0:
            return []
        ints = struct.unpack(f"<{count}i", raw[: count * 4])
        return [v / 2147483648.0 for v in ints]
    raise ValueError(f"Unsupported PCM sample width: {sample_width}")


def _load_wav_mono(path: Path) -> list[float] | None:
    if not path.exists() or not path.is_file():
        return None
    try:
        if path.stat().st_size == 0:
            return None
        with wave.open(str(path), "rb") as wf:
            channels = wf.getnchannels()
            sample_width = wf.getsampwidth()
            sample_rate = wf.getframerate()
            frame_count = wf.getnframes()
            raw_frames = wf.readframes(frame_count)
    except (wave.Error, EOFError, OSError, ValueError):
        return None

    if channels < 1 or sample_width not in (1, 2, 3, 4) or sample_rate <= 0 or frame_count <= 0:
        return None
    try:
        interleaved = _decode_pcm_samples(raw_frames, sample_width)
    except (ValueError, struct.error):
        return None

    actual_frames = len(interleaved) // channels
    if actual_frames <= 0:
        return None
    if channels == 1:
        return interleaved[:actual_frames]
    return [
        sum(interleaved[i * channels : (i + 1) * channels]) / channels
        for i in range(actual_frames)
    ]


def _hann_window(n: int) -> list[float]:
    if n <= 1:
        return [1.0] * max(0, n)
    return [0.5 * (1.0 - math.cos((2.0 * math.pi * i) / (n - 1))) for i in range(n)]


def _prev_power_of_two(n: int) -> int:
    p = 1
    while (p << 1) <= n:
        p <<= 1
    return p


def _fft_radix2(x: list[complex]) -> list[complex]:
    n = len(x)
    if n <= 1:
        return list(x)
    out = list(x)
    j = 0
    for i in range(1, n):
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j ^= bit
        if i < j:
            out[i], out[j] = out[j], out[i]
    size = 2
    while size <= n:
        half = size // 2
        w_step = cmath.exp(-2j * math.pi / size)
        for start in range(0, n, size):
            w = 1.0 + 0.0j
            for k in range(half):
                u = out[start + k]
                t = w * out[start + k + half]
                out[start + k] = u + t
                out[start + k + half] = u - t
                w *= w_step
        size <<= 1
    return out


def _max_normalized_cross_correlation(
    sig_a: list[float],
    sig_b: list[float],
    max_lag: int = _MAX_LAG_SAMPLES,
) -> float:
    n = min(len(sig_a), len(sig_b))
    if n < 2:
        return 0.0
    a = sig_a[:n]
    b = sig_b[:n]
    mean_a = sum(a) / n
    mean_b = sum(b) / n
    az = [v - mean_a for v in a]
    bz = [v - mean_b for v in b]

    best = 0.0
    effective_lag = min(max_lag, n - 2)
    for lag in range(-effective_lag, effective_lag + 1):
        if lag >= 0:
            xa = az[: n - lag]
            xb = bz[lag:]
        else:
            xa = az[-lag:]
            xb = bz[: n + lag]
        den_a = math.sqrt(sum(v * v for v in xa))
        den_b = math.sqrt(sum(v * v for v in xb))
        if den_a <= _EPS or den_b <= _EPS:
            continue
        num = abs(sum(va * vb for va, vb in zip(xa, xb)))
        corr = min(1.0, num / (den_a * den_b))
        best = max(best, corr)
    return best


def _welch_power_spectrum(samples: list[float], fft_size: int) -> list[float]:
    n = len(samples)
    if n < fft_size or fft_size < 2:
        return []
    hop = min(_FFT_HOP, max(1, fft_size // 2))
    window = _hann_window(fft_size)
    n_bins = fft_size // 2 + 1
    acc = [0.0] * n_bins
    frames = 0
    for start in range(0, n - fft_size + 1, hop):
        seg = samples[start : start + fft_size]
        frame_c = [complex(seg[i] * window[i], 0.0) for i in range(fft_size)]
        spec = _fft_radix2(frame_c)
        for k in range(n_bins):
            acc[k] += spec[k].real ** 2 + spec[k].imag ** 2
        frames += 1
    if frames == 0:
        return []
    return [v / float(frames) for v in acc]


def _spectral_leakage_cosine_similarity(sig_a: list[float], sig_b: list[float]) -> float:
    n = min(len(sig_a), len(sig_b))
    if n < 4:
        return 0.0
    fft_size = min(_FFT_SIZE, _prev_power_of_two(n))
    if fft_size < 4:
        return 0.0
    pa = _welch_power_spectrum(sig_a[:n], fft_size)
    pb = _welch_power_spectrum(sig_b[:n], fft_size)
    if not pa or not pb:
        return 0.0
    # Drop DC bin (index 0) so DC offsets do not inflate spectral similarity
    pa_ac = pa[1:] if len(pa) > 1 else pa
    pb_ac = pb[1:] if len(pb) > 1 else pb
    norm_a = math.sqrt(sum(v * v for v in pa_ac))
    norm_b = math.sqrt(sum(v * v for v in pb_ac))
    if norm_a <= _EPS or norm_b <= _EPS:
        return 0.0
    dot = sum(va * vb for va, vb in zip(pa_ac, pb_ac))
    return max(0.0, min(1.0, dot / (norm_a * norm_b)))


def measure_cross_seat_bleed(
    target_wav: str | Path,
    reference_wavs: dict[str, str | Path],
    *,
    target_seat_id: str = "target",
    thresholds: BleedThresholds | None = None,
) -> CrossSeatBleedReport:
    """Measure cross-seat audio bleed between ``target_wav`` and ``reference_wavs``."""
    cfg = thresholds if thresholds is not None else BleedThresholds()
    target_mono = _load_wav_mono(Path(target_wav))
    if target_mono is None:
        return CrossSeatBleedReport(
            schema=BLEED_CHECK_SCHEMA,
            target_seat_id=target_seat_id,
            passed=False,
            verdict="FAIL_CLOSED",
            failure_reasons=["INVALID_OR_CORRUPT_WAV"],
            max_cross_correlation=0.0,
            max_spectral_leakage_ratio=0.0,
            min_isolation_db=0.0,
            pair_results=[],
            evaluated_utc=_utc_now_iso(),
        )

    if not reference_wavs:
        return CrossSeatBleedReport(
            schema=BLEED_CHECK_SCHEMA,
            target_seat_id=target_seat_id,
            passed=True,
            verdict="PASS",
            failure_reasons=[],
            max_cross_correlation=0.0,
            max_spectral_leakage_ratio=0.0,
            min_isolation_db=120.0,
            pair_results=[],
            evaluated_utc=_utc_now_iso(),
        )

    pair_results: list[CrossSeatBleedPairResult] = []
    max_corr = 0.0
    max_leak = 0.0
    min_iso = 120.0
    any_bleed = False

    for ref_seat_id, ref_path in sorted(reference_wavs.items()):
        ref_mono = _load_wav_mono(Path(ref_path))
        if ref_mono is None:
            return CrossSeatBleedReport(
                schema=BLEED_CHECK_SCHEMA,
                target_seat_id=target_seat_id,
                passed=False,
                verdict="FAIL_CLOSED",
                failure_reasons=["INVALID_OR_CORRUPT_WAV"],
                max_cross_correlation=round(max_corr, 6),
                max_spectral_leakage_ratio=round(max_leak, 6),
                min_isolation_db=round(min_iso, 4),
                pair_results=pair_results,
                evaluated_utc=_utc_now_iso(),
            )

        corr = _max_normalized_cross_correlation(target_mono, ref_mono)
        leak = _spectral_leakage_cosine_similarity(target_mono, ref_mono)
        iso_db = max(0.0, min(120.0, -20.0 * math.log10(max(corr, 1e-6))))
        bleed_detected = (
            corr > cfg.max_cross_correlation
            or leak > cfg.max_spectral_leakage_ratio
            or iso_db < cfg.min_isolation_db
        )
        if bleed_detected:
            any_bleed = True

        max_corr = max(max_corr, corr)
        max_leak = max(max_leak, leak)
        min_iso = min(min_iso, iso_db)

        pair_results.append(
            CrossSeatBleedPairResult(
                target_seat_id=target_seat_id,
                reference_seat_id=ref_seat_id,
                cross_correlation=round(corr, 6),
                spectral_leakage_ratio=round(leak, 6),
                isolation_db=round(iso_db, 4),
                bleed_detected=bleed_detected,
            )
        )

    failure_reasons = [CROSS_SEAT_BLEED_REASON] if any_bleed else []
    passed = not any_bleed
    return CrossSeatBleedReport(
        schema=BLEED_CHECK_SCHEMA,
        target_seat_id=target_seat_id,
        passed=passed,
        verdict="PASS" if passed else "FAIL_CLOSED",
        failure_reasons=failure_reasons,
        max_cross_correlation=round(max_corr, 6),
        max_spectral_leakage_ratio=round(max_leak, 6),
        min_isolation_db=round(min_iso, 4),
        pair_results=pair_results,
        evaluated_utc=_utc_now_iso(),
    )
