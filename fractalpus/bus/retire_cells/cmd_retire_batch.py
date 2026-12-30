"""Batch and --all-completed execution lanes for ``fractalpus bus retire``."""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
from typing import Any, Callable, Sequence

from fractalpus.bus.retire_cells.batch import execute_batch_retire
from fractalpus.bus.retire_cells.cards import _archive_retired_card_files, _merge_active_shift_cards_map
from fractalpus.bus.retire_cells.common import _log_degraded_hook, _should_skip_auto_reap
from fractalpus.bus.retire_cells.targets import _extract_confirmed_retired_cids, _order_batch_cids_bottom_up


def _run_parallel_or_serial_lanes(
    ob: Any,
    targets: Sequence[tuple[str, str]],
    retire_fn: Callable[[str], dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Run per-lane retire calls in parallel when available, else serially."""
    lanes: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    retired_cids: list[str] = []
    if not targets:
        return lanes, errors, retired_cids

    sel_cids = [lane_cid for _, lane_cid in targets]
    slot_by_cid = {lane_cid: slot_name for slot_name, lane_cid in targets}

    if ob.parallel_retire_tree is not None and len(sel_cids) > 1:
        rpc_results = ob.parallel_retire_tree(
            sel_cids,
            retire_fn,
            max_workers=max(1, min(len(sel_cids), max(1, (os.cpu_count() or 1) * 2))),
            timeout_s=30.0,
            retries=1,
            retry_backoff_s=0.5,
        )
        for r in rpc_results:
            l_cid, l_slot = r.item, slot_by_cid.get(r.item, "")
            if r.ok and isinstance(r.value, dict):
                lanes.append({"slot": l_slot, "conversation_id": l_cid, "result": r.value})
                retired_cids.append(l_cid)
                if r.value.get("descendant_errors"):
                    errors.append({"slot": l_slot, "conversation_id": l_cid, "descendant_errors": r.value["descendant_errors"]})
            else:
                errors.append({"slot": l_slot, "conversation_id": l_cid, "error": str(r.error or "retire_failed")})
    else:
        for slot_name, lane_cid in targets:
            try:
                res = retire_fn(lane_cid)
                lanes.append({"slot": slot_name, "conversation_id": lane_cid, "result": res})
                retired_cids.append(lane_cid)
                if res.get("descendant_errors"):
                    errors.append({"slot": slot_name, "conversation_id": lane_cid, "descendant_errors": res["descendant_errors"]})
            except Exception as exc:
                errors.append({"slot": slot_name, "conversation_id": lane_cid, "error": str(exc)})
    return lanes, errors, retired_cids


def _archive_and_reap_lanes(
    *, ob: Any, args: argparse.Namespace, lanes: Sequence[dict[str, Any]], post_retire: Any,
    resolved_shifts_dir: pathlib.Path, resolved_repo: pathlib.Path, retire_ops_dir: pathlib.Path,
    shifts_dir_arg: str, archive_flag: bool, dry_run_flag: bool,
) -> None:
    """Archive confirmed retired shift cards and run best-effort orphan reaping."""
    if not dry_run_flag and archive_flag and lanes:
        archive_cids: list[str] = []
        for lane in lanes:
            if not isinstance(lane, dict):
                continue
            lane_cid = str(lane.get("conversation_id") or "").strip()
            for c in _extract_confirmed_retired_cids(lane_cid, lane.get("result")):
                if c not in archive_cids:
                    archive_cids.append(c)
        if archive_cids:
            archived_cards = _archive_retired_card_files(
                resolved_shifts_dir, archive_cids, ops_dir=retire_ops_dir, cascade=False,
            )
            if isinstance(post_retire, dict) and archived_cards:
                post_retire["archived_cards"] = archived_cards
    if not dry_run_flag and archive_flag and not _should_skip_auto_reap(args):
        try:
            ob._best_effort_reap_orphans(shifts_dir=shifts_dir_arg, repo_root=str(resolved_repo or ""), dry_run=False)
        except Exception as exc:
            _log_degraded_hook("auto_reap_orphans", exc, ops_dir=retire_ops_dir)


def _run_batch_mode(
    *, ob: Any, args: argparse.Namespace, batch_cids: list[str], manifest_arg: str,
    shifts_dir_arg: str, resolved_repo: pathlib.Path, retire_ops_dir: pathlib.Path,
    resolved_shifts_dir: pathlib.Path, wave_id_arg: str | None, archive_flag: bool,
    recursive_flag: bool, dry_run_flag: bool, exclude_cids_arg: list[str],
    call_retire_tree: Callable[..., dict[str, Any]], retire_one_cid: Callable[[str], dict[str, Any]],
    run_post_retire_hooks_fn: Callable[..., dict[str, Any]],
) -> int:
    """Execute ``cmd_retire`` in batch CID mode."""
    res_id_arg = str(getattr(args, "budget_reservation_id", "") or "").strip()
    if res_id_arg and len(batch_cids) > 1:
        print(
            json.dumps({
                "error": "--budget-reservation-id cannot be combined with multiple batch conversation IDs; retire individually or omit it.",
                "conflicting_flags": ["--budget-reservation-id", "--cids"],
            }),
            file=sys.stderr, flush=True,
        )
        return 2

    ordered_batch_cids = list(batch_cids)
    if recursive_flag and len(ordered_batch_cids) > 1:
        try:
            cards_for_order = _merge_active_shift_cards_map(
                resolved_shifts_dir, ob._load_shift_cards_map(resolved_shifts_dir, repo_root=resolved_repo),
            )
        except Exception:
            cards_for_order = _merge_active_shift_cards_map(resolved_shifts_dir)
        ordered_batch_cids = _order_batch_cids_bottom_up(ordered_batch_cids, cards_for_order)

    def _retire_batch_cid(target_cid: str) -> dict[str, Any]:
        if recursive_flag and len(ordered_batch_cids) > 1:
            sibling_excludes = list(dict.fromkeys([*exclude_cids_arg, *(c for c in ordered_batch_cids if c != target_cid)]))
            return call_retire_tree(target_cid, manifest_path_val=manifest_arg, exclude_cids_override=sibling_excludes)
        return retire_one_cid(target_cid)

    skip_reap = _should_skip_auto_reap(args)
    skip_wt_cleanup = bool(getattr(args, "no_worktree_cleanup", False))

    def _batch_post_retire(succeeded_cids: list[str]) -> dict[str, Any]:
        return run_post_retire_hooks_fn(
            repo_root=resolved_repo, ops_dir=retire_ops_dir, wave_id=wave_id_arg,
            retired_cids=succeeded_cids, dry_run=dry_run_flag,
            context={
                "mode": "batch_cids", "manifest": manifest_arg or None, "shifts_dir": shifts_dir_arg,
                "reservation_id": res_id_arg if len(ordered_batch_cids) == 1 else "",
                "rollback_budget": bool(getattr(args, "rollback_budget", False)),
                "actual_usd": getattr(args, "actual_usd", None),
                "skip_worktree_cleanup": skip_wt_cleanup,
            },
        )

    def _batch_reap_orphans() -> None:
        try:
            ob._best_effort_reap_orphans(shifts_dir=shifts_dir_arg, repo_root=str(resolved_repo or ""), dry_run=False)
        except Exception as exc:
            _log_degraded_hook("auto_reap_orphans", exc, ops_dir=retire_ops_dir)

    payload, rc = execute_batch_retire(
        ordered_batch_cids, retire_one_fn=_retire_batch_cid,
        parallel_retire_fn=getattr(ob, "parallel_retire_tree", None),
        post_retire_fn=_batch_post_retire, reap_orphans_fn=_batch_reap_orphans,
        archive=archive_flag, recursive=recursive_flag, dry_run=dry_run_flag,
        skip_auto_reap=skip_reap, skip_worktree_cleanup=skip_wt_cleanup,
    )
    if not dry_run_flag and archive_flag:
        batch_archive_cids: list[str] = []
        for entry in payload.get("retired") or ():
            if not isinstance(entry, dict):
                continue
            entry_cid = str(entry.get("conversation_id") or "").strip()
            for c in _extract_confirmed_retired_cids(entry_cid, entry.get("result")):
                if c not in batch_archive_cids:
                    batch_archive_cids.append(c)
        if batch_archive_cids:
            archived_cards = _archive_retired_card_files(
                resolved_shifts_dir, batch_archive_cids, ops_dir=retire_ops_dir, cascade=False,
            )
            if isinstance(payload.get("post_retire"), dict) and archived_cards:
                payload["post_retire"]["archived_cards"] = archived_cards
    print(json.dumps(payload), flush=True)
    return rc


def _run_all_completed_mode(
    *, ob: Any, args: argparse.Namespace, manifest_arg: str, shifts_dir_arg: str,
    resolved_repo: pathlib.Path, retire_ops_dir: pathlib.Path, resolved_shifts_dir: pathlib.Path,
    wave_id_arg: str | None, archive_flag: bool, recursive_flag: bool, dry_run_flag: bool,
    retire_one_cid: Callable[[str], dict[str, Any]], run_post_retire_hooks_fn: Callable[..., dict[str, Any]],
) -> int:
    """Execute ``cmd_retire`` in ``--all-completed`` mode."""
    cards_map = _merge_active_shift_cards_map(
        resolved_shifts_dir, ob._load_shift_cards_map(resolved_shifts_dir, repo_root=resolved_repo),
    )
    manifest_cids: set[str] | None = None
    if manifest_arg:
        m_path = pathlib.Path(manifest_arg).resolve()
        try:
            raw_m = json.loads(m_path.read_text(encoding="utf-8-sig"))
            m_entries, _ = ob.org_bus_supervisor._normalize_registry_payload(raw_m)
        except Exception as exc:
            print(json.dumps({"manifest": str(m_path), "error": f"Failed to load manifest: {exc}"}), file=sys.stderr, flush=True)
            return 2
        # Strictly scope --all-completed ONLY to CIDs present in --manifest!
        manifest_cids = {
            str(e.get("conversation_id") or e.get("cid") or e.get("id") or "").strip().lower()
            for e in m_entries if isinstance(e, dict)
        }
        manifest_cids.discard("")
    selected: list[tuple[str, str]] = []
    seen_sel: set[str] = set()
    for card_cid, card in sorted(cards_map.items()):
        norm_card_cid = str(card_cid or "").strip().lower()
        if manifest_cids is not None and (not manifest_cids or norm_card_cid not in manifest_cids):
            continue
        if card.get("retired") or card.get("active") is False:
            continue
        if ob._is_card_completed(card, expected_cid=card_cid):
            seen_sel.add(card_cid)
            selected.append((str(card.get("slot") or "").strip(), card_cid))
    if dry_run_flag:
        lanes = [
            {"slot": slot_name, "conversation_id": lane_cid, "dry_run": True,
             "planned_archive": archive_flag, "planned_recursive": recursive_flag}
            for slot_name, lane_cid in selected
        ]
        errors: list[dict[str, Any]] = []
        retired_cids: list[str] = []
    else:
        lanes, errors, retired_cids = _run_parallel_or_serial_lanes(ob, selected, retire_one_cid)
    post_retire = run_post_retire_hooks_fn(
        repo_root=resolved_repo, ops_dir=retire_ops_dir, wave_id=wave_id_arg,
        retired_cids=retired_cids, dry_run=dry_run_flag,
        context={
            "mode": "all_completed", "manifest": manifest_arg or None, "shifts_dir": shifts_dir_arg,
            "rollback_budget": bool(getattr(args, "rollback_budget", False)),
            "actual_usd": getattr(args, "actual_usd", None),
            "skip_worktree_cleanup": bool(getattr(args, "no_worktree_cleanup", False)),
        },
    )
    payload = {
        "all_completed": True,
        "manifest": str(pathlib.Path(manifest_arg).resolve()) if manifest_arg else None,
        "dry_run": dry_run_flag, "selected_count": len(selected), "retired_count": len(retired_cids),
        "lanes": lanes, "errors": errors, "post_retire": post_retire,
    }
    _archive_and_reap_lanes(
        ob=ob, args=args, lanes=lanes, post_retire=post_retire,
        resolved_shifts_dir=resolved_shifts_dir, resolved_repo=resolved_repo,
        retire_ops_dir=retire_ops_dir, shifts_dir_arg=shifts_dir_arg,
        archive_flag=archive_flag, dry_run_flag=dry_run_flag,
    )
    print(json.dumps(payload), flush=True)
    return 1 if errors else 0
