"""Phase 3 locked reservation, PlanContractV1 gate, and post-reserve planning for ``cmd_launch``."""
from __future__ import annotations

import argparse
import copy
import json
import pathlib
import sys
from datetime import datetime, timedelta, timezone
from typing import Any

from fractalpus.bus.launch_cells import launch_facade as _lf


def reserve_manifest_lanes_locked(
    args: argparse.Namespace,
    *,
    ob: Any,
    spec_path: pathlib.Path,
    resolved_cwd: pathlib.Path | None,
    snap_proj_id: str,
    cli_parent_cid: str,
    allow_overlap: bool,
    force_relaunch: bool,
    strict_topology: bool,
    verified_preflight: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Reload manifest under lock, re-validate, enforce PlanContractV1, and persist reservations.

    Returns a dict with ``status`` in ``{"reserved", "retry", "exit"}``.
    """
    lf = _lf()
    with ob._manifest_file_lock(spec_path):
        manifest = json.loads(spec_path.read_text(encoding="utf-8-sig"))
        reloaded_schema_err = ob._validate_launch_manifest_schema(manifest)
        if reloaded_schema_err is not None:
            lf._emit_bus_decision_effect(
                action="cmd_launch",
                consumer_id="org_bus.batch_launch_consumer",
                activation_mechanism="fractalpus.bus.launch:cmd_launch",
                before=f"manifest:{spec_path.stem}:pending",
                after="blocked:schema_error",
                receipt_id=f"launch:{spec_path.stem}:schema_error",
                effective=False,
                ops_dir=(resolved_cwd / ".ops") if resolved_cwd else None,
                detail={"reason": "reloaded_schema_error"},
            )
            print(json.dumps(reloaded_schema_err), file=sys.stderr, flush=True)
            return {"status": "exit", "exit_code": 2}
        proj_id = (
            ob.resolve_project_id(args.project_id, manifest=manifest, cwd=resolved_cwd)
            if not snap_proj_id
            else (str(manifest.get("project_id") or "").strip() or snap_proj_id)
        )
        if args.project_id:
            proj_id = snap_proj_id
        manifest["project_id"] = proj_id
        now_dt = datetime.now(timezone.utc)
        pruned_convs = ob._prune_expired_reservations(ob._safe_list(manifest.get("conversations")), now=now_dt)

        skipped_slots, active_existing, target_indices = ob._scan_manifest_entries(
            pruned_convs,
            target_slot=str(args.slot or ""),
            force_relaunch=force_relaunch,
        )

        target_slot_str = str(args.slot or "")
        reconciling_indices: set[int] = set()
        for idx, rec_entry in enumerate(pruned_convs):
            if not isinstance(rec_entry, dict):
                continue
            if str(rec_entry.get("status") or "").strip().lower() != "reconciling":
                continue
            rec_slot = str(rec_entry.get("slot") or "").strip()
            is_target = (not target_slot_str) or (rec_slot == target_slot_str)
            if is_target:
                raise ValueError(
                    f"Slot {rec_slot!r} has an active reconciling timed-out reservation "
                    f"(fencing_token={rec_entry.get('fencing_token')!r}); "
                    "wait for settlement before retrying."
                )
            reconciling_indices.add(idx)
            reconciling_holder = ob._expand_entry_ownership_for_conflict(copy.deepcopy(rec_entry))
            reconciling_holder["status"] = "reserving"
            reconciling_holder["reserve_expires_utc"] = (
                now_dt + timedelta(seconds=3600)
            ).strftime("%Y-%m-%dT%H:%M:%SZ")
            active_existing.append(reconciling_holder)
        if reconciling_indices:
            target_indices = [idx for idx in target_indices if idx not in reconciling_indices]

        candidate_entries: list[dict[str, Any]] = []
        prepared_lanes: list[dict[str, Any]] = []
        for idx in target_indices:
            live_entry = pruned_convs[idx]
            slot_name = str(live_entry["slot"])
            tags = list(live_entry.get("tags") or [])
            inferred_lvl, _ = ob._infer_level_and_role(
                slot=slot_name, tags=tags, title=live_entry.get("title", ""),
            )
            raw_pcp_level = str(live_entry.get("level") or inferred_lvl)
            norm_bus_lvl = ob.normalize_bus_level(raw_pcp_level)
            pcp_level = ob._format_level_display(norm_bus_lvl)
            if live_entry.get("sniper") and not live_entry.get("level"):
                norm_bus_lvl = "l3"
                pcp_level = "L3"
            parent_issue_val = str(live_entry.get("parent_issue") or manifest.get("parent_issue") or "").strip()
            raw_epic = str(
                live_entry.get("epic_issue")
                or live_entry.get("epic")
                or manifest.get("epic_issue")
                or manifest.get("epic")
                or ""
            ).strip()
            ticket_val = str(
                live_entry.get("ticket_issue")
                or live_entry.get("issue")
                or manifest.get("ticket_issue")
                or manifest.get("issue")
                or ""
            ).strip()
            epic_val = raw_epic or parent_issue_val
            is_l3 = norm_bus_lvl == "l3"
            explicit_no_gh = bool(args.no_gh_issue or live_entry.get("no_gh_issue") or manifest.get("no_gh_issue"))
            no_gh = bool(explicit_no_gh or ((not is_l3) and parent_issue_val and not ticket_val))
            allow_peer_takeover = bool(args.allow_peer_takeover or live_entry.get("allow_peer_takeover"))
            live_gh_key = (pcp_level, epic_val, ticket_val, parent_issue_val, no_gh, allow_peer_takeover)

            pf = verified_preflight.get(slot_name)
            live_brief_path = str(live_entry.get("brief_path") or live_entry.get("brief_file") or "").strip()
            live_goal_key = (
                live_entry.get("goal_directive"),
                live_entry.get("goal"),
                live_entry.get("goal_mode"),
            )
            live_contract_key = (
                live_entry.get("role"),
                tuple(live_entry.get("owned_globs") or ()),
                live_entry.get("read_only"),
                tuple(live_entry.get("tags") or ()),
                live_entry.get("touches_architecture"),
            )
            if (
                pf is None
                or pf["gh_key"] != live_gh_key
                or pf["brief_path"] != live_brief_path
                or pf.get("goal_key") != live_goal_key
                or pf.get("lane_contract_key") != live_contract_key
            ):
                return {"status": "retry"}

            entry = copy.deepcopy(live_entry)
            for pop_key in (
                "worktree_pool",
                "dispatch_policy",
                "effective_concurrency_cap",
                "l0_goal_applied",
                "l0_goal_line_1",
                "l0_goal_source",
            ):
                entry.pop(pop_key, None)
            pf_entry = pf["entry"]
            for k in (
                "done_sentinel",
                "deliverable_path",
                "tags",
                "sniper_files",
                "owned_globs",
                "model",
                "dispatch_policy",
                "effective_concurrency_cap",
                "worktree_pool",
                "l0_goal_applied",
                "l0_goal_line_1",
                "l0_goal_source",
            ):
                if k in pf_entry:
                    entry[k] = copy.deepcopy(pf_entry[k])

            if entry.get("sniper") and not str(entry.get("role") or "").strip():
                entry["role"] = "builder"

            cand_entry = dict(entry)
            cand_entry["status"] = "reserving"
            cand_entry["level"] = pf["pcp_level"]
            if cand_entry.get("sniper") and not str(cand_entry.get("role") or "").strip():
                cand_entry["role"] = "builder"
            if pf["ticket_val"]:
                cand_entry["ticket_issue"] = pf["ticket_val"]
            if pf["parent_issue_val"]:
                cand_entry["parent_issue"] = pf["parent_issue_val"]
            cand_pcid = str(
                cand_entry.get("parent_conversation_id")
                or cand_entry.get("parent_cid")
                or cli_parent_cid
                or manifest.get("parent_conversation_id")
                or manifest.get("parent_cid")
                or ""
            ).strip()
            if cand_pcid:
                cand_entry["parent_conversation_id"] = cand_pcid
            if pf["out_dir"]:
                cand_entry["output_dir"] = str(pf["out_dir"])
            candidate_entries.append(cand_entry)

            prepared_lanes.append({
                "idx": idx,
                "original_entry": copy.deepcopy(live_entry),
                "entry": entry,
                "out_dir": pf["out_dir"],
                "brief_text": pf["brief_text"],
                "pool_plan": pf["pool_plan"],
                "tags": list(pf["tags"]),
                "norm_bus_lvl": pf["norm_bus_lvl"],
                "pcp_level": pf["pcp_level"],
                "pcp_role": pf["pcp_role"] or ("builder" if entry.get("sniper") else ""),
                "pcp_engine_role": pf["pcp_engine_role"],
                "parent_issue_val": pf["parent_issue_val"],
                "epic_val": pf["epic_val"],
                "ticket_val": pf["ticket_val"],
                "no_gh": pf["no_gh"],
                "resolved_model": pf["resolved_model"],
                "manifest_parent_cid": str(
                    manifest.get("parent_conversation_id") or manifest.get("parent_cid") or ""
                ),
            })

        ob._validate_reservation_conflicts(
            active_existing,
            candidate_entries,
            allow_overlap=allow_overlap,
            reject_same_slot=False,
            now=now_dt,
        )

        topology_warnings = ob.evaluate_manifest_topology({
            "epic_issue": manifest.get("epic_issue", ""),
            "parent_issue": manifest.get("parent_issue", ""),
            "conversations": active_existing + candidate_entries,
        })
        if topology_warnings:
            print(json.dumps({"topology_warnings": topology_warnings}), file=sys.stderr, flush=True)
            if strict_topology:
                return {"status": "exit", "exit_code": 2}

        if not prepared_lanes:
            empty_ops_dir = (
                (resolved_cwd / ".ops")
                if resolved_cwd
                else (
                    pathlib.Path(str(manifest["repo_root"])) / ".ops"
                    if str(manifest.get("repo_root") or "").strip()
                    else pathlib.Path.cwd() / ".ops"
                )
            )
            if not skipped_slots:
                err_payload = {
                    "ok": False,
                    "manifest": str(spec_path),
                    "error": "No lanes launched (0 launched, 0 skipped).",
                    "slot": str(args.slot or ""),
                    "launched_count": 0,
                    "skipped_count": 0,
                }
                lf._emit_bus_decision_effect(
                    action="cmd_launch",
                    consumer_id="org_bus.batch_launch_consumer",
                    activation_mechanism="fractalpus.bus.launch:cmd_launch",
                    before=f"manifest:{spec_path.stem}:pending",
                    after="launched:0:skipped:0",
                    receipt_id=f"launch:{spec_path.stem}:empty",
                    effective=False,
                    ops_dir=empty_ops_dir,
                    detail={"manifest": str(spec_path), "launched_count": 0, "skipped_count": 0},
                )
                print(json.dumps(err_payload), file=sys.stderr, flush=True)
                return {"status": "exit", "exit_code": 2}
            skipped_records = [
                {"slot": slot_name, "conversation_id": cid_val, "status": "skipped"}
                for slot_name, cid_val in skipped_slots
            ]
            for slot_name, cid_val in skipped_slots:
                print(f"[skip] {slot_name} already active -> {cid_val}", flush=True)
            print(f"[done] launched=0 manifest={spec_path}", flush=True)
            summary_payload = {
                "ok": True,
                "manifest": str(spec_path),
                "launched_count": 0,
                "skipped_count": len(skipped_records),
                "failed_count": 0,
                "launched": [],
                "skipped": skipped_records,
                "failed": [],
            }
            lf._emit_bus_decision_effect(
                action="cmd_launch",
                consumer_id="org_bus.batch_launch_consumer",
                activation_mechanism="fractalpus.bus.launch:cmd_launch",
                before=f"manifest:{spec_path.stem}:pending",
                after=f"launched:0:skipped:{len(skipped_records)}",
                receipt_id=f"launch:{spec_path.stem}:skipped",
                effective=False,
                ops_dir=empty_ops_dir,
                detail={"manifest": str(spec_path), "launched_count": 0, "skipped_count": len(skipped_records)},
            )
            print(json.dumps(summary_payload), flush=True)
            return {"status": "exit", "exit_code": 0}

        effective_repo_root = (
            resolved_cwd
            or (pathlib.Path(str(manifest["repo_root"])) if str(manifest.get("repo_root") or "").strip() else pathlib.Path.cwd())
        )
        budget_ops_dir = effective_repo_root / ".ops"
        all_manifest_globs: list[str] = []
        for ln in prepared_lanes:
            ent = ln.get("entry") if isinstance(ln.get("entry"), dict) else {}
            for g in (ent.get("owned_globs") or ()):
                gs = str(g).strip()
                if gs and gs not in all_manifest_globs:
                    all_manifest_globs.append(gs)
        manifest_work_id = str(
            manifest.get("work_id")
            or manifest.get("wave_id")
            or getattr(args, "wave_id", "")
            or spec_path.stem
        ).strip()
        manifest_contract_path = manifest.get("plan_contract_path") or getattr(args, "plan_contract", None)
        manifest_red_handoff = (manifest.get("red_handoff") is True) or (getattr(args, "red_handoff", False) is True)
        manifest_touches_arch = manifest.get("touches_architecture") is True
        raw_tags = manifest.get("tags")
        manifest_tags = (
            {str(t).strip().lower() for t in raw_tags if str(t).strip()}
            if isinstance(raw_tags, list)
            else set()
        )
        all_scout_roles = bool(prepared_lanes) and all(
            str(ln.get("pcp_role") or "").strip().lower() in lf._READ_ONLY_SCOUT_ROLES for ln in prepared_lanes
        )
        manifest_no_gh = bool(
            args.no_gh_issue
            or manifest.get("no_gh_issue")
            or (prepared_lanes and all(bool(ln.get("no_gh")) for ln in prepared_lanes))
        )
        raw_enforce_gate = manifest.get("enforce_plan_contract_gate")
        manifest_enforce_gate: bool | None = raw_enforce_gate if isinstance(raw_enforce_gate, bool) else None
        raw_read_only = manifest.get("read_only")
        if len(prepared_lanes) > 1:
            if raw_read_only is False:
                effective_read_only: bool | None = False
            elif raw_read_only is True or ("read-only" in manifest_tags):
                effective_read_only = (
                    all_scout_roles
                    and not all_manifest_globs
                    and not manifest_touches_arch
                )
            elif all_scout_roles and not manifest_touches_arch:
                effective_read_only = None
            else:
                effective_read_only = False
        elif raw_read_only is None:
            effective_read_only = None
        else:
            effective_read_only = (
                (raw_read_only is True)
                and all_scout_roles
                and not all_manifest_globs
                and not manifest_touches_arch
            )
        lf._enforce_plan_contract_gate(
            repo_root=effective_repo_root,
            ops_dir=budget_ops_dir,
            work_id=manifest_work_id,
            target_paths=all_manifest_globs,
            planned_globs=all_manifest_globs,
            lane_count=len(prepared_lanes),
            role=str(prepared_lanes[0].get("pcp_role", "")) if (len(prepared_lanes) == 1 or all_scout_roles) else "",
            contract_path=manifest_contract_path,
            read_only=effective_read_only,
            red_handoff=manifest_red_handoff,
            touches_architecture=manifest_touches_arch,
            target_level=(
                str(prepared_lanes[0].get("pcp_level", ""))
                if prepared_lanes
                and all(
                    str(ln.get("pcp_level", "")).strip().lower() == str(prepared_lanes[0].get("pcp_level", "")).strip().lower()
                    for ln in prepared_lanes
                )
                else ""
            ),
            epic_issue=str(manifest.get("epic_issue") or (prepared_lanes[0].get("epic_val", "") if prepared_lanes else "")),
            ticket_issue=str(prepared_lanes[0].get("ticket_val", "")) if len(prepared_lanes) == 1 else "",
            enforce_plan_contract_gate=manifest_enforce_gate,
            no_gh_issue=manifest_no_gh,
            all_scout_roles=all_scout_roles,
        )

        reserved_convs = list(pruned_convs)
        meta_obj = manifest.get("metadata") if isinstance(manifest.get("metadata"), dict) else {}
        raw_next_ft = meta_obj.get("next_fencing_token", 1)
        try:
            next_fencing_token = max(1, int(raw_next_ft))
        except (TypeError, ValueError):
            next_fencing_token = 1
        for existing_c in pruned_convs:
            if isinstance(existing_c, dict) and existing_c.get("fencing_token") is not None:
                try:
                    next_fencing_token = max(next_fencing_token, int(existing_c["fencing_token"]) + 1)
                except (TypeError, ValueError):
                    pass

        for lane in prepared_lanes:
            res_pcid = str(
                lane["entry"].get("parent_conversation_id")
                or lane["entry"].get("parent_cid")
                or cli_parent_cid
                or lane["manifest_parent_cid"]
                or ""
            ).strip()
            res_rec = ob._make_reservation_record(
                slot=lane["entry"]["slot"],
                owned_globs=list(lane["entry"].get("owned_globs") or []),
                ticket_issue=lane["ticket_val"],
                level=lane["pcp_level"],
                parent_conversation_id=res_pcid,
                parent_issue=lane["parent_issue_val"],
                output_dir=str(lane["out_dir"]),
                done_sentinel=str(lane["entry"].get("done_sentinel") or (lane["out_dir"] / "DONE.json")),
                now=now_dt,
                base_entry=lane["original_entry"],
            )
            fencing_token = next_fencing_token
            next_fencing_token += 1
            res_rec["fencing_token"] = fencing_token
            lane["fencing_token"] = fencing_token
            lane["reservation_token"] = res_rec["reservation_token"]
            reserved_convs[lane["idx"]] = res_rec
        if not isinstance(manifest.get("metadata"), dict):
            manifest["metadata"] = {}
        manifest["metadata"]["next_fencing_token"] = next_fencing_token
        manifest["conversations"] = reserved_convs
        ob._atomic_write_json(spec_path, manifest)

    return {
        "status": "reserved",
        "manifest": manifest,
        "proj_id": proj_id,
        "skipped_slots": skipped_slots,
        "prepared_lanes": prepared_lanes,
        "effective_repo_root": effective_repo_root,
        "budget_ops_dir": budget_ops_dir,
    }
