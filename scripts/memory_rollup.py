"""Stdlib-only, zero-LLM incremental memory rollup engine.

Provides append-only JSONL episode logging, O(1) cursor-based incremental
compaction with daily/weekly buckets and deterministic byte caps, and
strictly scope-isolated, budget-enforced recall.

Key contracts:
- Byte cap ceiling: ``MAX_ROLLUP_BYTES = 20 * 1024`` (20480 bytes). Valid
  ``max_rollup_bytes`` values for compaction are integers in ``[2, 20480]``
  (the minimum valid JSON object ``{}`` is 2 bytes).
- Episode schema projection: ``append_episode`` persists only canonical keys
  (``scope_id``, ``timestamp``, ``summary`` projected from
  ``summary``/``text``/``content``, and ``tags``); arbitrary extra/custom
  episode keys (e.g., ``seq``, metadata blobs) are intentionally projected
  out to keep rollups compact and deterministic.
- Tiny-cap shedding: ``_enforce_max_bytes`` enforces any integer cap >= 2 via
  progressive shedding (entries -> summaries -> daily/weekly -> metadata ->
  unknown keys -> ``byte_offset`` -> UTF-8 codepoint-safe ``scope_id`` prefix
  -> ``b"{}"`` floor).

CLI subcommands: ``compact``, ``recall``, and ``status`` (all support
``--summary`` for compact single-line output).
"""

from __future__ import annotations

import argparse
import hashlib
import heapq
import importlib.util as _importlib_util
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

