"""Watchable Mosaic & PiP Control Center v2 for Ghost Hands.

Loopback-only, privacy-first multi-tile live streaming engine with:
- Unlimited concurrent Ghost Hands desktop/browser lane tiles governed solely
  by AIMD frame-rate backpressure (zero invented tile-count caps).
- Thread-safe atomic Tier-B Pause -> Human Take-Control -> Resume state machine
  with immutable AuditReceipts for all 5 Standing Human Authority hard walls.
- Constant-time CSRF validation and loopback Origin/Host verification.
- Zero focus/cursor steal invariants during passive observation and PiP pinning.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import os
import secrets
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fractalpus.ghost_hands.aimd_governor import HostTelemetry, probe_host_telemetry
from fractalpus.ghost_hands.os_notifier import NotificationReceipt, notify_tier_b_pause

HARD_WALL_TYPES: frozenset[str] = frozenset(
    {
        "captcha_turnstile",
        "login_mfa",
        "kyc",
        "financial_spend",
        "keystore_secrets",
    }
)

TILE_STATES: frozenset[str] = frozenset(
    {
        "autonomous",
        "tier_b_paused",
        "takeover_pending",
        "human_in_control",
        "resuming",
        "completed",
        "error",
    }
)

HANDOFF_STATUSES: frozenset[str] = frozenset(
    {
        "none",
        "pending_worker_ack",
        "acknowledged",
        "resumed",
    }
)

_LOCKED_CONTROL_STATES: frozenset[str] = frozenset(
    {
        "tier_b_paused",
        "takeover_pending",
        "human_in_control",
    }
)

_LOOPBACK_HOSTNAMES: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})

# Minimal valid 1x1 dark PNG used only when a tile has no pushed frame yet.
_PLACEHOLDER_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\x18\x05\xa3"
    b"\x60\x14\x8c\x02\x00\x00\x00\x00\x00\x16\x00\x01\xeb\x1a\x86\x08\x00"
    b"\x00\x00\x00IEND\xaeB`\x82"
)


class InvalidTransitionError(ValueError):
    """Raised when a tile state transition violates the atomic state machine."""


class UnknownTileError(KeyError):
    """Raised when an operation references an unregistered tile_id."""


class InvalidWallTypeError(ValueError):
    """Raised when a Tier-B pause specifies an unrecognized hard wall type."""


class CsrfValidationError(PermissionError):
    """Raised when a mutating request fails CSRF or loopback origin validation."""


class LocalPrivacyAirlockError(PermissionError):
    """Raised when an operation violates the fail-closed local privacy airlock."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def verify_csrf_token(expected_token: str, provided_token: str | None) -> bool:
    """Constant-time CSRF token verification."""
    if not expected_token or not provided_token or not isinstance(provided_token, str):
        return False
    return hmac.compare_digest(expected_token, provided_token.strip())


def _extract_hostname(raw_host: str) -> str:
    cleaned = raw_host.strip().lower()
    if not cleaned:
        return ""
    if "://" in cleaned:
        parsed = urlparse(cleaned)
        return (parsed.hostname or "").strip().lower()
    parsed = urlparse(f"http://{cleaned}")
    return (parsed.hostname or "").strip().lower()


def validate_loopback_origin(
    origin: str | None,
    host: str | None,
) -> bool:
    """Ensure Origin (if present) and Host (if present) strictly target loopback."""
    if origin:
        origin_host = _extract_hostname(origin)
        if origin_host not in _LOOPBACK_HOSTNAMES:
            return False
    if host:
        req_host = _extract_hostname(host)
        if req_host not in _LOOPBACK_HOSTNAMES:
            return False
    return True


def validate_no_external_upload(url: str) -> str:
    """Fail-closed guard rejecting any non-loopback or non-HTTP(S) upload target."""
    if not isinstance(url, str) or not url.strip():
        raise LocalPrivacyAirlockError("Upload URL must be a non-empty loopback HTTP(S) URL.")
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise LocalPrivacyAirlockError(
            f"Unsupported scheme {parsed.scheme!r}; only loopback http/https URLs are permitted."
        )
    hostname = (parsed.hostname or "").strip().lower()
    if hostname not in _LOOPBACK_HOSTNAMES:
        raise LocalPrivacyAirlockError(
            f"External or non-loopback upload target {hostname!r} blocked by local privacy airlock."
        )
    return cleaned


def resolve_airlocked_capture_path(
    path: str | Path,
    *,
    repo_root: str | Path,
) -> Path:
    """Resolve a capture path strictly inside ``<repo_root>/.ops/captures``."""
    if not str(path).strip():
        raise LocalPrivacyAirlockError("Capture path must be non-empty.")
    airlock_dir = (Path(repo_root).resolve() / ".ops" / "captures").resolve()
    raw = Path(path)
    candidate = raw.resolve() if raw.is_absolute() else (airlock_dir / raw).resolve()
    try:
        candidate.relative_to(airlock_dir)
    except ValueError as exc:
        raise LocalPrivacyAirlockError(
            f"Capture path {candidate} escapes local privacy airlock {airlock_dir}."
        ) from exc
    return candidate


