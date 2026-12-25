"""Deterministic, dark-mode, privacy-safe living architecture & Pareto SVG showcase generator."""

from fractalpus.svg_showcase.generator import (
    ArchitectureModel,
    OrganInfo,
    PrivacyAuditResult,
    PrivacyViolationError,
    ReleasePoint,
    TierGroup,
    compute_pareto_frontier,
    load_release_pareto_metrics,
    render_architecture_svg,
    render_pareto_svg,
    scan_repo_architecture,
    verify_svg_privacy_and_xml,
)

__all__ = [
    "ArchitectureModel",
    "OrganInfo",
    "PrivacyAuditResult",
    "PrivacyViolationError",
    "ReleasePoint",
    "TierGroup",
    "compute_pareto_frontier",
    "load_release_pareto_metrics",
    "render_architecture_svg",
    "render_pareto_svg",
    "scan_repo_architecture",
    "verify_svg_privacy_and_xml",
]
