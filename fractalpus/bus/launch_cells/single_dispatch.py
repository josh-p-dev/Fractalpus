"""Pre-dispatch binding, budget reservation, and RPC dispatch for ``cmd_launch_one``."""
from __future__ import annotations

import argparse
import copy
import json
import pathlib
import sys
import time
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from fractalpus.bus.fast_spawn import _resolve_fast_spawn_project_id
from fractalpus.bus.launch_cells import launch_facade as _lf


def _find_existing_created_record(
    reg_path: pathlib.Path | None,
    *,
    slot: str,
    ticket_issue: str,
    output_dir: str,
    parent_conversation_id: str,
) -> dict[str, Any] | None:
    """Return an existing launched/failed_post_create record matching slot+issue (if any)."""
    if reg_path is None:
        return None
    try:
        loaded = json.loads(reg_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError):
        return None
    convs = loaded.get("conversations") if isinstance(loaded, dict) else None
    if not isinstance(convs, list):
        return None
    req_slot = str(slot or "")
    req_issue = str(ticket_issue or "")
    req_out = str(output_dir or "")
    req_parent = str(parent_conversation_id or "")
    for entry in convs:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("slot") or "") != req_slot:
            continue
        if req_issue:
            if str(entry.get("ticket_issue") or "") != req_issue:
                continue
        else:
            existing_out = str(entry.get("output_dir") or "")
            existing_parent = str(entry.get("parent_conversation_id") or "")
            if not (
                (req_out and existing_out == req_out)
                or (req_parent and existing_parent == req_parent)
            ):
                continue
        status = str(entry.get("status") or "").strip().lower()
        cid = str(entry.get("conversation_id") or "").strip()
        if cid and status in {"launched", "failed_post_create"}:
            return entry
    return None


def _lookup_created_conversation_post_failure(
    ob: Any,
    *,
    proj_id: str,
    title: str,
    slot: str,
    ticket_issue: str,
) -> str:
    """Best-effort post-exit-1 RPC lookup to detect a conversation created right before failure."""
    list_fn = getattr(ob, "list_conversations", None)
    if not callable(list_fn):
        return ""
    try:
        try:
            raw = list_fn(project_id=proj_id) if proj_id else list_fn()
        except TypeError:
            raw = list_fn()
    except (OSError, ValueError, TypeError, RuntimeError):
        return ""
    items: Any = raw.get("conversations") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return ""
    req_title = str(title or "").strip()
    req_proj = str(proj_id or "").strip()
    req_slot = str(slot or "").strip()
    req_issue = str(ticket_issue or "").strip()
    for item in items:
        if not isinstance(item, dict):
            continue
        cand_cid = str(item.get("conversation_id") or item.get("id") or "").strip()
        if not cand_cid:
            continue
        item_proj = str(item.get("project_id") or "").strip()
        if req_proj and item_proj and item_proj != req_proj:
            continue
        item_title = str(item.get("title") or "").strip()
        if req_title and item_title == req_title:
            return cand_cid
        item_slot = str(item.get("slot") or "").strip()
        item_issue = str(item.get("ticket_issue") or "").strip()
        if req_slot and item_slot == req_slot and (not req_issue or item_issue == req_issue):
            return cand_cid
    return ""


