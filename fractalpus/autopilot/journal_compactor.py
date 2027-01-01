"""Cross-OS file-lock contention telemetry and atomic JSONL journal compactor (FB-2 #8903).

Pure Python 3.10+ standard library implementation using ``fractalpus.fs_atomic``
for atomic replacement (never in-place truncation).
"""

from __future__ import annotations

import json
import math
import platform as _platform
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.autopilot.artifact_retention_compactor import (
    ArtifactRetentionPolicy,
    ArtifactRetentionSafetyError,
    PlannedArtifactAction,
    RetentionCompactionReceipt,
    execute_artifact_compaction,
    plan_artifact_compaction,
)
from fractalpus.fs_atomic import atomic_write_text


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sanitize_non_negative_float(value: Any) -> float:
    """Return a finite non-negative float, coercing invalid/NaN/inf/negative values to 0.0."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    fval = float(value)
    if not math.isfinite(fval) or fval < 0.0:
        return 0.0
    return fval


def _make_hashable_key(raw_key: Any) -> Any:
    """Normalize an extracted entity key into a hashable dict key."""
    if raw_key is None:
        return None
    try:
        hash(raw_key)
        return raw_key
    except TypeError:
        return json.dumps(raw_key, sort_keys=True, ensure_ascii=False, default=str)


@dataclass(frozen=True)
class LockContentionSample:
    """Single cross-OS file-lock acquisition timing sample."""

    lock_name: str
    wait_ms: float
    acquired: bool
    timed_out: bool
    platform: str = ""
    timestamp_utc: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "wait_ms", _sanitize_non_negative_float(self.wait_ms))
        if not self.platform:
            object.__setattr__(self, "platform", _platform.system().lower() or "unknown")
        if not self.timestamp_utc:
            object.__setattr__(self, "timestamp_utc", _utc_now_iso())


@dataclass(frozen=True)
class CompactionReceipt:
    """Receipt returned by ``compact_jsonl_journal``."""

    path: str
    records_in: int
    records_out: int
    duplicates_removed: int
    malformed_lines_skipped: int
    bytes_before: int
    bytes_after: int
    bytes_reclaimed: int
    compacted: bool
    timestamp_utc: str


def summarize_lock_contention(samples: Sequence[LockContentionSample]) -> dict[str, Any]:
    """Compute deterministic cross-OS lock-contention telemetry for ``samples``."""
    count = len(samples)
    if count == 0:
        return {
            "count": 0,
            "acquired_count": 0,
            "timeout_count": 0,
            "max_wait_ms": 0.0,
            "mean_wait_ms": 0.0,
            "p95_wait_ms": 0.0,
            "platforms": {},
        }

    waits: list[float] = []
    acquired_count = 0
    timeout_count = 0
    platforms: dict[str, int] = {}

    for sample in samples:
        waits.append(_sanitize_non_negative_float(sample.wait_ms))
        if sample.acquired:
            acquired_count += 1
        if sample.timed_out:
            timeout_count += 1
        plat = (sample.platform or "unknown").lower()
        platforms[plat] = platforms.get(plat, 0) + 1

    waits.sort()
    max_wait_ms = waits[-1]
    mean_wait_ms = sum(waits) / count
    p95_idx = min(count - 1, max(0, math.ceil(0.95 * count) - 1))
    p95_wait_ms = waits[p95_idx]

    return {
        "count": count,
        "acquired_count": acquired_count,
        "timeout_count": timeout_count,
        "max_wait_ms": round(max_wait_ms, 4),
        "mean_wait_ms": round(mean_wait_ms, 4),
        "p95_wait_ms": round(p95_wait_ms, 4),
        "platforms": dict(sorted(platforms.items())),
    }


def compact_jsonl_journal(
    path: str | Path,
    *,
    entity_key: str | Callable[[Any], Any] | None = None,
    tail_window: int | None = None,
    quarantine_path: str | Path | None = None,
    dry_run: bool = False,
) -> CompactionReceipt:
    """Atomically compact a JSONL journal by entity key and/or tail window.

    Uses ``fractalpus.fs_atomic.atomic_write_text`` so the target file is never
    truncated in place. Malformed lines are skipped (and optionally written
    atomically to ``quarantine_path``).
    """
    if tail_window is not None and (
        isinstance(tail_window, bool) or not isinstance(tail_window, int) or tail_window < 0
    ):
        raise ValueError(f"tail_window must be a non-negative integer, got {tail_window!r}")

    target = Path(path)
    ts = _utc_now_iso()
    if not target.exists():
        return CompactionReceipt(
            path=str(target),
            records_in=0,
            records_out=0,
            duplicates_removed=0,
            malformed_lines_skipped=0,
            bytes_before=0,
            bytes_after=0,
            bytes_reclaimed=0,
            compacted=False,
            timestamp_utc=ts,
        )

    raw_bytes = target.read_bytes()
    bytes_before = len(raw_bytes)
    if bytes_before == 0:
        return CompactionReceipt(
            path=str(target),
            records_in=0,
            records_out=0,
            duplicates_removed=0,
            malformed_lines_skipped=0,
            bytes_before=0,
            bytes_after=0,
            bytes_reclaimed=0,
            compacted=False,
            timestamp_utc=ts,
        )

    if callable(entity_key):
        key_fn: Callable[[Any], Any] | None = entity_key
    elif isinstance(entity_key, str) and entity_key:
        field_name = entity_key

        def _extract_field(rec: Any) -> Any:
            return rec.get(field_name) if isinstance(rec, dict) else None

        key_fn = _extract_field
    else:
        key_fn = None

    records_in = 0
    duplicates_removed = 0
    malformed_lines: list[str] = []
    # Each entry is (serialized_record_line, key_token_or_none)
    surviving: list[Any] = []
    key_index: dict[Any, int] = {}

    raw_text = raw_bytes.decode("utf-8", errors="replace")
    for raw_line in raw_text.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            malformed_lines.append(stripped)
            continue

        records_in += 1
        if key_fn is not None:
            key_token = _make_hashable_key(key_fn(parsed))
            if key_token is not None:
                prev_idx = key_index.get(key_token)
                if prev_idx is not None:
                    surviving[prev_idx] = None
                    duplicates_removed += 1
                key_index[key_token] = len(surviving)
        surviving.append(parsed)

    compacted_records = [rec for rec in surviving if rec is not None]
    if tail_window is not None:
        compacted_records = [] if tail_window == 0 else compacted_records[-tail_window:]

    new_lines = [
        json.dumps(rec, separators=(",", ":"), ensure_ascii=False)
        for rec in compacted_records
    ]
    new_text = ("\n".join(new_lines) + "\n") if new_lines else ""
    bytes_after = len(new_text.encode("utf-8"))
    bytes_reclaimed = max(0, bytes_before - bytes_after)
    records_out = len(compacted_records)
    malformed_skipped = len(malformed_lines)

    needs_write = (
        bytes_after != bytes_before
        or duplicates_removed > 0
        or malformed_skipped > 0
        or records_out != records_in
    )
    compacted = (not dry_run) and needs_write

    if not dry_run:
        if quarantine_path is not None and malformed_lines:
            q_text = "\n".join(malformed_lines) + "\n"
            atomic_write_text(quarantine_path, q_text, encoding="utf-8")
        if compacted:
            atomic_write_text(target, new_text, encoding="utf-8")

    return CompactionReceipt(
        path=str(target),
        records_in=records_in,
        records_out=records_out,
        duplicates_removed=duplicates_removed,
        malformed_lines_skipped=malformed_skipped,
        bytes_before=bytes_before,
        bytes_after=bytes_after,
        bytes_reclaimed=bytes_reclaimed,
        compacted=compacted,
        timestamp_utc=ts,
    )


def compact_autopilot_artifacts(
    root_path: str | Path,
    policy: ArtifactRetentionPolicy,
    *,
    receipt_path: str | Path | None = None,
    now_utc: datetime | None = None,
) -> RetentionCompactionReceipt:
    """Delegate disk-quota and artifact/log retention compaction to ``artifact_retention_compactor``."""
    if policy.dry_run:
        return plan_artifact_compaction(root_path, policy, now_utc=now_utc)
    return execute_artifact_compaction(
        root_path,
        policy,
        receipt_path=receipt_path,
        now_utc=now_utc,
    )


__all__ = [
    "ArtifactRetentionPolicy",
    "ArtifactRetentionSafetyError",
    "CompactionReceipt",
    "LockContentionSample",
    "PlannedArtifactAction",
    "RetentionCompactionReceipt",
    "compact_autopilot_artifacts",
    "compact_jsonl_journal",
    "execute_artifact_compaction",
    "plan_artifact_compaction",
    "summarize_lock_contention",
]
