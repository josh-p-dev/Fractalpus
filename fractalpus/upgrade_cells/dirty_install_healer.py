"""Self-healing orchestrator facade for dirty Fractalpus installs (#3271, #9938).

Strangler-Fig decomposition delegates implementation to focused cells under
``fractalpus.upgrade_cells.healer_cells``:
- ``drift_scanner_cell``: conflict/debris/dirty-state & stale MCP PID discovery.
- ``atomic_repair_cell``: atomic writes, resilient deletion, PID recycling, lockfile & hooks repair,
  upgrade lock acquisition, and tilde temp sweeping.
- ``receipt_verify_cell``: ``heal_dirty_install`` orchestration, zero-touch convergence cycle,
  doctor verification, and post-heal parity receipt delegation.

This facade keeps all public and test-referenced symbols re-exported and preserves
stdlib module bindings (``os``, ``subprocess``, ``sys``, ``time``, etc.) so
``monkeypatch.setattr(dirty_install_healer, ...)`` retains full parity.
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import site
import subprocess
import sys
import sysconfig
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.plugin_recovery import is_link
from fractalpus.upgrade_cells.activation_receipt import (
    probe_all_local_pythons,
    read_activation_receipt,
)
from fractalpus.upgrade_cells.healer_cells.atomic_repair_cell import (
    _BARE_PYTHON_CMD_RE,
)
from fractalpus.upgrade_cells.healer_cells.atomic_repair_cell import (
    default_kill_pid as _default_kill_pid_cell,
)
from fractalpus.upgrade_cells.healer_cells.atomic_repair_cell import (
    default_list_mcp_processes as _default_list_mcp_processes_cell,
)
from fractalpus.upgrade_cells.healer_cells.atomic_repair_cell import (
    default_remove_path as _default_remove_path_cell,
)
from fractalpus.upgrade_cells.healer_cells.atomic_repair_cell import (
    healer_upgrade_lock as _healer_upgrade_lock_cell,
)
from fractalpus.upgrade_cells.healer_cells.atomic_repair_cell import (
    reconcile_ops_lockfile as _reconcile_ops_lockfile_cell,
)
from fractalpus.upgrade_cells.healer_cells.atomic_repair_cell import (
    reconcile_ops_lockfile_unlocked as _reconcile_ops_lockfile_unlocked_cell,
)
from fractalpus.upgrade_cells.healer_cells.atomic_repair_cell import (
    recycle_mcp_pids as _recycle_mcp_pids_cell,
)
from fractalpus.upgrade_cells.healer_cells.atomic_repair_cell import (
    remove_path_resilient as _remove_path_resilient_cell,
)
from fractalpus.upgrade_cells.healer_cells.atomic_repair_cell import (
    repair_hooks_json as _repair_hooks_json_cell,
)
from fractalpus.upgrade_cells.healer_cells.atomic_repair_cell import (
    rewrite_bare_python_command as _rewrite_bare_python_command_cell,
)
from fractalpus.upgrade_cells.healer_cells.atomic_repair_cell import (
    sweep_stale_tilde_temp_dirs as _sweep_stale_tilde_temp_dirs_cell,
)
from fractalpus.upgrade_cells.healer_cells.atomic_repair_cell import (
    walk_and_repair_hooks_obj as _walk_and_repair_hooks_obj_cell,
)
from fractalpus.upgrade_cells.healer_cells.atomic_repair_cell import (
    write_bytes_atomic as _write_bytes_atomic_cell,
)
from fractalpus.upgrade_cells.healer_cells.atomic_repair_cell import (
    write_json_atomic as _write_json_atomic_cell,
)
from fractalpus.upgrade_cells.healer_cells.drift_scanner_cell import (
    _DIST_EGG_RE,
    _EXPLICIT_REPO_ARG_RE,
    _PYPROJECT_NAME_RE,
    _PYPROJECT_PROJECT_SECTION_RE,
    _PYPROJECT_VERSION_RE,
    _SELF_QUERY_RE,
    _SEMVER_KEY_RE,
)
from fractalpus.upgrade_cells.healer_cells.drift_scanner_cell import (
    build_ownership_prefixes as _build_ownership_prefixes_cell,
)
from fractalpus.upgrade_cells.healer_cells.drift_scanner_cell import (
    candidate_protects_surviving_code as _candidate_protects_surviving_code_cell,
)
from fractalpus.upgrade_cells.healer_cells.drift_scanner_cell import (
    cmdline_matches_ownership as _cmdline_matches_ownership_cell,
)
from fractalpus.upgrade_cells.healer_cells.drift_scanner_cell import (
    declared_payload_version as _declared_payload_version_cell,
)
from fractalpus.upgrade_cells.healer_cells.drift_scanner_cell import (
    detect_dirty_install_states as _detect_dirty_install_states_cell,
)
from fractalpus.upgrade_cells.healer_cells.drift_scanner_cell import (
    discover_site_packages_dirs as _discover_site_packages_dirs_cell,
)
from fractalpus.upgrade_cells.healer_cells.drift_scanner_cell import (
    egg_referenced_in_easy_install_pth as _egg_referenced_in_easy_install_pth_cell,
)
from fractalpus.upgrade_cells.healer_cells.drift_scanner_cell import (
    extract_exe_token as _extract_exe_token_cell,
)
from fractalpus.upgrade_cells.healer_cells.drift_scanner_cell import (
    extract_shebang_interpreter as _extract_shebang_interpreter_cell,
)
from fractalpus.upgrade_cells.healer_cells.drift_scanner_cell import (
    find_stale_mcp_daemon_pids as _find_stale_mcp_daemon_pids_cell,
)
from fractalpus.upgrade_cells.healer_cells.drift_scanner_cell import (
    has_surviving_importable_code as _has_surviving_importable_code_cell,
)
from fractalpus.upgrade_cells.healer_cells.drift_scanner_cell import (
    has_valid_surviving_dist_metadata as _has_valid_surviving_dist_metadata_cell,
)
from fractalpus.upgrade_cells.healer_cells.drift_scanner_cell import (
    is_fractalpus_pyproject as _is_fractalpus_pyproject_cell,
)
from fractalpus.upgrade_cells.healer_cells.drift_scanner_cell import (
    is_path_under as _is_path_under_cell,
)
from fractalpus.upgrade_cells.healer_cells.drift_scanner_cell import (
    is_valid_dist_info as _is_valid_dist_info_cell,
)
from fractalpus.upgrade_cells.healer_cells.drift_scanner_cell import (
    list_stale_mcp_daemon_pids as _list_stale_mcp_daemon_pids_cell,
)
from fractalpus.upgrade_cells.healer_cells.drift_scanner_cell import (
    normalize_scope_path as _normalize_scope_path_cell,
)
from fractalpus.upgrade_cells.healer_cells.drift_scanner_cell import (
    parse_version_key as _parse_version_key_cell,
)
from fractalpus.upgrade_cells.healer_cells.drift_scanner_cell import (
    read_authoritative_version as _read_authoritative_version_cell,
)
from fractalpus.upgrade_cells.healer_cells.drift_scanner_cell import (
    read_git_head_sha as _read_git_head_sha_cell,
)
from fractalpus.upgrade_cells.healer_cells.drift_scanner_cell import (
    scan_site_packages_conflicts as _scan_site_packages_conflicts_cell,
)
from fractalpus.upgrade_cells.healer_cells.drift_scanner_cell import (
    surviving_code_targets as _surviving_code_targets_cell,
)
from fractalpus.upgrade_cells.healer_cells.drift_scanner_cell import (
    verify_record_manifest_complete as _verify_record_manifest_complete_cell,
)
from fractalpus.upgrade_cells.healer_cells.receipt_verify_cell import (
    heal_dirty_install as _heal_dirty_install_cell,
)
from fractalpus.upgrade_cells.healer_cells.receipt_verify_cell import (
    run_zero_touch_convergence_cycle as _run_zero_touch_convergence_cycle_cell,
)
from fractalpus.upgrade_cells.healer_cells.receipt_verify_cell import (
    verify_dirty_install_heal_parity as _verify_dirty_install_heal_parity_cell,
)
from fractalpus.upgrade_cells.path_shadow_healer_cell import (
    _HOLLOW_PROBE_SCRIPT,
    _discover_path_executables,
    _extract_wrapper_python,
    _probe_python_executable,
    compute_sha384,
    extract_version_from_binary,
    quarantine_shadow_binaries,
    scan_path_shadow_binaries,
)
from fractalpus.upgrade_cells.path_shadow_healer_cell import (
    heal_hollow_namespaces as _heal_hollow_namespaces_cell,
)
from fractalpus.upgrade_cells.path_shadow_healer_cell import (
    probe_hollow_namespaces as _probe_hollow_namespaces_cell,
)
from fractalpus.upgrade_cells.shadow_eviction import (
    evict_shadow_plugin_dirs_resilient,
    is_missing_path_error,
    is_transient_lock_error,
)
from fractalpus.upgrade_cells.stale_egg_info_eviction import (
    evict_stale_untracked_egg_info_dirs,
)

try:
    from fractalpus.doctor_cells.locks import _DEBRIS_RE as _PIP_DEBRIS_RE
except ImportError:
    _PIP_DEBRIS_RE = re.compile(
        r"^(?:~+ractalpus-.*\.dist-info|~-fractalpus-.*\.(?:dist-info|egg-info))$",
        re.IGNORECASE,
    )

try:
    from fractalpus.doctor_cells._common import DEFAULT_UPGRADE_LOCK_NAME
except ImportError:
    DEFAULT_UPGRADE_LOCK_NAME = "fractalpus-upgrade.lock"

try:
    from fractalpus.doctor_cells.env_parity import LOCKFILE_VERSION_KEYS
except ImportError:
    LOCKFILE_VERSION_KEYS = (
        "installed_version",
        "version",
        "fractalpus_version",
        "plugin_version",
    )


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


_parse_version_key = _parse_version_key_cell
_is_fractalpus_pyproject = _is_fractalpus_pyproject_cell
_read_authoritative_version = _read_authoritative_version_cell
_read_git_head_sha = _read_git_head_sha_cell
_is_path_under = _is_path_under_cell
_normalize_scope_path = _normalize_scope_path_cell
_discover_site_packages_dirs = _discover_site_packages_dirs_cell
_build_ownership_prefixes = _build_ownership_prefixes_cell
_extract_exe_token = _extract_exe_token_cell
_cmdline_matches_ownership = _cmdline_matches_ownership_cell
_list_stale_mcp_daemon_pids = _list_stale_mcp_daemon_pids_cell
find_stale_mcp_daemon_pids = _find_stale_mcp_daemon_pids_cell
_egg_referenced_in_easy_install_pth = _egg_referenced_in_easy_install_pth_cell
_has_valid_surviving_dist_metadata = _has_valid_surviving_dist_metadata_cell
_declared_payload_version = _declared_payload_version_cell
_verify_record_manifest_complete = _verify_record_manifest_complete_cell
_has_surviving_importable_code = _has_surviving_importable_code_cell
_surviving_code_targets = _surviving_code_targets_cell
_candidate_protects_surviving_code = _candidate_protects_surviving_code_cell
scan_site_packages_conflicts = _scan_site_packages_conflicts_cell
_extract_shebang_interpreter = _extract_shebang_interpreter_cell
_is_valid_dist_info = _is_valid_dist_info_cell
detect_dirty_install_states = _detect_dirty_install_states_cell

_write_bytes_atomic = _write_bytes_atomic_cell
_write_json_atomic = _write_json_atomic_cell
_default_remove_path = _default_remove_path_cell
remove_path_resilient = _remove_path_resilient_cell
_default_list_mcp_processes = _default_list_mcp_processes_cell
_default_kill_pid = _default_kill_pid_cell
recycle_mcp_pids = _recycle_mcp_pids_cell
reconcile_ops_lockfile = _reconcile_ops_lockfile_cell
_reconcile_ops_lockfile_unlocked = _reconcile_ops_lockfile_unlocked_cell
_rewrite_bare_python_command = _rewrite_bare_python_command_cell
_walk_and_repair_hooks_obj = _walk_and_repair_hooks_obj_cell
repair_hooks_json = _repair_hooks_json_cell
sweep_stale_tilde_temp_dirs = _sweep_stale_tilde_temp_dirs_cell

def heal_dirty_install(
    *,
    repo_root: Path | str | None = None,
    plugins_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
    dry_run: bool = False,
    site_packages_dirs: list[Path | str] | None = None,
    bin_dirs: list[Path | str] | None = None,
    receipt_path: Path | str | None = None,
    python_prober: Callable[[str | Path], dict[str, Any]] | None = None,
    process_lister: Callable[[], list[dict[str, Any]]] | None = None,
    process_killer: Callable[[int], bool] | None = None,
    run_doctor_check: bool = True,
    max_retries: int = 3,
    retry_delay_s: float = 0.05,
    auto_recycle_mcp_on_lock: bool = True,
    hook_canary_runner: Callable[[Path], dict[str, Any]] | None = None,
    remove_fn: Callable[[Path], Any] | None = None,
    move_fn: Callable[[Path, Path], Any] | None = None,
) -> dict[str, Any]:
    """Run all self-healing steps for a dirty Fractalpus install."""
    return _heal_dirty_install_cell(
        repo_root=repo_root,
        plugins_dir=plugins_dir,
        home_dir=home_dir,
        dry_run=dry_run,
        site_packages_dirs=site_packages_dirs,
        bin_dirs=bin_dirs,
        receipt_path=receipt_path,
        python_prober=python_prober,
        process_lister=process_lister,
        process_killer=process_killer,
        run_doctor_check=run_doctor_check,
        max_retries=max_retries,
        retry_delay_s=retry_delay_s,
        auto_recycle_mcp_on_lock=auto_recycle_mcp_on_lock,
        hook_canary_runner=hook_canary_runner,
        remove_fn=remove_fn,
        move_fn=move_fn,
    )


def run_zero_touch_convergence_cycle(
    repo_root: Path | str,
    plugins_dir: Path | str,
    *,
    dry_run: bool = False,
    max_retries: int = 3,
    retry_delay_s: float = 0.05,
    move_fn: Callable[[Path, Path], Any] | None = None,
    remove_fn: Callable[[Path], Any] | None = None,
) -> dict[str, Any]:
    """Run a deterministic, idempotent zero-touch eviction & sweep convergence pass."""
    return _run_zero_touch_convergence_cycle_cell(
        repo_root,
        plugins_dir,
        dry_run=dry_run,
        max_retries=max_retries,
        retry_delay_s=retry_delay_s,
        move_fn=move_fn,
        remove_fn=remove_fn,
    )


def verify_dirty_install_heal_parity(
    *,
    repo_root: Path | str,
    site_packages_dirs: list[Path | str],
    plugins_dir: Path | str | None = None,
    authoritative_version: str = "",
    run_doctor_check: bool = False,
    receipt_path: Path | str | None = None,
    timestamp_utc: str | None = None,
    process_lister: Callable[[], list[dict[str, Any]]] | None = None,
    remove_fn: Callable[[Path], Any] | None = None,
    move_fn: Callable[[Path, Path], Any] | None = None,
) -> dict[str, Any]:
    """Run ``heal_dirty_install`` and verify parity with a SHA-384 receipt."""
    return _verify_dirty_install_heal_parity_cell(
        repo_root=repo_root,
        site_packages_dirs=site_packages_dirs,
        plugins_dir=plugins_dir,
        authoritative_version=authoritative_version,
        run_doctor_check=run_doctor_check,
        receipt_path=receipt_path,
        timestamp_utc=timestamp_utc,
        process_lister=process_lister,
        remove_fn=remove_fn,
        move_fn=move_fn,
    )


def _healer_upgrade_lock() -> AbstractContextManager[tuple[bool, Path, str | None]]:
    return _healer_upgrade_lock_cell()


def probe_hollow_namespaces(
    *,
    python_executables: list[Path | str] | None = None,
    path_env: str | None = None,
    site_packages_dirs: list[Path | str] | None = None,
    plugins_dir: Path | str | None = None,
    timeout_s: float = 15.0,
) -> dict[str, Any]:
    """Delegate hollow PEP-420 namespace probing to ``path_shadow_healer_cell``."""
    return _probe_hollow_namespaces_cell(
        python_executables=python_executables,
        path_env=path_env,
        site_packages_dirs=site_packages_dirs,
        plugins_dir=plugins_dir,
        timeout_s=timeout_s,
        discover_site_packages_fn=_discover_site_packages_dirs,
    )


def heal_hollow_namespaces(
    *,
    site_packages_dirs: list[Path | str] | None = None,
    python_executables: list[Path | str] | None = None,
    path_env: str | None = None,
    plugins_dir: Path | str | None = None,
    quarantine_dir: Path | str | None = None,
    dry_run: bool = False,
    move_fn: Callable[[str | Path, str | Path], Any] | None = None,
) -> dict[str, Any]:
    """Delegate hollow PEP-420 namespace quarantine to ``path_shadow_healer_cell``."""
    return _heal_hollow_namespaces_cell(
        site_packages_dirs=site_packages_dirs,
        python_executables=python_executables,
        path_env=path_env,
        plugins_dir=plugins_dir,
        quarantine_dir=quarantine_dir,
        dry_run=dry_run,
        move_fn=move_fn,
        discover_site_packages_fn=_discover_site_packages_dirs,
    )


__all__ = [
    "DEFAULT_UPGRADE_LOCK_NAME",
    "LOCKFILE_VERSION_KEYS",
    "_BARE_PYTHON_CMD_RE",
    "_DIST_EGG_RE",
    "_EXPLICIT_REPO_ARG_RE",
    "_HOLLOW_PROBE_SCRIPT",
    "_PIP_DEBRIS_RE",
    "_PYPROJECT_NAME_RE",
    "_PYPROJECT_PROJECT_SECTION_RE",
    "_PYPROJECT_VERSION_RE",
    "_SELF_QUERY_RE",
    "_SEMVER_KEY_RE",
    "Iterator",
    "_discover_path_executables",
    "_extract_wrapper_python",
    "_probe_python_executable",
    "compute_sha384",
    "detect_dirty_install_states",
    "evict_shadow_plugin_dirs_resilient",
    "evict_stale_untracked_egg_info_dirs",
    "extract_version_from_binary",
    "find_stale_mcp_daemon_pids",
    "heal_dirty_install",
    "heal_hollow_namespaces",
    "is_link",
    "is_missing_path_error",
    "is_transient_lock_error",
    "os",
    "probe_all_local_pythons",
    "probe_hollow_namespaces",
    "quarantine_shadow_binaries",
    "read_activation_receipt",
    "reconcile_ops_lockfile",
    "recycle_mcp_pids",
    "remove_path_resilient",
    "repair_hooks_json",
    "run_zero_touch_convergence_cycle",
    "scan_path_shadow_binaries",
    "scan_site_packages_conflicts",
    "shutil",
    "signal",
    "site",
    "subprocess",
    "sweep_stale_tilde_temp_dirs",
    "sys",
    "sysconfig",
    "tempfile",
    "time",
    "verify_dirty_install_heal_parity",
]
