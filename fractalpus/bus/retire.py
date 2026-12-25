"""Cellular registration and implementations for retire, rotate, and wave-close commands."""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
from typing import Any

from fractalpus.bus import register_bus_command, resolve_org_bus


def _run_post_retire_hooks(
    *,
    repo_root: pathlib.Path,
    ops_dir: pathlib.Path | None = None,
    wave_id: str | None = None,
    retired_cids: list[str] | None = None,
    slot: str = "",
    dry_run: bool = False,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Shared Trigger B post-retire hook called across ALL cmd_retire execution paths.

    Fail-open: never breaks retirement if .ops/ is absent or a hook fails.
    Owns BudgetLedger settlement (Fix D3), TierOutcomeLedgerEntryV1 emission,
    and RoleOutcomeEventV1 recording across single, --manifest, and --all-completed modes.
    """
    ob = resolve_org_bus()
    if dry_run:
        return {"ok": True, "skipped": "dry_run"}
    target_ops = ops_dir if ops_dir is not None else (repo_root / ".ops")
    ctx = dict(context or {})
    cids = [str(c).strip() for c in (retired_cids or ()) if str(c).strip()]
    rollback_flag = bool(ctx.get("rollback_budget", False))
    actual_usd_arg = ctx.get("actual_usd", None)
    passed_flag = not rollback_flag
    explicit_res_id = str(ctx.get("reservation_id") or "").strip()
    shifts_dir_hint: pathlib.Path | None = None
    raw_sdir = str(ctx.get("shifts_dir") or "").strip()
    if raw_sdir:
        shifts_dir_hint = pathlib.Path(raw_sdir)

    result: dict[str, Any] = {
        "ok": True,
        "ops_dir": str(target_ops),
        "wave_id": wave_id,
        "retired_count": len(cids),
        "slot": slot,
        "budget_settled": [],
        "tier_outcomes_emitted": 0,
        "role_outcomes_emitted": 0,
    }

    if target_ops.exists() and ob._rsi_on_retire_closeout is not None:
        try:
            result["rsi"] = ob._rsi_on_retire_closeout(
                repo_root=repo_root,
                ops_dir=target_ops,
                wave_id=wave_id,
            )
        except Exception as exc:
            result["ok"] = False
            result["rsi_error"] = f"{type(exc).__name__}: {exc}"

    budget_ledger = None
    if target_ops.exists():
        try:
            budget_ledger = ob.get_budget_ledger(target_ops)
        except Exception:
            budget_ledger = None
    settled_ids: list[str] = []
    seen_res_ids: set[str] = set()
    try:
        for cid in cids:
            card = ob._resolve_retire_card_metadata(cid, shifts_dir=shifts_dir_hint, repo_root=repo_root)
            res_id = str(card.get("budget_reservation_id") or "").strip()
            if not res_id and len(cids) == 1 and explicit_res_id:
                res_id = explicit_res_id
            if budget_ledger is not None and res_id and res_id not in seen_res_ids:
                seen_res_ids.add(res_id)
                try:
                    ob.budget_finalize_launch(
                        budget_ledger,
                        res_id,
                        ok=passed_flag,
                        actual_usd=actual_usd_arg,
                        reason="retired" if rollback_flag else "",
                    )
                    settled_ids.append(res_id)
                except Exception:
                    pass
            role_val = str(card.get("composable_role") or card.get("role") or ctx.get("role") or "coordinator").strip()
            level_val = str(card.get("level") or ctx.get("level") or "L2").strip()
            model_val = str(card.get("model") or card.get("effective_model_arg") or ctx.get("model") or "").strip()
            gear_val = str(card.get("active_gear") or ctx.get("active_gear") or "cruise").strip()
            usd_val = float(actual_usd_arg) if (actual_usd_arg is not None and len(cids) == 1) else 0.0
            toe = ob._emit_retire_tier_outcome(
                ops_dir=target_ops,
                conversation_id=cid,
                budget_reservation_id=res_id,
                receipt_id=str(card.get("routing_receipt_id") or ""),
                model=model_val,
                level=level_val,
                role=role_val,
                active_gear=gear_val,
                passed=passed_flag,
                actual_usd=usd_val,
            )
            if toe is not None:
                result["tier_outcomes_emitted"] += 1
            if ob._record_role_outcome_event(
                ops_dir=target_ops,
                conversation_id=cid,
                role_id=role_val,
                task_family=str(card.get("task_family") or wave_id or "general"),
                outcome_link_id=str(card.get("outcome_link_id") or ""),
                receipt_id=str(card.get("selection_receipt_id") or ""),
                prompt_sha256=str(card.get("prompt_sha256") or ""),
                verified_pass=passed_flag,
                first_pass_merge=passed_flag,
                ci_passed=passed_flag,
                independent_verifier_passed=passed_flag,
                token_cost_usd=usd_val,
            ):
                result["role_outcomes_emitted"] += 1
        if budget_ledger is not None:
            if explicit_res_id and explicit_res_id not in seen_res_ids and not cids:
                try:
                    ob.budget_finalize_launch(
                        budget_ledger,
                        explicit_res_id,
                        ok=passed_flag,
                        actual_usd=actual_usd_arg,
                        reason="retired" if rollback_flag else "",
                    )
                    settled_ids.append(explicit_res_id)
                except Exception:
                    pass
            try:
                budget_ledger.reap_expired()
            except Exception:
                pass
    finally:
        if budget_ledger is not None:
            try:
                budget_ledger.close()
            except Exception:
                pass
    result["budget_settled"] = settled_ids
    return result


def cmd_rotate(args: argparse.Namespace) -> int:
    ob = resolve_org_bus()
    try:
        result = ob.org_bus_supervisor.rotate_conversation(
            args.from_cid,
            args.handoff_dir,
            args.trigger,
            new_cid=str(getattr(args, "new_cid", "") or "").strip(),
            exclude_cids=list(getattr(args, "exclude_cid", None) or []),
            archive=bool(getattr(args, "archive", True)),
            recursive=bool(getattr(args, "recursive", True)),
            prefix=str(getattr(args, "prefix", "[SHIFT-ENDED]") or "[SHIFT-ENDED]"),
            shifts_dir=str(getattr(args, "shifts_dir", "") or ""),
            repo_root=str(getattr(args, "repo_root", "") or ""),
            manifest_path=str(getattr(args, "manifest", "") or ""),
            registry_json=str(getattr(args, "registry_json", "") or ""),
            dry_run=bool(getattr(args, "dry_run", False)),
            call_cs_fn=ob.call_cs,
            resolve_shifts_dir_fn=ob._resolve_shifts_dir_for_manifest,
            atomic_write_json_fn=ob._atomic_write_json,
        )
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr, flush=True)
        return 2
    print(json.dumps(result, indent=2), flush=True)
    return 0 if result.get("ok", False) else 1


def cmd_retire(args: argparse.Namespace) -> int:
    ob = resolve_org_bus()
    cid_arg = str(getattr(args, "conversation_id", "") or "").strip()
    manifest_arg = str(getattr(args, "manifest", "") or "").strip()
    slot_arg = str(getattr(args, "slot", "") or "").strip()
    all_completed_flag = bool(getattr(args, "all_completed", False))
    if cid_arg:
        ob._warn_non_uuid_cid(cid_arg, context="cmd_retire")
    active_selectors = [
        name
        for name, present in (
            ("--conversation-id/--cid", bool(cid_arg)),
            ("--slot", bool(slot_arg)),
            ("--all-completed", all_completed_flag),
        )
        if present
    ]
    if len(active_selectors) > 1:
        print(
            json.dumps({
                "error": f"Conflicting target selectors: {', '.join(active_selectors)} cannot be combined.",
                "conflicting_flags": active_selectors,
            }),
            file=sys.stderr,
            flush=True,
        )
        return 2
    if not cid_arg and not manifest_arg and not slot_arg and not all_completed_flag:
        print(
            json.dumps({"error": "Provide --conversation-id/--cid, --slot, --manifest, or --all-completed."}),
            file=sys.stderr,
            flush=True,
        )
        return 2

    shifts_dir_arg = str(getattr(args, "shifts_dir", "") or "")
    repo_root_arg = str(getattr(args, "repo_root", "") or "")
    archive_flag = bool(getattr(args, "archive", True))
    raw_recursive = getattr(args, "recursive", None)
    recursive_flag = True if raw_recursive is None else bool(raw_recursive)
    prefix_arg = args.prefix or "[SHIFT-ENDED]"
    dry_run_flag = bool(getattr(args, "dry_run", False))

    resolved_repo = pathlib.Path(repo_root_arg) if repo_root_arg else pathlib.Path.cwd()
    ops_dir_arg = str(getattr(args, "ops_dir", "") or "").strip() or None
    retire_ops_dir = (
        pathlib.Path(ops_dir_arg)
        if ops_dir_arg
        else (resolved_repo / ".ops")
    )
    wave_id_arg = str(getattr(args, "wave_id", "") or "").strip() or None
    resolved_shifts_dir = ob.pcp_engine.resolve_shifts_dir(
        ws_root=resolved_repo,
        explicit_shifts_dir=shifts_dir_arg or None,
    )

    def _retire_one_cid(target_cid: str) -> dict[str, Any]:
        return ob.retire_conversation_tree(
            target_cid,
            archive=archive_flag,
            recursive=recursive_flag,
            prefix=prefix_arg,
            shifts_dir=shifts_dir_arg,
            repo_root=repo_root_arg,
            manifest_path=manifest_arg,
        )

    if all_completed_flag and not cid_arg:
        cards_map = ob._load_shift_cards_map(resolved_shifts_dir, repo_root=resolved_repo)
        manifest_cids: set[str] | None = None
        if manifest_arg:
            m_path = pathlib.Path(manifest_arg).resolve()
            try:
                raw_m = json.loads(m_path.read_text(encoding="utf-8-sig"))
                m_entries, _ = ob.org_bus_supervisor._normalize_registry_payload(raw_m)
            except Exception as exc:
                print(
                    json.dumps({"manifest": str(m_path), "error": f"Failed to load manifest: {exc}"}),
                    file=sys.stderr,
                    flush=True,
                )
                return 2
            # Strictly scope --all-completed ONLY to CIDs present in --manifest!
            manifest_cids = {
                str(e.get("conversation_id") or e.get("cid") or e.get("id") or "").strip().lower()
                for e in m_entries
                if isinstance(e, dict)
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
        lanes: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        retired_cids: list[str] = []
        if dry_run_flag:
            for slot_name, lane_cid in selected:
                lanes.append(
                    {
                        "slot": slot_name,
                        "conversation_id": lane_cid,
                        "dry_run": True,
                        "planned_archive": archive_flag,
                        "planned_recursive": recursive_flag,
                    }
                )
        elif selected:
            sel_cids = [lane_cid for _, lane_cid in selected]
            slot_by_cid = {lane_cid: slot_name for slot_name, lane_cid in selected}
            if ob.parallel_retire_tree is not None and len(sel_cids) > 1:
                rpc_results = ob.parallel_retire_tree(
                    sel_cids,
                    _retire_one_cid,
                    max_workers=8,
                    timeout_s=30.0,
                    retries=1,
                    retry_backoff_s=0.5,
                )
                for r in rpc_results:
                    l_cid = r.item
                    l_slot = slot_by_cid.get(l_cid, "")
                    if r.ok and isinstance(r.value, dict):
                        lanes.append({"slot": l_slot, "conversation_id": l_cid, "result": r.value})
                        retired_cids.append(l_cid)
                        if r.value.get("descendant_errors"):
                            errors.append({"slot": l_slot, "conversation_id": l_cid, "descendant_errors": r.value["descendant_errors"]})
                    else:
                        errors.append({"slot": l_slot, "conversation_id": l_cid, "error": str(r.error or "retire_failed")})
            else:
                for slot_name, lane_cid in selected:
                    try:
                        res = _retire_one_cid(lane_cid)
                        lanes.append({"slot": slot_name, "conversation_id": lane_cid, "result": res})
                        retired_cids.append(lane_cid)
                        if res.get("descendant_errors"):
                            errors.append({"slot": slot_name, "conversation_id": lane_cid, "descendant_errors": res["descendant_errors"]})
                    except Exception as exc:
                        errors.append({"slot": slot_name, "conversation_id": lane_cid, "error": str(exc)})
        retired_count = len(retired_cids)
        post_retire = _run_post_retire_hooks(
            repo_root=resolved_repo,
            ops_dir=retire_ops_dir,
            wave_id=wave_id_arg,
            retired_cids=retired_cids,
            dry_run=dry_run_flag,
            context={
                "mode": "all_completed",
                "manifest": manifest_arg or None,
                "shifts_dir": shifts_dir_arg,
                "rollback_budget": bool(getattr(args, "rollback_budget", False)),
                "actual_usd": getattr(args, "actual_usd", None),
            },
        )
        payload = {
            "all_completed": True,
            "manifest": str(pathlib.Path(manifest_arg).resolve()) if manifest_arg else None,
            "dry_run": dry_run_flag,
            "selected_count": len(selected),
            "retired_count": retired_count,
            "lanes": lanes,
            "errors": errors,
            "post_retire": post_retire,
        }
        print(json.dumps(payload), flush=True)
        return 1 if errors else 0

    if slot_arg and not cid_arg:
        cards_map = ob._load_shift_cards_map(resolved_shifts_dir, repo_root=resolved_repo)
        matching_cids: list[str] = []
        seen_cids: set[str] = set()
        for card_cid, card in cards_map.items():
            if str(card.get("slot") or "").strip() != slot_arg:
                continue
            if ob._is_retired_card(card):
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
                print(
                    json.dumps({"manifest": str(manifest_path), "error": f"Failed to load manifest: {exc}"}),
                    file=sys.stderr,
                    flush=True,
                )
                return 2
            for entry in entries:
                if str(entry.get("slot") or "").strip() == slot_arg:
                    if ob._is_retired_card(entry):
                        continue
                    e_cid = str(entry.get("conversation_id") or entry.get("cid") or entry.get("id") or "").strip()
                    if e_cid and e_cid not in seen_cids:
                        seen_cids.add(e_cid)
                        matching_cids.append(e_cid)
        if not matching_cids:
            print(
                json.dumps({"error": f"No unretired shift card found for --slot '{slot_arg}'."}),
                file=sys.stderr,
                flush=True,
            )
            return 2
        if len(matching_cids) > 1:
            print(
                json.dumps({
                    "error": f"Multiple unretired conversation IDs found for --slot '{slot_arg}'. Use --cid to disambiguate.",
                    "matching_cids": sorted(matching_cids),
                }),
                file=sys.stderr,
                flush=True,
            )
            return 2
        cid_arg = matching_cids[0]

    if manifest_arg and not cid_arg:
        manifest_path = pathlib.Path(manifest_arg).resolve()
        try:
            raw_manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
            entries, _ = ob.org_bus_supervisor._normalize_registry_payload(raw_manifest)
        except Exception as exc:
            print(
                json.dumps({"manifest": str(manifest_path), "error": f"Failed to load manifest: {exc}"}),
                file=sys.stderr,
                flush=True,
            )
            return 2

        manifest_targets: list[tuple[str, str]] = []
        for entry in entries:
            lane_cid = str(entry.get("conversation_id") or entry.get("cid") or entry.get("id") or "").strip()
            slot = str(entry.get("slot") or "").strip()
            if not lane_cid:
                continue
            manifest_targets.append((slot, lane_cid))

        lanes: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        retired_cids: list[str] = []
        if dry_run_flag:
            for slot, lane_cid in manifest_targets:
                lanes.append(
                    {
                        "slot": slot,
                        "conversation_id": lane_cid,
                        "dry_run": True,
                        "planned_archive": archive_flag,
                        "planned_recursive": recursive_flag,
                    }
                )
        elif manifest_targets:
            m_cids = [lc for _, lc in manifest_targets]
            m_slot_by_cid = {lc: sl for sl, lc in manifest_targets}

            def _retire_manifest_cid(target_cid: str) -> dict[str, Any]:
                return ob.retire_conversation_tree(
                    target_cid,
                    archive=archive_flag,
                    recursive=recursive_flag,
                    prefix=prefix_arg,
                    shifts_dir=shifts_dir_arg,
                    repo_root=repo_root_arg,
                    manifest_path=str(manifest_path),
                )

            if ob.parallel_retire_tree is not None and len(m_cids) > 1:
                rpc_results = ob.parallel_retire_tree(
                    m_cids,
                    _retire_manifest_cid,
                    max_workers=8,
                    timeout_s=30.0,
                    retries=1,
                    retry_backoff_s=0.5,
                )
                for r in rpc_results:
                    l_cid = r.item
                    l_slot = m_slot_by_cid.get(l_cid, "")
                    if r.ok and isinstance(r.value, dict):
                        lanes.append({"slot": l_slot, "conversation_id": l_cid, "result": r.value})
                        retired_cids.append(l_cid)
                        if r.value.get("descendant_errors"):
                            errors.append({"slot": l_slot, "conversation_id": l_cid, "descendant_errors": r.value["descendant_errors"]})
                    else:
                        errors.append({"slot": l_slot, "conversation_id": l_cid, "error": str(r.error or "retire_failed")})
            else:
                for slot, lane_cid in manifest_targets:
                    try:
                        res = _retire_manifest_cid(lane_cid)
                        lanes.append({"slot": slot, "conversation_id": lane_cid, "result": res})
                        retired_cids.append(lane_cid)
                        if res.get("descendant_errors"):
                            errors.append({"slot": slot, "conversation_id": lane_cid, "descendant_errors": res["descendant_errors"]})
                    except Exception as exc:
                        errors.append({"slot": slot, "conversation_id": lane_cid, "error": str(exc)})

        retired_count = len(retired_cids)
        post_retire = _run_post_retire_hooks(
            repo_root=resolved_repo,
            ops_dir=retire_ops_dir,
            wave_id=wave_id_arg,
            retired_cids=retired_cids,
            dry_run=dry_run_flag,
            context={
                "mode": "manifest",
                "manifest": str(manifest_path),
                "shifts_dir": shifts_dir_arg,
                "rollback_budget": bool(getattr(args, "rollback_budget", False)),
                "actual_usd": getattr(args, "actual_usd", None),
            },
        )
        payload = {
            "manifest": str(manifest_path),
            "dry_run": dry_run_flag,
            "lanes": lanes,
            "retired_count": retired_count,
            "errors": errors,
            "post_retire": post_retire,
        }
        print(json.dumps(payload), flush=True)
        return 1 if errors else 0

    if dry_run_flag:
        print(
            json.dumps(
                {
                    "conversation_id": cid_arg,
                    "dry_run": True,
                    "planned_archive": archive_flag,
                    "planned_recursive": recursive_flag,
                }
            ),
            flush=True,
        )
        return 0

    result = ob.retire_conversation_tree(
        cid_arg,
        archive=archive_flag,
        recursive=recursive_flag,
        prefix=prefix_arg,
        shifts_dir=shifts_dir_arg,
        repo_root=repo_root_arg,
        manifest_path=manifest_arg,
    )
    ops_dir_arg = str(getattr(args, "ops_dir", "") or "").strip() or None
    res_id = str(getattr(args, "budget_reservation_id", "") or "").strip()
    retired_card: dict[str, Any] = {}
    try:
        s_dir = ob._resolve_shifts_dir_for_manifest({}, shifts_dir=shifts_dir_arg, repo_root=repo_root_arg)
        if s_dir is not None:
            cards = ob._load_shift_cards_map(s_dir)
            retired_card = ob._safe_dict(cards.get(cid_arg))
            if not res_id:
                res_id = str(retired_card.get("budget_reservation_id") or "").strip()
    except Exception:
        retired_card = {}
    retire_ops_dir = (
        pathlib.Path(ops_dir_arg)
        if ops_dir_arg
        else ((pathlib.Path(repo_root_arg) / ".ops") if repo_root_arg else (pathlib.Path.cwd() / ".ops"))
    )
    rollback_flag = bool(getattr(args, "rollback_budget", False))
    actual_usd_arg = getattr(args, "actual_usd", None)
    delegation_mode = str(
        retired_card.get("delegation_mode")
        or retired_card.get("chosen_arm")
        or retired_card.get("selection_chosen_role")
        or retired_card.get("composable_role")
        or retired_card.get("role")
        or "unknown"
    ).strip() or "unknown"
    bridge = ob._make_stigmergic_bridge(
        retire_ops_dir,
        use_jev=not bool(getattr(args, "no_jev", False)),
    )
    if bridge is not None:
        try:
            bridge.post_retire_settle(
                {"conversation_id": cid_arg, "reservation_id": res_id},
                delegation_mode,
                passed=not rollback_flag,
                task_key=cid_arg or None,
            )
        except BaseException as exc:
            if ob._is_budget_or_leakage_error(exc):
                raise
            print(f"[stigmergic-bridge] warn: post_retire_settle failed ({exc})", file=sys.stderr, flush=True)
    _run_post_retire_hooks(
        repo_root=resolved_repo,
        ops_dir=retire_ops_dir,
        wave_id=wave_id_arg,
        retired_cids=[cid_arg],
        slot=slot_arg,
        dry_run=dry_run_flag,
        context={
            "mode": "single_cid",
            "reservation_id": res_id,
            "actual_usd": actual_usd_arg,
            "rollback_budget": rollback_flag,
            "shifts_dir": shifts_dir_arg,
            "role": delegation_mode,
        },
    )
    if not dry_run_flag and archive_flag is not False and recursive_flag is not False:
        ob._best_effort_reap_orphans(
            shifts_dir=shifts_dir_arg,
            repo_root=str(resolved_repo or ""),
            dry_run=dry_run_flag,
        )
    print(json.dumps(result), flush=True)
    return 1 if result.get("descendant_errors") else 0


def cmd_close_wave(args: argparse.Namespace) -> int:
    ob = resolve_org_bus()
    rc = ob.org_bus_supervisor.cmd_close_wave(
        args,
        snapshot_fn=ob.collect_live_shift_snapshot,
        validate_packet_fn=ob.validate_json_packet,
        call_cs_fn=ob.call_cs,
        load_config_fn=ob.config_loader.load_config,
        resolve_paths_fn=ob.config_loader.resolve_paths,
        resolve_shift_budgets_fn=ob.config_loader.resolve_shift_budgets,
        resolve_shifts_dir_fn=ob._resolve_shifts_dir_for_manifest,
    )
    if rc == 0 and not bool(getattr(args, "dry_run", False)):
        ob._best_effort_reap_orphans(
            shifts_dir=str(getattr(args, "shifts_dir", "") or ""),
            repo_root=str(getattr(args, "repo_root", "") or ""),
            dry_run=False,
        )
    return rc


def cmd_rotate_shift(args: argparse.Namespace) -> int:
    ob = resolve_org_bus()
    auto_archive = bool(getattr(args, "auto_archive", False))
    no_retire = bool(getattr(args, "no_retire", False))
    archive_arg = getattr(args, "archive", None)
    recursive_arg = getattr(args, "recursive", None)
    if auto_archive and (no_retire or archive_arg is False):
        conflicts = ["--auto-archive"]
        if no_retire:
            conflicts.append("--no-retire")
        if archive_arg is False:
            conflicts.append("--no-archive")
        print(
            json.dumps({
                "error": f"Conflicting flags: {', '.join(conflicts)} cannot be combined.",
                "conflicting_flags": conflicts,
            }),
            file=sys.stderr,
            flush=True,
        )
        return 2
    if archive_arg is None:
        args.archive = True
    if recursive_arg is None:
        args.recursive = False if auto_archive else True
    rc = ob.org_bus_supervisor.cmd_rotate_shift(
        args,
        normalize_bus_level_fn=ob.normalize_bus_level,
        format_level_display_fn=ob._format_level_display,
        snapshot_fn=ob.collect_live_shift_snapshot,
        validate_packet_fn=ob.validate_json_packet,
        call_cs_fn=ob.call_cs,
        load_config_fn=ob.config_loader.load_config,
        resolve_paths_fn=ob.config_loader.resolve_paths,
        resolve_shift_budgets_fn=ob.config_loader.resolve_shift_budgets,
        resolve_shifts_dir_fn=ob._resolve_shifts_dir_for_manifest,
    )
    if rc == 0 and not bool(getattr(args, "dry_run", False)):
        ops_dir_raw = str(getattr(args, "ops_dir", "") or "").strip()
        rollup_dir_raw = str(getattr(args, "rollup_dir", "") or "").strip()
        rollup_base: pathlib.Path | str | None = (
            rollup_dir_raw
            if rollup_dir_raw
            else (pathlib.Path(ops_dir_raw) / "memory_rollups" if ops_dir_raw else None)
        )
        shift_id = str(getattr(args, "shift_id", "") or "shift").strip() or "shift"
        intent = str(getattr(args, "intent", "") or "").strip()
        reasons = [str(r) for r in ob._safe_list(getattr(args, "trigger_reason", [])) if str(r).strip()]
        next_moves = [str(m) for m in ob._safe_list(getattr(args, "next_move", [])) if str(m).strip()]
        summary_parts = [f"Rotated shift {shift_id}"]
        if intent:
            summary_parts.append(f"intent={intent}")
        if reasons:
            summary_parts.append(f"reasons={', '.join(reasons)}")
        if next_moves:
            summary_parts.append(f"next={'; '.join(next_moves[:3])}")
        episode_summary = " | ".join(summary_parts)
        try:
            ob.emit_shift_memory_rollup(
                shift_id,
                {
                    "summary": episode_summary,
                    "tags": [
                        "rotate_shift",
                        str(getattr(args, "role_level", "L0") or "L0"),
                        str(getattr(args, "trigger_level", "yellow") or "yellow"),
                    ],
                },
                base_dir=rollup_base,
            )
        except Exception:
            pass
        _cap_ops_dir = (
            pathlib.Path(ops_dir_raw)
            if ops_dir_raw
            else (pathlib.Path(str(getattr(args, "repo_root", "") or pathlib.Path.cwd())) / ".ops")
        )
        _cap_repo_root = pathlib.Path(str(getattr(args, "repo_root", "") or pathlib.Path.cwd()))
        ob._build_and_save_shift_capsule(
            ops_dir=_cap_ops_dir,
            repo_root=_cap_repo_root,
            scope_id=shift_id,
            wave_id=str(getattr(args, "wave_id", "") or shift_id),
            covered_files=[],
            invariants=[{"text": episode_summary[:240], "depends_on": []}],
            memory_query=intent or shift_id,
        )
        blind_queue = str(getattr(args, "blind_excerpt_queue", "") or "").strip()
        if blind_queue:
            try:
                ob.export_blind_excerpt_packet(
                    episode_summary,
                    queue_path=blind_queue,
                    metadata={
                        "shift_id": shift_id,
                        "role_level": str(getattr(args, "role_level", "L0") or "L0"),
                        "trigger_level": str(getattr(args, "trigger_level", "yellow") or "yellow"),
                    },
                )
            except Exception:
                pass
    return rc


def _cmd_retire(args):
    return cmd_retire(args)


def _cmd_prune_cards(args):
    return resolve_org_bus().cmd_prune_cards(args)


@register_bus_command(
    ("retire", "prune-cards"),
    help="Retire completed conversations and prune shift cards",
)
def register_retire_commands(subparsers, org_bus_mod=None):
    p_prune = subparsers.add_parser("prune-cards", allow_abbrev=False, help="Backfill retired=true and active=false on archived or [SHIFT-ENDED] shift cards")
    p_prune.add_argument("--shifts-dir", default="", help="Override shifts index directory")
    p_prune.add_argument("--repo-root", default="", help="Workspace root hint for shift card lookup")
    p_prune.add_argument("--dry-run", action="store_true", help="Report cards that would be updated without modifying them")
    p_prune.add_argument("--json", action="store_true", help="No-op compat flag; stdout is always JSON")
    p_prune.set_defaults(func=_cmd_prune_cards)

    p_retire = subparsers.add_parser("retire", allow_abbrev=False)
    p_retire.add_argument("--conversation-id", "--cid", dest="conversation_id", default="")
    p_retire.add_argument("--slot", default="", help="Resolve conversation_id from shift cards or manifest by slot name")
    p_retire.add_argument("--all-completed", action="store_true", help="Retire/archive all non-retired cards with valid DONE sentinel or [SHIFT-ENDED] title")
    p_retire.add_argument("--archive", dest="archive", action="store_true")
    p_retire.add_argument("--no-archive", dest="archive", action="store_false")
    p_retire.add_argument("--recursive", dest="recursive", action="store_true")
    p_retire.add_argument("--no-recursive", dest="recursive", action="store_false")
    p_retire.add_argument("--prefix", default="[SHIFT-ENDED]")
    p_retire.add_argument("--repo-root", default="", help="Optional repository root hint for locating shift cards")
    p_retire.add_argument("--shifts-dir", default="", help="Optional override shifts index directory")
    p_retire.add_argument("--manifest", default="", help="Optional manifest JSON path for locating linked shift cards or batch-retiring lanes")
    p_retire.add_argument("--dry-run", action="store_true", help="Report planned retirements without mutating/archiving")
    p_retire.add_argument("--budget-reservation-id", default="", help="Optional BudgetLedger reservation ID to settle on retire")
    p_retire.add_argument("--actual-usd", type=float, default=None, help="Optional actual USD spend to commit on retire")
    p_retire.add_argument("--rollback-budget", action="store_true", help="Roll back the budget reservation instead of committing")
    p_retire.add_argument("--ops-dir", default="", help="Optional .ops runtime directory for BudgetLedger resolution")
    p_retire.add_argument("--no-jev", action="store_true", help="Disable Jev System-1 scoring in stigmergic bridge")
    p_retire.set_defaults(func=_cmd_retire, archive=True, recursive=None)
