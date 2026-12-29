"""Shift-card finalization, summary emission, and ``cmd_launch`` orchestrator."""
from __future__ import annotations

import argparse
import copy
import json
import pathlib
from typing import Any

from fractalpus.bus.launch_cells import launch_facade as _lf


def finalize_batch_launched_lanes(
    succeeded: list[tuple[dict[str, Any], dict[str, Any], str]],
    failures: list[tuple[str, str, BaseException]],
    *,
    args: argparse.Namespace,
    ob: Any,
    spec_path: pathlib.Path,
    proj_id: str,
    resolved_cwd: pathlib.Path | None,
    budget_ops_dir: pathlib.Path,
) -> tuple[int, list[dict[str, Any]]]:
    """Mint shift cards, record hashes/receipts, and update manifest for succeeded lanes."""
    lf = _lf()
    succeeded.sort(key=lambda item: item[0]["idx"])
    launched_records: list[dict[str, Any]] = []
    launched = 0
    for lane, conv, used_model in succeeded:
        entry = lane["entry"]
        cid = entry["conversation_id"]
        out_dir = lane["out_dir"]
        pcp_level = lane["pcp_level"]
        pcp_role = lane["pcp_role"]
        pcp_engine_role = lane["pcp_engine_role"]
        norm_bus_lvl = lane["norm_bus_lvl"]
        resolved_model = lane["resolved_model"]
        pcp_parent = lane["pcp_parent"]
        parent_issue_val = lane["parent_issue_val"]
        no_gh = lane["no_gh"]

        entry["pcp_level"] = pcp_level
        entry["pcp_role"] = pcp_role
        if pcp_role != pcp_engine_role:
            entry["composable_role"] = pcp_role

        try:
            card_out = out_dir / "pcp_card.json"
            no_central_index = bool(getattr(args, "no_central_index", False))
            effective_shifts_dir = str(args.shifts_dir or "") or (str(out_dir) if no_central_index else "")
            worker_root = pathlib.Path(lane["pool_plan"]["worktree_path"]) if lane["pool_plan"] else resolved_cwd
            card_obj, written_cards = ob.pcp_engine.mint_shift_card(
                conversation_id=cid,
                level=pcp_level,
                role=pcp_engine_role,
                slot=entry["slot"],
                title=entry["title"],
                parent_conversation_id=pcp_parent,
                workspace_root=str(worker_root) if worker_root else None,
                brief_file=str(pathlib.Path(str(entry.get("brief_path") or entry.get("brief_file") or "")).resolve()),
                child_manifest=str(entry.get("child_manifest") or ""),
                deliverable_path=entry["deliverable_path"],
                done_sentinel=entry["done_sentinel"],
                handoff_file=str(entry.get("handoff_file") or ""),
                epic_issue=lane["epic_val"],
                ticket_issue=lane["ticket_val"],
                custom_layers=list(entry.get("custom_layers") or []),
                custom_pins=list(entry.get("pcp_pins") or []),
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
                "launch_utc": entry["launch_utc"],
            }
            if isinstance(entry.get("worktree_pool"), dict):
                card_extra["worktree_pool"] = copy.deepcopy(entry["worktree_pool"])
            if ob.pcp_engine.normalize_level(pcp_level) != norm_bus_lvl:
                card_extra["level"] = pcp_level
            if pcp_role != pcp_engine_role:
                card_extra["composable_role"] = pcp_role
            if parent_issue_val:
                card_extra["parent_issue"] = parent_issue_val
            if no_gh:
                card_extra["no_gh_issue"] = True
            if entry.get("budget_reservation_id"):
                card_extra["budget_reservation_id"] = str(entry["budget_reservation_id"])
            task_family_val = ob.normalize_task_family(entry.get("task_family") or lane["epic_val"])
            if lane.get("has_pre_resolved_overlay"):
                effective_overlay = lane.get("effective_overlay")
                auto_overlay_id = str(lane.get("auto_overlay_id") or "")
            else:
                effective_overlay, auto_overlay_id = ob._resolve_auto_specialist_overlay(
                    ops_dir=budget_ops_dir,
                    role=pcp_role,
                    task_family=task_family_val,
                    tags=lane["tags"],
                    explicit_overlay=entry.get("overlay"),
                    disabled=bool(getattr(args, "no_auto_overlay", False)),
                    repo_root=resolved_cwd,
                    task_title=str(entry.get("title") or ""),
                    owned_globs=list(entry.get("owned_globs") or []),
                )
            if isinstance(lane.get("pre_dispatch_binding"), dict):
                card_extra["pre_dispatch_binding"] = lane["pre_dispatch_binding"]
                entry["pre_dispatch_binding"] = lane["pre_dispatch_binding"]
            if norm_bus_lvl == "l0":
                l0_rcpt_path, l0_rcpt = lf._emit_l0_startup_receipt(
                    ob,
                    out_dir=out_dir,
                    ops_dir=budget_ops_dir,
                    conversation_id=cid,
                    slot=entry["slot"],
                    model=used_model or resolved_model,
                    requested_model=resolved_model,
                    parent_conversation_id=pcp_parent,
                    retired_old_cid="",
                    dispatched_prompt=str(lane.get("dispatched_prompt") or lane["brief_text"]),
                    pre_dispatch_binding=lane.get("pre_dispatch_binding"),
                    launch_mode="launch",
                )
                card_extra["l0_startup_receipt_path"] = str(l0_rcpt_path)
                entry["l0_startup_receipt_path"] = str(l0_rcpt_path)
                entry["l0_startup_receipt"] = l0_rcpt
            if isinstance(effective_overlay, dict):
                if effective_overlay.get("cartridge_overlay"):
                    card_extra["cartridge_overlay"] = effective_overlay["cartridge_overlay"]
                    entry["cartridge_overlay"] = effective_overlay["cartridge_overlay"]
                if effective_overlay.get("squad_overlay"):
                    card_extra["squad_overlay"] = effective_overlay["squad_overlay"]
                    entry["squad_overlay"] = effective_overlay["squad_overlay"]
            pcp_hashes = ob._render_launch_pcp_hashes(
                card=card_obj,
                workspace_root=worker_root,
                overlay=effective_overlay,
            )
            card_extra.update(pcp_hashes)
            if pcp_hashes.get("overlay_receipt_sha256") and auto_overlay_id:
                card_extra["auto_overlay_id"] = auto_overlay_id
            pre_spec = lane.get("pre_spec_info") if isinstance(lane.get("pre_spec_info"), dict) else {}
            if pre_spec:
                card_extra.update({k: v for k, v in pre_spec.items() if k != "specialist_memory_projection"})
            else:
                spec_info = ob._record_launch_specialization(
                    ops_dir=budget_ops_dir,
                    conversation_id=cid,
                    task_text=lane["brief_text"],
                    task_family=task_family_val,
                    level=pcp_level,
                    role=pcp_role,
                    tags=lane["tags"],
                    delivered_prompt_sha256=pcp_hashes.get("prompt_sha256", ""),
                    use_jev="auto" if not bool(getattr(args, "no_jev", False)) else False,
                )
                card_extra.update(spec_info)
            pre_bind_d = lane.get("pre_dispatch_binding") if isinstance(lane.get("pre_dispatch_binding"), dict) else {}
            ov_sq_meta = effective_overlay.get("squad_overlay") if isinstance(effective_overlay, dict) else None
            canonical_sq_id = (
                str(card_extra.get("squad_id") or "").strip()
                or str(pre_bind_d.get("squad_chemistry_id") or pre_bind_d.get("squad_id") or "").strip()
                or (str(ov_sq_meta.get("squad_id") or "").strip() if isinstance(ov_sq_meta, dict) else "")
                or str(entry.get("squad_id") or "").strip()
            )
            if canonical_sq_id:
                card_extra["squad_id"] = canonical_sq_id
                entry["squad_id"] = canonical_sq_id
            rdr = ob._emit_launch_routing_receipt(
                ops_dir=budget_ops_dir,
                conversation_id=cid,
                budget_reservation_id=str(entry.get("budget_reservation_id") or ""),
                slot=entry["slot"],
                level=pcp_level,
                role=pcp_role,
                model=used_model or resolved_model,
                tags=lane["tags"],
                dispatch_policy=entry.get("dispatch_policy"),
            )
            if isinstance(rdr, dict):
                if rdr.get("receipt_id"):
                    card_extra["routing_receipt_id"] = str(rdr["receipt_id"])
                rdr_gear = str(rdr.get("active_gear") or "").strip().lower()
                if rdr_gear and rdr_gear != "unknown":
                    card_extra["active_gear"] = rdr_gear
            dp_lane = entry.get("dispatch_policy")
            if isinstance(dp_lane, dict):
                tb_info = dp_lane.get("thompson_bandit")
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
            if entry.get("sniper"):
                card_extra["sniper"] = True
                if entry.get("sniper_files"):
                    card_extra["sniper_files"] = list(entry["sniper_files"])
            ob._patch_written_shift_cards(written_cards, card_extra)

            entry.pop("pcp_card_error", None)
            entry["pcp_card_path"] = str(card_out)
            entry["pcp_card_indices"] = [str(p) for p in written_cards]

            ob._update_manifest_record_locked(
                spec_path,
                proj_id=proj_id,
                slot=entry["slot"],
                rec=entry,
                conversation_id=cid,
                require_match=True,
            )
            launched += 1
            run_state = ob._safe_dict(conv.get("state")).get("runState", "UNKNOWN")
            launched_records.append({
                "slot": entry["slot"],
                "conversation_id": cid,
                "model": used_model,
                "level": pcp_level,
                "role": pcp_role,
                "run_state": run_state,
                "status": "launched",
            })
            print(
                f"[launched] {entry['slot']} | id={cid} | model={used_model} | pcp={pcp_level}/{pcp_role} | runState={run_state}",
                flush=True,
            )
        except Exception as card_exc:
            entry["pcp_card_error"] = str(card_exc)
            try:
                ob._update_manifest_record_locked(
                    spec_path,
                    proj_id=proj_id,
                    slot=entry["slot"],
                    rec=entry,
                    conversation_id=cid,
                    require_match=True,
                )
            except Exception:
                pass
            failures.append((
                entry["slot"],
                cid,
                RuntimeError(f"Shift card failed for {entry['slot']} (id={cid}): {card_exc}"),
            ))
    return launched, launched_records


