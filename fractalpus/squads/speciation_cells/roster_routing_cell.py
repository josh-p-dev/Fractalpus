"""Task-to-squad routing and complementary roster chemistry selection cell."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.specialization import SpecializationStore, SquadBlueprintV1
from fractalpus.specialization._helpers import _globs_overlap
from fractalpus.squads.catalog import _invoke_squad_spec_s0
from fractalpus.strangler_cells.smartscript_cli_and_speciation_helpers import (
    as_float as _as_float,
)
from fractalpus.strangler_cells.smartscript_cli_and_speciation_helpers import (
    as_str_tuple as _as_str_tuple,
)
from fractalpus.strangler_cells.smartscript_cli_and_speciation_helpers import (
    normalize_rel_path as _normalize_rel_path,
)
from fractalpus.strangler_cells.smartscript_cli_and_speciation_helpers import (
    tokenize as _tokenize,
)


def resolve_squad_for_task_impl(
    repo_root: str | Path,
    task_title: str,
    *,
    owned_globs: Sequence[str] = (),
    repo_stack: Sequence[str] = (),
    include_shadow: bool = True,
    invoke_s0: Callable[..., dict[str, Any] | None] | None = None,
    emit_effect: Callable[..., Any] | None = None,
    store_cls: type[SpecializationStore] = SpecializationStore,
) -> SquadBlueprintV1 | None:
    """Select the highest-scoring non-retired squad matching a task."""
    root = Path(repo_root).resolve()
    store_dir = root / ".ops" / "specialization"
    if not (store_dir / "squads.jsonl").is_file():
        return None
    store = store_cls(
        store_dir,
        resolve_worktree=False,
        auto_evolve=False,
        repo_root=root,
    )
    squads = store.load_squads_jsonl()
    if not squads:
        return None
    from fractalpus.specialization.squads import is_squad_compatible_with_repo

    squads = [s for s in squads if is_squad_compatible_with_repo(s.squad_id, root)]
    if not squads:
        return None

    task_tokens = _tokenize(task_title)
    stack_tokens = _tokenize(" ".join(str(x) for x in repo_stack))
    query_tokens = task_tokens | stack_tokens
    norm_owned = [_normalize_rel_path(g) for g in owned_globs if _normalize_rel_path(g)]

    best_squad: SquadBlueprintV1 | None = None
    best_score: float = 0.0
    backend = "python_fallback"

    squads_by_id: dict[str, SquadBlueprintV1] = {s.squad_id: s for s in squads}
    squads_payload = [
        {
            "squad_id": squad.squad_id,
            "state": str(squad.state or ""),
            "squad_tokens": sorted(
                _tokenize(
                    " ".join(
                        [
                            squad.squad_id,
                            squad.domain_signature,
                            " ".join(squad.task_families),
                            " ".join(m.domain_focus for m in squad.members),
                        ]
                    )
                )
            ),
            "member_globs": [
                _normalize_rel_path(g)
                for m in squad.members
                for g in m.owned_globs
                if _normalize_rel_path(g)
            ],
            "causal_synergy_score": float(squad.causal_synergy_score),
            "squad_pass_rate": float(squad.squad_pass_rate),
        }
        for squad in squads
    ]
    s0_fn = invoke_s0 or _invoke_squad_spec_s0
    s0_resp = s0_fn(
        "resolve_task",
        {
            "query_tokens": sorted(query_tokens),
            "owned_globs": norm_owned,
            "include_shadow": bool(include_shadow),
            "squads": squads_payload,
        },
        repo_root=root,
    )
    if s0_resp is not None:
        s0_best_id = str(s0_resp.get("best_squad_id") or "").strip()
        s0_best_score = _as_float(s0_resp.get("best_score", 0.0), 0.0)
        if s0_best_score > 0.0 and s0_best_id in squads_by_id:
            best_squad = squads_by_id[s0_best_id]
            best_score = s0_best_score
            backend = "blood_s0"
        elif s0_best_score <= 0.0 and not s0_best_id:
            best_squad = None
            best_score = 0.0
            backend = "blood_s0"

    if backend != "blood_s0":
        for squad in squads:
            if squad.state == "RETIRED":
                continue
            if squad.state == "SHADOW_EVAL" and not include_shadow:
                continue

            squad_tokens = _tokenize(
                " ".join(
                    [
                        squad.squad_id,
                        squad.domain_signature,
                        " ".join(squad.task_families),
                        " ".join(m.domain_focus for m in squad.members),
                    ]
                )
            )
            overlap = len(query_tokens & squad_tokens)

            glob_hits = 0
            if norm_owned:
                squad_globs = [
                    g
                    for m in squad.members
                    for g in m.owned_globs
                    if _normalize_rel_path(g)
                ]
                for qg in norm_owned:
                    if any(_globs_overlap(qg, sg) for sg in squad_globs):
                        glob_hits += 1

            if overlap == 0 and glob_hits == 0:
                continue

            score = float(overlap) * 1.0 + float(glob_hits) * 2.5
            if squad.state == "ACTIVE":
                score += 0.5
            score += max(-0.5, min(0.5, float(squad.causal_synergy_score)))
            score += max(0.0, min(0.25, float(squad.squad_pass_rate) * 0.25))

            if score > best_score or (
                score == best_score
                and best_squad is not None
                and squad.squad_id < best_squad.squad_id
            ):
                best_score = score
                best_squad = squad

    if emit_effect is not None:
        emit_effect(
            action="resolve_squad_for_task",
            consumer_id="squads.task_resolver_consumer",
            activation_mechanism="fractalpus.squads.speciation_engine:resolve_squad_for_task",
            before=f"unresolved:{task_title[:48]}",
            after=(
                f"resolved:{best_squad.squad_id}"
                if best_squad is not None
                else "unresolved:none"
            ),
            receipt_id=(
                f"resolve:{best_squad.squad_id}"
                if best_squad is not None
                else "resolve:none"
            ),
            effective=best_squad is not None,
            crashed=False,
            detail={
                "squad_id": best_squad.squad_id if best_squad is not None else None,
                "best_score": round(float(best_score), 4),
                "backend": backend,
            },
        )
    return best_squad


def select_complementary_roster_impl(
    candidates: Sequence[Mapping[str, Any]],
    *,
    required_skills: Sequence[str] = (),
    repo_root: str | Path | None = None,
    invoke_s0: Callable[..., dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Select a complementary, disjoint-glob squad roster with zero hardcoded size caps."""
    req_skill_list = sorted(
        {str(s).strip().lower() for s in required_skills if str(s).strip()}
    )
    req_skill_set = set(req_skill_list)

    normalized_candidates: list[dict[str, Any]] = []
    for idx, raw in enumerate(candidates):
        if not isinstance(raw, Mapping):
            raise TypeError(
                f"candidates[{idx}] must be a mapping, got {type(raw).__name__}"
            )
        raw_member_id = raw.get("member_id")
        if raw_member_id is None or not isinstance(raw_member_id, str):
            raise ValueError(f"candidates[{idx}].member_id must be a non-empty string")
        member_id = raw_member_id.strip()
        if not member_id:
            raise ValueError(f"candidates[{idx}].member_id must be a non-empty string")
        role = str(raw.get("role") or "builder").strip().lower() or "builder"
        skills = sorted(
            {
                str(s).strip().lower()
                for s in _as_str_tuple(raw.get("skills"))
                if str(s).strip()
            }
        )
        synergy_tags = sorted(
            {
                str(t).strip().lower()
                for t in _as_str_tuple(raw.get("synergy_tags"))
                if str(t).strip()
            }
        )
        owned_globs = [
            _normalize_rel_path(g)
            for g in _as_str_tuple(raw.get("owned_globs"))
            if _normalize_rel_path(g)
        ]
        raw_fitness = raw.get("base_fitness", 0.0)
        if isinstance(raw_fitness, bool) or not isinstance(raw_fitness, (int, float)):
            raise TypeError(
                f"candidates[{idx}].base_fitness must be a real number (not bool), "
                f"got {type(raw_fitness).__name__}"
            )
        base_fitness = float(raw_fitness)
        if not math.isfinite(base_fitness):
            raise ValueError(
                f"candidates[{idx}].base_fitness must be finite, got {raw_fitness!r}"
            )
        normalized_candidates.append(
            {
                "member_id": member_id,
                "role": role,
                "skills": skills,
                "synergy_tags": synergy_tags,
                "owned_globs": owned_globs,
                "base_fitness": base_fitness,
            }
        )
    normalized_candidates.sort(key=lambda c: c["member_id"])

    s0_fn = invoke_s0 or _invoke_squad_spec_s0
    s0_resp = s0_fn(
        "select_roster",
        {
            "required_skills": req_skill_list,
            "candidates": normalized_candidates,
        },
        repo_root=repo_root,
    )
    if s0_resp is not None and isinstance(s0_resp.get("selected"), list):
        return {
            "ok": True,
            "backend": "blood_s0",
            "selected": list(s0_resp["selected"]),
            "total_chemistry_score": _as_float(
                s0_resp.get("total_chemistry_score", 0.0), 0.0
            ),
            "role_diversity_count": int(s0_resp.get("role_diversity_count", 0)),
            "required_skill_coverage": _as_float(
                s0_resp.get("required_skill_coverage", 0.0), 0.0
            ),
        }

    covered_skills: set[str] = set()
    selected_roles: set[str] = set()
    selected_synergy_tags: set[str] = set()
    selected_globs: list[str] = []
    selected: list[dict[str, Any]] = []
    remaining = list(normalized_candidates)

    while remaining:
        best_idx = -1
        best_marginal = 0.0
        best_new_skills: list[str] = []

        for idx, cand in enumerate(remaining):
            cand_globs = cand["owned_globs"]
            if (
                cand_globs
                and selected_globs
                and any(
                    _globs_overlap(cg, sg)
                    for cg in cand_globs
                    for sg in selected_globs
                )
            ):
                continue

            cand_skills = set(cand["skills"])
            cand_synergy = set(cand["synergy_tags"])
            new_skills = cand_skills - covered_skills
            new_req_skills = len(new_skills & req_skill_set)
            new_extra_skills = len(new_skills - req_skill_set)
            redundant_skills = len(cand_skills & covered_skills)
            role_bonus = 6.0 if cand["role"] not in selected_roles else 0.0
            synergy_bonus = (
                3.0 * len(cand_synergy & selected_synergy_tags)
                if selected
                else 1.0 * len(cand_synergy)
            )
            marginal_score = (
                new_req_skills * 10.0
                + new_extra_skills * 2.0
                - redundant_skills * 1.5
                + role_bonus
                + synergy_bonus
                + cand["base_fitness"] * 4.0
            )
            if marginal_score > best_marginal:
                best_marginal = marginal_score
                best_idx = idx
                best_new_skills = sorted(new_skills)

        if best_idx < 0:
            break

        chosen = remaining.pop(best_idx)
        selected.append(
            {
                "member_id": chosen["member_id"],
                "role": chosen["role"],
                "marginal_score": round(float(best_marginal), 6),
                "covered_new_skills": best_new_skills,
            }
        )
        covered_skills.update(chosen["skills"])
        selected_roles.add(chosen["role"])
        selected_synergy_tags.update(chosen["synergy_tags"])
        selected_globs.extend(chosen["owned_globs"])

    total_chemistry = round(sum(float(item["marginal_score"]) for item in selected), 6)
    req_coverage = (
        round(len(covered_skills & req_skill_set) / len(req_skill_set), 6)
        if req_skill_set
        else 1.0
    )
    return {
        "ok": True,
        "backend": "python_fallback",
        "selected": selected,
        "total_chemistry_score": total_chemistry,
        "role_diversity_count": len(selected_roles),
        "required_skill_coverage": req_coverage,
    }
