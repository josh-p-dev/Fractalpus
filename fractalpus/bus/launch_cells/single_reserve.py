"""Registry reservation, pool capability event, and PlanContractV1 gate for ``cmd_launch_one``."""
from __future__ import annotations

import argparse
import json
import pathlib
import uuid
from datetime import datetime, timezone
from typing import Any

from fractalpus.bus.launch_cells import launch_facade as _lf


def reserve_launch_one_registry(
    args: argparse.Namespace,
    *,
    ob: Any,
    ctx: dict[str, Any],
) -> tuple[pathlib.Path | None, str, pathlib.Path, pathlib.Path]:
    """Reserve slot in optional ``registry_json``, record pool event, and enforce PlanContractV1."""
    lf = _lf()
    proj_id = ctx["proj_id"]
    out_dir = ctx["out_dir"]
    pcp_level = ctx["pcp_level"]
    pcp_role = ctx["pcp_role"]
    owned_globs = ctx["owned_globs"]
    raw_issue = ctx["raw_issue"]
    epic_val = ctx["epic_val"]
    pcp_parent = ctx["pcp_parent"]
    parent_issue_val = ctx["parent_issue_val"]
    resolved_cwd = ctx["resolved_cwd"]
    lane_pool_plan = ctx["lane_pool_plan"]

    reg_path: pathlib.Path | None = pathlib.Path(args.registry_json).resolve() if args.registry_json else None
    reservation_token = ""
    if reg_path is not None:
        now_dt = datetime.now(timezone.utc)
        with ob._manifest_file_lock(reg_path):
            try:
                loaded = json.loads(reg_path.read_text(encoding="utf-8-sig"))
                reg = loaded if isinstance(loaded, dict) else {"project_id": proj_id, "conversations": []}
            except FileNotFoundError:
                reg = {"project_id": proj_id, "conversations": []}
            if not reg.get("project_id") and proj_id:
                reg["project_id"] = proj_id
            convs = ob._prune_expired_reservations(ob._safe_list(reg.get("conversations")), now=now_dt)
            req_slot = str(args.slot or "")
            req_issue = str(raw_issue or "")
            req_out_dir = str(out_dir or "")
            req_parent = str(pcp_parent or "")
            idempotent_match: dict[str, Any] | None = None
            for existing in convs:
                if not isinstance(existing, dict):
                    continue
                if str(existing.get("slot") or "") != req_slot:
                    continue
                existing_issue = str(existing.get("ticket_issue") or "")
                if req_issue:
                    if existing_issue != req_issue:
                        continue
                else:
                    existing_out = str(existing.get("output_dir") or "")
                    existing_parent = str(existing.get("parent_conversation_id") or "")
                    if not (
                        (req_out_dir and existing_out == req_out_dir)
                        or (req_parent and existing_parent == req_parent)
                    ):
                        continue
                existing_status = str(existing.get("status") or "").strip().lower()
                existing_cid = str(existing.get("conversation_id") or "").strip()
                if existing_cid and existing_status in {"launched", "failed_post_create"}:
                    idempotent_match = existing
                    break
                if existing_status == "reserving":
                    idempotent_match = existing
                    break

            if idempotent_match is not None:
                reservation_token = str(idempotent_match.get("reservation_token") or "")
            else:
                candidate_entry: dict[str, Any] = {
                    "slot": args.slot,
                    "level": pcp_level,
                    "owned_globs": list(owned_globs),
                    "ticket_issue": raw_issue,
                    "output_dir": str(out_dir),
                    "done_sentinel": str(out_dir / "DONE.json"),
                    "status": "reserving",
                }
                if pcp_parent:
                    candidate_entry["parent_conversation_id"] = pcp_parent
                if parent_issue_val:
                    candidate_entry["parent_issue"] = parent_issue_val
                ob._validate_reservation_conflicts(
                    convs,
                    [candidate_entry],
                    allow_overlap=bool(getattr(args, "allow_glob_overlap", False)),
                    reject_same_slot=True,
                    now=now_dt,
                )
                res_rec = ob._make_reservation_record(
                    slot=args.slot,
                    owned_globs=owned_globs,
                    ticket_issue=raw_issue,
                    level=pcp_level,
                    parent_conversation_id=pcp_parent,
                    parent_issue=parent_issue_val,
                    output_dir=str(out_dir),
                    done_sentinel=str(out_dir / "DONE.json"),
                    now=now_dt,
                )
                reservation_token = res_rec["reservation_token"]
                convs.append(res_rec)
                reg["conversations"] = convs
                ob._atomic_write_json(reg_path, reg)

    effective_repo_root_one = resolved_cwd or pathlib.Path.cwd()
    budget_ops_dir = effective_repo_root_one / ".ops"
    if isinstance(lane_pool_plan, dict) and lane_pool_plan:
        reused_pool = bool(lane_pool_plan.get("reused_pool", False))
        saved_ms = float(lane_pool_plan.get("saved_ms") or 0.0)
        pool_effective = reused_pool and saved_ms > 0.0
        launch_one_wave = str(getattr(args, "wave_id", "") or "").strip() or None
        lf._record_launch_capability_events(
            resolved_cwd,
            capability_id="worktree_pool",
            execution_id=f"launch-one:{args.slot}:{uuid.uuid4().hex[:12]}",
            provenance={
                "selected_volume": lane_pool_plan.get("selected_volume", ""),
                "reused_pool": reused_pool,
                "saved_ms": round(saved_ms, 3),
            },
            ops_dir=budget_ops_dir,
            effective=pool_effective,
            wave_id=launch_one_wave,
            measured_benefit={"saved_ms": round(saved_ms, 3)} if pool_effective else None,
        )
    raw_ro = getattr(args, "read_only", None)
    lf._enforce_plan_contract_gate(
        repo_root=effective_repo_root_one,
        ops_dir=budget_ops_dir,
        work_id=str(getattr(args, "wave_id", "") or args.slot),
        target_paths=owned_globs,
        planned_globs=owned_globs,
        lane_count=1,
        role=pcp_role,
        contract_path=getattr(args, "plan_contract", None),
        read_only=raw_ro if isinstance(raw_ro, bool) else None,
        red_handoff=getattr(args, "red_handoff", False) is True,
        touches_architecture=getattr(args, "touches_architecture", False) is True,
        target_level=pcp_level,
        epic_issue=epic_val,
        ticket_issue=raw_issue,
    )
    return reg_path, reservation_token, effective_repo_root_one, budget_ops_dir
