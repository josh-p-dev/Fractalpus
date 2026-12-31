"""Live holdout-safe auto-evolution for overlays, squads, and negative ledger.

Layer 5 (auto_evolver) in the ``fractalpus.specialization`` acyclic DAG.
May import from stdlib, L0, L1, L2, L3, and L4. Keeps ``overlays``/``squads``
unimported at module load time to preserve zero circular dependencies.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fractalpus.topology_ledger import canonical_json_sha256

from ._helpers import (
    _is_expired_utc,
    _parse_iso_utc,
    _sha256_text,
    _verify_disjoint_globs,
    partition_files_into_disjoint_globs,
    validate_squad_blueprint_disjointness,
)
from ._storage import _locked_read_jsonl
from .bai_racing import (
    DEFAULT_BAI_ALPHA,
    DEFAULT_BAI_RHO,
    _validate_bai_hyperparams,
    _validate_finite_reward,
    race_specialist_variants,
)
from .calibration import wilson_ci_95
from .constants import _HARD_MAX_OVERLAY_CHARS, _MIN_OVERLAY_CHARS
from .domain_synthesis import (
    PolyglotStackSignal,
    infer_task_family,
    normalize_core_role,
    probe_repo_stack,
    synthesize_domain_instructions,
)
from .firewall import _check_overlay_boundary_firewall
from .models import SquadBlueprintV1, SquadMemberV1
from .specialist_memory import (
    evaluate_promotion_eligibility,
    evaluate_regression_demotion,
    record_lifecycle_receipt,
)

__all__ = [
    "evolve_specialist_variants_with_bai",
    "evolve_store_live",
    "maybe_auto_evolve_store",
    "promote_shadow_records_to_active",
]

_STATE_FILENAME = ".auto_evolve_state.json"
_OVERLAY_ID_CLEAN_RE = re.compile(r"[^a-z0-9_-]+")


def _slug_id(value: str) -> str:
    cleaned = _OVERLAY_ID_CLEAN_RE.sub("_", str(value or "").strip().lower()).strip("_-")
    if not cleaned:
        return "general"
    if not cleaned[0].isalnum():
        cleaned = f"ov_{cleaned}"
    return cleaned


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _expiry_from_now(now_dt: datetime, ttl_days: int) -> str:
    return _format_utc(now_dt + timedelta(days=max(1, int(ttl_days))))


def _load_raw_outcomes(store: Any) -> list[dict[str, Any]]:
    outcomes_path = getattr(store, "outcomes_path", None)
    if outcomes_path is None:
        return []
    return _locked_read_jsonl(Path(outcomes_path))


def _load_raw_scorecards(store: Any) -> list[dict[str, Any]]:
    scorecards_path = getattr(store, "scorecards_path", None)
    if scorecards_path is None:
        return []
    return _locked_read_jsonl(Path(scorecards_path))


def _load_negative_ledger(store: Any) -> list[dict[str, Any]]:
    if hasattr(store, "load_negative_ledger"):
        return list(store.load_negative_ledger())
    neg_path = getattr(store, "negative_ledger_path", None)
    if neg_path is None:
        return []
    return _locked_read_jsonl(Path(neg_path))


def _append_negative_ledger_record(store: Any, record: Mapping[str, Any]) -> None:
    if hasattr(store, "append_negative_ledger"):
        store.append_negative_ledger(record)
        return
    neg_path = getattr(store, "negative_ledger_path", None)
    if neg_path is None:
        return
    from ._storage import _locked_append_jsonl

    _locked_append_jsonl(Path(neg_path), dict(record))


def _read_throttle_state(state_path: Path) -> dict[str, Any]:
    if not state_path.is_file():
        return {}
    try:
        parsed = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _write_throttle_state(state_path: Path, state: Mapping[str, Any]) -> None:
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(dict(state), sort_keys=True, ensure_ascii=False)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(state_path.parent), prefix=f".{state_path.name}.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, state_path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
    except OSError:
        return


def _count_jsonl_lines(path: Path | None) -> int:
    if path is None or not Path(path).is_file():
        return 0
    try:
        with Path(path).open("r", encoding="utf-8-sig") as fh:
            return sum(1 for line in fh if line.strip())
    except OSError:
        return 0


def _infer_row_domain(
    row: Mapping[str, Any],
    repo_signals: Sequence[PolyglotStackSignal],
) -> str:
    raw_family = str(row.get("task_family") or "")
    text_parts: list[str] = []
    for key in ("notes", "task_text", "description", "summary", "reason", "role_id"):
        val = row.get(key)
        if isinstance(val, str) and val.strip():
            text_parts.append(val.strip())
    meta = row.get("metadata")
    if isinstance(meta, Mapping):
        for v in meta.values():
            if isinstance(v, str) and v.strip():
                text_parts.append(v.strip())
    raw_tags = row.get("tags")
    tags: list[str] = []
    if isinstance(raw_tags, (list, tuple)):
        tags = [str(t) for t in raw_tags if str(t).strip()]
    elif isinstance(raw_tags, str) and raw_tags.strip():
        tags = [raw_tags.strip()]
    raw_globs = row.get("owned_globs")
    globs: list[str] = []
    if isinstance(raw_globs, (list, tuple)):
        globs = [str(g) for g in raw_globs if str(g).strip()]
    return infer_task_family(
        raw_family,
        task_text=" ".join(text_parts),
        tags=tags,
        owned_globs=globs,
        repo_signals=repo_signals,
    )


def _clamp_instructions(text: str) -> str:
    if len(text) > _HARD_MAX_OVERLAY_CHARS:
        return text[: _HARD_MAX_OVERLAY_CHARS - 1].rstrip(" ;,") + "."
    if len(text) < _MIN_OVERLAY_CHARS:
        pad = " Attach verification receipts for every claim before reporting completion."
        out = f"{text}{pad}"
        if len(out) < _MIN_OVERLAY_CHARS:
            out = out + " Stay within owned globs and preserve all repository safety rails."
        return out[:_HARD_MAX_OVERLAY_CHARS]
    return text


def _build_hygiene_overlay(
    *,
    overlay_id: str,
    base_role: str,
    domain: str,
    state: str,
    reason: str,
    evidence_basis: str,
    now_iso: str,
    expiry_iso: str,
    signals: Sequence[PolyglotStackSignal],
    version: str = "1.0",
    existing_instructions: str = "",
    keywords_override: Sequence[str] = (),
    stack_signals_override: Sequence[str] = (),
    failure_modes: Sequence[str] = (),
) -> tuple[dict[str, Any], bool, tuple[str, ...]]:
    """Build a unified hygiene-compliant overlay dict and verify boundary firewall."""
    norm_role = normalize_core_role(base_role)
    oid = _slug_id(overlay_id)
    domain_slug = _slug_id(domain)

    matching_sigs = [s for s in signals if s.domain == domain_slug]
    kw_list = list(keywords_override)
    stack_sig_list = list(stack_signals_override)
    for sig in matching_sigs:
        for kw in sig.keywords:
            if kw not in kw_list:
                kw_list.append(kw)
        for ev in sig.evidence_files:
            if ev not in stack_sig_list:
                stack_sig_list.append(ev)
    if not kw_list:
        kw_list = [domain_slug, norm_role]

    raw_instructions = (
        existing_instructions.strip()
        if existing_instructions.strip()
        else synthesize_domain_instructions(
            domain_slug,
            norm_role,
            signals=signals,
            failure_modes=failure_modes,
            max_chars=800,
        )
    )
    instructions = _clamp_instructions(raw_instructions)
    instructions_sha = _sha256_text(instructions)
    fw_allowed, fw_violations, fw_receipt_sha = _check_overlay_boundary_firewall(
        oid,
        instructions,
        metadata={"max_chars": _HARD_MAX_OVERLAY_CHARS},
    )

    non_bounds = [
        f"Do not apply outside {domain_slug} tasks for {norm_role}.",
        "Do not widen edit globs, bypass hooks, or override tier authority.",
    ]

    entry: dict[str, Any] = {
        "overlay_id": oid,
        "base_role_affinity": norm_role,
        "base_role": norm_role,
        "applicability_task_families": [domain_slug],
        "task_families": [domain_slug],
        "non_applicability_bounds": non_bounds,
        "instructions": instructions,
        "instructions_sha256": instructions_sha,
        "boundary_firewall_receipt_sha256": fw_receipt_sha,
        "firewall_receipt_sha256": fw_receipt_sha,
        "reason": str(reason or f"Auto-evolved {norm_role} overlay for {domain_slug}"),
        "expiry_utc": expiry_iso,
        "version": str(version or "1.0"),
        "state": state,
        "updated_utc": now_iso,
        "keywords": kw_list[:12],
        "stack_signals": stack_sig_list[:8],
        "evidence_basis": evidence_basis,
    }
    return entry, fw_allowed, fw_violations


def _synthesize_disjoint_squads(
    *,
    overlays: Sequence[Mapping[str, Any]],
    repo_signals: Sequence[PolyglotStackSignal],
    cluster_stats: Mapping[tuple[str, str], dict[str, Any]],
    now_iso: str,
    expiry_iso: str,
    min_pass_rate: float,
    existing_squads: Sequence[SquadBlueprintV1],
) -> list[SquadBlueprintV1]:
    """Synthesize ranked multi-role Emergent Cracked Squads with strictly disjoint member globs."""
    squads_by_id: dict[str, SquadBlueprintV1] = {}
    for sq in existing_squads:
        if sq.state != "RETIRED" and _is_expired_utc(sq.expiry_utc, _parse_iso_utc(now_iso)):
            squads_by_id[sq.squad_id] = SquadBlueprintV1(
                squad_id=sq.squad_id,
                version=sq.version,
                domain_signature=sq.domain_signature,
                task_families=sq.task_families,
                state="RETIRED",
                topology_mode=sq.topology_mode,
                members=sq.members,
                parent_squad_sha256=sq.blueprint_sha256,
                causal_synergy_score=sq.causal_synergy_score,
                solo_baseline_pass_rate=sq.solo_baseline_pass_rate,
                squad_pass_rate=sq.squad_pass_rate,
                evidence_count=sq.evidence_count,
                firewall_receipt_sha256=sq.firewall_receipt_sha256,
                reason=f"{sq.reason} | retired_ttl_expired",
                expiry_utc=sq.expiry_utc,
                created_utc=sq.created_utc,
                updated_utc=now_iso,
                schema_version=sq.schema_version,
            )
        else:
            squads_by_id[sq.squad_id] = sq

    overlays_by_domain: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for ov in overlays:
        if ov.get("state") == "RETIRED":
            continue
        fams = ov.get("applicability_task_families") or ov.get("task_families") or ()
        for fam in fams:
            dom = _slug_id(str(fam))
            if dom and dom != "general":
                overlays_by_domain[dom].append(ov)

    sig_by_domain = {s.domain: s for s in repo_signals}
    role_priority = ("architect", "builder", "verifier", "skeptic", "researcher", "coordinator")

    for domain in sorted(overlays_by_domain.keys()):
        dom_overlays = overlays_by_domain[domain]
        # Pick best overlay per normalized core role for this domain.
        best_by_role: dict[str, Mapping[str, Any]] = {}
        for ov in dom_overlays:
            role = normalize_core_role(str(ov.get("base_role_affinity") or ov.get("base_role") or "builder"))
            cur = best_by_role.get(role)
            if cur is None or (cur.get("state") != "ACTIVE" and ov.get("state") == "ACTIVE"):
                best_by_role[role] = ov

        # Ensure at least builder + verifier roles when domain has a strong signal/active overlay.
        sig = sig_by_domain.get(domain)
        members: list[SquadMemberV1] = []
        used_roles: list[str] = []
        for role in role_priority:
            if role in best_by_role:
                used_roles.append(role)
        if "builder" not in used_roles:
            used_roles.append("builder")
        if "verifier" not in used_roles:
            used_roles.append("verifier")

        # Assign strictly disjoint globs: write-capable builder gets domain globs;
        # read-only roles (verifier/skeptic/researcher/architect) get empty owned_globs.
        domain_globs: tuple[str, ...] = ()
        if sig and sig.evidence_files:
            slices = partition_files_into_disjoint_globs(
                sig.evidence_files,
                prefix_label=f"{domain}_builder",
            )
            collected_globs: list[str] = []
            for _slot, slice_globs in slices:
                for g in slice_globs:
                    if g and g not in collected_globs:
                        collected_globs.append(g)
            domain_globs = tuple(collected_globs)

        for role in used_roles:
            ov = best_by_role.get(role)
            oid = str(ov.get("overlay_id", "")) if ov else ""
            inst = (
                str(ov.get("instructions", ""))
                if ov
                else synthesize_domain_instructions(domain, role, signals=repo_signals, max_chars=400)
            )
            owned = domain_globs if role == "builder" else ()
            level = "L3" if role in ("architect", "coordinator") else "worker"
            members.append(
                SquadMemberV1(
                    slot_suffix=f"{domain}_{role}",
                    base_role=role,
                    overlay_id=oid,
                    domain_focus=domain,
                    owned_globs=owned,
                    level=level,
                    instructions_delta=inst[:400],
                    instructions_sha256=_sha256_text(inst[:400]),
                )
            )

        globs_ok, _glob_err = _verify_disjoint_globs(
            [(m.slot_suffix, m.owned_globs) for m in members if m.owned_globs]
        )
        if not globs_ok:
            continue

        # Aggregate outcome metrics for this domain (normalize hyphen vs underscore).
        dom_canon = domain.replace("-", "_")
        total_n = 0
        total_pass = 0
        for (_c_role, c_dom), stat in cluster_stats.items():
            if c_dom == domain or c_dom.replace("-", "_") == dom_canon:
                total_n += int(stat["n_attempts"])
                total_pass += int(stat["n_verified"])
        pass_rate = (total_pass / total_n) if total_n > 0 else 0.0
        _, ci_high = wilson_ci_95(total_pass, total_n) if total_n > 0 else (0.0, 1.0)
        if total_n >= 3 and ci_high < min_pass_rate:
            sq_state = "RETIRED"
        else:
            sq_state = "ACTIVE"
        squad_id = f"squad_{domain}"
        fw_payload = canonical_json_sha256(
            {"squad_id": squad_id, "domain": domain, "members": [m.slot_suffix for m in members]}
        )
        prev = squads_by_id.get(squad_id)
        created = prev.created_utc if (prev and prev.created_utc) else now_iso
        bp = SquadBlueprintV1(
            squad_id=squad_id,
            version="1.0",
            domain_signature=domain,
            task_families=(domain,),
            state=sq_state,
            topology_mode="horizontal_vertical",
            members=tuple(members),
            parent_squad_sha256=prev.blueprint_sha256 if prev else "",
            causal_synergy_score=round(max(0.0, pass_rate - 0.5), 4) if total_n > 0 else 0.0,
            solo_baseline_pass_rate=0.5,
            squad_pass_rate=round(pass_rate, 4),
            evidence_count=total_n,
            firewall_receipt_sha256=fw_payload,
            reason=f"Auto-evolved emergent squad for {domain} ({len(members)} roles)",
            expiry_utc=expiry_iso,
            created_utc=created,
            updated_utc=now_iso,
        )
        bp_valid, _bp_warnings = validate_squad_blueprint_disjointness(bp)
        if not bp_valid:
            continue
        squads_by_id[squad_id] = bp

    ranked = sorted(
        squads_by_id.values(),
        key=lambda s: (
            0 if s.state == "ACTIVE" else (1 if s.state == "SHADOW_EVAL" else 2),
            -s.squad_pass_rate,
            -s.evidence_count,
            s.squad_id,
        ),
    )
    return ranked


def _has_copy_paste_member_deltas(squad: SquadBlueprintV1) -> bool:
    """Return True if a multi-member squad has identical copy-paste deltas across roles."""
    members = squad.members
    if len(members) < 2:
        return False
    deltas = [str(m.instructions_delta or "").strip() for m in members]
    shas = [str(m.instructions_sha256 or _sha256_text(d)) for m, d in zip(members, deltas)]
    if len(set(shas)) == 1:
        return True
    distinct_roles = {normalize_core_role(m.base_role) for m in members}
    # Also catch squads where distinct roles share identical ov_general_* overlay_ids or deltas.
    return bool(
        len(distinct_roles) >= 2
        and all(str(m.overlay_id or "").startswith("ov_general_") for m in members)
        and len(set(deltas)) < len(distinct_roles)
    )


def _differentiate_squad_members(
    squad: SquadBlueprintV1,
    *,
    repo_signals: Sequence[PolyglotStackSignal] = (),
) -> tuple[SquadMemberV1, ...]:
    """Replace copy-paste member deltas with distinct role-differentiated specialist deltas."""
    domain = _slug_id(
        squad.domain_signature
        or (squad.task_families[0] if squad.task_families else "")
        or "general"
    )
    role_hints: dict[str, str] = {
        "researcher": "Focus on read-only discovery, ground-truth code inspection, and cited evidence.",
        "architect": "Focus on interface contracts, disjoint file ownership boundaries, and dependency hygiene.",
        "builder": "Focus on minimal, typed implementation strictly within assigned owned globs and passing tests.",
        "verifier": "Focus on independent read-only verification, edge-case testing, and exit-code receipts.",
        "skeptic": "Focus on adversarial review, falsifying assumptions, and catching regressions or theater.",
    }
    seen_deltas: set[str] = set()
    updated_members: list[SquadMemberV1] = []
    for idx, m in enumerate(squad.members):
        role = normalize_core_role(m.base_role)
        focus = _slug_id(m.domain_focus or domain)
        base_inst = synthesize_domain_instructions(
            focus,
            role,
            signals=repo_signals,
            max_chars=320,
        )
        hint = role_hints.get(role, f"Operate strictly in the {role} role for {focus}.")
        candidate = f"{base_inst.rstrip('.')} {hint}"
        if candidate in seen_deltas:
            candidate = f"{candidate} [slot:{m.slot_suffix or idx}]"
        candidate = candidate[:400]
        seen_deltas.add(candidate)
        new_ov_id = (
            f"{squad.squad_id}:{m.slot_suffix or role}"
            if str(m.overlay_id or "").startswith("ov_general_")
            else m.overlay_id
        )
        updated_members.append(
            SquadMemberV1(
                slot_suffix=m.slot_suffix,
                base_role=m.base_role,
                overlay_id=new_ov_id,
                domain_focus=m.domain_focus,
                owned_globs=m.owned_globs,
                level=m.level,
                instructions_delta=candidate,
                instructions_sha256=_sha256_text(candidate),
            )
        )
    return tuple(updated_members)


def promote_shadow_records_to_active(
    store: Any,
    *,
    persist: bool = True,
    now_utc: str | None = None,
    repo_root: Path | str | None = None,
    require_evidence: bool = False,
) -> dict[str, Any]:
    """Idempotently migrate firewall-clean SHADOW_EVAL/PROPOSED overlays & squads to ACTIVE.

    - Upgrades firewall-clean SHADOW_EVAL and PROPOSED overlays and squads to ACTIVE.
    - Blocks and retires records that fail the boundary firewall check.
    - Replaces copy-paste identical member deltas in squads with distinct,
      role-differentiated specialist deltas and updated instructions_sha256.
    - Idempotent: a second call on an already-migrated store makes 0 mutations.
    """
    now_dt = _parse_iso_utc(now_utc) if now_utc else datetime.now(timezone.utc)
    if now_dt is None:
        now_dt = datetime.now(timezone.utc)
    now_iso = _format_utc(now_dt)

    effective_repo_root = repo_root if repo_root is not None else getattr(store, "repo_root", None)
    repo_signals: list[PolyglotStackSignal] = []
    if effective_repo_root is not None:
        root_path = Path(effective_repo_root)
        if root_path.exists() and root_path.is_dir():
            repo_signals = probe_repo_stack(root_path)

    existing_overlays = list(store.load_overlays_jsonl())
    existing_squads = list(store.load_squads_jsonl())
    neg_records = _load_negative_ledger(store)
    existing_neg_keys: set[tuple[str, str]] = {
        (str(r.get("cluster_key", "")), str(r.get("reason", "")))
        for r in neg_records
    }

    def _log_fw_block(cluster_key: str, violations: Sequence[str]) -> None:
        dedup_key = (cluster_key, "firewall_violation")
        if dedup_key in existing_neg_keys:
            return
        existing_neg_keys.add(dedup_key)
        if persist:
            _append_negative_ledger_record(
                store,
                {
                    "cluster_key": cluster_key,
                    "reason": "firewall_violation",
                    "recorded_utc": now_iso,
                    "details": {"violations": list(violations)},
                },
            )

    migrated_overlay_ids: list[str] = []
    blocked_overlay_ids: list[str] = []
    blocked_larp_overlay_ids: list[str] = []
    demoted_overlay_ids: list[str] = []
    overlays_dirty = False
    updated_overlays: list[dict[str, Any]] = []
    store_dir_for_receipts = getattr(store, "store_dir", None)

    for raw_ov in existing_overlays:
        ov = dict(raw_ov)
        oid = str(ov.get("overlay_id") or "").strip()
        state = str(ov.get("state") or "").strip().upper()
        role = normalize_core_role(str(ov.get("base_role_affinity") or ov.get("base_role") or "builder"))

        if oid and state == "ACTIVE":
            n_post = int(ov.get("post_promotion_outcomes") or 0)
            regressed, reg_reason = evaluate_regression_demotion(
                ov.get("baseline_pass_rate"),
                ov.get("post_promotion_pass_rate"),
                n_post_outcomes=n_post,
            )
            if regressed:
                ov["state"] = "DEMOTED"
                ov["updated_utc"] = now_iso
                ov["demotion_reason"] = reg_reason
                demoted_overlay_ids.append(oid)
                overlays_dirty = True
                if persist and store_dir_for_receipts is not None:
                    record_lifecycle_receipt(
                        specialist_id=oid,
                        base_role=role,
                        status="DEMOTED",
                        reason=reg_reason,
                        evidence_refs=ov.get("evidence_refs") or (),
                        measured_delta=ov.get("measured_delta"),
                        baseline_pass_rate=ov.get("baseline_pass_rate"),
                        post_promotion_pass_rate=ov.get("post_promotion_pass_rate"),
                        store_dir=store_dir_for_receipts,
                    )
        elif oid and state in ("SHADOW_EVAL", "PROPOSED"):
            inst = str(ov.get("instructions") or "")
            fw_ok, fw_viols, fw_sha = _check_overlay_boundary_firewall(
                oid,
                inst,
                metadata={"role": role, "max_chars": _HARD_MAX_OVERLAY_CHARS},
            )
            if fw_ok:
                # Anti-LARP Gate:
                # - When require_evidence=True (or overlay opts in via anti_larp_required,
                #   or carries an explicit non-positive measured_delta), enforce concrete
                #   evidence_refs[] + positive measured_delta before promotion.
                # - Default legacy WN6-11 migration (require_evidence=False) unsticks
                #   firewall-clean zero-outcome SHADOW_EVAL/PROPOSED records so they can
                #   enter live racing and be empirically promoted/demoted by outcomes.
                has_explicit_delta = ov.get("measured_delta") is not None
                enforce_larp = bool(
                    require_evidence
                    or ov.get("anti_larp_required")
                    or (has_explicit_delta and float(ov.get("measured_delta") or 0.0) <= 0.0)
                )
                if enforce_larp:
                    eligible, gate_reason = evaluate_promotion_eligibility(
                        ov.get("evidence_refs") or (),
                        ov.get("measured_delta"),
                    )
                else:
                    eligible, gate_reason = (True, "legacy_zero_outcome_migration")
                if eligible:
                    ov["state"] = "ACTIVE"
                    ov["updated_utc"] = now_iso
                    ov["promotion_reason"] = gate_reason
                    if fw_sha:
                        ov["firewall_receipt_sha256"] = fw_sha
                        ov["boundary_firewall_receipt_sha256"] = fw_sha
                    migrated_overlay_ids.append(oid)
                    overlays_dirty = True
                    if persist and store_dir_for_receipts is not None and enforce_larp:
                        record_lifecycle_receipt(
                            specialist_id=oid,
                            base_role=role,
                            status="ACTIVE",
                            reason=gate_reason,
                            evidence_refs=ov.get("evidence_refs") or (),
                            measured_delta=ov.get("measured_delta"),
                            baseline_pass_rate=ov.get("baseline_pass_rate"),
                            post_promotion_pass_rate=ov.get("post_promotion_pass_rate"),
                            store_dir=store_dir_for_receipts,
                        )
                else:
                    if ov.get("promotion_blocked_reason") != gate_reason:
                        ov["promotion_blocked_reason"] = gate_reason
                        overlays_dirty = True
                    blocked_larp_overlay_ids.append(oid)
            else:
                ov["state"] = "RETIRED"
                ov["updated_utc"] = now_iso
                ov["reason"] = f"{ov.get('reason', '')} | firewall_blocked_migration".strip(" |")
                blocked_overlay_ids.append(oid)
                _log_fw_block(f"overlay:{oid}", fw_viols)
                overlays_dirty = True
        updated_overlays.append(ov)

    migrated_squad_ids: list[str] = []
    deduped_squad_ids: list[str] = []
    blocked_squad_ids: list[str] = []
    blocked_larp_squad_ids: list[str] = []
    squads_dirty = False
    updated_squads: list[SquadBlueprintV1] = []

    for sq in existing_squads:
        sq_state = str(sq.state or "").strip().upper()
        members = sq.members
        sq_mutated = False

        if sq_state != "RETIRED" and _has_copy_paste_member_deltas(sq):
            members = _differentiate_squad_members(sq, repo_signals=repo_signals)
            deduped_squad_ids.append(sq.squad_id)
            sq_mutated = True

        new_state = sq.state
        new_fw_sha = sq.firewall_receipt_sha256
        new_reason = sq.reason

        if sq_state in ("SHADOW_EVAL", "PROPOSED"):
            all_ok = True
            all_viols: list[str] = []
            member_receipts: list[str] = []
            for m in members:
                fw_ok, fw_viols, fw_sha = _check_overlay_boundary_firewall(
                    f"{sq.squad_id}:{m.slot_suffix}",
                    m.instructions_delta,
                    metadata={"role": normalize_core_role(m.base_role), "max_chars": _HARD_MAX_OVERLAY_CHARS},
                )
                if not fw_ok:
                    all_ok = False
                    all_viols.extend(fw_viols)
                else:
                    member_receipts.append(fw_sha)
            if all_ok:
                # When require_evidence=True, require positive uplift over solo baseline
                # AND verified evidence_count > 0. Default legacy WN6-11 migration
                # unsticks firewall-clean zero-outcome SHADOW_EVAL/PROPOSED squads.
                synergy = float(sq.squad_pass_rate) - float(sq.solo_baseline_pass_rate)
                if not require_evidence or (int(sq.evidence_count) > 0 and synergy > 0.0):
                    new_state = "ACTIVE"
                    new_fw_sha = canonical_json_sha256(
                        {"squad_id": sq.squad_id, "member_receipts": member_receipts}
                    )
                    migrated_squad_ids.append(sq.squad_id)
                    sq_mutated = True
                else:
                    blocked_larp_squad_ids.append(sq.squad_id)
            else:
                new_state = "RETIRED"
                new_reason = f"{sq.reason} | firewall_blocked_migration".strip(" |")
                blocked_squad_ids.append(sq.squad_id)
                _log_fw_block(f"squad:{sq.squad_id}", all_viols)
                sq_mutated = True

        if sq_mutated:
            squads_dirty = True
            updated_squads.append(
                SquadBlueprintV1(
                    squad_id=sq.squad_id,
                    version=sq.version,
                    domain_signature=sq.domain_signature,
                    task_families=sq.task_families,
                    state=new_state,
                    topology_mode=sq.topology_mode,
                    members=members,
                    parent_squad_sha256=sq.parent_squad_sha256,
                    causal_synergy_score=sq.causal_synergy_score,
                    solo_baseline_pass_rate=sq.solo_baseline_pass_rate,
                    squad_pass_rate=sq.squad_pass_rate,
                    evidence_count=sq.evidence_count,
                    firewall_receipt_sha256=new_fw_sha,
                    reason=new_reason,
                    expiry_utc=sq.expiry_utc,
                    created_utc=sq.created_utc,
                    updated_utc=now_iso,
                )
            )
        else:
            updated_squads.append(sq)

    if persist and overlays_dirty:
        store.save_overlays_jsonl(updated_overlays)
    if persist and squads_dirty:
        store.save_squads_jsonl(updated_squads)

    return {
        "migrated_overlays": len(migrated_overlay_ids),
        "migrated_squads": len(migrated_squad_ids),
        "migrated_overlay_ids": migrated_overlay_ids,
        "migrated_squad_ids": migrated_squad_ids,
        "deduped_squad_ids": deduped_squad_ids,
        "blocked_overlay_ids": blocked_overlay_ids,
        "blocked_squad_ids": blocked_squad_ids,
        "blocked_larp_overlay_ids": blocked_larp_overlay_ids,
        "blocked_larp_squad_ids": blocked_larp_squad_ids,
        "demoted_overlay_ids": demoted_overlay_ids,
        "mutated": bool(overlays_dirty or squads_dirty),
    }


def _extract_holdout_score(row: Mapping[str, Any], verified: bool) -> float:
    raw_score = row.get("holdout_score")
    if raw_score is not None:
        return _validate_finite_reward(raw_score, field_name="holdout_score")
    return 1.0 if verified else 0.0


def evolve_specialist_variants_with_bai(
    variants: Sequence[Mapping[str, Any]],
    holdout_metrics: Mapping[str, Sequence[float]],
    *,
    store: Any | None = None,
    alpha: float = DEFAULT_BAI_ALPHA,
    rho: float = DEFAULT_BAI_RHO,
    sigma: float | None = None,
    epsilon: float = 0.0,
    min_observations: int = 1,
    ttl_days: int = 14,
    now_utc: str | None = None,
    placebo_arm_id: str | None = None,
    enforce_placebo: bool = False,
) -> dict[str, Any]:
    """Race specialist variants on holdout metrics via anytime-valid BAI racing.

    Dominated variants are retired cleanly with Reason+Expiry receipts (and logged
    to ``negative_ledger`` when ``store`` is provided). Only a statistically
    verified winner is promoted to ``ACTIVE``.
    """
    alpha_f, rho_f, sigma_f, epsilon_f = _validate_bai_hyperparams(
        alpha=alpha,
        rho=rho,
        sigma=sigma,
        epsilon=epsilon,
    )

    now_dt = _parse_iso_utc(now_utc) if now_utc else datetime.now(timezone.utc)
    if now_dt is None:
        now_dt = datetime.now(timezone.utc)
    now_iso = _format_utc(now_dt)
    expiry_iso = _expiry_from_now(now_dt, ttl_days)

    variant_scores: dict[str, list[float]] = {}
    for raw_v in variants:
        vid = str(raw_v.get("variant_id") or raw_v.get("overlay_id") or "").strip()
        if not vid:
            continue
        if vid in holdout_metrics:
            variant_scores[vid] = [
                _validate_finite_reward(x, field_name=f"holdout_metrics[{vid!r}]")
                for x in holdout_metrics[vid]
            ]
    if placebo_arm_id and placebo_arm_id in holdout_metrics and placebo_arm_id not in variant_scores:
        variant_scores[placebo_arm_id] = [
            _validate_finite_reward(x, field_name=f"holdout_metrics[{placebo_arm_id!r}]")
            for x in holdout_metrics[placebo_arm_id]
        ]

    if variant_scores:
        race_result = race_specialist_variants(
            variant_scores,
            sigma=sigma_f,
            rho=rho_f,
            alpha=alpha_f,
            epsilon=epsilon_f,
            min_observations=min_observations,
            ttl_days=ttl_days,
            now_utc=now_iso,
            placebo_arm_id=placebo_arm_id,
            enforce_placebo=enforce_placebo,
        )
    else:
        race_result = {
            "winner_arm_id": None,
            "verified": False,
            "promotion_verdict": {},
            "retirement_receipts": [],
            "active_arms": [],
            "eliminated_arms": [],
            "arm_stats": {},
            "stopped": False,
            "evaluations_used": 0,
            "sigma": sigma_f if sigma_f is not None else 0.0,
            "alpha": alpha_f,
            "rho": rho_f,
        }

    verified = bool(race_result.get("verified", False))
    winner_id = str(race_result.get("winner_arm_id") or "").strip() or None
    if not verified:
        winner_id = None
    promotion_verdict = dict(race_result.get("promotion_verdict") or {})
    retirement_receipts = [dict(r) for r in (race_result.get("retirement_receipts") or ())]
    eliminated_set = {str(a) for a in (race_result.get("eliminated_arms") or ())}

    receipt_by_id: dict[str, dict[str, Any]] = {}
    for rec in retirement_receipts:
        rid = str(
            rec.get("arm_id")
            or rec.get("variant_id")
            or rec.get("eliminated_arm_id")
            or ""
        ).strip()
        if rid:
            receipt_by_id[rid] = rec

    existing_neg_keys: set[tuple[str, str]] = set()
    if store is not None:
        neg_records = _load_negative_ledger(store)
        existing_neg_keys = {
            (str(r.get("cluster_key", "")), str(r.get("reason", "")))
            for r in neg_records
        }

    updated_variants: list[dict[str, Any]] = []
    promoted_ids: list[str] = []
    retired_ids: list[str] = []

    for raw_v in variants:
        v = dict(raw_v)
        vid = str(v.get("variant_id") or v.get("overlay_id") or "").strip()
        if vid and vid in eliminated_set:
            rec = receipt_by_id.get(vid)
            rec_reason = str(rec.get("reason") or "bai_dominated_variant") if rec else "bai_dominated_variant"
            rec_expiry = str(rec.get("expiry_utc") or expiry_iso) if rec else expiry_iso
            v["state"] = "RETIRED"
            v["updated_utc"] = now_iso
            v["reason"] = rec_reason
            v["expiry_utc"] = rec_expiry
            if rec is not None:
                v["bai_retirement_receipt"] = dict(rec)
            retired_ids.append(vid)

            if store is not None:
                cluster_key = f"variant:{vid}"
                dedup_key = (cluster_key, rec_reason)
                if dedup_key not in existing_neg_keys:
                    existing_neg_keys.add(dedup_key)
                    _append_negative_ledger_record(
                        store,
                        {
                            "cluster_key": cluster_key,
                            "reason": rec_reason,
                            "expiry_utc": rec_expiry,
                            "recorded_utc": now_iso,
                            "bai_retirement_receipt": dict(rec) if rec is not None else None,
                            "details": {
                                "variant_id": vid,
                                "expiry_utc": rec_expiry,
                                "bai_retirement_receipt": dict(rec) if rec is not None else None,
                            },
                        },
                    )
        elif vid and verified and winner_id and vid == winner_id:
            v["state"] = "ACTIVE"
            v["bai_promotion_verdict"] = dict(promotion_verdict)
            v["evidence_basis"] = "bai_anytime_valid_racing"
            v["updated_utc"] = now_iso
            v["expiry_utc"] = expiry_iso
            promoted_ids.append(vid)

        updated_variants.append(v)

    return {
        "updated_utc": now_iso,
        "winner_id": winner_id,
        "verified": verified,
        "promoted_ids": promoted_ids,
        "retired_ids": retired_ids,
        "active_ids": list(race_result.get("active_arms") or ()),
        "retirement_receipts": retirement_receipts,
        "promotion_verdict": promotion_verdict,
        "variants": updated_variants,
        "evaluations_used": int(race_result.get("evaluations_used", 0) or 0),
    }


def evolve_store_live(
    store: Any,
    *,
    repo_root: Path | None = None,
    now_utc: str | None = None,
    min_cluster_outcomes: int = 3,
    min_pass_rate: float = 0.70,
    ttl_days: int = 14,
) -> dict[str, Any]:
    """Run one holdout-safe live evolution pass over a SpecializationStore.

    Promotes qualified overlays backed by explicit overlay outcomes or
    (base_role_affinity, applicability_task_families) cluster evidence,
    synthesizes polyglot domain overlays & emergent disjoint squads,
    retires TTL-expired artifacts, and logs deduplicated rejections to
    ``negative_ledger.jsonl``.
    """
    now_dt = _parse_iso_utc(now_utc) if now_utc else datetime.now(timezone.utc)
    if now_dt is None:
        now_dt = datetime.now(timezone.utc)
    now_iso = _format_utc(now_dt)
    expiry_iso = _expiry_from_now(now_dt, ttl_days)

    raw_outcomes = _load_raw_outcomes(store)
    raw_scorecards = _load_raw_scorecards(store)
    effective_repo_root = repo_root if repo_root is not None else getattr(store, "repo_root", None)
    migration = promote_shadow_records_to_active(
        store,
        persist=True,
        now_utc=now_iso,
        repo_root=effective_repo_root,
        require_evidence=bool(raw_outcomes),
    )
    repo_signals: list[PolyglotStackSignal] = []
    if effective_repo_root is not None:
        root_path = Path(effective_repo_root)
        if root_path.exists() and root_path.is_dir():
            repo_signals = probe_repo_stack(root_path)

    existing_overlays = list(store.load_overlays_jsonl())
    existing_squads = list(store.load_squads_jsonl())
    neg_records = _load_negative_ledger(store)
    existing_neg_keys: set[tuple[str, str]] = {
        (str(r.get("cluster_key", "")), str(r.get("reason", "")))
        for r in neg_records
    }

    def _log_rejection(cluster_key: str, reason: str, details: Mapping[str, Any]) -> bool:
        dedup_key = (cluster_key, reason)
        if dedup_key in existing_neg_keys:
            return False
        existing_neg_keys.add(dedup_key)
        _append_negative_ledger_record(
            store,
            {
                "cluster_key": cluster_key,
                "reason": reason,
                "recorded_utc": now_iso,
                "details": dict(details),
            },
        )
        return True

    # Aggregate explicit overlay outcomes AND (role, domain) cluster outcomes.
    overlay_outcome_stats: dict[str, dict[str, int]] = defaultdict(
        lambda: {"n_attempts": 0, "n_verified": 0}
    )
    overlay_holdout_scores: dict[str, list[float]] = defaultdict(list)
    cluster_stats: dict[tuple[str, str], dict[str, Any]] = defaultdict(
        lambda: {"n_attempts": 0, "n_verified": 0, "failures": []}
    )
    seen_outcome_keys: set[tuple[str, str]] = set()

    for row in raw_outcomes:
        role = normalize_core_role(str(row.get("role_id") or row.get("role") or "builder"))
        domain = _infer_row_domain(row, repo_signals)
        sem_fam = str(row.get("semantic_task_family") or "").strip()
        if domain == "general" and sem_fam and sem_fam.lower() != "general":
            domain = _slug_id(sem_fam)
        verified = bool(row.get("verified_pass", False))
        holdout_score = _extract_holdout_score(row, verified)
        cluster_key = (role, domain)
        seen_outcome_keys.add(cluster_key)
        cluster_stats[cluster_key]["n_attempts"] += 1
        if verified:
            cluster_stats[cluster_key]["n_verified"] += 1
        else:
            note = str(row.get("failure_mode") or row.get("notes") or "").strip()
            if note and note not in cluster_stats[cluster_key]["failures"]:
                cluster_stats[cluster_key]["failures"].append(note)

        raw_oids = row.get("overlay_ids") or ()
        if isinstance(raw_oids, str):
            raw_oids = (raw_oids,)
        for oid in raw_oids:
            oid_clean = str(oid).strip()
            if oid_clean:
                overlay_outcome_stats[oid_clean]["n_attempts"] += 1
                if verified:
                    overlay_outcome_stats[oid_clean]["n_verified"] += 1
                overlay_holdout_scores[oid_clean].append(holdout_score)

    # Incorporate scorecard aggregates when a (role, domain) pair wasn't already covered by raw outcomes.
    for sc in raw_scorecards:
        role = normalize_core_role(str(sc.get("role_id") or "builder"))
        domain = _infer_row_domain(sc, repo_signals)
        cluster_key = (role, domain)
        if cluster_key in seen_outcome_keys:
            continue
        n_att = int(sc.get("n_attempts", 0) or 0)
        n_ver = int(sc.get("n_verified", 0) or 0)
        if n_att > 0:
            cluster_stats[cluster_key]["n_attempts"] += n_att
            cluster_stats[cluster_key]["n_verified"] += n_ver

    overlays_by_id: dict[str, dict[str, Any]] = {}
    promoted_ids: list[str] = []
    retired_ids: list[str] = []
    synthesized_ids: list[str] = []
    rejected_count = 0

    # Identify (role, domain) groups with >= 2 competing scored overlays so
    # anytime-valid BAI racing owns their promotion/retirement decisions
    # rather than legacy single-arm Wilson CI demotion in step 1.
    scored_group_counts: dict[tuple[str, str], int] = defaultdict(int)
    for raw_ov in existing_overlays:
        oid_pre = str(raw_ov.get("overlay_id") or "").strip()
        if not oid_pre or str(raw_ov.get("state") or "").upper() == "RETIRED":
            continue
        if not overlay_holdout_scores.get(oid_pre):
            continue
        role_pre = normalize_core_role(
            str(raw_ov.get("base_role_affinity") or raw_ov.get("base_role") or "builder")
        )
        fams_pre = raw_ov.get("applicability_task_families") or raw_ov.get("task_families") or ["general"]
        dom_pre = _slug_id(str(fams_pre[0])) if fams_pre else "general"
        scored_group_counts[(role_pre, dom_pre)] += 1
    bai_managed_groups: set[tuple[str, str]] = {
        grp for grp, cnt in scored_group_counts.items() if cnt >= 2
    }

    # 1. Evaluate existing overlays (TTL expiry, explicit outcomes, or cluster fallback).
    for raw_ov in existing_overlays:
        ov = dict(raw_ov)
        oid = str(ov.get("overlay_id") or "").strip()
        if not oid:
            continue
        role = normalize_core_role(str(ov.get("base_role_affinity") or ov.get("base_role") or "builder"))
        fams = ov.get("applicability_task_families") or ov.get("task_families") or ["general"]
        domain = _slug_id(str(fams[0])) if fams else "general"
        state = str(ov.get("state") or "PROPOSED")
        expiry_val = str(ov.get("expiry_utc") or "")

        if state != "RETIRED" and expiry_val and _is_expired_utc(expiry_val, now_dt):
            ov["state"] = "RETIRED"
            ov["updated_utc"] = now_iso
            ov["reason"] = f"{ov.get('reason', '')} | retired_ttl_expired".strip(" |")
            retired_ids.append(oid)
            overlays_by_id[oid] = ov
            continue

        # Normalize hygiene fields in place.
        built, fw_ok, fw_viols = _build_hygiene_overlay(
            overlay_id=oid,
            base_role=role,
            domain=domain,
            state=state,
            reason=str(ov.get("reason") or ""),
            evidence_basis=str(ov.get("evidence_basis") or "existing_overlay"),
            now_iso=str(ov.get("updated_utc") or now_iso),
            expiry_iso=expiry_val or expiry_iso,
            signals=repo_signals,
            version=str(ov.get("version") or "1.0"),
            existing_instructions=str(ov.get("instructions") or ""),
            keywords_override=ov.get("keywords") or (),
            stack_signals_override=ov.get("stack_signals") or (),
        )
        if not fw_ok:
            if _log_rejection(f"overlay:{oid}", "firewall_violation", {"violations": list(fw_viols)}):
                rejected_count += 1
            if built["state"] != "RETIRED":
                built["state"] = "RETIRED"
                built["updated_utc"] = now_iso
                retired_ids.append(oid)
            overlays_by_id[oid] = built
            continue

        # Check explicit overlay outcome evidence first.
        ov_stat = overlay_outcome_stats.get(oid)
        cl_stat = cluster_stats.get((role, domain))
        evidence_basis = built["evidence_basis"]
        n_att = 0
        n_ver = 0
        if ov_stat and ov_stat["n_attempts"] > 0:
            n_att = ov_stat["n_attempts"]
            n_ver = ov_stat["n_verified"]
            evidence_basis = "explicit_overlay_outcomes"
        elif cl_stat and cl_stat["n_attempts"] > 0:
            n_att = cl_stat["n_attempts"]
            n_ver = cl_stat["n_verified"]
            evidence_basis = "role_domain_cluster_outcomes"

        if (role, domain) not in bai_managed_groups and n_att >= max(1, int(min_cluster_outcomes)):
            pass_rate = n_ver / n_att
            ci_low, ci_high = wilson_ci_95(n_ver, n_att)
            if pass_rate >= min_pass_rate:
                if built["state"] in ("PROPOSED", "SHADOW_EVAL"):
                    # Anti-LARP gate: require concrete evidence_refs[] + positive measured_delta
                    ev_refs = list(built.get("evidence_refs") or ())
                    m_delta = built.get("measured_delta")
                    eligible, gate_reason = evaluate_promotion_eligibility(ev_refs, m_delta)
                    if eligible:
                        built["state"] = "ACTIVE"
                        built["updated_utc"] = now_iso
                        built["expiry_utc"] = expiry_iso
                        built["evidence_basis"] = evidence_basis
                        built["reason"] = (
                            f"Promoted via {evidence_basis} "
                            f"({n_ver}/{n_att}, pass_rate={pass_rate:.2f}, wilson_low={ci_low:.2f}, {gate_reason})"
                        )
                        promoted_ids.append(oid)
                    else:
                        built["promotion_blocked_reason"] = gate_reason
            elif ci_high < min_pass_rate:
                if built["state"] != "RETIRED":
                    built["state"] = "RETIRED"
                    built["updated_utc"] = now_iso
                    built["reason"] = (
                        f"Retired via post-activation empirical demotion "
                        f"({n_ver}/{n_att}, pass_rate={pass_rate:.2f}, wilson_high={ci_high:.2f}<{min_pass_rate:.2f})"
                    )
                    retired_ids.append(oid)
                if _log_rejection(
                    f"overlay:{oid}",
                    "post_activation_empirical_demotion",
                    {
                        "evidence_basis": evidence_basis,
                        "n_attempts": n_att,
                        "n_verified": n_ver,
                        "pass_rate": round(pass_rate, 4),
                        "wilson_high": round(ci_high, 4),
                        "min_pass_rate": min_pass_rate,
                    },
                ):
                    rejected_count += 1
            else:
                if _log_rejection(
                    f"overlay:{oid}",
                    "low_pass_rate",
                    {
                        "evidence_basis": evidence_basis,
                        "n_attempts": n_att,
                        "n_verified": n_ver,
                        "pass_rate": round(pass_rate, 4),
                        "min_pass_rate": min_pass_rate,
                    },
                ):
                    rejected_count += 1
        overlays_by_id[oid] = built

    # 2. Evaluate outcome clusters to synthesize/promote new domain overlays.
    for (role, domain), stat in sorted(cluster_stats.items()):
        n_att = int(stat["n_attempts"])
        n_ver = int(stat["n_verified"])
        if n_att < max(1, int(min_cluster_outcomes)):
            continue
        oid = f"emergent_{role}_{domain}"
        if oid in overlays_by_id:
            continue
        pass_rate = n_ver / n_att
        ci_low, _ci_high = wilson_ci_95(n_ver, n_att)
        if pass_rate < min_pass_rate:
            if _log_rejection(
                f"cluster:{role}:{domain}",
                "low_pass_rate",
                {
                    "evidence_basis": "role_domain_cluster_outcomes",
                    "n_attempts": n_att,
                    "n_verified": n_ver,
                    "pass_rate": round(pass_rate, 4),
                    "min_pass_rate": min_pass_rate,
                },
            ):
                rejected_count += 1
            continue

        built, fw_ok, fw_viols = _build_hygiene_overlay(
            overlay_id=oid,
            base_role=role,
            domain=domain,
            state="ACTIVE",
            reason=(
                f"Synthesized & promoted via role_domain_cluster_outcomes "
                f"({n_ver}/{n_att}, pass_rate={pass_rate:.2f}, wilson_low={ci_low:.2f})"
            ),
            evidence_basis="role_domain_cluster_outcomes",
            now_iso=now_iso,
            expiry_iso=expiry_iso,
            signals=repo_signals,
            failure_modes=stat.get("failures", ()),
        )
        if not fw_ok:
            if _log_rejection(
                f"cluster:{role}:{domain}",
                "firewall_violation",
                {"violations": list(fw_viols)},
            ):
                rejected_count += 1
            continue
        overlays_by_id[oid] = built
        synthesized_ids.append(oid)
        promoted_ids.append(oid)

    # 3. Synthesize polyglot stack overlays (ACTIVE immediately when firewall-clean).
    for sig in repo_signals:
        if sig.confidence < 0.45:
            continue
        oid = f"stack_builder_{sig.domain}"
        if oid in overlays_by_id:
            continue
        built, fw_ok, fw_viols = _build_hygiene_overlay(
            overlay_id=oid,
            base_role="builder",
            domain=sig.domain,
            state="ACTIVE",
            reason=f"Synthesized from polyglot stack signal {sig.label} (confidence={sig.confidence:.2f})",
            evidence_basis="polyglot_stack_synthesis",
            now_iso=now_iso,
            expiry_iso=expiry_iso,
            signals=repo_signals,
            keywords_override=sig.keywords,
            stack_signals_override=sig.evidence_files,
        )
        if not fw_ok:
            if _log_rejection(
                f"stack:{sig.domain}",
                "firewall_violation",
                {"violations": list(fw_viols)},
            ):
                rejected_count += 1
            continue
        overlays_by_id[oid] = built
        synthesized_ids.append(oid)

    # 4. Run anytime-valid BAI racing across competing non-retired overlays per (base_role, domain).
    bai_races_run = 0
    bai_verified_winners: list[str] = []
    bai_retired_variants: list[str] = []
    bai_retirement_receipts: list[dict[str, Any]] = []
    bai_promotion_verdicts: list[dict[str, Any]] = []

    competing_groups: dict[tuple[str, str], list[str]] = defaultdict(list)
    for oid, ov in sorted(overlays_by_id.items()):
        if str(ov.get("state") or "").upper() == "RETIRED":
            continue
        if not overlay_holdout_scores.get(oid):
            continue
        ov_role = normalize_core_role(str(ov.get("base_role_affinity") or ov.get("base_role") or "builder"))
        fams = ov.get("applicability_task_families") or ov.get("task_families") or ["general"]
        ov_domain = _slug_id(str(fams[0])) if fams else "general"
        competing_groups[(ov_role, ov_domain)].append(oid)

    for (_grp_role, _grp_domain), grp_oids in sorted(competing_groups.items()):
        if len(grp_oids) < 2:
            continue
        grp_scores = {oid: overlay_holdout_scores[oid] for oid in grp_oids}
        race_res = race_specialist_variants(
            grp_scores,
            ttl_days=ttl_days,
            now_utc=now_iso,
        )
        bai_races_run += 1

        receipt_by_arm: dict[str, dict[str, Any]] = {}
        for rec in race_res.get("retirement_receipts") or ():
            rec_dict = dict(rec)
            arm_id = str(
                rec_dict.get("arm_id")
                or rec_dict.get("variant_id")
                or rec_dict.get("eliminated_arm_id")
                or ""
            ).strip()
            if arm_id:
                receipt_by_arm[arm_id] = rec_dict

        for elim_oid in race_res.get("eliminated_arms") or ():
            ov = overlays_by_id.get(elim_oid)
            if ov is None:
                continue
            receipt = receipt_by_arm.get(elim_oid) or {
                "arm_id": elim_oid,
                "reason": "bai_dominated_variant",
                "separation_margin": 0.0,
                "expiry_utc": expiry_iso,
            }
            rec_reason = str(receipt.get("reason") or "bai_dominated_variant")
            rec_expiry = str(receipt.get("expiry_utc") or expiry_iso)
            rec_margin = float(receipt.get("separation_margin", 0.0) or 0.0)
            ov["state"] = "RETIRED"
            ov["updated_utc"] = now_iso
            ov["expiry_utc"] = rec_expiry
            ov["reason"] = (
                f"Retired via BAI racing ({rec_reason}; margin={rec_margin:.4f}; expires={rec_expiry})"
            )
            ov["bai_retirement_receipt"] = dict(receipt)
            if elim_oid not in retired_ids:
                retired_ids.append(elim_oid)
            bai_retired_variants.append(elim_oid)
            bai_retirement_receipts.append(dict(receipt))
            if _log_rejection(
                f"overlay:{elim_oid}",
                rec_reason,
                {
                    "evidence_basis": "bai_anytime_valid_racing",
                    "expiry_utc": rec_expiry,
                    "bai_retirement_receipt": dict(receipt),
                },
            ):
                rejected_count += 1

        if race_res.get("verified") and race_res.get("winner_arm_id"):
            win_oid = str(race_res["winner_arm_id"])
            verdict = dict(race_res.get("promotion_verdict") or {})
            bai_verified_winners.append(win_oid)
            bai_promotion_verdicts.append(verdict)
            win_ov = overlays_by_id.get(win_oid)
            if win_ov is not None:
                win_ov["bai_promotion_verdict"] = verdict
                win_ov["evidence_basis"] = "bai_anytime_valid_racing"
                win_ov["updated_utc"] = now_iso
                win_ov["expiry_utc"] = expiry_iso
                if str(win_ov.get("state") or "").upper() in ("PROPOSED", "SHADOW_EVAL"):
                    win_ov["state"] = "ACTIVE"
                    if win_oid not in promoted_ids:
                        promoted_ids.append(win_oid)

    final_overlays = [overlays_by_id[k] for k in sorted(overlays_by_id.keys())]
    store.save_overlays_jsonl(final_overlays)

    final_squads = _synthesize_disjoint_squads(
        overlays=final_overlays,
        repo_signals=repo_signals,
        cluster_stats=cluster_stats,
        now_iso=now_iso,
        expiry_iso=expiry_iso,
        min_pass_rate=min_pass_rate,
        existing_squads=existing_squads,
    )
    store.save_squads_jsonl(final_squads)

    state_path = Path(store.store_dir) / _STATE_FILENAME
    _write_throttle_state(
        state_path,
        {
            "last_evolved_utc": now_iso,
            "outcomes_count": _count_jsonl_lines(getattr(store, "outcomes_path", None)),
            "receipts_count": _count_jsonl_lines(getattr(store, "receipts_path", None)),
        },
    )

    return {
        "updated_utc": now_iso,
        "promoted_ids": promoted_ids,
        "retired_ids": retired_ids,
        "synthesized_ids": synthesized_ids,
        "rejected_count": rejected_count,
        "overlays_count": len(final_overlays),
        "squads_count": len(final_squads),
        "signals_detected": [s.domain for s in repo_signals],
        "migration": migration,
        "bai_racing": {
            "races_run": bai_races_run,
            "verified_winners": bai_verified_winners,
            "retired_variants": bai_retired_variants,
            "retirement_receipts": bai_retirement_receipts,
            "promotion_verdicts": bai_promotion_verdicts,
        },
    }


def maybe_auto_evolve_store(
    store: Any,
    *,
    min_new_events: int = 1,
) -> dict[str, Any] | None:
    """Incrementally trigger ``evolve_store_live`` when enough new telemetry arrived or shadow records need migration."""
    migration = promote_shadow_records_to_active(store, persist=True)
    store_dir = Path(getattr(store, "store_dir", ".ops/specialization"))
    state_path = store_dir / _STATE_FILENAME
    prev_state = _read_throttle_state(state_path)

    outcomes_count = _count_jsonl_lines(getattr(store, "outcomes_path", None))
    receipts_count = _count_jsonl_lines(getattr(store, "receipts_path", None))
    prev_outcomes = int(prev_state.get("outcomes_count", 0) or 0)
    prev_receipts = int(prev_state.get("receipts_count", 0) or 0)

    delta_events = max(0, outcomes_count - prev_outcomes) + max(0, receipts_count - prev_receipts)
    if delta_events < max(1, int(min_new_events)) and not migration["mutated"]:
        return None

    return evolve_store_live(store)
