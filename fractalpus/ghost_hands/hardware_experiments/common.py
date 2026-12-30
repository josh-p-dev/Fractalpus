"""Shared primitives for Ghost Hands hardware input experiments."""

from __future__ import annotations

import ctypes
import hashlib
import json
import platform
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from typing_extensions import Self


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class ExperimentResult:
    """Structured result emitted by a hardware input experiment."""

    experiment_id: str
    plane: str
    status: str
    measured_hz: float
    pixel_delta_confirmed: bool
    desktop1_interference_count: int
    gpu_available: bool
    gpu_name: str
    host_os: str
    metrics: dict[str, Any] = field(default_factory=dict)
    falsifications: list[dict[str, Any]] = field(default_factory=list)
    receipt_sha256: str = ""
    timestamp_utc: str = field(default_factory=_utc_now_iso)
    command_receipts: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialize this result to a plain dictionary."""
        return asdict(self)


def sign_receipt(payload: dict[str, Any]) -> str:
    """Return the canonical JSON SHA-256 hex digest for a receipt payload."""
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def log_falsification(
    experiment_id: str,
    reason: str,
    detail: dict[str, Any] | str,
    graveyard_path: Path | None = None,
) -> dict[str, Any]:
    """Append a falsification entry as JSONL to the graveyard file and return it."""
    target = graveyard_path if graveyard_path is not None else Path(".ops") / "graveyard.jsonl"
    target.parent.mkdir(parents=True, exist_ok=True)
    entry: dict[str, Any] = {
        "experiment_id": experiment_id,
        "reason": reason,
        "detail": detail,
        "timestamp_utc": _utc_now_iso(),
        "host_os": platform.platform(),
    }
    with target.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, sort_keys=True, default=str) + "\n")
    return entry


def compute_pixel_delta(before_rgb: bytes, after_rgb: bytes) -> float:
    """Return the fraction [0.0, 1.0] of differing bytes between two RGB buffers."""
    if not before_rgb or not after_rgb:
        raise ValueError("RGB buffers must be non-empty.")
    if len(before_rgb) != len(after_rgb):
        raise ValueError(
            f"RGB buffer lengths differ: {len(before_rgb)} != {len(after_rgb)}."
        )
    differing = sum(1 for a, b in zip(before_rgb, after_rgb) if a != b)
    return differing / len(before_rgb)


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class Desktop1InterferenceMonitor:
    """Context manager / sampler that detects Desktop 1 cursor or foreground interference.

    On non-Windows platforms this degrades gracefully to a no-op.
    """

    def __init__(self, move_threshold_px: int = 2) -> None:
        self.move_threshold_px = move_threshold_px
        self.is_windows = sys.platform == "win32"
        self.baseline_pos: tuple[int, int] | None = None
        self.baseline_hwnd: int | None = None
        self.interference_count: int = 0

    def _read_cursor_pos(self) -> tuple[int, int] | None:
        if not self.is_windows:
            return None
        try:
            pt = _POINT()
            ok = ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
            if not ok:
                return None
            return (int(pt.x), int(pt.y))
        except (OSError, AttributeError, ValueError, TypeError):
            return None

    def _read_foreground_hwnd(self) -> int | None:
        if not self.is_windows:
            return None
        try:
            hwnd = ctypes.windll.user32.GetForegroundWindow()
            return int(hwnd)
        except (OSError, AttributeError, ValueError, TypeError):
            return None

    def __enter__(self) -> Self:
        self.baseline_pos = self._read_cursor_pos()
        self.baseline_hwnd = self._read_foreground_hwnd()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.sample()

    def sample(self) -> bool:
        """Sample current cursor position and foreground window.

        Returns True if interference was detected on this sample.
        """
        if not self.is_windows:
            return False

        detected = False
        cur_pos = self._read_cursor_pos()
        cur_hwnd = self._read_foreground_hwnd()

        if self.baseline_pos is None and cur_pos is not None:
            self.baseline_pos = cur_pos
        elif self.baseline_pos is not None and cur_pos is not None:
            dx = abs(cur_pos[0] - self.baseline_pos[0])
            dy = abs(cur_pos[1] - self.baseline_pos[1])
            if dx > self.move_threshold_px or dy > self.move_threshold_px:
                detected = True

        if self.baseline_hwnd is None and cur_hwnd is not None:
            self.baseline_hwnd = cur_hwnd
        elif (
            self.baseline_hwnd is not None
            and cur_hwnd is not None
            and cur_hwnd != self.baseline_hwnd
        ):
            detected = True

        if detected:
            self.interference_count += 1
        return detected


def detect_gpu_info(timeout_seconds: float = 3.0) -> tuple[bool, str]:
    """Query nvidia-smi for GPU name, returning (True, gpu_name) or (False, 'none')."""
    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
        if proc.returncode != 0:
            return (False, "none")
        lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        if not lines:
            return (False, "none")
        return (True, lines[0])
    except (OSError, subprocess.SubprocessError):
        return (False, "none")
