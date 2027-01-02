"""Cellular helpers for live-release activation, monotonic anti-downgrade, and sync.

Exposed via PEP 562 lazy ``__getattr__`` to prevent ``_ModuleLock`` 2-cycles
during concurrent cold imports.
"""

from __future__ import annotations

from types import ModuleType
from typing import Any

_EXPORT_MAP: dict[str, tuple[str, str]] = {
    # activation_receipt
    "PLUGIN_RECEIPT_NAME": ("activation_receipt", "PLUGIN_RECEIPT_NAME"),
    "REPO_RECEIPT_REL_PATH": ("activation_receipt", "REPO_RECEIPT_REL_PATH"),
    "SCHEMA_VERSION": ("activation_receipt", "SCHEMA_VERSION"),
    "build_activation_receipt": ("activation_receipt", "build_activation_receipt"),
    "compute_file_sha256": ("activation_receipt", "compute_file_sha256"),
    "probe_all_local_pythons": ("activation_receipt", "probe_all_local_pythons"),
    "probe_python_site_packages_version": (
        "activation_receipt",
        "probe_python_site_packages_version",
    ),
    "read_activation_receipt": ("activation_receipt", "read_activation_receipt"),
    "read_plugin_json_version": ("activation_receipt", "read_plugin_json_version"),
    "write_activation_receipts": ("activation_receipt", "write_activation_receipts"),
    # bin_pruner
    "PruneResult": ("bin_pruner", "PruneResult"),
    "prune_old_bin_dirs": ("bin_pruner", "prune_old_bin_dirs"),
    # canary_rollback
    "DEFAULT_CANARY_PROBES": ("canary_rollback", "DEFAULT_CANARY_PROBES"),
    "DEFAULT_LEGACY_SKILLS": ("canary_rollback", "DEFAULT_LEGACY_SKILLS"),
    "apply_upgrade_with_canary_rollback": (
        "canary_rollback",
        "apply_upgrade_with_canary_rollback",
    ),
    "create_install_backup": ("canary_rollback", "create_install_backup"),
    "evaluate_active_shift_gate": ("canary_rollback", "evaluate_active_shift_gate"),
    "parse_sha256sums": ("canary_rollback", "parse_sha256sums"),
    "prune_legacy_skills": ("canary_rollback", "prune_legacy_skills"),
    "recycle_stale_mcp_before_swap": ("canary_rollback", "recycle_stale_mcp_before_swap"),
    "restore_install_backup": ("canary_rollback", "restore_install_backup"),
    "run_five_point_canary": ("canary_rollback", "run_five_point_canary"),
    "verify_artifact_sha256": ("canary_rollback", "verify_artifact_sha256"),
    "verify_release_artifacts": ("canary_rollback", "verify_release_artifacts"),
    "write_upgrade_receipt": ("canary_rollback", "write_upgrade_receipt"),
    # dirty_install_healer
    "find_stale_mcp_daemon_pids": ("dirty_install_healer", "find_stale_mcp_daemon_pids"),
    "heal_dirty_install": ("dirty_install_healer", "heal_dirty_install"),
    "reconcile_ops_lockfile": ("dirty_install_healer", "reconcile_ops_lockfile"),
    "recycle_mcp_pids": ("dirty_install_healer", "recycle_mcp_pids"),
    "remove_path_resilient": ("dirty_install_healer", "remove_path_resilient"),
    "repair_hooks_json": ("dirty_install_healer", "repair_hooks_json"),
    "scan_site_packages_conflicts": ("dirty_install_healer", "scan_site_packages_conflicts"),
    # local_main_sync
    "default_user_local_bin_native_path": (
        "local_main_sync",
        "default_user_local_bin_native_path",
    ),
    "find_fresh_native_binary": ("local_main_sync", "find_fresh_native_binary"),
    "run_local_main_with_full_sync": ("local_main_sync", "run_local_main_with_full_sync"),
    "sync_native_binary_to_local_bin": ("local_main_sync", "sync_native_binary_to_local_bin"),
    # monotonic_guard
    "evaluate_monotonic_guard": ("monotonic_guard", "evaluate_monotonic_guard"),
    "is_strict_ancestor": ("monotonic_guard", "is_strict_ancestor"),
    # native_bin_parity
    "BinaryParityResult": ("native_bin_parity", "BinaryParityResult"),
    "InterpreterSkewResult": ("native_bin_parity", "InterpreterSkewResult"),
    "detect_python_wheel_skew": ("native_bin_parity", "detect_python_wheel_skew"),
    "discover_and_check_python_skew": ("native_bin_parity", "discover_and_check_python_skew"),
    "sha256_file": ("native_bin_parity", "sha256_file"),
    "verify_native_binary_parity": ("native_bin_parity", "verify_native_binary_parity"),
    "write_unified_manifest": ("native_bin_parity", "write_unified_manifest"),
    # native_epoch_stamp_bridge
    "epoch_stamp_check_downgrade": ("native_epoch_stamp_bridge", "check_downgrade"),
    "epoch_stamp_check_parity": ("native_epoch_stamp_bridge", "check_epoch_parity"),
    "epoch_stamp_parse_semver": ("native_epoch_stamp_bridge", "parse_semver"),
    "epoch_stamp_self_test": ("native_epoch_stamp_bridge", "self_test"),
    # shadow_eviction
    "SHADOW_RETRY_FILENAME": ("shadow_eviction", "SHADOW_RETRY_FILENAME"),
    "evict_shadow_plugin_dirs_resilient": (
        "shadow_eviction",
        "evict_shadow_plugin_dirs_resilient",
    ),
    "is_missing_path_error": ("shadow_eviction", "is_missing_path_error"),
    "is_transient_lock_error": ("shadow_eviction", "is_transient_lock_error"),
    "resilient_shadow_eviction_context": (
        "shadow_eviction",
        "resilient_shadow_eviction_context",
    ),
    # stale_egg_info_eviction
    "evict_stale_untracked_egg_info_dirs": (
        "stale_egg_info_eviction",
        "evict_stale_untracked_egg_info_dirs",
    ),
}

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


