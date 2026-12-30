from __future__ import annotations

import os
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.portal_composer_cells.constants import (
    _MAX_SHIFT_CARDS_SCAN,
    _MAX_WAVE_PLANS_SCAN,
    _TOPOLOGY_CAP_KEYS,
    DEFAULT_STALE_HOURS,
    ORGAN_STATUSES,
    SCHEMA_VERSION,
)
from fractalpus.portal_composer_cells.io_utils import (
    _compute_age_hours,
    _count_jsonl_nonempty_tail,
    _format_utc,
    _max_dt,
    _module_available,
    _read_json_safe,
    _read_jsonl_tail,
    _resolve_ops_dir,
    _resolve_timestamp_from_row,
    _sanitize_path_text,
)
from fractalpus.portal_composer_cells.models import OrganGraph, OrganNode
from fractalpus.portal_composer_cells.organ_probes import (
    _check_jev_configured,
    _classify_gh_outcome_row,
    _discover_browser_binary,
    _discover_gh_binaries,
    _read_specialization_snapshot,
    _resolve_shift_dirs,
    _scan_recent_json_files,
    _status_from_receipts,
)
from fractalpus.portal_composer_cells.repo_profile import _detect_repo_profile


def discover_live_organs(
    repo_root: str | Path = ".",
    ops_dir: str | Path | None = None,
    *,
    stale_hours: float = DEFAULT_STALE_HOURS,
    shifts_dir: str | Path | None = None,
    now_utc: datetime | None = None,
) -> OrganGraph:
    """Discover live status and receipt telemetry for all 11 canonical organs.

    Read-only, zero subprocesses, bounded JSONL tail reads (<= 256 KiB).
    """
    t0 = time.perf_counter()
    root = Path(repo_root).resolve()
    resolved_ops = _resolve_ops_dir(root, ops_dir).resolve()
    now = now_utc.astimezone(timezone.utc) if now_utc is not None else datetime.now(timezone.utc)
    stale_limit = max(0.0, float(stale_hours))

    repo_profile = _detect_repo_profile(root, resolved_ops)
    fractalpus_cfg = _read_json_safe(resolved_ops / "fractalpus.json")
    probe = _read_json_safe(resolved_ops / "ghost_hands_probe.json")
    shift_dirs = _resolve_shift_dirs(resolved_ops, shifts_dir, fractalpus_cfg)

    # Read ghost_hands_outcomes.jsonl (with legacy ghost_hands_outcomes.jsonl fallback) once and partition into browser vs desktop receipts.
    _gh_outcomes = resolved_ops / "ghost_hands_outcomes.jsonl"
    _outcomes_path = _gh_outcomes if _gh_outcomes.is_file() else (resolved_ops / "ghost_hands_outcomes.jsonl")
    gh_rows, gh_truncated = _read_jsonl_tail(_outcomes_path)
    browser_count = 0
    browser_latest: datetime | None = None
    desktop_count = 0
    desktop_latest: datetime | None = None
    for row in gh_rows:
        kind = _classify_gh_outcome_row(row)
        dt = _resolve_timestamp_from_row(row)
        if kind == "browser":
            browser_count += 1
            browser_latest = _max_dt(browser_latest, dt)
        elif kind == "desktop":
            desktop_count += 1
            desktop_latest = _max_dt(desktop_latest, dt)

    organs: dict[str, OrganNode] = {}

    # 1. ghost_hands_desktop
    _flat_desk_keys = (
        "gh_cli_available",
        "gh_daemon_available",
        "native_backend_available",
        "gh_cli_path",
        "gh_daemon_path",
    )
    desk_probe: Mapping[str, Any] | None = None
    if probe is not None and isinstance(probe.get("desktop"), Mapping):
        desk_probe = probe["desktop"]
    elif probe is not None and any(k in probe for k in _flat_desk_keys):
        desk_probe = probe

    if desk_probe is not None:
        gh_cli_avail = bool(desk_probe.get("gh_cli_available"))
        gh_daemon_avail = bool(desk_probe.get("gh_daemon_available"))
        native_backend_avail = bool(desk_probe.get("native_backend_available"))
        desk_available = gh_cli_avail or gh_daemon_avail or native_backend_avail
        gh_cli_label = (
            _sanitize_path_text(str(desk_probe.get("gh_cli_path")), repo_root=root, ops_dir=resolved_ops)
            if desk_probe.get("gh_cli_path")
            else None
        )
        gh_daemon_label = (
            _sanitize_path_text(str(desk_probe.get("gh_daemon_path")), repo_root=root, ops_dir=resolved_ops)
            if desk_probe.get("gh_daemon_path")
            else None
        )
        probe_source = "ghost_hands_probe.json"
        probe_tiers = list(desk_probe.get("tiers") or []) if isinstance(desk_probe.get("tiers"), list) else []
    else:
        bins = _discover_gh_binaries(root, resolved_ops)
        gh_cli_avail = bool(bins["gh_cli_available"])
        gh_daemon_avail = bool(bins["gh_daemon_available"])
        native_backend_avail = gh_cli_avail and gh_daemon_avail
        desk_available = gh_cli_avail or gh_daemon_avail
        gh_cli_label = bins["gh_cli_label"]
        gh_daemon_label = bins["gh_daemon_label"]
        probe_source = "filesystem_fallback"
        probe_tiers = []

    desk_status, desk_age = _status_from_receipts(
        available=desk_available,
        receipt_count=desktop_count,
        latest_dt=desktop_latest,
        now_utc=now,
        stale_hours=stale_limit,
    )
    organs["ghost_hands_desktop"] = OrganNode(
        organ_id="ghost_hands_desktop",
        display_name="Ghost Hands Desktop (Native)",
        category="actuation",
        status=desk_status,
        available=desk_available,
        actuated=desk_status == "actuated",
        receipt_count=desktop_count,
        latest_receipt_utc=_format_utc(desktop_latest),
        receipt_age_hours=desk_age,
        cost_usd_est=None,
        evidence={
            "probe_source": probe_source,
            "gh_cli_available": gh_cli_avail,
            "gh_daemon_available": gh_daemon_avail,
            "native_backend_available": native_backend_avail,
            "gh_cli_path": gh_cli_label,
            "gh_daemon_path": gh_daemon_label,
            "tiers": probe_tiers,
            "module_desktop_matrix": _module_available("fractalpus.ghost_hands.desktop_matrix"),
            "module_ghost_hands": _module_available("fractalpus.ghost_hands.ghost_hands"),
            "gh_outcomes_tail_truncated": gh_truncated,
        },
        activation_command="fractalpus hands status",
        evidence_class="live_local_os_or_fs",
    )

    # 2. ghost_hands_browser
    _flat_br_keys = (
        "browser_available",
        "binary_path",
        "binary_name",
        "persistent_profile_dir",
        "cdp_live",
    )
    br_probe: Mapping[str, Any] | None = None
    if probe is not None and isinstance(probe.get("browser"), Mapping):
        br_probe = probe["browser"]
    elif probe is not None and any(k in probe for k in _flat_br_keys):
        br_probe = probe

    if br_probe is not None:
        br_available = bool(br_probe.get("browser_available"))
        cdp_live = bool(br_probe.get("cdp_live"))
        br_binary_label = (
            _sanitize_path_text(str(br_probe.get("binary_path")), repo_root=root, ops_dir=resolved_ops)
            if br_probe.get("binary_path")
            else None
        )
        br_probe_source = "ghost_hands_probe.json"
    else:
        br_info = _discover_browser_binary(root, resolved_ops)
        br_available = bool(br_info["browser_available"])
        cdp_live = False
        br_binary_label = br_info["binary_label"]
        br_probe_source = "filesystem_fallback"

    br_status, br_age = _status_from_receipts(
        available=br_available,
        receipt_count=browser_count,
        latest_dt=browser_latest,
        now_utc=now,
        stale_hours=stale_limit,
    )
    organs["ghost_hands_browser"] = OrganNode(
        organ_id="ghost_hands_browser",
        display_name="Ghost Hands Browser (Real CDP / Playwright)",
        category="actuation",
        status=br_status,
        available=br_available,
        actuated=br_status == "actuated",
        receipt_count=browser_count,
        latest_receipt_utc=_format_utc(browser_latest),
        receipt_age_hours=br_age,
        cost_usd_est=None,
        evidence={
            "probe_source": br_probe_source,
            "browser_available": br_available,
            "cdp_live": cdp_live,
            "binary_path": br_binary_label,
            "module_real_browser_bridge": _module_available("fractalpus.ghost_hands.real_browser_bridge"),
            "module_web_swarm": _module_available("fractalpus.ghost_hands.web_swarm"),
            "gh_outcomes_tail_truncated": gh_truncated,
        },
        activation_command="fractalpus hands browse",
        evidence_class="live_local_os_or_fs",
    )

    # 3. emergent_specialization
    spec_snap = _read_specialization_snapshot(resolved_ops, shift_dirs)
    spec_mod_avail = _module_available("fractalpus.specialization_selector")
    spec_role_count = int(spec_snap["role_outcomes_count"])
    spec_overlays_total = int(spec_snap["overlays_total_count"])
    spec_active_overlays = int(spec_snap["active_overlays_count"])
    spec_active_squads = int(spec_snap["active_squads_count"])
    spec_sel_count = int(spec_snap["selection_receipts_count"])
    spec_injected_count = int(spec_snap["injected_overlay_receipts_count"])
    spec_latest: datetime | None = spec_snap["latest_dt"]
    spec_age = _compute_age_hours(spec_latest, now)

    spec_available = spec_mod_avail or spec_role_count > 0 or spec_overlays_total > 0 or spec_active_squads > 0
    if spec_active_overlays > 0 and spec_injected_count > 0:
        spec_status = "actuated"
    elif spec_role_count > 0 and (spec_active_overlays == 0 or spec_injected_count == 0):
        spec_status = "telemetry_only"
    elif spec_available:
        spec_status = "available_unexercised"
    else:
        spec_status = "unavailable"

    organs["emergent_specialization"] = OrganNode(
        organ_id="emergent_specialization",
        display_name="Emergent Specialization & Squads",
        category="intelligence",
        status=spec_status,
        available=spec_available,
        actuated=spec_status == "actuated",
        receipt_count=spec_role_count + spec_sel_count,
        latest_receipt_utc=_format_utc(spec_latest),
        receipt_age_hours=spec_age,
        cost_usd_est=None,
        evidence={
            "role_outcomes_count": spec_role_count,
            "overlays_total_count": spec_overlays_total,
            "active_overlays_count": spec_active_overlays,
            "active_squads_count": spec_active_squads,
            "selection_receipts_count": spec_sel_count,
            "injected_overlay_receipts_count": spec_injected_count,
            "shift_cards_scanned": int(spec_snap["shift_cards_scanned"]),
            "module_available": spec_mod_avail,
        },
        activation_command="fractalpus rsi",
        evidence_class="live_local_os_or_fs",
    )

    # 4. smartscripts_cerebellum
    ss_dir = resolved_ops / "smartscripts"
    ss_mod_avail = _module_available("fractalpus.smartscripts") or _module_available("fractalpus.smartscripts.runtime")
    compiled_ids: set[str] = set()
    ss_latest: datetime | None = None

    cap_index = _read_json_safe(ss_dir / "capability_index.json")
    if cap_index is not None:
        ss_latest = _max_dt(ss_latest, _resolve_timestamp_from_row(cap_index))
        skills_list = cap_index.get("skills")
        if isinstance(skills_list, list):
            for entry in skills_list:
                if isinstance(entry, Mapping):
                    sid = str(entry.get("skill_id") or "").strip()
                    if sid:
                        compiled_ids.add(sid)

    try:
        if ss_dir.is_dir():
            with os.scandir(ss_dir) as it:
                for entry in it:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    sub = Path(entry.path)
                    if (sub / "active.json").is_file() or any(sub.glob("v*.manifest.json")):
                        compiled_ids.add(entry.name)
    except OSError:
        pass

    exec_receipts_rows: list[dict[str, Any]] = []
    for fname in ("exec_receipts.jsonl", "execution_receipts.jsonl"):
        rows, _ = _read_jsonl_tail(ss_dir / fname)
        exec_receipts_rows.extend(rows)
    for row in exec_receipts_rows:
        ss_latest = _max_dt(ss_latest, _resolve_timestamp_from_row(row))
    exec_receipts_count = len(exec_receipts_rows)

    cog_traces_count, cog_traces_truncated = _count_jsonl_nonempty_tail(
        resolved_ops / "cognitive_traces.jsonl"
    )
    compiled_count = len(compiled_ids)
    ss_available = ss_mod_avail or compiled_count > 0 or ss_dir.is_dir()

    if cog_traces_count >= 5 and compiled_count == 0:
        ss_status = "telemetry_only"
    elif compiled_count > 0 and exec_receipts_count > 0:
        ss_status = "actuated"
    elif ss_available:
        ss_status = "available_unexercised"
    else:
        ss_status = "unavailable"

    ss_age = _compute_age_hours(ss_latest, now)
    organs["smartscripts_cerebellum"] = OrganNode(
        organ_id="smartscripts_cerebellum",
        display_name="SmartScripts Cerebellum",
        category="automation",
        status=ss_status,
        available=ss_available,
        actuated=ss_status == "actuated",
        receipt_count=exec_receipts_count,
        latest_receipt_utc=_format_utc(ss_latest),
        receipt_age_hours=ss_age,
        cost_usd_est=None,
        evidence={
            "compiled_scripts_count": compiled_count,
            "compiled_script_ids": sorted(compiled_ids),
            "execution_receipts_count": exec_receipts_count,
            "cognitive_traces_count": cog_traces_count,
            "cognitive_traces_tail_truncated": cog_traces_truncated,
            "module_available": ss_mod_avail,
            "auto_composer_available": _module_available(
                "fractalpus.smartscripts.auto_composer"
            ),
        },
        activation_command="fractalpus smartscripts mine",
        evidence_class="live_local_os_or_fs",
    )

    # 5. hosted_jev (presence check ONLY; never reads key bytes or .env)
    jev_configured, jev_config_source = _check_jev_configured(resolved_ops)
    jev_mod_avail = _module_available("fractalpus.jev_adapter")
    jev_rows, jev_truncated = _read_jsonl_tail(resolved_ops / "jev_receipts.jsonl")
    jev_ok_count = 0
    jev_priced_calls = 0
    jev_cost_total = 0.0
    jev_latest: datetime | None = None
    jev_models_seen: set[str] = set()
    for row in jev_rows:
        dt = _resolve_timestamp_from_row(row)
        jev_latest = _max_dt(jev_latest, dt)
        if str(row.get("status", "")).strip().lower() == "ok":
            jev_ok_count += 1
        cost_val = row.get("cost_usd_est")
        if cost_val is None:
            cost_val = row.get("cost_usd")
        if isinstance(cost_val, (int, float)) and not isinstance(cost_val, bool):
            jev_priced_calls += 1
            jev_cost_total += float(cost_val)
        mname = row.get("answered_model") or row.get("model")
        if isinstance(mname, str) and mname.strip():
            jev_models_seen.add(mname.strip())

    jev_age = _compute_age_hours(jev_latest, now)
    jev_available = jev_configured or jev_mod_avail
    if jev_ok_count > 0:
        if jev_age is not None and jev_age > stale_limit:
            jev_status = "dormant"
        else:
            jev_status = "actuated"
    elif jev_rows:
        jev_status = "telemetry_only"
    elif jev_available:
        jev_status = "available_unexercised"
    else:
        jev_status = "unavailable"

    organs["hosted_jev"] = OrganNode(
        organ_id="hosted_jev",
        display_name="Hosted Jev Judge (jev-1.16.0)",
        category="intelligence",
        status=jev_status,
        available=jev_available,
        actuated=jev_status == "actuated",
        receipt_count=len(jev_rows),
        latest_receipt_utc=_format_utc(jev_latest),
        receipt_age_hours=jev_age,
        cost_usd_est=round(jev_cost_total, 6) if jev_priced_calls > 0 else None,
        evidence={
            "configured": jev_configured,
            "config_source": jev_config_source,
            "model": "jev-1.16.0",
            "models_seen": sorted(jev_models_seen),
            "ok_count": jev_ok_count,
            "priced_calls": jev_priced_calls,
            "receipts_tail_truncated": jev_truncated,
            "module_available": jev_mod_avail,
        },
        activation_command="fractalpus jev probe",
        evidence_class="live_local_os_or_fs",
    )

    # 6. repograph_wave_planner
    wp_mod_avail = _module_available("fractalpus.frontier.wave_planner")
    wave_plans_count = 0
    wp_latest: datetime | None = None
    waves_root = resolved_ops / "waves"
    if waves_root.is_dir():
        try:
            for plan_path in waves_root.rglob("plan.md"):
                wave_plans_count += 1
                try:
                    dt = datetime.fromtimestamp(plan_path.stat().st_mtime, tz=timezone.utc)
                    wp_latest = _max_dt(wp_latest, dt)
                except OSError:
                    pass
                if wave_plans_count >= _MAX_WAVE_PLANS_SCAN:
                    break
        except OSError:
            pass
    next_wave_file = resolved_ops / "next_wave_plan.json"
    if next_wave_file.is_file():
        wave_plans_count += 1
        try:
            wp_latest = _max_dt(
                wp_latest,
                datetime.fromtimestamp(next_wave_file.stat().st_mtime, tz=timezone.utc),
            )
        except OSError:
            pass
    has_code_graph_db = (resolved_ops / "code_graph.db").is_file()
    wp_available = wp_mod_avail or wave_plans_count > 0 or has_code_graph_db
    wp_status, wp_age = _status_from_receipts(
        available=wp_available,
        receipt_count=wave_plans_count,
        latest_dt=wp_latest,
        now_utc=now,
        stale_hours=stale_limit,
    )
    organs["repograph_wave_planner"] = OrganNode(
        organ_id="repograph_wave_planner",
        display_name="RepoGraph Wave Planner",
        category="planning",
        status=wp_status,
        available=wp_available,
        actuated=wp_status == "actuated",
        receipt_count=wave_plans_count,
        latest_receipt_utc=_format_utc(wp_latest),
        receipt_age_hours=wp_age,
        cost_usd_est=None,
        evidence={
            "module_available": wp_mod_avail,
            "wave_plans_count": wave_plans_count,
            "has_next_wave_plan": next_wave_file.is_file(),
            "has_code_graph_db": has_code_graph_db,
        },
        activation_command="python -m fractalpus.frontier.wave_planner --help",
        evidence_class="live_local_os_or_fs",
    )

    # 7. patch_tournament
    pt_mod_avail = _module_available("fractalpus.frontier.patch_tournament")
    tournaments_dir = resolved_ops / "tournaments"
    pt_count = 0
    pt_latest: datetime | None = None
    if tournaments_dir.is_dir():
        try:
            with os.scandir(tournaments_dir) as it:
                for entry in it:
                    pt_count += 1
                    try:
                        dt = datetime.fromtimestamp(
                            entry.stat(follow_symlinks=False).st_mtime, tz=timezone.utc
                        )
                        pt_latest = _max_dt(pt_latest, dt)
                    except OSError:
                        pass
                    if pt_count >= _MAX_SHIFT_CARDS_SCAN:
                        break
        except OSError:
            pass
    pt_available = pt_mod_avail or pt_count > 0
    pt_status, pt_age = _status_from_receipts(
        available=pt_available,
        receipt_count=pt_count,
        latest_dt=pt_latest,
        now_utc=now,
        stale_hours=stale_limit,
    )
    organs["patch_tournament"] = OrganNode(
        organ_id="patch_tournament",
        display_name="Patch Tournament Engine",
        category="verification",
        status=pt_status,
        available=pt_available,
        actuated=pt_status == "actuated",
        receipt_count=pt_count,
        latest_receipt_utc=_format_utc(pt_latest),
        receipt_age_hours=pt_age,
        cost_usd_est=None,
        evidence={
            "module_available": pt_mod_avail,
            "tournament_artifacts_count": pt_count,
        },
        activation_command="python -m fractalpus.frontier.patch_tournament --help",
        evidence_class="live_local_os_or_fs",
    )

    # 8. brownfield_exorcist
    ex_mod_avail = _module_available("fractalpus.exorcist")
    ex_skill_avail = (root / "skills" / "exorcise").is_dir() or (
        root / ".agents" / "skills" / "exorcise"
    ).is_dir()
    ex_dir = resolved_ops / "exorcism"
    ex_count = 0
    ex_latest: datetime | None = None
    if ex_dir.is_dir():
        try:
            with os.scandir(ex_dir) as it:
                for entry in it:
                    ex_count += 1
                    try:
                        dt = datetime.fromtimestamp(
                            entry.stat(follow_symlinks=False).st_mtime, tz=timezone.utc
                        )
                        ex_latest = _max_dt(ex_latest, dt)
                    except OSError:
                        pass
                    if ex_count >= _MAX_SHIFT_CARDS_SCAN:
                        break
        except OSError:
            pass
    ex_available = ex_mod_avail or ex_skill_avail or ex_count > 0
    ex_status, ex_age = _status_from_receipts(
        available=ex_available,
        receipt_count=ex_count,
        latest_dt=ex_latest,
        now_utc=now,
        stale_hours=stale_limit,
    )
    organs["brownfield_exorcist"] = OrganNode(
        organ_id="brownfield_exorcist",
        display_name="Brownfield Exorcist",
        category="hygiene",
        status=ex_status,
        available=ex_available,
        actuated=ex_status == "actuated",
        receipt_count=ex_count,
        latest_receipt_utc=_format_utc(ex_latest),
        receipt_age_hours=ex_age,
        cost_usd_est=None,
        evidence={
            "module_available": ex_mod_avail,
            "skill_available": ex_skill_avail,
            "exorcism_receipts_count": ex_count,
            "legacy_rule_files": list(repo_profile.legacy_rule_files),
            "legacy_rule_files_count": len(repo_profile.legacy_rule_files),
        },
        activation_command="fractalpus doctor",
        evidence_class="live_local_os_or_fs",
    )

    # 9. living_docs_sync
    ld_mod_avail = _module_available("fractalpus.roadmap_sync")
    ld_script_avail = (root / "scripts" / "sync_living_docs.py").is_file()
    ld_manifest_root = root / "LIVING_DOCS_MANIFEST.json"
    ld_manifest_ops = resolved_ops / "living_docs_manifest.json"
    ld_manifest_path = (
        ld_manifest_root if ld_manifest_root.is_file() else (ld_manifest_ops if ld_manifest_ops.is_file() else None)
    )
    ld_count = 0
    ld_latest: datetime | None = None
    if ld_manifest_path is not None:
        ld_count = 1
        try:
            ld_latest = datetime.fromtimestamp(ld_manifest_path.stat().st_mtime, tz=timezone.utc)
        except OSError:
            pass
    ld_available = ld_mod_avail or ld_script_avail or ld_manifest_path is not None
    ld_status, ld_age = _status_from_receipts(
        available=ld_available,
        receipt_count=ld_count,
        latest_dt=ld_latest,
        now_utc=now,
        stale_hours=stale_limit,
    )
    organs["living_docs_sync"] = OrganNode(
        organ_id="living_docs_sync",
        display_name="Living Docs Sync",
        category="hygiene",
        status=ld_status,
        available=ld_available,
        actuated=ld_status == "actuated",
        receipt_count=ld_count,
        latest_receipt_utc=_format_utc(ld_latest),
        receipt_age_hours=ld_age,
        cost_usd_est=None,
        evidence={
            "module_available": ld_mod_avail,
            "script_available": ld_script_avail,
            "manifest_present": ld_manifest_path is not None,
        },
        activation_command="python -m fractalpus.roadmap_sync --help",
        evidence_class="live_local_os_or_fs",
    )

    # 10. sleep_consolidation
    sl_mod_avail = _module_available("fractalpus.consolidation.sleep_engine")
    sl_count = 0
    sl_latest: datetime | None = None
    sl_dir = resolved_ops / "consolidation"
    if sl_dir.is_dir():
        try:
            with os.scandir(sl_dir) as it:
                for entry in it:
                    sl_count += 1
                    try:
                        dt = datetime.fromtimestamp(
                            entry.stat(follow_symlinks=False).st_mtime, tz=timezone.utc
                        )
                        sl_latest = _max_dt(sl_latest, dt)
                    except OSError:
                        pass
                    if sl_count >= _MAX_SHIFT_CARDS_SCAN:
                        break
        except OSError:
            pass
    for extra_file in (resolved_ops / "next_wave_plan.json", resolved_ops / "graveyard.jsonl"):
        if extra_file.is_file():
            sl_count += 1
            try:
                dt = datetime.fromtimestamp(extra_file.stat().st_mtime, tz=timezone.utc)
                sl_latest = _max_dt(sl_latest, dt)
            except OSError:
                pass
    rollups_dir = resolved_ops / "memory_rollups"
    rollups_count = 0
    if rollups_dir.is_dir():
        try:
            with os.scandir(rollups_dir) as it:
                for entry in it:
                    rollups_count += 1
                    try:
                        dt = datetime.fromtimestamp(
                            entry.stat(follow_symlinks=False).st_mtime, tz=timezone.utc
                        )
                        sl_latest = _max_dt(sl_latest, dt)
                    except OSError:
                        pass
                    if rollups_count >= _MAX_SHIFT_CARDS_SCAN:
                        break
        except OSError:
            pass
    sl_total_artifacts = sl_count + rollups_count
    sl_available = sl_mod_avail or sl_total_artifacts > 0
    sl_status, sl_age = _status_from_receipts(
        available=sl_available,
        receipt_count=sl_total_artifacts,
        latest_dt=sl_latest,
        now_utc=now,
        stale_hours=stale_limit,
    )
    organs["sleep_consolidation"] = OrganNode(
        organ_id="sleep_consolidation",
        display_name="Sleep Consolidation Engine",
        category="memory",
        status=sl_status,
        available=sl_available,
        actuated=sl_status == "actuated",
        receipt_count=sl_total_artifacts,
        latest_receipt_utc=_format_utc(sl_latest),
        receipt_age_hours=sl_age,
        cost_usd_est=None,
        evidence={
            "module_available": sl_mod_avail,
            "consolidation_artifacts_count": sl_count,
            "memory_rollups_count": rollups_count,
            "has_graveyard": (resolved_ops / "graveyard.jsonl").is_file(),
            "has_next_wave_plan": (resolved_ops / "next_wave_plan.json").is_file(),
        },
        activation_command="python -m fractalpus.consolidation.sleep_engine --help",
        evidence_class="live_local_os_or_fs",
    )

    # 11. unlimited_parallel_bus
    bus_mod_avail = _module_available("fractalpus.org_bus")
    topology = (
        fractalpus_cfg.get("topology")
        if isinstance(fractalpus_cfg, Mapping) and isinstance(fractalpus_cfg.get("topology"), Mapping)
        else {}
    )
    capped_keys = [
        k
        for k in _TOPOLOGY_CAP_KEYS
        if isinstance(topology.get(k), int) and not isinstance(topology.get(k), bool)
    ]
    shift_cards_count = int(spec_snap["shift_cards_scanned"])
    bus_latest: datetime | None = None
    for sdir in shift_dirs:
        for card_path in _scan_recent_json_files(sdir, limit=8):
            try:
                dt = datetime.fromtimestamp(card_path.stat().st_mtime, tz=timezone.utc)
                bus_latest = _max_dt(bus_latest, dt)
            except OSError:
                pass
    routing_rows, _ = _read_jsonl_tail(resolved_ops / "routing_ledger.jsonl")
    for row in routing_rows:
        bus_latest = _max_dt(bus_latest, _resolve_timestamp_from_row(row))
    bus_receipt_count = shift_cards_count + len(routing_rows)
    bus_available = bus_mod_avail or bool(topology) or bus_receipt_count > 0
    bus_status, bus_age = _status_from_receipts(
        available=bus_available,
        receipt_count=bus_receipt_count,
        latest_dt=bus_latest,
        now_utc=now,
        stale_hours=stale_limit,
    )
    organs["unlimited_parallel_bus"] = OrganNode(
        organ_id="unlimited_parallel_bus",
        display_name="Unlimited Parallel Bus",
        category="orchestration",
        status=bus_status,
        available=bus_available,
        actuated=bus_status == "actuated",
        receipt_count=bus_receipt_count,
        latest_receipt_utc=_format_utc(bus_latest),
        receipt_age_hours=bus_age,
        cost_usd_est=None,
        evidence={
            "module_available": bus_mod_avail,
            "capped_keys": capped_keys,
            "shift_cards_scanned": shift_cards_count,
            "routing_ledger_rows_tail": len(routing_rows),
        },
        activation_command="fractalpus status",
        evidence_class="live_local_os_or_fs",
    )

    # Preserve discovered organ insertion order without a static ID list.
    ordered_organs = dict(organs)
    counts = {st: 0 for st in ORGAN_STATUSES}
    for node in ordered_organs.values():
        if node.status in counts:
            counts[node.status] += 1
    total = len(ordered_organs)
    discovery_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    summary: dict[str, Any] = {
        "total_organs": total,
        "actuated_count": counts["actuated"],
        "available_unexercised_count": counts["available_unexercised"],
        "telemetry_only_count": counts["telemetry_only"],
        "dormant_count": counts["dormant"],
        "unavailable_count": counts["unavailable"],
        "actuation_ratio": round(counts["actuated"] / total, 4) if total else 0.0,
        "discovery_ms": discovery_ms,
    }

    return OrganGraph(
        schema_version=SCHEMA_VERSION,
        generated_utc=_format_utc(now) or "",
        repo_name=repo_profile.repo_name,
        repo_profile=repo_profile,
        organs=ordered_organs,
        summary=summary,
    )
