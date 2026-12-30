"""Private capture path containment, root resolution, and metadata writer."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError
from fractalpus.ghost_hands.privacy_rail import (
    validate_private_capture_path as _canonical_validate_private_capture_path,
)
from fractalpus.ghost_hands.visual_cells.capture_constants import (
    CAPTURE_META_SCHEMA_VERSION,
    DEFAULT_CAPTURE_CODEC,
    DEFAULT_CAPTURE_QUALITY,
    DEFAULT_CAPTURE_TTL_HOURS,
    DEFAULT_RING_BUFFER_MAX_BYTES,
    CaptureContainmentError,
)
from fractalpus.ghost_hands.visual_cells.capture_target import _atomic_write_text
from fractalpus.ghost_hands.visual_cells.effects import _emit_visual_decision_effect


def _normalize_for_compare(path: Path) -> Path:
    return Path(os.path.normcase(str(path)))


def _is_same_or_relative(cand: Path, base: Path) -> bool:
    c = _normalize_for_compare(cand)
    b = _normalize_for_compare(base)
    try:
        c.relative_to(b)
        return True
    except ValueError:
        return False


def _parse_iso_ts(value: Any) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _safe_telemetry_digest(value: Any) -> str:
    """Return an opaque 12-hex SHA-256 digest without raising on surrogate paths."""
    try:
        raw = str(value).encode("utf-8", errors="surrogateescape")
    except Exception:
        raw = repr(value).encode("utf-8", errors="replace")
    return hashlib.sha256(raw).hexdigest()[:12]


def validate_private_capture_path(
    path: str | Path,
    *,
    repo_root: str | Path | None = None,
) -> Path:
    """Validate that a capture path stays outside git repos and the legacy tempdir."""
    path_digest = _safe_telemetry_digest(path)
    try:
        resolved = _canonical_validate_private_capture_path(path, repo_root=repo_root)
    except PrivatePathViolationError as exc:
        _emit_visual_decision_effect(
            organ_id="fractalpus.ghost_hands.visual_qa_runner",
            action="validate_private_capture_path",
            consumer_id="fractalpus.ghost_hands.visual_qa_runner.run_visual_qa",
            activation_mechanism="private_path_containment_gate",
            before=f"unvalidated:{path_digest}",
            after="rejected:private_path_violation",
            receipt_id=f"vqa_path:{path_digest}",
            effective=False,
            crash_count=0,
            detail={
                "reason_code": "private_path_violation",
                "path_digest": path_digest,
            },
        )
        raise CaptureContainmentError(str(exc)) from exc

    raw_path = Path(path).expanduser()
    logical = Path(os.path.abspath(str(raw_path)))

    legacy_resolved = Path(tempfile.gettempdir()).resolve(strict=False) / "fractalpus_visual_qa"
    legacy_raw = Path(os.path.abspath(tempfile.gettempdir())) / "fractalpus_visual_qa"
    for candidate in (logical, resolved):
        for legacy in (legacy_resolved, legacy_raw):
            if _is_same_or_relative(candidate, legacy):
                _emit_visual_decision_effect(
                    organ_id="fractalpus.ghost_hands.visual_qa_runner",
                    action="validate_private_capture_path",
                    consumer_id="fractalpus.ghost_hands.visual_qa_runner.run_visual_qa",
                    activation_mechanism="private_path_containment_gate",
                    before=f"unvalidated:{path_digest}",
                    after="rejected:legacy_tempdir",
                    receipt_id=f"vqa_path:{path_digest}",
                    effective=False,
                    crash_count=0,
                    detail={
                        "reason_code": "legacy_tempdir",
                        "path_digest": path_digest,
                    },
                )
                raise CaptureContainmentError(
                    f"Capture path must not use legacy tempdir ({legacy}): {candidate}"
                )

    resolved_digest = _safe_telemetry_digest(resolved)
    _emit_visual_decision_effect(
        organ_id="fractalpus.ghost_hands.visual_qa_runner",
        action="validate_private_capture_path",
        consumer_id="fractalpus.ghost_hands.visual_qa_runner.run_visual_qa",
        activation_mechanism="private_path_containment_gate",
        before=f"unvalidated:{path_digest}",
        after=f"allowed:{resolved_digest}",
        receipt_id=f"vqa_path:{path_digest}",
        effective=True,
        crash_count=0,
        detail={
            "reason_code": "allowed",
            "path_digest": path_digest,
        },
    )
    return resolved


def resolve_visual_qa_capture_root(*, repo_root: str | Path | None = None) -> Path:
    """Resolve and validate the canonical private Visual QA capture root directory."""
    env_capture_root = os.environ.get("FRACTALPUS_VISUAL_QA_CAPTURE_ROOT", "").strip()
    if env_capture_root:
        return validate_private_capture_path(Path(env_capture_root).expanduser(), repo_root=repo_root)

    env_ops_root = os.environ.get("FRACTALPUS_OPS_ROOT", "").strip()
    if env_ops_root:
        return validate_private_capture_path(
            Path(env_ops_root).expanduser() / "dogfood" / "visual_qa",
            repo_root=repo_root,
        )

    return validate_private_capture_path(
        Path.home() / ".local" / "share" / "fractalpus" / "dogfood" / "visual_qa",
        repo_root=repo_root,
    )


def write_capture_metadata(
    capture_path: str | Path,
    *,
    capture_root: str | Path,
    codec: str = DEFAULT_CAPTURE_CODEC,
    quality: int | None = DEFAULT_CAPTURE_QUALITY,
    max_ring_buffer_bytes: int = DEFAULT_RING_BUFFER_MAX_BYTES,
    ttl_hours: float = DEFAULT_CAPTURE_TTL_HOURS,
    sha256: str | None = None,
    size_bytes: int | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Atomically write `<capture_path>.meta.json` sidecar metadata."""
    cap_path = Path(capture_path)
    norm_codec = codec.strip().lower()
    if norm_codec == "jpg":
        norm_codec = "jpeg"

    if (size_bytes is None or sha256 is None) and cap_path.is_file():
        try:
            data = cap_path.read_bytes()
        except OSError:
            data = None
        if data is not None:
            if size_bytes is None:
                size_bytes = len(data)
            if sha256 is None:
                sha256 = hashlib.sha256(data).hexdigest()

    now_dt = datetime.now(timezone.utc)
    expires_dt = now_dt + timedelta(hours=float(ttl_hours))
    meta_dict: dict[str, Any] = {
        "schema_version": CAPTURE_META_SCHEMA_VERSION,
        "created_utc": now_dt.isoformat(),
        "expires_utc": expires_dt.isoformat(),
        "ttl_hours": float(ttl_hours),
        "codec": norm_codec,
        "quality": int(quality) if (norm_codec == "jpeg" and quality is not None) else None,
        "max_ring_buffer_bytes": int(max_ring_buffer_bytes),
        "size_bytes": int(size_bytes) if size_bytes is not None else 0,
        "sha256": sha256,
        "capture_root": str(capture_root),
    }
    meta_path = Path(str(cap_path) + ".meta.json")
    meta_receipt = (
        f"vqa_meta:{sha256[:12]}"
        if sha256
        else f"vqa_meta:{hashlib.sha256(str(meta_path).encode('utf-8')).hexdigest()[:12]}"
    )
    try:
        _atomic_write_text(
            meta_path,
            json.dumps(meta_dict, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
        )
    except Exception as exc:
        _emit_visual_decision_effect(
            organ_id="fractalpus.ghost_hands.visual_qa_runner",
            action="write_capture_metadata",
            consumer_id="fractalpus.ghost_hands.visual_qa_runner.enforce_capture_ring_buffer",
            activation_mechanism="capture_metadata_sidecar_write",
            before=f"meta_missing:{meta_path.name}",
            after=f"write_error:{type(exc).__name__}",
            receipt_id=meta_receipt,
            effective=False,
            detail={"meta_path": str(meta_path), "error": str(exc)},
        )
        raise
    _emit_visual_decision_effect(
        organ_id="fractalpus.ghost_hands.visual_qa_runner",
        action="write_capture_metadata",
        consumer_id="fractalpus.ghost_hands.visual_qa_runner.enforce_capture_ring_buffer",
        activation_mechanism="capture_metadata_sidecar_write",
        before=f"meta_missing:{meta_path.name}",
        after=f"meta_written:{meta_path.name}:{meta_dict['size_bytes']}",
        receipt_id=meta_receipt,
        effective=True,
        detail={"codec": norm_codec, "size_bytes": meta_dict["size_bytes"]},
    )
    return meta_path, meta_dict
