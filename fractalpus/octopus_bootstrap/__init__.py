"""Day-0 autonomous repository awakening bootstrap for Fractalpus Octopus."""

from __future__ import annotations

from fractalpus.octopus_bootstrap.day0 import (
    MANAGED_EXCLUDE_END,
    MANAGED_EXCLUDE_START,
    RUNTIME_GIT_EXCLUDE_ENTRIES,
    Day0AwakeningResult,
    awaken_repo_day0,
    ensure_ops_git_excluded,
    resolve_git_common_dir,
)

__all__ = [
    "Day0AwakeningResult",
    "MANAGED_EXCLUDE_END",
    "MANAGED_EXCLUDE_START",
    "RUNTIME_GIT_EXCLUDE_ENTRIES",
    "awaken_repo_day0",
    "ensure_ops_git_excluded",
    "resolve_git_common_dir",
]
