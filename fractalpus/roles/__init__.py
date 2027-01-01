"""Repo-local role registry, boundary firewall, and 3-stage surgical selector."""
from __future__ import annotations

from .registry import (
    HARD_MAX_ROLE_CHARS,
    VALID_ROLE_STATES,
    RoleBoundaryFirewall,
    RoleSpecV1,
    discover_roles,
    load_role_spec,
    parse_role_markdown,
    render_role_markdown,
    validate_role_boundary,
)
from .selector import (
    S1_ABSTENTION_THRESHOLD,
    RoleSelectionResult,
    select_role,
)

__all__ = [
    "HARD_MAX_ROLE_CHARS",
    "S1_ABSTENTION_THRESHOLD",
    "VALID_ROLE_STATES",
    "RoleBoundaryFirewall",
    "RoleSelectionResult",
    "RoleSpecV1",
    "discover_roles",
    "load_role_spec",
    "parse_role_markdown",
    "render_role_markdown",
    "select_role",
    "validate_role_boundary",
]