@dataclass(frozen=True)
class AuditReceipt:
    """Immutable audit receipt for every Mosaic tile state transition."""

    receipt_id: str
    tile_id: str
    from_state: str
    to_state: str
    reason: str
    wall_type: str
    actor: str
    timestamp_utc: str
    csrf_token_verified: bool
    notification_receipt: dict[str, Any] | None = None
    handoff_status: str = ""
    worker_acknowledged: bool = False
    control_transfer_completed: bool = False
    worker_ack_by: str = ""
    handoff_epoch: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class AimdBackpressureController:
    """AIMD frame-rate backpressure controller (zero invented tile or FPS caps).

    Adapts target FPS smoothly based on observed encode/push latency,
    subscriber queue depth, and live host CPU/RAM pressure so arbitrary
    numbers of concurrent tiles can stream without hard-coded tile ceilings
    or arbitrary low FPS caps.
    """

    def __init__(
        self,
        *,
        initial_fps: float = 6.0,
        min_fps: float = 0.5,
        max_fps: float | None = None,
        target_latency_ms: float = 80.0,
        additive_step: float = 0.5,
        multiplicative_beta: float = 0.5,
        min_free_ram_mb: float = 512.0,
        max_cpu_percent: float = 85.0,
        max_gpu_percent: float = 90.0,
        telemetry_probe: Callable[[], HostTelemetry] | None = None,
        telemetry_interval_s: float = 1.0,
        auto_telemetry: bool = False,
    ) -> None:
        self._lock = threading.RLock()
        self.min_fps = max(0.1, float(min_fps))
        self.max_fps: float | None = (
            max(self.min_fps, float(max_fps)) if max_fps is not None else None
        )
        initial = max(self.min_fps, float(initial_fps))
        if self.max_fps is not None:
            initial = min(self.max_fps, initial)
        self.current_fps = initial
        self.target_latency_ms = max(1.0, float(target_latency_ms))
        self.additive_step = max(0.05, float(additive_step))
        self.multiplicative_beta = max(0.1, min(0.95, float(multiplicative_beta)))
        self.min_free_ram_mb = max(0.0, float(min_free_ram_mb))
        self.max_cpu_percent = max(1.0, min(100.0, float(max_cpu_percent)))
        self.max_gpu_percent = max(1.0, min(100.0, float(max_gpu_percent)))
        self._telemetry_probe = (
            telemetry_probe if telemetry_probe is not None else probe_host_telemetry
        )
        self._telemetry_interval_s = max(0.0, float(telemetry_interval_s))
        self._auto_telemetry = bool(auto_telemetry)
        self._last_telemetry_ts: float = 0.0
        self._last_telemetry: HostTelemetry | None = None
        self.last_latency_ms: float = 0.0
        self.last_queue_depth: int = 0
        self.last_cpu_percent: float | None = None
        self.last_gpu_percent: float | None = None
        self.last_free_ram_mb: float | None = None
        self.last_pressure_sources: tuple[str, ...] = ()
        self.last_telemetry_source: str = "unsampled"
        self.backpressure_events: int = 0
        self.frames_delivered: int = 0
        self.frames_dropped: int = 0

    def _sample_telemetry_locked(self, *, force: bool = False) -> HostTelemetry | None:
        now = time.monotonic()
        if (
            not force
            and self._last_telemetry is not None
            and (now - self._last_telemetry_ts) < self._telemetry_interval_s
        ):
            return self._last_telemetry
        try:
            sample = self._telemetry_probe()
        except Exception:  # noqa: BLE001
            return self._last_telemetry
        self._last_telemetry = sample
        self._last_telemetry_ts = now
        self.last_cpu_percent = float(sample.cpu_percent)
        self.last_free_ram_mb = float(sample.free_ram_mb)
        self.last_telemetry_source = str(sample.source)
        return sample

    def current_target_fps(self) -> float:
        with self._lock:
            return round(self.current_fps, 3)

    def pace_interval(self) -> float:
        with self._lock:
            return 1.0 / max(self.min_fps, self.current_fps)

    def record_delivery(
        self,
        *,
        latency_ms: float,
        queue_depth: int = 0,
        dropped: bool = False,
        cpu_percent: float | None = None,
        gpu_percent: float | None = None,
        free_ram_mb: float | None = None,
        sample_telemetry: bool | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            self.last_latency_ms = max(0.0, float(latency_ms))
            self.last_queue_depth = max(0, int(queue_depth))
            if dropped:
                self.frames_dropped += 1
            else:
                self.frames_delivered += 1

            should_sample = (
                self._auto_telemetry if sample_telemetry is None else bool(sample_telemetry)
            )
            eff_cpu = cpu_percent
            eff_free_ram = free_ram_mb
            eff_total_ram: float | None = None
            if should_sample and (eff_cpu is None or eff_free_ram is None):
                sample = self._sample_telemetry_locked()
                if sample is not None:
                    if eff_cpu is None:
                        eff_cpu = float(sample.cpu_percent)
                    if eff_free_ram is None:
                        eff_free_ram = float(sample.free_ram_mb)
                    eff_total_ram = float(sample.total_ram_mb)

            if eff_cpu is not None:
                self.last_cpu_percent = float(eff_cpu)
            if gpu_percent is not None:
                self.last_gpu_percent = float(gpu_percent)
            if eff_free_ram is not None:
                self.last_free_ram_mb = float(eff_free_ram)

            pressure: list[str] = []
            if self.last_latency_ms > self.target_latency_ms:
                pressure.append("latency")
            if self.last_queue_depth > 2:
                pressure.append("queue_depth")
            if dropped:
                pressure.append("dropped_frame")
            if eff_cpu is not None and float(eff_cpu) > self.max_cpu_percent:
                pressure.append("cpu_pressure")
            if gpu_percent is not None and float(gpu_percent) > self.max_gpu_percent:
                pressure.append("gpu_pressure")
            if eff_free_ram is not None:
                has_ram_reading = (
                    eff_total_ram > 0.0
                    if eff_total_ram is not None
                    else float(eff_free_ram) >= 0.0
                )
                if has_ram_reading and float(eff_free_ram) < self.min_free_ram_mb:
                    pressure.append("ram_pressure")

            self.last_pressure_sources = tuple(pressure)
            if pressure:
                self.current_fps = max(
                    self.min_fps,
                    round(self.current_fps * self.multiplicative_beta, 3),
                )
                self.backpressure_events += 1
            else:
                next_fps = round(self.current_fps + self.additive_step, 3)
                if self.max_fps is not None:
                    next_fps = min(self.max_fps, next_fps)
                self.current_fps = next_fps
            return self.snapshot()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "current_fps": round(self.current_fps, 3),
                "min_fps": self.min_fps,
                "max_fps": self.max_fps,
                "unbounded": self.max_fps is None,
                "pacing_mode": "aimd_cpu_ram_backpressure",
                "target_latency_ms": self.target_latency_ms,
                "last_latency_ms": round(self.last_latency_ms, 3),
                "last_queue_depth": self.last_queue_depth,
                "cpu_percent": (
                    round(self.last_cpu_percent, 2)
                    if self.last_cpu_percent is not None
                    else None
                ),
                "gpu_percent": (
                    round(self.last_gpu_percent, 2)
                    if self.last_gpu_percent is not None
                    else None
                ),
                "free_ram_mb": (
                    round(self.last_free_ram_mb, 2)
                    if self.last_free_ram_mb is not None
                    else None
                ),
                "max_cpu_percent": self.max_cpu_percent,
                "max_gpu_percent": self.max_gpu_percent,
                "min_free_ram_mb": self.min_free_ram_mb,
                "pressure_sources": list(self.last_pressure_sources),
                "telemetry_source": self.last_telemetry_source,
                "backpressure_events": self.backpressure_events,
                "frames_delivered": self.frames_delivered,
                "frames_dropped": self.frames_dropped,
            }


