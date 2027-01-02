"""Slot, manifest, single-CID, and top-level dispatch for ``fractalpus bus retire``."""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
import time
from collections.abc import Callable
from typing import Any

from fractalpus.bus.retire_cells.cards import (
    _archive_retired_card_files,
    _merge_active_shift_cards_map,
    _read_shift_card_active_or_legacy,
)
from fractalpus.bus.retire_cells.cmd_retire_batch import (
    _archive_and_reap_lanes,
    _run_all_completed_mode,
    _run_batch_mode,
    _run_parallel_or_serial_lanes,
)
from fractalpus.bus.retire_cells.common import (
    _log_degraded_hook,
    _should_skip_auto_reap,
)
from fractalpus.bus.retire_cells.post_retire import run_post_retire_hooks
from fractalpus.bus.retire_cells.targets import (
    _extract_confirmed_retired_cids,
    discover_live_descendants_for_retire,
    resolve_retire_targets,
)
from fractalpus.bus.retire_cells.transport import _slim_retire_output


def _resolve_slot_to_cid(
    *, ob: Any, slot_arg: str, manifest_arg: str,
    resolved_shifts_dir: pathlib.Path, resolved_repo: pathlib.Path,
) -> tuple[str | None, int]:
    """Resolve ``--slot`` to a unique unretired conversation ID."""
    cards_map = _merge_active_shift_cards_map(
        resolved_shifts_dir, ob._load_shift_cards_map(resolved_shifts_dir, repo_root=resolved_repo),
    )
    matching_cids: list[str] = []
    seen_cids: set[str] = set()
    for card_cid, card in cards_map.items():
        if str(card.get("slot") or "").strip() != slot_arg or ob._is_retired_card(card):
            continue
        if card_cid not in seen_cids:
            seen_cids.add(card_cid)
            matching_cids.append(card_cid)
    if manifest_arg:
        manifest_path = pathlib.Path(manifest_arg).resolve()
        try:
            raw_manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
            entries, _ = ob.org_bus_supervisor._normalize_registry_payload(raw_manifest)
        except Exception as exc:
            print(json.dumps({"manifest": str(manifest_path), "error": f"Failed to load manifest: {exc}"}), file=sys.stderr, flush=True)
            return None, 2
        for entry in entries:
            if str(entry.get("slot") or "").strip() == slot_arg and not ob._is_retired_card(entry):
                e_cid = str(entry.get("conversation_id") or entry.get("cid") or entry.get("id") or "").strip()
                if e_cid and e_cid not in seen_cids:
                    seen_cids.add(e_cid)
                    matching_cids.append(e_cid)
    if not matching_cids:
        print(json.dumps({"error": f"No unretired shift card found for --slot '{slot_arg}'."}), file=sys.stderr, flush=True)
        return None, 2
    if len(matching_cids) > 1:
        print(
            json.dumps({
                "error": f"Multiple unretired conversation IDs found for --slot '{slot_arg}'. Use --cid to disambiguate.",
                "matching_cids": sorted(matching_cids),
            }),
            file=sys.stderr, flush=True,
        )
        return None, 2
    return matching_cids[0], 0


