"""Phase 1 & Phase 2 preflight checks and lane preparation for batch ``cmd_launch``."""
from __future__ import annotations

import argparse
import copy
import json
import pathlib
import sys
from datetime import datetime
from typing import Any

from fractalpus.bus.launch_cells import launch_facade as _lf
from fractalpus.bus.launch_cells.preflight_freshness_guard import check_launch_preflight
from fractalpus.bus.wave_cone_preflight import run_wave_cone_preflight


def run_batch_initial_checks(
    args: argparse.Namespace,
    *,
    ob: Any,
    spec_path: pathlib.Path,
    resolved_cwd: pathlib.Path | None,
    pool_disabled: bool,
) -> tuple[bool, int, str, bool]:
    """Run pre-launch disk guard and optional explicit parent CID check.

    Returns ``(ok, exit_code, cli_parent_cid, allow_unverified_parent)``.
    """
    lf = _lf()
    dg_ok, _ = lf._enforce_prelaunch_disk_guard(
        [resolved_cwd, spec_path.parent, pathlib.Path.cwd()],
        warn_gb=getattr(args, "disk_warn_gb", None),
        block_gb=getattr(args, "disk_block_gb", None),
        ignore_disk_guard=bool(getattr(args, "ignore_disk_guard", False)),
        disable_worktree_pool=pool_disabled,
        repo_root=resolved_cwd,
        org_bus_mod=ob,
    )
    if not dg_ok:
        lf._emit_bus_decision_effect(
            action="cmd_launch",
            consumer_id="org_bus.batch_launch_consumer",
            activation_mechanism="fractalpus.bus.launch:cmd_launch",
            before=f"manifest:{spec_path.stem}:pending",
            after="blocked:disk_guard",
            receipt_id=f"launch:{spec_path.stem}:disk_guard",
            effective=False,
            ops_dir=(resolved_cwd / ".ops") if resolved_cwd else None,
            detail={"reason": "disk_guard_block"},
        )
        return False, 2, "", False
    cli_parent_cid = str(getattr(args, "parent_cid", "") or "").strip()
    allow_unverified_parent = bool(getattr(args, "allow_unverified_parent", False))
    if cli_parent_cid and cli_parent_cid.lower() != "human":
        repo_root_str = str(getattr(args, "repo_root", "") or "").strip()
        val_shifts_dir = ob.pcp_engine.resolve_shifts_dir(
            ws_root=pathlib.Path(repo_root_str) if repo_root_str else None,
            explicit_shifts_dir=str(getattr(args, "shifts_dir", "") or "") or None,
        )
        ok_p, err_p = ob._validate_explicit_parent_cid(
            cli_parent_cid,
            shifts_dir=val_shifts_dir,
            allow_unverified=allow_unverified_parent,
        )
        if not ok_p:
            print(err_p, file=sys.stderr, flush=True)
            return False, 2, cli_parent_cid, allow_unverified_parent
    return True, 0, cli_parent_cid, allow_unverified_parent


