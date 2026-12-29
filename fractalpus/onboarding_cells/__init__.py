"""Onboarding cells package for Fractalpus."""

from __future__ import annotations

from .adapters import (
    DEFAULT_SKIP_DIRS,
    PolyglotStackDetection,
    RepoFileIndex,
    StackAdapterCell,
    build_repo_file_index,
    detect_polyglot_stacks,
    discover_stack_adapters,
    get_registered_stack_adapters,
    register_adapter_instance,
    register_stack_adapter_cell,
    unregister_stack_adapter_cell,
)
from .capability_playbook_generator import (
    PLAYBOOK_REL_PATH,
    capability_playbook_status,
    collect_live_capability_metadata,
    render_capability_playbook,
    sync_capability_playbook,
)

__all__ = [
    "DEFAULT_SKIP_DIRS",
    "PLAYBOOK_REL_PATH",
    "PolyglotStackDetection",
    "RepoFileIndex",
    "StackAdapterCell",
    "build_repo_file_index",
    "capability_playbook_status",
    "collect_live_capability_metadata",
    "detect_polyglot_stacks",
    "discover_stack_adapters",
    "get_registered_stack_adapters",
    "register_adapter_instance",
    "register_stack_adapter_cell",
    "render_capability_playbook",
    "sync_capability_playbook",
    "unregister_stack_adapter_cell",
]
