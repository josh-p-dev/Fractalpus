"""Fail-closed post-render integrity checks and pre-redacted capture receipts.

Pure Python 3.10+ standard library module reusing ``fractalpus.fs_atomic`` and
``fractalpus.security.github_airlock_gate``.
"""

from __future__ import annotations

import json
import wave
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json
from fractalpus.security.github_airlock_gate import (
    AirlockBlockedError,
    check_github_egress_airlock,
)

__all__ = [
    "DEFAULT_AUDIO_EXTENSIONS",
    "DEFAULT_MAX_DURATION_S",
    "DEFAULT_MIN_DURATION_S",
    "PostRenderIntegrityReport",
    "export_preredacted_capture_receipt",
    "verify_podcast_render_integrity",
]

DEFAULT_MIN_DURATION_S: float = 0.1
DEFAULT_MAX_DURATION_S: float = 3600.0
DEFAULT_AUDIO_EXTENSIONS: tuple[str, ...] = (".wav", ".mp3", ".ogg", ".flac", ".m4a")


@dataclass(frozen=True)
class PostRenderIntegrityReport:
    """Immutable result of verifying a rendered podcast segment directory."""

    ok: bool
    expected_count: int
    present_count: int
    missing_count: int
    missing_segment_ids: tuple[str, ...]
    corrupt_segments: tuple[str, ...]
    duration_issues: tuple[str, ...]
    reason_codes: tuple[str, ...]
    total_duration_s: float = 0.0
    checked_at_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable summary dict."""
        return {
            "ok": self.ok,
            "expected_count": self.expected_count,
            "present_count": self.present_count,
            "missing_count": self.missing_count,
            "missing_segment_ids": list(self.missing_segment_ids),
            "corrupt_segments": list(self.corrupt_segments),
            "duration_issues": list(self.duration_issues),
            "reason_codes": list(self.reason_codes),
            "total_duration_s": round(self.total_duration_s, 6),
            "checked_at_utc": self.checked_at_utc,
        }


def _parse_segment_spec(spec: str | Mapping[str, Any]) -> tuple[str, str | None, float | None]:
    """Normalize a segment spec into ``(segment_id, explicit_filename, duration_s)``."""
    if isinstance(spec, str):
        seg_id = spec.strip()
        if not seg_id:
            raise ValueError("expected_segments entries must be non-empty strings or dicts")
        return seg_id, None, None
    if isinstance(spec, Mapping):
        raw_id = spec.get("segment_id") or spec.get("id")
        seg_id = str(raw_id).strip() if raw_id is not None else ""
        if not seg_id:
            raise ValueError("Segment mapping must include non-empty 'segment_id' or 'id'")
        raw_file = spec.get("filename") or spec.get("path")
        filename = str(raw_file).strip() if raw_file is not None else None
        raw_dur = spec.get("duration_s")
        duration_s: float | None = None
        if raw_dur is not None:
            duration_s = float(raw_dur)
        return seg_id, filename, duration_s
    raise TypeError(f"Unsupported segment spec type: {type(spec).__name__}")


def _resolve_segment_file(
    rendered_dir: Path,
    seg_id: str,
    explicit_filename: str | None,
    extensions: Sequence[str],
) -> Path | None:
    if explicit_filename:
        candidate = Path(explicit_filename)
        if not candidate.is_absolute():
            candidate = rendered_dir / candidate
        return candidate if candidate.is_file() else None
    for ext in extensions:
        candidate = rendered_dir / f"{seg_id}{ext}"
        if candidate.is_file():
            return candidate
    return None


def _read_wav_duration_s(path: Path) -> float:
    with wave.open(str(path), "rb") as wf:
        framerate = wf.getframerate()
        nframes = wf.getnframes()
        if framerate <= 0:
            raise ValueError(f"Invalid WAV framerate: {framerate}")
        return float(nframes) / float(framerate)


def verify_podcast_render_integrity(
    expected_segments: Sequence[str | Mapping[str, Any]],
    rendered_dir: Path | str,
    *,
    min_duration_s: float = DEFAULT_MIN_DURATION_S,
    max_duration_s: float = DEFAULT_MAX_DURATION_S,
    extensions: Sequence[str] = DEFAULT_AUDIO_EXTENSIONS,
) -> PostRenderIntegrityReport:
    """Verify every expected podcast TTS segment exists, is non-empty, and has valid duration.

    Fails closed (``ok=False``) on any missing segment, zero-byte placeholder file,
    corrupt WAV header, or duration outside ``[min_duration_s, max_duration_s]``.
    Never synthesizes or pads missing segments with silence.
    """
    base_dir = Path(rendered_dir)
    missing_ids: list[str] = []
    corrupt_ids: list[str] = []
    duration_issues: list[str] = []
    reason_codes: list[str] = []
    present_count = 0
    total_duration_s = 0.0

    def _add_reason(code: str) -> None:
        if code not in reason_codes:
            reason_codes.append(code)

    for spec in expected_segments:
        seg_id, explicit_filename, spec_duration_s = _parse_segment_spec(spec)
        seg_path = _resolve_segment_file(base_dir, seg_id, explicit_filename, extensions)
        if seg_path is None:
            missing_ids.append(seg_id)
            _add_reason("missing_segment")
            continue

        present_count += 1
        try:
            size = seg_path.stat().st_size
        except OSError:
            corrupt_ids.append(seg_id)
            _add_reason("unreadable_segment")
            continue

        if size == 0:
            corrupt_ids.append(seg_id)
            _add_reason("corrupt_zero_byte_segment")
            continue

        dur_s: float | None = spec_duration_s
        if dur_s is None and seg_path.suffix.lower() == ".wav":
            try:
                dur_s = _read_wav_duration_s(seg_path)
            except (wave.Error, OSError, ValueError, EOFError):
                corrupt_ids.append(seg_id)
                _add_reason("corrupt_wav_header")
                continue

        if dur_s is not None:
            total_duration_s += max(0.0, dur_s)
            if dur_s < min_duration_s:
                duration_issues.append(
                    f"{seg_id}:duration_below_min({dur_s:.3f}s<{min_duration_s:.3f}s)"
                )
                _add_reason("duration_below_min")
            elif dur_s > max_duration_s:
                duration_issues.append(
                    f"{seg_id}:duration_above_max({dur_s:.3f}s>{max_duration_s:.3f}s)"
                )
                _add_reason("duration_above_max")

    ok = not missing_ids and not corrupt_ids and not duration_issues
    return PostRenderIntegrityReport(
        ok=ok,
        expected_count=len(expected_segments),
        present_count=present_count,
        missing_count=len(missing_ids),
        missing_segment_ids=tuple(missing_ids),
        corrupt_segments=tuple(corrupt_ids),
        duration_issues=tuple(duration_issues),
        reason_codes=tuple(reason_codes),
        total_duration_s=total_duration_s,
        checked_at_utc=datetime.now(timezone.utc).isoformat(),
    )


def export_preredacted_capture_receipt(
    report: PostRenderIntegrityReport,
    out_path: Path | str,
    *,
    repo_visibility: str = "public",
    source: str = "studio_post_render_integrity",
    fail_closed: bool = True,
) -> dict[str, Any]:
    """Scrub a render integrity report through the egress airlock and write atomically.

    Raises ``AirlockBlockedError`` without writing ``out_path`` if the airlock
    blocks the serialized payload under ``fail_closed=True``.
    """
    summary = report.to_dict()
    serialized = json.dumps(summary, sort_keys=True, ensure_ascii=False)
    airlock_receipt = check_github_egress_airlock(
        serialized,
        field_name="capture_receipt",
        repo_visibility=repo_visibility,
        source=source,
        fail_closed=fail_closed,
    )
    if fail_closed and airlock_receipt.get("blocked"):
        raise AirlockBlockedError(
            "Public airlock blocked capture_receipt export.",
            receipt=airlock_receipt,
        )

    payload = {
        "schema_version": "1.0",
        "kind": "podcast_post_render_integrity_receipt",
        "report": summary,
        "airlock_receipt": airlock_receipt,
    }
    target = Path(out_path)
    atomic_write_json(target, payload)
    return {
        "out_path": str(target),
        "ok": report.ok,
        "missing_count": report.missing_count,
        "airlock_clean": bool(airlock_receipt.get("clean")),
        "reason_codes": list(report.reason_codes),
    }
