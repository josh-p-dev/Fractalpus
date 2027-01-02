"""Emergent specialist squad evolution, selection, and manifest injection.

Extracted from ``fractalpus.specialization_selector`` with unlimited strictly
disjoint domain builders (no artificial domain slice caps) and normalized core
roles grounded in ``fractalpus.specialization.domain_synthesis``.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.topology_ledger import canonical_json_sha256

from ._helpers import (
    _as_float,
    _as_int,
    _as_str_tuple,
    _bump_minor_version,
    _globs_overlap,
    _normalize_glob_for_overlap,
    _report_get,
    _verify_disjoint_globs,
    validate_squad_blueprint_disjointness,
)
from ._storage import _locked_append_jsonl
from .constants import _MIN_OVERLAY_CHARS, DEFAULT_STORE_DIR
from .domain_synthesis import (
    normalize_core_role,
    synthesize_domain_instructions,
)
from .firewall import _check_overlay_boundary_firewall
from .models import SquadBlueprintV1, SquadMemberV1
from .overlays import (
    _is_expired_utc,
    _sanitize_domain_token,
    discover_repo_domains,
    resolve_auto_overlay,
)
from .policy import (
    _normalize_tier_key,
    is_model_or_tier_banned,
    load_banned_models_from_config,
)
from .store import SpecializationStore

__all__ = [
    "_build_member_delta",
    "_deduplicate_disjoint_member_globs",
    "detect_repo_stack_markers",
    "evolve_and_select_squad",
    "inject_squad_into_manifest",
    "is_squad_compatible_with_repo",
    "record_squad_outcome",
]


_STACK_GUARD_SKIP_DIRS: frozenset[str] = frozenset({
    ".git",
    ".ops",
    ".worktrees",
    "node_modules",
    "__pycache__",
    "target",
    "dist",
    "build",
    ".venv",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
})


def detect_repo_stack_markers(repo_root: Path | str | None) -> dict[str, bool]:
    """Inspect real on-disk repo markers for strict stack-compatibility guards.

    Returns a dict of stack marker booleans. Skips build/cache/worktree
    directories (including ``.worktrees`` and ``*.egg-info``) so nested repos
    or generated metadata never pollute stack detection.
    """
    markers = {
        "godot": False,
        "blood": False,
        "cloudflare": False,
        "python": False,
        "rust": False,
        "typescript": False,
        "go": False,
    }
    if repo_root is None:
        return markers
    root = Path(repo_root)
    if not root.is_dir():
        return markers

    godot_manifests = frozenset({"project.godot", "export_presets.cfg"})
    godot_exts = frozenset({".gd", ".tscn", ".tres", ".gdshader"})
    blood_manifests = frozenset({"package.blood", "blood.toml"})
    cf_manifests = frozenset({"wrangler.toml", "wrangler.json", "wrangler.jsonc"})

    for _dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            d
            for d in dirnames
            if d not in _STACK_GUARD_SKIP_DIRS and not d.endswith(".egg-info")
        ]
        for fname in filenames:
            fl = fname.lower()
            if fl in godot_manifests:
                markers["godot"] = True
            elif fl in blood_manifests:
                markers["blood"] = True
            elif fl in cf_manifests:
                markers["cloudflare"] = True
            elif fl in ("pyproject.toml", "setup.py", "pytest.ini"):
                markers["python"] = True
            elif fl == "cargo.toml":
                markers["rust"] = True
            elif fl in ("tsconfig.json", "package.json"):
                markers["typescript"] = True
            elif fl == "go.mod":
                markers["go"] = True

            dot = fl.rfind(".")
            if dot != -1:
                ext = fl[dot:]
                if ext in godot_exts:
                    markers["godot"] = True
                elif ext == ".blood":
                    markers["blood"] = True
                elif ext in (".py", ".pyi"):
                    markers["python"] = True
                elif ext == ".rs":
                    markers["rust"] = True
                elif ext in (".ts", ".tsx", ".mts", ".cts"):
                    markers["typescript"] = True
                elif ext == ".go":
                    markers["go"] = True

        if markers["godot"] and markers["blood"] and markers["cloudflare"]:
            break
    return markers


def is_squad_compatible_with_repo(
    squad_id: str,
    repo_root: Path | str | None,
    *,
    markers: Mapping[str, bool] | None = None,
) -> bool:
    """Return False when a stack-locked squad lacks its required on-disk markers.

    Only enforces hard blocks when ``repo_root`` exists as a directory (or
    ``markers`` is explicitly supplied), so marker-less callers do not break.
    """
    sid = str(squad_id or "").strip().lower().replace("_", "-")
    if not sid:
        return True
    required_key: str | None = None
    if sid in ("godot-gdscript-squad", "squad-godot-gdscript", "squad-godot") or "godot" in sid or "gdscript" in sid:
        required_key = "godot"
    elif sid in ("blood-native-squad", "squad-blood-native", "squad-blood") or sid.startswith("blood-"):
        required_key = "blood"
    elif sid in ("cloudflare-workers-squad", "squad-cloudflare-workers") or "cloudflare" in sid:
        required_key = "cloudflare"

    if required_key is None:
        return True

    if markers is not None:
        return bool(markers.get(required_key, False))
    if repo_root is None or not Path(repo_root).is_dir():
        return True
    return bool(detect_repo_stack_markers(repo_root).get(required_key, False))


_VERTICAL_MEMBER_ROLES: frozenset[str] = frozenset({
    "architect",
    "verifier",
    "mutation_verifier",
    "coordinator",
    "integrator",
})


def _deduplicate_disjoint_member_globs(
    members: Sequence[SquadMemberV1],
) -> list[SquadMemberV1]:
    """Canonicalize and deduplicate horizontal builder owned_globs so they are pairwise disjoint.

    When a horizontal builder claims a glob that duplicates or overlaps an
    already-claimed horizontal builder glob (for example ``docs/archive/**``
    covered by ``docs/**``), the overlapping glob is dropped from the later
    member so ``_verify_disjoint_globs`` does not crash on persisted or newly
    composed squads. Vertical/read-only roles are preserved verbatim.
    """
    claimed_norms: list[str] = []
    deduped: list[SquadMemberV1] = []
    for member in members:
        norm_role = normalize_core_role(member.base_role)
        is_horizontal = (
            member.base_role not in _VERTICAL_MEMBER_ROLES
            and norm_role not in _VERTICAL_MEMBER_ROLES
            and str(member.level or "").strip().upper() not in ("L2", "L3")
        )
        if not is_horizontal or not member.owned_globs:
            deduped.append(member)
            continue
        kept_globs: list[str] = []
        member_norms: list[str] = []
        for raw_glob in member.owned_globs:
            gs = str(raw_glob).strip()
            norm = _normalize_glob_for_overlap(gs)
            if not gs or not norm:
                continue
            if any(
                _globs_overlap(norm, prev) or _globs_overlap(prev, norm)
                for prev in claimed_norms
            ):
                continue
            if norm in member_norms:
                continue
            kept_globs.append(gs)
            member_norms.append(norm)
        claimed_norms.extend(member_norms)
        new_tuple = tuple(kept_globs)
        if new_tuple == member.owned_globs:
            deduped.append(member)
        else:
            deduped.append(
                SquadMemberV1(
                    slot_suffix=member.slot_suffix,
                    base_role=member.base_role,
                    overlay_id=member.overlay_id,
                    domain_focus=member.domain_focus,
                    owned_globs=new_tuple,
                    level=member.level,
                    instructions_delta=member.instructions_delta,
                    instructions_sha256=member.instructions_sha256,
                )
            )
    return deduped


def _build_member_delta(
    base_role: str,
    domain_focus: str,
    *,
    overlay_instructions: str = "",
    banned_tokens: Sequence[str] = (),
) -> str:
    """Build a firewall-safe, domain-grounded member delta for a squad slot."""
    if overlay_instructions and _MIN_OVERLAY_CHARS <= len(overlay_instructions) <= 800:
        return overlay_instructions
    role = normalize_core_role(base_role)
    safe_focus = (
        _sanitize_domain_token(domain_focus.replace(" ", "_"), banned_tokens=banned_tokens)
        or "scoped"
    )
    return synthesize_domain_instructions(
        safe_focus,
        role,
        max_chars=800,
    )


def evolve_and_select_squad(
    task_title: str,
    brief_text: str,
    owned_globs: Sequence[str] = (),
    repo_stack: Sequence[str] = (),
    store_dir: Path | str = DEFAULT_STORE_DIR,
    *,
    outcomes: Sequence[Any] | None = None,
    causal_synergy_report: Any = None,
    persist: bool = True,
    min_synergy_lift: float = 0.05,
    min_evidence: int = 3,
    firewall: Any = None,
    config: Mapping[str, Any] | None = None,
    repo_root: Path | str | None = None,
) -> dict[str, Any]:
    """Birth, select, refine, promote, or retire an emergent specialist squad.

    Supports unlimited strictly disjoint domain builders (bounded only by
    disjoint ``owned_globs`` and real discovered domains).
    """
    store = SpecializationStore(store_dir)
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    policy = load_banned_models_from_config(config=config, is_child=True)
    banned_tokens = tuple(policy["banned_substrings"])
    active_outcomes = list(outcomes) if outcomes is not None else store.load_outcomes()

    domains = discover_repo_domains(
        task_title=task_title,
        brief_text=brief_text,
        owned_globs=owned_globs,
        repo_stack=repo_stack,
        outcomes=active_outcomes,
        repo_root=repo_root,
    )
    all_globs = list(dict.fromkeys(str(g).strip() for g in owned_globs if str(g).strip()))
    task_fams = tuple(dict.fromkeys(d["domain_id"] for d in domains)) or ("general",)
    dom_sig = canonical_json_sha256(
        {
            "task_families": list(task_fams),
            "stack": sorted({str(s).strip().lower() for s in repo_stack if str(s).strip()}),
        }
    )[:16]

    from .auto_evolver import promote_shadow_records_to_active

    promote_shadow_records_to_active(store, persist=persist, repo_root=repo_root)
    existing_squads = store.load_squads_jsonl()
    _repo_markers = (
        detect_repo_stack_markers(repo_root)
        if repo_root is not None and Path(repo_root).is_dir()
        else None
    )
    matching_idx: int | None = None
    for idx, sq in enumerate(existing_squads):
        if sq.state == "RETIRED":
            continue
        if _repo_markers is not None and not is_squad_compatible_with_repo(
            sq.squad_id, repo_root, markers=_repo_markers
        ):
            continue
        if sq.domain_signature == dom_sig:
            matching_idx = idx
            break
        if set(sq.task_families) & set(task_fams):
            matching_idx = idx
            break

    # Partition globs strictly disjointly across all discovered builder facets (unlimited)
    builder_domains = (
        list(domains)
        if domains
        else [
            {
                "domain_id": "core",
                "label": "Core",
                "tokens": [],
                "extensions": [],
                "globs": list(all_globs),
                "stack_signals": list(repo_stack),
                "failure_modes": [],
                "score": 0.5,
            }
        ]
    )

    assigned_globs_set: set[str] = set()
    domain_glob_buckets: dict[str, list[str]] = {}
    for dom in builder_domains:
        bucket: list[str] = []
        for g in dom.get("globs") or ():
            gs = str(g).strip()
            norm = _normalize_glob_for_overlap(gs)
            if not gs or not norm or norm in assigned_globs_set:
                continue
            if any(
                _globs_overlap(norm, prev) or _globs_overlap(prev, norm)
                for prev in assigned_globs_set
            ):
                continue
            bucket.append(gs)
            assigned_globs_set.add(norm)
        domain_glob_buckets[dom["domain_id"]] = bucket

    unassigned = [
        g
        for g in all_globs
        if _normalize_glob_for_overlap(g)
        and not any(
            _globs_overlap(g, prev) or _globs_overlap(prev, g)
            for prev in assigned_globs_set
        )
    ]
    if unassigned:
        first_id = builder_domains[0]["domain_id"]
        for g in unassigned:
            norm = _normalize_glob_for_overlap(g)
            if not norm or norm in assigned_globs_set:
                continue
            if not any(
                _globs_overlap(norm, prev) or _globs_overlap(prev, norm)
                for prev in assigned_globs_set
            ):
                domain_glob_buckets.setdefault(first_id, []).append(g)
                assigned_globs_set.add(norm)

    def _validate_members_fail_closed(members: Sequence[SquadMemberV1]) -> str:
        last_sha = ""
        glob_sets: list[tuple[str, Sequence[str]]] = []
        tier_models = policy["tier_models"]
        for m in members:
            allowed, violations, fw_sha = _check_overlay_boundary_firewall(
                f"{m.slot_suffix}:{m.overlay_id or m.base_role}",
                m.instructions_delta,
                metadata={"role": normalize_core_role(m.base_role), "max_chars": 800},
                banned_models=banned_tokens,
                firewall=firewall,
            )
            if not allowed:
                raise ValueError(
                    f"Squad member {m.slot_suffix!r} rejected by boundary firewall: "
                    + "; ".join(violations)
                )
            lvl_key = _normalize_tier_key(m.level) or "worker"
            model_name = tier_models.get(lvl_key, "")
            if model_name:
                is_bad, bad_reason = is_model_or_tier_banned(
                    model_name,
                    banned_tokens,
                    is_child=True,
                    config=config,
                )
                if is_bad:
                    raise ValueError(
                        f"Squad member {m.slot_suffix!r} resolved to banned model: {bad_reason}"
                    )
            if m.owned_globs:
                glob_sets.append((m.slot_suffix, m.owned_globs))
            last_sha = fw_sha
        ok, err = _verify_disjoint_globs(glob_sets)
        if not ok:
            raise ValueError(err)
        return last_sha

    action = "selected"
    blueprint: SquadBlueprintV1

    if matching_idx is None:
        members_list: list[SquadMemberV1] = []
        arch_ov = resolve_auto_overlay(
            task_title=task_title,
            brief_text=brief_text,
            owned_globs=(),
            repo_stack=repo_stack,
            store_dir=store_dir,
            base_role="architect",
            auto_synthesize=False,
            persist=False,
            firewall=firewall,
            repo_root=repo_root,
        )
        arch_delta = _build_member_delta(
            "architect",
            task_fams[0],
            overlay_instructions=arch_ov.instructions,
            banned_tokens=banned_tokens,
        )
        members_list.append(
            SquadMemberV1(
                slot_suffix="architect",
                base_role="architect",
                overlay_id=arch_ov.overlay_id,
                domain_focus=task_fams[0],
                owned_globs=(),
                level="L3",
                instructions_delta=arch_delta,
            )
        )

        for idx, dom in enumerate(builder_domains, start=1):
            d_id = dom["domain_id"]
            b_globs = tuple(domain_glob_buckets.get(d_id, ()))
            if all_globs and not b_globs and idx > 1:
                continue
            ov_res = resolve_auto_overlay(
                task_title=f"{task_title} {dom['label']}",
                brief_text=f"{brief_text} {' '.join(dom['tokens'])}",
                owned_globs=b_globs,
                repo_stack=repo_stack,
                store_dir=store_dir,
                base_role="builder",
                auto_synthesize=True,
                persist=persist,
                firewall=firewall,
                repo_root=repo_root,
            )
            slot_name = (
                _sanitize_domain_token(f"build_{d_id}", banned_tokens=banned_tokens)
                or f"build_{idx}"
            )
            delta = _build_member_delta(
                "builder",
                d_id,
                overlay_instructions=ov_res.instructions,
                banned_tokens=banned_tokens,
            )
            members_list.append(
                SquadMemberV1(
                    slot_suffix=slot_name,
                    base_role="builder",
                    overlay_id=ov_res.overlay_id,
                    domain_focus=d_id,
                    owned_globs=b_globs,
                    level="worker",
                    instructions_delta=delta,
                )
            )

        ver_ov = resolve_auto_overlay(
            task_title=task_title,
            brief_text=brief_text,
            owned_globs=(),
            repo_stack=repo_stack,
            store_dir=store_dir,
            base_role="verifier",
            auto_synthesize=False,
            persist=False,
            firewall=firewall,
            repo_root=repo_root,
        )
        ver_delta = _build_member_delta(
            "verifier",
            task_fams[0],
            overlay_instructions=ver_ov.instructions,
            banned_tokens=banned_tokens,
        )
        members_list.append(
            SquadMemberV1(
                slot_suffix="verifier",
                base_role="verifier",
                overlay_id=ver_ov.overlay_id,
                domain_focus=task_fams[0],
                owned_globs=(),
                level="worker",
                instructions_delta=ver_delta,
            )
        )

        members_list = _deduplicate_disjoint_member_globs(members_list)
        fw_receipt = _validate_members_fail_closed(members_list)
        topology = (
            "horizontal_vertical" if len(members_list) >= 3 else "architect_build_verify"
        )
        squad_id = (
            _sanitize_domain_token(f"squad_{task_fams[0]}_{dom_sig[:6]}", banned_tokens=banned_tokens)
            or f"squad_{dom_sig[:8]}"
        )
        blueprint = SquadBlueprintV1(
            squad_id=squad_id,
            version="1.0",
            domain_signature=dom_sig,
            task_families=task_fams,
            state="ACTIVE",
            topology_mode=topology,
            members=tuple(members_list),
            parent_squad_sha256="",
            causal_synergy_score=round(
                _as_float(
                    _report_get(causal_synergy_report, "synergy_delta")
                    if _report_get(causal_synergy_report, "synergy_delta") is not None
                    else _report_get(causal_synergy_report, "causal_synergy_score"),
                    0.0,
                ),
                6,
            ),
            solo_baseline_pass_rate=round(
                _as_float(
                    _report_get(causal_synergy_report, "best_solo_pass_rate")
                    if _report_get(causal_synergy_report, "best_solo_pass_rate") is not None
                    else _report_get(causal_synergy_report, "solo_baseline_pass_rate"),
                    0.0,
                ),
                6,
            ),
            squad_pass_rate=round(_as_float(_report_get(causal_synergy_report, "squad_pass_rate"), 0.0), 6),
            evidence_count=max(0, _as_int(_report_get(causal_synergy_report, "evidence_count"), 0)),
            firewall_receipt_sha256=fw_receipt,
            reason=str(_report_get(causal_synergy_report, "reason") or f"Birthed for domains: {', '.join(task_fams)}"),
            expiry_utc=str(_report_get(causal_synergy_report, "expiry_utc") or ""),
            created_utc=now_iso,
            updated_utc=now_iso,
        )
        existing_squads.append(blueprint)
        action = "birthed"
    else:
        cur = existing_squads[matching_idx]
        cur_members = tuple(_deduplicate_disjoint_member_globs(cur.members))
        if cur_members != cur.members:
            cur = SquadBlueprintV1(
                squad_id=cur.squad_id,
                version=cur.version,
                domain_signature=cur.domain_signature,
                task_families=cur.task_families,
                state=cur.state,
                topology_mode=cur.topology_mode,
                members=cur_members,
                parent_squad_sha256=cur.parent_squad_sha256,
                causal_synergy_score=cur.causal_synergy_score,
                solo_baseline_pass_rate=cur.solo_baseline_pass_rate,
                squad_pass_rate=cur.squad_pass_rate,
                evidence_count=cur.evidence_count,
                firewall_receipt_sha256=cur.firewall_receipt_sha256,
                reason=cur.reason,
                expiry_utc=cur.expiry_utc,
                created_utc=cur.created_utc,
                updated_utc=cur.updated_utc,
            )
        raw_syn = _report_get(causal_synergy_report, "synergy_delta")
        if raw_syn is None:
            raw_syn = _report_get(causal_synergy_report, "causal_synergy_score")
        syn_score = _as_float(raw_syn, cur.causal_synergy_score)
        raw_solo = _report_get(causal_synergy_report, "best_solo_pass_rate")
        if raw_solo is None:
            raw_solo = _report_get(causal_synergy_report, "solo_baseline_pass_rate")
        solo_rate = _as_float(raw_solo, cur.solo_baseline_pass_rate)
        sq_rate = _as_float(
            _report_get(causal_synergy_report, "squad_pass_rate"),
            cur.squad_pass_rate,
        )
        ev_count = max(
            0,
            _as_int(_report_get(causal_synergy_report, "evidence_count"), cur.evidence_count),
        )
        expiry_utc = str(_report_get(causal_synergy_report, "expiry_utc") or cur.expiry_utc)
        reason_override = str(_report_get(causal_synergy_report, "reason") or "")
        recommendation = str(_report_get(causal_synergy_report, "recommendation") or "").strip().lower()

        retire_flag = recommendation == "retire_squad" or bool(_report_get(causal_synergy_report, "retire_squad", False))
        expand_flag = recommendation == "expand_squad" or bool(_report_get(causal_synergy_report, "expand_squad", False))
        prune_flag = recommendation == "prune_member" or bool(_report_get(causal_synergy_report, "prune_member", False))
        promote_flag = recommendation == "promote_squad" or bool(_report_get(causal_synergy_report, "promote_squad", False))

        cur_focuses = {m.domain_focus for m in cur.members if normalize_core_role(m.base_role) == "builder"}
        cur_globs_norm = {
            norm
            for m in cur.members
            for g in m.owned_globs
            if (norm := _normalize_glob_for_overlap(g))
        }
        uncovered_domains = [
            d
            for d in domains
            if d["domain_id"] not in cur_focuses
            and any(
                _normalize_glob_for_overlap(g)
                and not any(
                    _globs_overlap(g, cg) or _globs_overlap(cg, g)
                    for cg in cur_globs_norm
                )
                for g in (d.get("globs") or ())
            )
        ]

        if (
            retire_flag
            or (ev_count >= min_evidence and sq_rate < solo_rate)
            or _is_expired_utc(expiry_utc, now_dt)
        ):
            ret_reason = (
                reason_override
                or ("expired" if _is_expired_utc(expiry_utc, now_dt) else "underperformed_solo_baseline")
            )
            fw_receipt = _validate_members_fail_closed(cur.members)
            blueprint = SquadBlueprintV1(
                squad_id=cur.squad_id,
                version=cur.version,
                domain_signature=cur.domain_signature,
                task_families=cur.task_families,
                state="RETIRED",
                topology_mode=cur.topology_mode,
                members=cur.members,
                parent_squad_sha256=cur.blueprint_sha256,
                causal_synergy_score=round(syn_score, 6),
                solo_baseline_pass_rate=round(solo_rate, 6),
                squad_pass_rate=round(sq_rate, 6),
                evidence_count=ev_count,
                firewall_receipt_sha256=fw_receipt,
                reason=ret_reason,
                expiry_utc=expiry_utc,
                created_utc=cur.created_utc,
                updated_utc=now_iso,
            )
            existing_squads[matching_idx] = blueprint
            action = "retired"
            if persist:
                _locked_append_jsonl(
                    store.negative_ledger_path,
                    {
                        "kind": "squad_retired",
                        "squad_id": cur.squad_id,
                        "version": cur.version,
                        "reason": ret_reason,
                        "causal_synergy_score": round(syn_score, 6),
                        "solo_baseline_pass_rate": round(solo_rate, 6),
                        "squad_pass_rate": round(sq_rate, 6),
                        "evidence_count": ev_count,
                        "recorded_utc": now_iso,
                    },
                )
        elif expand_flag or uncovered_domains:
            new_members = list(cur.members)
            add_doms = uncovered_domains or [d for d in domains if d["domain_id"] not in cur_focuses][:1]
            existing_slots = {m.slot_suffix for m in new_members}
            used_norms = set(cur_globs_norm)
            added_any = False
            for dom in add_doms:
                d_id = dom["domain_id"]
                new_globs: list[str] = []
                for g in dom.get("globs") or ():
                    gs = str(g).strip()
                    norm = _normalize_glob_for_overlap(gs)
                    if not gs or not norm or norm in used_norms:
                        continue
                    if not any(
                        _globs_overlap(norm, prev) or _globs_overlap(prev, norm)
                        for prev in used_norms
                    ):
                        new_globs.append(gs)
                        used_norms.add(norm)
                slot = (
                    _sanitize_domain_token(f"build_{d_id}", banned_tokens=banned_tokens)
                    or f"build_{len(new_members)}"
                )
                if slot in existing_slots:
                    slot = f"{slot}_{len(new_members)}"
                existing_slots.add(slot)
                ov_res = resolve_auto_overlay(
                    task_title=f"{task_title} {dom['label']}",
                    brief_text=f"{brief_text} {' '.join(dom['tokens'])}",
                    owned_globs=new_globs,
                    repo_stack=repo_stack,
                    store_dir=store_dir,
                    base_role="builder",
                    auto_synthesize=True,
                    persist=persist,
                    firewall=firewall,
                    repo_root=repo_root,
                )
                delta = _build_member_delta(
                    "builder",
                    d_id,
                    overlay_instructions=ov_res.instructions,
                    banned_tokens=banned_tokens,
                )
                new_members.append(
                    SquadMemberV1(
                        slot_suffix=slot,
                        base_role="builder",
                        overlay_id=ov_res.overlay_id,
                        domain_focus=d_id,
                        owned_globs=tuple(new_globs),
                        level="worker",
                        instructions_delta=delta,
                    )
                )
                added_any = True
            new_members = _deduplicate_disjoint_member_globs(new_members)
            fw_receipt = _validate_members_fail_closed(new_members)
            new_fams = tuple(dict.fromkeys(cur.task_families + tuple(d["domain_id"] for d in add_doms)))
            blueprint = SquadBlueprintV1(
                squad_id=cur.squad_id,
                version=_bump_minor_version(cur.version) if added_any else cur.version,
                domain_signature=cur.domain_signature,
                task_families=new_fams,
                state="REFINED" if added_any else cur.state,
                topology_mode="horizontal_vertical" if len(new_members) >= 3 else cur.topology_mode,
                members=tuple(new_members),
                parent_squad_sha256=cur.blueprint_sha256,
                causal_synergy_score=round(syn_score, 6),
                solo_baseline_pass_rate=round(solo_rate, 6),
                squad_pass_rate=round(sq_rate, 6),
                evidence_count=ev_count,
                firewall_receipt_sha256=fw_receipt,
                reason=reason_override or f"Expanded squad with {len(add_doms)} domain slot(s)",
                expiry_utc=expiry_utc,
                created_utc=cur.created_utc,
                updated_utc=now_iso,
            )
            existing_squads[matching_idx] = blueprint
            action = "expanded" if added_any else "selected"
        elif prune_flag and len(cur.members) > 2:
            prune_slot = str(
                _report_get(causal_synergy_report, "prune_member_slot")
                or _report_get(causal_synergy_report, "pruned_slot")
                or ""
            ).strip()
            kept = list(cur.members)
            removed = False
            if prune_slot:
                filtered = [m for m in kept if m.slot_suffix != prune_slot]
                if len(filtered) >= 2 and len(filtered) < len(kept):
                    kept = filtered
                    removed = True
            if not removed and len(kept) > 2:
                for i in range(len(kept) - 1, -1, -1):
                    if normalize_core_role(kept[i].base_role) == "builder":
                        kept.pop(i)
                        removed = True
                        break
            fw_receipt = _validate_members_fail_closed(kept)
            blueprint = SquadBlueprintV1(
                squad_id=cur.squad_id,
                version=_bump_minor_version(cur.version) if removed else cur.version,
                domain_signature=cur.domain_signature,
                task_families=cur.task_families,
                state="REFINED" if removed else cur.state,
                topology_mode="horizontal_vertical" if len(kept) >= 3 else "architect_build_verify",
                members=tuple(kept),
                parent_squad_sha256=cur.blueprint_sha256,
                causal_synergy_score=round(syn_score, 6),
                solo_baseline_pass_rate=round(solo_rate, 6),
                squad_pass_rate=round(sq_rate, 6),
                evidence_count=ev_count,
                firewall_receipt_sha256=fw_receipt,
                reason=reason_override or "Pruned redundant or regressing member slot",
                expiry_utc=expiry_utc,
                created_utc=cur.created_utc,
                updated_utc=now_iso,
            )
            existing_squads[matching_idx] = blueprint
            action = "polished" if removed else "selected"
        elif promote_flag or (
            syn_score >= min_synergy_lift
            and sq_rate > solo_rate + min_synergy_lift
            and ev_count >= min_evidence
        ):
            fw_receipt = _validate_members_fail_closed(cur.members)
            blueprint = SquadBlueprintV1(
                squad_id=cur.squad_id,
                version=cur.version,
                domain_signature=cur.domain_signature,
                task_families=cur.task_families,
                state="ACTIVE",
                topology_mode=cur.topology_mode,
                members=cur.members,
                parent_squad_sha256=cur.blueprint_sha256,
                causal_synergy_score=round(syn_score, 6),
                solo_baseline_pass_rate=round(solo_rate, 6),
                squad_pass_rate=round(sq_rate, 6),
                evidence_count=ev_count,
                firewall_receipt_sha256=fw_receipt,
                reason=reason_override or f"Promoted with synergy={syn_score:.4f}",
                expiry_utc=expiry_utc,
                created_utc=cur.created_utc,
                updated_utc=now_iso,
            )
            existing_squads[matching_idx] = blueprint
            action = "promoted"
        else:
            fw_receipt = _validate_members_fail_closed(cur.members)
            blueprint = SquadBlueprintV1(
                squad_id=cur.squad_id,
                version=cur.version,
                domain_signature=cur.domain_signature,
                task_families=cur.task_families,
                state=cur.state,
                topology_mode=cur.topology_mode,
                members=cur.members,
                parent_squad_sha256=cur.parent_squad_sha256,
                causal_synergy_score=round(syn_score, 6),
                solo_baseline_pass_rate=round(solo_rate, 6),
                squad_pass_rate=round(sq_rate, 6),
                evidence_count=ev_count,
                firewall_receipt_sha256=fw_receipt,
                reason=reason_override or cur.reason,
                expiry_utc=expiry_utc,
                created_utc=cur.created_utc,
                updated_utc=now_iso,
            )
            existing_squads[matching_idx] = blueprint
            action = "selected"

    bp_valid, bp_warnings = validate_squad_blueprint_disjointness(blueprint)
    if not bp_valid:
        raise ValueError(
            f"Squad blueprint {blueprint.squad_id!r} failed disjointness validation: "
            + "; ".join(bp_warnings)
        )

    if persist:
        store.save_squads_jsonl(existing_squads)

    return {
        "squad": blueprint,
        "squad_dict": blueprint.to_dict(),
        "action": action,
        "discovered_domains": domains,
        "squads_jsonl_path": str(store.squads_path),
        "overlays_jsonl_path": str(store.overlays_path),
        "disjoint_globs_verified": True,
        "firewall_verified": True,
        "persisted": bool(persist),
    }


def inject_squad_into_manifest(
    manifest: Mapping[str, Any],
    squad_blueprint: SquadBlueprintV1 | Mapping[str, Any],
    *,
    epic_issue: str | int = "",
    ticket_issues: Sequence[str | int] = (),
    base_output_dir: str = "",
    parent_cid: str = "",
    config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return a new manifest with squad entries appended, enforcing disjoint globs and banned models."""
    bp = (
        squad_blueprint
        if isinstance(squad_blueprint, SquadBlueprintV1)
        else SquadBlueprintV1.from_dict(squad_blueprint)
    )
    bp_valid, bp_warnings = validate_squad_blueprint_disjointness(bp)
    if not bp_valid:
        raise ValueError(
            f"Squad blueprint {bp.squad_id!r} failed disjointness validation: "
            + "; ".join(bp_warnings)
        )
    policy = load_banned_models_from_config(config=config, is_child=True)
    tier_models: dict[str, str] = {
        k.lower(): str(v) for k, v in policy["tier_models"].items()
    }

    existing_convs_raw = manifest.get("conversations") or ()
    existing_convs: list[dict[str, Any]] = [
        dict(c) for c in existing_convs_raw if isinstance(c, Mapping)
    ]

    new_entries = bp.to_manifest_entries(
        epic_issue=epic_issue,
        ticket_issues=ticket_issues,
        base_output_dir=base_output_dir,
        parent_cid=parent_cid,
        model_by_level=tier_models,
    )

    combined_convs = existing_convs + new_entries

    for entry in new_entries:
        model_name = str(entry.get("model") or "").strip()
        if model_name:
            is_bad, bad_reason = is_model_or_tier_banned(
                model_name,
                policy["banned_substrings"],
                is_child=True,
                config=config,
            )
            if is_bad:
                raise ValueError(
                    f"Manifest entry {entry.get('slot_suffix')!r} uses banned model: {bad_reason}"
                )

    glob_sets: list[tuple[str, Sequence[str]]] = []
    for idx, entry in enumerate(combined_convs):
        if bool(entry.get("read_only", False)):
            continue
        globs = _as_str_tuple(entry.get("owned_globs"))
        if globs:
            owner = str(entry.get("slot_suffix") or entry.get("role") or f"entry_{idx}")
            glob_sets.append((owner, globs))
    ok, err = _verify_disjoint_globs(glob_sets)
    if not ok:
        raise ValueError(err)

    result = dict(manifest)
    result["conversations"] = combined_convs
    return result


def record_squad_outcome(
    ops_dir: Path | str | None = None,
    *,
    task_title: str = "wave-outcome",
    brief_text: str = "",
    owned_globs: Sequence[str] = (),
    repo_stack: Sequence[str] = (),
    passed: bool = True,
    role: str = "builder",
    source: str = "retire",
    repo_root: Path | str | None = None,
) -> dict[str, Any]:
    """Record a squad outcome by incrementing ``evidence_count`` and updating ``squad_pass_rate``."""
    _ = role  # Reserved for future per-role attribution
    if ops_dir is not None and str(ops_dir).strip():
        resolved_ops_dir = Path(ops_dir)
    elif os.environ.get("FRACTALPUS_OPS_DIR", "").strip():
        resolved_ops_dir = Path(os.environ["FRACTALPUS_OPS_DIR"].strip())
    elif repo_root is not None and str(repo_root).strip():
        resolved_ops_dir = Path(repo_root) / ".ops"
    else:
        resolved_ops_dir = Path.cwd() / ".ops"

    store_dir = resolved_ops_dir / "specialization"
    store = SpecializationStore(store_dir)
    store.store_dir.mkdir(parents=True, exist_ok=True)

    existing_squads = store.load_squads_jsonl()
    has_active = any(sq.state != "RETIRED" for sq in existing_squads)
    if not has_active:
        evolve_and_select_squad(
            task_title=task_title or "wave-outcome",
            brief_text=brief_text or f"Outcome from {source}",
            owned_globs=owned_globs or ("**",),
            repo_stack=repo_stack,
            store_dir=store_dir,
            persist=True,
            repo_root=repo_root,
        )
        existing_squads = store.load_squads_jsonl()

    target_idx: int | None = None
    for idx, sq in enumerate(existing_squads):
        if sq.state != "RETIRED":
            target_idx = idx
            break
    if target_idx is None and existing_squads:
        target_idx = len(existing_squads) - 1
    if target_idx is None:
        return {
            "recorded": False,
            "squad_id": "",
            "n": 0,
            "squads_jsonl_path": str(store.squads_path),
        }

    cur = existing_squads[target_idx]
    old_count = max(0, int(cur.evidence_count))
    new_count = old_count + 1
    old_passes = float(cur.squad_pass_rate) * old_count
    new_pass_rate = round((old_passes + (1.0 if passed else 0.0)) / new_count, 6)
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    updated = SquadBlueprintV1(
        squad_id=cur.squad_id,
        version=cur.version,
        domain_signature=cur.domain_signature,
        task_families=cur.task_families,
        state=cur.state,
        topology_mode=cur.topology_mode,
        members=cur.members,
        parent_squad_sha256=cur.parent_squad_sha256,
        causal_synergy_score=cur.causal_synergy_score,
        solo_baseline_pass_rate=cur.solo_baseline_pass_rate,
        squad_pass_rate=new_pass_rate,
        evidence_count=new_count,
        firewall_receipt_sha256=cur.firewall_receipt_sha256,
        reason=cur.reason,
        expiry_utc=cur.expiry_utc,
        created_utc=cur.created_utc,
        updated_utc=now_iso,
        schema_version=cur.schema_version,
    )
    existing_squads[target_idx] = updated
    store.save_squads_jsonl(existing_squads)

    return {
        "recorded": True,
        "squad_id": updated.squad_id,
        "n": new_count,
        "squads_jsonl_path": str(store.squads_path),
    }
