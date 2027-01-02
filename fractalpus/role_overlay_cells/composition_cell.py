"""Overlay validation, composition, proposal transitions, and archetype/squad selection."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, replace
from typing import Any

from fractalpus.role_overlay_cells.discovery_cell import (
    _FORBIDDEN_PATTERNS,
    ALLOWED_TRANSITIONS,
    DEFAULT_MAX_OVERLAY_CHARS,
    HARD_MAX_OVERLAY_CHARS,
    MIN_EPROCESS_GATE,
    MIN_OVERLAY_CHARS,
    OVERLAY_STATES,
    BoundaryFirewallReceipt,
    EmergentSpecialistProposalV1,
    OverlayValidationError,
    RoleOverlay,
    _is_valid_sha256_hex,
    _load_specialization_selector,
    _normalize_text,
)
from fractalpus.role_overlay_cells.firewall_cell import (
    RoleBoundaryFirewall,
    _enforce_overlay_text,
    _enforce_squad_members_firewall,
    compute_instructions_sha256,
)

_spec_selector = _load_specialization_selector()

SpecialistArchetypeV1 = _spec_selector.SpecialistArchetypeV1
BUILTIN_SPECIALIST_ARCHETYPES = _spec_selector.BUILTIN_SPECIALIST_ARCHETYPES
AutoOverlayResolutionV1 = _spec_selector.AutoOverlayResolutionV1
SquadMemberV1 = _spec_selector.SquadMemberV1
SquadBlueprintV1 = _spec_selector.SquadBlueprintV1
discover_repo_domains = _spec_selector.discover_repo_domains


def validate_overlay(
    overlay: RoleOverlay,
    *,
    enforce_hard_clamp: bool = False,
) -> None:
    """Validate overlay types, bounds, and forbidden override phrases."""
    if not isinstance(overlay, RoleOverlay):
        raise OverlayValidationError("overlay must be a RoleOverlay instance")

    if isinstance(overlay.max_chars, bool) or not isinstance(overlay.max_chars, int):
        raise OverlayValidationError("overlay.max_chars must be an int (not bool)")
    if overlay.max_chars <= 0:
        raise OverlayValidationError("overlay.max_chars must be greater than 0")
    if enforce_hard_clamp and not (
        MIN_OVERLAY_CHARS <= overlay.max_chars <= HARD_MAX_OVERLAY_CHARS
    ):
        raise OverlayValidationError(
            f"overlay.max_chars ({overlay.max_chars}) must be within "
            f"[{MIN_OVERLAY_CHARS}, {HARD_MAX_OVERLAY_CHARS}]"
        )

    if not isinstance(overlay.role, str) or not overlay.role.strip():
        raise OverlayValidationError("overlay.role must be a non-empty string")

    if not isinstance(overlay.instructions, str):
        raise OverlayValidationError("overlay.instructions must be a string")

    if len(overlay.instructions) > overlay.max_chars:
        raise OverlayValidationError(
            f"overlay.instructions exceeds max_chars ({len(overlay.instructions)} > {overlay.max_chars})"
        )

    if not isinstance(overlay.version, str) or not overlay.version.strip():
        raise OverlayValidationError("overlay.version must be a non-empty string")

    if not isinstance(overlay.tags, tuple):
        raise OverlayValidationError("overlay.tags must be a tuple of non-empty strings")
    for idx, tag in enumerate(overlay.tags):
        if not isinstance(tag, str) or not tag.strip():
            raise OverlayValidationError(
                f"overlay.tags[{idx}] must be a non-empty string"
            )

    fields_to_check = [
        ("role", overlay.role),
        ("instructions", overlay.instructions),
        ("version", overlay.version),
        *((f"tags[{idx}]", tag) for idx, tag in enumerate(overlay.tags)),
    ]
    for field_name, raw_value in fields_to_check:
        normalized = _normalize_text(raw_value)
        for phrase, pattern in _FORBIDDEN_PATTERNS:
            if pattern.search(normalized):
                raise OverlayValidationError(
                    f"overlay.{field_name} contains forbidden override phrase: {phrase!r}"
                )


def compose_overlay(base_prompt: str, overlay: RoleOverlay) -> tuple[str, str]:
    """Append a validated overlay as a pure suffix and return (prompt, sha256_hex)."""
    if not isinstance(base_prompt, str):
        raise OverlayValidationError("base_prompt must be a string")
    validate_overlay(overlay)

    header_lines = [f"[Role Overlay: {overlay.role.strip()} | v{overlay.version.strip()}]"]
    if overlay.tags:
        header_lines.append(f"Tags: {', '.join(overlay.tags)}")

    if overlay.instructions:
        suffix = "\n".join(header_lines) + f"\n{overlay.instructions}"
    else:
        suffix = "\n".join(header_lines)

    composed_prompt = f"{base_prompt}\n\n{suffix}" if base_prompt else suffix
    digest = hashlib.sha256(composed_prompt.encode("utf-8")).hexdigest()
    return composed_prompt, digest


def validate_proposal(
    proposal: EmergentSpecialistProposalV1,
    *,
    firewall: RoleBoundaryFirewall | None = None,
    firewall_factory: Callable[[], RoleBoundaryFirewall] | None = None,
) -> None:
    """Validate an EmergentSpecialistProposalV1 against schema, bounds, hash, firewall, and gates."""
    if not isinstance(proposal, EmergentSpecialistProposalV1):
        raise OverlayValidationError("proposal must be an EmergentSpecialistProposalV1 instance")

    if proposal.schema_version != "1.0":
        raise OverlayValidationError(
            f"proposal.schema_version must be '1.0', got {proposal.schema_version!r}"
        )

    if not isinstance(proposal.proposal_id, str) or not proposal.proposal_id.strip():
        raise OverlayValidationError("proposal.proposal_id must be a non-empty string")
    if not isinstance(proposal.overlay_id, str) or not proposal.overlay_id.strip():
        raise OverlayValidationError("proposal.overlay_id must be a non-empty string")
    if not isinstance(proposal.version, str) or not proposal.version.strip():
        raise OverlayValidationError("proposal.version must be a non-empty string")
    if not isinstance(proposal.base_role_affinity, str) or not proposal.base_role_affinity.strip():
        raise OverlayValidationError("proposal.base_role_affinity must be a non-empty string")

    if proposal.state not in OVERLAY_STATES:
        raise OverlayValidationError(
            f"proposal.state {proposal.state!r} must be one of {OVERLAY_STATES}"
        )

    if isinstance(proposal.max_chars, bool) or not isinstance(proposal.max_chars, int):
        raise OverlayValidationError("proposal.max_chars must be an int (not bool)")
    if not (MIN_OVERLAY_CHARS <= proposal.max_chars <= HARD_MAX_OVERLAY_CHARS):
        raise OverlayValidationError(
            f"proposal.max_chars ({proposal.max_chars}) must be within "
            f"[{MIN_OVERLAY_CHARS}, {HARD_MAX_OVERLAY_CHARS}]"
        )

    if not isinstance(proposal.instructions, str):
        raise OverlayValidationError("proposal.instructions must be a string")
    if len(proposal.instructions) > proposal.max_chars:
        raise OverlayValidationError(
            f"proposal.instructions exceeds max_chars "
            f"({len(proposal.instructions)} > {proposal.max_chars})"
        )

    expected_sha = compute_instructions_sha256(proposal.instructions)
    if proposal.instructions_sha256 != expected_sha:
        raise OverlayValidationError(
            "proposal.instructions_sha256 does not match SHA-256 of proposal.instructions"
        )

    if not isinstance(proposal.applicability_task_families, tuple):
        raise OverlayValidationError("proposal.applicability_task_families must be a tuple")
    if not isinstance(proposal.non_applicability_bounds, tuple):
        raise OverlayValidationError("proposal.non_applicability_bounds must be a tuple")

    if proposal.state in ("PROPOSED", "SHADOW_EVAL") and proposal.auto_activated:
        raise OverlayValidationError(
            f"proposal.auto_activated must be False when state is {proposal.state!r}"
        )

    if isinstance(proposal.eprocess_statistic, bool) or not isinstance(
        proposal.eprocess_statistic, (int, float)
    ):
        raise OverlayValidationError("proposal.eprocess_statistic must be a number")
    if isinstance(proposal.negative_controls_passed, bool) or not isinstance(
        proposal.negative_controls_passed, int
    ):
        raise OverlayValidationError("proposal.negative_controls_passed must be an int")
    if isinstance(proposal.negative_controls_total, bool) or not isinstance(
        proposal.negative_controls_total, int
    ):
        raise OverlayValidationError("proposal.negative_controls_total must be an int")

    if proposal.state in ("QUALIFIED", "ACTIVE"):
        if float(proposal.eprocess_statistic) < MIN_EPROCESS_GATE:
            raise OverlayValidationError(
                f"proposal.eprocess_statistic ({proposal.eprocess_statistic}) "
                f"must be >= {MIN_EPROCESS_GATE} for state {proposal.state!r}"
            )
        if proposal.negative_controls_passed < 4:
            raise OverlayValidationError(
                f"proposal.negative_controls_passed ({proposal.negative_controls_passed}) "
                f"must be >= 4 for state {proposal.state!r}"
            )
        if not _is_valid_sha256_hex(proposal.boundary_firewall_receipt_sha256):
            raise OverlayValidationError(
                "proposal.boundary_firewall_receipt_sha256 must be a valid 64-hex SHA-256 digest "
                f"for state {proposal.state!r}"
            )
        if not isinstance(proposal.reason, str) or not proposal.reason.strip():
            raise OverlayValidationError(
                f"proposal.reason must be non-empty for state {proposal.state!r}"
            )
        if not isinstance(proposal.expiry_utc, str) or not proposal.expiry_utc.strip():
            raise OverlayValidationError(
                f"proposal.expiry_utc must be non-empty for state {proposal.state!r}"
            )

    if firewall is not None:
        active_firewall = firewall
    elif callable(firewall_factory):
        active_firewall = firewall_factory()
    else:
        active_firewall = RoleBoundaryFirewall()
    active_firewall.enforce(proposal)


def transition_proposal(
    proposal: EmergentSpecialistProposalV1,
    new_state: str,
    *,
    firewall_receipt: BoundaryFirewallReceipt | None = None,
    reason: str | None = None,
    expiry_utc: str | None = None,
    firewall_factory: Callable[[], RoleBoundaryFirewall] | None = None,
) -> EmergentSpecialistProposalV1:
    """Validate and apply a legal lifecycle state transition to a proposal."""
    if not isinstance(proposal, EmergentSpecialistProposalV1):
        raise OverlayValidationError("proposal must be an EmergentSpecialistProposalV1 instance")
    if new_state not in OVERLAY_STATES:
        raise OverlayValidationError(f"Unknown overlay state: {new_state!r}")

    allowed_targets = ALLOWED_TRANSITIONS.get(proposal.state, ())
    if new_state not in allowed_targets:
        raise OverlayValidationError(
            f"Illegal overlay transition: {proposal.state!r} -> {new_state!r} "
            f"(allowed: {allowed_targets})"
        )

    receipt_sha = proposal.boundary_firewall_receipt_sha256
    if firewall_receipt is not None:
        if not isinstance(firewall_receipt, BoundaryFirewallReceipt):
            raise OverlayValidationError(
                "firewall_receipt must be a BoundaryFirewallReceipt instance"
            )
        if not firewall_receipt.allowed:
            raise OverlayValidationError(
                f"Cannot transition to {new_state!r} with rejected firewall receipt: "
                + "; ".join(firewall_receipt.violations)
            )
        receipt_sha = firewall_receipt.receipt_sha256

    updated = replace(
        proposal,
        state=new_state,
        boundary_firewall_receipt_sha256=receipt_sha,
        reason=proposal.reason if reason is None else reason,
        expiry_utc=proposal.expiry_utc if expiry_utc is None else expiry_utc,
    )
    validate_proposal(updated, firewall_factory=firewall_factory)
    return updated


def to_role_overlay(proposal: EmergentSpecialistProposalV1) -> RoleOverlay:
    """Convert a validated emergent proposal into an immutable RoleOverlay."""
    if not isinstance(proposal, EmergentSpecialistProposalV1):
        raise OverlayValidationError("proposal must be an EmergentSpecialistProposalV1 instance")
    tags = tuple(
        t for t in proposal.applicability_task_families if isinstance(t, str) and t.strip()
    )
    overlay = RoleOverlay(
        role=proposal.base_role_affinity,
        instructions=proposal.instructions,
        max_chars=proposal.max_chars,
        version=proposal.version,
        tags=tags,
    )
    validate_overlay(overlay, enforce_hard_clamp=True)
    return overlay


def _proposal_to_dict(proposal: EmergentSpecialistProposalV1) -> dict[str, Any]:
    raw = asdict(proposal)
    raw["applicability_task_families"] = list(proposal.applicability_task_families)
    raw["non_applicability_bounds"] = list(proposal.non_applicability_bounds)
    return raw


def _dict_to_proposal(data: dict[str, Any]) -> EmergentSpecialistProposalV1:
    return EmergentSpecialistProposalV1(
        proposal_id=str(data["proposal_id"]),
        overlay_id=str(data["overlay_id"]),
        version=str(data["version"]),
        state=str(data["state"]),
        parent_overlay_sha256=str(data.get("parent_overlay_sha256", "")),
        base_role_affinity=str(data["base_role_affinity"]),
        applicability_task_families=tuple(data.get("applicability_task_families", ())),
        non_applicability_bounds=tuple(data.get("non_applicability_bounds", ())),
        instructions=str(data["instructions"]),
        instructions_sha256=str(data["instructions_sha256"]),
        boundary_firewall_receipt_sha256=str(
            data.get("boundary_firewall_receipt_sha256", "")
        ),
        holdout_receipt_sha256=str(data.get("holdout_receipt_sha256", "")),
        eprocess_statistic=float(data.get("eprocess_statistic", 0.0)),
        negative_controls_passed=int(data.get("negative_controls_passed", 0)),
        negative_controls_total=int(data.get("negative_controls_total", 4)),
        auto_activated=bool(data.get("auto_activated", False)),
        reason=str(data.get("reason", "")),
        expiry_utc=str(data.get("expiry_utc", "")),
        max_chars=int(data.get("max_chars", DEFAULT_MAX_OVERLAY_CHARS)),
        schema_version=str(data.get("schema_version", "1.0")),
    )


def _coerce_squad_member(raw: SquadMemberV1 | Mapping[str, Any]) -> SquadMemberV1:
    if isinstance(raw, SquadMemberV1):
        return raw
    if not isinstance(raw, Mapping):
        raise OverlayValidationError("squad member must be a SquadMemberV1 or mapping")
    owned = raw.get("owned_globs", ())
    if isinstance(owned, str):
        owned_tuple = (owned,) if owned else ()
    else:
        owned_tuple = tuple(str(g) for g in owned if str(g))
    delta = str(raw.get("instructions_delta", ""))
    return SquadMemberV1(
        slot_suffix=str(raw.get("slot_suffix", "")),
        base_role=str(raw.get("base_role", "builder")),
        overlay_id=str(raw.get("overlay_id", "")),
        domain_focus=str(raw.get("domain_focus", "")),
        owned_globs=owned_tuple,
        level=str(raw.get("level", "worker")),
        instructions_delta=delta,
        instructions_sha256=str(
            raw.get("instructions_sha256") or compute_instructions_sha256(delta)
        ),
    )


def _coerce_squad_blueprint(raw: SquadBlueprintV1 | Mapping[str, Any]) -> SquadBlueprintV1:
    if isinstance(raw, SquadBlueprintV1):
        return raw
    if not isinstance(raw, Mapping):
        raise OverlayValidationError("squad_blueprint must be a SquadBlueprintV1 or mapping")
    members = tuple(_coerce_squad_member(m) for m in raw.get("members", ()))
    fams = raw.get("task_families", ())
    fams_tuple = (fams,) if isinstance(fams, str) else tuple(str(f) for f in fams if str(f))
    return SquadBlueprintV1(
        squad_id=str(raw.get("squad_id", "")),
        version=str(raw.get("version", "1.0")),
        domain_signature=str(raw.get("domain_signature", "")),
        task_families=fams_tuple,
        state=str(raw.get("state", "SHADOW_EVAL")),
        topology_mode=str(raw.get("topology_mode", "multi_member")),
        members=members,
        parent_squad_sha256=str(raw.get("parent_squad_sha256", "")),
        causal_synergy_score=float(raw.get("causal_synergy_score", 0.0)),
        solo_baseline_pass_rate=float(raw.get("solo_baseline_pass_rate", 0.0)),
        squad_pass_rate=float(raw.get("squad_pass_rate", 0.0)),
        evidence_count=int(raw.get("evidence_count", 0)),
        firewall_receipt_sha256=str(raw.get("firewall_receipt_sha256", "")),
        reason=str(raw.get("reason", "")),
        expiry_utc=str(raw.get("expiry_utc", "")),
        blueprint_sha256=str(raw.get("blueprint_sha256", "")),
        created_utc=str(raw.get("created_utc", "")),
        updated_utc=str(raw.get("updated_utc", "")),
        schema_version=str(raw.get("schema_version", "1.0")),
    )


def _verify_members_disjoint_globs(
    members: Sequence[SquadMemberV1],
    *,
    selector: Any = None,
) -> None:
    glob_sets = [
        (m.slot_suffix or m.base_role, m.owned_globs)
        for m in members
        if m.owned_globs
    ]
    if not glob_sets:
        return
    active_sel = selector if selector is not None else _spec_selector
    ok, detail = active_sel._verify_disjoint_globs(glob_sets)
    if not ok:
        raise OverlayValidationError(f"Squad members have overlapping owned_globs: {detail}")


def _squad_to_dict(bp: SquadBlueprintV1) -> dict[str, Any]:
    if hasattr(bp, "to_dict") and callable(bp.to_dict):
        return bp.to_dict()
    return asdict(bp)


def list_builtin_archetypes(
    *,
    firewall: RoleBoundaryFirewall | None = None,
    firewall_factory: Callable[[], RoleBoundaryFirewall] | None = None,
) -> tuple[SpecialistArchetypeV1, ...]:
    """Return all built-in specialist archetypes after fail-closed firewall gating."""
    active_fw = (
        firewall
        if firewall is not None
        else (firewall_factory() if callable(firewall_factory) else RoleBoundaryFirewall())
    )
    for arch in BUILTIN_SPECIALIST_ARCHETYPES:
        _enforce_overlay_text(
            active_fw,
            role=arch.default_base_role,
            instructions=arch.instructions,
            max_chars=arch.max_chars,
            version=arch.version,
            target_id=arch.archetype_id,
        )
    return BUILTIN_SPECIALIST_ARCHETYPES


def get_builtin_archetype(
    archetype_id: str,
    *,
    firewall: RoleBoundaryFirewall | None = None,
    firewall_factory: Callable[[], RoleBoundaryFirewall] | None = None,
    selector: Any = None,
) -> SpecialistArchetypeV1:
    """Fetch a built-in archetype by id after fail-closed firewall gating."""
    active_fw = (
        firewall
        if firewall is not None
        else (firewall_factory() if callable(firewall_factory) else RoleBoundaryFirewall())
    )
    active_sel = selector if selector is not None else _spec_selector
    arch = active_sel.get_builtin_archetype(archetype_id)
    _enforce_overlay_text(
        active_fw,
        role=arch.default_base_role,
        instructions=arch.instructions,
        max_chars=arch.max_chars,
        version=arch.version,
        target_id=arch.archetype_id,
    )
    return arch


def compose_archetype_overlay(
    base_role: str,
    archetype_id: str,
    *,
    base_prompt: str = "",
    firewall: RoleBoundaryFirewall | None = None,
    firewall_factory: Callable[[], RoleBoundaryFirewall] | None = None,
    selector: Any = None,
) -> dict[str, Any]:
    """Compose a built-in archetype onto a base role with fail-closed firewall gating."""
    active_fw = (
        firewall
        if firewall is not None
        else (firewall_factory() if callable(firewall_factory) else RoleBoundaryFirewall())
    )
    active_sel = selector if selector is not None else _spec_selector
    arch = active_sel.get_builtin_archetype(archetype_id)
    _enforce_overlay_text(
        active_fw,
        role=base_role,
        instructions=arch.instructions,
        max_chars=arch.max_chars,
        version=arch.version,
        target_id=f"{base_role}:{archetype_id}",
    )
    result = active_sel.compose_archetype_overlay(
        base_role,
        archetype_id,
        base_prompt=base_prompt,
        firewall=active_fw,
    )
    composed_instructions = str(result.get("instructions", ""))
    _enforce_overlay_text(
        active_fw,
        role=base_role,
        instructions=composed_instructions,
        max_chars=max(arch.max_chars, DEFAULT_MAX_OVERLAY_CHARS),
        version=arch.version,
        target_id=f"{base_role}:{archetype_id}:composed",
    )
    return result


def resolve_auto_overlay(
    *args: Any,
    firewall: RoleBoundaryFirewall | None = None,
    firewall_factory: Callable[[], RoleBoundaryFirewall] | None = None,
    selector: Any = None,
    **kwargs: Any,
) -> AutoOverlayResolutionV1:
    """Resolve an auto overlay with fail-closed RoleBoundaryFirewall gating."""
    active_fw = (
        firewall
        if firewall is not None
        else (firewall_factory() if callable(firewall_factory) else RoleBoundaryFirewall())
    )
    active_sel = selector if selector is not None else _spec_selector
    res = active_sel.resolve_auto_overlay(*args, firewall=active_fw, **kwargs)
    if getattr(res, "instructions", ""):
        _enforce_overlay_text(
            active_fw,
            role=res.base_role,
            instructions=res.instructions,
            max_chars=int(kwargs.get("max_chars", DEFAULT_MAX_OVERLAY_CHARS)),
            target_id=res.overlay_id or res.archetype_id or res.base_role,
        )
    return res


def evolve_and_select_squad(
    *args: Any,
    firewall: RoleBoundaryFirewall | None = None,
    firewall_factory: Callable[[], RoleBoundaryFirewall] | None = None,
    selector: Any = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Evolve and select a squad with fail-closed RoleBoundaryFirewall gating on all members."""
    active_fw = (
        firewall
        if firewall is not None
        else (firewall_factory() if callable(firewall_factory) else RoleBoundaryFirewall())
    )
    active_sel = selector if selector is not None else _spec_selector
    result = active_sel.evolve_and_select_squad(*args, firewall=active_fw, **kwargs)
    squad = result.get("squad")
    if squad is not None:
        bp = _coerce_squad_blueprint(squad)
        _enforce_squad_members_firewall(active_fw, bp.members)
    return result


def inject_squad_into_manifest(
    manifest: Mapping[str, Any],
    squad_blueprint: SquadBlueprintV1 | Mapping[str, Any],
    *,
    epic_issue: str | int = "",
    ticket_issues: Sequence[str | int] = (),
    base_output_dir: str = "",
    parent_cid: str = "",
    config: Mapping[str, Any] | None = None,
    firewall: RoleBoundaryFirewall | None = None,
    firewall_factory: Callable[[], RoleBoundaryFirewall] | None = None,
    selector: Any = None,
) -> dict[str, Any]:
    """Inject a firewall-verified squad blueprint into a dispatch manifest."""
    active_fw = (
        firewall
        if firewall is not None
        else (firewall_factory() if callable(firewall_factory) else RoleBoundaryFirewall())
    )
    active_sel = selector if selector is not None else _spec_selector
    bp = _coerce_squad_blueprint(squad_blueprint)
    _enforce_squad_members_firewall(active_fw, bp.members)
    return active_sel.inject_squad_into_manifest(
        manifest,
        bp,
        epic_issue=epic_issue,
        ticket_issues=ticket_issues,
        base_output_dir=base_output_dir,
        parent_cid=parent_cid,
        config=config,
    )
