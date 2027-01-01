"""Parallel RPC execution, budget reservation, and manifest commit for batch ``cmd_launch``."""
from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import copy
import json
import pathlib
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from fractalpus.bus.fast_spawn import _resolve_fast_spawn_project_id
from fractalpus.bus.launch_cells import launch_facade as _lf


def _resolve_lane_use_jev(entry: dict[str, Any], args: argparse.Namespace) -> bool:
    """Resolve whether Jev routing/specialization is enabled for a lane.

    Direct sniper lanes default to ``use_jev=False`` unless explicitly overridden
    via ``entry`` (``use_jev``/``force_jev``) or ``args`` (``use_jev``/``force_jev``).
    """
    if bool(getattr(args, "no_jev", False)):
        return False
    if bool(entry.get("sniper")):
        return bool(
            entry.get("use_jev")
            or entry.get("force_jev")
            or getattr(args, "use_jev", False)
            or getattr(args, "force_jev", False)
        )
    return entry.get("use_jev") is not False


def _resolve_rpc_concurrency(lane_count: int, args: argparse.Namespace) -> int:
    """Compute RPC pool concurrency without arbitrary CPU-count caps.

    Honors explicit positive ``args.max_concurrent_rpcs``; otherwise defaults to
    ``lane_count`` (unbounded for disjoint lanes), modulated only by live OS
    RAM/CPU headroom backpressure.
    """
    if lane_count <= 0:
        return 1
    raw_explicit = getattr(args, "max_concurrent_rpcs", None)
    if raw_explicit is not None:
        try:
            explicit = int(raw_explicit)
            if explicit > 0:
                return min(lane_count, explicit)
        except (TypeError, ValueError):
            pass
    with contextlib.suppress(Exception):
        from fractalpus.runtime.host_smoothness_governor import sample_os_headroom

        snap = sample_os_headroom(sample_interval_seconds=0.02)
        if snap.ram_pct >= 90.0 or snap.cpu_pct >= 95.0:
            return max(1, lane_count // 2)
    return lane_count


def _is_fencing_token_active(
    spec_path: pathlib.Path | None,
    *,
    ob: Any,
    reservation_token: str,
    fencing_token: Any,
) -> bool:
    """Verify under lock that the lane's reservation/fencing token is still active."""
    if spec_path is None or not reservation_token:
        return True
    try:
        with ob._manifest_file_lock(spec_path):
            if not spec_path.is_file():
                return False
            loaded = json.loads(spec_path.read_text(encoding="utf-8-sig"))
            if not isinstance(loaded, dict):
                return False
            for c in ob._safe_list(loaded.get("conversations")):
                if not isinstance(c, dict):
                    continue
                status_l = str(c.get("status") or "").strip().lower()
                if status_l not in ("reserving", "reconciling"):
                    continue
                if str(c.get("reservation_token") or "").strip() != reservation_token:
                    continue
                if fencing_token is not None and c.get("fencing_token") != fencing_token:
                    continue
                return True
            return False
    except Exception:  # noqa: BLE001
        return True


def _mark_reservation_reconciling_locked(
    spec_path: pathlib.Path,
    *,
    ob: Any,
    reservation_token: str,
    fencing_token: Any,
    reason: str,
    extend_seconds: int = 3600,
) -> bool:
    """Transition an active ``reserving`` record to ``reconciling`` without releasing its write cone."""
    tok = str(reservation_token or "").strip()
    if not tok:
        return False
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    exp_iso = (now_dt + timedelta(seconds=max(60, int(extend_seconds)))).strftime("%Y-%m-%dT%H:%M:%SZ")
    with ob._manifest_file_lock(spec_path):
        if not spec_path.is_file():
            return False
        loaded = json.loads(spec_path.read_text(encoding="utf-8-sig"))
        if not isinstance(loaded, dict):
            return False
        convs = ob._safe_list(loaded.get("conversations"))
        changed = False
        for c in convs:
            if not isinstance(c, dict):
                continue
            status_l = str(c.get("status") or "").strip().lower()
            if status_l not in ("reserving", "reconciling"):
                continue
            if str(c.get("reservation_token") or "").strip() != tok:
                continue
            if fencing_token is not None and c.get("fencing_token") != fencing_token:
                continue
            c["status"] = "reconciling"
            c["reservation_expires_utc"] = exp_iso
            c["reserve_expires_utc"] = exp_iso
            c["reconciling_since_utc"] = now_iso
            c["reconciling_reason"] = str(reason)
            if fencing_token is not None:
                c["fencing_token"] = fencing_token
            changed = True
            break
        if changed:
            loaded["conversations"] = convs
            ob._atomic_write_json(spec_path, loaded)
        return changed


def _release_reconciling_reservation_locked(
    spec_path: pathlib.Path,
    *,
    ob: Any,
    reservation_token: str,
    fencing_token: Any,
) -> bool:
    """Release a ``reserving``/``reconciling`` entry matching exact token + fencing_token."""
    tok = str(reservation_token or "").strip()
    if not tok:
        return False
    with ob._manifest_file_lock(spec_path):
        if not spec_path.is_file():
            return False
        loaded = json.loads(spec_path.read_text(encoding="utf-8-sig"))
        if not isinstance(loaded, dict):
            return False
        convs = ob._safe_list(loaded.get("conversations"))
        filtered: list[Any] = []
        changed = False
        for c in convs:
            if (
                isinstance(c, dict)
                and str(c.get("status") or "").strip().lower() in ("reserving", "reconciling")
                and str(c.get("reservation_token") or "").strip() == tok
                and (fencing_token is None or c.get("fencing_token") == fencing_token)
            ):
                changed = True
                prev = c.get("_reserved_previous_entry")
                if isinstance(prev, dict):
                    filtered.append(ob._strip_reservation_metadata(copy.deepcopy(prev)))
                continue
            filtered.append(c)
        if changed:
            loaded["conversations"] = filtered
            ob._atomic_write_json(spec_path, loaded)
        return changed


def _commit_reconciled_record_locked(
    spec_path: pathlib.Path,
    *,
    ob: Any,
    proj_id: str,
    reservation_token: str,
    fencing_token: Any,
    rec: dict[str, Any],
) -> bool:
    """Persist a settled ``reconciling``/``reserving`` record matching exact token + fencing_token."""
    tok = str(reservation_token or "").strip()
    if not tok:
        return False
    clean_rec = ob._strip_reservation_metadata(rec)
    if fencing_token is not None:
        clean_rec["fencing_token"] = fencing_token
    with ob._manifest_file_lock(spec_path):
        if not spec_path.is_file():
            return False
        loaded = json.loads(spec_path.read_text(encoding="utf-8-sig"))
        if not isinstance(loaded, dict):
            return False
        if not loaded.get("project_id") and proj_id:
            loaded["project_id"] = proj_id
        convs = ob._safe_list(loaded.get("conversations"))
        updated: list[Any] = []
        replaced = False
        for c in convs:
            if (
                isinstance(c, dict)
                and str(c.get("status") or "").strip().lower() in ("reserving", "reconciling")
                and str(c.get("reservation_token") or "").strip() == tok
                and (fencing_token is None or c.get("fencing_token") == fencing_token)
            ):
                if not replaced:
                    updated.append(clean_rec)
                    replaced = True
                continue
            updated.append(c)
        if replaced:
            loaded["conversations"] = updated
            ob._atomic_write_json(spec_path, loaded)
        return replaced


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
    spec_path: pathlib.Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None, str, BaseException | None]:
    """Bind context, reserve budget, and dispatch a single batch lane."""
    lane["admitted_at"] = time.monotonic()
    lf = _lf()
    entry = lane["entry"]
    try:
        lane_parent_cid = str(
            entry.get("parent_conversation_id")
            or entry.get("parent_cid")
            or cli_parent_cid
            or lane["manifest_parent_cid"]
            or ""
        )
        lane_proj_id = _resolve_fast_spawn_project_id(
            str(entry.get("project_id") or entry.get("projectId") or proj_id or ""),
            ob=ob,
            repo_root=effective_repo_root,
            parent_cid=lane_parent_cid,
            shifts_dir=str(getattr(args, "shifts_dir", "") or ""),
        )
        lane["proj_id"] = lane_proj_id
        lane_is_coord = lf._is_coordinator_lane(lane["norm_bus_lvl"], lane.get("pcp_role", ""))
        lane_use_jev = _resolve_lane_use_jev(entry, args)
        bridge_result: Any = None
        bridge = ob._make_stigmergic_bridge(
            budget_ops_dir,
            repo_id=lane_proj_id or "fractalpus",
            use_jev=(not lane_is_coord) and lane_use_jev,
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
                    use_jev="auto" if lane_use_jev else False,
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
        cancel_ev = lane.get("_cancel_event")
        if (isinstance(cancel_ev, threading.Event) and cancel_ev.is_set()) or not _is_fencing_token_active(
            spec_path,
            ob=ob,
            reservation_token=str(lane.get("reservation_token") or ""),
            fencing_token=lane.get("fencing_token"),
        ):
            return (
                lane,
                None,
                "",
                RuntimeError(
                    f"Fencing token {lane.get('fencing_token')!r} for slot {entry['slot']!r} "
                    "is no longer active; aborting dispatch."
                ),
            )
        cold_start_card: dict[str, Any] = {
            "level": lane["pcp_level"],
            "role": lane["pcp_role"],
            "slot": str(entry["slot"]),
            "title": str(entry["title"]),
            "parent_conversation_id": lane_parent_cid,
            "workspace_root": resolved_cwd,
            "shifts_dir": str(getattr(args, "shifts_dir", "") or ""),
            "no_central_index": bool(getattr(args, "no_central_index", False)),
        }
        if lane_proj_id:
            cold_start_card["project_id"] = lane_proj_id
        conv, used_model = lf._dispatch_lane(
            ob,
            lane["pool_plan"],
            cold_start_card=cold_start_card,
            project_id=lane_proj_id,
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
    except BaseException as exc:  # noqa: BLE001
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
    reconcile_lock = threading.Lock()
    in_flight_reconciling = 0
    defer_ledger_close = False

    def _close_budget_ledger_if_ready() -> None:
        if budget_ledger is not None:
            with contextlib.suppress(Exception):
                budget_ledger.close()

    batch_timeout_s = lf._resolve_batch_launch_timeout_s()
    pool_workers = _resolve_rpc_concurrency(len(prepared_lanes), args)
    executor = concurrent.futures.ThreadPoolExecutor(
        max_workers=pool_workers,
        thread_name_prefix="bus-launch-rpc",
    )
    fut_to_lane: dict[concurrent.futures.Future[Any], dict[str, Any]] = {}
    timed_out_futs: list[concurrent.futures.Future[Any]] = []
    try:
        for lane in prepared_lanes:
            lane.setdefault("_cancel_event", threading.Event())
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
                    spec_path=spec_path,
                )
            ] = lane

        pending = set(fut_to_lane.keys())
        while pending:
            now_mono = time.monotonic()
            expired_now: list[concurrent.futures.Future[Any]] = []
            min_remaining: float | None = None
            has_unadmitted = False
            for fut in pending:
                admitted_at = fut_to_lane[fut].get("admitted_at")
                if admitted_at is None:
                    has_unadmitted = True
                    continue
                rem = (float(admitted_at) + batch_timeout_s) - now_mono
                if rem <= 0.0:
                    expired_now.append(fut)
                elif min_remaining is None or rem < min_remaining:
                    min_remaining = rem
            for fut in expired_now:
                pending.discard(fut)
                timed_out_futs.append(fut)
            if not pending:
                break
            if min_remaining is not None:
                wait_timeout = max(0.05, min_remaining) if has_unadmitted else max(0.01, min_remaining)
            else:
                wait_timeout = min(0.5, max(0.05, batch_timeout_s))
            done, pending = concurrent.futures.wait(
                pending,
                timeout=wait_timeout,
                return_when=concurrent.futures.FIRST_COMPLETED,
            )
            if not done:
                continue
            for fut in done:
                lane, conv, used_model, exc = fut.result()
                tok = lane["reservation_token"]
                fencing_token = lane.get("fencing_token")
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
                        if fencing_token is not None:
                            quarantine_entry["fencing_token"] = fencing_token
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
                        except BaseException as commit_exc:  # noqa: BLE001
                            failures.append((entry["slot"], failed_cid, commit_exc))
                        else:
                            failures.append((entry["slot"], failed_cid, exc or RuntimeError(f"Launch failed for {entry['slot']}")))
                    else:
                        with budget_lock:
                            ob.budget_finalize_launch(lane_ledger, b_handle, ok=False, reason=str(exc or "launch_failed"))
                        ob._remove_reservation_by_token_locked(spec_path, tok)
                        failures.append((entry["slot"], "", exc or RuntimeError(f"Launch failed for {entry['slot']}")))
                    if lane_ledger is not None and lane_ledger is not budget_ledger:
                        with contextlib.suppress(Exception):
                            lane_ledger.close()
                    continue

                if lane_ledger is not None and lane_ledger is not budget_ledger:
                    with contextlib.suppress(Exception):
                        lane_ledger.close()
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
                if fencing_token is not None:
                    entry["fencing_token"] = fencing_token
                if b_res_id:
                    entry["budget_reservation_id"] = b_res_id
                if lane["ticket_val"]:
                    entry["ticket_issue"] = lane["ticket_val"]
                if pcp_parent:
                    entry["parent_conversation_id"] = pcp_parent
                lane_eff_proj_id = str(lane.get("proj_id") or proj_id or "").strip()
                if lane_eff_proj_id:
                    entry["project_id"] = lane_eff_proj_id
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
                except BaseException as commit_exc:  # noqa: BLE001
                    failures.append((entry["slot"], cid, commit_exc))
                    continue

                succeeded.append((lane, conv, used_model))

        for hung_fut in timed_out_futs:
            lane = fut_to_lane[hung_fut]
            entry = lane["entry"]
            slot_name = str(entry.get("slot") or "")
            tok = str(lane.get("reservation_token") or "")
            fencing_token = lane.get("fencing_token")
            cancel_ev = lane.get("_cancel_event")
            if isinstance(cancel_ev, threading.Event):
                cancel_ev.set()
            cancelled = hung_fut.cancel()
            timeout_exc = TimeoutError(
                f"Batch launch timed out for {slot_name} after {batch_timeout_s:.1f}s"
            )
            if cancelled:
                print(
                    f"[launch] warn: {timeout_exc}; future cancelled before start, releasing reservation",
                    file=sys.stderr,
                    flush=True,
                )
                if tok:
                    with contextlib.suppress(Exception):
                        ob._remove_reservation_by_token_locked(spec_path, tok)
            else:
                print(
                    f"[launch] warn: {timeout_exc}; RPC still in-flight, fencing reservation as reconciling",
                    file=sys.stderr,
                    flush=True,
                )
                if tok:
                    with contextlib.suppress(Exception):
                        _mark_reservation_reconciling_locked(
                            spec_path,
                            ob=ob,
                            reservation_token=tok,
                            fencing_token=fencing_token,
                            reason=str(timeout_exc),
                        )
                with reconcile_lock:
                    in_flight_reconciling += 1

                def _on_reconciling_settled(
                    settled_fut: concurrent.futures.Future[Any],
                    *,
                    _lane: dict[str, Any] = lane,
                    _tok: str = tok,
                    _ft: Any = fencing_token,
                ) -> None:
                    nonlocal in_flight_reconciling
                    try:
                        try:
                            s_lane, s_conv, s_used_model, s_exc = settled_fut.result()
                        except BaseException as fut_exc:  # noqa: BLE001
                            s_lane, s_conv, s_used_model, s_exc = _lane, None, "", fut_exc
                        s_entry = s_lane["entry"]
                        s_ledger = s_lane.get("budget_ledger") or budget_ledger
                        s_handle = s_lane.get("budget_handle")
                        s_res_id = (
                            str(getattr(s_handle, "reservation_id", "") or "").strip()
                            if s_handle is not None
                            else ""
                        )
                        if s_exc is not None or s_conv is None:
                            failed_cid = str(getattr(s_exc, "conversation_id", "") or "").strip()
                            if failed_cid:
                                q_entry = ob._strip_reservation_metadata(s_entry)
                                q_entry["conversation_id"] = failed_cid
                                q_entry["status"] = "failed_post_create"
                                q_entry["error"] = str(s_exc)
                                q_entry["launch_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                                if _ft is not None:
                                    q_entry["fencing_token"] = _ft
                                if s_res_id:
                                    q_entry["budget_reservation_id"] = s_res_id
                                _commit_reconciled_record_locked(
                                    spec_path,
                                    ob=ob,
                                    proj_id=proj_id,
                                    reservation_token=_tok,
                                    fencing_token=_ft,
                                    rec=q_entry,
                                )
                            else:
                                with budget_lock:
                                    ob.budget_finalize_launch(
                                        s_ledger,
                                        s_handle,
                                        ok=False,
                                        reason=str(s_exc or "reconciling_launch_failed"),
                                    )
                                _release_reconciling_reservation_locked(
                                    spec_path,
                                    ob=ob,
                                    reservation_token=_tok,
                                    fencing_token=_ft,
                                )
                        else:
                            cid = str(s_conv["id"])
                            rec_entry = ob._strip_reservation_metadata(s_entry)
                            for stale_key in ("pcp_card_path", "pcp_card_indices", "pcp_card_error"):
                                rec_entry.pop(stale_key, None)
                            rec_entry["conversation_id"] = cid
                            rec_entry["effective_model_arg"] = s_used_model
                            rec_entry["launch_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                            rec_entry["status"] = "launched"
                            if _ft is not None:
                                rec_entry["fencing_token"] = _ft
                            if s_res_id:
                                rec_entry["budget_reservation_id"] = s_res_id
                            _commit_reconciled_record_locked(
                                spec_path,
                                ob=ob,
                                proj_id=proj_id,
                                reservation_token=_tok,
                                fencing_token=_ft,
                                rec=rec_entry,
                            )
                        if s_ledger is not None and s_ledger is not budget_ledger:
                            with contextlib.suppress(Exception):
                                s_ledger.close()
                    except Exception as settle_exc:  # noqa: BLE001
                        print(
                            f"[launch] warn: reconciling settlement failed for {_tok}: {settle_exc}",
                            file=sys.stderr,
                            flush=True,
                        )
                    finally:
                        should_close = False
                        with reconcile_lock:
                            in_flight_reconciling -= 1
                            if in_flight_reconciling <= 0 and defer_ledger_close:
                                should_close = True
                        if should_close:
                            _close_budget_ledger_if_ready()

                hung_fut.add_done_callback(_on_reconciling_settled)
            failures.append((slot_name, "", timeout_exc))
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
        close_now = False
        with reconcile_lock:
            if in_flight_reconciling <= 0:
                close_now = True
            else:
                defer_ledger_close = True
        if close_now:
            _close_budget_ledger_if_ready()

    return succeeded, failures
