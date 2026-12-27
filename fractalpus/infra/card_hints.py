"""Lightweight out-of-repo card hint registry for fast hook lookups.

Stores an atomically updated, optionally byte-budgeted JSON map of
``conversation_id`` to card metadata outside ``<repo>/.ops/shifts/`` using
only Python stdlib top-level imports so hook cold-starts stay fast. Defaults to
unbounded storage and accepts optional byte-budget eviction via
``FRACTALPUS_CARD_HINTS_MAX_BYTES`` (or ``max_bytes`` on
``register_card_hint``).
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
CARD_HINTS_MAX_BYTES_ENV = "FRACTALPUS_CARD_HINTS_MAX_BYTES"
CARD_HINTS_MAX_ENTRIES_ENV = "FRACTALPUS_CARD_HINTS_MAX_ENTRIES"
DEFAULT_CARD_HINTS_FIFO_WINDOW = 2000
_UNSET = object()
_ORGAN_ID = "fractalpus.infra.card_hints"

__all__ = [
    "CARD_HINTS_MAX_BYTES_ENV",
    "CARD_HINTS_MAX_ENTRIES_ENV",
    "CARD_HINTS_PATH_ENV",
    "DEFAULT_CARD_HINTS_FIFO_WINDOW",
    "resolve_card_hints_path",
    "register_card_hint",
    "lookup_card_hint",
    "prune_card_hints",
]


def _emit_card_hints_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": _ORGAN_ID,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": _ORGAN_ID,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            _ORGAN_ID,
            phase=f"infra:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=None,
        )
    except Exception:
        return None


def _resolve_entry_window(
    max_entries: int | None | object = _UNSET,
    *,
    env: Mapping[str, str] | None = None,
) -> int | None:
    if max_entries is not _UNSET:
        if max_entries is None or isinstance(max_entries, bool):
            return None
        return int(max_entries) if int(max_entries) > 0 else None
    environ = os.environ if env is None else env
    raw = environ.get(CARD_HINTS_MAX_ENTRIES_ENV, "").strip()
    if not raw:
        return DEFAULT_CARD_HINTS_FIFO_WINDOW
    if raw.lower() in {"0", "none", "unlimited", "off", "false"}:
        return None
    try:
        parsed = int(raw)
    except ValueError:
        return DEFAULT_CARD_HINTS_FIFO_WINDOW
    return parsed if parsed > 0 else None


def _resolve_max_bytes(
    max_bytes: int | None,
    *,
    env: Mapping[str, str] | None = None,
) -> int | None:
    if max_bytes is not None:
        if isinstance(max_bytes, bool):
            return None
        return max_bytes if max_bytes > 0 else None
    environ = os.environ if env is None else env
    raw = environ.get(CARD_HINTS_MAX_BYTES_ENV, "").strip()
    if not raw:
        return None
    try:
        parsed = int(raw)
    except ValueError:
        return None
    return parsed if parsed > 0 else None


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


def _serialized_entry_bytes(key: str, value: dict[str, Any]) -> int:
    key_bytes = len(json.dumps(str(key)).encode("utf-8"))
    val_bytes = len(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )
    return key_bytes + 1 + val_bytes


def _evict_oldest(
    entries: dict[str, dict[str, Any]],
    max_entries: int | None = None,
    *,
    max_bytes: int | None = None,
    preserve_key: str | None = None,
) -> dict[str, dict[str, Any]]:
    eff_max_entries = (
        max_entries
        if (max_entries is not None and not isinstance(max_entries, bool) and max_entries > 0)
        else None
    )
    eff_max_bytes = (
        max_bytes
        if (max_bytes is not None and not isinstance(max_bytes, bool) and max_bytes > 0)
        else None
    )
    if eff_max_entries is None and eff_max_bytes is None:
        return entries

    ordered = sorted(
        entries.items(),
        key=lambda item: (str(item[1].get("updated_utc", "")), item[0]),
    )
    kept = dict(ordered)

    if eff_max_entries is not None and len(kept) > eff_max_entries:
        for k, _ in ordered:
            if len(kept) <= eff_max_entries:
                break
            if preserve_key is not None and k == preserve_key:
                continue
            kept.pop(k, None)

    if eff_max_bytes is not None:
        entry_sizes = {k: _serialized_entry_bytes(k, v) for k, v in kept.items()}
        total_bytes = 2 + sum(entry_sizes.values()) + max(0, len(entry_sizes) - 1)
        if total_bytes > eff_max_bytes:
            for k, _ in ordered:
                if total_bytes <= eff_max_bytes:
                    break
                if k not in kept:
                    continue
                if preserve_key is not None and k == preserve_key:
                    continue
                size = entry_sizes.pop(k)
                kept.pop(k, None)
                total_bytes -= size + (1 if entry_sizes else 0)

    return kept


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
    max_entries: int | None | object = _UNSET,
    max_bytes: int | None = None,
) -> Path:
    """Register or update a card hint entry atomically and return the hints file path."""
    target = _resolve_target_path(hints_path, env=env)
    entries = _read_hints_map(target)
    key = str(conversation_id)
    existed = key in entries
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
    effective_max_entries = _resolve_entry_window(max_entries, env=env)
    effective_max_bytes = _resolve_max_bytes(max_bytes, env=env)
    bounded = _evict_oldest(
        entries,
        max_entries=effective_max_entries,
        max_bytes=effective_max_bytes,
        preserve_key=key,
    )
    evicted_count = len(entries) - len(bounded)
    _atomic_write_json(target, bounded)
    _emit_card_hints_decision_effect(
        action="register_card_hint",
        consumer_id="hooks.guards._topology",
        activation_mechanism="fractalpus.bus.launch:_register_launch_card_hint",
        before="registered" if existed else "unregistered",
        after=f"registered:{key}",
        receipt_id=f"card_hint:register:{key}",
        effective=True,
        detail={"level": str(level), "role": str(role), "evicted": evicted_count},
    )
    return target


def lookup_card_hint(
    conversation_id: str,
    *,
    hints_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any] | None:
    """Look up a single card hint by ``conversation_id``, returning ``None`` if absent or unreadable."""
    key = str(conversation_id)
    target = _resolve_target_path(hints_path, env=env)
    entry: dict[str, Any] | None = None
    if target.is_file():
        entries = _read_hints_map(target)
        raw_entry = entries.get(key)
        if raw_entry is not None:
            entry = dict(raw_entry)
    _emit_card_hints_decision_effect(
        action="lookup_card_hint",
        consumer_id="hooks.guards._topology",
        activation_mechanism="fractalpus.infra.card_hints:lookup_card_hint",
        before="lookup_pending",
        after=f"hit:{key}" if entry is not None else f"miss:{key}",
        receipt_id=f"card_hint:lookup:{key}",
        effective=(entry is not None),
    )
    return entry


def prune_card_hints(
    conversation_ids: Sequence[str],
    *,
    hints_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    """Remove matching ``conversation_ids`` atomically and return the count removed."""
    target = _resolve_target_path(hints_path, env=env)
    targets = {str(cid) for cid in conversation_ids}
    removed = 0
    if target.is_file():
        entries = _read_hints_map(target)
        if entries:
            for cid in list(entries.keys()):
                if cid in targets:
                    del entries[cid]
                    removed += 1
            if removed > 0:
                _atomic_write_json(target, entries)
    _emit_card_hints_decision_effect(
        action="prune_card_hints",
        consumer_id="fractalpus.bus.retire",
        activation_mechanism="fractalpus.bus.retire:_prune_retired_card_hints",
        before=f"targets:{len(targets)}",
        after=f"pruned:{removed}",
        receipt_id=f"card_hint:prune:{removed}",
        effective=(removed > 0),
        detail={"targets": len(targets), "removed": removed},
    )
    return removed
