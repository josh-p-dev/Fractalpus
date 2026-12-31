from __future__ import annotations

import json
import math
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.portal_composer_cells.catalog_specs import _BUILTIN_COMBO_SPECS
from fractalpus.portal_composer_cells.constants import (
    _apply_limit,
    _facade_attr,
    _known_organ_ids,
    _load_auto_composer,
    _normalize_limit,
)
from fractalpus.portal_composer_cells.dormancy import (
    _as_graph_dict,
    _get_organ_dict,
    detect_dormant_portals,
)
from fractalpus.portal_composer_cells.models import OrganGraph, PortalCombo


def compose_with_auto_composer(
    goal: str,
    repo_root: str | Path = ".",
    *,
    llm_fn: Callable[[str, list[dict[str, Any]]], Any] | None = None,
    jev_fn: Callable[[dict[str, Any], str], Any] | None = None,
    visited_stack: Sequence[str] | None = None,
    composition_id: str | None = None,
    top_k: int = 12,
    source_tokens_est: int | None = None,
) -> dict[str, Any] | None:
    """Delegate recursive portal DAG composition to ``auto_composer`` (fail-open)."""
    ac = _load_auto_composer()
    if ac is None:
        return None
    discover_fn = getattr(ac, "discover_portal_catalog", None)
    compose_fn = getattr(ac, "compose_portal_plan", None)
    if not callable(discover_fn) or not callable(compose_fn):
        return None
    try:
        catalog = discover_fn(repo_root)
        plan = compose_fn(
            goal,
            catalog,
            llm_fn=llm_fn,
            jev_fn=jev_fn,
            visited_stack=visited_stack,
            composition_id=composition_id,
            top_k=top_k,
            source_tokens_est=source_tokens_est,
        )
        to_dict = getattr(plan, "to_dict", None)
        if callable(to_dict):
            result = to_dict()
            return dict(result) if isinstance(result, Mapping) else None
        if isinstance(plan, Mapping):
            return dict(plan)
        return None
    except Exception:  # noqa: BLE001 - fail-open auto_composer delegation
        return None

def _goal_to_text(goal_context: str | Mapping[str, Any]) -> str:
    if isinstance(goal_context, str):
        return goal_context.strip()
    if isinstance(goal_context, Mapping):
        try:
            return json.dumps(dict(goal_context), sort_keys=True, ensure_ascii=False)
        except Exception:  # noqa: BLE001 - fallback to str() for non-serializable mapping
            return str(goal_context)
    return str(goal_context or "").strip()


def _partition_organs(
    organ_ids: Sequence[str],
    graph_dict: Mapping[str, Any],
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], str]:
    """Mechanically partition combo organs into live/actuated/missing + truthful readiness."""
    live: list[str] = []
    actuated: list[str] = []
    missing: list[str] = []
    for oid in organ_ids:
        node = _get_organ_dict(graph_dict, oid)
        status = str(node.get("status", "unavailable"))
        available = bool(node.get("available"))
        if status == "actuated":
            actuated.append(oid)
            live.append(oid)
        elif available and status != "dormant":
            live.append(oid)
        else:
            missing.append(oid)

    if not missing:
        readiness = "ready_now"
    elif not live:
        readiness = "activate_to_unlock"
    else:
        readiness = "partial"
    return tuple(live), tuple(actuated), tuple(missing), readiness


def _score_combo_structural(
    organs: tuple[str, ...],
    live_organs: tuple[str, ...],
    actuated_organs: tuple[str, ...],
    domain_fit: tuple[str, ...],
    keywords: Sequence[str],
    repo_stacks: set[str],
    goal_lower: str,
) -> tuple[float, str]:
    total = max(1, len(organs))
    live_ratio = len(live_organs) / total
    actuated_ratio = len(actuated_organs) / total
    stack_hit = len(set(domain_fit) & repo_stacks) / max(1, len(domain_fit)) if domain_fit else 0.0
    kw_hits = sum(1 for kw in keywords if isinstance(kw, str) and kw in goal_lower) if goal_lower else 0
    kw_bonus = min(0.24, kw_hits * 0.08)

    score = 0.25 + (0.30 * live_ratio) + (0.18 * actuated_ratio) + (0.12 * stack_hit) + kw_bonus
    score = max(0.05, min(0.99, round(score, 4)))

    reasons: list[str] = [f"{len(live_organs)}/{len(organs)} live"]
    if actuated_organs:
        reasons.append(f"{len(actuated_organs)} actuated")
    if stack_hit > 0:
        matched = sorted(set(domain_fit) & repo_stacks)
        reasons.append(f"stack fit: {', '.join(matched[:3])}")
    if kw_hits > 0:
        reasons.append(f"{kw_hits} goal signal(s)")
    return score, "; ".join(reasons)


