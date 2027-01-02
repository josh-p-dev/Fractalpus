"""Deterministic role overlay facade delegating to fractalpus.role_overlay_cells."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.role_overlay_cells import (
    _ROLES_DIR,
    ALLOWED_TRANSITIONS,
    BUILTIN_SPECIALIST_ARCHETYPES,
    DEFAULT_MAX_OVERLAY_CHARS,
    HARD_MAX_OVERLAY_CHARS,
    MAX_ACTIVE_EMERGENT_OVERLAYS,
    MIN_EPROCESS_GATE,
    MIN_OVERLAY_CHARS,
    OVERLAY_STATES,
    AutoOverlayResolutionV1,
    BoundaryFirewallReceipt,
    EmergentSpecialistProposalV1,
    OverlayValidationError,
    RoleOverlay,
    SpecialistArchetypeV1,
    SquadBlueprintV1,
    SquadMemberV1,
    TaskClusterSignalV1,
    _load_default_banned_models,
    _spec_selector,
    atomic_write_json,
    compose_overlay,
    compute_instructions_sha256,
    discover_repo_domains,
    file_lock,
    locked_append_jsonl,
    locked_read_jsonl,
    sha256_canonical,
    sha256_file,
    to_role_overlay,
    validate_overlay,
)
from fractalpus.role_overlay_cells import (
    OverlayLifecycleController as _OverlayLifecycleControllerImpl,
)
from fractalpus.role_overlay_cells import OverlayRegistry as _OverlayRegistryImpl
from fractalpus.role_overlay_cells import (
    RoleBoundaryFirewall as _RoleBoundaryFirewallImpl,
)
from fractalpus.role_overlay_cells import (
    SquadLifecycleController as _SquadLifecycleControllerImpl,
)
from fractalpus.role_overlay_cells import _role_violation as _role_violation_impl
from fractalpus.role_overlay_cells import (
    _verify_members_disjoint_globs as _verify_members_disjoint_globs_impl,
)
from fractalpus.role_overlay_cells import (
    cluster_recurring_tasks as _cluster_recurring_tasks_impl,
)
from fractalpus.role_overlay_cells import (
    compose_archetype_overlay as _compose_archetype_overlay_impl,
)
from fractalpus.role_overlay_cells import discover_roles as _discover_roles_impl
from fractalpus.role_overlay_cells import discover_roles_set as _discover_roles_set_impl
from fractalpus.role_overlay_cells import (
    evolve_and_select_squad as _evolve_and_select_squad_impl,
)
from fractalpus.role_overlay_cells import (
    get_builtin_archetype as _get_builtin_archetype_impl,
)
from fractalpus.role_overlay_cells import (
    inject_squad_into_manifest as _inject_squad_into_manifest_impl,
)
from fractalpus.role_overlay_cells import (
    list_builtin_archetypes as _list_builtin_archetypes_impl,
)
from fractalpus.role_overlay_cells import (
    resolve_auto_overlay as _resolve_auto_overlay_impl,
)
from fractalpus.role_overlay_cells import (
    synthesize_candidate_overlay as _synthesize_candidate_overlay_impl,
)
from fractalpus.role_overlay_cells import (
    transition_proposal as _transition_proposal_impl,
)
from fractalpus.role_overlay_cells import validate_proposal as _validate_proposal_impl


def discover_roles(roles_dir: str | Path | None = None) -> tuple[str, ...]:
    """Dynamically discover valid role identifiers from ``pcp/roles/*.md``."""
    return _discover_roles_impl(roles_dir if roles_dir is not None else _ROLES_DIR)


def discover_roles_set(roles_dir: str | Path | None = None) -> frozenset[str]:
    """Return discovered role identifiers as a ``frozenset[str]``."""
    return _discover_roles_set_impl(roles_dir if roles_dir is not None else _ROLES_DIR)


def __getattr__(name: str) -> Any:
    """Dynamically compute legacy ``_CORE_ROLES`` / ``_CORE_ROLES_SET`` exports."""
    if name == "_CORE_ROLES":
        return discover_roles()
    if name == "_CORE_ROLES_SET":
        return discover_roles_set()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _role_violation(role_value: Any) -> str | None:
    return _role_violation_impl(role_value, roles_set_fn=discover_roles_set)


class RoleBoundaryFirewall(_RoleBoundaryFirewallImpl):
    """Facade wrapper binding monkeypatchable role/model lookup hooks."""

    def __init__(
        self,
        banned_models: tuple[str, ...] | list[str] | set[str] | frozenset[str] | None = None,
        allowed_edit_globs: tuple[str, ...] | list[str] | set[str] | frozenset[str] | None = None,
    ) -> None:
        super().__init__(
            banned_models=banned_models,
            allowed_edit_globs=allowed_edit_globs,
            roles_set_fn=discover_roles_set,
            banned_models_fn=_load_default_banned_models,
        )


def validate_proposal(
    proposal: EmergentSpecialistProposalV1,
    *,
    firewall: RoleBoundaryFirewall | None = None,
) -> None:
    return _validate_proposal_impl(
        proposal, firewall=firewall, firewall_factory=RoleBoundaryFirewall
    )


def transition_proposal(
    proposal: EmergentSpecialistProposalV1,
    new_state: str,
    *,
    firewall_receipt: BoundaryFirewallReceipt | None = None,
    reason: str | None = None,
    expiry_utc: str | None = None,
) -> EmergentSpecialistProposalV1:
    return _transition_proposal_impl(
        proposal,
        new_state,
        firewall_receipt=firewall_receipt,
        reason=reason,
        expiry_utc=expiry_utc,
        firewall_factory=RoleBoundaryFirewall,
    )


class OverlayRegistry(_OverlayRegistryImpl):
    """Facade wrapper binding monkeypatchable ``discover_roles`` hook."""

    def __init__(self, registry_path: str | Path) -> None:
        super().__init__(registry_path, roles_fn=discover_roles)


def cluster_recurring_tasks(
    outcomes_or_path: str | Path | Sequence[Any],
    *,
    min_cluster_size: int = 3,
    max_pass_rate_threshold: float = 0.95,
    existing_overlays: Sequence[Any] = (),
) -> list[TaskClusterSignalV1]:
    return _cluster_recurring_tasks_impl(
        outcomes_or_path,
        min_cluster_size=min_cluster_size,
        max_pass_rate_threshold=max_pass_rate_threshold,
        existing_overlays=existing_overlays,
        roles_set_fn=discover_roles_set,
    )


def synthesize_candidate_overlay(
    cluster: TaskClusterSignalV1,
    *,
    version: str = "1.0",
    max_chars: int = DEFAULT_MAX_OVERLAY_CHARS,
    expiry_days: int = 90,
    firewall: RoleBoundaryFirewall | None = None,
    parent_overlay_sha256: str = "",
) -> EmergentSpecialistProposalV1:
    return _synthesize_candidate_overlay_impl(
        cluster,
        version=version,
        max_chars=max_chars,
        expiry_days=expiry_days,
        firewall=firewall,
        firewall_factory=RoleBoundaryFirewall,
        parent_overlay_sha256=parent_overlay_sha256,
    )


class OverlayLifecycleController(_OverlayLifecycleControllerImpl):
    """Facade wrapper binding facade ``RoleBoundaryFirewall`` and ``OverlayRegistry``."""

    def __init__(
        self,
        registry_path: str | Path,
        *,
        firewall: RoleBoundaryFirewall | None = None,
        negative_ledger_path: str | Path | None = None,
        overlays_jsonl_path: str | Path | None = None,
    ) -> None:
        super().__init__(
            registry_path,
            firewall=firewall if firewall is not None else RoleBoundaryFirewall(),
            negative_ledger_path=negative_ledger_path,
            overlays_jsonl_path=overlays_jsonl_path,
        )
        self.registry = OverlayRegistry(registry_path)


def _verify_members_disjoint_globs(members: Sequence[SquadMemberV1]) -> None:
    return _verify_members_disjoint_globs_impl(members, selector=_spec_selector)


def list_builtin_archetypes(
    *,
    firewall: RoleBoundaryFirewall | None = None,
) -> tuple[SpecialistArchetypeV1, ...]:
    return _list_builtin_archetypes_impl(
        firewall=firewall, firewall_factory=RoleBoundaryFirewall
    )


def get_builtin_archetype(
    archetype_id: str,
    *,
    firewall: RoleBoundaryFirewall | None = None,
) -> SpecialistArchetypeV1:
    return _get_builtin_archetype_impl(
        archetype_id, firewall=firewall, firewall_factory=RoleBoundaryFirewall, selector=_spec_selector
    )


def compose_archetype_overlay(
    base_role: str,
    archetype_id: str,
    *,
    base_prompt: str = "",
    firewall: RoleBoundaryFirewall | None = None,
) -> dict[str, Any]:
    return _compose_archetype_overlay_impl(
        base_role,
        archetype_id,
        base_prompt=base_prompt,
        firewall=firewall,
        firewall_factory=RoleBoundaryFirewall,
        selector=_spec_selector,
    )


def resolve_auto_overlay(
    *args: Any,
    firewall: RoleBoundaryFirewall | None = None,
    **kwargs: Any,
) -> AutoOverlayResolutionV1:
    return _resolve_auto_overlay_impl(
        *args,
        firewall=firewall,
        firewall_factory=RoleBoundaryFirewall,
        selector=_spec_selector,
        **kwargs,
    )


def evolve_and_select_squad(
    *args: Any,
    firewall: RoleBoundaryFirewall | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    return _evolve_and_select_squad_impl(
        *args,
        firewall=firewall,
        firewall_factory=RoleBoundaryFirewall,
        selector=_spec_selector,
        **kwargs,
    )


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
) -> dict[str, Any]:
    return _inject_squad_into_manifest_impl(
        manifest,
        squad_blueprint,
        epic_issue=epic_issue,
        ticket_issues=ticket_issues,
        base_output_dir=base_output_dir,
        parent_cid=parent_cid,
        config=config,
        firewall=firewall,
        firewall_factory=RoleBoundaryFirewall,
        selector=_spec_selector,
    )


class SquadLifecycleController(_SquadLifecycleControllerImpl):
    """Facade wrapper binding facade ``RoleBoundaryFirewall``."""

    def __init__(
        self,
        store_dir: str | Path,
        *,
        firewall: RoleBoundaryFirewall | None = None,
        negative_ledger_path: str | Path | None = None,
    ) -> None:
        super().__init__(
            store_dir,
            firewall=firewall if firewall is not None else RoleBoundaryFirewall(),
            negative_ledger_path=negative_ledger_path,
        )


__all__ = [
    "ALLOWED_TRANSITIONS",
    "BUILTIN_SPECIALIST_ARCHETYPES",
    "DEFAULT_MAX_OVERLAY_CHARS",
    "HARD_MAX_OVERLAY_CHARS",
    "MAX_ACTIVE_EMERGENT_OVERLAYS",
    "MIN_EPROCESS_GATE",
    "MIN_OVERLAY_CHARS",
    "OVERLAY_STATES",
    "AutoOverlayResolutionV1",
    "BoundaryFirewallReceipt",
    "EmergentSpecialistProposalV1",
    "OverlayLifecycleController",
    "OverlayRegistry",
    "OverlayValidationError",
    "RoleBoundaryFirewall",
    "RoleOverlay",
    "SpecialistArchetypeV1",
    "SquadBlueprintV1",
    "SquadLifecycleController",
    "SquadMemberV1",
    "TaskClusterSignalV1",
    "atomic_write_json",
    "cluster_recurring_tasks",
    "compose_archetype_overlay",
    "compose_overlay",
    "compute_instructions_sha256",
    "discover_repo_domains",
    "discover_roles",
    "discover_roles_set",
    "evolve_and_select_squad",
    "file_lock",
    "get_builtin_archetype",
    "inject_squad_into_manifest",
    "list_builtin_archetypes",
    "locked_append_jsonl",
    "locked_read_jsonl",
    "resolve_auto_overlay",
    "sha256_canonical",
    "sha256_file",
    "synthesize_candidate_overlay",
    "to_role_overlay",
    "transition_proposal",
    "validate_overlay",
    "validate_proposal",
]
