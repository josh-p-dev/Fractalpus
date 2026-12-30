"""Ring-buffer eviction and TTL cleanup for visual QA capture artifacts."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any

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