def _run_manifest_mode(
    *, ob: Any, args: argparse.Namespace, manifest_arg: str, shifts_dir_arg: str,
    resolved_repo: pathlib.Path, retire_ops_dir: pathlib.Path, resolved_shifts_dir: pathlib.Path,
    wave_id_arg: str | None, archive_flag: bool, recursive_flag: bool, dry_run_flag: bool,
    call_retire_tree: Callable[..., dict[str, Any]], run_post_retire_hooks_fn: Callable[..., dict[str, Any]],
) -> int:
    """Execute ``cmd_retire`` in ``--manifest`` mode."""
    manifest_path = pathlib.Path(manifest_arg).resolve()
    try:
        raw_manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
        entries, _ = ob.org_bus_supervisor._normalize_registry_payload(raw_manifest)
    except Exception as exc:
        print(json.dumps({"manifest": str(manifest_path), "error": f"Failed to load manifest: {exc}"}), file=sys.stderr, flush=True)
        return 2

    manifest_targets = [
        (str(entry.get("slot") or "").strip(), str(entry.get("conversation_id") or entry.get("cid") or entry.get("id") or "").strip())
        for entry in entries
    ]
    manifest_targets = [(slot, lc) for slot, lc in manifest_targets if lc]

    if dry_run_flag:
        lanes = [
            {"slot": slot, "conversation_id": lane_cid, "dry_run": True,
             "planned_archive": archive_flag, "planned_recursive": recursive_flag}
            for slot, lane_cid in manifest_targets
        ]
        errors: list[dict[str, Any]] = []
        retired_cids: list[str] = []
    else:
        def _retire_manifest_cid(target_cid: str) -> dict[str, Any]:
            return call_retire_tree(target_cid, manifest_path_val=str(manifest_path))

        lanes, errors, retired_cids = _run_parallel_or_serial_lanes(ob, manifest_targets, _retire_manifest_cid)

    post_retire = run_post_retire_hooks_fn(
        repo_root=resolved_repo, ops_dir=retire_ops_dir, wave_id=wave_id_arg,
        retired_cids=retired_cids, dry_run=dry_run_flag,
        context={
            "mode": "manifest", "manifest": str(manifest_path), "shifts_dir": shifts_dir_arg,
            "rollback_budget": bool(getattr(args, "rollback_budget", False)),
            "actual_usd": getattr(args, "actual_usd", None),
            "skip_worktree_cleanup": bool(getattr(args, "no_worktree_cleanup", False)),
        },
    )
    payload = {
        "manifest": str(manifest_path), "dry_run": dry_run_flag, "lanes": lanes,
        "retired_count": len(retired_cids), "errors": errors, "post_retire": post_retire,
    }
    _archive_and_reap_lanes(
        ob=ob, args=args, lanes=lanes, post_retire=post_retire,
        resolved_shifts_dir=resolved_shifts_dir, resolved_repo=resolved_repo,
        retire_ops_dir=retire_ops_dir, shifts_dir_arg=shifts_dir_arg,
        archive_flag=archive_flag, dry_run_flag=dry_run_flag,
    )
    print(json.dumps(payload), flush=True)
    return 1 if errors else 0


