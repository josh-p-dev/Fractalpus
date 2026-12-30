"""Parallel RPC execution, budget reservation, and manifest commit for batch ``cmd_launch``."""
from __future__ import annotations

import argparse
import concurrent.futures
import os
import pathlib
import sys
import threading
import time
from datetime import datetime, timezone
from typing import Any

from fractalpus.bus.launch_cells import launch_facade as _lf


def run_batch_lane_rpc(
    lane: dict[str, Any],
    *,
    args: argparse.Namespace,
    ob: Any,
    proj_id: str,
    resolved_cwd: pathlib.Path | None,
    effective_repo_root: pathlib.Path,
    budget_ops_dir: pathlib.Path,
    budget_ledger: Any,
    budget_lock: threading.Lock,
    cli_parent_cid: str,
    architect_cones_summary: dict[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, Any] | None, str, BaseException | None]:
    """Bind context, reserve budget, and dispatch a single batch lane."""
    lf = _lf()
    entry = lane["entry"]
    try:
        lane_is_coord = lf._is_coordinator_lane(lane["norm_bus_lvl"], lane.get("pcp_role", ""))
        bridge_result: Any = None
        bridge = ob._make_stigmergic_bridge(
            budget_ops_dir,
            repo_id=proj_id or "fractalpus",
            use_jev=(not lane_is_coord) and (not bool(getattr(args, "no_jev", False))),
        )
        if bridge is not None:
            try:
                bridge_result = bridge.pre_launch_route_and_claim(
                    {
                        "slot": entry["slot"],
                        "level": lane["pcp_level"],
                        "role": lane.get("pcp_role", ""),
                        "model": lane["resolved_model"],
                        "owned_globs": list(entry.get("owned_globs") or []),
                        "tags": list(lane.get("tags") or []),
                    },
                    task_key=str(entry["slot"]),
                )
            except BaseException as exc:
                if ob._is_budget_or_leakage_error(exc):
                    raise
                print(
                    f"[stigmergic-bridge] warn: pre_launch_route_and_claim failed for {entry['slot']} ({exc})",
                    file=sys.stderr,
                    flush=True,
                )
        task_family_pre = ob.normalize_task_family(entry.get("task_family") or lane["epic_val"])
        pre_spec_info: dict[str, Any] = {}
        spec_fn = getattr(ob, "_record_launch_specialization", None)
        skip_auto_spec = lane_is_coord and not entry.get("squad_id") and not entry.get("overlay")
        if callable(spec_fn) and not skip_auto_spec:
            try:
                pre_spec_info = spec_fn(
                    ops_dir=budget_ops_dir,
                    conversation_id=str(entry["slot"]),
                    task_text=lane["brief_text"],
                    task_family=task_family_pre,
                    level=lane["pcp_level"],
                    role=lane["pcp_role"],
                    tags=lane["tags"],
                    delivered_prompt_sha256="",
                    use_jev="auto" if not bool(getattr(args, "no_jev", False)) else False,
                    owned_globs=list(entry.get("owned_globs") or []),
                    repo_root=effective_repo_root,
                    hat_ids=list(entry.get("hat_ids") or ()),
                    squad_id=str(entry.get("squad_id") or ""),
                    specialist_id=str(entry.get("specialist_id") or ""),
                ) or {}
            except TypeError:
                pre_spec_info = {}
        lane["pre_spec_info"] = pre_spec_info
        bound_prompt, pre_binding, pre_overlay, pre_overlay_id = lf._bind_pre_dispatch_context(
            ob,
            prompt_text=lane["brief_text"],
            slot=str(entry["slot"]),
            level=lane["pcp_level"],
            role=lane["pcp_role"],
            norm_bus_lvl=lane["norm_bus_lvl"],
            task_family=str(pre_spec_info.get("task_family") or task_family_pre),
            tags=lane["tags"],
            title=str(entry.get("title") or ""),
            owned_globs=list(entry.get("owned_globs") or []),
            resolved_cwd=effective_repo_root,
            ops_dir=budget_ops_dir,
            explicit_overlay=entry.get("overlay"),
            no_auto_overlay=bool(getattr(args, "no_auto_overlay", False)),
            architect_cones_summary=architect_cones_summary,
            bridge_result=bridge_result,
            specialist_memory_projection=str(pre_spec_info.get("specialist_memory_projection") or ""),
            selected_overlay_ids=list(pre_spec_info.get("overlay_ids") or ()),
            squad_id=str(pre_spec_info.get("squad_id") or entry.get("squad_id") or ""),
            hat_ids=list(pre_spec_info.get("hat_ids") or entry.get("hat_ids") or ()),
            specialist_id=str(pre_spec_info.get("specialist_id") or entry.get("specialist_id") or ""),
        )
        lane_explicit_goal = entry.get("goal_directive")
        if lane_explicit_goal is None:
            lane_explicit_goal = (
                entry.get("goal")
                if entry.get("goal") is not None
                else (True if entry.get("goal_mode") is True else None)
            )
        if lane["norm_bus_lvl"] == "l0":
            bound_prompt, _ = lf.apply_l0_goal_prompt(
                bound_prompt,
                level=lane["pcp_level"],
                allow_l0=True,
                cwd=effective_repo_root,
                explicit_goal=lane_explicit_goal if lane_explicit_goal is not False else None,
                title=str(entry.get("title") or ""),
                configured_l0_model=lane["resolved_model"],
            )
        lane["brief_text"] = bound_prompt
        lane["dispatched_prompt"] = bound_prompt
        lane["pre_dispatch_binding"] = pre_binding
        lane["effective_overlay"] = pre_overlay
        lane["auto_overlay_id"] = pre_overlay_id
        lane["has_pre_resolved_overlay"] = True
        if pre_binding:
            entry["pre_dispatch_binding"] = pre_binding
        with budget_lock:
            active_ledger, b_handle = ob.budget_reserve_launch(
                entry["slot"],
                ops_runtime_dir=budget_ops_dir,
                ledger=budget_ledger,
            )
        lane["budget_ledger"] = active_ledger
        lane["budget_handle"] = b_handle
        conv, used_model = lf._dispatch_lane(
            ob,
            lane["pool_plan"],
            cold_start_card={
                "level": lane["pcp_level"],
                "role": lane["pcp_role"],
                "slot": str(entry["slot"]),
                "title": str(entry["title"]),
                "parent_conversation_id": str(
                    entry.get("parent_conversation_id")
                    or entry.get("parent_cid")
                    or cli_parent_cid
                    or lane["manifest_parent_cid"]
                    or ""
                ),
                "workspace_root": resolved_cwd,
                "shifts_dir": str(getattr(args, "shifts_dir", "") or ""),
                "no_central_index": bool(getattr(args, "no_central_index", False)),
            },
            project_id=proj_id,
            title=entry["title"],
            model=lane["resolved_model"],
            tags=lane["tags"],
            prompt_text=bound_prompt,
            allow_l0=(lane["norm_bus_lvl"] == "l0"),
            cwd=resolved_cwd,
            level=lane["pcp_level"],
            is_sniper=bool(entry.get("sniper")),
            explicit_goal=(
                lane_explicit_goal
                if (lane["norm_bus_lvl"] == "l0" and lane_explicit_goal is not False)
                else None
            ),
        )
        cid = conv.get("id")
        if not cid:
            return (
                lane,
                None,
                used_model,
                RuntimeError(f"CreateConversation returned no id for {entry['slot']}: {conv}"),
            )
        return lane, conv, used_model, None
    except BaseException as exc:
        return lane, None, "", exc


