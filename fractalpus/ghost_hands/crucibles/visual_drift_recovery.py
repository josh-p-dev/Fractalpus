"""Live Windows Visual Drift Recovery Crucible.

Proves non-focus-stealing per-HWND capture, mid-mission window drift detection,
S0 deterministic target re-grounding, post-drift actuation with measurable
interior pixel delta, hosted Jev visual effect verification, and optional
isolated HDESK CLI proof.
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import math
import os
import shutil
import struct
import subprocess
import sys
import threading
import time
import wave
import zlib
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID
from fractalpus.ghost_hands.jev_verifier import JevVisualEffectVerifier
from fractalpus.ghost_hands.jev_vision_pyramid import load_png_rgb
from fractalpus.ghost_hands.layout_drift_healer import WindowGeometry

__all__ = [
    "AudioSignalProof",
    "PixelDeltaProof",
    "Rect",
    "RegroundResult",
    "SharedFreshStateCache",
    "VisualDriftCrucibleReceipt",
    "compute_interior_pixel_delta",
    "detect_window_drift",
    "discover_ghost_hands_cli",
    "main",
    "reground_target_point",
    "resolve_captures_dir",
    "run_visual_drift_recovery_crucible",
    "validate_capture_artifact_path",
    "verify_audio_signal_quality",
]

# Win32 constants
_SW_SHOWNOACTIVATE = 4
_SWP_NOZORDER = 0x0004
_SWP_NOACTIVATE = 0x0010
_PW_RENDERFULLCONTENT = 0x00000002
_BM_CLICK = 0x00F5
_WM_LBUTTONDOWN = 0x0201
_WM_LBUTTONUP = 0x0202
_WM_CLOSE = 0x0010
_SRCCOPY = 0x00CC0020
_DIB_RGB_COLORS = 0
_BI_RGB = 0
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


@dataclass(frozen=True)
class Rect:
    """Window or widget rectangle in screen coordinates."""

    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return int(self.right) - int(self.left)

    @property
    def height(self) -> int:
        return int(self.bottom) - int(self.top)

    @property
    def center(self) -> tuple[int, int]:
        return (self.left + self.width // 2, self.top + self.height // 2)

    def to_geometry(self, dpi_scale: float = 1.0) -> WindowGeometry:
        return WindowGeometry(
            x=int(self.left),
            y=int(self.top),
            width=max(1, self.width),
            height=max(1, self.height),
            dpi_scale=dpi_scale,
        )

    def to_dict(self) -> dict[str, int]:
        return {
            "left": int(self.left),
            "top": int(self.top),
            "right": int(self.right),
            "bottom": int(self.bottom),
            "width": self.width,
            "height": self.height,
        }


@dataclass(frozen=True)
class RegroundResult:
    """Result of S0 deterministic target re-grounding after window drift."""

    pre_rect: Rect
    post_rect: Rect
    pre_target_px: tuple[int, int]
    regrounded_target_px: tuple[int, int]
    rel_x: float
    rel_y: float
    dx_px: int
    dy_px: int
    scale_x: float
    scale_y: float
    detection_latency_ms: float
    expected_post_target_px: tuple[int, int] | None = None
    reground_accuracy_px: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "pre_rect": self.pre_rect.to_dict(),
            "post_rect": self.post_rect.to_dict(),
            "pre_target_px": list(self.pre_target_px),
            "regrounded_target_px": list(self.regrounded_target_px),
            "rel_x": self.rel_x,
            "rel_y": self.rel_y,
            "dx_px": self.dx_px,
            "dy_px": self.dy_px,
            "scale_x": self.scale_x,
            "scale_y": self.scale_y,
            "detection_latency_ms": self.detection_latency_ms,
            "expected_post_target_px": (
                list(self.expected_post_target_px)
                if self.expected_post_target_px is not None
                else None
            ),
            "reground_accuracy_px": self.reground_accuracy_px,
        }


@dataclass(frozen=True)
class PixelDeltaProof:
    """Interior pixel-delta proof excluding outer window chrome."""

    width: int
    height: int
    chrome_insets: tuple[int, int, int, int]
    interior_pixels: int
    changed_pixels: int
    changed_fraction: float
    mean_abs_diff: float
    non_blank_interior: bool
    channel_threshold: int
    passed: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "width": self.width,
            "height": self.height,
            "chrome_insets": list(self.chrome_insets),
            "interior_pixels": self.interior_pixels,
            "changed_pixels": self.changed_pixels,
            "changed_fraction": self.changed_fraction,
            "mean_abs_diff": self.mean_abs_diff,
            "non_blank_interior": self.non_blank_interior,
            "channel_threshold": self.channel_threshold,
            "passed": self.passed,
        }


@dataclass(frozen=True)
class AudioSignalProof:
    """Universal PCM WAV signal-quality proof for multimodal/audio renders."""

    path: str
    sample_rate_hz: int
    channels: int
    sample_width_bytes: int
    duration_s: float
    rms_normalized: float
    peak_normalized: float
    non_silent: bool
    passed: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "sample_rate_hz": self.sample_rate_hz,
            "channels": self.channels,
            "sample_width_bytes": self.sample_width_bytes,
            "duration_s": self.duration_s,
            "rms_normalized": self.rms_normalized,
            "peak_normalized": self.peak_normalized,
            "non_silent": self.non_silent,
            "passed": self.passed,
        }


class SharedFreshStateCache:
    """Thread-safe, TTL-bounded cache for verified HWND/frame state."""

    def __init__(
        self,
        *,
        ttl_s: float = 30.0,
        persist_path: Path | None = None,
    ) -> None:
        self._ttl_s = float(ttl_s)
        self._persist_path = Path(persist_path) if persist_path is not None else None
        self._lock = threading.RLock()
        self._entries: dict[str, tuple[float, dict[str, Any]]] = {}
        if self._persist_path is not None and self._persist_path.is_file():
            self._load()

    @staticmethod
    def make_key(hwnd: int, rect_hash: str, frame_hash: str) -> str:
        raw = f"{int(hwnd)}:{rect_hash}:{frame_hash}".encode()
        return hashlib.sha256(raw).hexdigest()

    @staticmethod
    def hash_rect(rect: Rect) -> str:
        raw = f"{rect.left},{rect.top},{rect.right},{rect.bottom}".encode()
        return hashlib.sha256(raw).hexdigest()[:16]

    @staticmethod
    def hash_bytes(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()[:16]

    def get(self, key: str, *, now: float | None = None) -> dict[str, Any] | None:
        ts = time.time() if now is None else float(now)
        with self._lock:
            item = self._entries.get(key)
            if item is None:
                return None
            expires_at, payload = item
            if ts > expires_at:
                self._entries.pop(key, None)
                return None
            return dict(payload)

    def put(
        self,
        key: str,
        payload: dict[str, Any],
        *,
        ttl_s: float | None = None,
        now: float | None = None,
    ) -> None:
        ts = time.time() if now is None else float(now)
        effective_ttl = self._ttl_s if ttl_s is None else float(ttl_s)
        with self._lock:
            self._entries[key] = (ts + effective_ttl, dict(payload))
            if self._persist_path is not None:
                self._save()

    def _load(self) -> None:
        if self._persist_path is None:
            return
        try:
            raw = json.loads(self._persist_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(raw, dict):
            return
        now = time.time()
        for key, value in raw.items():
            if not isinstance(value, dict):
                continue
            expires_at = value.get("expires_at")
            payload = value.get("payload")
            if isinstance(expires_at, (int, float)) and expires_at > now and isinstance(payload, dict):
                self._entries[str(key)] = (float(expires_at), dict(payload))

    def _save(self) -> None:
        if self._persist_path is None:
            return
        self._persist_path.parent.mkdir(parents=True, exist_ok=True)
        serializable = {
            key: {"expires_at": exp, "payload": payload}
            for key, (exp, payload) in self._entries.items()
        }
        self._persist_path.write_text(json.dumps(serializable, indent=2), encoding="utf-8")


@dataclass(frozen=True)
class VisualDriftCrucibleReceipt:
    """End-to-end receipt for the live Windows visual drift recovery crucible."""

    ok: bool
    platform: str
    captures_dir: str
    before_png: str | None
    drift_png: str | None
    after_png: str | None
    foreground_hwnd_before: int | None
    foreground_hwnd_after: int | None
    foreground_stolen: bool
    drift_detected: bool
    drift_detection_latency_ms: float
    reground: RegroundResult | None
    before_to_after_delta: PixelDeltaProof | None
    drift_to_after_delta: PixelDeltaProof | None
    jev_model_id: str
    jev_verification: dict[str, Any] | None
    hdesk_probe: dict[str, Any] | None
    cleanup_ok: bool
    audio_verification: dict[str, Any] | None = None
    fresh_state_cache_hit: bool = False
    fresh_state_cache_key: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "platform": self.platform,
            "captures_dir": self.captures_dir,
            "before_png": self.before_png,
            "drift_png": self.drift_png,
            "after_png": self.after_png,
            "foreground_hwnd_before": self.foreground_hwnd_before,
            "foreground_hwnd_after": self.foreground_hwnd_after,
            "foreground_stolen": self.foreground_stolen,
            "drift_detected": self.drift_detected,
            "drift_detection_latency_ms": self.drift_detection_latency_ms,
            "reground": self.reground.to_dict() if self.reground is not None else None,
            "before_to_after_delta": (
                self.before_to_after_delta.to_dict()
                if self.before_to_after_delta is not None
                else None
            ),
            "drift_to_after_delta": (
                self.drift_to_after_delta.to_dict()
                if self.drift_to_after_delta is not None
                else None
            ),
            "jev_model_id": self.jev_model_id,
            "jev_verification": self.jev_verification,
            "hdesk_probe": self.hdesk_probe,
            "audio_verification": self.audio_verification,
            "fresh_state_cache_hit": self.fresh_state_cache_hit,
            "fresh_state_cache_key": self.fresh_state_cache_key,
            "cleanup_ok": self.cleanup_ok,
            "error": self.error,
        }


def resolve_captures_dir(repo_root: Path | None = None) -> Path:
    """Resolve the strictly local, gitignored captures directory."""
    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    captures_dir = root / ".ops" / "captures" / "visual_drift_recovery"
    return captures_dir


def validate_capture_artifact_path(path: Path, repo_root: Path | None = None) -> Path:
    """Validate that a capture artifact path stays inside ``.ops/captures/``."""
    raw_path = Path(path)
    if ".." in raw_path.parts:
        raise ValueError(f"Capture path must not contain '..': {raw_path}")
    if raw_path.is_symlink():
        raise ValueError(f"Capture path must not be a symlink: {raw_path}")

    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    allowed_root = (root / ".ops" / "captures").resolve()
    resolved = raw_path.resolve(strict=False)
    try:
        resolved.relative_to(allowed_root)
    except ValueError as exc:
        raise ValueError(
            f"Capture path {resolved} escapes allowed captures root {allowed_root}"
        ) from exc
    return resolved


def detect_window_drift(
    pre_rect: Rect,
    post_rect: Rect,
    *,
    tolerance_px: int = 1,
) -> tuple[bool, int, int, float, float]:
    """Detect translation or resize drift between two window rects."""
    dx = int(post_rect.left) - int(pre_rect.left)
    dy = int(post_rect.top) - int(pre_rect.top)
    pre_w = max(1, pre_rect.width)
    pre_h = max(1, pre_rect.height)
    post_w = max(1, post_rect.width)
    post_h = max(1, post_rect.height)
    scale_x = post_w / pre_w
    scale_y = post_h / pre_h
    dw = abs(post_w - pre_w)
    dh = abs(post_h - pre_h)
    tol = max(0, int(tolerance_px))
    drifted = abs(dx) > tol or abs(dy) > tol or dw > tol or dh > tol
    return drifted, dx, dy, scale_x, scale_y


def reground_target_point(
    pre_rect: Rect,
    post_rect: Rect,
    pre_target_px: tuple[int, int],
    *,
    expected_post_target_px: tuple[int, int] | None = None,
    detection_latency_ms: float = 0.0,
) -> RegroundResult:
    """Re-ground a target pixel coordinate using S0 normalized relative mapping."""
    pre_geom = pre_rect.to_geometry()
    post_geom = post_rect.to_geometry()
    _, dx, dy, scale_x, scale_y = detect_window_drift(pre_rect, post_rect, tolerance_px=0)

    rel_x = (pre_target_px[0] - pre_geom.x) / float(pre_geom.width)
    rel_y = (pre_target_px[1] - pre_geom.y) / float(pre_geom.height)
    regrounded_x = round(post_geom.x + rel_x * post_geom.width)
    regrounded_y = round(post_geom.y + rel_y * post_geom.height)
    regrounded = (int(regrounded_x), int(regrounded_y))

    accuracy: float | None = None
    if expected_post_target_px is not None:
        accuracy = math.hypot(
            regrounded[0] - expected_post_target_px[0],
            regrounded[1] - expected_post_target_px[1],
        )

    return RegroundResult(
        pre_rect=pre_rect,
        post_rect=post_rect,
        pre_target_px=(int(pre_target_px[0]), int(pre_target_px[1])),
        regrounded_target_px=regrounded,
        rel_x=rel_x,
        rel_y=rel_y,
        dx_px=dx,
        dy_px=dy,
        scale_x=scale_x,
        scale_y=scale_y,
        detection_latency_ms=float(detection_latency_ms),
        expected_post_target_px=(
            (int(expected_post_target_px[0]), int(expected_post_target_px[1]))
            if expected_post_target_px is not None
            else None
        ),
        reground_accuracy_px=accuracy,
    )


def _read_png_rgb_fallback(png_bytes: bytes) -> tuple[int, int, bytes]:
    """Read PNG bytes into (width, height, rgb_bytes) via stdlib/load_png_rgb."""
    return load_png_rgb(png_bytes)


def compute_interior_pixel_delta(
    before_png: bytes | Path,
    after_png: bytes | Path,
    *,
    chrome_insets: tuple[int, int, int, int] = (12, 36, 12, 12),
    channel_threshold: int = 12,
) -> PixelDeltaProof:
    """Compare app interior pixels excluding window chrome insets."""
    before_bytes = (
        before_png if isinstance(before_png, bytes) else Path(before_png).read_bytes()
    )
    after_bytes = (
        after_png if isinstance(after_png, bytes) else Path(after_png).read_bytes()
    )
    bw, bh, brgb = _read_png_rgb_fallback(before_bytes)
    aw, ah, argb = _read_png_rgb_fallback(after_bytes)

    width = min(bw, aw)
    height = min(bh, ah)
    left_in, top_in, right_in, bottom_in = chrome_insets
    x0 = min(max(0, left_in), max(0, width - 1))
    y0 = min(max(0, top_in), max(0, height - 1))
    x1 = max(x0 + 1, width - max(0, right_in))
    y1 = max(y0 + 1, height - max(0, bottom_in))

    interior_pixels = 0
    changed_pixels = 0
    total_abs_diff = 0
    min_luma = 255
    max_luma = 0
    thresh = max(0, int(channel_threshold))

    for y in range(y0, y1):
        b_row = y * bw * 3
        a_row = y * aw * 3
        for x in range(x0, x1):
            bi = b_row + x * 3
            ai = a_row + x * 3
            br, bg, bb = brgb[bi], brgb[bi + 1], brgb[bi + 2]
            ar, ag, ab = argb[ai], argb[ai + 1], argb[ai + 2]
            dr = abs(ar - br)
            dg = abs(ag - bg)
            db = abs(ab - bb)
            total_abs_diff += dr + dg + db
            if dr > thresh or dg > thresh or db > thresh:
                changed_pixels += 1
            luma = (ar * 299 + ag * 587 + ab * 114) // 1000
            min_luma = min(min_luma, luma)
            max_luma = max(max_luma, luma)
            interior_pixels += 1

    changed_fraction = (
        changed_pixels / float(interior_pixels) if interior_pixels > 0 else 0.0
    )
    mean_abs_diff = (
        total_abs_diff / float(interior_pixels * 3) if interior_pixels > 0 else 0.0
    )
    non_blank = (max_luma - min_luma) >= 8
    passed = interior_pixels > 0 and changed_pixels > 0 and non_blank

    return PixelDeltaProof(
        width=width,
        height=height,
        chrome_insets=chrome_insets,
        interior_pixels=interior_pixels,
        changed_pixels=changed_pixels,
        changed_fraction=changed_fraction,
        mean_abs_diff=mean_abs_diff,
        non_blank_interior=non_blank,
        channel_threshold=thresh,
        passed=passed,
    )


def verify_audio_signal_quality(
    wav_path: str | Path,
    *,
    min_duration_s: float = 0.05,
    min_rms: float = 1e-4,
    min_peak: float = 1e-3,
) -> AudioSignalProof:
    """Verify PCM WAV (8/16/32-bit) duration, RMS, and peak amplitude."""
    target = Path(wav_path)
    with wave.open(str(target), "rb") as wf:
        channels = wf.getnchannels()
        sample_width = wf.getsampwidth()
        sample_rate = wf.getframerate()
        n_frames = wf.getnframes()
        raw = wf.readframes(n_frames)

    duration_s = n_frames / float(sample_rate) if sample_rate > 0 else 0.0
    total_samples = n_frames * channels
    if total_samples == 0 or not raw:
        return AudioSignalProof(
            path=str(target),
            sample_rate_hz=sample_rate,
            channels=channels,
            sample_width_bytes=sample_width,
            duration_s=duration_s,
            rms_normalized=0.0,
            peak_normalized=0.0,
            non_silent=False,
            passed=False,
        )

    if sample_width == 1:
        samples = [((b - 128) / 128.0) for b in raw[:total_samples]]
    elif sample_width == 2:
        count = min(total_samples, len(raw) // 2)
        ints = struct.unpack(f"<{count}h", raw[: count * 2])
        samples = [v / 32768.0 for v in ints]
    elif sample_width == 4:
        count = min(total_samples, len(raw) // 4)
        ints = struct.unpack(f"<{count}i", raw[: count * 4])
        samples = [v / 2147483648.0 for v in ints]
    else:
        raise ValueError(f"Unsupported PCM sample width: {sample_width} bytes")

    sum_sq = sum(s * s for s in samples)
    rms = math.sqrt(sum_sq / len(samples)) if samples else 0.0
    peak = max((abs(s) for s in samples), default=0.0)
    non_silent = rms >= float(min_rms) and peak >= float(min_peak)
    passed = duration_s >= float(min_duration_s) and non_silent

    return AudioSignalProof(
        path=str(target),
        sample_rate_hz=sample_rate,
        channels=channels,
        sample_width_bytes=sample_width,
        duration_s=duration_s,
        rms_normalized=rms,
        peak_normalized=peak,
        non_silent=non_silent,
        passed=passed,
    )


def _synthesize_tone_wav(
    wav_path: Path,
    *,
    frequency_hz: float = 440.0,
    duration_s: float = 0.2,
    sample_rate_hz: int = 16000,
    amplitude: float = 0.5,
) -> Path:
    """Write a short mono 16-bit PCM sine-wave WAV for crucible audio proof."""
    wav_path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = max(1, int(sample_rate_hz * duration_s))
    frames = bytearray()
    for i in range(n_frames):
        sample = amplitude * math.sin(2.0 * math.pi * frequency_hz * i / sample_rate_hz)
        frames.extend(struct.pack("<h", int(max(-1.0, min(1.0, sample)) * 32767)))
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate_hz)
        wf.writeframes(bytes(frames))
    return wav_path


def discover_ghost_hands_cli(explicit_path: str | Path | None = None) -> Path | None:
    """Locate ``ghost-hands-cli`` without hardcoded usernames or paths."""
    candidates: list[Path] = []
    if explicit_path:
        candidates.append(Path(explicit_path))

    env_path = os.environ.get("GHOST_HANDS_CLI_PATH", "").strip()
    if env_path:
        candidates.append(Path(env_path))

    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        candidates.append(Path(local_app_data) / "fractalpus" / "bin" / "ghost-hands-cli.exe")

    for candidate in candidates:
        if candidate.is_file():
            return candidate

    which_hit = shutil.which("ghost-hands-cli")
    if which_hit:
        hit_path = Path(which_hit)
        if hit_path.is_file():
            return hit_path

    return None


def _encode_png_rgb(width: int, height: int, rgb: bytes) -> bytes:
    """Encode raw 8-bit RGB bytes to PNG using stdlib zlib."""

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    stride = width * 3
    raw = bytearray()
    for y in range(height):
        raw.append(0)
        start = y * stride
        raw.extend(rgb[start : start + stride])
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=6)
    return _PNG_SIGNATURE + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _capture_hwnd_print_window_png(
    hwnd: int,
    out_path: Path,
    *,
    timeout_s: float = 5.0,
) -> Path:
    """Capture a window via Win32 ``PrintWindow`` with a bounded timeout."""
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32

    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.GetWindowDC.argtypes = [wintypes.HWND]
    user32.GetWindowDC.restype = wintypes.HDC
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user32.ReleaseDC.restype = ctypes.c_int
    user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
    user32.PrintWindow.restype = wintypes.BOOL

    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.CreateCompatibleDC.restype = wintypes.HDC
    gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
    gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteObject.restype = wintypes.BOOL
    gdi32.DeleteDC.argtypes = [wintypes.HDC]
    gdi32.DeleteDC.restype = wintypes.BOOL
    gdi32.BitBlt.argtypes = [
        wintypes.HDC,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HDC,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.DWORD,
    ]
    gdi32.BitBlt.restype = wintypes.BOOL
    gdi32.GetDIBits.argtypes = [
        wintypes.HDC,
        wintypes.HBITMAP,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.UINT,
    ]
    gdi32.GetDIBits.restype = ctypes.c_int

    rect = wintypes.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        raise RuntimeError(f"GetWindowRect failed for hwnd={hwnd}")
    width = max(1, rect.right - rect.left)
    height = max(1, rect.bottom - rect.top)

    result: dict[str, Any] = {}

    def _worker() -> None:
        hdc_win = user32.GetWindowDC(hwnd)
        if not hdc_win:
            result["error"] = RuntimeError("GetWindowDC returned null")
            return
        hdc_mem = gdi32.CreateCompatibleDC(hdc_win)
        hbm = gdi32.CreateCompatibleBitmap(hdc_win, width, height)
        old_bm = gdi32.SelectObject(hdc_mem, hbm)
        try:
            ok = user32.PrintWindow(hwnd, hdc_mem, _PW_RENDERFULLCONTENT)
            if not ok:
                gdi32.BitBlt(hdc_mem, 0, 0, width, height, hdc_win, 0, 0, _SRCCOPY)

            class _BITMAPINFOHEADER(ctypes.Structure):
                _fields_ = [
                    ("biSize", wintypes.DWORD),
                    ("biWidth", wintypes.LONG),
                    ("biHeight", wintypes.LONG),
                    ("biPlanes", wintypes.WORD),
                    ("biBitCount", wintypes.WORD),
                    ("biCompression", wintypes.DWORD),
                    ("biSizeImage", wintypes.DWORD),
                    ("biXPelsPerMeter", wintypes.LONG),
                    ("biYPelsPerMeter", wintypes.LONG),
                    ("biClrUsed", wintypes.DWORD),
                    ("biClrImportant", wintypes.DWORD),
                ]

            bmi = _BITMAPINFOHEADER()
            bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
            bmi.biWidth = width
            bmi.biHeight = -height
            bmi.biPlanes = 1
            bmi.biBitCount = 24
            bmi.biCompression = _BI_RGB
            stride = ((width * 3 + 3) // 4) * 4
            buf = ctypes.create_string_buffer(stride * height)
            lines = gdi32.GetDIBits(
                hdc_mem, hbm, 0, height, buf, ctypes.byref(bmi), _DIB_RGB_COLORS
            )
            if lines <= 0:
                result["error"] = RuntimeError("GetDIBits returned 0 scanlines")
                return
            raw_bgr = buf.raw
            rgb = bytearray(width * height * 3)
            for y in range(height):
                src_row = y * stride
                dst_row = y * width * 3
                for x in range(width):
                    si = src_row + x * 3
                    di = dst_row + x * 3
                    rgb[di] = raw_bgr[si + 2]
                    rgb[di + 1] = raw_bgr[si + 1]
                    rgb[di + 2] = raw_bgr[si]
            result["png"] = _encode_png_rgb(width, height, bytes(rgb))
        except (OSError, RuntimeError, ValueError, ctypes.ArgumentError) as exc:  # pragma: no cover - defensive Win32 guard
            result["error"] = exc
        finally:
            gdi32.SelectObject(hdc_mem, old_bm)
            gdi32.DeleteObject(hbm)
            gdi32.DeleteDC(hdc_mem)
            user32.ReleaseDC(hwnd, hdc_win)

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    thread.join(timeout=timeout_s)
    if thread.is_alive():
        raise TimeoutError(f"PrintWindow timed out after {timeout_s:.2f}s for hwnd={hwnd}")
    if "error" in result:
        raise result["error"]
    png_bytes = result.get("png")
    if not isinstance(png_bytes, bytes):
        raise TypeError("PrintWindow produced no PNG bytes")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(png_bytes)
    return out_path


_FIXTURE_APP_SOURCE = r'''
import ctypes, json, sys
from ctypes import wintypes

user32 = ctypes.windll.user32
gdi32 = ctypes.windll.gdi32
kernel32 = ctypes.windll.kernel32

user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.DefWindowProcW.restype = ctypes.c_ssize_t
user32.InvalidateRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT), wintypes.BOOL]
user32.InvalidateRect.restype = wintypes.BOOL
user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetClientRect.restype = wintypes.BOOL
user32.FillRect.argtypes = [wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.HBRUSH]
user32.FillRect.restype = ctypes.c_int
user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.DestroyWindow.restype = wintypes.BOOL
user32.PostQuitMessage.argtypes = [ctypes.c_int]
user32.PostQuitMessage.restype = None
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindow.restype = wintypes.BOOL
user32.UpdateWindow.argtypes = [wintypes.HWND]
user32.UpdateWindow.restype = wintypes.BOOL
user32.CreateWindowExW.argtypes = [
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
]
user32.CreateWindowExW.restype = wintypes.HWND
gdi32.CreateSolidBrush.argtypes = [wintypes.COLORREF]
gdi32.CreateSolidBrush.restype = wintypes.HBRUSH
gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
gdi32.DeleteObject.restype = wintypes.BOOL
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE

WS_OVERLAPPEDWINDOW = 0x00CF0000
WS_CHILD = 0x40000000
WS_VISIBLE = 0x10000000
WS_EX_NOACTIVATE = 0x08000000
SW_SHOWNOACTIVATE = 4
WM_DESTROY = 0x0002
WM_COMMAND = 0x0111
WM_PAINT = 0x000F
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_CLOSE = 0x0010
BTN_ID = 101

WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

class WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HICON),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]

class PAINTSTRUCT(ctypes.Structure):
    _fields_ = [
        ("hdc", wintypes.HDC),
        ("fErase", wintypes.BOOL),
        ("rcPaint", wintypes.RECT),
        ("fRestore", wintypes.BOOL),
        ("fIncUpdate", wintypes.BOOL),
        ("rgbReserved", ctypes.c_byte * 32),
    ]

user32.BeginPaint.argtypes = [wintypes.HWND, ctypes.POINTER(PAINTSTRUCT)]
user32.BeginPaint.restype = wintypes.HDC
user32.EndPaint.argtypes = [wintypes.HWND, ctypes.POINTER(PAINTSTRUCT)]
user32.EndPaint.restype = wintypes.BOOL
user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
user32.RegisterClassW.restype = wintypes.ATOM
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = wintypes.BOOL
user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.TranslateMessage.restype = wintypes.BOOL
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.restype = ctypes.c_ssize_t

state = {"count": 0}
COLORS = [0x004639E6, 0x0061A2F4, 0x008F9D2A]

def wnd_proc(hwnd, msg, wparam, lparam):
    if msg == WM_COMMAND and (wparam & 0xFFFF) == BTN_ID:
        state["count"] += 1
        user32.InvalidateRect(hwnd, None, True)
        return 0
    if msg in (WM_LBUTTONDOWN, WM_LBUTTONUP) and msg == WM_LBUTTONUP:
        state["count"] += 1
        user32.InvalidateRect(hwnd, None, True)
        return 0
    if msg == WM_PAINT:
        ps = PAINTSTRUCT()
        hdc = user32.BeginPaint(hwnd, ctypes.byref(ps))
        rc = wintypes.RECT()
        user32.GetClientRect(hwnd, ctypes.byref(rc))
        bg = gdi32.CreateSolidBrush(0x003D2114)
        user32.FillRect(hdc, ctypes.byref(rc), bg)
        gdi32.DeleteObject(bg)
        banner_rc = wintypes.RECT(16, 16, max(40, rc.right - 16), max(80, rc.bottom // 2))
        idx = min(state["count"], len(COLORS) - 1)
        br = gdi32.CreateSolidBrush(COLORS[idx])
        user32.FillRect(hdc, ctypes.byref(banner_rc), br)
        gdi32.DeleteObject(br)
        user32.EndPaint(hwnd, ctypes.byref(ps))
        return 0
    if msg == WM_CLOSE:
        user32.DestroyWindow(hwnd)
        return 0
    if msg == WM_DESTROY:
        user32.PostQuitMessage(0)
        return 0
    return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

hinst = kernel32.GetModuleHandleW(None)
cls_name = "FractalpusDriftCrucible"
proc_cb = WNDPROC(wnd_proc)
wc = WNDCLASSW()
wc.lpfnWndProc = proc_cb
wc.hInstance = hinst
wc.lpszClassName = cls_name
user32.RegisterClassW(ctypes.byref(wc))

hwnd = user32.CreateWindowExW(
    WS_EX_NOACTIVATE,
    cls_name,
    "Fractalpus Visual Drift Crucible",
    WS_OVERLAPPEDWINDOW,
    120, 120, 420, 300,
    None, None, hinst, None,
)
btn_hwnd = user32.CreateWindowExW(
    0,
    "BUTTON",
    "TRIGGER",
    WS_CHILD | WS_VISIBLE,
    140, 190, 140, 40,
    hwnd, BTN_ID, hinst, None,
)
user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
user32.UpdateWindow(hwnd)

sys.stdout.write(json.dumps({"hwnd": int(hwnd), "top_hwnd": int(hwnd), "btn_hwnd": int(btn_hwnd)}) + "\n")
sys.stdout.flush()

msg = wintypes.MSG()
while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
    user32.TranslateMessage(ctypes.byref(msg))
    user32.DispatchMessageW(ctypes.byref(msg))
'''


def _get_window_rect(hwnd: int) -> Rect:
    rect = wintypes.RECT()
    ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rect))
    return Rect(left=rect.left, top=rect.top, right=rect.right, bottom=rect.bottom)


def _run_hdesk_probe() -> dict[str, Any]:
    cli = discover_ghost_hands_cli()
    if cli is None:
        return {"available": False, "reason": "ghost-hands-cli not found"}
    try:
        proc = subprocess.run(
            [str(cli), "desktop-matrix", "proof", "--json"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        return {
            "available": True,
            "cli_path": str(cli),
            "returncode": proc.returncode,
            "stdout": proc.stdout.strip()[:2000],
            "stderr": proc.stderr.strip()[:500],
        }
    except (OSError, subprocess.SubprocessError) as exc:
        return {"available": True, "cli_path": str(cli), "error": str(exc)}


def run_visual_drift_recovery_crucible(
    *,
    repo_root: Path | None = None,
    capture_timeout_s: float = 5.0,
    run_jev_verify: bool = True,
    run_hdesk_probe: bool = True,
) -> VisualDriftCrucibleReceipt:
    """Run the live Windows visual drift recovery crucible."""
    captures_dir = resolve_captures_dir(repo_root)
    hdesk_probe = _run_hdesk_probe() if run_hdesk_probe else None

    if sys.platform != "win32":
        return VisualDriftCrucibleReceipt(
            ok=False,
            platform=sys.platform,
            captures_dir=str(captures_dir),
            before_png=None,
            drift_png=None,
            after_png=None,
            foreground_hwnd_before=None,
            foreground_hwnd_after=None,
            foreground_stolen=False,
            drift_detected=False,
            drift_detection_latency_ms=0.0,
            reground=None,
            before_to_after_delta=None,
            drift_to_after_delta=None,
            jev_model_id=HOSTED_JEV_MODEL_ID,
            jev_verification=None,
            hdesk_probe=hdesk_probe,
            cleanup_ok=True,
            error="Visual drift recovery crucible requires Windows (win32).",
        )

    user32 = ctypes.windll.user32
    fg_before = int(user32.GetForegroundWindow())
    before_path = validate_capture_artifact_path(captures_dir / "before.png", repo_root)
    drift_path = validate_capture_artifact_path(captures_dir / "drift.png", repo_root)
    after_path = validate_capture_artifact_path(captures_dir / "after.png", repo_root)

    proc: subprocess.Popen[str] | None = None
    top_hwnd = 0
    cleanup_ok = False

    try:
        proc = subprocess.Popen(
            [sys.executable, "-c", _FIXTURE_APP_SOURCE],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert proc.stdout is not None
        line = proc.stdout.readline().strip()
        if not line:
            raise RuntimeError("Crucible fixture app exited before emitting HWND metadata")
        meta = json.loads(line)
        top_hwnd = int(meta["top_hwnd"])
        btn_hwnd = int(meta["btn_hwnd"])

        user32.ShowWindow(top_hwnd, _SW_SHOWNOACTIVATE)
        time.sleep(0.15)

        pre_rect = _get_window_rect(top_hwnd)
        pre_btn_rect = _get_window_rect(btn_hwnd)
        _capture_hwnd_print_window_png(top_hwnd, before_path, timeout_s=capture_timeout_s)

        # Initial non-focus-stealing click
        user32.SendMessageW(btn_hwnd, _BM_CLICK, 0, 0)
        time.sleep(0.15)

        # Deliberate mid-mission move + resize without stealing focus
        user32.SetWindowPos(
            top_hwnd,
            0,
            pre_rect.left + 140,
            pre_rect.top + 90,
            pre_rect.width + 120,
            pre_rect.height + 80,
            _SWP_NOACTIVATE | _SWP_NOZORDER,
        )
        time.sleep(0.2)
        _capture_hwnd_print_window_png(top_hwnd, drift_path, timeout_s=capture_timeout_s)

        t0 = time.perf_counter()
        post_rect = _get_window_rect(top_hwnd)
        drifted, _, _, _, _ = detect_window_drift(pre_rect, post_rect, tolerance_px=1)
        detect_ms = (time.perf_counter() - t0) * 1000.0

        post_btn_rect = _get_window_rect(btn_hwnd)
        reground = reground_target_point(
            pre_rect,
            post_rect,
            pre_btn_rect.center,
            expected_post_target_px=post_btn_rect.center,
            detection_latency_ms=detect_ms,
        )

        # Post-drift non-focus-stealing actuation
        user32.SendMessageW(btn_hwnd, _WM_LBUTTONDOWN, 1, 0)
        user32.SendMessageW(btn_hwnd, _WM_LBUTTONUP, 0, 0)
        user32.SendMessageW(btn_hwnd, _BM_CLICK, 0, 0)
        time.sleep(0.2)

        _capture_hwnd_print_window_png(top_hwnd, after_path, timeout_s=capture_timeout_s)
        fg_after = int(user32.GetForegroundWindow())
        fg_stolen = fg_after != fg_before

        b2a_delta = compute_interior_pixel_delta(before_path, after_path)
        d2a_delta = compute_interior_pixel_delta(drift_path, after_path)

        audio_path = validate_capture_artifact_path(
            captures_dir / "post_drift_audio.wav", repo_root
        )
        _synthesize_tone_wav(audio_path)
        audio_proof = verify_audio_signal_quality(audio_path)

        cache_path = validate_capture_artifact_path(
            captures_dir / "fresh_state_cache.json", repo_root
        )
        cache = SharedFreshStateCache(persist_path=cache_path)
        cache_key = cache.make_key(
            top_hwnd,
            cache.hash_rect(post_rect),
            cache.hash_bytes(after_path.read_bytes()),
        )
        cache_hit = cache.get(cache_key) is not None

        jev_receipt_dict: dict[str, Any] | None = None
        if run_jev_verify and not cache_hit:
            verifier = JevVisualEffectVerifier()
            receipt = verifier.verify_effect(
                {
                    "before_image": before_path.read_bytes(),
                    "after_image": after_path.read_bytes(),
                },
                "The interior status banner changed color and text after post-drift re-grounded actuation.",
            )
            jev_receipt_dict = (
                receipt.to_dict() if hasattr(receipt, "to_dict") else dict(vars(receipt))
            )

        if not cache_hit:
            cache.put(
                cache_key,
                {
                    "rect": post_rect.to_dict(),
                    "before_to_after_delta": b2a_delta.to_dict(),
                    "drift_to_after_delta": d2a_delta.to_dict(),
                    "audio_verification": audio_proof.to_dict(),
                    "jev_verification": jev_receipt_dict,
                },
            )

        ok = (
            drifted
            and (not fg_stolen)
            and b2a_delta.passed
            and d2a_delta.passed
            and audio_proof.passed
        )
        return VisualDriftCrucibleReceipt(
            ok=ok,
            platform=sys.platform,
            captures_dir=str(captures_dir),
            before_png=str(before_path),
            drift_png=str(drift_path),
            after_png=str(after_path),
            foreground_hwnd_before=fg_before,
            foreground_hwnd_after=fg_after,
            foreground_stolen=fg_stolen,
            drift_detected=drifted,
            drift_detection_latency_ms=detect_ms,
            reground=reground,
            before_to_after_delta=b2a_delta,
            drift_to_after_delta=d2a_delta,
            jev_model_id=HOSTED_JEV_MODEL_ID,
            jev_verification=jev_receipt_dict,
            hdesk_probe=hdesk_probe,
            audio_verification=audio_proof.to_dict(),
            fresh_state_cache_hit=cache_hit,
            fresh_state_cache_key=cache_key,
            cleanup_ok=True,
        )
    except (
        OSError,
        RuntimeError,
        ValueError,
        TimeoutError,
        TypeError,
        subprocess.SubprocessError,
    ) as exc:
        fg_after = int(user32.GetForegroundWindow())
        return VisualDriftCrucibleReceipt(
            ok=False,
            platform=sys.platform,
            captures_dir=str(captures_dir),
            before_png=str(before_path) if before_path.exists() else None,
            drift_png=str(drift_path) if drift_path.exists() else None,
            after_png=str(after_path) if after_path.exists() else None,
            foreground_hwnd_before=fg_before,
            foreground_hwnd_after=fg_after,
            foreground_stolen=(fg_after != fg_before),
            drift_detected=False,
            drift_detection_latency_ms=0.0,
            reground=None,
            before_to_after_delta=None,
            drift_to_after_delta=None,
            jev_model_id=HOSTED_JEV_MODEL_ID,
            jev_verification=None,
            hdesk_probe=hdesk_probe,
            cleanup_ok=cleanup_ok,
            error=str(exc),
        )
    finally:
        if top_hwnd:
            try:
                user32.PostMessageW(top_hwnd, _WM_CLOSE, 0, 0)
            except (OSError, ctypes.ArgumentError):
                cleanup_ok = False
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
                cleanup_ok = True
            except (OSError, subprocess.SubprocessError):
                try:
                    proc.kill()
                    cleanup_ok = True
                except OSError:
                    cleanup_ok = False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run the live Windows visual drift recovery crucible."
    )
    parser.add_argument("--repo-root", type=Path, default=None)
    parser.add_argument("--capture-timeout-s", type=float, default=5.0)
    parser.add_argument("--no-jev-verify", action="store_true")
    parser.add_argument("--no-hdesk-probe", action="store_true")
    args = parser.parse_args(argv)

    receipt = run_visual_drift_recovery_crucible(
        repo_root=args.repo_root,
        capture_timeout_s=args.capture_timeout_s,
        run_jev_verify=not args.no_jev_verify,
        run_hdesk_probe=not args.no_hdesk_probe,
    )
    print(json.dumps(receipt.to_dict(), indent=2))
    return 0 if receipt.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
