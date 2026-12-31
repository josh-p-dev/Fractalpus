"""Pre-launch safety, PlanContractV1, disk, and AST conflict cone gates."""
from __future__ import annotations

import json
import os
import pathlib
import sys
import threading
from typing import Any

from fractalpus.bus.launch_cells import launch_facade as _lf


def _is_plan_contract_gate_enabled(
    repo_root: pathlib.Path,
    ops_dir: pathlib.Path | None,
    *,
    explicit_override: bool | None = None,
) -> bool:
    """Resolve ``planning.enforce_plan_contract_gate`` from explicit override or repo configs.

    Checks in precedence order:
      1. ``<ops_dir>/fractalpus.json`` (if ``ops_dir`` is provided)
      2. ``<repo_root>/.ops/fractalpus.json``
      3. ``<repo_root>/fractalpus.config.json``

    Defaults to ``True`` (fail-closed) when no config file sets the boolean flag.
    """
    if explicit_override is not None:
        return bool(explicit_override)
    candidates: list[pathlib.Path] = []
    if ops_dir is not None:
        candidates.append(pathlib.Path(ops_dir) / "fractalpus.json")
    candidates.append(pathlib.Path(repo_root) / ".ops" / "fractalpus.json")
    candidates.append(pathlib.Path(repo_root) / "fractalpus.config.json")
    seen: set[str] = set()
    for cfg_path in candidates:
        key = os.path.normcase(str(cfg_path))
        if key in seen:
            continue
        seen.add(key)
        if not cfg_path.is_file():
            continue
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError, ValueError):
            continue
        if isinstance(data, dict):
            planning = data.get("planning")
            if isinstance(planning, dict):
                flag = planning.get("enforce_plan_contract_gate")
                if isinstance(flag, bool):
                    return flag
    return True


