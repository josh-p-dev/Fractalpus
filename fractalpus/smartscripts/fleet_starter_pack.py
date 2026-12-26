"""Default Fleet Starter Pack seeder for Fractalpus SmartScripts.

Pure Python 3.10+ stdlib, zero external dependencies. Materializes all 6
universal Fleet SmartScripts and (optionally) detected stack SmartScript packs,
refreshes ``capability_index.json``, and emits idempotent ``available`` and
``enabled`` capability ledger lifecycle events.
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from typing import Any

from fractalpus.smartscripts import stack_packs
from fractalpus.smartscripts.compiler import refresh_capability_index
from fractalpus.smartscripts.fleet_ops import materialize_fleet_scripts
from fractalpus.smartscripts.recorder import emit_capability_ledger_event

__all__ = ["seed_default_smartscripts"]


def _dedupe_preserve_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        sid = str(item).strip()
        if not sid or sid in seen:
            continue
        seen.add(sid)
        result.append(sid)
    return result


def _load_existing_ledger_states(ledger_path: Path) -> set[tuple[str, str]]:
    """Scan an existing JSONL capability ledger for ``(capability_id, state)`` pairs."""
    existing: set[tuple[str, str]] = set()
    if not ledger_path.is_file():
        return existing
    try:
        raw_text = ledger_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return existing
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            record = json.loads(stripped)
        except (ValueError, TypeError):
            continue
        if not isinstance(record, dict):
            continue
        cap_id = record.get("capability_id")
        state = record.get("state")
        if isinstance(cap_id, str) and cap_id and isinstance(state, str) and state:
            existing.add((cap_id, state))
    return existing


def _extract_event_count(result: Any) -> int:
    if type(result) is int:
        return result
    if isinstance(result, (list, tuple, set)):
        return len(result)
    if isinstance(result, dict):
        for key in ("ledger_events_emitted", "events_emitted", "emitted", "count"):
            val = result.get(key)
            if type(val) is int:
                return val
        events = result.get("events")
        if isinstance(events, (list, tuple, set)):
            return len(events)
    return 0


def _emit_lifecycle_events(
    root: Path,
    resolved_store: Path,
    seeded_entries: list[str],
) -> int:
    """Record idempotent lifecycle events via ``ledger_bridge`` or direct fallback."""
    record_fn: Any = None
    try:
        from fractalpus.smartscripts.ledger_bridge import (  # type: ignore[import-not-found]
            record_seed_lifecycle_events as _bridge_fn,
        )

        record_fn = _bridge_fn
    except ImportError:
        record_fn = None

    if callable(record_fn):
        try:
            sig = inspect.signature(record_fn)
            params = sig.parameters
            kwargs: dict[str, Any] = {}
            ledger_path = resolved_store.parent / "capability_ledger.jsonl"
            if (
                "store_dir" in params
                and params["store_dir"].default is inspect.Parameter.empty
            ):
                kwargs["store_dir"] = resolved_store
            if (
                "ledger_path" in params
                and params["ledger_path"].default is inspect.Parameter.empty
            ):
                kwargs["ledger_path"] = ledger_path
            result = record_fn(root, seeded_entries, **kwargs)
        except (TypeError, ValueError):
            result = record_fn(root, seeded_entries)
        return _extract_event_count(result)

    ledger_path = resolved_store.parent / "capability_ledger.jsonl"
    existing_states = _load_existing_ledger_states(ledger_path)
    emitted = 0
    for skill_id in seeded_entries:
        for state in ("available", "enabled"):
            if (skill_id, state) in existing_states:
                continue
            emit_capability_ledger_event(
                ledger_path,
                capability_id=skill_id,
                state=state,
                kind="smartscript",
                detail={"source": "fleet_starter_pack"},
            )
            existing_states.add((skill_id, state))
            emitted += 1
    return emitted


def seed_default_smartscripts(
    repo_root: Path | str,
    *,
    store_dir: Path | str | None = None,
    overwrite: bool = False,
    include_stack_packs: bool = True,
    record_ledger: bool = True,
) -> dict[str, Any]:
    """Seed universal Fleet SmartScripts and detected stack packs into *store_dir*."""
    root = Path(repo_root).expanduser().resolve()
    resolved_store = (
        Path(store_dir).expanduser().resolve()
        if store_dir is not None
        else (root / ".ops" / "smartscripts")
    )

    fleet_kwargs: dict[str, Any] = {"overwrite": overwrite}
    sig = inspect.signature(materialize_fleet_scripts)
    if "refresh_if_stale" in sig.parameters:
        fleet_kwargs["refresh_if_stale"] = True
    fleet_summary = materialize_fleet_scripts(resolved_store, **fleet_kwargs)
    universal_seeded = _dedupe_preserve_order(
        list(fleet_summary.keys()) if isinstance(fleet_summary, dict) else []
    )

    detected_stacks: list[str] = []
    stack_seeded: list[str] = []
    if include_stack_packs:
        pack_summary = stack_packs.materialize_stack_packs(
            root,
            store_dir=resolved_store,
            overwrite=overwrite,
        )
        if isinstance(pack_summary, dict):
            detected_stacks = [str(s) for s in (pack_summary.get("detected_stacks") or ())]
            combined: list[str] = []
            for key in ("materialized", "refreshed", "skipped"):
                values = pack_summary.get(key) or ()
                combined.extend(str(v) for v in values)
            stack_seeded = _dedupe_preserve_order(combined)

    all_seeded = _dedupe_preserve_order([*universal_seeded, *stack_seeded])

    index_path = refresh_capability_index(resolved_store)

    ledger_events_emitted = 0
    if record_ledger:
        ledger_events_emitted = _emit_lifecycle_events(root, resolved_store, all_seeded)

    return {
        "ok": True,
        "store_dir": str(resolved_store),
        "universal_seeded": universal_seeded,
        "detected_stacks": detected_stacks,
        "stack_seeded": stack_seeded,
        "all_seeded": all_seeded,
        "total_seeded": len(all_seeded),
        "capability_index_path": str(index_path),
        "ledger_events_emitted": ledger_events_emitted,
    }
