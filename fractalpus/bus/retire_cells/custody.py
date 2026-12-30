"""Integration-backlog custody transfer on conversation retire."""
from __future__ import annotations

import pathlib
from typing import Any

from fractalpus.bus.retire_cells.common import _utc_now_iso

def _transfer_integration_backlog_custody_on_retire(
    *,
    target_ops: pathlib.Path,
    retired_cids: list[str],
    cards_by_cid: dict[str, dict[str, Any]],
    ctx: dict[str, Any],
    successor_owner: str = "org",
) -> dict[str, Any]:
    """Transactionally transfer open backlog items from retiring workers without drops."""
    from fractalpus.effective_work import (
        INTEGRATION_BACKLOG_FILENAME,
        INTEGRATION_BACKLOG_SCHEMA_VERSION,
        STATUS_INTEGRATION_GAP,
        STATUS_UNREALIZED_POTENTIAL,
        _atomic_write_json,
        _backlog_lock,
        _read_backlog_strict,
    )

    backlog_path = target_ops / INTEGRATION_BACKLOG_FILENAME
    staged_items: list[tuple[str, dict[str, Any]]] = []
    for cid in retired_cids:
        card = cards_by_cid.get(cid, {})
        for key in ("staged_backlog_items", "integration_backlog_items", "unrealized_potential_items"):
            raw_list = card.get(key)
            if isinstance(raw_list, list):
                for item in raw_list:
                    if isinstance(item, dict):
                        staged_items.append((cid, item))
    for key in ("staged_backlog_items", "integration_backlog_items", "unrealized_potential_items"):
        raw_list = ctx.get(key)
        if isinstance(raw_list, list):
            fallback_cid = retired_cids[0] if retired_cids else "unknown"
            for item in raw_list:
                if isinstance(item, dict):
                    staged_items.append((fallback_cid, item))

    if not backlog_path.is_file() and not staged_items:
        return {
            "ok": True,
            "transferred_count": 0,
            "transferred_item_ids": [],
            "preserved_open_count": 0,
            "skipped": "no_backlog",
        }

    departing_tokens: set[str] = set()
    for cid in retired_cids:
        c = cid.strip()
        if not c:
            continue
        departing_tokens.update({c.lower(), f"worker:{c}".lower()})
        card = cards_by_cid.get(cid, {})
        slot_val = str(card.get("slot") or ctx.get("slot") or "").strip()
        if slot_val:
            departing_tokens.update(
                {slot_val.lower(), f"worker:{slot_val}".lower(), f"slot:{slot_val}".lower()}
            )
        for owner_key in ("owner", "worker_id"):
            ov = str(card.get(owner_key) or "").strip()
            if ov and ov.lower() != "org":
                departing_tokens.add(ov.lower())
    for owner_key in ("owner", "worker_id"):
        ov = str(ctx.get(owner_key) or "").strip()
        if ov and ov.lower() != "org":
            departing_tokens.add(ov.lower())

    requested_successor = str(
        ctx.get("successor_owner") or ctx.get("transfer_owner_to") or successor_owner or "org"
    ).strip() or "org"
    new_owner = "org" if requested_successor.lower() in departing_tokens else requested_successor
    now = _utc_now_iso()
    target_ops.mkdir(parents=True, exist_ok=True)
    transferred_ids: list[str] = []

    with _backlog_lock(backlog_path):
        data = _read_backlog_strict(backlog_path)
        raw_entries = data.get("entries") or {}
        if not isinstance(raw_entries, dict):
            raise ValueError(f"Invalid backlog entries container at {backlog_path}")
        store: dict[str, dict[str, Any]] = {}
        for k, v in raw_entries.items():
            if not isinstance(k, str) or not isinstance(v, dict):
                raise ValueError(f"Malformed integration backlog entry {k!r} at {backlog_path}")
            store[k] = dict(v)
        before_open_ids = {
            k for k, v in store.items() if str(v.get("status") or "open").strip().lower() not in {"resolved", "closed", "done"}
        }
        changed = False

        for item_id, entry in store.items():
            status_norm = str(entry.get("status") or "open").strip().lower()
            if status_norm in {"resolved", "closed", "done"}:
                continue
            cur_owner = str(entry.get("owner") or "").strip()
            if cur_owner.lower() in departing_tokens:
                prev_owners = [
                    str(x) for x in (entry.get("previous_owners") or []) if isinstance(x, str) and x.strip()
                ]
                if cur_owner and cur_owner != new_owner and cur_owner not in prev_owners:
                    prev_owners.append(cur_owner)
                sources = [
                    str(x) for x in (entry.get("sources") or []) if isinstance(x, str) and x.strip()
                ]
                if "worker_retire_custody_transfer" not in sources:
                    sources.append("worker_retire_custody_transfer")
                entry["owner"] = new_owner
                entry["owner_scope"] = "org"
                entry["previous_owners"] = prev_owners
                entry["operational_credit"] = 0.0
                entry["compost_eligible"] = False
                entry["sources"] = sources
                entry["last_seen_utc"] = now
                entry["transferred_at_utc"] = now
                entry["custody_transfer_count"] = int(entry.get("custody_transfer_count") or 0) + 1
                transferred_ids.append(item_id)
                changed = True

        for src_cid, raw in staged_items:
            item_id = str(raw.get("item_id") or raw.get("organ_id") or raw.get("id") or "").strip()
            if not item_id:
                continue
            prev = store.get(item_id)
            if prev is not None:
                prev_status = str(prev.get("status") or "open").strip().lower()
                if prev_status in {"resolved", "closed", "done"}:
                    continue
                prev_owner = str(prev.get("owner") or "").strip()
                if prev_owner and prev_owner.lower() != "org" and prev_owner.lower() not in departing_tokens:
                    # Do not steal custody from another active worker.
                    continue
                prev_base = dict(prev)
            else:
                prev_base = {}
            prev_owners = [
                str(x) for x in (prev_base.get("previous_owners") or []) if isinstance(x, str) and x.strip()
            ]
            departing_label = f"worker:{src_cid}"
            if departing_label != new_owner and departing_label not in prev_owners:
                prev_owners.append(departing_label)
            sources = [str(x) for x in (prev_base.get("sources") or []) if isinstance(x, str) and x.strip()]
            if "worker_retire_custody_transfer" not in sources:
                sources.append("worker_retire_custody_transfer")
            store[item_id] = {
                **prev_base,
                "item_id": item_id,
                "organ_id": str(raw.get("organ_id") or prev_base.get("organ_id") or item_id),
                "kind": str(raw.get("kind") or prev_base.get("kind") or "organ"),
                "rel_path": str(raw.get("rel_path") or prev_base.get("rel_path") or ""),
                "classification": str(raw.get("classification") or prev_base.get("classification") or STATUS_UNREALIZED_POTENTIAL),
                "gap_type": str(raw.get("gap_type") or prev_base.get("gap_type") or STATUS_INTEGRATION_GAP),
                "status": "open",
                "owner": new_owner,
                "owner_scope": "org",
                "previous_owners": prev_owners,
                "operational_credit": 0.0,
                "compost_eligible": False,
                "recommended_action": str(raw.get("recommended_action") or prev_base.get("recommended_action") or "diagnose_and_integrate"),
                "diagnostic_checks": [
                    str(c) for c in (raw.get("diagnostic_checks") or prev_base.get("diagnostic_checks") or ["check_trigger", "check_discovery", "check_consumer"])
                    if isinstance(c, str) and c.strip()
                ],
                "reason": str(raw.get("reason") or prev_base.get("reason") or ""),
                "depends_on": [
                    str(d) for d in (raw.get("depends_on") or prev_base.get("depends_on") or [])
                    if isinstance(d, str) and d.strip()
                ],
                "sources": sources,
                "first_seen_utc": str(prev_base.get("first_seen_utc") or now),
                "last_seen_utc": now,
                "transferred_at_utc": now,
            }
            if item_id not in transferred_ids:
                transferred_ids.append(item_id)
            changed = True

        after_open_ids = {
            k for k, v in store.items() if str(v.get("status") or "open").strip().lower() not in {"resolved", "closed", "done"}
        }
        dropped = before_open_ids - after_open_ids
        if dropped:
            raise RuntimeError(f"Backlog custody transfer would drop open item(s): {sorted(dropped)}")

        if changed:
            payload: dict[str, Any] = {
                **data,
                "schema_version": data.get("schema_version") or INTEGRATION_BACKLOG_SCHEMA_VERSION,
                "owner_scope": "org",
                "updated_at_utc": now,
                "entry_count": len(store),
                "open_count": len(after_open_ids),
                "entries": store,
            }
            _atomic_write_json(backlog_path, payload)

    return {
        "ok": True,
        "path": str(backlog_path),
        "transferred_count": len(transferred_ids),
        "transferred_item_ids": transferred_ids,
        "preserved_open_count": len(after_open_ids),
        "total_entry_count": len(store),
        "successor_owner": new_owner,
    }