def _enforce_plan_contract_gate(
    *,
    repo_root: pathlib.Path,
    ops_dir: pathlib.Path | None,
    work_id: str,
    target_paths: list[str] | tuple[str, ...],
    planned_globs: list[str] | tuple[str, ...],
    lane_count: int = 1,
    role: str = "",
    contract_path: str | pathlib.Path | None = None,
    read_only: bool | None = None,
    red_handoff: bool = False,
    touches_architecture: bool = False,
    caller_level: str = "",
    target_level: str = "",
    epic_issue: str = "",
    ticket_issue: str = "",
    enforce_plan_contract_gate: bool | None = None,
    no_gh_issue: bool = False,
    all_scout_roles: bool = False,
) -> dict[str, Any]:
    """Pre-RPC PlanContractV1 gate (outside enrichment, before budget reserve).

    Non-blocking / advisory for:
      - repos or manifests with ``planning.enforce_plan_contract_gate: false``,
      - L1 -> L2 Feature Lead dispatches,
      - dispatches with a `plan.md` present in repo_root or ops_dir, or
      - dispatches bound to a GitHub Epic issue.
    Blocks arbitrary un-planned multi-lane (>1) or new-organ/architectural launches
    without a valid sealed PlanContractV1 unless strictly read-only scout, single-lane
    coherent fix, or RED shift handoff.
    Never blocks purely on integer file count (Programs vs Intelligence).
    """
    if not _is_plan_contract_gate_enabled(
        repo_root,
        ops_dir,
        explicit_override=enforce_plan_contract_gate,
    ):
        return {"ok": True, "skipped": True, "reason": "plan_contract_gate_disabled"}

    from fractalpus.planner_council.contract import (
        default_contract_path,
        is_new_package_or_organ,
        normalize_repo_path,
        verify_plan_contract,
    )

    norm_paths = sorted({normalize_repo_path(p) for p in (*target_paths, *planned_globs) if str(p).strip()})
    norm_role = str(role or "").strip().lower()
    norm_caller_lvl = str(caller_level or "").strip().lower()
    norm_target_lvl = str(target_level or "").strip().lower()
    explicit_not_read_only = read_only is False
    is_scout_role_exempt = (
        (not explicit_not_read_only)
        and touches_architecture is not True
        and (norm_role in _lf()._READ_ONLY_SCOUT_ROLES or all_scout_roles)
        and (lane_count <= 1 or no_gh_issue)
    )
    is_read_only_manifest = (read_only is True) and not norm_paths and touches_architecture is not True
    is_read_only_scout = is_scout_role_exempt or is_read_only_manifest
    is_red_handoff = red_handoff is True
    if is_read_only_scout:
        return {"ok": True, "skipped": True, "reason": "read_only_scout"}
    if is_red_handoff:
        return {"ok": True, "skipped": True, "reason": "red_shift_handoff"}
    if norm_target_lvl == "l2" or (norm_caller_lvl == "l1" and norm_target_lvl in ("", "l2")):
        return {
            "ok": True,
            "skipped": True,
            "advisory": True,
            "reason": "l1_to_l2_advisory",
        }
    has_plan_md = (repo_root / "plan.md").is_file() or (
        ops_dir is not None and (pathlib.Path(ops_dir) / "plan.md").is_file()
    )
    if has_plan_md:
        return {
            "ok": True,
            "skipped": True,
            "advisory": True,
            "reason": "plan_md_present",
        }
    if str(epic_issue or "").strip():
        return {
            "ok": True,
            "skipped": True,
            "advisory": True,
            "reason": "github_epic_bound",
        }

    is_multi_lane = int(lane_count) > 1
    has_repo_tree = (repo_root / "fractalpus").is_dir() or (repo_root / ".git").exists()
    has_new_organ = any(is_new_package_or_organ(p, repo_root=repo_root) for p in norm_paths) if has_repo_tree else False
    from fractalpus.routing.canonical_router import evaluate_semantic_coupling_route

    semantic_route = evaluate_semantic_coupling_route(
        norm_paths,
        repo_root=repo_root if has_repo_tree else None,
        lane_count=lane_count,
        touches_architecture=(touches_architecture is True),
    )
    needs_contract = (
        is_multi_lane
        or has_new_organ
        or (touches_architecture is True)
        or semantic_route.requires_planner_council
    )
    if not needs_contract:
        return {
            "ok": True,
            "skipped": True,
            "reason": "fast_path_within_threshold",
            "semantic_route": semantic_route.topology,
            "coupling_score": semantic_route.coupling_score,
            "intelligence_source": semantic_route.intelligence_source,
        }

    eff_contract_path: pathlib.Path
    if contract_path is not None and str(contract_path).strip():
        eff_contract_path = pathlib.Path(contract_path)
    else:
        eff_contract_path = default_contract_path(repo_root, work_id)

    ver = verify_plan_contract(
        eff_contract_path,
        target_paths=target_paths,
        planned_globs=planned_globs,
        expected_work_id=work_id if work_id else None,
    )
    if not ver.ok:
        missing_str = ", ".join(ver.missing_requirements) if ver.missing_requirements else ver.reason
        raise RuntimeError(
            f"PLAN_CONTRACT_REQUIRED: launch blocked before budget/resource reservation "
            f"(work_id={work_id!r}, contract={eff_contract_path}, reason={ver.reason}, "
            f"missing=[{missing_str}])"
        )
    return {"ok": True, "skipped": False, "reason": ver.reason, "contract_sha256": ver.contract_sha256}


