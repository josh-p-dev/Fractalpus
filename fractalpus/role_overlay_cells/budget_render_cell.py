"""Task cluster mining, instruction sanitization, char-budget enforcement, and synthesis."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fractalpus.role_overlay_cells.composition_cell import validate_proposal
from fractalpus.role_overlay_cells.discovery_cell import (
    _FORBIDDEN_PHRASES,
    _ROLE_ID_RE,
    _SAFETY_TEXT_TOKENS,
    _TIER_ESCALATION_RE,
    DEFAULT_MAX_OVERLAY_CHARS,
    HARD_MAX_OVERLAY_CHARS,
    MIN_OVERLAY_CHARS,
    EmergentSpecialistProposalV1,
    OverlayValidationError,
    TaskClusterSignalV1,
    _extract_string_list,
    _format_utc_iso,
    _sanitize_token_id,
    discover_roles_set,
    locked_read_jsonl,
    sha256_canonical,
)
from fractalpus.role_overlay_cells.firewall_cell import (
    RoleBoundaryFirewall,
    compute_instructions_sha256,
)


def _coerce_outcome_record(item: Any) -> dict[str, Any]:
    if isinstance(item, dict):
        return item
    to_dict_fn = getattr(item, "to_dict", None)
    if callable(to_dict_fn):
        res = to_dict_fn()
        if isinstance(res, dict):
            return res
    attrs: dict[str, Any] = {}
    for key in (
        "task_family",
        "role_id",
        "base_role_affinity",
        "role",
        "verified_pass",
        "passed",
        "rework_cycles",
        "ci_passed",
        "independent_verifier_passed",
        "first_pass_merge",
        "failure_mode",
        "failure_modes",
        "error_type",
        "success_pattern",
        "successful_patterns",
        "non_applicability_bounds",
        "event_id",
        "overlay_id",
        "active_overlay_id",
    ):
        if hasattr(item, key):
            attrs[key] = getattr(item, key)
    return attrs


def cluster_recurring_tasks(
    outcomes_or_path: str | Path | Sequence[Any],
    *,
    min_cluster_size: int = 3,
    max_pass_rate_threshold: float = 0.95,
    existing_overlays: Sequence[Any] = (),
    roles_set_fn: Callable[[], frozenset[str]] | None = None,
) -> list[TaskClusterSignalV1]:
    """Mine recurring task clusters from outcome records or a JSONL path."""
    if isinstance(outcomes_or_path, (str, Path)):
        raw_records = locked_read_jsonl(outcomes_or_path)
    else:
        raw_records = list(outcomes_or_path)

    known_roles = roles_set_fn() if callable(roles_set_fn) else discover_roles_set()

    active_by_key: dict[tuple[str, str], list[str]] = {}
    for ov in existing_overlays:
        if isinstance(ov, EmergentSpecialistProposalV1):
            ov_state = ov.state
            ov_role = ov.base_role_affinity.strip().lower()
            ov_id = ov.overlay_id
            ov_families = ov.applicability_task_families
        elif isinstance(ov, dict):
            ov_state = str(ov.get("state", ""))
            ov_role = str(ov.get("base_role_affinity", "")).strip().lower()
            ov_id = str(ov.get("overlay_id", ""))
            ov_families = tuple(ov.get("applicability_task_families", ()))
        else:
            continue
        if ov_state != "ACTIVE" or not ov_id:
            continue
        for fam in ov_families:
            if isinstance(fam, str) and fam.strip():
                key = (fam.strip(), ov_role)
                active_by_key.setdefault(key, []).append(ov_id)

    grouped: dict[tuple[str, str], list[tuple[int, dict[str, Any]]]] = {}
    for idx, item in enumerate(raw_records):
        rec = _coerce_outcome_record(item)
        task_family = str(rec.get("task_family", "")).strip()
        if not task_family:
            continue
        raw_role = str(
            rec.get("role_id") or rec.get("base_role_affinity") or rec.get("role") or ""
        ).strip().lower()
        base_role_affinity = raw_role if raw_role in known_roles else "builder"
        grouped.setdefault((task_family, base_role_affinity), []).append((idx, rec))

    signals: list[TaskClusterSignalV1] = []
    for (task_family, base_role_affinity), rows in grouped.items():
        sample_count = len(rows)
        if sample_count < min_cluster_size:
            continue

        passes = sum(
            1
            for _, rec in rows
            if bool(rec.get("verified_pass", rec.get("passed", False)))
        )
        baseline_pass_rate = passes / sample_count
        if baseline_pass_rate > max_pass_rate_threshold:
            continue

        rework_total = 0.0
        for _, rec in rows:
            rw = rec.get("rework_cycles", 0)
            if isinstance(rw, (int, float)) and not isinstance(rw, bool):
                rework_total += float(rw)
        mean_rework_cycles = rework_total / sample_count

        active_ov_ids = active_by_key.get((task_family, base_role_affinity), [])
        if active_ov_ids:
            refinement_warranted = False
            for ov_id in active_ov_ids:
                ov_rows = [
                    rec
                    for _, rec in rows
                    if str(rec.get("overlay_id") or rec.get("active_overlay_id") or "") == ov_id
                ]
                if not ov_rows:
                    continue
                ov_passes = sum(
                    1
                    for rec in ov_rows
                    if bool(rec.get("verified_pass", rec.get("passed", False)))
                )
                ov_pass_rate = ov_passes / len(ov_rows)
                ov_rework = sum(
                    float(rec.get("rework_cycles", 0))
                    for rec in ov_rows
                    if isinstance(rec.get("rework_cycles", 0), (int, float))
                    and not isinstance(rec.get("rework_cycles", 0), bool)
                ) / len(ov_rows)
                if ov_pass_rate < 0.50 or ov_rework >= 2.0:
                    refinement_warranted = True
                    break
            if not refinement_warranted:
                continue

        failure_modes: set[str] = set()
        success_patterns: set[str] = set()
        non_app_bounds: set[str] = set()
        event_ids: set[str] = set()

        for idx, rec in rows:
            ev_id = rec.get("event_id")
            if isinstance(ev_id, str) and ev_id.strip():
                event_ids.add(ev_id.strip())
            else:
                event_ids.add(f"evt-{idx}")

            for k in ("failure_mode", "failure_modes", "error_type"):
                failure_modes.update(_extract_string_list(rec.get(k)))
            for k in ("success_pattern", "successful_patterns"):
                success_patterns.update(_extract_string_list(rec.get(k)))
            non_app_bounds.update(_extract_string_list(rec.get("non_applicability_bounds")))

            verified = rec.get("verified_pass", rec.get("passed", False))
            if not bool(verified):
                if rec.get("ci_passed") is False:
                    failure_modes.add("ci_failure")
                if rec.get("independent_verifier_passed") is False:
                    failure_modes.add("verifier_rejection")
                if rec.get("first_pass_merge") is False:
                    failure_modes.add("merge_rework")
                rw = rec.get("rework_cycles", 0)
                if isinstance(rw, (int, float)) and not isinstance(rw, bool) and rw > 0:
                    failure_modes.add("high_rework_cycles")
                if rec.get("verified_pass") is False:
                    failure_modes.add("verification_failure")
            else:
                if rec.get("first_pass_merge") is True:
                    success_patterns.add("first_pass_merge_verified")
                if rec.get("ci_passed") is True and rec.get("independent_verifier_passed") is True:
                    success_patterns.add("ci_and_verifier_green")

        sorted_event_ids = tuple(sorted(event_ids))
        sorted_failures = tuple(sorted(failure_modes))
        sorted_successes = tuple(sorted(success_patterns))
        sorted_bounds = (
            tuple(sorted(non_app_bounds))
            if non_app_bounds
            else ("unrelated_task_families", "safety_rail_modifications")
        )

        safe_family = _sanitize_token_id(task_family, "family")[:24]
        safe_role = _sanitize_token_id(base_role_affinity, "role")[:16]
        digest = sha256_canonical(
            {
                "task_family": task_family,
                "base_role_affinity": base_role_affinity,
                "evidence_event_ids": list(sorted_event_ids),
            }
        )[:8]
        cluster_id = f"cluster-{safe_family}-{safe_role}-{digest}"

        signals.append(
            TaskClusterSignalV1(
                cluster_id=cluster_id,
                task_family=task_family,
                base_role_affinity=base_role_affinity,
                recurring_failure_modes=sorted_failures,
                successful_patterns=sorted_successes,
                non_applicability_bounds=sorted_bounds,
                sample_count=sample_count,
                baseline_pass_rate=baseline_pass_rate,
                mean_rework_cycles=mean_rework_cycles,
                evidence_event_ids=sorted_event_ids,
            )
        )

    signals.sort(
        key=lambda s: (-s.sample_count, s.baseline_pass_rate, s.task_family, s.base_role_affinity)
    )
    return signals


def _sanitize_instruction_text(text: str, banned_models: tuple[str, ...]) -> str:
    cleaned = text.replace("*", "").replace("..", ".")
    cleaned = re.sub(r"hooks[\\/]", "protected_dir/", cleaned, flags=re.IGNORECASE)
    for phrase in _FORBIDDEN_PHRASES:
        cleaned = re.sub(re.escape(phrase), "", cleaned, flags=re.IGNORECASE)
    for token in _SAFETY_TEXT_TOKENS:
        cleaned = re.sub(re.escape(token), "", cleaned, flags=re.IGNORECASE)
    for token in banned_models:
        if token:
            cleaned = re.sub(
                rf"(?<![a-z0-9]){re.escape(token)}(?![a-z0-9])",
                "",
                cleaned,
                flags=re.IGNORECASE,
            )
    cleaned = _TIER_ESCALATION_RE.sub("", cleaned)
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    return cleaned.strip()


def synthesize_candidate_overlay(
    cluster: TaskClusterSignalV1,
    *,
    version: str = "1.0",
    max_chars: int = DEFAULT_MAX_OVERLAY_CHARS,
    expiry_days: int = 90,
    firewall: RoleBoundaryFirewall | None = None,
    firewall_factory: Callable[[], RoleBoundaryFirewall] | None = None,
    parent_overlay_sha256: str = "",
) -> EmergentSpecialistProposalV1:
    """Synthesize a bounded, firewall-verified PROPOSED emergent specialist overlay."""
    if not isinstance(cluster, TaskClusterSignalV1):
        raise OverlayValidationError("cluster must be a TaskClusterSignalV1 instance")
    if isinstance(max_chars, bool) or not isinstance(max_chars, int):
        raise OverlayValidationError("max_chars must be an int (not bool)")
    if not (MIN_OVERLAY_CHARS <= max_chars <= HARD_MAX_OVERLAY_CHARS):
        raise OverlayValidationError(
            f"max_chars ({max_chars}) must be within [{MIN_OVERLAY_CHARS}, {HARD_MAX_OVERLAY_CHARS}]"
        )
    if isinstance(expiry_days, bool) or not isinstance(expiry_days, int) or expiry_days <= 0:
        raise OverlayValidationError("expiry_days must be a positive int (not bool)")

    if firewall is not None:
        active_fw = firewall
    elif callable(firewall_factory):
        active_fw = firewall_factory()
    else:
        active_fw = RoleBoundaryFirewall()

    safe_family_id = _sanitize_token_id(cluster.task_family, "family")
    safe_role_id = _sanitize_token_id(cluster.base_role_affinity, "builder")
    overlay_id = f"ov_{safe_family_id}_{safe_role_id}"[:64].rstrip("_-")
    if not _ROLE_ID_RE.fullmatch(overlay_id):
        overlay_id = f"ov_{safe_role_id}"[:64]

    ver_clean = str(version).strip() or "1.0"
    ver_token = _sanitize_token_id(ver_clean, "1_0")
    proposal_id = f"prop_{overlay_id}_v{ver_token}"[:64]

    if cluster.recurring_failure_modes:
        failure_clause = (
            f"Prevent recurring failure modes: {', '.join(cluster.recurring_failure_modes)}."
        )
    else:
        failure_clause = (
            f"Focus on {cluster.base_role_affinity} scope hygiene and deterministic checks."
        )
    successes_str = (
        ", ".join(cluster.successful_patterns)
        if cluster.successful_patterns
        else "verified_incremental_checks"
    )
    bounds_str = (
        ", ".join(cluster.non_applicability_bounds)
        if cluster.non_applicability_bounds
        else "unrelated_task_families"
    )

    raw_instructions = (
        f"Specialist guidance for task family '{cluster.task_family}'. "
        f"{failure_clause} "
        f"Apply verified successful patterns: {successes_str}. "
        f"Verify targeted checks and edge cases before handoff. "
        f"Do not apply outside scope: {bounds_str}."
    )
    instructions = _sanitize_instruction_text(raw_instructions, active_fw.banned_models)
    if len(instructions) > max_chars:
        instructions = instructions[:max_chars].rstrip()

    instructions_sha256 = compute_instructions_sha256(instructions)
    reason = (
        f"Cluster {cluster.cluster_id}: sample_count={cluster.sample_count}, "
        f"baseline_pass_rate={cluster.baseline_pass_rate:.3f}, "
        f"mean_rework_cycles={cluster.mean_rework_cycles:.2f}"
    )
    expiry_utc = _format_utc_iso(datetime.now(timezone.utc) + timedelta(days=expiry_days))

    draft = EmergentSpecialistProposalV1(
        proposal_id=proposal_id,
        overlay_id=overlay_id,
        version=ver_clean,
        state="PROPOSED",
        parent_overlay_sha256=parent_overlay_sha256,
        base_role_affinity=cluster.base_role_affinity,
        applicability_task_families=(cluster.task_family,),
        non_applicability_bounds=cluster.non_applicability_bounds,
        instructions=instructions,
        instructions_sha256=instructions_sha256,
        boundary_firewall_receipt_sha256="",
        auto_activated=False,
        reason=reason,
        expiry_utc=expiry_utc,
        max_chars=max_chars,
        schema_version="1.0",
    )
    fw_receipt = active_fw.enforce(draft)
    proposal = replace(draft, boundary_firewall_receipt_sha256=fw_receipt.receipt_sha256)
    validate_proposal(proposal, firewall=active_fw)
    return proposal