def _load_sibling_loader() -> Any:
    """Load `scripts/_sibling_loader.py` without mutating `sys.path` or adding non-stdlib imports."""
    existing = sys.modules.get("_sibling_loader")
    if existing is not None:
        return existing
    loader_path = Path(__file__).resolve().parent / "_sibling_loader.py"
    spec = _importlib_util.spec_from_file_location("_sibling_loader", loader_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load _sibling_loader from {loader_path}")
    mod = _importlib_util.module_from_spec(spec)
    sys.modules["_sibling_loader"] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop("_sibling_loader", None)
        raise
    return mod


_load_sibling_module = _load_sibling_loader().load_sibling_module
_se_mod = _load_sibling_module("summary_emitter", base_dir=Path(__file__).resolve().parent)
_emit_summary = _se_mod.emit_summary


def _load_storage_io() -> Any:
    """Load ``fractalpus.storage_io`` safely, including under ``python -I``."""
    try:
        from fractalpus import storage_io as mod

        return mod
    except ImportError:
        existing = sys.modules.get("_fractalpus_storage_io")
        if existing is not None:
            return existing
        storage_io_path = Path(__file__).resolve().parents[1] / "fractalpus" / "storage_io.py"
        spec = _importlib_util.spec_from_file_location("_fractalpus_storage_io", storage_io_path)
        if spec is None or spec.loader is None:
            raise ImportError(f"Unable to load storage_io from {storage_io_path}")
        mod = _importlib_util.module_from_spec(spec)
        sys.modules["_fractalpus_storage_io"] = mod
        try:
            spec.loader.exec_module(mod)
        except Exception:
            sys.modules.pop("_fractalpus_storage_io", None)
            raise
        return mod


_storage_io = _load_storage_io()

DEFAULT_DAILY_RETAIN = 45
DEFAULT_WEEKLY_RETAIN = 16
MAX_ROLLUP_BYTES = 20 * 1024
DEFAULT_RECALL_MAX_CHARS = 700
DEFAULT_RECALL_LIMIT = 5

# 4-stage wisdom receipt contract aligned with fractalpus.graveyard_cells.wisdom_pipeline
# and the 5-state effectiveness contract in fractalpus.effective_work.
WISDOM_STAGES: tuple[str, ...] = ("retrieved", "delivered", "used", "prevented")
DECISION_EFFECT_STATES: tuple[str, ...] = (
    "AVAILABLE",
    "ENABLED",
    "INVOKED",
    "CONSUMED",
    "EFFECTIVE",
)
STAGE_TO_EFFECT_STATE: dict[str, str] = {
    "retrieved": "ENABLED",
    "delivered": "INVOKED",
    "used": "CONSUMED",
    "prevented": "EFFECTIVE",
}

_SCOPE_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_BUCKET_SUMMARY_MAX_CHARS = 240
_ENTRY_SUMMARY_MAX_CHARS = 400


def _validate_scope_id(scope_id: str) -> str:
    """Validate that ``scope_id`` is safe for use as a single path component."""
    if not isinstance(scope_id, str) or not scope_id:
        raise ValueError("scope_id must be a non-empty string")
    if "\x00" in scope_id or "/" in scope_id or "\\" in scope_id:
        raise ValueError("scope_id contains forbidden path characters")
    if scope_id == "." or ".." in scope_id:
        raise ValueError("scope_id must not be '.' or contain '..'")
    if any(ch.isspace() for ch in scope_id):
        raise ValueError("scope_id must not contain whitespace")
    if not _SCOPE_ID_RE.fullmatch(scope_id):
        raise ValueError("scope_id must contain only [A-Za-z0-9._-]")
    return scope_id


def _scope_paths(scope_id: str, base_dir: str | Path) -> tuple[Path, Path, Path, Path]:
    """Return ``(scope_dir, episodes_path, cursor_path, rollup_path)``."""
    safe_scope = _validate_scope_id(scope_id)
    digest = hashlib.sha256(safe_scope.encode("utf-8")).hexdigest()[:8]
    scope_dir = Path(base_dir) / f"{safe_scope}__{digest}"
    return (
        scope_dir,
        scope_dir / "episodes.jsonl",
        scope_dir / "cursor.json",
        scope_dir / "rollup.json",
    )


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    """Atomically write raw bytes to ``target`` via ``fractalpus.storage_io``."""
    _storage_io.atomic_write_bytes(target, data)


def _serialize_compact(obj: Any) -> bytes:
    """Serialize ``obj`` to compact UTF-8 JSON bytes."""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _parse_utc_timestamp(value: Any) -> datetime:
    """Parse an ISO-8601 timestamp into a timezone-aware UTC datetime."""
    if value is None:
        return datetime.now(timezone.utc)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return datetime.now(timezone.utc)
        if text.endswith("Z"):
            text = f"{text[:-1]}+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        return dt
    raise ValueError(f"Unsupported timestamp value: {value!r}")


def _normalize_tags(raw_tags: Any) -> list[str]:
    """Normalize tags to a deduplicated, order-preserving list of non-empty strings."""
    if raw_tags is None:
        return []
    if isinstance(raw_tags, str):
        candidates: list[Any] = [raw_tags]
    elif isinstance(raw_tags, (list, tuple, set)):
        candidates = list(raw_tags)
    else:
        candidates = [raw_tags]

    seen: set[str] = set()
    normalized: list[str] = []
    for item in candidates:
        tag = str(item).strip()
        if tag and tag not in seen:
            seen.add(tag)
            normalized.append(tag)
    return normalized


def _extract_summary(episode: dict[str, Any]) -> str:
    """Extract normalized summary text from an episode record."""
    if "summary" in episode and episode["summary"] is not None:
        return str(episode["summary"])
    if "text" in episode and episode["text"] is not None:
        return str(episode["text"])
    if "content" in episode and episode["content"] is not None:
        return str(episode["content"])
    return ""


def _empty_rollup(scope_id: str) -> dict[str, Any]:
    """Return a fresh, empty rollup state dictionary."""
    return {
        "scope_id": scope_id,
        "byte_offset": 0,
        "daily": {},
        "weekly": {},
        "entries": [],
    }


def _load_json_dict(path: Path) -> dict[str, Any] | None:
    """Load a JSON object from ``path``, returning ``None`` if missing or invalid."""
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _truncate_text(text: str, max_len: int) -> str:
    """Truncate ``text`` to at most ``max_len`` characters."""
    if max_len <= 0:
        return ""
    if len(text) <= max_len:
        return text
    if max_len == 1:
        return text[:1]
    return text[: max_len - 1] + "~"


def _merge_bucket(
    buckets: dict[str, dict[str, Any]],
    key: str,
    ts_iso: str,
    summary: str,
    tags: list[str],
    *,
    _tag_set: set[str] | None = None,
) -> None:
    """Update a daily or weekly summary bucket in place."""
    bucket = buckets.get(key)
    if not isinstance(bucket, dict):
        norm_tags = _normalize_tags(tags)
        if _tag_set is not None:
            _tag_set.update(norm_tags)
        buckets[key] = {
            "count": 1,
            "first_ts": ts_iso,
            "last_ts": ts_iso,
            "summary": _truncate_text(summary, _BUCKET_SUMMARY_MAX_CHARS),
            "tags": norm_tags,
        }
        return

    bucket["count"] = int(bucket.get("count", 0)) + 1
    first_ts = bucket.get("first_ts")
    last_ts = bucket.get("last_ts")
    if not isinstance(first_ts, str) or ts_iso < first_ts:
        bucket["first_ts"] = ts_iso
    if not isinstance(last_ts, str) or ts_iso > last_ts:
        bucket["last_ts"] = ts_iso

    existing_summary = str(bucket.get("summary", ""))
    if summary:
        if len(existing_summary) >= _BUCKET_SUMMARY_MAX_CHARS:
            if len(existing_summary) > _BUCKET_SUMMARY_MAX_CHARS or not existing_summary.endswith("~"):
                bucket["summary"] = existing_summary[: _BUCKET_SUMMARY_MAX_CHARS - 1] + "~"
        else:
            combined = f"{existing_summary} | {summary}" if existing_summary else summary
            bucket["summary"] = _truncate_text(combined, _BUCKET_SUMMARY_MAX_CHARS)

    if _tag_set is not None:
        existing_tags = bucket.get("tags")
        if not isinstance(existing_tags, list):
            existing_tags = _normalize_tags(existing_tags)
            bucket["tags"] = existing_tags
        for tag in _normalize_tags(tags):
            if tag not in _tag_set:
                _tag_set.add(tag)
                existing_tags.append(tag)
    else:
        existing_tags = _normalize_tags(bucket.get("tags"))
        seen = set(existing_tags)
        for tag in _normalize_tags(tags):
            if tag not in seen:
                seen.add(tag)
                existing_tags.append(tag)
        bucket["tags"] = existing_tags


def _trim_buckets(buckets: dict[str, Any], retain: int) -> dict[str, Any]:
    """Keep only the newest ``retain`` keys sorted ascending."""
    if retain <= 0:
        return {}
    keys = sorted(k for k in buckets if isinstance(k, str))
    kept = keys[-retain:]
    return {k: buckets[k] for k in kept}


def _enforce_max_bytes(rollup: dict[str, Any], max_rollup_bytes: int) -> bytes:
    """Deterministically shrink ``rollup`` until its UTF-8 JSON <= ``max_rollup_bytes``.

    Parameters:
    - ``max_rollup_bytes``: integer >= 2 (``bool`` rejected). The minimum valid
      JSON object ``b"{}"`` is 2 bytes; hard ceiling for compaction callers is
      ``MAX_ROLLUP_BYTES = 20 * 1024`` (20480 bytes).

    Progressive shedding order:
    - Stage 1: drop oldest ``entries`` via monotonic binary search.
    - Stage 2: halve longest ``summary`` strings via a max-heap.
    - Stage 3: drop oldest ``daily`` / ``weekly`` buckets via binary search.
    - Stage 4: strip ``tags`` and bucket ``first_ts``/``last_ts``, then drop
      ``entries``, ``daily``, and ``weekly``.
    - Stage 5 (tiny-cap progressive metadata shedding):
      1. Drop extra/unknown keys other than ``scope_id`` and ``byte_offset``.
      2. Drop ``byte_offset`` (keeping ``scope_id``).
      3. If ``scope_id`` is a ``str`` and ``{"scope_id":""}`` fits, binary-search
         the longest valid Unicode codepoint prefix (slicing ``str``, never raw
         UTF-8 bytes so multi-byte CJK/emoji are never split mid-codepoint);
         otherwise drop ``scope_id``. Non-string ``scope_id`` is dropped.
      4. Final fail-safe: clear ``rollup`` and emit ``b"{}"`` (2-byte floor).

    Guarantees for every ``max_rollup_bytes >= 2``: returned bytes are valid
    UTF-8, valid JSON object bytes with ``len(out) <= max_rollup_bytes`` and
    ``out == _serialize_compact(rollup)``.
    """
    if (
        isinstance(max_rollup_bytes, bool)
        or not isinstance(max_rollup_bytes, int)
        or max_rollup_bytes < 2
    ):
        raise ValueError(
            "max_rollup_bytes must be an int >= 2 (minimum valid JSON object '{}' is 2 bytes)"
        )

    payload = _serialize_compact(rollup)
    if len(payload) <= max_rollup_bytes:
        return payload

    # Stage 1: drop oldest entries first via monotonic binary search.
    entries = rollup.get("entries")
    if isinstance(entries, list) and entries:
        entries.sort(key=lambda item: float(item.get("timestamp_epoch", 0.0)))
        original_entries = list(entries)
        rollup["entries"] = []
        empty_payload = _serialize_compact(rollup)
        if len(empty_payload) > max_rollup_bytes:
            payload = empty_payload
        else:
            lo = 1
            hi = len(original_entries) - 1
            best_k = len(original_entries)
            best_payload = empty_payload
            while lo <= hi:
                mid = (lo + hi) // 2
                rollup["entries"] = original_entries[mid:]
                candidate = _serialize_compact(rollup)
                if len(candidate) <= max_rollup_bytes:
                    best_k = mid
                    best_payload = candidate
                    hi = mid - 1
                else:
                    lo = mid + 1
            rollup["entries"] = original_entries[best_k:]
            return best_payload

    # Stage 2: truncate longest summary values across entries, daily, weekly.
    summary_heap: list[tuple[int, int, dict[str, Any]]] = []
    idx = 0
    for group_name in ("entries",):
        group = rollup.get(group_name)
        if isinstance(group, list):
            for item in group:
                if isinstance(item, dict) and item.get("summary"):
                    current = str(item.get("summary", ""))
                    if current:
                        summary_heap.append((-len(current), idx, item))
                        idx += 1
    for group_name in ("daily", "weekly"):
        group = rollup.get(group_name)
        if isinstance(group, dict):
            for item in group.values():
                if isinstance(item, dict) and item.get("summary"):
                    current = str(item.get("summary", ""))
                    if current:
                        summary_heap.append((-len(current), idx, item))
                        idx += 1
    heapq.heapify(summary_heap)

    while len(payload) > max_rollup_bytes and summary_heap:
        _, item_idx, longest = heapq.heappop(summary_heap)
        current = str(longest.get("summary", ""))
        if not current:
            continue
        new_len = max(0, len(current) // 2)
        if new_len == len(current):
            new_len = len(current) - 1
        longest["summary"] = current[:new_len]
        if new_len > 0:
            heapq.heappush(summary_heap, (-new_len, item_idx, longest))
        payload = _serialize_compact(rollup)

    if len(payload) <= max_rollup_bytes:
        return payload

    # Stage 3: drop oldest daily / weekly buckets via monotonic binary search.
    for group_name in ("daily", "weekly"):
        if len(payload) <= max_rollup_bytes:
            return payload
        group = rollup.get(group_name)
        if not isinstance(group, dict) or not group:
            continue
        original_group = dict(group)
        sorted_keys = sorted(original_group.keys())
        rollup[group_name] = {}
        empty_payload = _serialize_compact(rollup)
        if len(empty_payload) > max_rollup_bytes:
            payload = empty_payload
            continue
        lo = 1
        hi = len(sorted_keys) - 1
        best_k = len(sorted_keys)
        best_payload = empty_payload
        while lo <= hi:
            mid = (lo + hi) // 2
            rollup[group_name] = {key: original_group[key] for key in sorted_keys[mid:]}
            candidate = _serialize_compact(rollup)
            if len(candidate) <= max_rollup_bytes:
                best_k = mid
                best_payload = candidate
                hi = mid - 1
            else:
                lo = mid + 1
        rollup[group_name] = {key: original_group[key] for key in sorted_keys[best_k:]}
        return best_payload

    # Stage 4: strip tags and metadata so termination is guaranteed.
    for group_name in ("entries",):
        group = rollup.get(group_name)
        if isinstance(group, list):
            for item in group:
                if isinstance(item, dict):
                    item.pop("tags", None)
    for group_name in ("daily", "weekly"):
        group = rollup.get(group_name)
        if isinstance(group, dict):
            for item in group.values():
                if isinstance(item, dict):
                    item.pop("tags", None)
                    item.pop("first_ts", None)
                    item.pop("last_ts", None)
    payload = _serialize_compact(rollup)
    if len(payload) <= max_rollup_bytes:
        return payload

    # Final fallback for extremely small byte caps (always preserve scope_id when possible).
    for key in ("entries", "daily", "weekly"):
        if len(payload) <= max_rollup_bytes:
            return payload
        rollup.pop(key, None)
        payload = _serialize_compact(rollup)

    # Stage 5: progressive metadata shedding for tiny byte caps.
    extra_keys = [k for k in rollup if k not in ("scope_id", "byte_offset")]
    if extra_keys:
        for key in extra_keys:
            rollup.pop(key, None)
        payload = _serialize_compact(rollup)
        if len(payload) <= max_rollup_bytes:
            return payload

    if "byte_offset" in rollup:
        rollup.pop("byte_offset", None)
        payload = _serialize_compact(rollup)
        if len(payload) <= max_rollup_bytes:
            return payload

    if "scope_id" in rollup:
        orig_scope = rollup["scope_id"]
        if isinstance(orig_scope, str):
            rollup["scope_id"] = ""
            empty_scope_payload = _serialize_compact(rollup)
            if len(empty_scope_payload) <= max_rollup_bytes:
                lo = 1
                hi = len(orig_scope)
                best = 0
                best_payload = empty_scope_payload
                while lo <= hi:
                    mid = (lo + hi) // 2
                    rollup["scope_id"] = orig_scope[:mid]
                    candidate = _serialize_compact(rollup)
                    if len(candidate) <= max_rollup_bytes:
                        best = mid
                        best_payload = candidate
                        lo = mid + 1
                    else:
                        hi = mid - 1
                rollup["scope_id"] = orig_scope[:best]
                return best_payload
            rollup.pop("scope_id", None)
        else:
            rollup.pop("scope_id", None)
        payload = _serialize_compact(rollup)
        if len(payload) <= max_rollup_bytes:
            return payload

    if len(payload) > max_rollup_bytes:
        rollup.clear()
        payload = _serialize_compact(rollup)

    return payload


def _tokenize(text: str) -> set[str]:
    """Tokenize text into lowercase alphanumeric tokens."""
    return set(_TOKEN_RE.findall(text.lower()))


def append_episode(
    scope_id: str,
    episode: dict[str, Any],
    *,
    base_dir: str | Path = ".ops/memory_rollups",
) -> dict[str, Any]:
    """Append a normalized episode record to ``<base_dir>/<scope_id>__<sha256[:8]>/episodes.jsonl``.

    Schema key projection: only canonical keys (``scope_id``, ``timestamp``,
    ``summary`` [projected from ``summary``/``text``/``content``], and ``tags``)
    are persisted. Arbitrary extra/custom episode keys (e.g., ``seq``, metadata
    blobs) are intentionally projected out to keep rollups compact and
    deterministic.
    """
    safe_scope = _validate_scope_id(scope_id)
    if not isinstance(episode, dict):
        raise TypeError("episode must be a dict")

    ts = _parse_utc_timestamp(episode.get("timestamp"))
    record: dict[str, Any] = {
        "scope_id": safe_scope,
        "timestamp": ts.isoformat(),
        "summary": _extract_summary(episode),
        "tags": _normalize_tags(episode.get("tags")),
    }

    _, episodes_path, _, _ = _scope_paths(safe_scope, base_dir)
    _storage_io.locked_append_jsonl(episodes_path, record)

    return record


def compact_incremental(
    scope_id: str,
    *,
    base_dir: str | Path = ".ops/memory_rollups",
    daily_retain: int = DEFAULT_DAILY_RETAIN,
    weekly_retain: int = DEFAULT_WEEKLY_RETAIN,
    max_rollup_bytes: int = MAX_ROLLUP_BYTES,
) -> dict[str, Any]:
    """Incrementally compact new complete JSONL lines using a byte-offset cursor.

    Enforces ``MAX_ROLLUP_BYTES = 20 * 1024`` (20480 bytes) as a hard ceiling;
    ``max_rollup_bytes`` must be an integer in ``[2, 20480]`` (``bool``
    rejected). For tiny caps, ``_enforce_max_bytes`` applies Stage 5
    progressive metadata shedding down to the ``b"{}"`` 2-byte floor.
    """
    safe_scope = _validate_scope_id(scope_id)
    if (
        isinstance(daily_retain, bool)
        or not isinstance(daily_retain, int)
        or daily_retain < 0
        or daily_retain > DEFAULT_DAILY_RETAIN
    ):
        raise ValueError(f"daily_retain must be an int in [0, {DEFAULT_DAILY_RETAIN}]")
    if (
        isinstance(weekly_retain, bool)
        or not isinstance(weekly_retain, int)
        or weekly_retain < 0
        or weekly_retain > DEFAULT_WEEKLY_RETAIN
    ):
        raise ValueError(f"weekly_retain must be an int in [0, {DEFAULT_WEEKLY_RETAIN}]")
    if (
        isinstance(max_rollup_bytes, bool)
        or not isinstance(max_rollup_bytes, int)
        or max_rollup_bytes < 2
        or max_rollup_bytes > MAX_ROLLUP_BYTES
    ):
        raise ValueError(f"max_rollup_bytes must be an int in [2, {MAX_ROLLUP_BYTES}]")

    _, episodes_path, cursor_path, rollup_path = _scope_paths(safe_scope, base_dir)

    with _storage_io.file_lock(rollup_path):
        rollup_data = _load_json_dict(rollup_path)
        if rollup_data is not None:
            if rollup_data.get("scope_id") != safe_scope:
                raise ValueError(
                    f"rollup scope_id mismatch: expected {safe_scope!r}, got {rollup_data.get('scope_id')!r}"
                )
            raw_offset = rollup_data.get("byte_offset", 0)
            if isinstance(raw_offset, int) and not isinstance(raw_offset, bool) and raw_offset >= 0:
                byte_offset = raw_offset
            else:
                byte_offset = 0
            rollup: dict[str, Any] = {
                "scope_id": safe_scope,
                "byte_offset": byte_offset,
                "daily": rollup_data["daily"] if isinstance(rollup_data.get("daily"), dict) else {},
                "weekly": rollup_data["weekly"] if isinstance(rollup_data.get("weekly"), dict) else {},
                "entries": rollup_data["entries"] if isinstance(rollup_data.get("entries"), list) else [],
            }
        else:
            byte_offset = 0
            rollup = _empty_rollup(safe_scope)

        bytes_read = 0
        new_records = 0
        new_offset = byte_offset

        if episodes_path.is_file():
            with open(episodes_path, "rb") as handle:
                handle.seek(0, os.SEEK_END)
                file_size = handle.tell()
                if file_size < byte_offset:
                    byte_offset = 0
                    new_offset = 0
                    rollup = _empty_rollup(safe_scope)

                handle.seek(byte_offset)
                raw = handle.read()
                bytes_read = len(raw)

            last_nl = raw.rfind(b"\n")
            if last_nl != -1:
                complete_chunk = raw[: last_nl + 1]
                new_offset = byte_offset + last_nl + 1
                daily_tag_sets: dict[str, set[str]] = {}
                weekly_tag_sets: dict[str, set[str]] = {}
                for raw_line in complete_chunk.splitlines():
                    if not raw_line.strip():
                        continue
                    try:
                        parsed = json.loads(raw_line.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        continue
                    if not isinstance(parsed, dict):
                        continue
                    try:
                        ts = _parse_utc_timestamp(parsed.get("timestamp"))
                    except ValueError:
                        continue

                    ts_iso = ts.isoformat()
                    ts_epoch = ts.timestamp()
                    summary = _extract_summary(parsed)
                    tags = _normalize_tags(parsed.get("tags"))

                    day_key = f"{ts.year:04d}-{ts.month:02d}-{ts.day:02d}"
                    iso = ts.isocalendar()
                    week_key = f"{iso.year:04d}-W{iso.week:02d}"

                    day_tag_set = daily_tag_sets.get(day_key)
                    if day_tag_set is None:
                        existing_day = rollup["daily"].get(day_key)
                        if isinstance(existing_day, dict):
                            norm_existing = _normalize_tags(existing_day.get("tags"))
                            existing_day["tags"] = norm_existing
                            day_tag_set = set(norm_existing)
                        else:
                            day_tag_set = set()
                        daily_tag_sets[day_key] = day_tag_set

                    week_tag_set = weekly_tag_sets.get(week_key)
                    if week_tag_set is None:
                        existing_week = rollup["weekly"].get(week_key)
                        if isinstance(existing_week, dict):
                            norm_existing = _normalize_tags(existing_week.get("tags"))
                            existing_week["tags"] = norm_existing
                            week_tag_set = set(norm_existing)
                        else:
                            week_tag_set = set()
                        weekly_tag_sets[week_key] = week_tag_set

                    _merge_bucket(rollup["daily"], day_key, ts_iso, summary, tags, _tag_set=day_tag_set)
                    _merge_bucket(rollup["weekly"], week_key, ts_iso, summary, tags, _tag_set=week_tag_set)
                    rollup["entries"].append(
                        {
                            "timestamp": ts_iso,
                            "timestamp_epoch": ts_epoch,
                            "summary": _truncate_text(summary, _ENTRY_SUMMARY_MAX_CHARS),
                            "tags": tags,
                        }
                    )
                    new_records += 1

        rollup["daily"] = _trim_buckets(rollup["daily"], daily_retain)
        rollup["weekly"] = _trim_buckets(rollup["weekly"], weekly_retain)
        rollup["entries"].sort(key=lambda item: float(item.get("timestamp_epoch", 0.0)))

        rollup["byte_offset"] = new_offset
        payload = _enforce_max_bytes(rollup, max_rollup_bytes)

        _storage_io.atomic_write_bytes(rollup_path, payload)
        _atomic_write_bytes(
            cursor_path,
            _serialize_compact({"scope_id": safe_scope, "byte_offset": new_offset}),
        )

    daily_out = rollup.get("daily")
    weekly_out = rollup.get("weekly")
    return {
        "scope_id": safe_scope,
        "bytes_read": bytes_read,
        "new_records": new_records,
        "byte_offset": new_offset,
        "daily_count": len(daily_out) if isinstance(daily_out, dict) else 0,
        "weekly_count": len(weekly_out) if isinstance(weekly_out, dict) else 0,
        "rollup_bytes": len(payload),
    }


def recall_budgeted(
    scope_id: str,
    query: str,
    *,
    max_chars: int = DEFAULT_RECALL_MAX_CHARS,
    limit: int = DEFAULT_RECALL_LIMIT,
    base_dir: str | Path = ".ops/memory_rollups",
) -> list[dict[str, Any]]:
    """Return top matching rollup entries strictly scoped and within ``max_chars``."""
    safe_scope = _validate_scope_id(scope_id)
    if max_chars <= 0 or limit <= 0:
        return []

    _, _, _, rollup_path = _scope_paths(safe_scope, base_dir)
    rollup_data = _load_json_dict(rollup_path)
    if rollup_data is None or rollup_data.get("scope_id") != safe_scope:
        return []

    raw_entries = rollup_data.get("entries")
    if not isinstance(raw_entries, list):
        return []

    query_tokens = _tokenize(query if isinstance(query, str) else str(query))
    scored: list[tuple[int, float, int, dict[str, Any]]] = []

    for entry in raw_entries:
        if not isinstance(entry, dict):
            continue
        summary = str(entry.get("summary", ""))
        tags = _normalize_tags(entry.get("tags"))
        entry_tokens = _tokenize(f"{summary} {' '.join(tags)}")
        score = len(query_tokens & entry_tokens)
        if query_tokens and score <= 0:
            continue

        epoch = entry.get("timestamp_epoch")
        if isinstance(epoch, (int, float)) and not isinstance(epoch, bool):
            ts_epoch = float(epoch)
        else:
            try:
                ts_epoch = _parse_utc_timestamp(entry.get("timestamp")).timestamp()
            except ValueError:
                ts_epoch = 0.0

        candidate = {
            "timestamp": str(entry.get("timestamp", "")),
            "summary": summary,
            "tags": tags,
            "score": score,
        }
        scored.append((score, ts_epoch, len(summary), candidate))

    scored.sort(key=lambda item: (-item[0], -item[1], item[2]))

    results: list[dict[str, Any]] = []
    summary_chars = 0

    for _, _, _, candidate in scored:
        if len(results) >= limit:
            break

        trial = results + [candidate]
        trial_summary_chars = summary_chars + len(candidate["summary"])
        if trial_summary_chars <= max_chars and len(json.dumps(trial)) <= max_chars:
            results.append(candidate)
            summary_chars = trial_summary_chars
            continue

        if not results:
            # Truncate the single top candidate's summary so it fits within max_chars.
            full_summary = candidate["summary"]
            base_item = dict(candidate)
            base_item["summary"] = ""
            if len(json.dumps([base_item])) > max_chars:
                break

            lo, hi = 0, len(full_summary)
            best = ""
            while lo <= hi:
                mid = (lo + hi) // 2
                test_summary = _truncate_text(full_summary, mid)
                base_item["summary"] = test_summary
                if len(test_summary) <= max_chars and len(json.dumps([base_item])) <= max_chars:
                    best = test_summary
                    lo = mid + 1
                else:
                    hi = mid - 1
            base_item["summary"] = best
            results.append(base_item)
            summary_chars = len(best)
            break

    return results


def build_wisdom_receipt(
    item_id: str,
    *,
    scope_id: str = "",
    consumer_id: str = "",
    retrieved: bool = False,
    delivered: bool = False,
    used: bool = False,
    prevented: bool = False,
    retrieved_receipt: str = "",
    delivered_receipt: str = "",
    used_receipt: str = "",
    prevented_receipt: str = "",
    independent_outcome_verified: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Build a pure-stdlib 4-stage receipt mapped to the 5-state effectiveness contract."""
    ts_now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if dry_run or not retrieved:
        effect_state = "AVAILABLE"
    elif not delivered:
        effect_state = "ENABLED"
    elif not used:
        effect_state = "INVOKED"
    elif not prevented or not independent_outcome_verified or not str(prevented_receipt).strip():
        effect_state = "CONSUMED"
    else:
        effect_state = "EFFECTIVE"

    stages = {
        "retrieved": bool(retrieved),
        "delivered": bool(delivered),
        "used": bool(used),
        "prevented": bool(prevented),
    }
    return {
        "schema_version": "1.0",
        "item_id": str(item_id),
        "source": "memory_rollup",
        "scope_id": str(scope_id),
        "consumer_id": str(consumer_id),
        "retrieved": stages["retrieved"],
        "retrieved_utc": ts_now if stages["retrieved"] else None,
        "retrieved_receipt": str(retrieved_receipt).strip(),
        "delivered": stages["delivered"],
        "delivered_utc": ts_now if stages["delivered"] else None,
        "delivered_receipt": str(delivered_receipt).strip(),
        "used": stages["used"],
        "used_utc": ts_now if stages["used"] else None,
        "used_receipt": str(used_receipt).strip(),
        "prevented": stages["prevented"],
        "prevented_utc": ts_now if stages["prevented"] else None,
        "prevented_receipt": str(prevented_receipt).strip(),
        "independent_outcome_verified": bool(independent_outcome_verified),
        "dry_run": bool(dry_run),
        "completed_stages": [s for s in WISDOM_STAGES if stages[s]],
        "effect_state": effect_state,
        "effective": effect_state == "EFFECTIVE",
    }


def recall_with_receipts(
    scope_id: str,
    query: str,
    *,
    consumer_id: str = "",
    mark_delivered: bool = False,
    max_chars: int = DEFAULT_RECALL_MAX_CHARS,
    limit: int = DEFAULT_RECALL_LIMIT,
    base_dir: str | Path = ".ops/memory_rollups",
) -> dict[str, Any]:
    """Recall budgeted rollup entries along with 4-stage wisdom receipts."""
    entries = recall_budgeted(
        scope_id,
        query,
        max_chars=max_chars,
        limit=limit,
        base_dir=base_dir,
    )
    receipts: list[dict[str, Any]] = []
    state_counts = {state: 0 for state in DECISION_EFFECT_STATES}
    for entry in entries:
        digest = hashlib.sha256(
            f"{scope_id}|{entry.get('timestamp', '')}|{entry.get('summary', '')}".encode("utf-8")
        ).hexdigest()[:12]
        item_id = f"rollup-{digest}"
        rec = build_wisdom_receipt(
            item_id,
            scope_id=scope_id,
            consumer_id=consumer_id,
            retrieved=True,
            delivered=bool(mark_delivered and consumer_id),
            retrieved_receipt=f"rollup_recall:{scope_id}:{item_id}",
            delivered_receipt=(
                f"rollup_deliver:{consumer_id}:{item_id}"
                if (mark_delivered and consumer_id)
                else ""
            ),
        )
        receipts.append(rec)
        state_counts[rec["effect_state"]] += 1

    return {
        "entries": entries,
        "receipts": receipts,
        "effect_state_counts": state_counts,
    }


def build_capsule_from_rollup(
    scope_id: str,
    *,
    wave_id: str,
    git_head_sha: str,
    covered_files: list[str | Path] = (),
    base_dir: str | Path = ".ops/memory_rollups",
    capsule_base_dir: str | Path | None = None,
    blackboard_pointers: list[str] = (),
    max_invariants: int = 8,
    ttl_seconds: float = 86400.0,
) -> Any:
    """Build a shift capsule from the most recent rollup entries for ``scope_id``."""
    safe_scope = _validate_scope_id(scope_id)
    _, _, _, rollup_path = _scope_paths(safe_scope, base_dir)
    rollup_data = _load_json_dict(rollup_path)
    invariants: list[dict[str, Any]] = []
    if (
        rollup_data is not None
        and rollup_data.get("scope_id") == safe_scope
        and max_invariants > 0
    ):
        raw_entries = rollup_data.get("entries")
        if isinstance(raw_entries, list):
            recent = [entry for entry in raw_entries if isinstance(entry, dict)][-max_invariants:]
            for entry in recent:
                invariants.append(
                    {
                        "text": str(entry.get("summary", "")),
                        "depends_on": [],
                        "stale": False,
                    }
                )

    from fractalpus import shift_capsule

    return shift_capsule.build_shift_capsule(
        scope_id=safe_scope,
        wave_id=wave_id,
        git_head_sha=git_head_sha,
        covered_files=covered_files,
        base_dir=capsule_base_dir,
        invariants=invariants,
        blackboard_pointers=blackboard_pointers,
        ttl_seconds=ttl_seconds,
    )


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for ``compact``, ``recall``, and ``status``."""
    parser = argparse.ArgumentParser(
        prog="memory_rollup",
        description="Stdlib-only incremental memory rollup CLI.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    compact_parser = subparsers.add_parser("compact", help="Incrementally compact episodes.")
    compact_parser.add_argument("--scope-id", required=True)
    compact_parser.add_argument("--base-dir", default=".ops/memory_rollups")
    compact_parser.add_argument("--daily-retain", type=int, default=DEFAULT_DAILY_RETAIN)
    compact_parser.add_argument("--weekly-retain", type=int, default=DEFAULT_WEEKLY_RETAIN)
    compact_parser.add_argument("--max-rollup-bytes", type=int, default=MAX_ROLLUP_BYTES)
    compact_parser.add_argument("--summary", action="store_true")

    recall_parser = subparsers.add_parser("recall", help="Recall budgeted rollup entries.")
    recall_parser.add_argument("--scope-id", required=True)
    recall_parser.add_argument("--query", default="")
    recall_parser.add_argument("--base-dir", default=".ops/memory_rollups")
    recall_parser.add_argument("--max-chars", type=int, default=DEFAULT_RECALL_MAX_CHARS)
    recall_parser.add_argument("--limit", type=int, default=DEFAULT_RECALL_LIMIT)
    recall_parser.add_argument("--with-receipts", action="store_true")
    recall_parser.add_argument("--consumer-id", default="")
    recall_parser.add_argument("--summary", action="store_true")

    status_parser = subparsers.add_parser("status", help="Show rollup status for a scope.")
    status_parser.add_argument("--scope-id", required=True)
    status_parser.add_argument("--base-dir", default=".ops/memory_rollups")
    status_parser.add_argument("--summary", action="store_true")

    args = parser.parse_args(argv)

    if args.command == "compact":
        stats = compact_incremental(
            args.scope_id,
            base_dir=args.base_dir,
            daily_retain=args.daily_retain,
            weekly_retain=args.weekly_retain,
            max_rollup_bytes=args.max_rollup_bytes,
        )
        if args.summary:
            _emit_summary(stats)
        else:
            print(json.dumps(stats, indent=2))
        return 0

    if args.command == "recall":
        if args.with_receipts:
            payload = recall_with_receipts(
                args.scope_id,
                args.query,
                consumer_id=args.consumer_id,
                mark_delivered=bool(args.consumer_id),
                max_chars=args.max_chars,
                limit=args.limit,
                base_dir=args.base_dir,
            )
            results = payload["entries"]
        else:
            payload = None
            results = recall_budgeted(
                args.scope_id,
                args.query,
                max_chars=args.max_chars,
                limit=args.limit,
                base_dir=args.base_dir,
            )
        if args.summary:
            total_chars = sum(len(str(item.get("summary", ""))) for item in results)
            top_score = results[0]["score"] if results else 0
            summary_out: dict[str, Any] = {
                "scope_id": args.scope_id,
                "hits": len(results),
                "chars": total_chars,
                "top_score": top_score,
            }
            if payload is not None:
                summary_out["receipts"] = len(payload["receipts"])
            _emit_summary(summary_out)
        else:
            print(json.dumps(payload if payload is not None else results, indent=2))
        return 0

    if args.command == "status":
        _, _, _, rollup_path = _scope_paths(args.scope_id, args.base_dir)
        rollup_data = _load_json_dict(rollup_path)
        if rollup_data is not None and rollup_data.get("scope_id") == args.scope_id:
            daily = rollup_data.get("daily")
            weekly = rollup_data.get("weekly")
            entries = rollup_data.get("entries")
            raw_offset = rollup_data.get("byte_offset", 0)
            byte_offset = (
                raw_offset
                if isinstance(raw_offset, int) and not isinstance(raw_offset, bool) and raw_offset >= 0
                else 0
            )
            status_dict: dict[str, Any] = {
                "scope_id": args.scope_id,
                "exists": True,
                "byte_offset": byte_offset,
                "daily_count": len(daily) if isinstance(daily, dict) else 0,
                "weekly_count": len(weekly) if isinstance(weekly, dict) else 0,
                "entry_count": len(entries) if isinstance(entries, list) else 0,
                "rollup_bytes": rollup_path.stat().st_size,
            }
        else:
            status_dict = {
                "scope_id": args.scope_id,
                "exists": False,
                "byte_offset": 0,
                "daily_count": 0,
                "weekly_count": 0,
                "entry_count": 0,
                "rollup_bytes": 0,
            }
        if args.summary:
            _emit_summary(status_dict)
        else:
            print(json.dumps(status_dict, indent=2))
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