def _run_preflight_architect_cones(
    repo_root: str | pathlib.Path | None,
    prepared_lanes: list[dict[str, Any]],
    *,
    max_depth: int = 3,
    timeout_s: float | None = None,
) -> dict[str, Any] | None:
    """Run fail-open, bounded-timeout AST conflict cone validation across >=2 lanes."""
    if not repo_root:
        return None
    root_path = pathlib.Path(repo_root)
    if not root_path.exists():
        return None
    lanes_spec: list[dict[str, Any]] = []
    total_pruned = 0
    for lane in prepared_lanes or []:
        if not isinstance(lane, dict):
            continue
        entry = lane.get("entry") if isinstance(lane.get("entry"), dict) else lane
        slot = str(entry.get("slot") or lane.get("slot") or "").strip()
        raw_globs = [str(g).strip() for g in (entry.get("owned_globs") or []) if str(g).strip()]
        filtered_globs, pruned_globs = _lf()._filter_preflight_cone_globs(raw_globs)
        total_pruned += len(pruned_globs)
        if slot and filtered_globs:
            lanes_spec.append({"lane": slot, "owned_globs": filtered_globs})
    if total_pruned:
        print(
            f"[architect-cones] note: pruned {total_pruned} excluded/overbroad glob(s) from preflight scan",
            file=sys.stderr,
            flush=True,
        )
    if len(lanes_spec) < 2:
        return None

    eff_timeout_s = _lf()._resolve_preflight_cones_timeout_s(timeout_s)
    result_box: dict[str, Any] = {}

    def _run_cones() -> None:
        try:
            from fractalpus.architect.ast_conflict_cones import analyze_conflict_cones

            result_box["report"] = analyze_conflict_cones(
                root_path,
                lanes_spec,
                exclude_tests=True,
                max_depth=max_depth,
            )
        except Exception as exc:  # noqa: BLE001 - fail-open preflight worker
            result_box["error"] = exc

    worker = threading.Thread(
        target=_run_cones,
        name="preflight-architect-cones",
        daemon=True,
    )
    worker.start()
    worker.join(timeout=eff_timeout_s)
    if worker.is_alive():
        print(
            f"[architect-cones] warn: preflight timed out after {eff_timeout_s:.1f}s; failing open",
            file=sys.stderr,
            flush=True,
        )
        return None
    if "error" in result_box:
        return None
    report = result_box.get("report")
    if not isinstance(report, dict):
        return None
    return {
        "lanes_analyzed": report.get("lanes_analyzed", len(lanes_spec)),
        "safe_for_parallel_dispatch": bool(report.get("safe_for_parallel_dispatch", True)),
        "max_risk_score": report.get("max_risk_score", 0.0),
        "overall_risk_band": report.get("overall_risk_band", "low"),
        "direct_glob_overlaps": list(report.get("direct_glob_overlaps") or []),
        "cross_lane_symbol_edges_count": len(report.get("cross_lane_symbol_edges") or []),
        "summary": str(report.get("summary") or ""),
        **{
            key: report[key]
            for key in ("lanes_reordered", "lanes_shattered", "collisions_mitigated", "dispatch_blocked")
            if key in report
        },
    }


