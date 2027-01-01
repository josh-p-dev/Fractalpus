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
from fractalpus.upgrade_cells.bin_pruner import (
    PruneResult,
    prune_old_bin_dirs,
)
from fractalpus.upgrade_cells.canary_rollback import (
    DEFAULT_CANARY_PROBES,
    DEFAULT_LEGACY_SKILLS,
    apply_upgrade_with_canary_rollback,
    create_install_backup,
    evaluate_active_shift_gate,
    parse_sha256sums,
    prune_legacy_skills,
    recycle_stale_mcp_before_swap,
    restore_install_backup,
    run_five_point_canary,
    verify_artifact_sha256,
    verify_release_artifacts,
    write_upgrade_receipt,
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
from fractalpus.upgrade_cells.native_bin_parity import (
    BinaryParityResult,
    InterpreterSkewResult,
    detect_python_wheel_skew,
    discover_and_check_python_skew,
    sha256_file,
    verify_native_binary_parity,
    write_unified_manifest,
)
from fractalpus.upgrade_cells.native_epoch_stamp_bridge import (
    check_downgrade as epoch_stamp_check_downgrade,
)
from fractalpus.upgrade_cells.native_epoch_stamp_bridge import (
    check_epoch_parity as epoch_stamp_check_parity,
)
from fractalpus.upgrade_cells.native_epoch_stamp_bridge import (
    parse_semver as epoch_stamp_parse_semver,
)
from fractalpus.upgrade_cells.native_epoch_stamp_bridge import (
    self_test as epoch_stamp_self_test,
)
from fractalpus.upgrade_cells.shadow_eviction import (
    SHADOW_RETRY_FILENAME,
    evict_shadow_plugin_dirs_resilient,
    is_missing_path_error,
    is_transient_lock_error,
    resilient_shadow_eviction_context,
)
from fractalpus.upgrade_cells.stale_egg_info_eviction import (
    evict_stale_untracked_egg_info_dirs,
)

__all__ = [
    "DEFAULT_CANARY_PROBES",
    "DEFAULT_LEGACY_SKILLS",
    "PLUGIN_RECEIPT_NAME",
    "REPO_RECEIPT_REL_PATH",
    "SCHEMA_VERSION",
    "SHADOW_RETRY_FILENAME",
    "BinaryParityResult",
    "InterpreterSkewResult",
    "PruneResult",
    "apply_upgrade_with_canary_rollback",
    "build_activation_receipt",
    "compute_file_sha256",
    "create_install_backup",
    "default_user_local_bin_native_path",
    "detect_python_wheel_skew",
    "discover_and_check_python_skew",
    "epoch_stamp_check_downgrade",
    "epoch_stamp_check_parity",
    "epoch_stamp_parse_semver",
    "epoch_stamp_self_test",
    "evaluate_active_shift_gate",
    "evaluate_monotonic_guard",
    "evict_shadow_plugin_dirs_resilient",
    "evict_stale_untracked_egg_info_dirs",
    "find_fresh_native_binary",
    "find_stale_mcp_daemon_pids",
    "heal_dirty_install",
    "is_missing_path_error",
    "is_strict_ancestor",
    "is_transient_lock_error",
    "parse_sha256sums",
    "probe_all_local_pythons",
    "probe_python_site_packages_version",
    "prune_legacy_skills",
    "prune_old_bin_dirs",
    "read_activation_receipt",
    "read_plugin_json_version",
    "reconcile_ops_lockfile",
    "recycle_mcp_pids",
    "recycle_stale_mcp_before_swap",
    "remove_path_resilient",
    "repair_hooks_json",
    "resilient_shadow_eviction_context",
    "restore_install_backup",
    "run_five_point_canary",
    "run_local_main_with_full_sync",
    "scan_site_packages_conflicts",
    "sha256_file",
    "sync_native_binary_to_local_bin",
    "verify_artifact_sha256",
    "verify_native_binary_parity",
    "verify_release_artifacts",
    "write_activation_receipts",
    "write_unified_manifest",
    "write_upgrade_receipt",
]
