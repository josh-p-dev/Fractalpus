"""Orchestrator for manifest-based batch ``cmd_launch``."""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
import threading
import uuid
from datetime import datetime, timezone
from typing import Any

from fractalpus.bus.launch_cells import launch_facade as _lf
from fractalpus.bus.launch_cells.batch_dispatch import execute_batch_rpcs
from fractalpus.bus.launch_cells.batch_finalize import (
    emit_batch_summary_and_raise,
    finalize_batch_launched_lanes,
)
from fractalpus.bus.launch_cells.batch_planning import run_post_reserve_planning
from fractalpus.bus.launch_cells.batch_preflight import (
    prepare_manifest_lanes_outside_lock,
    run_batch_initial_checks,
    validate_manifest_snapshot_candidates,
)
from fractalpus.bus.launch_cells.batch_reserve import reserve_manifest_lanes_locked
from fractalpus.bus.wave_cone_preflight import globs_may_overlap, normalize_cone_glob

_ACTIVE_PREFLIGHT_LOCK = threading.Lock()
_ACTIVE_PREFLIGHTS: dict[str, dict[str, Any]] = {}


def _collect_manifest_claim_scope(
    snap_pruned: list[dict[str, Any]],
    snap_target_indices: list[int],
) -> tuple[frozenset[str], tuple[str, ...]]:
    """Collect target slot names and normalized cone globs for an active preflight claim."""
    slots: set[str] = set()
    globs: list[str] = []
    seen_globs: set[str] = set()
    for idx in snap_target_indices:
        if not (0 <= idx < len(snap_pruned)):
            continue
        entry = snap_pruned[idx]
        if not isinstance(entry, dict):
            continue
        slot_name = str(entry.get("slot") or "").strip()
        if slot_name:
            slots.add(slot_name)
        raw_sources = [entry.get("owned_globs")]
        if entry.get("sniper"):
            raw_sources.append(entry.get("sniper_files"))
        for source in raw_sources:
            if not isinstance(source, (list, tuple, set, frozenset)):
                continue
            for raw_glob in source:
                try:
                    norm = normalize_cone_glob(raw_glob)
                except (ValueError, TypeError):
                    continue
                if norm not in seen_globs:
                    seen_globs.add(norm)
                    globs.append(norm)
    return frozenset(slots), tuple(globs)


def _acquire_active_preflight_claim(
    *,
    manifest_key: str,
    spec_path: pathlib.Path,
    project_id: str,
    slots: frozenset[str],
    globs: tuple[str, ...],
    allow_overlap: bool,
    ob: Any,
) -> str:
    """Register a thread-safe preflight claim and fail closed on concurrent overlap."""
    claim_token = uuid.uuid4().hex
    with _ACTIVE_PREFLIGHT_LOCK:
        for other in _ACTIVE_PREFLIGHTS.values():
            if other["manifest_key"] == manifest_key:
                continue
            other_project_id = other["project_id"]
            if project_id and other_project_id and project_id != other_project_id:
                continue
            if not allow_overlap:
                for g_a in globs:
                    for g_b in other["globs"]:
                        if globs_may_overlap(g_a, g_b):
                            raise ob.BusUserError(
                                f"Concurrent launch preflight overlap detected: manifest {spec_path} "
                                f"(glob {g_a!r}) collides with active preflight manifest {other['spec_path']} "
                                f"(glob {g_b!r}).",
                                hint="Use strictly disjoint owned_globs across concurrent manifests or pass --allow-overlap.",
                            )
                shared_slots = sorted(slots & other["slots"])
                if shared_slots:
                    raise ob.BusUserError(
                        f"Concurrent launch preflight slot collision detected: manifest {spec_path} "
                        f"(slot {shared_slots[0]!r}) collides with active preflight manifest {other['spec_path']}.",
                        hint="Use distinct slot names across concurrent manifests or wait for the active preflight to finish.",
                    )
        _ACTIVE_PREFLIGHTS[claim_token] = {
            "manifest_key": manifest_key,
            "spec_path": str(spec_path),
            "project_id": project_id,
            "slots": slots,
            "globs": globs,
        }
    return claim_token


def _release_active_preflight_claim(claim_token: str | None) -> None:
    """Release an active preflight claim by its unique token."""
    if not claim_token:
        return
    with _ACTIVE_PREFLIGHT_LOCK:
        _ACTIVE_PREFLIGHTS.pop(claim_token, None)


