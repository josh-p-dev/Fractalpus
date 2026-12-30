from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from fractalpus.portal_composer_cells.catalog_specs import _BUILTIN_COMBO_SPECS
from fractalpus.portal_composer_cells.constants import _SEVERITY_RANK
from fractalpus.portal_composer_cells.models import (
    DormancyFinding,
    OrganGraph,
    OrganNode,
)


def _as_graph_dict(organ_graph: OrganGraph | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(organ_graph, OrganGraph):
        return organ_graph.to_dict()
    if isinstance(organ_graph, Mapping):
        return dict(organ_graph)
    raise TypeError(f"Expected OrganGraph or Mapping, got {type(organ_graph).__name__}")


def _get_organ_dict(graph_dict: Mapping[str, Any], organ_id: str) -> dict[str, Any]:
    organs_map = graph_dict.get("organs")
    if isinstance(organs_map, Mapping):
        node = organs_map.get(organ_id)
        if isinstance(node, OrganNode):
            return node.to_dict()
        if isinstance(node, Mapping):
            return dict(node)
    return {
        "organ_id": organ_id,
        "status": "unavailable",
        "available": False,
        "actuated": False,
        "receipt_count": 0,
        "evidence": {},
        "activation_command": "fractalpus status",
    }


def _combos_mentioning(organ_ids: Sequence[str]) -> tuple[str, ...]:
    target = set(organ_ids)
    hits: list[str] = []
    for spec in _BUILTIN_COMBO_SPECS:
        if target & set(spec["organs"]):
            hits.append(str(spec["combo_id"]))
    return tuple(hits)


# ---------------------------------------------------------------------------
# Dormancy Detector (10 canonical codes)
# ---------------------------------------------------------------------------


def detect_dormant_portals(
    organ_graph: OrganGraph | Mapping[str, Any],
) -> list[DormancyFinding]:
    """Inspect an OrganGraph (or dict) and return sorted P0->P1->P2 dormancy findings."""
    gd = _as_graph_dict(organ_graph)
    profile = gd.get("repo_profile") if isinstance(gd.get("repo_profile"), Mapping) else {}
    legacy_files = list(profile.get("legacy_rule_files") or [])

    findings: list[DormancyFinding] = []

    spec = _get_organ_dict(gd, "emergent_specialization")
    spec_ev = spec.get("evidence") if isinstance(spec.get("evidence"), Mapping) else {}
    role_outcomes = int(spec_ev.get("role_outcomes_count") or 0)
    active_overlays = int(spec_ev.get("active_overlays_count") or 0)
    active_squads = int(spec_ev.get("active_squads_count") or 0)
    injected_receipts = int(spec_ev.get("injected_overlay_receipts_count") or 0)

    # P0: SPECIALIZATION_TELEMETRY_WITHOUT_ACTUATION
    if spec.get("status") == "telemetry_only" or (
        role_outcomes > 0 and (active_overlays == 0 or injected_receipts == 0)
    ):
        findings.append(
            DormancyFinding(
                code="SPECIALIZATION_TELEMETRY_WITHOUT_ACTUATION",
                severity="P0",
                organ_id="emergent_specialization",
                title="Specialization collects telemetry without active overlay actuation",
                detail=(
                    f"Recorded {role_outcomes} role outcomes with {active_overlays} active overlays "
                    f"and {injected_receipts} injected overlay receipts."
                ),
                evidence={
                    "role_outcomes_count": role_outcomes,
                    "active_overlays_count": active_overlays,
                    "injected_overlay_receipts_count": injected_receipts,
                },
                activation_command="fractalpus rsi",
                unlocks_portal_combos=_combos_mentioning(("emergent_specialization",)),
            )
        )

    # P1: EMERGENT_SQUADS_UNSYNTHESIZED_WITH_OUTCOMES
    if role_outcomes > 0 and active_squads == 0:
        findings.append(
            DormancyFinding(
                code="EMERGENT_SQUADS_UNSYNTHESIZED_WITH_OUTCOMES",
                severity="P1",
                organ_id="emergent_specialization",
                title="Role outcomes exist with zero persisted emergent squads",
                detail=(
                    f"{role_outcomes} role outcomes recorded, but active_squads_count is 0 "
                    "in <repo>/.ops/specialization/squads.jsonl."
                ),
                evidence={
                    "role_outcomes_count": role_outcomes,
                    "active_squads_count": active_squads,
                },
                activation_command="fractalpus rsi",
                unlocks_portal_combos=_combos_mentioning(("emergent_specialization",)),
            )
        )

    # P1: DOWNSTREAM_BINARIES_MISSING & GHOST_HANDS_AVAILABLE_UNEXERCISED
    desk = _get_organ_dict(gd, "ghost_hands_desktop")
    br = _get_organ_dict(gd, "ghost_hands_browser")
    desk_avail = bool(desk.get("available"))
    br_avail = bool(br.get("available"))
    desk_status = str(desk.get("status", "unavailable"))
    br_status = str(br.get("status", "unavailable"))

    if not desk_avail:
        findings.append(
            DormancyFinding(
                code="DOWNSTREAM_BINARIES_MISSING",
                severity="P1",
                organ_id="ghost_hands_desktop",
                title="Native Ghost Hands desktop binaries (gh_cli/gh_daemon) not detected",
                detail=(
                    "Neither gh_cli nor gh_daemon is available in ghost_hands_probe.json, "
                    "<localappdata>/fractalpus/bin, PATH, or target/release."
                ),
                evidence={
                    "desktop_available": desk_avail,
                    "browser_available": br_avail,
                },
                activation_command="fractalpus hands status",
                unlocks_portal_combos=_combos_mentioning(("ghost_hands_desktop",)),
            )
        )

    unexercised_surfaces: list[str] = []
    if desk_avail and desk_status in {"available_unexercised", "dormant"}:
        unexercised_surfaces.append("ghost_hands_desktop")
    if br_avail and br_status in {"available_unexercised", "dormant"}:
        unexercised_surfaces.append("ghost_hands_browser")
    if unexercised_surfaces:
        primary_surface = unexercised_surfaces[0]
        findings.append(
            DormancyFinding(
                code="GHOST_HANDS_AVAILABLE_UNEXERCISED",
                severity="P1",
                organ_id=primary_surface,
                title="Live Ghost Hands surface is available but unexercised or stale",
                detail=(
                    f"Available surface(s) awaiting fresh actuation receipts: "
                    f"{', '.join(unexercised_surfaces)}."
                ),
                evidence={
                    "surfaces": unexercised_surfaces,
                    "desktop_status": desk_status,
                    "browser_status": br_status,
                },
                activation_command="fractalpus hands status",
                unlocks_portal_combos=_combos_mentioning(unexercised_surfaces),
            )
        )

    # P1: SMARTSCRIPTS_ZERO_COMPILED_DESPITE_REPEATED_TRACES
    ss = _get_organ_dict(gd, "smartscripts_cerebellum")
    ss_ev = ss.get("evidence") if isinstance(ss.get("evidence"), Mapping) else {}
    ss_compiled = int(ss_ev.get("compiled_scripts_count") or 0)
    ss_traces = int(ss_ev.get("cognitive_traces_count") or 0)
    if ss_compiled == 0 and ss_traces >= 5:
        findings.append(
            DormancyFinding(
                code="SMARTSCRIPTS_ZERO_COMPILED_DESPITE_REPEATED_TRACES",
                severity="P1",
                organ_id="smartscripts_cerebellum",
                title="Repeated cognitive traces exist with zero compiled SmartScripts",
                detail=(
                    f"Observed {ss_traces} cognitive traces in <repo>/.ops/cognitive_traces.jsonl "
                    "while compiled_scripts_count is 0."
                ),
                evidence={
                    "compiled_scripts_count": ss_compiled,
                    "cognitive_traces_count": ss_traces,
                },
                activation_command="fractalpus smartscripts mine",
                unlocks_portal_combos=_combos_mentioning(("smartscripts_cerebellum",)),
            )
        )

    # P1: PARALLEL_BUS_ARTIFICIALLY_CAPPED
    bus = _get_organ_dict(gd, "unlimited_parallel_bus")
    bus_ev = bus.get("evidence") if isinstance(bus.get("evidence"), Mapping) else {}
    capped_keys = [str(k) for k in (bus_ev.get("capped_keys") or [])]
    if capped_keys:
        findings.append(
            DormancyFinding(
                code="PARALLEL_BUS_ARTIFICIALLY_CAPPED",
                severity="P1",
                organ_id="unlimited_parallel_bus",
                title="Parallel bus topology has explicit integer concurrency caps",
                detail=(
                    "Set topology keys to null for unlimited dispatch: "
                    f"{', '.join(capped_keys)}."
                ),
                evidence={"capped_keys": capped_keys},
                activation_command="fractalpus status",
                unlocks_portal_combos=_combos_mentioning(("unlimited_parallel_bus",)),
            )
        )

    # P1: BROWNFIELD_RULES_UNEXORCISED
    ex = _get_organ_dict(gd, "brownfield_exorcist")
    if legacy_files and ex.get("status") != "actuated":
        findings.append(
            DormancyFinding(
                code="BROWNFIELD_RULES_UNEXORCISED",
                severity="P1",
                organ_id="brownfield_exorcist",
                title="Legacy agent rule files present without completed exorcism receipt",
                detail=(
                    f"Detected {len(legacy_files)} legacy rule file(s): "
                    f"{', '.join(legacy_files[:6])}."
                ),
                evidence={"legacy_rule_files": legacy_files},
                activation_command="fractalpus doctor",
                unlocks_portal_combos=_combos_mentioning(("brownfield_exorcist",)),
            )
        )

    # P2: HOSTED_JEV_UNCONFIGURED / HOSTED_JEV_AVAILABLE_UNEXERCISED
    jev = _get_organ_dict(gd, "hosted_jev")
    jev_ev = jev.get("evidence") if isinstance(jev.get("evidence"), Mapping) else {}
    jev_configured = bool(jev_ev.get("configured"))
    jev_status = str(jev.get("status", "unavailable"))
    jev_ok = int(jev_ev.get("ok_count") or 0)
    if not jev_configured and jev_status != "actuated":
        findings.append(
            DormancyFinding(
                code="HOSTED_JEV_UNCONFIGURED",
                severity="P2",
                organ_id="hosted_jev",
                title="Hosted Jev (jev-1.16.0) credentials are not configured",
                detail=(
                    "No JEV_API_KEY env var, JEV_API_KEY_FILE pointer, or "
                    "fractalpus.local.json jev_key_file detected (key contents never read)."
                ),
                evidence={"configured": False, "model": "jev-1.16.0"},
                activation_command="fractalpus jev probe",
                unlocks_portal_combos=_combos_mentioning(("hosted_jev",)),
            )
        )
    elif jev_configured and (jev_ok == 0 or jev_status in {"available_unexercised", "dormant", "telemetry_only"}):
        findings.append(
            DormancyFinding(
                code="HOSTED_JEV_AVAILABLE_UNEXERCISED",
                severity="P2",
                organ_id="hosted_jev",
                title="Hosted Jev (jev-1.16.0) is configured but unexercised or stale",
                detail=(
                    f"status={jev_status}, ok_count={jev_ok}. Run a probe to refresh "
                    "receipts with honest cost_usd_est telemetry."
                ),
                evidence={
                    "configured": True,
                    "model": "jev-1.16.0",
                    "ok_count": jev_ok,
                    "status": jev_status,
                },
                activation_command="fractalpus jev probe",
                unlocks_portal_combos=_combos_mentioning(("hosted_jev",)),
            )
        )

    # P2: SLEEP_CONSOLIDATION_STALE_OR_NEVER_RUN
    sl = _get_organ_dict(gd, "sleep_consolidation")
    sl_status = str(sl.get("status", "unavailable"))
    if sl_status in {"available_unexercised", "dormant", "telemetry_only"}:
        findings.append(
            DormancyFinding(
                code="SLEEP_CONSOLIDATION_STALE_OR_NEVER_RUN",
                severity="P2",
                organ_id="sleep_consolidation",
                title="Sleep consolidation has never run or its artifacts are stale",
                detail=(
                    f"sleep_consolidation status={sl_status}, "
                    f"receipt_count={int(sl.get('receipt_count') or 0)}."
                ),
                evidence={
                    "status": sl_status,
                    "receipt_count": int(sl.get("receipt_count") or 0),
                    "receipt_age_hours": sl.get("receipt_age_hours"),
                },
                activation_command="python -m fractalpus.consolidation.sleep_engine --help",
                unlocks_portal_combos=_combos_mentioning(("sleep_consolidation",)),
            )
        )

    findings.sort(key=lambda f: (_SEVERITY_RANK.get(f.severity, 9), f.code))
    return findings
