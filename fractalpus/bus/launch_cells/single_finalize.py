"""Shift-card finalization, L0 rotation, and entrypoints for ``cmd_launch_one``."""
from __future__ import annotations

import argparse
import concurrent.futures
import copy
import json
import os
import pathlib
import sys
import time
from collections.abc import Callable
from typing import Any

from fractalpus.bus.launch_cells import launch_facade as _lf
from fractalpus.bus.launch_cells.single_dispatch import dispatch_launch_one_lane
from fractalpus.bus.launch_cells.single_prepare import prepare_launch_one_context
from fractalpus.bus.launch_cells.single_reserve import reserve_launch_one_registry

SPECIALIZATION_TIMEOUT_S = 1.5


def _timed_call(fn: Callable[[], Any]) -> tuple[Any, float]:
    """Execute ``fn`` and return ``(result, elapsed_ms)``."""
    t0 = time.perf_counter()
    res = fn()
    return res, round((time.perf_counter() - t0) * 1000.0, 2)


def _run_concurrent_finalize_steps(
    *,
    render_hashes_fn: Callable[[], Any],
    emit_receipt_fn: Callable[[], Any],
    record_spec_fn: Callable[[], Any] | None,
    specialization_timeout_s: float = SPECIALIZATION_TIMEOUT_S,
) -> tuple[dict[str, Any], float, Any, float, dict[str, Any], float, bool]:
    """Run hashes, routing receipt, and optional specialization concurrently.

    Uses ``executor.shutdown(wait=False, cancel_futures=True)`` so a stalled
    optional remote specialization call cannot block finalize persistence past
    ``specialization_timeout_s``.
    """
    task_count = 3 if record_spec_fn is not None else 2
    t_start = time.perf_counter()
    executor = concurrent.futures.ThreadPoolExecutor(
        max_workers=task_count,
        thread_name_prefix="launch-finalize",
    )
    pcp_hashes: dict[str, Any] = {}
    fin_pcp_hashes_ms = 0.0
    rdr: Any = None
    fin_routing_receipt_ms = 0.0
    spec_info: dict[str, Any] = {}
    fin_specialization_ms = 0.0
    spec_timed_out = False
    try:
        fut_hashes = executor.submit(_timed_call, render_hashes_fn)
        fut_receipt = executor.submit(_timed_call, emit_receipt_fn)
        fut_spec = (
            executor.submit(_timed_call, record_spec_fn)
            if record_spec_fn is not None
            else None
        )

        raw_hashes, fin_pcp_hashes_ms = fut_hashes.result()
        if isinstance(raw_hashes, dict):
            pcp_hashes = raw_hashes

        rdr, fin_routing_receipt_ms = fut_receipt.result()

        if fut_spec is not None:
            remaining = max(0.0, float(specialization_timeout_s) - (time.perf_counter() - t_start))
            try:
                raw_spec, fin_specialization_ms = fut_spec.result(timeout=remaining)
                if isinstance(raw_spec, dict):
                    spec_info = raw_spec
            except concurrent.futures.TimeoutError:
                spec_timed_out = True
                fin_specialization_ms = round((time.perf_counter() - t_start) * 1000.0, 2)
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    return (
        pcp_hashes,
        fin_pcp_hashes_ms,
        rdr,
        fin_routing_receipt_ms,
        spec_info,
        fin_specialization_ms,
        spec_timed_out,
    )