def execute_batch_rpcs(
    prepared_lanes: list[dict[str, Any]],
    *,
    args: argparse.Namespace,
    ob: Any,
    spec_path: pathlib.Path,
    proj_id: str,
    resolved_cwd: pathlib.Path | None,
    effective_repo_root: pathlib.Path,
    budget_ops_dir: pathlib.Path,
    cli_parent_cid: str,
    architect_cones_summary: dict[str, Any] | None,
) -> tuple[list[tuple[dict[str, Any], dict[str, Any], str]], list[tuple[str, str, BaseException]]]:
    """Execute batch lane RPCs concurrently with bounded deadline and reservation settlement."""
    lf = _lf()
    succeeded: list[tuple[dict[str, Any], dict[str, Any], str]] = []
    failures: list[tuple[str, str, BaseException]] = []

    budget_ledger = ob.get_budget_ledger(budget_ops_dir)
    budget_lock = threading.Lock()
    batch_timeout_s = lf._resolve_batch_launch_timeout_s()
    batch_deadline = time.monotonic() + batch_timeout_s
    pool_workers = max(1, min(len(prepared_lanes), max(1, (os.cpu_count() or 1) * 2)))
    executor = concurrent.futures.ThreadPoolExecutor(
        max_workers=pool_workers,
        thread_name_prefix="bus-launch-rpc",
    )
    fut_to_lane: dict[concurrent.futures.Future[Any], dict[str, Any]] = {}
    try:
        for lane in prepared_lanes:
            fut_to_lane[
                executor.submit(
                    run_batch_lane_rpc,
                    lane,
                    args=args,
                    ob=ob,
                    proj_id=proj_id,
                    resolved_cwd=resolved_cwd,
                    effective_repo_root=effective_repo_root,
                    budget_ops_dir=budget_ops_dir,
                    budget_ledger=budget_ledger,
                    budget_lock=budget_lock,
                    cli_parent_cid=cli_parent_cid,
                    architect_cones_summary=architect_cones_summary,
                )
            ] = lane

        pending = set(fut_to_lane.keys())
        while pending:
            remaining = batch_deadline - time.monotonic()
            if remaining <= 0.0:
                break
            done, pending = concurrent.futures.wait(
                pending,
                timeout=remaining,
                return_when=concurrent.futures.FIRST_COMPLETED,
            )
            if not done:
                continue
            for fut in done:
                lane, conv, used_model, exc = fut.result()
                tok = lane["reservation_token"]
                entry = lane["entry"]
                lane_ledger = lane.get("budget_ledger") or budget_ledger
                b_handle = lane.get("budget_handle")
                b_res_id = str(getattr(b_handle, "reservation_id", "") or "").strip() if b_handle is not None else ""
                if exc is not None or conv is None:
                    failed_cid = str(getattr(exc, "conversation_id", "") or "").strip()
                    if failed_cid:
                        quarantine_entry = ob._strip_reservation_metadata(entry)
                        quarantine_entry["conversation_id"] = failed_cid
                        quarantine_entry["status"] = "failed_post_create"
                        quarantine_entry["error"] = str(exc)
                        quarantine_entry["launch_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                        if b_res_id:
                            quarantine_entry["budget_reservation_id"] = b_res_id
                        returned_model = str(getattr(exc, "returned_model", "") or "").strip()
                        if returned_model:
                            quarantine_entry["returned_model"] = returned_model
                        try:
                            ob._commit_reservation_record_locked(
                                spec_path,
                                proj_id=proj_id,
                                slot=entry["slot"],
                                reservation_token=tok,
                                rec=quarantine_entry,
                            )
                        except BaseException as commit_exc:
                            failures.append((entry["slot"], failed_cid, commit_exc))
                        else:
                            failures.append((entry["slot"], failed_cid, exc or RuntimeError(f"Launch failed for {entry['slot']}")))
                    else:
                        with budget_lock:
                            ob.budget_finalize_launch(lane_ledger, b_handle, ok=False, reason=str(exc or "launch_failed"))
                        ob._remove_reservation_by_token_locked(spec_path, tok)
                        failures.append((entry["slot"], "", exc or RuntimeError(f"Launch failed for {entry['slot']}")))
                    if lane_ledger is not None and lane_ledger is not budget_ledger:
                        try:
                            lane_ledger.close()
                        except Exception:
                            pass
                    continue

                if lane_ledger is not None and lane_ledger is not budget_ledger:
                    try:
                        lane_ledger.close()
                    except Exception:
                        pass
                cid = str(conv["id"])
                pcp_parent = str(
                    entry.get("parent_conversation_id")
                    or entry.get("parent_cid")
                    or cli_parent_cid
                    or lane["manifest_parent_cid"]
                    or ob._resolve_env_parent_cid()
                )
                entry = ob._strip_reservation_metadata(entry)
                for stale_key in ("pcp_card_path", "pcp_card_indices", "pcp_card_error"):
                    entry.pop(stale_key, None)
                entry["conversation_id"] = cid
                entry["effective_model_arg"] = used_model
                entry["launch_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                entry["status"] = "launched"
                if b_res_id:
                    entry["budget_reservation_id"] = b_res_id
                if lane["ticket_val"]:
                    entry["ticket_issue"] = lane["ticket_val"]
                if pcp_parent:
                    entry["parent_conversation_id"] = pcp_parent
                if lane["parent_issue_val"]:
                    entry["parent_issue"] = lane["parent_issue_val"]
                if lane["no_gh"]:
                    entry["no_gh_issue"] = True
                lane["entry"] = entry
                lane["pcp_parent"] = pcp_parent

                try:
                    ob._commit_reservation_record_locked(
                        spec_path,
                        proj_id=proj_id,
                        slot=entry["slot"],
                        reservation_token=tok,
                        rec=entry,
                    )
                except BaseException as commit_exc:
                    failures.append((entry["slot"], cid, commit_exc))
                    continue

                succeeded.append((lane, conv, used_model))

        for hung_fut in pending:
            hung_fut.cancel()
            lane = fut_to_lane[hung_fut]
            entry = lane["entry"]
            slot_name = str(entry.get("slot") or "")
            tok = str(lane.get("reservation_token") or "")
            timeout_exc = TimeoutError(
                f"Batch launch timed out for {slot_name} after {batch_timeout_s:.1f}s"
            )
            print(f"[launch] warn: {timeout_exc}; releasing reservation", file=sys.stderr, flush=True)
            if tok:
                try:
                    ob._remove_reservation_by_token_locked(spec_path, tok)
                except Exception:
                    pass
            failures.append((slot_name, "", timeout_exc))
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
        if budget_ledger is not None:
            try:
                budget_ledger.close()
            except Exception:
                pass

    return succeeded, failures