def validate_manifest_snapshot_candidates(
    *,
    ob: Any,
    snap_manifest: dict[str, Any],
    snap_pruned: list[dict[str, Any]],
    snap_active_existing: list[dict[str, Any]],
    snap_target_indices: list[int],
    snap_now: datetime,
    cli_parent_cid: str,
    allow_overlap: bool,
    strict_topology: bool,
) -> bool:
    """Pre-check reservation conflicts and strict topology before reading briefs or calling gh.

    Returns ``True`` if validation passes, or ``False`` when blocked by strict topology (exit 2).
    """
    snap_candidates: list[dict[str, Any]] = []
    for idx in snap_target_indices:
        cand_entry = copy.deepcopy(snap_pruned[idx])
        if cand_entry.get("sniper"):
            sfiles = ob.validate_sniper_scope(list(cand_entry.get("sniper_files") or []))
            cand_entry["sniper_files"] = sfiles
            cand_entry["owned_globs"] = list(dict.fromkeys(list(cand_entry.get("owned_globs") or []) + sfiles))
        elif cand_entry.get("owned_globs"):
            try:
                cand_entry["owned_globs"] = [
                    ob.normalize_owned_glob(str(g)) for g in cand_entry["owned_globs"] if str(g).strip()
                ]
            except ValueError as exc:
                raise ob.BusUserError(
                    str(exc),
                    hint="Use repo-relative POSIX globs (no absolute paths or '..').",
                ) from exc
        cand_entry["status"] = "reserving"
        if not str(cand_entry.get("level") or "").strip():
            if cand_entry.get("sniper"):
                cand_entry["level"] = "L3"
            else:
                inf_lvl, _ = ob._infer_level_and_role(
                    slot=str(cand_entry.get("slot") or ""),
                    tags=list(cand_entry.get("tags") or []),
                    title=str(cand_entry.get("title") or ""),
                )
                cand_entry["level"] = ob._format_level_display(ob.normalize_bus_level(inf_lvl))
        if cand_entry.get("sniper") and not str(cand_entry.get("role") or "").strip():
            cand_entry["role"] = "builder"
        if not str(cand_entry.get("parent_conversation_id") or cand_entry.get("parent_cid") or "").strip():
            snap_pcid = str(
                cli_parent_cid
                or snap_manifest.get("parent_conversation_id")
                or snap_manifest.get("parent_cid")
                or ""
            ).strip()
            if snap_pcid:
                cand_entry["parent_conversation_id"] = snap_pcid
        if not str(cand_entry.get("parent_issue") or "").strip():
            snap_pi = str(snap_manifest.get("parent_issue") or "").strip()
            if snap_pi:
                cand_entry["parent_issue"] = snap_pi
        snap_candidates.append(cand_entry)
    cone_receipt = run_wave_cone_preflight(
        snap_active_existing + snap_candidates,
        allow_overlap=allow_overlap,
    )
    snap_manifest["wave_cone_preflight"] = cone_receipt.to_dict()
    freshness_by_slot: dict[str, dict[str, Any]] = {}
    cache_root = pathlib.Path(".ops") / "github_living_cache"
    for cand_entry in snap_candidates:
        cand_issue = str(
            cand_entry.get("ticket_issue") or cand_entry.get("issue") or ""
        ).strip()
        cand_globs = list(cand_entry.get("owned_globs") or [])
        if cand_issue or cand_globs:
            slot_key = str(cand_entry.get("slot") or cand_issue or "unknown")
            freshness_by_slot[slot_key] = check_launch_preflight(
                cand_issue or slot_key,
                cand_globs,
                snap_active_existing,
                cache_root,
            )
    if freshness_by_slot:
        snap_manifest["preflight_freshness"] = freshness_by_slot
    if not cone_receipt.ok and not allow_overlap:
        init_flag = bool(cone_receipt.init_py_contentions)
        raise ob.BusUserError(
            f"Wave-plan conflict-cone preflight failed closed: "
            f"{len(cone_receipt.conflict_pairs)} conflict pair(s), "
            f"init_py_contention={init_flag} ({cone_receipt.elapsed_ms:.2f}ms).",
            hint="Use strictly disjoint owned_globs or pass --allow-overlap.",
        )
    ob._validate_reservation_conflicts(
        snap_active_existing,
        snap_candidates,
        allow_overlap=allow_overlap,
        reject_same_slot=False,
        now=snap_now,
    )
    snap_topology_warnings = ob.evaluate_manifest_topology({
        "epic_issue": snap_manifest.get("epic_issue", ""),
        "parent_issue": snap_manifest.get("parent_issue", ""),
        "conversations": snap_active_existing + snap_candidates,
    })
    if snap_topology_warnings and strict_topology:
        print(json.dumps({"topology_warnings": snap_topology_warnings}), file=sys.stderr, flush=True)
        return False
    return True