def finalize_launch_one_lane(
    args: argparse.Namespace,
    *,
    ob: Any,
    ctx: dict[str, Any],
    disp: dict[str, Any],
    reg_path: pathlib.Path | None,
    budget_ops_dir: pathlib.Path,
) -> int:
    """Mint shift card, record hashes/receipts, retire predecessor L0, emit summary JSON."""
    t_finalize_start = time.perf_counter()
    lf = _lf()
    cid = disp["cid"]
    used_model = disp["used_model"]
    launch_utc = disp["launch_utc"]
    rec = disp["rec"]
    brief_text = disp["brief_text"]
    dispatched_prompt = disp["dispatched_prompt"]
    pre_dispatch_binding = disp["pre_dispatch_binding"]
    effective_overlay = disp["pre_effective_overlay"]
    auto_overlay_id = disp["pre_auto_overlay_id"]
    pre_spec_one = disp["pre_spec_one"]

    proj_id = ctx["proj_id"]
    out_dir = ctx["out_dir"]
    tags = ctx["tags"]
    norm_bus_lvl = ctx["norm_bus_lvl"]
    pcp_level = ctx["pcp_level"]
    pcp_role = ctx["pcp_role"]
    pcp_engine_role = ctx["pcp_engine_role"]
    pcp_parent = ctx["pcp_parent"]
    parent_issue_val = ctx["parent_issue_val"]
    epic_val = ctx["epic_val"]
    raw_issue = ctx["raw_issue"]
    is_no_gh = ctx["is_no_gh"]
    is_sniper = ctx["is_sniper"]
    sniper_files = ctx["sniper_files"]
    raw_owned_globs = ctx["raw_owned_globs"]
    resolved_model = ctx["resolved_model"]
    launch_dispatch_policy = ctx["launch_dispatch_policy"]
    l0_goal_meta = ctx["l0_goal_meta"]
    retire_old_cid = ctx["retire_old_cid"]
    resolved_cwd = ctx["resolved_cwd"]
    lane_pool_plan = ctx["lane_pool_plan"]
    worktree_pool_meta = ctx["worktree_pool_meta"]
    sniper_worktree = ctx.get("sniper_worktree")
    handoff_from_cid = ctx["handoff_from_cid"]
    handoff_synthesis_summary = ctx["handoff_synthesis_summary"]

    card_out = out_dir / "pcp_card.json"
    no_central_index = bool(getattr(args, "no_central_index", False))
    effective_shifts_dir = str(args.shifts_dir or "") or (str(out_dir) if no_central_index else "")
    if lane_pool_plan:
        worker_root = pathlib.Path(lane_pool_plan["worktree_path"])
    elif isinstance(sniper_worktree, dict) and sniper_worktree.get("worktree_path"):
        worker_root = pathlib.Path(sniper_worktree["worktree_path"])
    else:
        worker_root = resolved_cwd
    card_obj, written_cards = ob.pcp_engine.mint_shift_card(
        conversation_id=cid,
        level=pcp_level,
        role=pcp_engine_role,
        slot=args.slot,
        title=args.title,
        parent_conversation_id=pcp_parent,
        workspace_root=str(worker_root) if worker_root else None,
        brief_file=(
            str(pathlib.Path(args.brief_file).resolve())
            if str(getattr(args, "brief_file", "") or "").strip()
            else (
                str(pathlib.Path(args.handoff_file).resolve())
                if str(getattr(args, "handoff_file", "") or "").strip()
                else ""
            )
        ),
        child_manifest=args.child_manifest,
        deliverable_path=str(out_dir / "deliverable.md"),
        done_sentinel=str(out_dir / "DONE.json"),
        handoff_file=args.handoff_file,
        epic_issue=epic_val,
        ticket_issue=raw_issue,
        custom_layers=list(args.custom_layer or []),
        custom_pins=list(args.pcp_pin or []),
        output_card=card_out,
        shifts_dir=effective_shifts_dir or None,
        strict_index=True,
    )
    written_cards = ob._index_shift_card_to_central_dir(
        card_obj,
        written_cards,
        ws_root=resolved_cwd,
        explicit_shifts_dir=str(args.shifts_dir or ""),
        no_central_index=no_central_index,
    )
    lf._register_launch_card_hint(
        conversation_id=cid,
        card_path=card_out,
        level=pcp_level,
        role=pcp_role,
        shifts_dir=effective_shifts_dir,
        output_dir=str(out_dir),
        workspace_root=str(worker_root or ""),
        no_central_index=no_central_index,
    )
    card_extra: dict[str, Any] = {
        "model": used_model or resolved_model,
        "requested_model": resolved_model,
        "effective_model_arg": used_model,
        "launch_utc": launch_utc,
    }
    if worktree_pool_meta:
        card_extra["worktree_pool"] = copy.deepcopy(worktree_pool_meta)
    if isinstance(sniper_worktree, dict) and sniper_worktree.get("worktree_path"):
        card_extra["worktree_path"] = str(sniper_worktree["worktree_path"])
        if sniper_worktree.get("branch"):
            card_extra["branch"] = str(sniper_worktree["branch"])
        card_extra["sniper_worktree"] = copy.deepcopy(sniper_worktree)
    if pcp_parent:
        card_extra["parent_conversation_id"] = pcp_parent
    if ob.pcp_engine.normalize_level(pcp_level) != norm_bus_lvl:
        card_extra["level"] = pcp_level
    if pcp_role != pcp_engine_role:
        card_extra["composable_role"] = pcp_role
    if parent_issue_val:
        card_extra["parent_issue"] = parent_issue_val
    if is_no_gh:
        card_extra["no_gh_issue"] = True
    if rec.get("budget_reservation_id"):
        card_extra["budget_reservation_id"] = str(rec["budget_reservation_id"])
    task_family_val = ob.normalize_task_family(epic_val)
    if pre_dispatch_binding:
        card_extra["pre_dispatch_binding"] = pre_dispatch_binding
        rec["pre_dispatch_binding"] = pre_dispatch_binding
    if isinstance(effective_overlay, dict):
        if effective_overlay.get("cartridge_overlay"):
            card_extra["cartridge_overlay"] = effective_overlay["cartridge_overlay"]
            rec["cartridge_overlay"] = effective_overlay["cartridge_overlay"]
        if effective_overlay.get("squad_overlay"):
            card_extra["squad_overlay"] = effective_overlay["squad_overlay"]
            rec["squad_overlay"] = effective_overlay["squad_overlay"]
    is_dry_run = bool(getattr(args, "dry_run", False))
    pcp_hashes: dict[str, Any] = {}
    fin_pcp_hashes_ms = 0.0
    rdr: Any = None
    fin_routing_receipt_ms = 0.0
    spec_info: dict[str, Any] = {}
    fin_specialization_ms = 0.0
    spec_timed_out = False
    if not is_dry_run:
        pre_prompt_sha = str((pre_dispatch_binding or {}).get("prompt_sha256") or "")
        budget_res_id = str(rec.get("budget_reservation_id") or "")
        slot_val = args.slot
        use_jev_val: str | bool = "auto" if not bool(getattr(args, "no_jev", False)) else False
        eff_model_val = used_model or resolved_model
        record_spec_fn = (
            None
            if pre_spec_one
            else lambda: ob._record_launch_specialization(
                ops_dir=budget_ops_dir,
                conversation_id=cid,
                task_text=brief_text,
                task_family=task_family_val,
                level=pcp_level,
                role=pcp_role,
                tags=tags,
                delivered_prompt_sha256=pre_prompt_sha,
                use_jev=use_jev_val,
            )
        )
        (
            pcp_hashes,
            fin_pcp_hashes_ms,
            rdr,
            fin_routing_receipt_ms,
            spec_info,
            fin_specialization_ms,
            spec_timed_out,
        ) = _run_concurrent_finalize_steps(
            render_hashes_fn=lambda: ob._render_launch_pcp_hashes(
                card=card_obj,
                workspace_root=worker_root,
                overlay=effective_overlay,
            ),
            emit_receipt_fn=lambda: ob._emit_launch_routing_receipt(
                ops_dir=budget_ops_dir,
                conversation_id=cid,
                budget_reservation_id=budget_res_id,
                slot=slot_val,
                level=pcp_level,
                role=pcp_role,
                model=eff_model_val,
                tags=tags,
                dispatch_policy=launch_dispatch_policy,
            ),
            record_spec_fn=record_spec_fn,
            specialization_timeout_s=SPECIALIZATION_TIMEOUT_S,
        )
    card_extra.update(pcp_hashes)
    if pcp_hashes.get("overlay_receipt_sha256") and auto_overlay_id:
        card_extra["auto_overlay_id"] = auto_overlay_id
    if pre_spec_one:
        card_extra.update({k: v for k, v in pre_spec_one.items() if k != "specialist_memory_projection"})
    elif spec_info:
        card_extra.update(spec_info)
    ov_sq_one = effective_overlay.get("squad_overlay") if isinstance(effective_overlay, dict) else None
    canonical_sq_one = (
        str(card_extra.get("squad_id") or "").strip()
        or str((pre_dispatch_binding or {}).get("squad_chemistry_id") or (pre_dispatch_binding or {}).get("squad_id") or "").strip()
        or (str(ov_sq_one.get("squad_id") or "").strip() if isinstance(ov_sq_one, dict) else "")
        or str(getattr(args, "squad_id", "") or "").strip()
    )
    if canonical_sq_one:
        card_extra["squad_id"] = canonical_sq_one
        rec["squad_id"] = canonical_sq_one
    if isinstance(rdr, dict):
        if rdr.get("receipt_id"):
            card_extra["routing_receipt_id"] = str(rdr["receipt_id"])
        rdr_gear = str(rdr.get("active_gear") or "").strip().lower()
        if rdr_gear and rdr_gear != "unknown":
            card_extra["active_gear"] = rdr_gear
    if isinstance(launch_dispatch_policy, dict):
        tb_info = launch_dispatch_policy.get("thompson_bandit")
        if isinstance(tb_info, dict):
            ctx_key = str(tb_info.get("context_key") or "").strip()
            parts = ctx_key.split("|") if ctx_key else []
            if len(parts) == 4:
                if parts[2]:
                    card_extra.setdefault("complexity_bucket", parts[2])
                if parts[3]:
                    card_extra.setdefault("repo_stack", parts[3])
            if tb_info.get("complexity_bucket"):
                card_extra["complexity_bucket"] = str(tb_info["complexity_bucket"])
            if tb_info.get("repo_stack"):
                card_extra["repo_stack"] = str(tb_info["repo_stack"])
    if is_sniper:
        card_extra["sniper"] = True
        if sniper_files:
            card_extra["sniper_files"] = list(sniper_files)
    if l0_goal_meta:
        card_extra["goal_mode"] = True
        card_extra["l0_goal_line_1"] = l0_goal_meta["line_1"]
    if handoff_from_cid:
        card_extra["handoff_from_cid"] = handoff_from_cid
    if handoff_synthesis_summary:
        card_extra["handoff_synthesis"] = dict(handoff_synthesis_summary)

    rec["pcp_level"] = pcp_level
    rec["pcp_role"] = pcp_role
    if pcp_role != pcp_engine_role:
        rec["composable_role"] = pcp_role
    rec["pcp_card_path"] = str(card_out)
    rec["pcp_card_indices"] = [str(p) for p in written_cards]

    if retire_old_cid:
        try:
            retire_res = ob.retire_conversation_tree(
                retire_old_cid,
                archive=True,
                recursive=False,
                shifts_dir=str(getattr(args, "shifts_dir", "") or ""),
                repo_root=str(resolved_cwd or ""),
            )
            rec["retired_previous_l0"] = {
                "conversation_id": retire_old_cid,
                "ok": True,
                "result": retire_res,
            }
        except Exception as exc:
            rec["retired_previous_l0"] = {
                "conversation_id": retire_old_cid,
                "ok": False,
                "error": str(exc),
            }

    if norm_bus_lvl == "l0":
        l0_rcpt_path, l0_rcpt = lf._emit_l0_startup_receipt(
            ob,
            out_dir=out_dir,
            ops_dir=budget_ops_dir,
            conversation_id=cid,
            slot=args.slot,
            model=used_model or resolved_model,
            requested_model=resolved_model,
            parent_conversation_id=pcp_parent,
            retired_old_cid=retire_old_cid,
            predecessor_retirement=rec.get("retired_previous_l0"),
            dispatched_prompt=dispatched_prompt,
            pre_dispatch_binding=pre_dispatch_binding,
            launch_mode="launch-one",
        )
        rec["l0_startup_receipt_path"] = str(l0_rcpt_path)
        rec["l0_startup_receipt"] = l0_rcpt
        card_extra["l0_startup_receipt_path"] = str(l0_rcpt_path)

    if norm_bus_lvl == "l2" and len(raw_owned_globs) >= 1 and all("*" not in g for g in raw_owned_globs):
        rec["warning"] = "SNIPER_FAST_PATH_RECOMMENDED"

    finalize_total_ms = round((time.perf_counter() - t_finalize_start) * 1000.0, 2)
    phase_timings_ms: dict[str, Any] = {}
    outer_timings = getattr(args, "_launch_phase_timings_ms", None)
    if isinstance(outer_timings, dict):
        phase_timings_ms.update(outer_timings)
    prep_timings = ctx.get("phase_timings_ms")
    if isinstance(prep_timings, dict):
        phase_timings_ms["prepare"] = dict(prep_timings)
    disp_timings = disp.get("phase_timings_ms")
    if isinstance(disp_timings, dict):
        phase_timings_ms["dispatch"] = dict(disp_timings)
    cb_timings = (pre_dispatch_binding or {}).get("phase_timings_ms")
    if isinstance(cb_timings, dict):
        phase_timings_ms["context_binding"] = dict(cb_timings)
    phase_timings_ms["finalize"] = {
        "pcp_hashes_ms": fin_pcp_hashes_ms,
        "routing_receipt_ms": fin_routing_receipt_ms,
        "specialization_ms": fin_specialization_ms,
        "specialization_timed_out": spec_timed_out,
        "finalize_total_ms": finalize_total_ms,
    }
    launch_start_perf = getattr(args, "_launch_start_perf", None)
    if isinstance(launch_start_perf, (int, float)):
        phase_timings_ms["total_ms"] = round((time.perf_counter() - launch_start_perf) * 1000.0, 2)
    else:
        phase_timings_ms["total_ms"] = round(
            float((prep_timings or {}).get("prepare_total_ms") or 0.0)
            + float((disp_timings or {}).get("dispatch_total_ms") or 0.0)
            + finalize_total_ms,
            2,
        )
    rec["phase_timings_ms"] = phase_timings_ms

    # Coalesce shift-card patch and locked manifest update to one call each per lane.
    ob._patch_written_shift_cards(written_cards, card_extra)
    if reg_path is not None:
        ob._update_manifest_record_locked(
            reg_path,
            proj_id=proj_id,
            slot=args.slot,
            rec=rec,
            conversation_id=cid,
            require_match=True,
        )

    lf._emit_bus_decision_effect(
        action="cmd_launch_one",
        consumer_id="org_bus.single_launch_consumer",
        activation_mechanism="fractalpus.bus.launch:cmd_launch_one",
        before=f"slot:{args.slot}:pending",
        after=f"launched:{cid}",
        receipt_id=f"launch_one:{cid}",
        effective=True,
        ops_dir=budget_ops_dir,
        detail={
            "slot": str(args.slot),
            "level": pcp_level,
            "role": pcp_role,
            "phase_timings_ms": phase_timings_ms,
        },
    )

    print(json.dumps(rec), flush=True)
    return 0