def propose_portal_combos(
    organ_graph: OrganGraph | Mapping[str, Any],
    goal_context: str | Mapping[str, Any] = "",
    evaluator: Callable[..., Any] | None = None,
    *,
    max_combos: int | None = None,
) -> list[PortalCombo]:
    """Synthesize and rank 2-4 organ portal combos with optional semantic evaluator."""
    gd = _as_graph_dict(organ_graph)
    profile = gd.get("repo_profile") if isinstance(gd.get("repo_profile"), Mapping) else {}
    raw_stacks = profile.get("stacks")
    repo_stacks = (
        {str(s) for s in raw_stacks}
        if isinstance(raw_stacks, (list, tuple, set, frozenset))
        else set()
    )
    goal_text = _goal_to_text(goal_context)
    goal_lower = goal_text.lower()
    cap = _normalize_limit(max_combos)

    combos: list[PortalCombo] = []
    for spec in _BUILTIN_COMBO_SPECS:
        if not isinstance(spec, Mapping):
            continue
        raw_spec_organs = spec.get("organs")
        if not isinstance(raw_spec_organs, (list, tuple)) or not raw_spec_organs:
            continue
        organs_t = tuple(str(o) for o in raw_spec_organs)
        live_t, actuated_t, missing_t, readiness = _partition_organs(organs_t, gd)
        domain_fit_t = tuple(str(d) for d in spec["domain_fit"])
        score, rationale = _score_combo_structural(
            organs_t,
            live_t,
            actuated_t,
            domain_fit_t,
            spec.get("keywords") or (),
            repo_stacks,
            goal_lower,
        )
        combos.append(
            PortalCombo(
                combo_id=str(spec["combo_id"]),
                title=str(spec["title"]),
                organs=organs_t,
                live_organs=live_t,
                actuated_organs=actuated_t,
                missing_organs=missing_t,
                readiness=readiness,
                synergy_score=score,
                trajectory=str(spec["trajectory"]),
                domain_fit=domain_fit_t,
                why_impossible_alone=str(spec["why_impossible_alone"]),
                first_action_command=str(spec["first_action_command"]),
                activation_steps=tuple(str(s) for s in spec["activation_steps"]),
                source="structural_recombinator",
                rationale=rationale,
            )
        )

    combos.sort(key=lambda c: (-c.synergy_score, c.combo_id))

    if evaluator is not None and callable(evaluator):
        findings = _facade_attr("detect_dormant_portals", detect_dormant_portals)(gd)
        payload = {
            "goal_context": goal_context,
            "repo_profile": dict(profile),
            "organs": gd.get("organs", {}),
            "dormancy_findings": [f.to_dict() for f in findings],
            "candidate_combos": [c.to_dict() for c in combos],
        }
        try:
            eval_result = evaluator(payload)
            combos = _apply_combo_evaluator_result(combos, eval_result, gd)
        except Exception:  # noqa: BLE001, S110 - graceful fallback to structural ranking
            pass

    combos.sort(key=lambda c: (-c.synergy_score, c.combo_id))
    return _apply_limit(combos, cap)


