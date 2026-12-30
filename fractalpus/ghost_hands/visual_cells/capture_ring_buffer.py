"""Ring-buffer eviction and TTL cleanup for visual QA capture artifacts."""

from __future__ import annotations

import base64
import hashlib
import json
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.blood_ring_shm_bridge import (
    DirtyTileRect,
    SharedMemoryRingCursor,
    SharedMemoryTileRing,
)
from fractalpus.ghost_hands.visual_cells.capture_constants import (
    _CAPTURE_IMAGE_SUFFIXES,
    DEFAULT_CAPTURE_TTL_HOURS,
    DEFAULT_RING_BUFFER_MAX_BYTES,
    CaptureContainmentError,
)
from fractalpus.ghost_hands.visual_cells.capture_paths import (
    _is_same_or_relative,
    _parse_iso_ts,
    validate_private_capture_path,
)
from fractalpus.ghost_hands.visual_cells.effects import _emit_visual_decision_effect

_CAPTURE_VIDEO_SUFFIXES = frozenset({".mp4"})


def _prune_ring_buffer_entries(
    resolved_root: Path,
    *,
    allowed_suffixes: frozenset[str] | set[str],
    max_bytes: int,
    ttl_hours: float,
    now_ts: float | None,
) -> tuple[list[str], list[str], int, int, int, OSError | None]:
    """Prune expired and over-budget entries directly inside ``resolved_root``."""
    current_ts = float(now_ts) if now_ts is not None else time.time()
    ttl_seconds = float(ttl_hours) * 3600.0
    entries: list[dict[str, Any]] = []

    try:
        dir_entries = list(resolved_root.iterdir())
    except OSError as exc:
        return [], [], 0, 0, 0, exc

    for entry in dir_entries:
        if entry.is_symlink():
            continue
        if not entry.is_file():
            continue
        if entry.suffix.lower() not in allowed_suffixes:
            continue
        entry_resolved = entry.resolve(strict=False)
        if not _is_same_or_relative(entry_resolved, resolved_root):
            continue

        try:
            st = entry.stat()
        except OSError:
            continue
        file_size = st.st_size
        mtime = st.st_mtime

        meta_path = Path(str(entry) + ".meta.json")
        meta_valid = False
        meta_size = 0
        expires_ts: float | None = None
        created_ts: float | None = None
        if meta_path.exists() and not meta_path.is_symlink() and meta_path.is_file():
            meta_resolved = meta_path.resolve(strict=False)
            if _is_same_or_relative(meta_resolved, resolved_root):
                meta_valid = True
                try:
                    meta_size = meta_path.stat().st_size
                    meta_payload = json.loads(meta_path.read_text(encoding="utf-8"))
                    if isinstance(meta_payload, dict):
                        expires_ts = _parse_iso_ts(meta_payload.get("expires_utc"))
                        created_ts = _parse_iso_ts(meta_payload.get("created_utc"))
                except (OSError, ValueError, TypeError):
                    pass

        is_expired = False
        if (expires_ts is not None and current_ts >= expires_ts) or current_ts - mtime > ttl_seconds:
            is_expired = True

        entries.append(
            {
                "path": entry,
                "meta_path": meta_path if meta_valid else None,
                "size": file_size + meta_size,
                "sort_ts": created_ts if created_ts is not None else mtime,
                "name": entry.name,
                "expired": is_expired,
            }
        )

    def _unlink_entry(item: dict[str, Any]) -> None:
        try:
            item["path"].unlink()
        except OSError:
            pass
        mp = item["meta_path"]
        if mp is not None:
            try:
                mp.unlink()
            except OSError:
                pass

    evicted_expired: list[str] = []
    remaining: list[dict[str, Any]] = []
    for item in entries:
        if item["expired"]:
            _unlink_entry(item)
            evicted_expired.append(item["name"])
        else:
            remaining.append(item)

    total_bytes = sum(item["size"] for item in remaining)
    evicted_fifo: list[str] = []
    if total_bytes > max_bytes:
        remaining.sort(key=lambda x: (x["sort_ts"], x["name"]))
        kept: list[dict[str, Any]] = []
        for item in remaining:
            if total_bytes > max_bytes:
                _unlink_entry(item)
                total_bytes -= item["size"]
                evicted_fifo.append(item["name"])
            else:
                kept.append(item)
        remaining = kept

    return evicted_expired, evicted_fifo, len(remaining), max(0, total_bytes), len(entries), None


