"""Cellular helpers for live-release activation, monotonic anti-downgrade, and sync."""

from __future__ import annotations

from fractalpus.upgrade_cells.activation_receipt import (
    PLUGIN_RECEIPT_NAME,
    REPO_RECEIPT_REL_PATH,
    SCHEMA_VERSION,
    build_activation_receipt,
    compute_file_sha256,
    probe_all_local_pythons,
    probe_python_site_packages_version,
    read_activation_receipt,
    read_plugin_json_version,
    write_activation_receipts,
)
from fractalpus.upgrade_cells.local_main_sync import (
    default_user_local_bin_native_path,
    find_fresh_native_binary,
    run_local_main_with_full_sync,
    sync_native_binary_to_local_bin,
)
from fractalpus.upgrade_cells.monotonic_guard import (
    evaluate_monotonic_guard,
    is_strict_ancestor,
)
from fractalpus.upgrade_cells.dirty_install_healer import (
    find_stale_mcp_daemon_pids,
    heal_dirty_install,
    reconcile_ops_lockfile,
    recycle_mcp_pids,
    remove_path_resilient,
    repair_hooks_json,
    scan_site_packages_conflicts,
)
from fractalpus.upgrade_cells.shadow_eviction import (
    SHADOW_RETRY_FILENAME,
    evict_shadow_plugin_dirs_resilient,
    is_missing_path_error,
    is_transient_lock_error,
    resilient_shadow_eviction_context,
)

__all__ = [
    "PLUGIN_RECEIPT_NAME",
    "REPO_RECEIPT_REL_PATH",
    "SCHEMA_VERSION",
    "SHADOW_RETRY_FILENAME",
    "build_activation_receipt",
    "compute_file_sha256",
    "default_user_local_bin_native_path",
    "evict_shadow_plugin_dirs_resilient",
    "evaluate_monotonic_guard",
    "find_stale_mcp_daemon_pids",
    "find_fresh_native_binary",
    "heal_dirty_install",
    "is_missing_path_error",
    "is_strict_ancestor",
    "is_transient_lock_error",
    "probe_all_local_pythons",
    "probe_python_site_packages_version",
    "read_activation_receipt",
    "read_plugin_json_version",
    "reconcile_ops_lockfile",
    "recycle_mcp_pids",
    "remove_path_resilient",
    "repair_hooks_json",
    "resilient_shadow_eviction_context",
    "run_local_main_with_full_sync",
    "scan_site_packages_conflicts",
    "sync_native_binary_to_local_bin",
    "write_activation_receipts",
]