def _apply_combo_evaluator_result(
    base_combos: list[PortalCombo],
    eval_result: Any,
    graph_dict: Mapping[str, Any],
) -> list[PortalCombo]:
    by_id: dict[str, PortalCombo] = {c.combo_id: c for c in base_combos}
    rankings: list[Any] = []
    novel_items: list[Any] = []

    if isinstance(eval_result, Mapping):
        raw_rankings = eval_result.get("rankings") or eval_result.get("combo_rankings") or []
        raw_novel = eval_result.get("novel_combos") or []
        if isinstance(raw_rankings, list):
            rankings = raw_rankings
        if isinstance(raw_novel, list):
            novel_items = raw_novel
    elif isinstance(eval_result, list):
        for item in eval_result:
            if not isinstance(item, Mapping):
                continue
            if item.get("combo_id") in by_id and not item.get("organs"):
                rankings.append(item)
            elif item.get("organs"):
                novel_items.append(item)
            else:
                rankings.append(item)
    else:
        return base_combos

    for entry in rankings:
        if not isinstance(entry, Mapping):
            continue
        cid = str(entry.get("combo_id") or "").strip()
        if cid not in by_id:
            continue
        old = by_id[cid]
        new_score = old.synergy_score
        raw_score = entry.get("synergy_score")
        if (
            isinstance(raw_score, (int, float))
            and not isinstance(raw_score, bool)
            and math.isfinite(float(raw_score))
        ):
            new_score = max(0.0, min(1.0, float(raw_score)))
        new_rationale = str(entry.get("rationale") or old.rationale)
        by_id[cid] = PortalCombo(
            combo_id=old.combo_id,
            title=old.title,
            organs=old.organs,
            live_organs=old.live_organs,
            actuated_organs=old.actuated_organs,
            missing_organs=old.missing_organs,
            readiness=old.readiness,
            synergy_score=round(new_score, 4),
            trajectory=old.trajectory,
            domain_fit=old.domain_fit,
            why_impossible_alone=old.why_impossible_alone,
            first_action_command=old.first_action_command,
            activation_steps=old.activation_steps,
            source="semantic_evaluator",
            rationale=new_rationale,
        )

    valid_organ_ids = _known_organ_ids(graph_dict)
    for item in novel_items:
        if not isinstance(item, Mapping):
            continue
        raw_organs = item.get("organs")
        if not isinstance(raw_organs, (list, tuple)):
            continue
        cleaned_organs: list[str] = []
        for o in raw_organs:
            if not isinstance(o, str):
                continue
            os_id = o.strip()
            if os_id in valid_organ_ids and os_id not in cleaned_organs:
                cleaned_organs.append(os_id)
        if len(cleaned_organs) < 2 or len(cleaned_organs) > 4:
            continue
        cid = str(item.get("combo_id") or "").strip()
        title = str(item.get("title") or "").strip()
        if not cid or not title:
            continue
        # Mechanically re-verify readiness against the live organ graph.
        live_t, actuated_t, missing_t, readiness = _partition_organs(cleaned_organs, graph_dict)
        raw_score = item.get("synergy_score", 0.75)
        score = (
            max(0.0, min(1.0, float(raw_score)))
            if (
                isinstance(raw_score, (int, float))
                and not isinstance(raw_score, bool)
                and math.isfinite(float(raw_score))
            )
            else 0.75
        )
        domain_fit_raw = item.get("domain_fit") or ()
        domain_fit_t = (
            tuple(str(d) for d in domain_fit_raw if str(d).strip())
            if isinstance(domain_fit_raw, (list, tuple))
            else ()
        )
        steps_raw = item.get("activation_steps") or ()
        steps_t = (
            tuple(str(s) for s in steps_raw if str(s).strip())
            if isinstance(steps_raw, (list, tuple))
            else ("Verify each organ status via fractalpus portals --json.",)
        )
        by_id[cid] = PortalCombo(
            combo_id=cid,
            title=title,
            organs=tuple(cleaned_organs),
            live_organs=live_t,
            actuated_organs=actuated_t,
            missing_organs=missing_t,
            readiness=readiness,
            synergy_score=round(score, 4),
            trajectory=str(item.get("trajectory") or ""),
            domain_fit=domain_fit_t,
            why_impossible_alone=str(item.get("why_impossible_alone") or ""),
            first_action_command=str(item.get("first_action_command") or "fractalpus status"),
            activation_steps=steps_t,
            source="semantic_evaluator",
            rationale=str(item.get("rationale") or "Proposed by semantic evaluator."),
        )

    return list(by_id.values())