def enforce_capture_ring_buffer(
    capture_root: str | Path,
    *,
    max_bytes: int = DEFAULT_RING_BUFFER_MAX_BYTES,
    ttl_hours: float = DEFAULT_CAPTURE_TTL_HOURS,
    now_ts: float | None = None,
    include_video: bool = False,
) -> dict[str, Any]:
    """Enforce TTL expiry and FIFO byte budget on capture artifacts and their .meta.json sidecars."""
    ring_receipt = f"vqa_ring:{hashlib.sha256(str(capture_root).encode('utf-8')).hexdigest()[:12]}"
    try:
        resolved_root = validate_private_capture_path(capture_root)
    except CaptureContainmentError as exc:
        _emit_visual_decision_effect(
            organ_id="fractalpus.ghost_hands.visual_qa_runner",
            action="enforce_capture_ring_buffer",
            consumer_id="fractalpus.ghost_hands.visual_qa_runner.run_visual_qa",
            activation_mechanism="capture_ring_buffer_ttl_fifo",
            before=f"root={capture_root}",
            after=f"rejected:{type(exc).__name__}",
            receipt_id=ring_receipt,
            effective=False,
            detail={"error": str(exc)},
        )
        raise
    max_bytes_i = int(max_bytes)
    if not resolved_root.exists():
        _emit_visual_decision_effect(
            organ_id="fractalpus.ghost_hands.visual_qa_runner",
            action="enforce_capture_ring_buffer",
            consumer_id="fractalpus.ghost_hands.visual_qa_runner.run_visual_qa",
            activation_mechanism="capture_ring_buffer_ttl_fifo",
            before=f"root_missing:max_bytes={max_bytes_i}",
            after="remaining=0:bytes=0:evicted=0",
            receipt_id=ring_receipt,
            effective=True,
        )
        return {
            "capture_root": str(resolved_root),
            "evicted_expired": [],
            "evicted_fifo": [],
            "remaining_files": 0,
            "remaining_bytes": 0,
            "max_bytes": max_bytes_i,
        }

    allowed_suffixes = (
        frozenset(_CAPTURE_IMAGE_SUFFIXES) | _CAPTURE_VIDEO_SUFFIXES
        if include_video
        else _CAPTURE_IMAGE_SUFFIXES
    )
    evicted_expired, evicted_fifo, remaining_files, remaining_bytes, entry_count, iter_exc = (
        _prune_ring_buffer_entries(
            resolved_root,
            allowed_suffixes=allowed_suffixes,
            max_bytes=max_bytes_i,
            ttl_hours=ttl_hours,
            now_ts=now_ts,
        )
    )
    if iter_exc is not None:
        _emit_visual_decision_effect(
            organ_id="fractalpus.ghost_hands.visual_qa_runner",
            action="enforce_capture_ring_buffer",
            consumer_id="fractalpus.ghost_hands.visual_qa_runner.run_visual_qa",
            activation_mechanism="capture_ring_buffer_ttl_fifo",
            before=f"root={resolved_root}:max_bytes={max_bytes_i}",
            after=f"iterdir_error:{type(iter_exc).__name__}",
            receipt_id=ring_receipt,
            effective=False,
            detail={"error": str(iter_exc)},
        )
        return {
            "capture_root": str(resolved_root),
            "evicted_expired": [],
            "evicted_fifo": [],
            "remaining_files": 0,
            "remaining_bytes": 0,
            "max_bytes": max_bytes_i,
        }

    _emit_visual_decision_effect(
        organ_id="fractalpus.ghost_hands.visual_qa_runner",
        action="enforce_capture_ring_buffer",
        consumer_id="fractalpus.ghost_hands.visual_qa_runner.run_visual_qa",
        activation_mechanism="capture_ring_buffer_ttl_fifo",
        before=f"entries={entry_count}:max_bytes={max_bytes_i}",
        after=(
            f"remaining={remaining_files}:bytes={remaining_bytes}"
            f":evicted={len(evicted_expired) + len(evicted_fifo)}"
        ),
        receipt_id=ring_receipt,
        effective=True,
        detail={
            "evicted_expired_count": len(evicted_expired),
            "evicted_fifo_count": len(evicted_fifo),
            "remaining_files": remaining_files,
            "remaining_bytes": remaining_bytes,
        },
    )
    return {
        "capture_root": str(resolved_root),
        "evicted_expired": evicted_expired,
        "evicted_fifo": evicted_fifo,
        "remaining_files": remaining_files,
        "remaining_bytes": remaining_bytes,
        "max_bytes": max_bytes_i,
    }