def prepare_manifest_lanes_outside_lock(
    args: argparse.Namespace,
    *,
    ob: Any,
    snap_manifest: dict[str, Any],
    snap_pruned: list[dict[str, Any]],
    snap_target_indices: list[int],
    resolved_cwd: pathlib.Path | None,
    cli_parent_cid: str,
    pool_disabled: bool,
    verified_preflight: dict[str, dict[str, Any]],
) -> int | None:
    """Prepare candidate metadata and run GitHub binding/fairness checks outside manifest lock.

    Returns an exit code (e.g. 2) on hard disk-guard block, or ``None`` on success.
    """
    lf = _lf()
    snap_parent_cid = str(
        snap_manifest.get("parent_conversation_id") or snap_manifest.get("parent_cid") or ""
    )
    for idx in snap_target_indices:
        snap_raw_entry = snap_pruned[idx]
        lane_contract_key = (
            snap_raw_entry.get("role"),
            tuple(snap_raw_entry.get("owned_globs") or ()),
            snap_raw_entry.get("read_only"),
            tuple(snap_raw_entry.get("tags") or ()),
            snap_raw_entry.get("touches_architecture"),
        )
        entry = copy.deepcopy(snap_raw_entry)
        slot_name = str(entry["slot"])
        out_dir, done_sentinel_str = ob._validate_and_resolve_output_dir(
            str(entry.get("output_dir") or ""),
            slot=slot_name,
            repo_root=resolved_cwd,
            shifts_dir=str(getattr(args, "shifts_dir", "") or ""),
            raw_done_sentinel=str(entry.get("done_sentinel") or ""),
        )
        out_dir.mkdir(parents=True, exist_ok=True)
        entry["output_dir"] = str(out_dir)
        entry["done_sentinel"] = done_sentinel_str
        entry["deliverable_path"] = str(entry.get("deliverable_path") or (out_dir / "deliverable.md"))
        brief_path_str = str(entry.get("brief_path") or entry.get("brief_file") or "").strip()
        if not brief_path_str:
            raise ValueError(f"Manifest entry {slot_name!r} is missing required brief_path/brief_file")
        brief_text = pathlib.Path(brief_path_str).read_text(encoding="utf-8")

        tags = list(entry.get("tags") or [])
        inferred_lvl, inferred_role = ob._infer_level_and_role(
            slot=slot_name, tags=tags, title=entry.get("title", ""),
        )
        raw_pcp_level = str(entry.get("level") or inferred_lvl)
        norm_bus_lvl = ob.normalize_bus_level(raw_pcp_level)
        pcp_level = ob._format_level_display(norm_bus_lvl)
        pcp_role = ob.normalize_composable_role(str(entry.get("role") or inferred_role))
        if entry.get("sniper"):
            sfiles = ob.validate_sniper_scope(list(entry.get("sniper_files") or []))
            entry["sniper_files"] = sfiles
            entry["owned_globs"] = list(dict.fromkeys(list(entry.get("owned_globs") or []) + sfiles))
            if not str(entry.get("level") or "").strip():
                norm_bus_lvl = "l3"
                pcp_level = "L3"
            if not str(entry.get("role") or "").strip():
                pcp_role = "builder"
        elif entry.get("owned_globs"):
            try:
                entry["owned_globs"] = [ob.normalize_owned_glob(str(g)) for g in entry["owned_globs"] if str(g).strip()]
            except ValueError as exc:
                raise ob.BusUserError(
                    str(exc),
                    hint="Use repo-relative POSIX globs (no absolute paths or '..').",
                ) from exc

        pcp_engine_role = ob._map_role_for_pcp_engine(pcp_role)
        valid_pcp_roles = set(getattr(ob.pcp_engine, "VALID_ROLES", ("coordinator", "researcher", "builder", "skeptic")))
        if pcp_role not in valid_pcp_roles and pcp_role not in {ob.normalize_composable_role(t) for t in tags}:
            tags.append(pcp_role)
            entry["tags"] = tags

        parent_issue_val = str(entry.get("parent_issue") or snap_manifest.get("parent_issue") or "").strip()
        raw_epic = str(
            entry.get("epic_issue")
            or entry.get("epic")
            or snap_manifest.get("epic_issue")
            or snap_manifest.get("epic")
            or ""
        ).strip()
        ticket_val = str(
            entry.get("ticket_issue")
            or entry.get("issue")
            or snap_manifest.get("ticket_issue")
            or snap_manifest.get("issue")
            or ""
        ).strip()
        epic_val = raw_epic or parent_issue_val
        is_l3 = norm_bus_lvl == "l3"
        explicit_no_gh = bool(args.no_gh_issue or entry.get("no_gh_issue") or snap_manifest.get("no_gh_issue"))
        no_gh = bool(explicit_no_gh or ((not is_l3) and parent_issue_val and not ticket_val))
        allow_peer_takeover = bool(args.allow_peer_takeover or entry.get("allow_peer_takeover"))

        is_hotfix = bool(getattr(args, "hotfix", False) or entry.get("hotfix") or snap_manifest.get("hotfix"))
        gh_key = (pcp_level, epic_val, ticket_val, parent_issue_val, no_gh, allow_peer_takeover, is_hotfix)
        prev_pf = verified_preflight.get(slot_name)
        if prev_pf is None or prev_pf["gh_key"] != gh_key:
            ob._enforce_gh_issue_binding(
                slot=slot_name,
                level=pcp_level,
                epic_issue=epic_val,
                ticket_issue=ticket_val,
                parent_issue=parent_issue_val,
                no_gh_issue=no_gh,
                hotfix=is_hotfix,
                cwd=resolved_cwd,
            )
            ob._enforce_peer_swarm_fairness(
                slot=slot_name,
                level=pcp_level,
                ticket_issue=ticket_val,
                no_gh_issue=no_gh,
                allow_peer_takeover=allow_peer_takeover,
                cwd=resolved_cwd,
            )

        raw_entry_goal = entry.get("goal_directive")
        if raw_entry_goal is None:
            if entry.get("goal") is not None:
                raw_entry_goal = entry.get("goal")
            elif entry.get("goal_mode") is True:
                raw_entry_goal = True
        if raw_entry_goal is not None and raw_entry_goal is not False and norm_bus_lvl != "l0":
            raise ValueError("--goal is strictly restricted to L0 conversations (--level L0).")

        entry.pop("l0_goal_applied", None)
        entry.pop("l0_goal_line_1", None)
        entry.pop("l0_goal_source", None)

        if bool(entry.get("auto_role_layer") or snap_manifest.get("auto_role_layer")):
            brief_text = ob.build_dry_role_prompt(brief_text, level=pcp_level, role=pcp_role)
        cap_header = ob._format_capability_hints_header(resolved_cwd, task_context=brief_text[:500])
        if cap_header:
            brief_text = lf.prepend_preserving_leading_slash_command(cap_header, brief_text)
        rsi_root = resolved_cwd or pathlib.Path.cwd()
        pre_rsi_brief = brief_text
        brief_text = ob._enrich_brief_with_rsi(
            repo_root=rsi_root,
            ops_dir=rsi_root / ".ops",
            slot=slot_name,
            level=pcp_level,
            role=pcp_role,
            owned_globs=list(entry.get("owned_globs") or []),
            tags=tags,
            brief_text=brief_text,
            wave_id=str(snap_manifest.get("wave_id") or "") or None,
        )
        brief_text = lf.preserve_leading_slash_command_across(pre_rsi_brief, brief_text)
        lane_parent_cid = str(
            entry.get("parent_conversation_id")
            or entry.get("parent_cid")
            or cli_parent_cid
            or snap_parent_cid
            or ob._resolve_env_parent_cid()
        ).strip()
        entry.pop("worktree_pool", None)
        lane_pool_plan = lf._resolve_lane_worktree_pool(
            resolved_cwd or pathlib.Path.cwd(),
            slot=slot_name,
            execution_id=str(snap_manifest.get("wave_id") or "") or slot_name,
            disabled=pool_disabled,
        )
        if isinstance(lane_pool_plan, dict) and lane_pool_plan:
            ok, _ = lf._enforce_prelaunch_disk_guard(
                [lane_pool_plan["selected_writable_base"]],
                warn_gb=getattr(args, "disk_warn_gb", None),
                block_gb=getattr(args, "disk_block_gb", None),
                ignore_disk_guard=bool(getattr(args, "ignore_disk_guard", False)),
                worktree_pool_plan=lane_pool_plan,
                org_bus_mod=ob,
            )
            if not ok:
                return 2
            if lane_pool_plan.get("spilled_over") is True:
                lf._emit_worktree_pool_spillover_notice(
                    lane_pool_plan,
                    repo_root=resolved_cwd or pathlib.Path.cwd(),
                )
            pool_brief = lf._format_lane_pool_brief_section(lane_pool_plan) + "\n" + lf._worker_setup(lane_pool_plan)
            if pool_brief:
                brief_text = f"{brief_text.rstrip()}\n\n{pool_brief}\n"
            pool_meta = lf._extract_worktree_pool_metadata(lane_pool_plan)
            if pool_meta:
                entry["worktree_pool"] = pool_meta
        brief_text = lf._append_push_closeout_mandate(brief_text, parent_cid=lane_parent_cid)

        raw_lane_model = entry.get("model")
        explicit_lane_model = "" if raw_lane_model is None else str(raw_lane_model).strip()
        entry.pop("dispatch_policy", None)
        entry.pop("effective_concurrency_cap", None)
        resolved_model, dispatch_policy = lf._route_launch_model(
            ob,
            pcp_level,
            pcp_role,
            explicit=explicit_lane_model,
            tags=tags,
            cwd=resolved_cwd,
            title=str(entry.get("title") or ""),
            brief_text=brief_text,
            owned_globs=list(entry.get("owned_globs") or []),
            slot=slot_name,
            epic=epic_val,
        )
        if not str(resolved_model or "").strip():
            from fractalpus.config_loader import load_config, resolve_model

            cfg = load_config(resolved_cwd)
            tier_key = norm_bus_lvl if norm_bus_lvl in ("l0", "l1", "l2", "l3") else "worker"
            resolved_model = str(resolve_model(tier_key, cfg=cfg) or "").strip()
        if norm_bus_lvl == "l0":
            brief_text, lane_goal_meta = lf.apply_l0_goal_prompt(
                brief_text,
                level=pcp_level,
                allow_l0=True,
                cwd=resolved_cwd,
                explicit_goal=raw_entry_goal if raw_entry_goal is not False else None,
                title=str(entry.get("title") or ""),
                configured_l0_model=resolved_model,
            )
            if lane_goal_meta:
                entry["l0_goal_applied"] = True
                entry["l0_goal_line_1"] = lane_goal_meta["line_1"]
                entry["l0_goal_source"] = lane_goal_meta["source"]
        entry["model"] = resolved_model
        if dispatch_policy:
            entry["dispatch_policy"] = dispatch_policy
            at_info = dispatch_policy.get("auto_transmission")
            if isinstance(at_info, dict):
                print(
                    f"[auto-transmission] gear={at_info.get('gear')} model={at_info.get('selected_model')} via {at_info.get('source')}",
                    file=sys.stderr,
                )
            rec_c = dispatch_policy.get("recommended_concurrency")
            if dispatch_policy.get("codel_drop") or (isinstance(rec_c, int) and rec_c >= 1):
                entry["effective_concurrency_cap"] = int(rec_c) if isinstance(rec_c, int) and rec_c >= 1 else 1

        verified_preflight[slot_name] = {
            "gh_key": gh_key,
            "goal_key": (entry.get("goal_directive"), entry.get("goal"), entry.get("goal_mode")),
            "lane_contract_key": lane_contract_key,
            "entry": entry,
            "out_dir": out_dir,
            "brief_path": brief_path_str,
            "brief_text": brief_text,
            "pool_plan": lane_pool_plan,
            "tags": tags,
            "norm_bus_lvl": norm_bus_lvl,
            "pcp_level": pcp_level,
            "pcp_role": pcp_role,
            "pcp_engine_role": pcp_engine_role,
            "parent_issue_val": parent_issue_val,
            "epic_val": epic_val,
            "ticket_val": ticket_val,
            "no_gh": no_gh,
            "resolved_model": resolved_model,
            "manifest_parent_cid": snap_parent_cid,
        }
    return None