def probe_live_capture_provider(
    *,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Probe available real native capture providers in ``fractalpus.ghost_hands``.

    Never returns mock/fake capture status; reports ``available: False`` with an
    honest ``reason`` when no live capture provider binary/daemon is present.
    """
    providers: dict[str, Any] = {}
    selected_source = "none"

    try:
        from fractalpus.ghost_hands.native_probe import resolve_ghost_hands_cli_binary

        cli_bin = resolve_ghost_hands_cli_binary(repo_root=repo_root)
        providers["ghost_hands_cli"] = {
            "available": cli_bin is not None,
            "path": str(cli_bin) if cli_bin is not None else None,
        }
        if cli_bin is not None and selected_source == "none":
            selected_source = "ghost_hands_cli_dxgi"
    except Exception as exc:  # noqa: BLE001
        providers["ghost_hands_cli"] = {"available": False, "error": str(exc)}

    try:
        from fractalpus.ghost_hands.daemon_client import DaemonClient  # noqa: F401

        providers["daemon_client"] = {"available": True}
    except Exception as exc:  # noqa: BLE001
        providers["daemon_client"] = {"available": False, "error": str(exc)}

    try:
        from fractalpus.ghost_hands.desktop_matrix import DesktopMatrix  # noqa: F401

        providers["desktop_matrix"] = {"available": True}
    except Exception as exc:  # noqa: BLE001
        providers["desktop_matrix"] = {"available": False, "error": str(exc)}

    available = selected_source != "none"
    reason = "" if available else "no_live_native_capture_binary_or_daemon_active"
    return {
        "available": available,
        "source": selected_source,
        "providers": providers,
        "reason": reason,
    }


@dataclass
class MosaicTile:
    """Live state of a single Ghost Hands desktop/browser tile."""

    tile_id: str
    lane_id: str = ""
    label: str = ""
    surface: str = "desktop"
    state: str = "autonomous"
    wall_type: str = ""
    pause_reason: str = ""
    pip_pinned: bool = False
    frame_bytes: bytes | None = None
    content_type: str = "image/jpeg"
    frame_hash: str = ""
    frame_seq: int = 0
    updated_at: str = field(default_factory=_utc_now_iso)
    focus_stolen: bool = False
    cursor_stolen: bool = False
    handoff_status: str = "none"
    worker_acknowledged: bool = False
    control_transfer_completed: bool = False
    worker_ack_by: str = ""
    worker_ack_at: str = ""
    handoff_epoch: int = 0
    worker_ack_epoch: int = 0
    seat_id: str = ""
    seat_kind: str = "desktop"
    read_only: bool = True
    frame_delta_count: int = 0
    last_delta_bytes: int = 0

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "tile_id": self.tile_id,
            "lane_id": self.lane_id or self.tile_id,
            "label": self.label or self.tile_id,
            "surface": self.surface,
            "seat_id": self.seat_id or self.tile_id,
            "seat_kind": self.seat_kind,
            "read_only": self.read_only,
            "frame_delta_count": self.frame_delta_count,
            "last_delta_bytes": self.last_delta_bytes,
            "state": self.state,
            "wall_type": self.wall_type,
            "pause_reason": self.pause_reason,
            "pip_pinned": self.pip_pinned,
            "content_type": (
                self.content_type if self.frame_bytes is not None else "image/png"
            ),
            "frame_hash": self.frame_hash,
            "frame_seq": self.frame_seq,
            "has_frame": self.frame_bytes is not None,
            "updated_at": self.updated_at,
            "focus_stolen": self.focus_stolen,
            "cursor_stolen": self.cursor_stolen,
            "handoff_status": self.handoff_status,
            "worker_acknowledged": self.worker_acknowledged,
            "control_transfer_completed": self.control_transfer_completed,
            "worker_ack_by": self.worker_ack_by,
            "worker_ack_at": self.worker_ack_at,
            "handoff_epoch": self.handoff_epoch,
        }


class MosaicPipControlCenter:
    """Watchable Mosaic & PiP Control Center v2 core engine."""

    def __init__(
        self,
        *,
        csrf_token: str | None = None,
        notifier: Callable[..., Any] | None = None,
        aimd: AimdBackpressureController | None = None,
        capture_provider: Callable[..., bytes | tuple[bytes, str] | dict[str, Any] | None] | None = None,
        repo_root: str | Path | None = None,
    ) -> None:
        self.csrf_token = csrf_token if csrf_token else secrets.token_urlsafe(32)
        self._notifier = notifier if notifier is not None else notify_tier_b_pause
        self.aimd = aimd if aimd is not None else AimdBackpressureController()
        self._capture_provider = capture_provider
        self._repo_root = Path(repo_root) if repo_root is not None else None

        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._tiles: dict[str, MosaicTile] = {}
        self._receipts: list[AuditReceipt] = []
        self._active_pip_tile_id: str | None = None
        self._event_seq: int = 0
        self._last_capture_status: dict[str, Any] = {
            "live_capture": False,
            "source": "none",
            "reason": "no_capture_attempted",
        }

    def _bump_event_locked(self) -> int:
        self._event_seq += 1
        self._cond.notify_all()
        return self._event_seq

    def wait_for_event(self, last_seq: int, *, timeout: float = 0.5) -> int:
        with self._cond:
            if self._event_seq == last_seq:
                self._cond.wait(timeout=timeout)
            return self._event_seq

    def register_tile(
        self,
        tile_id: str,
        *,
        lane_id: str = "",
        label: str = "",
        surface: str = "desktop",
        state: str = "autonomous",
        seat_id: str = "",
        seat_kind: str = "desktop",
        read_only: bool = True,
    ) -> dict[str, Any]:
        if not isinstance(tile_id, str) or not tile_id.strip():
            raise ValueError("tile_id must be a non-empty string.")
        if state not in TILE_STATES:
            raise ValueError(f"Invalid tile state {state!r}; expected one of {sorted(TILE_STATES)}.")
        tid = tile_id.strip()
        with self._cond:
            tile = self._tiles.get(tid)
            if tile is None:
                tile = MosaicTile(
                    tile_id=tid,
                    lane_id=lane_id.strip() if lane_id else tid,
                    label=label.strip() if label else tid,
                    surface=surface.strip() if surface else "desktop",
                    state=state,
                    focus_stolen=False,
                    cursor_stolen=False,
                    seat_id=seat_id.strip() if seat_id else tid,
                    seat_kind=seat_kind.strip() if seat_kind else "desktop",
                    read_only=bool(read_only),
                )
                self._tiles[tid] = tile
            else:
                if lane_id:
                    tile.lane_id = lane_id.strip()
                if label:
                    tile.label = label.strip()
                if surface:
                    tile.surface = surface.strip()
                if seat_id:
                    tile.seat_id = seat_id.strip()
                if seat_kind:
                    tile.seat_kind = seat_kind.strip()
                tile.read_only = bool(read_only)
                # Fail-closed ownership guard: re-registration cannot strip active
                # pause/takeover/human-control ownership back to autonomous.
                if not (tile.state in _LOCKED_CONTROL_STATES and state == "autonomous"):
                    tile.state = state
                tile.updated_at = _utc_now_iso()
            self._bump_event_locked()
            return tile.to_public_dict()

    def remove_tile(self, tile_id: str) -> bool:
        tid = tile_id.strip()
        with self._cond:
            removed = self._tiles.pop(tid, None) is not None
            if removed:
                if self._active_pip_tile_id == tid:
                    self._active_pip_tile_id = None
                self._bump_event_locked()
            return removed

    def push_frame(
        self,
        tile_id: str,
        frame_bytes: bytes,
        *,
        content_type: str = "image/jpeg",
        encode_latency_ms: float = 0.0,
        queue_depth: int = 0,
    ) -> dict[str, Any]:
        tid = tile_id.strip()
        raw = bytes(frame_bytes)
        digest = hashlib.sha256(raw).hexdigest()
        with self._cond:
            tile = self._tiles.get(tid)
            if tile is None:
                tile = MosaicTile(tile_id=tid)
                self._tiles[tid] = tile
            delta_changed = digest != tile.frame_hash or tile.frame_bytes is None
            if delta_changed:
                tile.frame_bytes = raw
                tile.content_type = content_type
                tile.frame_hash = digest
                tile.frame_seq += 1
                tile.frame_delta_count += 1
                tile.last_delta_bytes = len(raw)
                tile.updated_at = _utc_now_iso()
                tile.focus_stolen = False
                tile.cursor_stolen = False
                self._bump_event_locked()
            aimd_state = self.aimd.record_delivery(
                latency_ms=encode_latency_ms,
                queue_depth=queue_depth,
                dropped=False,
            )
            return {
                "tile_id": tid,
                "delta_changed": delta_changed,
                "frame_seq": tile.frame_seq,
                "frame_hash": tile.frame_hash,
                "frame_delta_count": tile.frame_delta_count,
                "last_delta_bytes": tile.last_delta_bytes,
                "focus_stolen": tile.focus_stolen,
                "cursor_stolen": tile.cursor_stolen,
                "aimd": aimd_state,
            }

    def get_tile_frame(self, tile_id: str) -> tuple[bytes, str, dict[str, Any]]:
        tid = tile_id.strip()
        with self._lock:
            tile = self._tiles.get(tid)
            if tile is None:
                raise UnknownTileError(f"Unknown tile_id: {tid!r}")
            data = tile.frame_bytes if tile.frame_bytes is not None else _PLACEHOLDER_PNG
            ctype = tile.content_type if tile.frame_bytes is not None else "image/png"
            return data, ctype, tile.to_public_dict()

    def capture_live_frame(
        self,
        tile_id: str,
        *,
        surface_id: int | None = None,
        hwnd: int | None = None,
        desktop_name: str | None = None,
        daemon_host: str = "127.0.0.1",
        daemon_port: int | None = None,
        daemon_pipe_path: str | None = None,
        fmt: str = "png",
        push: bool = True,
        encode_latency_ms: float | None = None,
    ) -> dict[str, Any]:
        """Attempt to capture a real live frame from an active native provider.

        Never generates mock/synthetic frames. Returns an honest status dict
        with ``live_capture: True/False``, ``source``, and ``reason``.
        """
        tid = tile_id.strip()
        if not tid:
            raise ValueError("tile_id must be a non-empty string.")
        t0 = time.monotonic()
        frame_bytes: bytes = b""
        content_type = f"image/{fmt.lower().lstrip('.')}"
        source = "none"
        reasons: list[str] = []

        # 1. Explicit caller-supplied live capture provider hook.
        if self._capture_provider is not None:
            try:
                raw_result = self._capture_provider(
                    tile_id=tid,
                    surface_id=surface_id,
                    hwnd=hwnd,
                    desktop_name=desktop_name,
                    fmt=fmt,
                )
                if isinstance(raw_result, tuple) and len(raw_result) == 2:
                    frame_bytes = bytes(raw_result[0] or b"")
                    content_type = str(raw_result[1] or content_type)
                    source = "custom_capture_provider"
                elif isinstance(raw_result, dict):
                    b64 = raw_result.get("data_base64") or raw_result.get("pixels_base64")
                    if isinstance(raw_result.get("bytes"), (bytes, bytearray)):
                        frame_bytes = bytes(raw_result["bytes"])
                    elif isinstance(b64, str) and b64:
                        frame_bytes = base64.b64decode(b64)
                    if raw_result.get("content_type"):
                        content_type = str(raw_result["content_type"])
                    source = str(raw_result.get("source") or "custom_capture_provider")
                elif isinstance(raw_result, (bytes, bytearray)):
                    frame_bytes = bytes(raw_result)
                    source = "custom_capture_provider"
                if not frame_bytes:
                    reasons.append("custom_capture_provider_returned_empty")
            except Exception as exc:  # noqa: BLE001
                reasons.append(f"custom_capture_provider_error:{type(exc).__name__}")

        # 2. Live loopback daemon RPC capture via DaemonClient when configured.
        if not frame_bytes and (daemon_pipe_path is not None or daemon_port is not None):
            try:
                from fractalpus.ghost_hands.daemon_client import DaemonClient

                with DaemonClient(
                    host=daemon_host,
                    port=int(daemon_port or 0),
                    pipe_path=daemon_pipe_path,
                    timeout=2.0,
                ) as client:
                    reply = client.capture_frame(
                        surface_id=surface_id,
                        fmt=fmt,
                        include_pixels=True,
                    )
                result_obj = reply.get("result", reply) if isinstance(reply, dict) else {}
                b64 = (
                    result_obj.get("data_base64")
                    or result_obj.get("pixels_base64")
                    or result_obj.get("image_base64")
                    if isinstance(result_obj, dict)
                    else None
                )
                if isinstance(b64, str) and b64:
                    frame_bytes = base64.b64decode(b64)
                    source = "daemon_client_rpc"
                    if isinstance(result_obj, dict) and result_obj.get("content_type"):
                        content_type = str(result_obj["content_type"])
                else:
                    reasons.append("daemon_client_no_pixel_payload")
            except Exception as exc:  # noqa: BLE001
                reasons.append(f"daemon_client_unavailable:{type(exc).__name__}")

        # 3. Live DesktopMatrix window capture when desktop_name + hwnd provided.
        if not frame_bytes and desktop_name and hwnd is not None and hwnd > 0:
            tmp_path: str | None = None
            try:
                from fractalpus.ghost_hands.desktop_matrix import DesktopMatrix

                fd, tmp_path = tempfile.mkstemp(prefix="gh_pip_", suffix=".png")
                os.close(fd)
                matrix = DesktopMatrix(repo_root=self._repo_root)
                matrix.capture_desktop_window(
                    desktop_name,
                    int(hwnd),
                    output_png_path=tmp_path,
                )
                if os.path.isfile(tmp_path) and os.path.getsize(tmp_path) > 0:
                    frame_bytes = Path(tmp_path).read_bytes()
                    content_type = "image/png"
                    source = "desktop_matrix_window"
                else:
                    reasons.append("desktop_matrix_empty_capture")
            except Exception as exc:  # noqa: BLE001
                reasons.append(f"desktop_matrix_unavailable:{type(exc).__name__}")
            finally:
                if tmp_path:
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass

        # 4. Native Rust DXGI CLI capture probe when binary is installed locally.
        if not frame_bytes:
            tmp_path = None
            try:
                from fractalpus.ghost_hands.native_probe import (
                    probe_rust_dxgi_ghost_hands,
                    resolve_ghost_hands_cli_binary,
                )

                cli_bin = resolve_ghost_hands_cli_binary(repo_root=self._repo_root)
                if cli_bin is not None:
                    fd, tmp_path = tempfile.mkstemp(prefix="gh_dxgi_", suffix=".png")
                    os.close(fd)
                    probe = probe_rust_dxgi_ghost_hands(
                        ghost_hands_bin_path=cli_bin,
                        hwnd=str(hwnd) if hwnd is not None else None,
                        timeout=3.0,
                        screenshot_path=tmp_path,
                        repo_root=self._repo_root,
                    )
                    if (
                        probe.get("capture_ok")
                        and os.path.isfile(tmp_path)
                        and os.path.getsize(tmp_path) > 0
                    ):
                        frame_bytes = Path(tmp_path).read_bytes()
                        content_type = "image/png"
                        source = str(probe.get("capture_backend") or "ghost_hands_cli_dxgi")
                    else:
                        reasons.append(str(probe.get("reason") or "dxgi_capture_failed"))
                else:
                    reasons.append("ghost_hands_cli_not_found")
            except Exception as exc:  # noqa: BLE001
                reasons.append(f"native_probe_error:{type(exc).__name__}")
            finally:
                if tmp_path:
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass

        elapsed_ms = (
            float(encode_latency_ms)
            if encode_latency_ms is not None
            else (time.monotonic() - t0) * 1000.0
        )

        if frame_bytes:
            push_info: dict[str, Any] = {}
            if push:
                push_info = self.push_frame(
                    tid,
                    frame_bytes,
                    content_type=content_type,
                    encode_latency_ms=elapsed_ms,
                )
            status = {
                "ok": True,
                "tile_id": tid,
                "live_capture": True,
                "source": source,
                "content_type": content_type,
                "byte_len": len(frame_bytes),
                "latency_ms": round(elapsed_ms, 3),
                "frame_seq": push_info.get("frame_seq"),
                "frame_hash": push_info.get("frame_hash"),
                "reason": "",
            }
        else:
            status = {
                "ok": False,
                "tile_id": tid,
                "live_capture": False,
                "source": "none",
                "content_type": "",
                "byte_len": 0,
                "latency_ms": round(elapsed_ms, 3),
                "reason": ";".join(reasons) if reasons else "no_live_capture_provider_available",
            }
        with self._lock:
            self._last_capture_status = dict(status)
        return status

    def _dispatch_notification(
        self,
        tile_id: str,
        receipt_id: str,
        wall_type: str,
        reason: str,
        *,
        audio_cue: bool,
    ) -> dict[str, Any] | None:
        if self._notifier is None:
            return None
        try:
            try:
                res = self._notifier(
                    tile_id,
                    receipt_id,
                    wall_type,
                    step_narration=reason,
                    audio_cue=audio_cue,
                )
            except TypeError:
                res = self._notifier(
                    tile_id,
                    receipt_id,
                    wall_type,
                    step_narration=reason,
                )
            if isinstance(res, NotificationReceipt):
                return res.to_dict()
            if isinstance(res, dict):
                return res
            return {"dispatched": bool(res)}
        except Exception as exc:  # noqa: BLE001
            return {
                "backend": "error_fallback",
                "dispatched": False,
                "fallback_used": True,
                "error": f"{type(exc).__name__}: {exc}",
            }

    def trigger_tier_b_pause(
        self,
        tile_id: str,
        *,
        wall_type: str,
        reason: str = "",
        actor: str = "ghost_hands",
        csrf_token_verified: bool = False,
        audio_cue: bool = True,
        auto_pip: bool = True,
        notify: bool = True,
    ) -> tuple[dict[str, Any], AuditReceipt]:
        normalized_wall = str(wall_type).strip().lower()
        if normalized_wall not in HARD_WALL_TYPES:
            raise InvalidWallTypeError(
                f"Invalid hard wall type {wall_type!r}; expected one of {sorted(HARD_WALL_TYPES)}."
            )
        tid = tile_id.strip()
        receipt_id = f"rcpt-{uuid.uuid4().hex[:12]}"
        with self._cond:
            tile = self._tiles.get(tid)
            if tile is None:
                raise UnknownTileError(f"Unknown tile_id: {tid!r}")
            if tile.state != "autonomous":
                raise InvalidTransitionError(
                    f"Cannot pause tile {tid!r} from state {tile.state!r}; expected 'autonomous'."
                )
            from_state = tile.state
            tile.state = "tier_b_paused"
            tile.wall_type = normalized_wall
            tile.pause_reason = reason or f"Tier-B hard wall: {normalized_wall}"
            tile.handoff_epoch += 1
            tile.handoff_status = "pending_worker_ack"
            tile.worker_acknowledged = False
            tile.control_transfer_completed = False
            tile.worker_ack_by = ""
            tile.worker_ack_at = ""
            tile.updated_at = _utc_now_iso()
            tile.focus_stolen = False
            tile.cursor_stolen = False
            if auto_pip:
                for other in self._tiles.values():
                    other.pip_pinned = False
                tile.pip_pinned = True
                self._active_pip_tile_id = tid
            notif_dict = (
                self._dispatch_notification(
                    tid,
                    receipt_id,
                    normalized_wall,
                    tile.pause_reason,
                    audio_cue=audio_cue,
                )
                if notify
                else None
            )
            receipt = AuditReceipt(
                receipt_id=receipt_id,
                tile_id=tid,
                from_state=from_state,
                to_state="tier_b_paused",
                reason=tile.pause_reason,
                wall_type=normalized_wall,
                actor=actor,
                timestamp_utc=tile.updated_at,
                csrf_token_verified=bool(csrf_token_verified),
                notification_receipt=notif_dict,
                handoff_status=tile.handoff_status,
                worker_acknowledged=tile.worker_acknowledged,
                control_transfer_completed=tile.control_transfer_completed,
                worker_ack_by=tile.worker_ack_by,
                handoff_epoch=tile.handoff_epoch,
            )
            self._receipts.append(receipt)
            self._bump_event_locked()
            return tile.to_public_dict(), receipt

    def acknowledge_worker_suspension(
        self,
        tile_id: str,
        *,
        worker_id: str = "worker",
        epoch: int | None = None,
        reason: str = "worker_suspended_at_action_boundary",
        csrf_token_verified: bool = False,
    ) -> tuple[dict[str, Any], AuditReceipt]:
        """Record cooperative worker suspension acknowledgment for the active handoff epoch."""
        tid = tile_id.strip()
        receipt_id = f"rcpt-{uuid.uuid4().hex[:12]}"
        with self._cond:
            tile = self._tiles.get(tid)
            if tile is None:
                raise UnknownTileError(f"Unknown tile_id: {tid!r}")
            if tile.state not in _LOCKED_CONTROL_STATES:
                raise InvalidTransitionError(
                    f"Cannot acknowledge suspension for tile {tid!r} in state {tile.state!r}; "
                    "expected 'tier_b_paused', 'takeover_pending', or 'human_in_control'."
                )
            if epoch is not None and int(epoch) != tile.handoff_epoch:
                raise InvalidTransitionError(
                    f"Stale worker suspension ack for tile {tid!r}: "
                    f"epoch {epoch} != current handoff_epoch {tile.handoff_epoch}."
                )
            from_state = tile.state
            ack_actor = str(worker_id).strip() or "worker"
            now_iso = _utc_now_iso()
            tile.worker_acknowledged = True
            tile.worker_ack_by = ack_actor
            tile.worker_ack_at = now_iso
            tile.worker_ack_epoch = tile.handoff_epoch
            tile.handoff_status = "acknowledged"
            if tile.state == "takeover_pending":
                tile.state = "human_in_control"
                tile.control_transfer_completed = True
            elif tile.state == "human_in_control":
                tile.control_transfer_completed = True
            tile.updated_at = now_iso
            receipt = AuditReceipt(
                receipt_id=receipt_id,
                tile_id=tid,
                from_state=from_state,
                to_state=tile.state,
                reason=reason,
                wall_type=tile.wall_type,
                actor=ack_actor,
                timestamp_utc=tile.updated_at,
                csrf_token_verified=bool(csrf_token_verified),
                handoff_status=tile.handoff_status,
                worker_acknowledged=tile.worker_acknowledged,
                control_transfer_completed=tile.control_transfer_completed,
                worker_ack_by=tile.worker_ack_by,
                handoff_epoch=tile.handoff_epoch,
            )
            self._receipts.append(receipt)
            self._bump_event_locked()
            return tile.to_public_dict(), receipt

    def take_control(
        self,
        tile_id: str,
        *,
        actor: str = "human",
        reason: str = "human_take_control",
        csrf_token_verified: bool = True,
    ) -> tuple[dict[str, Any], AuditReceipt]:
        tid = tile_id.strip()
        receipt_id = f"rcpt-{uuid.uuid4().hex[:12]}"
        with self._cond:
            tile = self._tiles.get(tid)
            if tile is None:
                raise UnknownTileError(f"Unknown tile_id: {tid!r}")
            if tile.state != "tier_b_paused":
                raise InvalidTransitionError(
                    f"Cannot take control of tile {tid!r} from state {tile.state!r}; "
                    "expected 'tier_b_paused'."
                )
            from_state = tile.state
            wall_type = tile.wall_type
            ack_valid = (
                tile.worker_acknowledged and tile.worker_ack_epoch == tile.handoff_epoch
            )
            if ack_valid:
                tile.state = "human_in_control"
                tile.handoff_status = "acknowledged"
                tile.control_transfer_completed = True
            else:
                # Honest fail-closed handoff: never claim completed control transfer
                # before the worker acknowledges suspension for this handoff epoch.
                tile.state = "takeover_pending"
                tile.handoff_status = "pending_worker_ack"
                tile.control_transfer_completed = False
            tile.updated_at = _utc_now_iso()
            for other in self._tiles.values():
                other.pip_pinned = False
            tile.pip_pinned = True
            self._active_pip_tile_id = tid
            receipt = AuditReceipt(
                receipt_id=receipt_id,
                tile_id=tid,
                from_state=from_state,
                to_state=tile.state,
                reason=reason,
                wall_type=wall_type,
                actor=actor,
                timestamp_utc=tile.updated_at,
                csrf_token_verified=bool(csrf_token_verified),
                handoff_status=tile.handoff_status,
                worker_acknowledged=tile.worker_acknowledged,
                control_transfer_completed=tile.control_transfer_completed,
                worker_ack_by=tile.worker_ack_by,
                handoff_epoch=tile.handoff_epoch,
            )
            self._receipts.append(receipt)
            self._bump_event_locked()
            return tile.to_public_dict(), receipt

    def resume_tile(
        self,
        tile_id: str,
        *,
        actor: str = "human",
        reason: str = "human_resumed",
        csrf_token_verified: bool = True,
    ) -> tuple[dict[str, Any], AuditReceipt]:
        tid = tile_id.strip()
        receipt_id = f"rcpt-{uuid.uuid4().hex[:12]}"
        with self._cond:
            tile = self._tiles.get(tid)
            if tile is None:
                raise UnknownTileError(f"Unknown tile_id: {tid!r}")
            if tile.state not in _LOCKED_CONTROL_STATES:
                raise InvalidTransitionError(
                    f"Cannot resume tile {tid!r} from state {tile.state!r}; "
                    "expected 'human_in_control', 'takeover_pending', or 'tier_b_paused'."
                )
            from_state = tile.state
            wall_type = tile.wall_type
            tile.state = "autonomous"
            tile.wall_type = ""
            tile.pause_reason = ""
            tile.handoff_status = "resumed"
            tile.worker_acknowledged = False
            tile.control_transfer_completed = False
            tile.worker_ack_by = ""
            tile.worker_ack_at = ""
            tile.updated_at = _utc_now_iso()
            tile.focus_stolen = False
            tile.cursor_stolen = False
            receipt = AuditReceipt(
                receipt_id=receipt_id,
                tile_id=tid,
                from_state=from_state,
                to_state="autonomous",
                reason=reason,
                wall_type=wall_type,
                actor=actor,
                timestamp_utc=tile.updated_at,
                csrf_token_verified=bool(csrf_token_verified),
                handoff_status=tile.handoff_status,
                worker_acknowledged=False,
                control_transfer_completed=False,
                handoff_epoch=tile.handoff_epoch,
            )
            self._receipts.append(receipt)
            self._bump_event_locked()
            return tile.to_public_dict(), receipt

    def abort_tile(
        self,
        tile_id: str,
        *,
        actor: str = "watch_server",
        reason: str = "aborted",
        csrf_token_verified: bool = False,
    ) -> tuple[dict[str, Any], AuditReceipt]:
        """Transition a tile to ``error`` on explicit abort or kill switch."""
        tid = tile_id.strip()
        receipt_id = f"rcpt-{uuid.uuid4().hex[:12]}"
        with self._cond:
            tile = self._tiles.get(tid)
            if tile is None:
                raise UnknownTileError(f"Unknown tile_id: {tid!r}")
            from_state = tile.state
            wall_type = tile.wall_type
            tile.state = "error"
            tile.pause_reason = reason
            tile.handoff_status = "none"
            tile.worker_acknowledged = False
            tile.control_transfer_completed = False
            tile.updated_at = _utc_now_iso()
            receipt = AuditReceipt(
                receipt_id=receipt_id,
                tile_id=tid,
                from_state=from_state,
                to_state="error",
                reason=reason,
                wall_type=wall_type,
                actor=actor,
                timestamp_utc=tile.updated_at,
                csrf_token_verified=bool(csrf_token_verified),
                handoff_status=tile.handoff_status,
                worker_acknowledged=False,
                control_transfer_completed=False,
                handoff_epoch=tile.handoff_epoch,
            )
            self._receipts.append(receipt)
            self._bump_event_locked()
            return tile.to_public_dict(), receipt

    def is_autonomous(self, tile_id: str) -> bool:
        """Return ``True`` only when ``tile_id`` is registered and strictly ``autonomous``."""
        tid = tile_id.strip()
        with self._lock:
            tile = self._tiles.get(tid)
            return tile is not None and tile.state == "autonomous"

    def complete_tile(
        self,
        tile_id: str,
        *,
        actor: str = "ghost_hands",
        reason: str = "lane_completed",
        csrf_token_verified: bool = False,
    ) -> tuple[dict[str, Any], AuditReceipt]:
        tid = tile_id.strip()
        receipt_id = f"rcpt-{uuid.uuid4().hex[:12]}"
        with self._cond:
            tile = self._tiles.get(tid)
            if tile is None:
                raise UnknownTileError(f"Unknown tile_id: {tid!r}")
            if tile.state != "autonomous":
                raise InvalidTransitionError(
                    f"Cannot complete tile {tid!r} from state {tile.state!r}; expected 'autonomous'."
                )
            from_state = tile.state
            tile.state = "completed"
            tile.updated_at = _utc_now_iso()
            tile.focus_stolen = False
            tile.cursor_stolen = False
            receipt = AuditReceipt(
                receipt_id=receipt_id,
                tile_id=tid,
                from_state=from_state,
                to_state="completed",
                reason=reason,
                wall_type="",
                actor=actor,
                timestamp_utc=tile.updated_at,
                csrf_token_verified=bool(csrf_token_verified),
            )
            self._receipts.append(receipt)
            self._bump_event_locked()
            return tile.to_public_dict(), receipt

    def set_pip(
        self,
        tile_id: str,
        *,
        pinned: bool = True,
        csrf_token_verified: bool = True,
    ) -> dict[str, Any]:
        del csrf_token_verified
        tid = tile_id.strip()
        with self._cond:
            tile = self._tiles.get(tid)
            if tile is None:
                raise UnknownTileError(f"Unknown tile_id: {tid!r}")
            if pinned:
                for other in self._tiles.values():
                    other.pip_pinned = False
                tile.pip_pinned = True
                self._active_pip_tile_id = tid
            else:
                tile.pip_pinned = False
                if self._active_pip_tile_id == tid:
                    self._active_pip_tile_id = None
            tile.focus_stolen = False
            tile.cursor_stolen = False
            tile.updated_at = _utc_now_iso()
            self._bump_event_locked()
            return {
                "tile": tile.to_public_dict(),
                "active_pip_tile_id": self._active_pip_tile_id,
                "focus_stolen": False,
                "cursor_stolen": False,
            }

    def get_receipts(self, tile_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if tile_id is None:
                return [r.to_dict() for r in self._receipts]
            return [r.to_dict() for r in self._receipts if r.tile_id == tile_id]

    def get_state_snapshot(self) -> dict[str, Any]:
        with self._lock:
            tiles_list = [t.to_public_dict() for t in self._tiles.values()]
            return {
                "ok": True,
                "focus_stolen": False,
                "cursor_stolen": False,
                "tile_count": len(tiles_list),
                "active_pip_tile_id": self._active_pip_tile_id,
                "tiles": tiles_list,
                "aimd": self.aimd.snapshot(),
                "live_capture": dict(self._last_capture_status),
                "receipts": [r.to_dict() for r in self._receipts],
                "hard_walls": sorted(HARD_WALL_TYPES),
                "event_seq": self._event_seq,
                "csrf_token": self.csrf_token,
            }

    def get_multi_seat_feed_snapshot(self) -> dict[str, Any]:
        with self._lock:
            seats = [t.to_public_dict() for t in self._tiles.values()]
            return {
                "ok": True,
                "read_only": True,
                "privacy_airlock": {
                    "loopback_only": True,
                    "external_uploads_allowed": False,
                    "capture_airlock_dir": str(
                        (self._repo_root / ".ops" / "captures")
                        if self._repo_root
                        else Path(".ops/captures")
                    ),
                },
                "seat_count": len(seats),
                "seats": seats,
                "aimd": self.aimd.snapshot(),
                "event_seq": self._event_seq,
            }

    def build_mosaic_html(self, auth_token: str) -> str:
        safe_auth = json.dumps(auth_token)
        safe_csrf = json.dumps(self.csrf_token)
        title_esc = html.escape("Ghost Hands Mosaic & PiP Control Center v2")
        return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title_esc}</title>
<style>
  :root {{
    --bg: #0b0e14; --panel: #131823; --border: #252f42;
    --text: #e6edf7; --muted: #8ea0ba; --ok: #22c55e;
    --warn: #f59e0b; --info: #38bdf8; --accent: #6366f1;
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; font-family: ui-sans-serif, system-ui, sans-serif; background: var(--bg); color: var(--text); }}
  header {{ display: flex; justify-content: space-between; align-items: center; padding: 14px 20px; background: var(--panel); border-bottom: 1px solid var(--border); }}
  .pill {{ font-size: 12px; padding: 3px 10px; border-radius: 999px; background: rgba(34,197,94,.14); border: 1px solid rgba(34,197,94,.4); color: #bbf7d0; }}
  main {{ padding: 18px 20px; max-width: 1600px; margin: 0 auto; }}
  .grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(320px, 1fr)); gap: 14px; }}
  .tile {{ background: var(--panel); border: 1px solid var(--border); border-radius: 10px; overflow: hidden; }}
  .tile.pip {{ border-color: var(--accent); box-shadow: 0 0 0 2px rgba(99,102,241,.35); }}
  .tile-head {{ display: flex; justify-content: space-between; align-items: center; padding: 8px 12px; border-bottom: 1px solid var(--border); }}
  .badge {{ font-size: 11px; font-weight: 700; padding: 2px 8px; border-radius: 999px; text-transform: uppercase; }}
  .badge.autonomous {{ color: #bae6fd; background: rgba(56,189,248,.16); }}
  .badge.tier_b_paused {{ color: #fde68a; background: rgba(245,158,11,.2); }}
  .badge.takeover_pending {{ color: #fdba74; background: rgba(249,115,22,.22); }}
  .badge.human_in_control {{ color: #e0e7ff; background: rgba(99,102,241,.25); }}
  .badge.completed {{ color: #bbf7d0; background: rgba(34,197,94,.2); }}
  .viewport {{ aspect-ratio: 16 / 9; background: #05070a; display: flex; align-items: center; justify-content: center; }}
  .viewport img {{ width: 100%; height: 100%; object-fit: contain; }}
  .actions {{ display: flex; gap: 6px; padding: 10px 12px; }}
  button {{ cursor: pointer; font-size: 12px; font-weight: 600; padding: 6px 10px; border-radius: 6px; border: 1px solid var(--border); background: #1b2232; color: var(--text); }}
</style>
</head>
<body>
<header>
  <div>
    <strong>{title_esc}</strong>
    <span class="pill" id="focus-pill">Focus Protected: focus_stolen=false, cursor_stolen=false</span>
  </div>
  <div id="aimd-metric">AIMD FPS: --</div>
</header>
<main>
  <section id="pip-banner" style="margin-bottom:14px;display:none;"></section>
  <div id="mosaic-grid" class="grid"></div>
</main>
<script>
(() => {{
  const AUTH = {safe_auth};
  const CSRF = {safe_csrf};
  const headers = {{
    "Authorization": "Bearer " + AUTH,
    "X-CSRF-Token": CSRF,
    "Content-Type": "application/json"
  }};
  async function act(tileId, action, payload) {{
    await fetch("/api/v2/mosaic/tile/" + encodeURIComponent(tileId) + "/" + action, {{
      method: "POST",
      headers,
      body: JSON.stringify(payload || {{}})
    }});
  }}
  function render(state) {{
    document.getElementById("aimd-metric").textContent =
      "AIMD FPS: " + (state.aimd ? state.aimd.current_fps : "--") + " | Tiles: " + (state.tile_count || 0);
    const grid = document.getElementById("mosaic-grid");
    grid.innerHTML = "";
    for (const t of (state.tiles || [])) {{
      const el = document.createElement("article");
      el.className = "tile" + (t.pip_pinned ? " pip" : "");
      el.innerHTML =
        '<div class="tile-head"><span>' + t.label + '</span><span class="badge ' + t.state + '">' + t.state + '</span></div>' +
        '<div class="viewport"><img alt="tile" src="/api/v2/mosaic/tile/' + encodeURIComponent(t.tile_id) + '/mjpeg?token=' + encodeURIComponent(AUTH) + '"></div>' +
        '<div class="actions">' +
          '<button class="btn-take" type="button">Take Control</button>' +
          '<button class="btn-resume" type="button">Resume</button>' +
          '<button class="btn-pip" type="button">' + (t.pip_pinned ? "Unpin PiP" : "Pin PiP") + '</button>' +
        '</div>';
      el.querySelector(".btn-take").addEventListener("click", () => act(t.tile_id, "take-control", {{}}));
      el.querySelector(".btn-resume").addEventListener("click", () => act(t.tile_id, "resume", {{}}));
      el.querySelector(".btn-pip").addEventListener("click", () => act(t.tile_id, "pip", {{ pinned: !t.pip_pinned }}));
      grid.appendChild(el);
    }}
  }}
  const es = new EventSource("/api/v2/mosaic/events?token=" + encodeURIComponent(AUTH));
  es.onmessage = (ev) => {{
    try {{ render(JSON.parse(ev.data)); }} catch (_e) {{}}
  }};
}})();
</script>
</body>
</html>
"""
