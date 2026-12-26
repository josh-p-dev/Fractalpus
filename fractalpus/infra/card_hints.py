"""Lightweight out-of-repo card hint registry for fast hook lookups.

Stores a bounded, atomically updated JSON map of ``conversation_id`` to card
metadata outside ``<repo>/.ops/shifts/`` using only Python stdlib imports so
hook cold-starts stay fast.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any

CARD_HINTS_PATH_ENV = "FRACTALPUS_CARD_HINTS_PATH"
_MAX_ENTRIES = 2000

__all__ = [
    "CARD_HINTS_PATH_ENV",
    "resolve_card_hints_path",
    "register_card_hint",
    "lookup_card_hint",
    "prune_card_hints",
]


def resolve_card_hints_path(*, env: Mapping[str, str] | None = None) -> Path:
    """Resolve the cache path for card hints outside the repository tree."""
    environ = os.environ if env is None else env
    override = environ.get(CARD_HINTS_PATH_ENV, "").strip()
    if override:
        return Path(override).expanduser()

    if os.name == "nt" or sys.platform == "win32":
        local_app_data = environ.get("LOCALAPPDATA", "").strip()
        if local_app_data:
            return Path(local_app_data).expanduser() / "fractalpus" / "card_hints.json"
        return Path.home() / "AppData" / "Local" / "fractalpus" / "card_hints.json"

    xdg_cache = environ.get("XDG_CACHE_HOME", "").strip()
    if xdg_cache:
        return Path(xdg_cache).expanduser() / "fractalpus" / "card_hints.json"
    return Path.home() / ".cache" / "fractalpus" / "card_hints.json"


def _resolve_target_path(
    hints_path: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> Path:
    if hints_path is not None:
        return Path(hints_path).expanduser()
    return resolve_card_hints_path(env=env)


def _read_hints_map(path: Path) -> dict[str, dict[str, Any]]:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        str(key): value
        for key, value in data.items()
        if isinstance(value, dict)
    }


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            json.dump(payload, handle, sort_keys=True, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _evict_oldest(entries: dict[str, dict[str, Any]], max_entries: int = _MAX_ENTRIES) -> dict[str, dict[str, Any]]:
    if len(entries) <= max_entries:
        return entries
    ordered = sorted(
        entries.items(),
        key=lambda item: (str(item[1].get("updated_utc", "")), item[0]),
    )
    return dict(ordered[-max_entries:])


def register_card_hint(
    *,
    conversation_id: str,
    card_path: str | Path,
    level: str = "",
    role: str = "",
    shifts_dir: str | Path = "",
    output_dir: str | Path = "",
    workspace_root: str | Path = "",
    no_central_index: bool = False,
    hints_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Register or update a card hint entry atomically and return the hints file path."""
    target = _resolve_target_path(hints_path, env=env)
    entries = _read_hints_map(target)
    key = str(conversation_id)
    entries[key] = {
        "conversation_id": key,
        "card_path": str(card_path),
        "level": str(level),
        "role": str(role),
        "shifts_dir": str(shifts_dir),
        "output_dir": str(output_dir),
        "workspace_root": str(workspace_root),
        "no_central_index": bool(no_central_index),
        "updated_utc": datetime.now(timezone.utc).isoformat(),
    }
    bounded = _evict_oldest(entries)
    _atomic_write_json(target, bounded)
    return target


def lookup_card_hint(
    conversation_id: str,
    *,
    hints_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any] | None:
    """Look up a single card hint by ``conversation_id``, returning ``None`` if absent or unreadable."""
    target = _resolve_target_path(hints_path, env=env)
    if not target.is_file():
        return None
    entries = _read_hints_map(target)
    entry = entries.get(str(conversation_id))
    return dict(entry) if entry is not None else None


def prune_card_hints(
    conversation_ids: Sequence[str],
    *,
    hints_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    """Remove matching ``conversation_ids`` atomically and return the count removed."""
    target = _resolve_target_path(hints_path, env=env)
    if not target.is_file():
        return 0
    entries = _read_hints_map(target)
    if not entries:
        return 0
    targets = {str(cid) for cid in conversation_ids}
    removed = 0
    for cid in list(entries.keys()):
        if cid in targets:
            del entries[cid]
            removed += 1
    if removed > 0:
        _atomic_write_json(target, entries)
    return removed