def enforce_temporal_clip_ring_buffer(
    captures_dir: str | Path,
    *,
    repo_root: str | Path | None = None,
    max_bytes: int = DEFAULT_RING_BUFFER_MAX_BYTES,
    ttl_hours: float = DEFAULT_CAPTURE_TTL_HOURS,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Enforce TTL expiry and FIFO byte budget on temporal .mp4 clips in .ops/captures/."""
    from fractalpus.ghost_hands.temporal_ring import validate_ops_captures_dir

    resolved_root = validate_ops_captures_dir(captures_dir, repo_root=repo_root)
    max_bytes_i = int(max_bytes)
    if not resolved_root.exists():
        return {
            "capture_root": str(resolved_root),
            "evicted_expired": [],
            "evicted_fifo": [],
            "remaining_files": 0,
            "remaining_bytes": 0,
            "max_bytes": max_bytes_i,
        }

    evicted_expired, evicted_fifo, remaining_files, remaining_bytes, _entry_count, iter_exc = (
        _prune_ring_buffer_entries(
            resolved_root,
            allowed_suffixes=_CAPTURE_VIDEO_SUFFIXES,
            max_bytes=max_bytes_i,
            ttl_hours=ttl_hours,
            now_ts=now_ts,
        )
    )
    if iter_exc is not None:
        return {
            "capture_root": str(resolved_root),
            "evicted_expired": [],
            "evicted_fifo": [],
            "remaining_files": 0,
            "remaining_bytes": 0,
            "max_bytes": max_bytes_i,
        }

    return {
        "capture_root": str(resolved_root),
        "evicted_expired": evicted_expired,
        "evicted_fifo": evicted_fifo,
        "remaining_files": remaining_files,
        "remaining_bytes": remaining_bytes,
        "max_bytes": max_bytes_i,
    }


@dataclass(frozen=True)
class TemporalFrameEntry:
    """Single timestamped visual frame (and optional clip) in a temporal ring buffer."""

    timestamp_s: float
    frame_bytes: bytes
    mime_type: str = "image/jpeg"
    sha256: str = ""
    dirty_tiles: tuple[Any, ...] = ()
    delta_metadata: dict[str, Any] = field(default_factory=dict)
    video_bytes: bytes | None = None
    video_mime_type: str = "video/mp4"

    def __post_init__(self) -> None:
        if not self.sha256:
            object.__setattr__(self, "sha256", hashlib.sha256(self.frame_bytes).hexdigest())

    @property
    def size_bytes(self) -> int:
        video_len = len(self.video_bytes) if self.video_bytes is not None else 0
        return len(self.frame_bytes) + video_len


@dataclass(frozen=True)
class TemporalAudioChunk:
    """Single timestamped audio chunk synchronized with temporal visual frames."""

    timestamp_s: float
    duration_s: float
    audio_bytes: bytes
    audio_format: str = "wav"

    @property
    def size_bytes(self) -> int:
        return len(self.audio_bytes)


@dataclass(frozen=True)
class TemporalAVWindow:
    """Immutable snapshot of synchronized temporal frames and audio chunks."""

    frames: tuple[TemporalFrameEntry, ...]
    audio_chunks: tuple[TemporalAudioChunk, ...]
    start_timestamp_s: float | None
    end_timestamp_s: float | None
    total_bytes: int


class TemporalAVRingBuffer:
    """Thread-safe FIFO ring buffer for synchronized temporal frames and audio chunks."""

    def __init__(
        self,
        *,
        max_frames: int = 120,
        max_audio_chunks: int = 240,
        max_bytes: int = DEFAULT_RING_BUFFER_MAX_BYTES,
        window_seconds: float | None = 30.0,
        shm_ring: SharedMemoryTileRing | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._max_frames = max(0, int(max_frames))
        self._max_audio_chunks = max(0, int(max_audio_chunks))
        self._max_bytes = max(0, int(max_bytes))
        self._window_seconds = float(window_seconds) if window_seconds is not None else None
        self._frames: deque[TemporalFrameEntry] = deque()
        self._audio_chunks: deque[TemporalAudioChunk] = deque()
        self._total_bytes = 0
        self._shm_ring: SharedMemoryTileRing | None = shm_ring
        self._shm_cursors: dict[str, SharedMemoryRingCursor] = {}

    def attach_shm_ring(
        self,
        ring: SharedMemoryTileRing | None = None,
        *,
        capacity: int | None = None,
        path: Path | str | None = None,
    ) -> SharedMemoryTileRing:
        """Attach an existing ``SharedMemoryTileRing`` or create a new one."""
        with self._lock:
            new_ring = (
                ring
                if ring is not None
                else SharedMemoryTileRing(path=path, capacity=capacity)
            )
            if self._shm_ring is not None and self._shm_ring is not new_ring:
                self._shm_cursors.clear()
            self._shm_ring = new_ring
            return new_ring

    def _publish_dirty_tiles_locked(
        self,
        *,
        entry: TemporalFrameEntry,
        seat_id: str,
        timestamp_us: int,
    ) -> None:
        if self._shm_ring is None:
            return
        if not entry.dirty_tiles:
            rect = DirtyTileRect(
                x=0,
                y=0,
                w=0,
                h=0,
                seat_id=seat_id,
                delta_digest=entry.sha256,
                payload_bytes=len(entry.frame_bytes),
                timestamp_us=timestamp_us,
            )
            self._shm_ring.push(
                seat_id=rect.seat_id,
                tile_x=int(rect.x),
                tile_y=int(rect.y),
                tile_w=int(rect.w),
                tile_h=int(rect.h),
                delta_digest=rect.delta_digest,
                payload_bytes=int(rect.payload_bytes),
                timestamp_us=int(rect.timestamp_us) if rect.timestamp_us is not None else timestamp_us,
                perception_only=True,
            )
            return

        for tile in entry.dirty_tiles:
            if isinstance(tile, DirtyTileRect):
                self._shm_ring.push(
                    seat_id=tile.seat_id or seat_id,
                    tile_x=int(tile.x),
                    tile_y=int(tile.y),
                    tile_w=int(tile.w),
                    tile_h=int(tile.h),
                    delta_digest=tile.delta_digest or entry.sha256,
                    payload_bytes=int(tile.payload_bytes),
                    timestamp_us=(
                        int(tile.timestamp_us) if tile.timestamp_us is not None else timestamp_us
                    ),
                    perception_only=bool(getattr(tile, "perception_only", True)),
                )
            elif isinstance(tile, dict):
                raw_ts = tile.get("timestamp_us")
                self._shm_ring.push(
                    seat_id=str(tile.get("seat_id") or seat_id),
                    tile_x=int(tile.get("tile_x", tile.get("x", 0))),
                    tile_y=int(tile.get("tile_y", tile.get("y", 0))),
                    tile_w=int(tile.get("tile_w", tile.get("w", 0))),
                    tile_h=int(tile.get("tile_h", tile.get("h", 0))),
                    delta_digest=str(tile.get("delta_digest") or entry.sha256),
                    payload_bytes=int(tile.get("payload_bytes", len(entry.frame_bytes))),
                    timestamp_us=int(raw_ts) if raw_ts is not None else timestamp_us,
                    perception_only=bool(tile.get("perception_only", True)),
                )
            elif isinstance(tile, (tuple, list)) and len(tile) == 4:
                self._shm_ring.push(
                    seat_id=seat_id,
                    tile_x=int(tile[0]),
                    tile_y=int(tile[1]),
                    tile_w=int(tile[2]),
                    tile_h=int(tile[3]),
                    delta_digest=entry.sha256,
                    payload_bytes=len(entry.frame_bytes),
                    timestamp_us=timestamp_us,
                    perception_only=True,
                )

    def create_shm_cursor(
        self,
        reader_id: str,
        *,
        start_at: str = "tail",
        recovery_policy: str = "oldest_valid",
    ) -> SharedMemoryRingCursor:
        """Create and register a named shared-memory ring cursor."""
        with self._lock:
            if self._shm_ring is None:
                self.attach_shm_ring()
            assert self._shm_ring is not None
            cursor = self._shm_ring.create_cursor(
                reader_id=reader_id,
                start_at=start_at,
                recovery_policy=recovery_policy,
            )
            self._shm_cursors[reader_id] = cursor
            return cursor

    def poll_shm_dirty_tiles(
        self,
        reader_id: str,
        *,
        max_items: int | None = None,
    ) -> dict[str, Any]:
        """Poll dirty-tile perception deltas for ``reader_id`` with backpressure status."""
        with self._lock:
            cursor = self._shm_cursors.get(reader_id)
            if cursor is None:
                cursor = self.create_shm_cursor(reader_id, start_at="tail")
            batch = cursor.read_batch(max_items=max_items)
            assert self._shm_ring is not None
            result = dict(batch)
            result["reader_id"] = reader_id
            result["backpressure"] = self._shm_ring.backpressure_status()
            return result

    def shared_world_state_snapshot(self) -> dict[str, Any]:
        """Return a summary snapshot of attached shared-memory world state and readers."""
        with self._lock:
            return {
                "shm_attached": self._shm_ring is not None,
                "backpressure": (
                    self._shm_ring.backpressure_status() if self._shm_ring is not None else None
                ),
                "active_readers": sorted(self._shm_cursors.keys()),
                "frame_count": len(self._frames),
                "total_bytes": self._total_bytes,
            }

    def _evict_locked(self, now_ts: float | None = None) -> None:
        if self._window_seconds is not None:
            latest_ts = now_ts
            if latest_ts is None:
                candidates: list[float] = []
                if self._frames:
                    candidates.append(self._frames[-1].timestamp_s)
                if self._audio_chunks:
                    candidates.append(self._audio_chunks[-1].timestamp_s)
                if candidates:
                    latest_ts = max(candidates)
            if latest_ts is not None:
                cutoff = latest_ts - self._window_seconds
                while self._frames and self._frames[0].timestamp_s < cutoff:
                    self._total_bytes -= self._frames.popleft().size_bytes
                while self._audio_chunks and self._audio_chunks[0].timestamp_s < cutoff:
                    self._total_bytes -= self._audio_chunks.popleft().size_bytes

        while len(self._frames) > self._max_frames:
            self._total_bytes -= self._frames.popleft().size_bytes
        while len(self._audio_chunks) > self._max_audio_chunks:
            self._total_bytes -= self._audio_chunks.popleft().size_bytes

        while self._total_bytes > self._max_bytes and (self._frames or self._audio_chunks):
            if self._frames and self._audio_chunks:
                if self._frames[0].timestamp_s <= self._audio_chunks[0].timestamp_s:
                    self._total_bytes -= self._frames.popleft().size_bytes
                else:
                    self._total_bytes -= self._audio_chunks.popleft().size_bytes
            elif self._frames:
                self._total_bytes -= self._frames.popleft().size_bytes
            else:
                self._total_bytes -= self._audio_chunks.popleft().size_bytes

        self._total_bytes = max(self._total_bytes, 0)

    def push_frame(
        self,
        frame_bytes: bytes,
        *,
        timestamp_s: float | None = None,
        mime_type: str = "image/jpeg",
        sha256: str = "",
        dirty_tiles: tuple[Any, ...] | list[Any] = (),
        delta_metadata: dict[str, Any] | None = None,
        video_bytes: bytes | None = None,
        video_mime_type: str = "video/mp4",
        seat_id: str = "seat-0",
    ) -> TemporalFrameEntry:
        """Append a visual frame (and optional video clip) and enforce ring capacity."""
        ts = float(timestamp_s) if timestamp_s is not None else time.time()
        entry = TemporalFrameEntry(
            timestamp_s=ts,
            frame_bytes=frame_bytes,
            mime_type=mime_type,
            sha256=sha256,
            dirty_tiles=tuple(dirty_tiles),
            delta_metadata=dict(delta_metadata) if delta_metadata is not None else {},
            video_bytes=video_bytes,
            video_mime_type=video_mime_type,
        )
        with self._lock:
            self._frames.append(entry)
            self._total_bytes += entry.size_bytes
            self._evict_locked(now_ts=ts)
            if self._shm_ring is not None:
                self._publish_dirty_tiles_locked(
                    entry=entry,
                    seat_id=seat_id,
                    timestamp_us=int(ts * 1_000_000),
                )
        return entry

    def push_audio(
        self,
        audio_bytes: bytes,
        *,
        timestamp_s: float | None = None,
        duration_s: float = 0.0,
        audio_format: str = "wav",
    ) -> TemporalAudioChunk:
        """Append a synchronized audio chunk and enforce ring capacity."""
        ts = float(timestamp_s) if timestamp_s is not None else time.time()
        chunk = TemporalAudioChunk(
            timestamp_s=ts,
            duration_s=float(duration_s),
            audio_bytes=audio_bytes,
            audio_format=audio_format,
        )
        with self._lock:
            self._audio_chunks.append(chunk)
            self._total_bytes += chunk.size_bytes
            self._evict_locked(now_ts=ts)
        return chunk

    def snapshot(
        self,
        *,
        window_seconds: float | None = None,
        max_frames: int | None = None,
        include_audio: bool = True,
    ) -> TemporalAVWindow:
        """Return an immutable synchronized snapshot of the ring buffer."""
        with self._lock:
            frames = list(self._frames)
            audio = list(self._audio_chunks) if include_audio else []
            effective_window = self._window_seconds if window_seconds is None else window_seconds
            if effective_window is not None:
                timestamps: list[float] = []
                if frames:
                    timestamps.append(frames[-1].timestamp_s)
                if audio:
                    timestamps.append(audio[-1].timestamp_s)
                if timestamps:
                    cutoff = max(timestamps) - float(effective_window)
                    frames = [f for f in frames if f.timestamp_s >= cutoff]
                    audio = [a for a in audio if a.timestamp_s >= cutoff]
            if max_frames is not None and max_frames >= 0 and len(frames) > max_frames:
                frames = frames[-max_frames:] if max_frames > 0 else []

            all_ts = [f.timestamp_s for f in frames] + [a.timestamp_s for a in audio]
            total_bytes = sum(f.size_bytes for f in frames) + sum(a.size_bytes for a in audio)
            return TemporalAVWindow(
                frames=tuple(frames),
                audio_chunks=tuple(audio),
                start_timestamp_s=min(all_ts) if all_ts else None,
                end_timestamp_s=max(all_ts) if all_ts else None,
                total_bytes=total_bytes,
            )

    def clear(self) -> None:
        """Remove all buffered frames and audio chunks."""
        with self._lock:
            self._frames.clear()
            self._audio_chunks.clear()
            self._total_bytes = 0

    def stats(self) -> dict[str, Any]:
        """Return current buffer occupancy and configured limits."""
        with self._lock:
            return {
                "frame_count": len(self._frames),
                "audio_chunk_count": len(self._audio_chunks),
                "total_bytes": self._total_bytes,
                "max_frames": self._max_frames,
                "max_audio_chunks": self._max_audio_chunks,
                "max_bytes": self._max_bytes,
                "window_seconds": self._window_seconds,
                "shm_attached": self._shm_ring is not None,
                "shm_backpressure": (
                    self._shm_ring.backpressure_status() if self._shm_ring is not None else None
                ),
            }

    def export_s2_multimodal_blocks(
        self,
        *,
        window_seconds: float | None = None,
        max_frames: int | None = None,
        include_audio: bool = True,
        include_video: bool = False,
    ) -> list[dict[str, Any]]:
        """Export buffered frames/video/audio as OpenRouter-compatible multimodal content blocks."""
        window = self.snapshot(
            window_seconds=window_seconds,
            max_frames=max_frames,
            include_audio=include_audio,
        )
        blocks: list[dict[str, Any]] = []
        for frame in window.frames:
            frame_b64 = base64.b64encode(frame.frame_bytes).decode("ascii")
            blocks.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{frame.mime_type};base64,{frame_b64}"},
                }
            )
            if include_video and frame.video_bytes:
                video_b64 = base64.b64encode(frame.video_bytes).decode("ascii")
                blocks.append(
                    {
                        "type": "video_url",
                        "video_url": {"url": f"data:{frame.video_mime_type};base64,{video_b64}"},
                    }
                )
        if include_audio:
            for chunk in window.audio_chunks:
                audio_b64 = base64.b64encode(chunk.audio_bytes).decode("ascii")
                blocks.append(
                    {
                        "type": "input_audio",
                        "input_audio": {
                            "data": audio_b64,
                            "format": chunk.audio_format,
                        },
                    }
                )
        return blocks


_SHARED_AV_RING_BUFFERS: dict[str, TemporalAVRingBuffer] = {}
_SHARED_AV_RING_BUFFERS_LOCK = threading.Lock()


def get_shared_av_ring_buffer(channel: str = "default") -> TemporalAVRingBuffer:
    """Return the shared named ``TemporalAVRingBuffer`` for multi-agent coordination."""
    key = str(channel) if channel else "default"
    with _SHARED_AV_RING_BUFFERS_LOCK:
        buf = _SHARED_AV_RING_BUFFERS.get(key)
        if buf is None:
            buf = TemporalAVRingBuffer()
            _SHARED_AV_RING_BUFFERS[key] = buf
        return buf
