"""CLI retire-target parsing, bottom-up ordering, and confirmation extraction."""
from __future__ import annotations

import argparse
import pathlib
from collections import deque
from collections.abc import Callable, Sequence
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


_CS_PARENT_KEYS = ("parentConversationId", "parent_conversation_id", "parentCid", "parent_cid")
_CARD_PARENT_KEYS = ("parent_cid", "parent_conversation_id", "parent")
_RUNNING_STATES = frozenset({"RUNNING", "RUN_STATE_RUNNING"})
_DONE_CARD_STATUSES = frozenset({"done", "completed", "retired"})


def _extract_cs_parent(conv: dict[str, Any]) -> str:
    """Extract parent conversation ID from a CS conversation dict or its nested sections."""
    containers: list[dict[str, Any]] = [conv]
    for sec in ("metadata", "annotations", "state"):
        sub = conv.get(sec)
        if isinstance(sub, dict):
            containers.append(sub)
    for container in containers:
        for key in _CS_PARENT_KEYS:
            val = str(container.get(key) or "").strip()
            if val:
                return val
    return ""


def _extract_cs_conversations(raw: Any) -> list[dict[str, Any]]:
    """Normalize a ``ListConversations`` response into a list of conversation dicts."""
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    if isinstance(raw, dict):
        for key in ("conversations", "conversationSummaries", "items", "data"):
            val = raw.get(key)
            if isinstance(val, list):
                return [item for item in val if isinstance(item, dict)]
    return []


def _infer_level(card: dict[str, Any], tags: list[str], title: str) -> str:
    """Infer normalized lowercase org level (e.g. ``'l0'``) from card, tags, or title."""
    raw_level = str(card.get("level") or "").strip().lower()
    if raw_level:
        return raw_level
    for tag in tags:
        t_low = tag.strip().lower()
        if t_low.startswith("level:"):
            lvl = t_low.split(":", 1)[1].strip()
            if lvl:
                return lvl
        if t_low in {"l0", "l1", "l2", "l3"}:
            return t_low
    title_low = title.lstrip().lower()
    for lvl in ("l0", "l1", "l2", "l3"):
        if title_low.startswith(f"[{lvl}]"):
            return lvl
    return ""


def _has_verified_done_sentinel(card: dict[str, Any], title: str) -> bool:
    """Return True if a card or title indicates the conversation already finished."""
    if card.get("done_json_verified") or card.get("done_verified"):
        return True
    if str(card.get("status") or "").strip().lower() in _DONE_CARD_STATUSES:
        return True
    return title.lstrip().startswith("[SHIFT-ENDED]")


