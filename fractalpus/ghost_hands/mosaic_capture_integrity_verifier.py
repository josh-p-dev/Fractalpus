"""Deterministic Mosaic-Recorder Frame-Continuity & SHA-384 Capture-Manifest Verifier (GU-2, Issue #9199).

Verifies fail-closed across Ghost Hands mosaic recordings:
1. Contiguous sequential frame indices starting from ``0`` (no gaps, negatives, or duplicates).
2. Monotonically non-decreasing timestamps (or strictly increasing when requested), rejecting
   non-finite values and regressions with exact frame index diagnostics.
3. Exact ``SHA-384`` digest matching when raw frame bytes or file paths are supplied
   (a 1-byte tamper fails closed with exact frame index diagnostics) plus optional byte-length checks.
4. Deterministic ``SHA-384`` manifest digest over the ordered frame entries.

Invariants:
- 100% pure-Python stdlib; zero external runtime dependencies.
- Python 3.10+ compatible: uses ``datetime.timezone.utc`` (never ``datetime.UTC``).
- Uses ``hashlib.sha384`` for all frame and manifest digests (never MD5/SHA1/SHA256).
- Zero ``INVENTED_CAP`` concurrency constants and zero machine-local paths/usernames.
- Stage B (#5610) remains paused and untouched.
"""

from __future__ import annotations

import hashlib
import json
import math
import string
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

__all__ = [
    "SHA384_HEX_LEN",
    "MosaicFrameEntry",
    "MosaicIntegrityReceipt",
    "compute_frame_sha384",
    "compute_manifest_sha384",
    "verify_mosaic_capture_integrity",
]

SHA384_HEX_LEN = 96
_HEX_CHARS: frozenset[str] = frozenset(string.hexdigits)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_valid_sha384_hex(digest: Any) -> bool:
    return (
        isinstance(digest, str)
        and len(digest) == SHA384_HEX_LEN
        and all(ch in _HEX_CHARS for ch in digest)
    )