def _load_submodule(mod_name: str) -> ModuleType:
    """Lazily import a sibling submodule using static AST-visible imports.

    Uses ``import pkg.submod as mod`` (never ``from pkg import submod``) so
    Python does not recursively re-enter ``__getattr__`` while the submodule is
    not yet bound in package globals.
    """
    if mod_name == "activation_receipt":
        import fractalpus.upgrade_cells.activation_receipt as mod
    elif mod_name == "bin_pruner":
        import fractalpus.upgrade_cells.bin_pruner as mod
    elif mod_name == "canary_rollback":
        import fractalpus.upgrade_cells.canary_rollback as mod
    elif mod_name == "dirty_install_healer":
        import fractalpus.upgrade_cells.dirty_install_healer as mod
    elif mod_name == "local_main_sync":
        import fractalpus.upgrade_cells.local_main_sync as mod
    elif mod_name == "monotonic_guard":
        import fractalpus.upgrade_cells.monotonic_guard as mod
    elif mod_name == "native_bin_parity":
        import fractalpus.upgrade_cells.native_bin_parity as mod
    elif mod_name == "native_epoch_stamp_bridge":
        import fractalpus.upgrade_cells.native_epoch_stamp_bridge as mod
    elif mod_name == "shadow_eviction":
        import fractalpus.upgrade_cells.shadow_eviction as mod
    elif mod_name == "stale_egg_info_eviction":
        import fractalpus.upgrade_cells.stale_egg_info_eviction as mod
    else:
        raise AttributeError(f"module {__name__!r} has no submodule {mod_name!r}")
    return mod


def __getattr__(name: str) -> Any:
    entry = _EXPORT_MAP.get(name)
    if entry is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = entry
    mod = _load_submodule(mod_name)
    val = getattr(mod, attr_name)
    globals()[name] = val
    return val


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