def _resolve_launch_wave_id(
    repo_root: pathlib.Path | None,
    ops_dir: pathlib.Path | None = None,
    explicit_wave_id: str | None = None,
) -> str:
    """Resolve active wave_id from explicit arg, env, active MISSION.json, or release fallback."""
    if explicit_wave_id and str(explicit_wave_id).strip():
        return str(explicit_wave_id).strip()
    env_wave = os.environ.get("FRACTALPUS_WAVE_ID", "").strip()
    if env_wave:
        return env_wave
    candidates: list[pathlib.Path] = []
    if ops_dir is not None:
        candidates.append(pathlib.Path(ops_dir) / "MISSION.json")
    if repo_root is not None:
        candidates.append(pathlib.Path(repo_root) / ".ops" / "MISSION.json")
    for mission_path in candidates:
        if not mission_path.is_file():
            continue
        try:
            data = json.loads(mission_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if (
            isinstance(data, dict)
            and str(data.get("status") or "").strip().lower() == "active"
            and data.get("superseded_by") is None
        ):
            active_wave = data.get("active_wave")
            if isinstance(active_wave, dict):
                for key in ("wave", "wave_id", "id"):
                    val = str(active_wave.get(key) or "").strip()
                    if val:
                        return val
            for key in ("wave_id", "active_wave_id"):
                val = str(data.get(key) or "").strip()
                if val:
                    return val
            rev = data.get("revision")
            if isinstance(rev, int) and not isinstance(rev, bool) and rev > 0:
                return f"rev{rev}"
    try:
        import fractalpus

        ver = str(getattr(fractalpus, "__version__", "") or "").strip()
        if ver:
            return f"release-v{ver.lstrip('v')}"
    except (ImportError, AttributeError, ValueError):
        return "release-untagged"
    return "release-untagged"


def _enforce_prelaunch_disk_guard(
    paths: list[str | pathlib.Path | None],
    *,
    warn_gb: float | None = None,
    block_gb: float | None = None,
    ignore_disk_guard: bool = False,
    worktree_pool_plan: dict[str, Any] | None = None,
    disable_worktree_pool: bool = False,
    repo_root: str | pathlib.Path | None = None,
    org_bus_mod=None,
) -> tuple[bool, dict[str, Any] | None]:
    ob = _lf().resolve_org_bus(org_bus_mod)
    candidates: list[pathlib.Path] = []
    for raw in paths:
        if raw is None:
            continue
        if isinstance(raw, pathlib.Path):
            s = os.fspath(raw).strip()
            if s:
                candidates.append(raw)
        else:
            s = str(raw).strip()
            if s:
                candidates.append(pathlib.Path(s))
    if not candidates:
        candidates = [pathlib.Path.cwd()]
    if worktree_pool_plan and not disable_worktree_pool:
        for key in ("worktree_path", "shared_cargo_target_dir", "blood_db_path"):
            if worktree_pool_plan.get(key):
                candidates.append(pathlib.Path(worktree_pool_plan[key]))

    last_report: dict[str, Any] | None = None
    if ob._disk_guard is not None:
        seen_roots: set[str] = set()
        unique_paths: list[pathlib.Path] = []
        for cand in candidates:
            key = ob._disk_root_dedup_key(cand)
            if key in seen_roots:
                continue
            seen_roots.add(key)
            unique_paths.append(cand)

        for p in unique_paths:
            report = ob._disk_guard.check_disk_space(p, warn_gb=warn_gb, block_gb=block_gb)
            last_report = report
            status = str(report.get("status") or "").strip().lower()
            if status == "block" and not ignore_disk_guard:
                # The conversation RPC cannot enforce a remote process environment.
                # A healthy candidate volume or shell instructions cannot lift a hard block.
                print(
                    json.dumps(
                        {
                            "error": "disk_space_below_block_threshold",
                            "disk_guard": report,
                            "recommended_cargo_target_dir": report.get("recommended_cargo_target_dir"),
                        }
                    ),
                    file=sys.stderr,
                    flush=True,
                )
                return (False, report)
            if status == "warn" or (status == "block" and ignore_disk_guard):
                rec = report.get("recommended_cargo_target_dir")
                rec_path = rec.get("path", "") if isinstance(rec, dict) else (rec or "")
                checked = report.get("checked_path") or report.get("path") or str(p)
                free_gb = report.get("free_gb")
                w_gb = report.get("warn_gb")
                b_gb = report.get("block_gb")
                suffix = (
                    " (ignored via --ignore-disk-guard)"
                    if (status == "block" and ignore_disk_guard)
                    else ""
                )
                print(
                    f"[disk-guard] WARNING: {checked} has {free_gb} GB free "
                    f"(warn={w_gb} GB, block={b_gb} GB){suffix}; "
                    f"recommended CARGO_TARGET_DIR={rec_path}",
                    file=sys.stderr,
                    flush=True,
                )

    from fractalpus.bus.launch_cells.disk_floor_gate import enforce_disk_floor_gate

    floor_ok, floor_report = enforce_disk_floor_gate(
        repo_root=repo_root or (candidates[0] if candidates else None),
        extra_paths=candidates,
        floor_gb=block_gb,
        ignore_disk_guard=ignore_disk_guard,
    )
    if not floor_ok:
        return (False, floor_report)
    return (True, last_report if last_report is not None else floor_report)
