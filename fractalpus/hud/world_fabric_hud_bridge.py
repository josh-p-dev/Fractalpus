"""Read-only bridge projecting World-State Fabric telemetry into Control Room HUD frames.

Ingests grounding cache hit-rate, dirty-tile coherence / validation stats, and
ROI / latency receipts from ``.ops`` snapshots and/or live fabric objects
without mutating any repository, ``.ops``, or input state.

All plain-English output enforces strict Bucket-A hygiene: raw UUIDs, CIDs,
internal diagnostic jargon (``parent_cid``, ``hdesk_name``, etc.), secrets,
and machine-local host paths are stripped before returning.
"""

from __future__ import annotations

import json
import math
import re
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.humanizer.mission_control_narrator import redact_mission_text

SCHEMA_VERSION: str = "1.0"

_INTERNAL_JARGON_PAIR_RE: re.Pattern[str] = re.compile(
    r"\b(?:cid|parent_cid|hdesk_name|budget_reservation_id|pre_dispatch_binding)\s*=\s*\S+",
    re.IGNORECASE,
)

_INTERNAL_JARGON_WORD_RE: re.Pattern[str] = re.compile(
    r"\b(?:parent_cid|hdesk_name|budget_reservation_id|pre_dispatch_binding)\b",
    re.IGNORECASE,
)

_CID_WORD_RE: re.Pattern[str] = re.compile(r"\bcid\b", re.IGNORECASE)

_FABRIC_SNAPSHOT_FILENAMES: tuple[str, ...] = (
    "world_fabric_telemetry.json",
    "world_state_fabric.json",
    "grounding_cache_snapshot.json",
    "world_state.json",
)

_COHERENCE_SNAPSHOT_FILENAMES: tuple[str, ...] = (
    "tile_coherence_snapshot.json",
    "tile_coherence.json",
)


def _reject_non_finite_constant(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant not allowed: {token}")


def _clean_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _to_nonneg_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 0
    return max(parsed, 0)


def _to_nonneg_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed) or parsed < 0.0:
        return None
    return parsed


def _to_rate(value: Any) -> float | None:
    parsed = _to_nonneg_float(value)
    if parsed is None:
        return None
    return min(1.0, parsed)


def _sanitize_plain_text(value: Any) -> str:
    """Strip secrets, host paths, UUIDs/CIDs, and internal jargon from text."""
    raw = _clean_str(value)
    if not raw:
        return ""
    cleaned, _ = redact_mission_text(raw)
    cleaned = _INTERNAL_JARGON_PAIR_RE.sub("", cleaned)
    cleaned = _INTERNAL_JARGON_WORD_RE.sub("", cleaned)
    cleaned = _CID_WORD_RE.sub("", cleaned)
    cleaned = re.sub(r"\(\s*\)", "", cleaned)
    cleaned = re.sub(r"\[\s*\]", "", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    return cleaned.strip(" -|:,")


def _resolve_ops_dirs(
    repo_root: Path,
    ops_dirs: Sequence[str | Path] | None = None,
) -> list[Path]:
    candidates: list[Path] = [repo_root / ".ops"]
    sibling_ops = repo_root.parent / f"{repo_root.name}-ops"
    if sibling_ops.is_dir():
        candidates.append(sibling_ops)

    if ops_dirs is not None:
        for raw_dir in ops_dirs:
            path = Path(raw_dir)
            if not path.is_absolute():
                path = repo_root / path
            candidates.append(path)

    deduped: list[Path] = []
    seen: set[str] = set()
    for candidate in candidates:
        try:
            key = str(candidate.resolve()).lower()
        except OSError:
            key = str(candidate).lower()
        if key not in seen:
            seen.add(key)
            deduped.append(candidate)
    return deduped


def _read_json_cached(
    path: Path,
    cache: dict[str, tuple[int, int, Any]] | None,
) -> tuple[Any | None, str | None]:
    try:
        st = path.stat()
    except OSError as exc:
        return None, f"{type(exc).__name__}"

    key = str(path)
    if cache is not None:
        cached = cache.get(key)
        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            return cached[2], None

    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw, parse_constant=_reject_non_finite_constant)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        return None, f"{type(exc).__name__}: {_sanitize_plain_text(exc)}"

    if cache is not None:
        cache[key] = (st.st_mtime_ns, st.st_size, data)
    return data, None