def emit_batch_summary_and_raise(
    *,
    args: argparse.Namespace,
    ob: Any,
    spec_path: pathlib.Path,
    proj_id: str,
    budget_ops_dir: pathlib.Path,
    launch_exec_id: str,
    launched: int,
    launched_records: list[dict[str, Any]],
    skipped_records: list[dict[str, Any]],
    failures: list[tuple[str, str, BaseException]],
    auction_warnings: Any,
    architect_cones_summary: dict[str, Any] | None,
    voi_summary: Any,
) -> int:
    """Optionally write registry_out, emit summary JSON & decision effect, and raise on failure."""
    lf = _lf()
    failed_records = [
        {"slot": s, "conversation_id": fcid, "status": "failed", "error": str(e)}
        for s, fcid, e in failures
    ]
    summary_payload: dict[str, Any] = {
        "ok": not failures,
        "manifest": str(spec_path),
        "launched_count": launched,
        "skipped_count": len(skipped_records),
        "failed_count": len(failed_records),
        "launched": launched_records,
        "skipped": skipped_records,
        "failed": failed_records,
    }
    if auction_warnings:
        summary_payload["conflict_cone_warnings"] = auction_warnings
    if architect_cones_summary is not None:
        summary_payload["architect_cones"] = architect_cones_summary
    if voi_summary is not None:
        summary_payload["voi_allocation"] = voi_summary
    registry_out = str(getattr(args, "registry_out", "") or "").strip()
    if registry_out:
        reg_out_path = pathlib.Path(registry_out).resolve()
        reg_out_path.parent.mkdir(parents=True, exist_ok=True)
        latest_manifest = json.loads(spec_path.read_text(encoding="utf-8-sig"))
        reg_payload = {
            "project_id": proj_id,
            "manifest": str(spec_path),
            "conversations": ob._safe_list(latest_manifest.get("conversations")),
        }
        reg_out_path.write_text(json.dumps(reg_payload, indent=2) + "\n", encoding="utf-8")

    print(f"[done] launched={launched} manifest={spec_path}", flush=True)
    print(json.dumps(summary_payload), flush=True)

    lf._emit_bus_decision_effect(
        action="cmd_launch",
        consumer_id="org_bus.batch_launch_consumer",
        activation_mechanism="fractalpus.bus.launch:cmd_launch",
        before=f"manifest:{spec_path.stem}:pending",
        after=f"launched:{launched}:failed:{len(failures)}",
        receipt_id=f"launch:{launch_exec_id}",
        effective=(launched > 0 and not failures),
        ops_dir=budget_ops_dir,
        detail={
            "manifest": str(spec_path),
            "launched_count": launched,
            "skipped_count": len(skipped_records),
            "failed_count": len(failures),
        },
    )

    if failures:
        if len(failures) == 1:
            raise failures[0][2]
        summary = "; ".join(f"{s}: {e}" for s, _fcid, e in failures)
        raise RuntimeError(f"Batch launch failed for {len(failures)} lane(s): {summary}")
    return 0