def _project_preflight_for_reserve(
    verified_preflight: dict[str, dict[str, Any]],
    *,
    snap_manifest: dict[str, Any],
    snap_pruned: list[dict[str, Any]],
    snap_target_indices: list[int],
    args: argparse.Namespace,
) -> dict[str, dict[str, Any]]:
    """Project verified 7-tuple ``gh_key`` entries to the 6-tuple shape expected by reserve."""
    live_by_slot: dict[str, dict[str, Any]] = {}
    for idx in snap_target_indices:
        if 0 <= idx < len(snap_pruned):
            entry = snap_pruned[idx]
            if isinstance(entry, dict):
                slot_name = str(entry.get("slot") or "").strip()
                if slot_name:
                    live_by_slot[slot_name] = entry

    projected: dict[str, dict[str, Any]] = {}
    for slot_name, pf in verified_preflight.items():
        gh_key = pf.get("gh_key")
        if isinstance(gh_key, tuple) and len(gh_key) == 7:
            (
                pcp_level,
                epic_val,
                ticket_val,
                parent_issue_val,
                no_gh,
                allow_peer_takeover,
                snap_is_hotfix,
            ) = gh_key
            live_entry = live_by_slot.get(slot_name)
            if live_entry is not None:
                live_is_hotfix = bool(
                    getattr(args, "hotfix", False)
                    or live_entry.get("hotfix")
                    or snap_manifest.get("hotfix")
                )
                if live_is_hotfix != snap_is_hotfix:
                    continue
            entry_copy = dict(pf)
            entry_copy["gh_key"] = (
                pcp_level,
                epic_val,
                ticket_val,
                parent_issue_val,
                no_gh,
                allow_peer_takeover,
            )
            entry_copy["is_hotfix"] = snap_is_hotfix
            projected[slot_name] = entry_copy
        else:
            projected[slot_name] = dict(pf)
    return projected