def _find_first_ops_json(
    ops_dirs: Sequence[Path],
    filenames: Sequence[str],
    cache: dict[str, tuple[int, int, Any]] | None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Return the first valid JSON dict found, or ``(None, error_reason)``."""
    first_error: str | None = None
    for ops_dir in ops_dirs:
        if not ops_dir.is_dir():
            continue
        for name in filenames:
            candidate = ops_dir / name
            if not candidate.is_file():
                continue
            data, err = _read_json_cached(candidate, cache)
            if err is not None:
                if first_error is None:
                    first_error = f"malformed_{name.removesuffix('.json')}"
                continue
            if isinstance(data, dict):
                return data, None
            if first_error is None:
                first_error = f"invalid_schema_{name.removesuffix('.json')}"
    return None, first_error


def _extract_grounding_from_source(
    source: Any,
) -> tuple[dict[str, Any] | None, str | None]:
    """Extract grounding cache metrics from a live object or dict read-only."""
    if source is None:
        return None, None
    raw: Any = source
    if not isinstance(source, Mapping):
        snap_fn = getattr(source, "snapshot", None)
        if callable(snap_fn):
            try:
                snap = snap_fn()
                raw = snap.to_dict() if hasattr(snap, "to_dict") else snap
            except Exception as exc:  # noqa: BLE001
                return None, f"grounding_snapshot_error:{type(exc).__name__}"
        else:
            return None, "invalid_grounding_source"
    if not isinstance(raw, Mapping):
        return None, "invalid_grounding_schema"
    return dict(raw), None


def _normalize_grounding_cache(
    raw: Mapping[str, Any] | None,
) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        return {
            "status": "unavailable",
            "hits": 0,
            "misses": 0,
            "hit_rate": None,
            "share_ratio": None,
            "cross_agent_reuse_hits": 0,
            "invalidations": 0,
            "stale_evictions": 0,
            "total_cached_boxes": 0,
            "estimated_calls_saved": 0,
            "estimated_ms_saved": 0.0,
        }

    nested = raw.get("grounding_cache")
    data: Mapping[str, Any] = nested if isinstance(nested, Mapping) else raw

    hits = _to_nonneg_int(
        data.get("hits") if data.get("hits") is not None else data.get("cache_hits")
    )
    misses = _to_nonneg_int(
        data.get("misses") if data.get("misses") is not None else data.get("cache_misses")
    )
    total = hits + misses

    hit_rate = _to_rate(data.get("hit_rate"))
    if hit_rate is None:
        hit_rate = _to_rate(data.get("cache_hit_rate"))
    if hit_rate is None and total > 0:
        hit_rate = hits / total

    share_ratio = _to_rate(data.get("share_ratio"))
    if share_ratio is None:
        share_ratio = hit_rate

    ms_saved = _to_nonneg_float(data.get("estimated_ms_saved"))
    status_raw = _sanitize_plain_text(data.get("status") or "live") or "live"

    return {
        "status": status_raw,
        "hits": hits,
        "misses": misses,
        "hit_rate": round(hit_rate, 4) if hit_rate is not None else None,
        "share_ratio": round(share_ratio, 4) if share_ratio is not None else None,
        "cross_agent_reuse_hits": _to_nonneg_int(data.get("cross_agent_reuse_hits")),
        "invalidations": _to_nonneg_int(data.get("invalidations")),
        "stale_evictions": _to_nonneg_int(data.get("stale_evictions")),
        "total_cached_boxes": _to_nonneg_int(data.get("total_cached_boxes")),
        "estimated_calls_saved": _to_nonneg_int(data.get("estimated_calls_saved")),
        "estimated_ms_saved": round(ms_saved, 2) if ms_saved is not None else 0.0,
    }


def _extract_coherence_from_source(
    source: Any,
) -> tuple[dict[str, Any] | None, str | None]:
    """Extract tile coherence metrics from a live validator or dict read-only."""
    if source is None:
        return None, None
    if isinstance(source, Mapping):
        return dict(source), None

    try:
        tiles_obj = getattr(source, "_tiles", None)
        evictions_obj = getattr(source, "_evictions", None)
        if isinstance(tiles_obj, Mapping):
            tracked = len(tiles_obj)
            invalid = 0
            for state in tiles_obj.values():
                if getattr(state, "invalidated", False):
                    invalid += 1
            coherent = max(0, tracked - invalid)
            eviction_count = len(evictions_obj) if isinstance(evictions_obj, Sequence) else 0
            return {
                "status": "live",
                "tracked_tiles": tracked,
                "coherent_tiles": coherent,
                "invalid_tiles": invalid,
                "eviction_count": eviction_count,
                "backend": "tile_coherence_validator",
            }, None
    except Exception as exc:  # noqa: BLE001
        return None, f"coherence_read_error:{type(exc).__name__}"

    return None, "invalid_coherence_source"


def _normalize_tile_coherence(
    raw: Mapping[str, Any] | None,
) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        return {
            "status": "unavailable",
            "coherence_status": "unknown",
            "tracked_tiles": 0,
            "coherent_tiles": 0,
            "invalid_tiles": 0,
            "eviction_count": 0,
            "backend": "unavailable",
        }

    nested = raw.get("tile_coherence")
    data: Mapping[str, Any] = nested if isinstance(nested, Mapping) else raw

    tracked = _to_nonneg_int(data.get("tracked_tiles"))
    invalid = _to_nonneg_int(data.get("invalid_tiles"))
    coherent_raw = data.get("coherent_tiles")
    coherent = _to_nonneg_int(coherent_raw) if coherent_raw is not None else max(0, tracked - invalid)
    evictions = _to_nonneg_int(data.get("eviction_count"))

    if invalid > 0:
        coherence_status = "attention"
    elif tracked > 0 and coherent >= tracked:
        coherence_status = "coherent"
    elif tracked == 0:
        coherence_status = "idle"
    else:
        coherence_status = "partial"

    backend_raw = _sanitize_plain_text(data.get("backend") or "ops_snapshot") or "ops_snapshot"
    status_raw = _sanitize_plain_text(data.get("status") or "live") or "live"

    return {
        "status": status_raw,
        "coherence_status": coherence_status,
        "tracked_tiles": tracked,
        "coherent_tiles": coherent,
        "invalid_tiles": invalid,
        "eviction_count": evictions,
        "backend": backend_raw,
    }


def render_world_fabric_hud_summary(telemetry: Mapping[str, Any]) -> str:
    """Render a concise, Bucket-A-safe plain-English summary line for the HUD."""
    gc = telemetry.get("grounding_cache")
    tc = telemetry.get("tile_coherence")
    roi = telemetry.get("roi")

    gc_map = gc if isinstance(gc, Mapping) else {}
    tc_map = tc if isinstance(tc, Mapping) else {}
    roi_map = roi if isinstance(roi, Mapping) else {}

    hit_rate = gc_map.get("hit_rate")
    hit_str = f"{hit_rate * 100:.0f}%" if isinstance(hit_rate, (int, float)) else "n/a"

    coherence_status = _sanitize_plain_text(tc_map.get("coherence_status") or "unknown") or "unknown"
    tracked = _to_nonneg_int(tc_map.get("tracked_tiles"))
    evictions = _to_nonneg_int(tc_map.get("eviction_count"))

    calls_saved = _to_nonneg_int(roi_map.get("estimated_calls_saved"))
    ms_saved = _to_nonneg_float(roi_map.get("estimated_ms_saved")) or 0.0
    elapsed_ms = _to_nonneg_float(telemetry.get("elapsed_ms")) or 0.0

    status = _sanitize_plain_text(telemetry.get("status") or "unavailable") or "unavailable"
    line = (
        f"Fabric Grounding ({status}): hit rate {hit_str} | "
        f"tiles {coherence_status} ({tracked} tracked, {evictions} evicted) | "
        f"saved {calls_saved} calls / {ms_saved:.0f}ms | {elapsed_ms:.2f}ms"
    )
    return _sanitize_plain_text(line)


def build_world_fabric_narrator_input(telemetry: Mapping[str, Any]) -> dict[str, Any]:
    """Build a narrator-compatible plain-English summary dict from fabric telemetry."""
    summary = render_world_fabric_hud_summary(telemetry)
    status = _sanitize_plain_text(telemetry.get("status") or "unavailable") or "unavailable"
    gc = telemetry.get("grounding_cache") if isinstance(telemetry.get("grounding_cache"), Mapping) else {}
    tc = telemetry.get("tile_coherence") if isinstance(telemetry.get("tile_coherence"), Mapping) else {}
    hit_rate = gc.get("hit_rate")
    hit_str = f"{hit_rate * 100:.0f}%" if isinstance(hit_rate, (int, float)) else "n/a"
    coherence_status = _sanitize_plain_text(tc.get("coherence_status") or "unknown") or "unknown"
    headline = _sanitize_plain_text(
        f"World-State Fabric {status}: cache hit rate {hit_str}, tiles {coherence_status}."
    )
    return {
        "title": "World-State Fabric",
        "headline": headline,
        "summary": summary,
        "status": status,
    }


def collect_world_fabric_hud_telemetry(
    repo_root: str | Path = ".",
    *,
    ops_dirs: Sequence[str | Path] | None = None,
    grounding_cache: Any = None,
    coherence_validator: Any = None,
    fabric_snapshot: Mapping[str, Any] | None = None,
    _cache: dict[str, tuple[int, int, Any]] | None = None,
) -> dict[str, Any]:
    """Collect read-only World-State Fabric grounding, coherence, and ROI telemetry."""
    t0 = time.perf_counter()
    root = Path(repo_root)
    resolved_ops_dirs = _resolve_ops_dirs(root, ops_dirs=ops_dirs)
    degraded_reasons: list[str] = []

    raw_grounding: Mapping[str, Any] | None = None
    if grounding_cache is not None:
        raw_grounding, err = _extract_grounding_from_source(grounding_cache)
        if err is not None:
            degraded_reasons.append(err)
    elif isinstance(fabric_snapshot, Mapping):
        raw_grounding = fabric_snapshot
    else:
        raw_grounding, err = _find_first_ops_json(
            resolved_ops_dirs,
            _FABRIC_SNAPSHOT_FILENAMES,
            _cache,
        )
        if err is not None:
            degraded_reasons.append(err)

    raw_coherence: Mapping[str, Any] | None = None
    if coherence_validator is not None:
        raw_coherence, err = _extract_coherence_from_source(coherence_validator)
        if err is not None:
            degraded_reasons.append(err)
    elif isinstance(fabric_snapshot, Mapping) and isinstance(
        fabric_snapshot.get("tile_coherence"), Mapping
    ):
        raw_coherence = fabric_snapshot
    else:
        raw_coherence, err = _find_first_ops_json(
            resolved_ops_dirs,
            _COHERENCE_SNAPSHOT_FILENAMES,
            _cache,
        )
        if err is not None:
            degraded_reasons.append(err)

    norm_grounding = _normalize_grounding_cache(raw_grounding)
    norm_coherence = _normalize_tile_coherence(raw_coherence)

    has_grounding = norm_grounding["status"] != "unavailable"
    has_coherence = norm_coherence["status"] != "unavailable"

    if has_grounding or has_coherence:
        status = "degraded" if degraded_reasons else "live"
    elif degraded_reasons:
        status = "degraded"
    else:
        status = "unavailable"

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    result: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "status": status,
        "elapsed_ms": elapsed_ms,
        "grounding_cache": norm_grounding,
        "tile_coherence": norm_coherence,
        "roi": {
            "estimated_calls_saved": norm_grounding["estimated_calls_saved"],
            "estimated_ms_saved": norm_grounding["estimated_ms_saved"],
            "share_ratio": norm_grounding["share_ratio"],
        },
        "degraded_reasons": [_sanitize_plain_text(r) for r in degraded_reasons if _sanitize_plain_text(r)],
    }
    result["plain_english"] = render_world_fabric_hud_summary(result)
    result["narration"] = build_world_fabric_narrator_input(result)
    return result


__all__ = [
    "SCHEMA_VERSION",
    "build_world_fabric_narrator_input",
    "collect_world_fabric_hud_telemetry",
    "render_world_fabric_hud_summary",
]
