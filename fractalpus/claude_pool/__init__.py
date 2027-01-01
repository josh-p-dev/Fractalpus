"""Disjoint, headless Claude missions."""

from .dispatcher import (
    ClaudeMissionSpec,
    claude_pool_explain,
    claude_pool_status,
    compile_auto_scars,
    parse_claude_audit_report,
    run_claude_pool,
    validate_disjoint_missions,
)

__all__ = [
    "ClaudeMissionSpec",
    "claude_pool_explain",
    "claude_pool_status",
    "compile_auto_scars",
    "parse_claude_audit_report",
    "run_claude_pool",
    "validate_disjoint_missions",
]
