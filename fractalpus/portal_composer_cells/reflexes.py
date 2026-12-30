"""Autonomic skill reflex selection and portal composition."""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.portal_composer_cells.catalog_specs import _DOMAIN_BLUEPRINTS
from fractalpus.portal_composer_cells.combos import (
    _apply_combo_evaluator_result,
    _goal_to_text,
    propose_portal_combos,
)
from fractalpus.portal_composer_cells.constants import (
    _CACHE_LOCK,
    _MAX_CACHE_ENTRIES,
    _STRUCTURAL_REFLEX_CACHE,
    DEFAULT_REFLEX_CAPSULE_MAX_CHARS,
    SCHEMA_VERSION,
    _apply_limit,
    _facade_attr,
    _known_organ_ids,
    _normalize_limit,
)
from fractalpus.portal_composer_cells.discovery import discover_live_organs
from fractalpus.portal_composer_cells.dormancy import (
    _as_graph_dict,
    _get_organ_dict,
    detect_dormant_portals,
)
from fractalpus.portal_composer_cells.io_utils import (
    _format_utc,
    _read_json_safe,
    _read_jsonl_tail,
    _resolve_ops_dir,
    _safe_mtime_ns,
    _sanitize_path_text,
)
from fractalpus.portal_composer_cells.models import (
    AutonomicReflexCapsule,
    DormancyFinding,
    OrganGraph,
    PortalCombo,
    SkillReflexEntry,
    SquadRecommendation,
)
from fractalpus.portal_composer_cells.organ_probes import (
    _is_active_overlay,
    _is_active_squad,
    _read_specialization_snapshot,
    _resolve_shift_dirs,
)


