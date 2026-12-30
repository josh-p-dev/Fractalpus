"""CLI retire-target parsing, bottom-up ordering, and confirmation extraction."""
from __future__ import annotations

import argparse
from collections.abc import Sequence
from typing import Any

def parse_batch_cids(raw_values: Sequence[str] | None) -> list[str]:
    """Normalize space/comma-separated CID tokens into a deduplicated ordered list."""
    if not raw_values:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in raw_values:
        if raw is None:
            continue
        for piece in str(raw).split(","):
            cid = piece.strip()
            if cid and cid not in seen:
                seen.add(cid)
                out.append(cid)
    return out


def resolve_retire_targets(args: argparse.Namespace) -> dict[str, Any]:
    """Validate and resolve target selectors for ``cmd_retire``.

    Returns either an error dict ``{"ok": False, "error": ..., "conflicting_flags": [...]}``
    or a resolved mode dict with ``"ok": True`` and ``"mode"`` in
    ``{"single", "batch", "slot", "all_completed", "manifest"}``.
    """
    cid_arg = str(getattr(args, "conversation_id", "") or "").strip()
    raw_cids_flag = getattr(args, "cids", None)
    raw_positional = getattr(args, "positional_cids", None)
    manifest_arg = str(getattr(args, "manifest", "") or "").strip()
    slot_arg = str(getattr(args, "slot", "") or "").strip()
    all_completed_flag = bool(getattr(args, "all_completed", False))

    cids_flag_provided = raw_cids_flag is not None and len(raw_cids_flag) > 0
    positional_provided = raw_positional is not None and len(raw_positional) > 0

    active_selectors = [
        name
        for name, present in (
            ("--conversation-id/--cid", bool(cid_arg)),
            ("--cids", cids_flag_provided),
            ("positional conversation_id", positional_provided),
            ("--slot", bool(slot_arg)),
            ("--all-completed", all_completed_flag),
        )
        if present
    ]
    if len(active_selectors) > 1:
        return {
            "ok": False,
            "error": (
                f"Conflicting target selectors: {', '.join(active_selectors)} "
                "cannot be combined."
            ),
            "conflicting_flags": active_selectors,
        }

    if cids_flag_provided:
        parsed_cids = parse_batch_cids(raw_cids_flag)
        if not parsed_cids:
            return {
                "ok": False,
                "error": "--cids provided no valid conversation IDs.",
            }
        return {
            "ok": True,
            "mode": "batch",
            "source": "cids_flag",
            "cids": parsed_cids,
        }

    if positional_provided:
        parsed_pos = parse_batch_cids(raw_positional)
        if not parsed_pos:
            return {
                "ok": False,
                "error": "Positional conversation_id provided no valid conversation IDs.",
            }
        is_multi = (
            len(parsed_pos) > 1
            or len(raw_positional) > 1
            or any("," in str(tok) for tok in raw_positional)
        )
        if is_multi:
            return {
                "ok": True,
                "mode": "batch",
                "source": "positional",
                "cids": parsed_pos,
            }
        return {
            "ok": True,
            "mode": "single",
            "source": "positional",
            "conversation_id": parsed_pos[0],
        }

    if cid_arg:
        return {
            "ok": True,
            "mode": "single",
            "source": "conversation_id_flag",
            "conversation_id": cid_arg,
        }

    if all_completed_flag:
        return {"ok": True, "mode": "all_completed"}

    if slot_arg:
        return {"ok": True, "mode": "slot", "slot": slot_arg}

    if manifest_arg:
        return {"ok": True, "mode": "manifest", "manifest": manifest_arg}

    return {
        "ok": False,
        "error": (
            "Provide --conversation-id/--cid, --cids, positional conversation_id(s), "
            "--slot, --manifest, or --all-completed."
        ),
    }


def _is_root_retired(target_cid: str, res: Any) -> tuple[bool, str]:
    """Verify that ``retire_conversation_tree`` confirmed retiring ``target_cid``."""
    del target_cid
    if not isinstance(res, dict):
        return False, "invalid_retire_response"
    if res.get("ok") is False:
        return False, str(res.get("error") or "retire_failed")
    if str(res.get("status") or "").strip().lower() == "draining":
        return False, "root_draining"
    if "retired" in res and not str(res.get("retired") or "").strip():
        if res.get("skipped_shift_successors"):
            return False, "root_excluded_or_skipped"
        return False, "root_not_retired"
    return True, ""


def _order_batch_cids_bottom_up(
    batch_cids: Sequence[str],
    cards_map: dict[str, Any] | None,
) -> list[str]:
    """Order ``batch_cids`` so descendants precede ancestors (safe on cycles/missing links)."""
    ordered_input = list(batch_cids)
    if len(ordered_input) <= 1 or not isinstance(cards_map, dict) or not cards_map:
        return ordered_input
    index_by_cid = {cid: idx for idx, cid in enumerate(ordered_input)}
    batch_set = set(index_by_cid)
    parent_by_cid: dict[str, str] = {}
    for cid, card in cards_map.items():
        if not isinstance(card, dict):
            continue
        c_key = str(cid or "").strip()
        if not c_key:
            continue
        p_val = str(
            card.get("parent_conversation_id")
            or card.get("parent_cid")
            or card.get("parent")
            or ""
        ).strip()
        if p_val and p_val != c_key:
            parent_by_cid[c_key] = p_val

    children_in_batch: dict[str, list[str]] = {cid: [] for cid in ordered_input}
    for cid in ordered_input:
        cur = parent_by_cid.get(cid)
        seen: set[str] = {cid}
        while cur and cur not in seen:
            seen.add(cur)
            if cur in batch_set:
                children_in_batch[cur].append(cid)
                break
            cur = parent_by_cid.get(cur)

    result: list[str] = []
    visiting: set[str] = set()
    visited: set[str] = set()

    def _visit(cid: str) -> None:
        if cid in visited or cid in visiting:
            return
        visiting.add(cid)
        for child in sorted(children_in_batch.get(cid, ()), key=lambda c: index_by_cid[c]):
            _visit(child)
        visiting.discard(cid)
        visited.add(cid)
        result.append(cid)

    for cid in ordered_input:
        _visit(cid)
    return result


def _extract_confirmed_retired_cids(requested_cid: str, res: Any) -> list[str]:
    """Extract only confirmed-retired root and descendant CIDs from a retire tree result."""
    confirmed: list[str] = []
    root_ok, _ = _is_root_retired(requested_cid, res)
    if root_ok:
        r_cid = str((res.get("retired") if isinstance(res, dict) else None) or requested_cid).strip()
        if r_cid and r_cid not in confirmed:
            confirmed.append(r_cid)
    if isinstance(res, dict):
        for key in ("retired_descendants", "descendants"):
            raw = res.get(key)
            if not isinstance(raw, list):
                continue
            for item in raw:
                if isinstance(item, str) and item.strip():
                    c = item.strip()
                    if c not in confirmed:
                        confirmed.append(c)
                elif isinstance(item, dict) and item.get("ok") is not False and not item.get("skipped"):
                    c = str(item.get("conversation_id") or item.get("retired") or item.get("cid") or "").strip()
                    if c and c not in confirmed:
                        confirmed.append(c)
    return confirmed