def dispatch_launch_one_lane(
    args: argparse.Namespace,
    *,
    ob: Any,
    ctx: dict[str, Any],
    reg_path: pathlib.Path | None,
    reservation_token: str,
    effective_repo_root_one: pathlib.Path,
    budget_ops_dir: pathlib.Path,
) -> dict[str, Any]:
    """Run parallel pre-dispatch stages, bind context, reserve budget, dispatch RPC, commit rec."""
    t_dispatch_start = time.perf_counter()
    dispatch_timings_ms: dict[str, float] = {}
    lf = _lf()
    proj_id = ctx["proj_id"]
    out_dir = ctx["out_dir"]
    brief_text = ctx["brief_text"]
    tags = ctx["tags"]
    owned_globs = ctx["owned_globs"]
    norm_bus_lvl = ctx["norm_bus_lvl"]
    pcp_level = ctx["pcp_level"]
    pcp_role = ctx["pcp_role"]
    is_coord_one = ctx["is_coord_one"]
    is_sniper = ctx["is_sniper"]
    sniper_files = ctx["sniper_files"]
    epic_val = ctx["epic_val"]
    raw_issue = ctx["raw_issue"]
    is_no_gh = ctx["is_no_gh"]
    parent_issue_val = ctx["parent_issue_val"]
    resolved_model = ctx["resolved_model"]
    launch_dispatch_policy = ctx["launch_dispatch_policy"]
    l0_goal_meta = ctx["l0_goal_meta"]
    raw_goal_arg = ctx["raw_goal_arg"]
    pcp_parent = ctx["pcp_parent"]
    proj_id = _resolve_fast_spawn_project_id(
        str(proj_id or getattr(args, "project_id", "") or ""),
        ob=ob,
        repo_root=effective_repo_root_one,
        parent_cid=str(pcp_parent or ""),
        shifts_dir=str(getattr(args, "shifts_dir", "") or ""),
    )
    resolved_cwd = ctx["resolved_cwd"]
    lane_pool_plan = ctx["lane_pool_plan"]
    worktree_pool_meta = ctx["worktree_pool_meta"]
    sniper_worktree = ctx.get("sniper_worktree")
    effective_dispatch_cwd = (
        pathlib.Path(sniper_worktree["worktree_path"])
        if (isinstance(sniper_worktree, dict) and sniper_worktree.get("worktree_path") and not lane_pool_plan)
        else resolved_cwd
    )
    handoff_from_cid = ctx["handoff_from_cid"]
    handoff_synthesis_summary = ctx["handoff_synthesis_summary"]

    budget_ledger = ob.get_budget_ledger(budget_ops_dir)
    budget_handle: Any | None = None
    budget_receipt: dict[str, Any] | None = None
    pre_dispatch_binding: dict[str, Any] = {}
    pre_effective_overlay: Any = None
    pre_auto_overlay_id = ""
    pre_spec_one: dict[str, Any] = {}
    dispatched_prompt = brief_text
    existing_rec = _find_existing_created_record(
        reg_path,
        slot=str(args.slot),
        ticket_issue=str(raw_issue or ""),
        output_dir=str(out_dir),
        parent_conversation_id=str(pcp_parent or ""),
    )
    if existing_rec is not None:
        existing_cid = str(existing_rec.get("conversation_id") or "").strip()
        return {
            "cid": existing_cid,
            "used_model": str(existing_rec.get("effective_model_arg") or existing_rec.get("model") or resolved_model),
            "launch_utc": str(existing_rec.get("launch_utc") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")),
            "rec": dict(existing_rec),
            "brief_text": brief_text,
            "dispatched_prompt": dispatched_prompt,
            "pre_dispatch_binding": pre_dispatch_binding,
            "pre_effective_overlay": pre_effective_overlay,
            "pre_auto_overlay_id": pre_auto_overlay_id,
            "pre_spec_one": pre_spec_one,
            "deduplicated": True,
        }
    try:
        try:
            task_family_pre = ob.normalize_task_family(epic_val)
            spec_fn_one = getattr(ob, "_record_launch_specialization", None)
            pre_stages_one: dict[str, Callable[[], Any]] = {}

            explicit_jev_override = bool(
                getattr(args, "use_jev", False) or getattr(args, "force_jev", False)
            )
            no_jev_flag = bool(getattr(args, "no_jev", False))
            sniper_skip_jev = is_sniper and not explicit_jev_override
            is_dry_run_disp = bool(getattr(args, "dry_run", False))

            if not is_dry_run_disp:
                def _stage_bridge() -> Any:
                    bridge = ob._make_stigmergic_bridge(
                        budget_ops_dir,
                        repo_id=proj_id or "fractalpus",
                        use_jev=(not is_coord_one) and (not no_jev_flag) and (not sniper_skip_jev),
                    )
                    if bridge is None:
                        return None
                    try:
                        return bridge.pre_launch_route_and_claim(
                            {
                                "slot": args.slot,
                                "level": pcp_level,
                                "role": pcp_role,
                                "model": resolved_model,
                                "owned_globs": owned_globs,
                                "tags": tags,
                            },
                            task_key=str(args.slot),
                        )
                    except BaseException as exc:
                        if ob._is_budget_or_leakage_error(exc):
                            raise
                        print(
                            f"[stigmergic-bridge] warn: pre_launch_route_and_claim failed ({exc})",
                            file=sys.stderr,
                            flush=True,
                        )
                        return None

                pre_stages_one["bridge"] = _stage_bridge

            skip_auto_spec_one = (
                is_dry_run_disp
                or (
                    is_coord_one
                    and not getattr(args, "squad_id", "")
                    and not getattr(args, "overlay", None)
                )
            )
            if callable(spec_fn_one) and not skip_auto_spec_one:
                def _stage_spec() -> dict[str, Any]:
                    try:
                        return (
                            spec_fn_one(
                                ops_dir=budget_ops_dir,
                                conversation_id=str(args.slot),
                                task_text=brief_text,
                                task_family=task_family_pre,
                                level=pcp_level,
                                role=pcp_role,
                                tags=tags,
                                delivered_prompt_sha256="",
                                use_jev="auto" if (not no_jev_flag and not sniper_skip_jev) else False,
                                owned_globs=owned_globs,
                                repo_root=effective_repo_root_one,
                            )
                            or {}
                        )
                    except TypeError:
                        return {}

                pre_stages_one["specialization"] = _stage_spec

            t_pre = time.perf_counter()
            pre_res_one, _pre_tel_one = lf._run_pre_dispatch_stages_parallel(
                pre_stages_one,
                fatal_predicate=ob._is_budget_or_leakage_error,
            )
            dispatch_timings_ms["pre_stages_ms"] = round((time.perf_counter() - t_pre) * 1000.0, 2)
            bridge_result = pre_res_one.get("bridge")
            raw_spec_one = pre_res_one.get("specialization")
            pre_spec_one = raw_spec_one if isinstance(raw_spec_one, dict) else {}
            t_bind = time.perf_counter()
            dispatched_prompt, pre_dispatch_binding, pre_effective_overlay, pre_auto_overlay_id = (
                lf._bind_pre_dispatch_context(
                    ob,
                    prompt_text=brief_text,
                    slot=args.slot,
                    level=pcp_level,
                    role=pcp_role,
                    norm_bus_lvl=norm_bus_lvl,
                    task_family=str(pre_spec_one.get("task_family") or task_family_pre),
                    tags=tags,
                    title=str(getattr(args, "title", "") or ""),
                    owned_globs=owned_globs,
                    resolved_cwd=effective_repo_root_one,
                    ops_dir=budget_ops_dir,
                    explicit_overlay=getattr(args, "overlay", None),
                    no_auto_overlay=bool(getattr(args, "no_auto_overlay", False)),
                    architect_cones_summary=None,
                    bridge_result=bridge_result,
                    specialist_memory_projection=str(pre_spec_one.get("specialist_memory_projection") or ""),
                    selected_overlay_ids=list(pre_spec_one.get("overlay_ids") or ()),
                    squad_id=str(pre_spec_one.get("squad_id") or getattr(args, "squad_id", "") or ""),
                    hat_ids=list(pre_spec_one.get("hat_ids") or getattr(args, "hat_ids", ()) or ()),
                    specialist_id=str(pre_spec_one.get("specialist_id") or getattr(args, "specialist_id", "") or ""),
                    epic_issue=epic_val,
                    ticket_issue=raw_issue,
                    preloaded_capsule_injection=ctx.get("preloaded_capsule_injection"),
                    dry_run=bool(getattr(args, "dry_run", False)),
                )
            )
            dispatch_timings_ms["context_binding_ms"] = round((time.perf_counter() - t_bind) * 1000.0, 2)
            if norm_bus_lvl == "l0":
                dispatched_prompt, _ = lf.apply_l0_goal_prompt(
                    dispatched_prompt,
                    level=pcp_level,
                    allow_l0=True,
                    cwd=effective_repo_root_one,
                    explicit_goal=raw_goal_arg if raw_goal_arg is not False else None,
                    title=str(getattr(args, "title", "") or ""),
                    configured_l0_model=resolved_model,
                )
            brief_text = dispatched_prompt
            t_bres = time.perf_counter()
            active_ledger, budget_handle = ob.budget_reserve_launch(
                args.slot,
                ops_runtime_dir=budget_ops_dir,
                ledger=budget_ledger,
            )
            dispatch_timings_ms["budget_reserve_ms"] = round((time.perf_counter() - t_bres) * 1000.0, 2)
            if active_ledger is not None and active_ledger is not budget_ledger:
                budget_ledger = active_ledger
            cold_start_card: dict[str, Any] = {
                "level": pcp_level,
                "role": pcp_role,
                "slot": str(args.slot),
                "title": str(args.title),
                "parent_conversation_id": str(pcp_parent),
                "workspace_root": effective_dispatch_cwd,
                "shifts_dir": str(getattr(args, "shifts_dir", "") or ""),
                "no_central_index": bool(getattr(args, "no_central_index", False)),
            }
            if is_sniper:
                cold_start_card["sniper"] = True
                cold_start_card["sniper_files"] = list(sniper_files) if sniper_files else []
            if owned_globs:
                cold_start_card["owned_globs"] = list(owned_globs)
            if proj_id:
                cold_start_card["project_id"] = proj_id
            if isinstance(sniper_worktree, dict) and sniper_worktree.get("worktree_path"):
                cold_start_card["worktree_path"] = str(sniper_worktree["worktree_path"])
                if sniper_worktree.get("branch"):
                    cold_start_card["branch"] = str(sniper_worktree["branch"])
            t_rpc = time.perf_counter()
            conv, used_model = lf._dispatch_lane(
                ob,
                lane_pool_plan,
                cold_start_card=cold_start_card,
                project_id=proj_id,
                title=args.title,
                model=resolved_model,
                tags=tags,
                prompt_text=dispatched_prompt,
                allow_l0=(bool(args.allow_l0_model) or norm_bus_lvl == "l0"),
                cwd=effective_dispatch_cwd,
                level=pcp_level,
                is_sniper=is_sniper,
                explicit_goal=(
                    raw_goal_arg
                    if (norm_bus_lvl == "l0" and raw_goal_arg is not False)
                    else None
                ),
            )
            dispatch_timings_ms["rpc_dispatch_ms"] = round((time.perf_counter() - t_rpc) * 1000.0, 2)
            cid = conv.get("id")
            if not cid:
                raise RuntimeError(f"CreateConversation returned no id: {conv}")
        except BaseException as exc:
            failed_cid = str(getattr(exc, "conversation_id", "") or "").strip()
            if not failed_cid:
                failed_cid = _lookup_created_conversation_post_failure(
                    ob,
                    proj_id=str(proj_id or ""),
                    title=str(getattr(args, "title", "") or ""),
                    slot=str(args.slot),
                    ticket_issue=str(raw_issue or ""),
                )
            b_res_id = str(getattr(budget_handle, "reservation_id", "") or "").strip() if budget_handle is not None else ""
            if failed_cid:
                if reg_path is not None and reservation_token:
                    quarantine_rec: dict[str, Any] = {
                        "status": "failed_post_create",
                        "slot": args.slot,
                        "title": args.title,
                        "conversation_id": failed_cid,
                        "error": str(exc),
                        "launch_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    }
                    if b_res_id:
                        quarantine_rec["budget_reservation_id"] = b_res_id
                    try:
                        ob._commit_reservation_record_locked(
                            reg_path,
                            proj_id=proj_id,
                            slot=args.slot,
                            reservation_token=reservation_token,
                            rec=quarantine_rec,
                        )
                    except Exception:
                        pass
            else:
                ob.budget_finalize_launch(budget_ledger, budget_handle, ok=False, reason=str(exc))
                if reg_path is not None and reservation_token:
                    ob._remove_reservation_by_token_locked(reg_path, reservation_token)
            lf._emit_bus_decision_effect(
                action="cmd_launch_one",
                consumer_id="org_bus.single_launch_consumer",
                activation_mechanism="fractalpus.bus.launch:cmd_launch_one",
                before=f"slot:{args.slot}:pending",
                after=f"failed:{type(exc).__name__}",
                receipt_id=f"launch_one:{failed_cid or args.slot}:failed",
                effective=False,
                ops_dir=budget_ops_dir,
                detail={"slot": str(args.slot), "level": pcp_level, "role": pcp_role, "error": str(exc)},
            )
            raise
        b_res_id = str(getattr(budget_handle, "reservation_id", "") or "").strip() if budget_handle is not None else ""
        budget_receipt = {"reservation_id": b_res_id} if b_res_id else None
    finally:
        if budget_ledger is not None:
            try:
                budget_ledger.close()
            except Exception:
                pass

    launch_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    rec: dict[str, Any] = {
        "status": "launched",
        "slot": args.slot,
        "level": pcp_level,
        "title": args.title,
        "model": used_model or resolved_model,
        "requested_model": resolved_model,
        "effective_model_arg": used_model,
        "tags": tags,
        "conversation_id": cid,
        "output_dir": str(out_dir),
        "done_sentinel": str(out_dir / "DONE.json"),
        "deliverable_path": str(out_dir / "deliverable.md"),
        "launch_utc": launch_utc,
    }
    if launch_dispatch_policy:
        rec["dispatch_policy"] = launch_dispatch_policy
    if worktree_pool_meta:
        rec["worktree_pool"] = copy.deepcopy(worktree_pool_meta)
    if isinstance(sniper_worktree, dict) and sniper_worktree.get("worktree_path"):
        rec["worktree_path"] = str(sniper_worktree["worktree_path"])
        if sniper_worktree.get("branch"):
            rec["branch"] = str(sniper_worktree["branch"])
    if budget_receipt and budget_receipt.get("reservation_id"):
        rec["budget_reservation_id"] = budget_receipt["reservation_id"]
    if pcp_parent:
        rec["parent_conversation_id"] = pcp_parent
    if proj_id:
        rec["project_id"] = proj_id
    if owned_globs:
        rec["owned_globs"] = owned_globs
    if raw_issue:
        rec["ticket_issue"] = raw_issue
    if is_sniper:
        rec["sniper"] = True
        rec["sniper_files"] = sniper_files
    if parent_issue_val:
        rec["parent_issue"] = parent_issue_val
    if is_no_gh:
        rec["no_gh_issue"] = True
    if l0_goal_meta:
        rec["goal_mode"] = True
        rec["l0_goal_line_1"] = l0_goal_meta["line_1"]
    if handoff_from_cid:
        rec["handoff_from_cid"] = handoff_from_cid
    if handoff_synthesis_summary:
        rec["handoff_synthesis"] = dict(handoff_synthesis_summary)
    if reg_path is not None:
        ob._commit_reservation_record_locked(
            reg_path,
            proj_id=proj_id,
            slot=args.slot,
            reservation_token=reservation_token,
            rec=rec,
        )

    dispatch_timings_ms["dispatch_total_ms"] = round((time.perf_counter() - t_dispatch_start) * 1000.0, 2)
    return {
        "cid": cid,
        "used_model": used_model,
        "launch_utc": launch_utc,
        "rec": rec,
        "brief_text": brief_text,
        "dispatched_prompt": dispatched_prompt,
        "pre_dispatch_binding": pre_dispatch_binding,
        "pre_effective_overlay": pre_effective_overlay,
        "pre_auto_overlay_id": pre_auto_overlay_id,
        "pre_spec_one": pre_spec_one,
        "phase_timings_ms": dispatch_timings_ms,
    }