def _cmd_launch_one_impl(args: argparse.Namespace, *, ob: Any) -> int:
    """Orchestrate single-conversation launch via prepare, reserve, dispatch, and finalize cells."""
    ctx = prepare_launch_one_context(args, ob=ob)
    if "exit_code" in ctx:
        return int(ctx["exit_code"])
    reg_path, reservation_token, effective_repo_root_one, budget_ops_dir = reserve_launch_one_registry(
        args, ob=ob, ctx=ctx,
    )
    disp = dispatch_launch_one_lane(
        args,
        ob=ob,
        ctx=ctx,
        reg_path=reg_path,
        reservation_token=reservation_token,
        effective_repo_root_one=effective_repo_root_one,
        budget_ops_dir=budget_ops_dir,
    )
    return finalize_launch_one_lane(
        args,
        ob=ob,
        ctx=ctx,
        disp=disp,
        reg_path=reg_path,
        budget_ops_dir=budget_ops_dir,
    )


def cmd_launch_one(args: argparse.Namespace, *, org_bus_mod=None) -> int:
    """Single-conversation launch entrypoint with optional daemon fast-spawn delegation."""
    lf = _lf()
    ob = lf.resolve_org_bus(org_bus_mod)
    if lf._is_l0_launch_args(args):
        use_fast_spawn = False
        explicit_fast_spawn = False
    else:
        raw_fast_spawn_env = str(os.environ.get("FRACTALPUS_FAST_SPAWN", "") or "").strip().lower()
        env_disabled = raw_fast_spawn_env in ("0", "false", "no", "off")
        no_fast_spawn = bool(getattr(args, "no_fast_spawn", False))
        explicit_fast_spawn = (
            bool(getattr(args, "fast_spawn", False))
            or raw_fast_spawn_env in ("1", "true", "yes", "on")
        ) and not no_fast_spawn and not env_disabled
        if explicit_fast_spawn:
            use_fast_spawn = True
        else:
            try:
                from fractalpus.bus.fast_spawn import is_fast_spawn_enabled

                use_fast_spawn = bool(is_fast_spawn_enabled(args))
            except Exception:
                use_fast_spawn = not no_fast_spawn and not env_disabled
    if use_fast_spawn:
        can_use_fast_spawn = explicit_fast_spawn
        if not can_use_fast_spawn:
            has_full_rpc_flags = bool(
                str(getattr(args, "handoff_from_cid", "") or "").strip()
                or str(getattr(args, "retire_old_cid", "") or "").strip()
                or str(getattr(args, "registry_json", "") or "").strip()
            )
            if not has_full_rpc_flags:
                try:
                    from fractalpus.bus.daemon import is_daemon_alive

                    repo_root_raw = str(getattr(args, "repo_root", "") or "").strip()
                    state_path_raw = str(getattr(args, "daemon_state", "") or "").strip() or None
                    can_use_fast_spawn = bool(
                        is_daemon_alive(
                            state_path=state_path_raw,
                            repo_root=pathlib.Path(repo_root_raw) if repo_root_raw else None,
                        )
                    )
                except Exception:
                    can_use_fast_spawn = False
        if can_use_fast_spawn:
            try:
                from fractalpus.bus.fast_spawn import handle_launch_one_fast_spawn

                return handle_launch_one_fast_spawn(args, ob=ob)
            except Exception as exc:
                print(
                    f"[fast-spawn] warn: fallback to standard launch ({type(exc).__name__}: {exc})",
                    file=sys.stderr,
                    flush=True,
                )
    with lf._launch_io_memo_scope(ob):
        return lf._cmd_launch_one_impl(args, ob=ob)