def discover_live_descendants_for_retire(
    root_cid: str,
    *,
    shifts_dir: pathlib.Path | str | None = None,
    base_cards_map: dict[str, Any] | None = None,
    call_cs_fn: Callable[[str, dict[str, Any]], Any] | None = None,
    exclude_cids: Sequence[str] | set[str] | None = None,
    cascade_active: bool = False,
) -> list[dict[str, Any]]:
    """Discover all transitive unarchived descendants of ``root_cid`` for retire cascade.

    Performs a cycle-safe BFS across both active/legacy shift cards and live
    ``ConversationService.ListConversations`` entries while honoring exclusions,
    rebound/adopted card parents, L0 protection, and active RUNNING guards.
    """
    clean_root = str(root_cid or "").strip()
    if not clean_root:
        return []
    excludes = {str(c).strip() for c in (exclude_cids or ()) if str(c).strip()}

    from fractalpus.bus.retire_cells.cards import _merge_active_shift_cards_map

    cards_map = _merge_active_shift_cards_map(shifts_dir, base_cards_map)
    card_parent_by_cid: dict[str, str] = {}
    card_children: dict[str, set[str]] = {}
    for cid, card in cards_map.items():
        if not isinstance(card, dict):
            continue
        c_key = str(cid or card.get("conversation_id") or card.get("cid") or "").strip()
        if not c_key:
            continue
        p_val = ""
        for key in _CARD_PARENT_KEYS:
            candidate = str(card.get(key) or "").strip()
            if candidate:
                p_val = candidate
                break
        if p_val and p_val != c_key:
            card_parent_by_cid[c_key] = p_val
            card_children.setdefault(p_val, set()).add(c_key)

    cs_conv_by_cid: dict[str, dict[str, Any]] = {}
    cs_children: dict[str, set[str]] = {}
    if callable(call_cs_fn):
        try:
            raw_cs = call_cs_fn("ListConversations", {"includeArchived": False})
        except Exception:
            raw_cs = None
        for conv in _extract_cs_conversations(raw_cs):
            c_id = str(
                conv.get("conversationId")
                or conv.get("conversation_id")
                or conv.get("id")
                or conv.get("cid")
                or ""
            ).strip()
            if not c_id:
                continue
            cs_conv_by_cid[c_id] = conv
            p_val = _extract_cs_parent(conv)
            if p_val and p_val != c_id:
                cs_children.setdefault(p_val, set()).add(c_id)

    # Precompute the structural shift-card subtree so rebound-parent checks are order-independent.
    card_subtree: set[str] = {clean_root}
    card_queue: deque[str] = deque([clean_root])
    while card_queue:
        cur = card_queue.popleft()
        for child in card_children.get(cur, ()):
            if child not in card_subtree:
                card_subtree.add(child)
                card_queue.append(child)

    visited: set[str] = {clean_root}
    queue: deque[str] = deque([clean_root])
    source_by_cid: dict[str, str] = {}
    parent_by_cid: dict[str, str] = {}
    order: list[str] = []

    while queue:
        p_cid = queue.popleft()
        c_kids = card_children.get(p_cid, set())
        cs_kids = cs_children.get(p_cid, set())
        all_kids = sorted(c_kids | cs_kids)
        for d_cid in all_kids:
            if d_cid == clean_root:
                continue
            in_card = d_cid in c_kids
            in_cs = d_cid in cs_kids

            if d_cid in source_by_cid:
                existing_src = source_by_cid[d_cid]
                if (existing_src == "shift_card" and in_cs) or (existing_src == "conversation_service" and in_card):
                    source_by_cid[d_cid] = "both"
                continue
            if d_cid in visited:
                continue

            # Do not adopt children whose active card points to a parent outside this subtree.
            card_p = card_parent_by_cid.get(d_cid)
            if card_p and card_p not in card_subtree and card_p not in visited:
                continue

            card = cards_map.get(d_cid) if isinstance(cards_map.get(d_cid), dict) else {}
            conv = cs_conv_by_cid.get(d_cid) if isinstance(cs_conv_by_cid.get(d_cid), dict) else {}
            ann = conv.get("annotations") if isinstance(conv.get("annotations"), dict) else {}
            meta = conv.get("metadata") if isinstance(conv.get("metadata"), dict) else {}
            state = conv.get("state") if isinstance(conv.get("state"), dict) else {}

            title = str(ann.get("title") or conv.get("title") or card.get("title") or "").strip()
            tags: list[str] = []
            seen_tags: set[str] = set()
            for raw_tags in (ann.get("tags"), conv.get("tags"), card.get("tags")):
                if isinstance(raw_tags, list):
                    for t in raw_tags:
                        t_str = str(t or "").strip()
                        if t_str and t_str not in seen_tags:
                            seen_tags.add(t_str)
                            tags.append(t_str)

            level = _infer_level(card, tags, title)
            if level == "l0":
                continue

            run_state = str(
                conv.get("runState")
                or conv.get("run_state")
                or state.get("runState")
                or state.get("run_state")
                or meta.get("runState")
                or meta.get("run_state")
                or ""
            ).strip().upper()
            if not cascade_active and run_state in _RUNNING_STATES and not _has_verified_done_sentinel(card, title):
                continue

            visited.add(d_cid)
            queue.append(d_cid)
            source_by_cid[d_cid] = "both" if (in_card and in_cs) else ("shift_card" if in_card else "conversation_service")
            parent_by_cid[d_cid] = p_cid
            order.append(d_cid)

    results: list[dict[str, Any]] = []
    for d_cid in order:
        if d_cid in excludes:
            continue
        card = cards_map.get(d_cid) if isinstance(cards_map.get(d_cid), dict) else {}
        conv = cs_conv_by_cid.get(d_cid) if isinstance(cs_conv_by_cid.get(d_cid), dict) else {}
        ann = conv.get("annotations") if isinstance(conv.get("annotations"), dict) else {}
        if bool(ann.get("archived")) or bool(conv.get("archived")):
            continue
        title = str(ann.get("title") or conv.get("title") or card.get("title") or "").strip()
        tags = []
        seen_tags = set()
        for raw_tags in (ann.get("tags"), conv.get("tags"), card.get("tags")):
            if isinstance(raw_tags, list):
                for t in raw_tags:
                    t_str = str(t or "").strip()
                    if t_str and t_str not in seen_tags:
                        seen_tags.add(t_str)
                        tags.append(t_str)
        level = _infer_level(card, tags, title)
        results.append({
            "conversation_id": d_cid,
            "parent_cid": parent_by_cid[d_cid],
            "source": source_by_cid[d_cid],
            "title": title,
            "tags": tags,
            "level": level,
        })
    return results