def _run_single_cid_mode(
    *, ob: Any, args: argparse.Namespace, cid_arg: str, slot_arg: str, manifest_arg: str,
    shifts_dir_arg: str, repo_root_arg: str, resolved_repo: pathlib.Path,
    resolved_shifts_dir: pathlib.Path, wave_id_arg: str | None, archive_flag: bool,
    recursive_flag: bool, dry_run_flag: bool,
    call_retire_tree: Callable[..., dict[str, Any]], run_post_retire_hooks_fn: Callable[..., dict[str, Any]],
) -> int:
    """Execute ``cmd_retire`` in single conversation ID mode."""
    t_total_start = time.perf_counter()
    phase_timings_ms: dict[str, float] = {}
    if dry_run_flag:
        phase_timings_ms["total_ms"] = round((time.perf_counter() - t_total_start) * 1000.0, 2)
        print(
            json.dumps({
                "conversation_id": cid_arg, "dry_run": True,
                "planned_archive": archive_flag, "planned_recursive": recursive_flag,
                "phase_timings_ms": phase_timings_ms,
            }),
            flush=True,
        )
        return 0

    t0 = time.perf_counter()
    result = call_retire_tree(cid_arg, manifest_path_val=manifest_arg)
    phase_timings_ms["retire_tree_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)

    t0 = time.perf_counter()
    ops_dir_arg = str(getattr(args, "ops_dir", "") or "").strip() or None
    res_id = str(getattr(args, "budget_reservation_id", "") or "").strip()
    retired_card = _read_shift_card_active_or_legacy(resolved_shifts_dir, cid_arg)
    if not retired_card and any(
        "_load_shift_cards_map" in getattr(cls, "__dict__", {}) for cls in type(ob).__mro__
    ) or (not retired_card and "_load_shift_cards_map" in getattr(ob, "__dict__", {})):
        try:
            cards = _merge_active_shift_cards_map(
                resolved_shifts_dir, ob._load_shift_cards_map(resolved_shifts_dir)
            )
            retired_card = ob._safe_dict(cards.get(cid_arg))
        except Exception:
            retired_card = _read_shift_card_active_or_legacy(resolved_shifts_dir, cid_arg)
    if not res_id:
        res_id = str(retired_card.get("budget_reservation_id") or "").strip()
    retire_ops_dir = (
        pathlib.Path(ops_dir_arg) if ops_dir_arg
        else ((pathlib.Path(repo_root_arg) / ".ops") if repo_root_arg else (pathlib.Path.cwd() / ".ops"))
    )
    rollback_flag = bool(getattr(args, "rollback_budget", False))
    actual_usd_arg = getattr(args, "actual_usd", None)
    delegation_mode = str(
        retired_card.get("delegation_mode") or retired_card.get("chosen_arm")
        or retired_card.get("selection_chosen_role") or retired_card.get("composable_role")
        or retired_card.get("role") or "unknown"
    ).strip() or "unknown"
    phase_timings_ms["load_card_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)

    t0 = time.perf_counter()
    bridge = ob._make_stigmergic_bridge(retire_ops_dir, use_jev=not bool(getattr(args, "no_jev", False)))
    if bridge is not None:
        try:
            bridge.post_retire_settle(
                {"conversation_id": cid_arg, "reservation_id": res_id},
                delegation_mode, passed=not rollback_flag, task_key=cid_arg or None,
            )
        except BaseException as exc:
            if ob._is_budget_or_leakage_error(exc):
                raise
            print(f"[stigmergic-bridge] warn: post_retire_settle failed ({exc})", file=sys.stderr, flush=True)
    phase_timings_ms["bridge_settle_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)

    confirmed_cids = _extract_confirmed_retired_cids(cid_arg, result)
    t0 = time.perf_counter()
    post_retire_res = run_post_retire_hooks_fn(
        repo_root=resolved_repo, ops_dir=retire_ops_dir, wave_id=wave_id_arg,
        retired_cids=confirmed_cids, slot=slot_arg, dry_run=dry_run_flag,
        context={
            "mode": "single_cid", "reservation_id": res_id, "actual_usd": actual_usd_arg,
            "rollback_budget": rollback_flag, "shifts_dir": shifts_dir_arg, "role": delegation_mode,
            "retired_card": retired_card, "skip_worktree_cleanup": bool(getattr(args, "no_worktree_cleanup", False)),
        },
    )
    phase_timings_ms["post_retire_hooks_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
    if isinstance(result, dict):
        result["post_retire"] = post_retire_res

    t0 = time.perf_counter()
    if not dry_run_flag and archive_flag is not False:
        archived_cards = _archive_retired_card_files(
            resolved_shifts_dir, confirmed_cids, ops_dir=retire_ops_dir, cascade=False,
        )
        if isinstance(post_retire_res, dict) and archived_cards:
            post_retire_res["archived_cards"] = archived_cards
    phase_timings_ms["archive_cards_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)

    t0 = time.perf_counter()
    if not dry_run_flag and archive_flag is not False and not _should_skip_auto_reap(args):
        try:
            ob._best_effort_reap_orphans(shifts_dir=shifts_dir_arg, repo_root=str(resolved_repo or ""), dry_run=dry_run_flag)
        except Exception as exc:
            _log_degraded_hook("auto_reap_orphans", exc, ops_dir=retire_ops_dir)
    phase_timings_ms["reap_orphans_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
    phase_timings_ms["total_ms"] = round((time.perf_counter() - t_total_start) * 1000.0, 2)

    if isinstance(result, dict):
        result["phase_timings_ms"] = phase_timings_ms
    out_payload = result if bool(getattr(args, "verbose", False)) else _slim_retire_output(result)
    if isinstance(out_payload, dict):
        out_payload["phase_timings_ms"] = phase_timings_ms
    print(json.dumps(out_payload), flush=True)
    custody_failed = (
        isinstance(post_retire_res, dict)
        and isinstance(post_retire_res.get("backlog_custody_transfer"), dict)
        and post_retire_res["backlog_custody_transfer"].get("ok") is False
    )
    return 1 if (result.get("descendant_errors") or custody_failed) else 0


def run_cmd_retire(
    args: argparse.Namespace,
    *,
    resolve_org_bus_fn: Any = None,
    run_post_retire_hooks_fn: Any = None,
) -> int:
    """Dispatch ``fractalpus bus retire`` across batch, all-completed, slot, manifest, and single-CID modes."""
    if resolve_org_bus_fn is None:
        from fractalpus.bus import resolve_org_bus

        ob = resolve_org_bus()
    else:
        ob = resolve_org_bus_fn()
    post_retire_hooks = run_post_retire_hooks_fn if run_post_retire_hooks_fn is not None else run_post_retire_hooks

    target = resolve_retire_targets(args)
    if not target.get("ok"):
        err_payload: dict[str, Any] = {"error": target["error"]}
        if target.get("conflicting_flags"):
            err_payload["conflicting_flags"] = target["conflicting_flags"]
        print(json.dumps(err_payload), file=sys.stderr, flush=True)
        return 2

    mode = target["mode"]
    cid_arg = str(target.get("conversation_id") or "").strip() if mode == "single" else ""
    batch_cids: list[str] = list(target.get("cids") or []) if mode == "batch" else []
    manifest_arg = str(getattr(args, "manifest", "") or "").strip()
    slot_arg = str(getattr(args, "slot", "") or "").strip()
    if cid_arg:
        ob._warn_non_uuid_cid(cid_arg, context="cmd_retire")
    for b_cid in batch_cids:
        ob._warn_non_uuid_cid(b_cid, context="cmd_retire")

    shifts_dir_arg = str(getattr(args, "shifts_dir", "") or "")
    repo_root_arg = str(getattr(args, "repo_root", "") or "")
    archive_flag = bool(getattr(args, "archive", True))
    raw_recursive = getattr(args, "recursive", None)
    recursive_flag = True if raw_recursive is None else bool(raw_recursive)
    cascade_active_flag = bool(getattr(args, "cascade_active", False))
    exclude_cids_arg = [str(c).strip() for c in (getattr(args, "exclude_cid", None) or []) if str(c).strip()]
    prefix_arg = args.prefix or "[SHIFT-ENDED]"
    dry_run_flag = bool(getattr(args, "dry_run", False))

    resolved_repo = pathlib.Path(repo_root_arg) if repo_root_arg else pathlib.Path.cwd()
    ops_dir_arg = str(getattr(args, "ops_dir", "") or "").strip() or None
    retire_ops_dir = pathlib.Path(ops_dir_arg) if ops_dir_arg else (resolved_repo / ".ops")
    wave_id_arg = str(getattr(args, "wave_id", "") or "").strip() or None
    resolved_shifts_dir = ob.pcp_engine.resolve_shifts_dir(ws_root=resolved_repo, explicit_shifts_dir=shifts_dir_arg or None)

    def _call_retire_tree(target_cid: str, *, manifest_path_val: str = "", exclude_cids_override: list[str] | None = None) -> dict[str, Any]:
        eff_excludes = exclude_cids_arg if exclude_cids_override is None else exclude_cids_override
        try:
            res = ob.retire_conversation_tree(
                target_cid, archive=archive_flag, recursive=recursive_flag, prefix=prefix_arg,
                shifts_dir=shifts_dir_arg, repo_root=repo_root_arg, manifest_path=manifest_path_val,
                cascade_active=cascade_active_flag, exclude_cids=eff_excludes,
            )
        except TypeError:
            res = ob.retire_conversation_tree(
                target_cid, archive=archive_flag, recursive=recursive_flag, prefix=prefix_arg,
                shifts_dir=shifts_dir_arg, repo_root=repo_root_arg, manifest_path=manifest_path_val,
            )
        if isinstance(res, dict) and recursive_flag and archive_flag and not dry_run_flag:
            already_confirmed = set(_extract_confirmed_retired_cids(target_cid, res))
            skip_set = already_confirmed | set(eff_excludes)
            base_cards: dict[str, Any] = {}
            try:
                loaded = ob._load_shift_cards_map(resolved_shifts_dir, repo_root=resolved_repo)
                if isinstance(loaded, dict):
                    base_cards = loaded
            except Exception:
                base_cards = {}
            call_cs_fn = getattr(ob, "call_cs", None)
            missed = discover_live_descendants_for_retire(
                target_cid,
                shifts_dir=resolved_shifts_dir,
                base_cards_map=base_cards,
                call_cs_fn=call_cs_fn,
                exclude_cids=skip_set,
                cascade_active=cascade_active_flag,
            )
            for desc in missed:
                d_cid = desc["conversation_id"]
                ann: dict[str, Any] = {"pinned": False, "archived": True}
                d_title = str(desc.get("title") or "").strip()
                if d_title:
                    ann["title"] = d_title if d_title.startswith(prefix_arg) else f"{prefix_arg} {d_title}"
                d_tags = desc.get("tags")
                if isinstance(d_tags, list) and d_tags:
                    ann["tags"] = d_tags
                try:
                    if callable(call_cs_fn):
                        call_cs_fn("UpdateConversation", {"conversationId": d_cid, "annotations": ann})
                    res.setdefault("retired_descendants", []).append(
                        {"conversation_id": d_cid, "archived": True, "source": desc["source"]},
                    )
                except Exception as exc:
                    res.setdefault("descendant_errors", []).append(
                        {"conversation_id": d_cid, "error": str(exc)},
                    )
        return res

    def _retire_one_cid(target_cid: str) -> dict[str, Any]:
        return _call_retire_tree(target_cid, manifest_path_val=manifest_arg)

    if mode == "batch":
        return _run_batch_mode(
            ob=ob, args=args, batch_cids=batch_cids, manifest_arg=manifest_arg,
            shifts_dir_arg=shifts_dir_arg, resolved_repo=resolved_repo, retire_ops_dir=retire_ops_dir,
            resolved_shifts_dir=resolved_shifts_dir, wave_id_arg=wave_id_arg, archive_flag=archive_flag,
            recursive_flag=recursive_flag, dry_run_flag=dry_run_flag, exclude_cids_arg=exclude_cids_arg,
            call_retire_tree=_call_retire_tree, retire_one_cid=_retire_one_cid,
            run_post_retire_hooks_fn=post_retire_hooks,
        )
    if mode == "all_completed" and not cid_arg:
        return _run_all_completed_mode(
            ob=ob, args=args, manifest_arg=manifest_arg, shifts_dir_arg=shifts_dir_arg,
            resolved_repo=resolved_repo, retire_ops_dir=retire_ops_dir, resolved_shifts_dir=resolved_shifts_dir,
            wave_id_arg=wave_id_arg, archive_flag=archive_flag, recursive_flag=recursive_flag,
            dry_run_flag=dry_run_flag, retire_one_cid=_retire_one_cid, run_post_retire_hooks_fn=post_retire_hooks,
        )
    if slot_arg and not cid_arg:
        resolved_cid, slot_rc = _resolve_slot_to_cid(
            ob=ob, slot_arg=slot_arg, manifest_arg=manifest_arg,
            resolved_shifts_dir=resolved_shifts_dir, resolved_repo=resolved_repo,
        )
        if slot_rc != 0 or not resolved_cid:
            return slot_rc
        cid_arg = resolved_cid
    if manifest_arg and not cid_arg:
        return _run_manifest_mode(
            ob=ob, args=args, manifest_arg=manifest_arg, shifts_dir_arg=shifts_dir_arg,
            resolved_repo=resolved_repo, retire_ops_dir=retire_ops_dir, resolved_shifts_dir=resolved_shifts_dir,
            wave_id_arg=wave_id_arg, archive_flag=archive_flag, recursive_flag=recursive_flag,
            dry_run_flag=dry_run_flag, call_retire_tree=_call_retire_tree, run_post_retire_hooks_fn=post_retire_hooks,
        )
    return _run_single_cid_mode(
        ob=ob, args=args, cid_arg=cid_arg, slot_arg=slot_arg, manifest_arg=manifest_arg,
        shifts_dir_arg=shifts_dir_arg, repo_root_arg=repo_root_arg, resolved_repo=resolved_repo,
        resolved_shifts_dir=resolved_shifts_dir, wave_id_arg=wave_id_arg, archive_flag=archive_flag,
        recursive_flag=recursive_flag, dry_run_flag=dry_run_flag,
        call_retire_tree=_call_retire_tree, run_post_retire_hooks_fn=post_retire_hooks,
    )
