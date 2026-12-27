"""Single-instance proxy for `<plugin_root>/scripts/memory_rollup.py`."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from ._paths import load_plugin_script

_IMPL = load_plugin_script("memory_rollup")

MAX_ROLLUP_BYTES: int = _IMPL.MAX_ROLLUP_BYTES
DEFAULT_DAILY_RETAIN: int = _IMPL.DEFAULT_DAILY_RETAIN
DEFAULT_WEEKLY_RETAIN: int = _IMPL.DEFAULT_WEEKLY_RETAIN
DEFAULT_RECALL_MAX_CHARS: int = _IMPL.DEFAULT_RECALL_MAX_CHARS
DEFAULT_RECALL_LIMIT: int = _IMPL.DEFAULT_RECALL_LIMIT

_ORIG_APPEND_EPISODE = _IMPL.append_episode
compact_incremental = _IMPL.compact_incremental
recall_budgeted = _IMPL.recall_budgeted
build_capsule_from_rollup = _IMPL.build_capsule_from_rollup
main = _IMPL.main


def append_episode(
    scope_id: str,
    episode: dict[str, Any],
    *,
    base_dir: str | Path = ".ops/memory_rollups",
) -> dict[str, Any]:
    """Append a normalized episode record to the scope's JSONL log."""
    return _ORIG_APPEND_EPISODE(scope_id, episode, base_dir=base_dir)


def compact_scope(
    scope_id: str,
    *,
    base_dir: str | Path = ".ops/memory_rollups",
    daily_retain: int = DEFAULT_DAILY_RETAIN,
    weekly_retain: int = DEFAULT_WEEKLY_RETAIN,
    max_rollup_bytes: int = MAX_ROLLUP_BYTES,
) -> dict[str, Any]:
    """Incrementally compact new episodes for ``scope_id``."""
    return _IMPL.compact_incremental(
        scope_id,
        base_dir=base_dir,
        daily_retain=daily_retain,
        weekly_retain=weekly_retain,
        max_rollup_bytes=max_rollup_bytes,
    )


def recall_memory(
    scope_id: str,
    query: str = "",
    *,
    max_chars: int = DEFAULT_RECALL_MAX_CHARS,
    limit: int = DEFAULT_RECALL_LIMIT,
    base_dir: str | Path = ".ops/memory_rollups",
) -> list[dict[str, Any]]:
    """Return top matching rollup entries strictly scoped and within ``max_chars``."""
    return _IMPL.recall_budgeted(
        scope_id,
        query,
        max_chars=max_chars,
        limit=limit,
        base_dir=base_dir,
    )


def rollup_status(
    scope_id: str,
    *,
    base_dir: str | Path = ".ops/memory_rollups",
) -> dict[str, Any]:
    """Return rollup status metadata matching ``scripts/memory_rollup.py`` CLI ``status``."""
    _, _, _, rollup_path = _IMPL._scope_paths(scope_id, base_dir)
    rollup_data = _IMPL._load_json_dict(rollup_path)
    if rollup_data is not None and rollup_data.get("scope_id") == scope_id:
        daily = rollup_data.get("daily")
        weekly = rollup_data.get("weekly")
        entries = rollup_data.get("entries")
        raw_offset = rollup_data.get("byte_offset", 0)
        byte_offset = (
            raw_offset
            if isinstance(raw_offset, int) and not isinstance(raw_offset, bool) and raw_offset >= 0
            else 0
        )
        return {
            "scope_id": scope_id,
            "exists": True,
            "byte_offset": byte_offset,
            "daily_count": len(daily) if isinstance(daily, dict) else 0,
            "weekly_count": len(weekly) if isinstance(weekly, dict) else 0,
            "entry_count": len(entries) if isinstance(entries, list) else 0,
            "rollup_bytes": rollup_path.stat().st_size,
        }
    return {
        "scope_id": scope_id,
        "exists": False,
        "byte_offset": 0,
        "daily_count": 0,
        "weekly_count": 0,
        "entry_count": 0,
        "rollup_bytes": 0,
    }


__all__ = [
    "DEFAULT_DAILY_RETAIN",
    "DEFAULT_RECALL_LIMIT",
    "DEFAULT_RECALL_MAX_CHARS",
    "DEFAULT_WEEKLY_RETAIN",
    "MAX_ROLLUP_BYTES",
    "append_episode",
    "build_capsule_from_rollup",
    "compact_incremental",
    "compact_scope",
    "main",
    "recall_budgeted",
    "recall_memory",
    "rollup_status",
]

for _name, _obj in (
    ("MAX_ROLLUP_BYTES", MAX_ROLLUP_BYTES),
    ("DEFAULT_DAILY_RETAIN", DEFAULT_DAILY_RETAIN),
    ("DEFAULT_WEEKLY_RETAIN", DEFAULT_WEEKLY_RETAIN),
    ("DEFAULT_RECALL_MAX_CHARS", DEFAULT_RECALL_MAX_CHARS),
    ("DEFAULT_RECALL_LIMIT", DEFAULT_RECALL_LIMIT),
    ("append_episode", _ORIG_APPEND_EPISODE),
    ("compact_incremental", compact_incremental),
    ("recall_budgeted", recall_budgeted),
    ("build_capsule_from_rollup", build_capsule_from_rollup),
    ("main", main),
):
    if not hasattr(_IMPL, _name):
        setattr(_IMPL, _name, _obj)

for _name, _obj in (
    ("compact_scope", compact_scope),
    ("recall_memory", recall_memory),
    ("rollup_status", rollup_status),
    ("__all__", list(__all__)),
):
    setattr(_IMPL, _name, _obj)

if __name__ == "__main__":
    raise SystemExit(_IMPL.main())