def _keyword_matches(kw: str, task_lower: str) -> bool:
    if kw == "train":
        return bool(re.search(r"(?<!merge[-_ ])(?<![a-z0-9])train(?![a-z0-9])", task_lower))
    return bool(re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", task_lower))


def _detect_domain(repo_stacks: Sequence[str], task_lower: str) -> str:
    # Task text gets first priority so a media task inside a Python repo picks media_video.
    for domain in ("media_video", "game_graphics", "web_ui", "rust", "ml_data", "go", "node_ts", "python"):
        kws = _DOMAIN_BLUEPRINTS[domain]["keywords"]
        if any(_keyword_matches(kw, task_lower) for kw in kws):
            return domain
    for domain in ("media_video", "game_graphics", "web_ui", "rust", "ml_data", "go", "node_ts", "python"):
        if domain in repo_stacks:
            return domain
    return "general"


def _recommend_squad(
    *,
    active_squads: Sequence[Mapping[str, Any]],
    active_overlays: Sequence[Mapping[str, Any]],
    repo_stacks: Sequence[str],
    task_lower: str,
) -> SquadRecommendation:
    domain = _detect_domain(repo_stacks, task_lower)

    # Priority 1: persisted active squad from squads.jsonl
    if active_squads:
        best_sq: Mapping[str, Any] | None = None
        best_rank = -1
        for sq in active_squads:
            sq_candidates: list[str] = []
            for key in ("domain", "domain_signature", "task_family"):
                val = str(sq.get(key) or "").strip().lower()
                if val:
                    sq_candidates.append(val)
            raw_tfs = sq.get("task_families")
            if isinstance(raw_tfs, (list, tuple)):
                for tf in raw_tfs:
                    val = str(tf or "").strip().lower()
                    if val:
                        sq_candidates.append(val)
            rank = 0
            if any(c == domain or c in task_lower for c in sq_candidates):
                rank += 10
            if sq.get("verified_pass") is True:
                rank += 2
            else:
                pass_rate = sq.get("squad_pass_rate")
                if isinstance(pass_rate, (int, float)) and not isinstance(pass_rate, bool):
                    rank += int(pass_rate * 2)
            score_val = sq.get("score")
            if not isinstance(score_val, (int, float)) or isinstance(score_val, bool):
                score_val = sq.get("causal_synergy_score")
            if isinstance(score_val, (int, float)) and not isinstance(score_val, bool):
                rank += int(score_val * 5)
            if rank > best_rank:
                best_rank = rank
                best_sq = sq
        if best_sq is not None:
            roles_raw = best_sq.get("roles") or best_sq.get("members") or ("architect", "builder", "verifier")
            parsed_roles: list[str] = []
            parsed_role_oids: list[str] = []
            if isinstance(roles_raw, (list, tuple)):
                for r in roles_raw:
                    if isinstance(r, Mapping):
                        role_name = str(r.get("base_role") or r.get("role_id") or r.get("role") or "").strip()
                        if role_name:
                            parsed_roles.append(role_name)
                        role_oid = str(r.get("overlay_id") or "").strip()
                        if role_oid and role_oid not in parsed_role_oids:
                            parsed_role_oids.append(role_oid)
                    else:
                        role_name = str(r).strip()
                        if role_name:
                            parsed_roles.append(role_name)
            roles_t = tuple(parsed_roles) if parsed_roles else ("architect", "builder", "verifier")
            oids_raw = best_sq.get("overlay_ids") or ()
            oids_t = (
                tuple(str(o).strip() for o in oids_raw if str(o).strip())
                if isinstance(oids_raw, (list, tuple))
                else ()
            )
            if not oids_t and parsed_role_oids:
                oids_t = tuple(parsed_role_oids)
            return SquadRecommendation(
                squad_id=str(best_sq.get("squad_id") or best_sq.get("id") or "persisted-squad"),
                name=str(best_sq.get("name") or best_sq.get("title") or "Persisted Specialist Squad"),
                origin="persisted_squad",
                domain=str(best_sq.get("domain") or best_sq.get("domain_signature") or domain),
                roles=roles_t or ("architect", "builder", "verifier"),
                overlay_ids=oids_t,
                rationale=str(
                    best_sq.get("rationale")
                    or best_sq.get("reason")
                    or "Selected from persisted active squads in <repo>/.ops/specialization/squads.jsonl."
                ),
                activation_hint="fractalpus status",
            )

    # Priority 2: overlay-composed squad from overlays.jsonl
    if active_overlays:
        roles_seen: list[str] = []
        oids_seen: list[str] = []
        for ov in active_overlays:
            oid = str(ov.get("overlay_id") or ov.get("id") or "").strip()
            role = str(ov.get("base_role_affinity") or ov.get("role_id") or ov.get("role") or "").strip()
            if oid and oid not in oids_seen:
                oids_seen.append(oid)
            if role and role not in roles_seen:
                roles_seen.append(role)
        if not roles_seen:
            roles_seen = list(_DOMAIN_BLUEPRINTS[domain]["roles"])
        return SquadRecommendation(
            squad_id=f"overlay-composed-{domain}",
            name=f"Overlay-Composed {domain.replace('_', ' ').title()} Squad",
            origin="overlay_composed",
            domain=domain,
            roles=tuple(roles_seen),
            overlay_ids=tuple(oids_seen),
            rationale=f"Composed dynamically from {len(oids_seen)} active overlay(s) in <repo>/.ops/specialization/overlays.jsonl.",
            activation_hint="fractalpus rsi",
        )

    # Priority 3: domain-native emergent blueprint
    bp = _DOMAIN_BLUEPRINTS[domain]
    return SquadRecommendation(
        squad_id=str(bp["squad_id"]),
        name=str(bp["name"]),
        origin="emergent_blueprint",
        domain=domain,
        roles=tuple(bp["roles"]),
        overlay_ids=(),
        rationale=str(bp["rationale"]),
        activation_hint=str(bp["activation_hint"]),
    )


def _select_structural_skills(
    graph_dict: Mapping[str, Any],
    findings: Sequence[DormancyFinding],
    task_lower: str,
    max_skills: int | None = None,
) -> tuple[SkillReflexEntry, ...]:
    profile = graph_dict.get("repo_profile") if isinstance(graph_dict.get("repo_profile"), Mapping) else {}
    legacy_files = list(profile.get("legacy_rule_files") or [])
    finding_codes = {f.code for f in findings}
    desk = _get_organ_dict(graph_dict, "ghost_hands_desktop")
    br = _get_organ_dict(graph_dict, "ghost_hands_browser")
    ss = _get_organ_dict(graph_dict, "smartscripts_cerebellum")
    jev = _get_organ_dict(graph_dict, "hosted_jev")

    candidates: list[SkillReflexEntry] = []

    if "SPECIALIZATION_TELEMETRY_WITHOUT_ACTUATION" in finding_codes or "EMERGENT_SQUADS_UNSYNTHESIZED_WITH_OUTCOMES" in finding_codes:
        candidates.append(
            SkillReflexEntry(
                skill_id="emergent-specialization",
                trigger_reason="Role telemetry exists without active overlay/squad actuation.",
                priority=95,
                micro_instruction="Promote verified role outcomes into active overlays/squads and record overlay_receipt_sha256 on shift cards.",
                backing_organs=("emergent_specialization",),
                source="structural_physics",
            )
        )

    surface_task = any(
        kw in task_lower
        for kw in ("ui", "gui", "desktop", "browser", "visual", "screenshot", "video", "media", "game", "render", "svg", "css", "app")
    )
    if (bool(desk.get("available")) or bool(br.get("available"))) and (
        surface_task or "GHOST_HANDS_AVAILABLE_UNEXERCISED" in finding_codes
    ):
        backing = tuple(
            oid
            for oid, node in (("ghost_hands_desktop", desk), ("ghost_hands_browser", br))
            if bool(node.get("available"))
        )
        candidates.append(
            SkillReflexEntry(
                skill_id="ghost-hands",
                trigger_reason="Live desktop/browser surface available for real visual or GUI verification.",
                priority=92 if surface_task else 84,
                micro_instruction="Verify visual/GUI state on real desktop or browser surfaces via `fractalpus hands status` (Tier-A isolated).",
                backing_organs=backing or ("ghost_hands_desktop",),
                source="structural_physics",
            )
        )

    if legacy_files and "BROWNFIELD_RULES_UNEXORCISED" in finding_codes:
        candidates.append(
            SkillReflexEntry(
                skill_id="exorcise-brownfield",
                trigger_reason=f"{len(legacy_files)} legacy rule file(s) need migration into AGENTS.md.",
                priority=88,
                micro_instruction="Audit legacy rules (CLAUDE.md/.cursorrules/etc.) before dispatching parallel lanes to avoid conflicting constraints.",
                backing_organs=("brownfield_exorcist",),
                source="structural_physics",
            )
        )

    if "SMARTSCRIPTS_ZERO_COMPILED_DESPITE_REPEATED_TRACES" in finding_codes or any(
        kw in task_lower for kw in ("repeat", "automate", "script", "workflow", "mine", "compile")
    ):
        candidates.append(
            SkillReflexEntry(
                skill_id="smartscripts-compile",
                trigger_reason="Repeated cognitive traces or automation task detected.",
                priority=86 if "SMARTSCRIPTS_ZERO_COMPILED_DESPITE_REPEATED_TRACES" in finding_codes else 78,
                micro_instruction="Mine repeated sequences from cognitive_traces.jsonl into compiled deterministic SmartScripts.",
                backing_organs=("smartscripts_cerebellum",),
                source="structural_physics",
            )
        )

    if any(kw in task_lower for kw in ("refactor", "bug", "compete", "tournament", "architecture", "design", "risk")):
        backing_pt = ("patch_tournament", "hosted_jev") if bool(jev.get("available")) else ("patch_tournament", "repograph_wave_planner")
        candidates.append(
            SkillReflexEntry(
                skill_id="patch-tournament",
                trigger_reason="High-leverage change or architectural decision benefits from competing candidates.",
                priority=82,
                micro_instruction="Compare disjoint candidate fixes via patch_tournament before merging hub changes.",
                backing_organs=backing_pt,
                source="structural_physics",
            )
        )

    if any(kw in task_lower for kw in ("docs", "readme", "release", "roadmap", "manifest", "pr")):
        candidates.append(
            SkillReflexEntry(
                skill_id="living-docs-sync",
                trigger_reason="Documentation, release, or PR task benefits from manifest sync.",
                priority=76,
                micro_instruction="Check living docs manifest and keep README/diagram facts aligned with merged code.",
                backing_organs=("living_docs_sync",),
                source="structural_physics",
            )
        )

    if "PARALLEL_BUS_ARTIFICIALLY_CAPPED" in finding_codes:
        candidates.append(
            SkillReflexEntry(
                skill_id="unlimited-bus-uncap",
                trigger_reason="Topology config contains explicit integer concurrency caps.",
                priority=80,
                micro_instruction="Clear non-null integer topology caps in fractalpus.json to restore uncapped parallel dispatch.",
                backing_organs=("unlimited_parallel_bus",),
                source="structural_physics",
            )
        )

    # Always include a concise foundational reflex so 1..max_skills is guaranteed non-empty.
    candidates.append(
        SkillReflexEntry(
            skill_id="portal-compose",
            trigger_reason="Combine live organs rather than running tools in isolation.",
            priority=70,
            micro_instruction="Before single-tool execution, compose 2+ live organs (actuation, specialization, verification) with honest receipts.",
            backing_organs=tuple(
                oid for oid in ("repograph_wave_planner", "unlimited_parallel_bus")
                if bool(_get_organ_dict(graph_dict, oid).get("available"))
            ) or ("unlimited_parallel_bus",),
            source="structural_physics",
        )
    )

    if bool(ss.get("actuated")):
        candidates.append(
            SkillReflexEntry(
                skill_id="smartscripts-reuse",
                trigger_reason="Compiled SmartScripts with execution receipts are active.",
                priority=68,
                micro_instruction="Prefer already-compiled SmartScripts over re-issuing manual multi-step shell sequences.",
                backing_organs=("smartscripts_cerebellum",),
                source="structural_physics",
            )
        )

    dedup: dict[str, SkillReflexEntry] = {}
    for entry in sorted(candidates, key=lambda e: (-e.priority, e.skill_id)):
        if entry.skill_id not in dedup:
            dedup[entry.skill_id] = entry
    return tuple(_apply_limit(list(dedup.values()), max_skills))


def _render_hook_injection_text(
    *,
    repo_name: str,
    skills: Sequence[SkillReflexEntry],
    combos: Sequence[PortalCombo],
    dormancy_alerts: Sequence[DormancyFinding],
    squad: SquadRecommendation | None,
    max_chars: int,
    repo_root: Path,
    ops_dir: Path,
) -> str:
    limit = max(64, int(max_chars))
    lines: list[str] = [f"[PORTAL REFLEX | {repo_name}]"]
    if skills:
        lines.append("Skills:")
        for s in skills:
            lines.append(f"- {s.skill_id}: {s.micro_instruction}")
    if squad is not None:
        lines.append(
            f"Squad: {squad.name} ({squad.origin}, domain={squad.domain}, roles={','.join(squad.roles)})"
        )
    if combos:
        top = combos[0]
        lines.append(
            f"Top Combo: {top.combo_id} [{top.readiness} {top.synergy_score:.2f}] -> {top.first_action_command}"
        )
    if dormancy_alerts:
        alert_str = ", ".join(f"{a.severity}:{a.code}" for a in dormancy_alerts[:3])
        lines.append(f"Alerts: {alert_str}")

    raw_text = _sanitize_path_text("\n".join(lines), repo_root=repo_root, ops_dir=ops_dir)
    if len(raw_text) <= limit:
        return raw_text

    # Trim cleanly to <= limit characters on line boundary first, then ellipsis.
    kept: list[str] = []
    running = 0
    for ln in raw_text.splitlines():
        add_len = len(ln) + (1 if kept else 0)
        if running + add_len <= limit:
            kept.append(ln)
            running += add_len
        else:
            break
    if kept:
        joined = "\n".join(kept)
        if len(joined) <= limit:
            return joined
    if limit <= 3:
        return raw_text[:limit]
    return raw_text[: limit - 3].rstrip() + "..."


def _reflex_cache_key(root: Path, resolved_ops: Path) -> tuple[Any, ...]:
    watched = (
        resolved_ops / "ghost_hands_probe.json",
        resolved_ops / "ghost_hands_outcomes.jsonl",
        resolved_ops / "jev_receipts.jsonl",
        resolved_ops / "cognitive_traces.jsonl",
        resolved_ops / "fractalpus.json",
        resolved_ops / "fractalpus.local.json",
        resolved_ops / "MISSION.json",
        resolved_ops / "specialization" / "role_outcomes.jsonl",
        resolved_ops / "specialization" / "overlays.jsonl",
        resolved_ops / "specialization" / "squads.jsonl",
        resolved_ops / "specialization" / "selection_receipts.jsonl",
        resolved_ops / "smartscripts" / "capability_index.json",
        resolved_ops / "smartscripts" / "exec_receipts.jsonl",
        resolved_ops / "smartscripts" / "execution_receipts.jsonl",
    )
    mtimes = tuple(_safe_mtime_ns(p) for p in watched)
    return (os.path.normcase(str(root)), os.path.normcase(str(resolved_ops)), mtimes)


def _get_cached_structural_state(root: Path, resolved_ops: Path) -> dict[str, Any]:
    key = _reflex_cache_key(root, resolved_ops)
    with _CACHE_LOCK:
        cached = _STRUCTURAL_REFLEX_CACHE.get(key)
        if cached is not None:
            _STRUCTURAL_REFLEX_CACHE.move_to_end(key)
            return cached

    graph = _facade_attr("discover_live_organs", discover_live_organs)(root, resolved_ops)
    findings = _facade_attr("detect_dormant_portals", detect_dormant_portals)(graph)
    cfg = _read_json_safe(resolved_ops / "fractalpus.json")
    spec_snap = _read_specialization_snapshot(resolved_ops, _resolve_shift_dirs(resolved_ops, None, cfg))
    bundle = {
        "graph": graph,
        "graph_dict": graph.to_dict(),
        "findings": findings,
        "active_squads": spec_snap["active_squads"],
        "active_overlays": spec_snap["active_overlays"],
        "persisted_squads_count": int(spec_snap["active_squads_count"]),
        "active_overlays_count": int(spec_snap["active_overlays_count"]),
    }
    with _CACHE_LOCK:
        _STRUCTURAL_REFLEX_CACHE[key] = bundle
        _STRUCTURAL_REFLEX_CACHE.move_to_end(key)
        while len(_STRUCTURAL_REFLEX_CACHE) > _MAX_CACHE_ENTRIES:
            _STRUCTURAL_REFLEX_CACHE.popitem(last=False)
    return bundle


def _apply_reflex_evaluator(
    eval_result: Any,
    skills: tuple[SkillReflexEntry, ...],
    squad: SquadRecommendation | None,
    max_skills: int | None = None,
    *,
    valid_organ_ids: set[str] | None = None,
) -> tuple[tuple[SkillReflexEntry, ...], SquadRecommendation | None]:
    if not isinstance(eval_result, Mapping):
        return skills, squad

    allowed_organs = valid_organ_ids if valid_organ_ids is not None else _known_organ_ids()
    updated_skills = list(skills)
    raw_skills = eval_result.get("skills")
    if isinstance(raw_skills, list):
        parsed: list[SkillReflexEntry] = []
        for item in raw_skills:
            if not isinstance(item, Mapping):
                continue
            sid = str(item.get("skill_id") or "").strip()
            instr = str(item.get("micro_instruction") or "").strip()
            if not sid or not instr:
                continue
            raw_organs = item.get("backing_organs") or ()
            organs_t = (
                tuple(str(o) for o in raw_organs if str(o) in allowed_organs)
                if isinstance(raw_organs, (list, tuple))
                else ()
            )
            prio_raw = item.get("priority", 85)
            prio = int(prio_raw) if isinstance(prio_raw, (int, float)) and not isinstance(prio_raw, bool) else 85
            parsed.append(
                SkillReflexEntry(
                    skill_id=sid,
                    trigger_reason=str(item.get("trigger_reason") or "Refined by semantic evaluator."),
                    priority=prio,
                    micro_instruction=instr,
                    backing_organs=organs_t,
                    source="semantic_evaluator",
                )
            )
        if parsed:
            parsed.sort(key=lambda s: (-s.priority, s.skill_id))
            updated_skills = _apply_limit(parsed, max_skills)

    updated_squad = squad
    raw_sq = eval_result.get("recommended_squad")
    if isinstance(raw_sq, Mapping):
        roles_raw = raw_sq.get("roles") or ()
        roles_t = (
            tuple(str(r) for r in roles_raw if str(r).strip())
            if isinstance(roles_raw, (list, tuple))
            else ()
        )
        sq_name = str(raw_sq.get("name") or "").strip()
        if sq_name and roles_t:
            oids_raw = raw_sq.get("overlay_ids") or ()
            oids_t = (
                tuple(str(o) for o in oids_raw if str(o).strip())
                if isinstance(oids_raw, (list, tuple))
                else ()
            )
            updated_squad = SquadRecommendation(
                squad_id=str(raw_sq.get("squad_id") or "semantic-squad"),
                name=sq_name,
                origin=str(raw_sq.get("origin") or "emergent_blueprint"),
                domain=str(raw_sq.get("domain") or "general"),
                roles=roles_t,
                overlay_ids=oids_t,
                rationale=str(raw_sq.get("rationale") or "Refined by semantic evaluator."),
                activation_hint=str(raw_sq.get("activation_hint") or "fractalpus status"),
            )

    return tuple(updated_skills), updated_squad


def _apply_triage_signals_to_portal(
    signals: Mapping[str, Any],
    skills: tuple[SkillReflexEntry, ...],
    combos: list[PortalCombo],
    *,
    max_skills: int | None = None,
    max_combos: int | None = None,
) -> tuple[tuple[SkillReflexEntry, ...], list[PortalCombo], str]:
    """Boost skills & portal combos from Jev System-1 triage signals."""
    recommended = {str(cid) for cid in (signals.get("recommended_portal_combos") or ())}
    finding_codes = [str(c) for c in (signals.get("finding_codes") or ())]
    risk_tier = str(signals.get("risk_tier") or "low")
    requires_ui = bool(signals.get("requires_experiential_ui_check", False))
    requires_audit = bool(signals.get("requires_tdd_theater_audit", False))

    updated_combos: list[PortalCombo] = []
    for c in combos:
        if c.combo_id in recommended:
            boost = 0.14 if risk_tier in {"high", "critical"} else 0.08
            updated_combos.append(
                PortalCombo(
                    combo_id=c.combo_id,
                    title=c.title,
                    organs=c.organs,
                    live_organs=c.live_organs,
                    actuated_organs=c.actuated_organs,
                    missing_organs=c.missing_organs,
                    readiness=c.readiness,
                    synergy_score=round(min(0.99, c.synergy_score + boost), 4),
                    trajectory=c.trajectory,
                    domain_fit=c.domain_fit,
                    why_impossible_alone=c.why_impossible_alone,
                    first_action_command=c.first_action_command,
                    activation_steps=c.activation_steps,
                    source="jev_triage_reflex",
                    rationale=f"{c.rationale}; boosted by jev_triage_reflex (risk={risk_tier})",
                )
            )
        else:
            updated_combos.append(c)
    updated_combos.sort(key=lambda c: (-c.synergy_score, c.combo_id))
    updated_combos = _apply_limit(updated_combos, max_combos)

    extra_skills: list[SkillReflexEntry] = []
    if finding_codes or risk_tier in {"high", "critical"}:
        codes_label = ",".join(finding_codes[:3]) if finding_codes else risk_tier
        extra_skills.append(
            SkillReflexEntry(
                skill_id="jev-triage-reflex",
                trigger_reason=f"System-1 triage flagged {codes_label} (risk={risk_tier}).",
                priority=98 if risk_tier == "critical" else 93,
                micro_instruction="Address triage findings and run targeted verification before shipping.",
                backing_organs=("hosted_jev", "patch_tournament"),
                source="jev_triage_reflex",
            )
        )
    if requires_ui or requires_audit:
        extra_skills.append(
            SkillReflexEntry(
                skill_id="experiential-ui-oracle",
                trigger_reason="Changed surface requires synthetic/local-only Ghost Hands + eval_firewall TDD_THEATER check.",
                priority=96 if requires_ui else 90,
                micro_instruction="Route UI/runtime checks through GhostHandsSessionPool.run_experiential_tdd_theater_check (Hard Privacy Rail).",
                backing_organs=("ghost_hands_browser", "patch_tournament"),
                source="jev_triage_reflex",
            )
        )

    dedup: dict[str, SkillReflexEntry] = {}
    for entry in sorted([*extra_skills, *skills], key=lambda e: (-e.priority, e.skill_id)):
        if entry.skill_id not in dedup:
            dedup[entry.skill_id] = entry
    merged_skills = tuple(_apply_limit(list(dedup.values()), max_skills))
    return merged_skills, updated_combos, "jev_triage_reflex"


def select_autonomic_skill_reflexes(
    repo_root: str | Path = ".",
    task_context: str | Mapping[str, Any] = "",
    organ_graph: OrganGraph | Mapping[str, Any] | None = None,
    evaluator: Callable[..., Any] | None = None,
    *,
    ops_dir: str | Path | None = None,
    max_skills: int | None = None,
    max_combos: int | None = None,
    max_chars: int = DEFAULT_REFLEX_CAPSULE_MAX_CHARS,
    triage_report: Mapping[str, Any] | Any | None = None,
    use_jev_triage: bool = False,
    experiential_check_fn: Callable[[Mapping[str, Any]], Any] | None = None,
) -> AutonomicReflexCapsule:
    """Assemble a compact, leak-free AutonomicReflexCapsule (< 15ms warm path)."""
    t0 = time.perf_counter()
    root = Path(repo_root).resolve()
    resolved_ops = _resolve_ops_dir(root, ops_dir).resolve()
    task_text = _goal_to_text(task_context)
    task_lower = task_text.lower()
    now = datetime.now(timezone.utc)

    if organ_graph is None:
        bundle = _get_cached_structural_state(root, resolved_ops)
        gd: dict[str, Any] = bundle["graph_dict"]
        all_findings: list[DormancyFinding] = bundle["findings"]
        active_squads = bundle["active_squads"]
        active_overlays = bundle["active_overlays"]
        persisted_squads_count = int(bundle["persisted_squads_count"])
        active_overlays_count = int(bundle["active_overlays_count"])
    else:
        gd = _as_graph_dict(organ_graph)
        all_findings = _facade_attr("detect_dormant_portals", detect_dormant_portals)(gd)
        spec_dir = resolved_ops / "specialization"
        squads_rows, _ = _read_jsonl_tail(spec_dir / "squads.jsonl")
        overlays_rows, _ = _read_jsonl_tail(spec_dir / "overlays.jsonl")
        active_squads = [r for r in squads_rows if _is_active_squad(r)]
        active_overlays = [r for r in overlays_rows if _is_active_overlay(r)]
        spec_node = _get_organ_dict(gd, "emergent_specialization")
        spec_ev = spec_node.get("evidence") if isinstance(spec_node.get("evidence"), Mapping) else {}
        persisted_squads_count = max(
            len(active_squads), int(spec_ev.get("active_squads_count") or 0)
        )
        active_overlays_count = max(
            len(active_overlays), int(spec_ev.get("active_overlays_count") or 0)
        )

    profile = gd.get("repo_profile") if isinstance(gd.get("repo_profile"), Mapping) else {}
    repo_stacks = tuple(str(s) for s in (profile.get("stacks") or ()))
    repo_name = str(gd.get("repo_name") or profile.get("repo_name") or root.name)

    combos = _facade_attr("propose_portal_combos", propose_portal_combos)(
        gd,
        task_text,
        evaluator=None,
        max_combos=None
        if (triage_report is not None or use_jev_triage)
        else _normalize_limit(max_combos),
    )
    alerts = tuple(f for f in all_findings if f.severity in {"P0", "P1"})
    skills = _select_structural_skills(gd, all_findings, task_lower, max_skills)
    squad: SquadRecommendation | None = _recommend_squad(
        active_squads=active_squads,
        active_overlays=active_overlays,
        repo_stacks=repo_stacks,
        task_lower=task_lower,
    )

    evaluator_used = "structural_fast_path"
    mandatory_blocker: SkillReflexEntry | None = None
    if triage_report is not None or use_jev_triage:
        try:
            from fractalpus.jev_triage_reflex import (
                build_portal_triage_signals,
                run_jev_triage_reflex,
            )

            eff_report = (
                triage_report
                if triage_report is not None
                else run_jev_triage_reflex(repo_root=root, offline=True)
            )
            signals = build_portal_triage_signals(eff_report)
            skills, combos, evaluator_used = _apply_triage_signals_to_portal(
                signals,
                skills,
                combos,
                max_skills=max_skills,
                max_combos=max_combos,
            )
            if experiential_check_fn is not None and (
                signals["requires_experiential_ui_check"]
                or signals["requires_tdd_theater_audit"]
            ):
                try:
                    oracle_res = experiential_check_fn(signals)
                    oracle_dict = oracle_res.to_dict() if hasattr(oracle_res, "to_dict") else (
                        dict(oracle_res) if isinstance(oracle_res, Mapping) else {}
                    )
                    verdict = str(oracle_dict.get("verdict") or "ORACLE_MISSING_VERDICT")
                except Exception as exc:  # noqa: BLE001 - record oracle error verdict
                    verdict = f"ORACLE_ERROR:{exc.__class__.__name__}"
                if verdict != "PASS":
                    mandatory_blocker = SkillReflexEntry(
                        skill_id="anti-tdd-theater-blocker",
                        trigger_reason=f"Experiential oracle returned {verdict}.",
                        priority=100,
                        micro_instruction="Resolve TDD_THEATER or Hard Privacy Rail violations before claiming green.",
                        backing_organs=("ghost_hands_browser",),
                        source="experiential_oracle",
                    )
                    skills = tuple(
                        _apply_limit(
                            [mandatory_blocker, *[s for s in skills if s.skill_id != mandatory_blocker.skill_id]],
                            max_skills,
                        )
                    )
        except Exception:  # noqa: BLE001, S110 - fail-open triage signal overlay
            pass

    if evaluator is not None and callable(evaluator):
        payload = {
            "task_context": task_context,
            "goal_context": task_context,
            "repo_profile": dict(profile),
            "organs": gd.get("organs", {}),
            "dormancy_findings": [f.to_dict() for f in all_findings],
            "candidate_combos": [c.to_dict() for c in combos],
            "active_skills": [s.to_dict() for s in skills],
            "recommended_squad": squad.to_dict() if squad is not None else None,
        }
        try:
            eval_result = evaluator(payload)
            if isinstance(eval_result, Mapping):
                evaluator_used = (
                    "hosted_jev"
                    if getattr(evaluator, "__name__", "") == "_jev_eval"
                    else "custom_evaluator"
                )
                skills, squad = _apply_reflex_evaluator(
                    eval_result,
                    skills,
                    squad,
                    max_skills,
                    valid_organ_ids=_known_organ_ids(gd),
                )
                if eval_result.get("rankings") or eval_result.get("combo_rankings") or eval_result.get("novel_combos"):
                    combos = _apply_combo_evaluator_result(combos, eval_result, gd)
                    combos.sort(key=lambda c: (-c.synergy_score, c.combo_id))
                    combos = _apply_limit(combos, max_combos)
            elif isinstance(eval_result, list):
                evaluator_used = "custom_evaluator"
                combos = _apply_combo_evaluator_result(combos, eval_result, gd)
                combos.sort(key=lambda c: (-c.synergy_score, c.combo_id))
                combos = _apply_limit(combos, max_combos)
        except Exception:  # noqa: BLE001 - fail-open evaluator fallback
            evaluator_used = "structural_fast_path"

    # Reapply mandatory oracle blocker after semantic evaluation so evaluators cannot erase it.
    if mandatory_blocker is not None:
        skills = tuple(
            _apply_limit(
                [mandatory_blocker, *[s for s in skills if s.skill_id != mandatory_blocker.skill_id]],
                max_skills,
            )
        )

    hook_text = _render_hook_injection_text(
        repo_name=repo_name,
        skills=skills,
        combos=combos,
        dormancy_alerts=alerts,
        squad=squad,
        max_chars=max_chars,
        repo_root=root,
        ops_dir=resolved_ops,
    )
    latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    return AutonomicReflexCapsule(
        schema_version=SCHEMA_VERSION,
        generated_utc=_format_utc(now) or "",
        repo_name=repo_name,
        latency_ms=latency_ms,
        evaluator_used=evaluator_used,
        active_skills=skills,
        portal_combos=tuple(combos),
        dormancy_alerts=alerts,
        recommended_squad=squad,
        persisted_squads_count=persisted_squads_count,
        active_overlays_count=active_overlays_count,
        hook_injection_text=hook_text,
    )


def compose_portal_with_triage_and_oracle(
    repo_root: str | Path = ".",
    task_context: str | Mapping[str, Any] = "",
    *,
    triage_report: Mapping[str, Any] | Any | None = None,
    files: Sequence[str | Path] | None = None,
    offline: bool = True,
    pool: Any | None = None,
    backend: str = "headless_browser_cdp",
    agent_id: str = "portal-oracle",
    probe_fn: Callable[..., dict[str, Any]] | None = None,
    probe_payload: dict[str, Any] | None = None,
    witness_fn: Callable[[Any], bool] | None = None,
    defect_mutant: Any = None,
    clean_impl: Any = None,
    manifest: Any = None,
    require_live_execution: bool = True,
    declared_all_pass: bool = False,
    force_experiential: bool = False,
    ops_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Compose portal reflexes from Jev System-1 triage and run Ghost Hands + eval_firewall oracle when triggered."""
    from fractalpus.jev_triage_reflex import (
        build_portal_triage_signals,
        run_jev_triage_reflex,
    )

    root = Path(repo_root).resolve()
    eff_report = (
        triage_report
        if triage_report is not None
        else run_jev_triage_reflex(repo_root=root, files=files, offline=offline)
    )
    signals = build_portal_triage_signals(eff_report)
    oracle_receipt_dict: dict[str, Any] | None = None

    def _run_oracle(sig: Mapping[str, Any]) -> dict[str, Any]:
        nonlocal oracle_receipt_dict
        from fractalpus.ghost_hands_pool import GhostHandsSessionPool

        owns_pool = pool is None
        active_pool = pool if pool is not None else GhostHandsSessionPool(
            kill_switch_path=root / ".ops" / "ghost_hands_kill_switch",
            telemetry_path=None,
            allow_simulated=False,
        )
        try:
            receipt = active_pool.run_experiential_tdd_theater_check(
                backend,
                agent_id,
                probe_fn,
                check_id="portal_experiential_check",
                surface="ui_runtime" if sig.get("requires_experiential_ui_check") else "runtime_contract",
                payload=probe_payload,
                witness_fn=witness_fn,
                defect_mutant=defect_mutant,
                clean_impl=clean_impl,
                manifest=manifest,
                require_live_execution=require_live_execution,
                declared_all_pass=declared_all_pass,
            )
            oracle_receipt_dict = receipt.to_dict()
            return oracle_receipt_dict
        except Exception as exc:  # noqa: BLE001 - structured oracle error receipt
            is_privacy = isinstance(exc, ValueError) and "hard_privacy_rail_violation" in str(exc)
            oracle_receipt_dict = {
                "schema_version": "fractalpus.tdd_theater_oracle.v1",
                "verdict": "PRIVACY_VIOLATION" if is_privacy else "ORACLE_ERROR",
                "tdd_theater_detected": not is_privacy,
                "privacy_rail_ok": not is_privacy,
                "error_type": exc.__class__.__name__,
            }
            return oracle_receipt_dict
        finally:
            if owns_pool:
                active_pool.close()

    should_run_oracle = bool(
        force_experiential
        or signals["requires_experiential_ui_check"]
        or signals["requires_tdd_theater_audit"]
    )
    if should_run_oracle:
        _run_oracle(signals)
    reflex = select_autonomic_skill_reflexes(
        root,
        task_context,
        ops_dir=ops_dir,
        triage_report=eff_report,
        experiential_check_fn=(lambda _sig: oracle_receipt_dict) if should_run_oracle else None,
    )
    gate_passed = (not should_run_oracle) or (
        isinstance(oracle_receipt_dict, Mapping)
        and oracle_receipt_dict.get("verdict") == "PASS"
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "reflex_capsule": reflex.to_dict(),
        "triage_signals": signals,
        "oracle_receipt": oracle_receipt_dict,
        "gate_passed": gate_passed,
    }