def cmd_launch(args: argparse.Namespace, *, org_bus_mod=None) -> int:
    """Orchestrate manifest-based batch conversation launches via cohesive launch cells."""
    lf = _lf()
    ob = lf.resolve_org_bus(org_bus_mod)
    spec_path = pathlib.Path(args.manifest).resolve()
    resolved_cwd = pathlib.Path(args.repo_root) if args.repo_root else None
    pool_disabled = lf._is_worktree_pool_disabled(args)
    ok, exit_code, cli_parent_cid, _ = run_batch_initial_checks(
        args, ob=ob, spec_path=spec_path, resolved_cwd=resolved_cwd, pool_disabled=pool_disabled,
    )
    if not ok:
        return exit_code

    allow_overlap = bool(getattr(args, "allow_glob_overlap", False))
    force_relaunch = bool(getattr(args, "force_relaunch", False))
    strict_topology = bool(getattr(args, "strict_topology", False))
    verified_preflight: dict[str, dict[str, Any]] = {}
    reserved: dict[str, Any] | None = None

    claim_token: str | None = None
    try:
        for attempt in range(3):
            snap_manifest = json.loads(spec_path.read_text(encoding="utf-8-sig"))
            if attempt == 0:
                schema_err = ob._validate_launch_manifest_schema(snap_manifest)
                if schema_err is not None:
                    lf._emit_bus_decision_effect(
                        action="cmd_launch",
                        consumer_id="org_bus.batch_launch_consumer",
                        activation_mechanism="fractalpus.bus.launch:cmd_launch",
                        before=f"manifest:{spec_path.stem}:pending",
                        after="blocked:schema_error",
                        receipt_id=f"launch:{spec_path.stem}:schema_error",
                        effective=False,
                        ops_dir=(resolved_cwd / ".ops") if resolved_cwd else None,
                        detail={"reason": "schema_error"},
                    )
                    print(json.dumps(schema_err), file=sys.stderr, flush=True)
                    return 2
            snap_proj_id = ob.resolve_project_id(args.project_id, manifest=snap_manifest, cwd=resolved_cwd)
            snap_now = datetime.now(timezone.utc)
            snap_pruned = ob._prune_expired_reservations(ob._safe_list(snap_manifest.get("conversations")), now=snap_now)
            _, snap_active_existing, snap_target_indices = ob._scan_manifest_entries(
                snap_pruned, target_slot=str(args.slot or ""), force_relaunch=force_relaunch,
            )
            if attempt == 0 and not validate_manifest_snapshot_candidates(
                ob=ob,
                snap_manifest=snap_manifest,
                snap_pruned=snap_pruned,
                snap_active_existing=snap_active_existing,
                snap_target_indices=snap_target_indices,
                snap_now=snap_now,
                cli_parent_cid=cli_parent_cid,
                allow_overlap=allow_overlap,
                strict_topology=strict_topology,
            ):
                return 2
            claim_slots, claim_globs = _collect_manifest_claim_scope(snap_pruned, snap_target_indices)
            _release_active_preflight_claim(claim_token)
            claim_token = None
            claim_token = _acquire_active_preflight_claim(
                manifest_key=str(spec_path),
                spec_path=spec_path,
                project_id=str(snap_proj_id or ""),
                slots=claim_slots,
                globs=claim_globs,
                allow_overlap=allow_overlap,
                ob=ob,
            )
            pf_rc = prepare_manifest_lanes_outside_lock(
                args,
                ob=ob,
                snap_manifest=snap_manifest,
                snap_pruned=snap_pruned,
                snap_target_indices=snap_target_indices,
                resolved_cwd=resolved_cwd,
                cli_parent_cid=cli_parent_cid,
                pool_disabled=pool_disabled,
                verified_preflight=verified_preflight,
            )
            if pf_rc is not None:
                return pf_rc
            res = reserve_manifest_lanes_locked(
                args,
                ob=ob,
                spec_path=spec_path,
                resolved_cwd=resolved_cwd,
                snap_proj_id=snap_proj_id,
                cli_parent_cid=cli_parent_cid,
                allow_overlap=allow_overlap,
                force_relaunch=force_relaunch,
                strict_topology=strict_topology,
                verified_preflight=_project_preflight_for_reserve(
                    verified_preflight,
                    snap_manifest=snap_manifest,
                    snap_pruned=snap_pruned,
                    snap_target_indices=snap_target_indices,
                    args=args,
                ),
            )
            if res["status"] == "exit":
                return int(res["exit_code"])
            if res["status"] == "reserved":
                reserved = res
                break
        else:
            raise RuntimeError(f"Manifest {spec_path} changed concurrently during launch preflight; aborting.")
    finally:
        _release_active_preflight_claim(claim_token)

    assert reserved is not None
    manifest = reserved["manifest"]
    proj_id = reserved["proj_id"]
    skipped_slots = reserved["skipped_slots"]
    prepared_lanes = reserved["prepared_lanes"]
    effective_repo_root = reserved["effective_repo_root"]
    budget_ops_dir = reserved["budget_ops_dir"]

    for slot_name, cid_val in skipped_slots:
        print(f"[skip] {slot_name} already active -> {cid_val}", flush=True)

    (
        prepared_lanes,
        architect_cones_summary,
        auction_warnings,
        voi_summary,
        voi_skipped_records,
        launch_exec_id,
    ) = run_post_reserve_planning(
        args,
        ob=ob,
        spec_path=spec_path,
        resolved_cwd=resolved_cwd,
        manifest=manifest,
        prepared_lanes=prepared_lanes,
        effective_repo_root=effective_repo_root,
        budget_ops_dir=budget_ops_dir,
        allow_overlap=allow_overlap,
    )
    succeeded, failures = execute_batch_rpcs(
        prepared_lanes,
        args=args,
        ob=ob,
        spec_path=spec_path,
        proj_id=proj_id,
        resolved_cwd=resolved_cwd,
        effective_repo_root=effective_repo_root,
        budget_ops_dir=budget_ops_dir,
        cli_parent_cid=cli_parent_cid,
        architect_cones_summary=architect_cones_summary,
    )
    skipped_records = [
        {"slot": slot_name, "conversation_id": cid_val, "status": "skipped"}
        for slot_name, cid_val in skipped_slots
    ] + voi_skipped_records
    launched, launched_records = finalize_batch_launched_lanes(
        succeeded,
        failures,
        args=args,
        ob=ob,
        spec_path=spec_path,
        proj_id=proj_id,
        resolved_cwd=resolved_cwd,
        budget_ops_dir=budget_ops_dir,
    )
    return emit_batch_summary_and_raise(
        args=args,
        ob=ob,
        spec_path=spec_path,
        proj_id=proj_id,
        budget_ops_dir=budget_ops_dir,
        launch_exec_id=launch_exec_id,
        launched=launched,
        launched_records=launched_records,
        skipped_records=skipped_records,
        failures=failures,
        auction_warnings=auction_warnings,
        architect_cones_summary=architect_cones_summary,
        voi_summary=voi_summary,
    )
