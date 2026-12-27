"""Universal <3s Stack-Aware Auto-Profiler for Fractalpus.

Provides a pure-stdlib, self-registering cellular adapter registry and
single-pass repository profiler that synthesizes stack detections,
build/test/verify commands, disjoint risk globs, recommended specialists,
Amdahl monolith hotspots, onboarding readiness hints, and brownfield
rule-bloat signals. Initialized sessions record registry dispatch and consumed
recommendations in the repository ledger. Uninitialized previews stay read-only.
"""

from __future__ import annotations

from fractalpus.stack_profiler.adapters import (
    RepoSnapshot,
    StackAdapter,
    StackDetection,
    detect_registered_stacks,
    discover_adapters,
    get_registered_adapters,
    register_stack_adapter,
    unregister_stack_adapter,
)
from fractalpus.stack_profiler.detector import (
    DEFAULT_SKIP_DIRS,
    MCP_SERVER_HINT,
    StackProfileReport,
    build_repo_snapshot,
    profile_repo,
)

__all__ = [
    "DEFAULT_SKIP_DIRS",
    "MCP_SERVER_HINT",
    "RepoSnapshot",
    "StackAdapter",
    "StackDetection",
    "StackProfileReport",
    "build_repo_snapshot",
    "detect_registered_stacks",
    "discover_adapters",
    "get_registered_adapters",
    "profile_repo",
    "register_stack_adapter",
    "unregister_stack_adapter",
]