def _is_valid_int_index(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_valid_monotonic_timestamp(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def compute_frame_sha384(data: bytes | bytearray | memoryview) -> str:
    """Return the lowercase hexadecimal SHA-384 digest for raw frame bytes."""
    return hashlib.sha384(data).hexdigest()


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


@dataclass(frozen=True)
class MosaicFrameEntry:
    """Immutable descriptor for a single recorded mosaic frame."""

    frame_index: int
    timestamp_value: float
    expected_sha384: str
    frame_bytes: bytes | None = None
    file_path: str | Path | None = None
    byte_length: int | None = None

    def to_manifest_dict(self) -> dict[str, Any]:
        """Return canonical JSON-serializable representation for SHA-384 manifest hashing."""
        resolved_length: int | None = self.byte_length
        if resolved_length is None and self.frame_bytes is not None:
            resolved_length = len(self.frame_bytes)
        normalized_sha = (
            self.expected_sha384.strip().lower()
            if isinstance(self.expected_sha384, str)
            else ""
        )
        ts_out: int | float
        if _is_valid_monotonic_timestamp(self.timestamp_value):
            ts_out = (
                self.timestamp_value
                if isinstance(self.timestamp_value, int)
                else float(self.timestamp_value)
            )
        else:
            ts_out = str(self.timestamp_value)  # type: ignore[assignment]
        return {
            "byte_length": resolved_length,
            "expected_sha384": normalized_sha,
            "frame_index": self.frame_index if _is_valid_int_index(self.frame_index) else str(self.frame_index),
            "timestamp_value": ts_out,
        }


@dataclass(frozen=True)
class MosaicIntegrityReceipt:
    """Immutable SHA-384 frame-continuity and integrity verification receipt."""

    integrity_ok: bool
    frame_count: int
    manifest_sha384: str
    violations: tuple[str, ...]
    verified_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize receipt to a plain dictionary."""
        return {
            "integrity_ok": self.integrity_ok,
            "frame_count": self.frame_count,
            "manifest_sha384": self.manifest_sha384,
            "violations": list(self.violations),
            "verified_at_utc": self.verified_at_utc,
        }


def compute_manifest_sha384(entries: Sequence[MosaicFrameEntry]) -> str:
    """Compute a deterministic SHA-384 manifest digest over ordered frame entries."""
    payload = {
        "frame_count": len(entries),
        "frames": [entry.to_manifest_dict() for entry in entries],
        "schema": "fractalpus.mosaic.capture_manifest.v1",
    }
    return hashlib.sha384(_canonical_json(payload).encode("utf-8")).hexdigest()


def verify_mosaic_capture_integrity(
    entries: Sequence[MosaicFrameEntry],
    *,
    expected_manifest_sha384: str | None = None,
    require_non_empty: bool = True,
    strict_increasing: bool = False,
) -> MosaicIntegrityReceipt:
    """Verify contiguous frame continuity, monotonic timestamps, and SHA-384 integrity fail-closed.

    Args:
        entries: Ordered sequence of :class:`MosaicFrameEntry` records to verify.
        expected_manifest_sha384: Optional expected 96-hex SHA-384 manifest digest to compare against.
        require_non_empty: When ``True``, an empty sequence fails closed.
        strict_increasing: When ``True``, equal consecutive timestamps are rejected as non-monotonic.

    Returns:
        Frozen :class:`MosaicIntegrityReceipt` detailing verification outcome and exact diagnostics.
    """
    violations: list[str] = []
    manifest_sha384 = compute_manifest_sha384(entries)

    if not entries and require_non_empty:
        violations.append("empty_capture: at least one frame entry is required")

    prev_ts: float | None = None
    seen_indices: set[int] = set()

    for expected_idx, entry in enumerate(entries):
        if not isinstance(entry, MosaicFrameEntry):
            violations.append(
                f"frame[{expected_idx}]: invalid entry type {type(entry).__name__}"
            )
            continue

        # 1. Contiguous sequential frame indices starting from 0.
        raw_idx = entry.frame_index
        if not _is_valid_int_index(raw_idx):
            violations.append(
                f"frame[{expected_idx}]: invalid frame_index {raw_idx!r} (expected int)"
            )
        else:
            if raw_idx in seen_indices:
                violations.append(
                    f"frame[{expected_idx}]: duplicate frame_index {raw_idx}"
                )
            seen_indices.add(raw_idx)
            if raw_idx != expected_idx:
                violations.append(
                    f"frame[{expected_idx}]: non-contiguous frame_index {raw_idx} "
                    f"(expected {expected_idx})"
                )

        diag_idx = raw_idx if _is_valid_int_index(raw_idx) else expected_idx

        # 2. Monotonic timestamp check.
        raw_ts = entry.timestamp_value
        if not _is_valid_monotonic_timestamp(raw_ts):
            violations.append(
                f"frame[{diag_idx}]: invalid non-finite or non-numeric timestamp_value {raw_ts!r}"
            )
        else:
            ts_float = float(raw_ts)
            if prev_ts is not None:
                if strict_increasing and ts_float <= prev_ts:
                    violations.append(
                        f"frame[{diag_idx}]: timestamp regression/stall "
                        f"({ts_float!r} <= previous {prev_ts!r})"
                    )
                elif not strict_increasing and ts_float < prev_ts:
                    violations.append(
                        f"frame[{diag_idx}]: timestamp regression "
                        f"({ts_float!r} < previous {prev_ts!r})"
                    )
            prev_ts = ts_float

        # 3. Validate expected_sha384 format and byte_length metadata.
        expected_digest_raw = entry.expected_sha384
        if not _is_valid_sha384_hex(expected_digest_raw):
            violations.append(
                f"frame[{diag_idx}]: invalid expected_sha384 format "
                f"(expected {SHA384_HEX_LEN} hex characters)"
            )
            expected_digest = ""
        else:
            expected_digest = expected_digest_raw.lower()

        if entry.byte_length is not None and (
            not _is_valid_int_index(entry.byte_length) or entry.byte_length < 0
        ):
            violations.append(
                f"frame[{diag_idx}]: invalid byte_length {entry.byte_length!r} "
                "(expected non-negative int)"
            )

        # 4. Verify SHA-384 digest & byte_length when raw bytes or file_path are provided.
        actual_bytes: bytes | None = None
        if entry.frame_bytes is not None:
            if not isinstance(entry.frame_bytes, (bytes, bytearray, memoryview)):
                violations.append(
                    f"frame[{diag_idx}]: frame_bytes must be bytes-like, "
                    f"got {type(entry.frame_bytes).__name__}"
                )
            else:
                actual_bytes = bytes(entry.frame_bytes)
        elif entry.file_path is not None:
            path = Path(entry.file_path)
            try:
                actual_bytes = path.read_bytes()
            except OSError as exc:
                violations.append(
                    f"frame[{diag_idx}]: unreadable frame file_path ({exc.__class__.__name__}: {exc})"
                )

        if actual_bytes is not None:
            if (
                entry.byte_length is not None
                and _is_valid_int_index(entry.byte_length)
                and entry.byte_length >= 0
                and len(actual_bytes) != entry.byte_length
            ):
                violations.append(
                    f"frame[{diag_idx}]: byte_length mismatch "
                    f"(expected {entry.byte_length}, actual {len(actual_bytes)})"
                )
            actual_digest = compute_frame_sha384(actual_bytes)
            if expected_digest and actual_digest != expected_digest:
                violations.append(
                    f"frame[{diag_idx}]: sha384 mismatch "
                    f"(expected {expected_digest}, actual {actual_digest})"
                )

    # 5. Optional baseline manifest SHA-384 check.
    if expected_manifest_sha384 is not None:
        if not _is_valid_sha384_hex(expected_manifest_sha384):
            violations.append(
                f"manifest: invalid expected_manifest_sha384 format "
                f"(expected {SHA384_HEX_LEN} hex characters)"
            )
        elif manifest_sha384 != expected_manifest_sha384.lower():
            violations.append(
                f"manifest: sha384 mismatch "
                f"(expected {expected_manifest_sha384.lower()}, actual {manifest_sha384})"
            )

    return MosaicIntegrityReceipt(
        integrity_ok=not violations,
        frame_count=len(entries),
        manifest_sha384=manifest_sha384,
        violations=tuple(violations),
        verified_at_utc=_utc_now_iso(),
    )
