"""Fractalpus v3 unified read-only health diagnostic & safe repair engine.

Thin compatibility facade over the cohesive drop-in cells under
``fractalpus.doctor_cells`` (including ``smartscripts.integrity`` and all 23
diagnostic checks). Pure Python 3.10+ stdlib only (``python -I`` safe, zero
external dependencies, zero network calls by default). Strictly read-only
unless ``--fix`` is passed without ``--dry-run``.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path as _Path
import sys as _sys

if not __package__:
    _pkg_parent = str(_Path(__file__).resolve().parent.parent)
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)

from fractalpus.doctor_cells import CELL_CHECKS, build_check_registry
from fractalpus.doctor_cells._common import (
    CHECK_IDS,
    COMMAND_NAME,
    DEFAULT_STALE_TTL_SECONDS,
    DEFAULT_UPGRADE_LOCK_NAME,
    DEFAULT_WORKTREE_ALERT_THRESHOLD,
    SCHEMA_VERSION,
    _RUN_CACHE,
    _atomic_write_json,
    _is_pid_alive,
    _make_check,
    _parse_iso,
    _read_json,
    _resolve_ops_dir,
    _resolve_primary_repo_root,
    _sha256_file,
    _sha256_text_crlf,
    _sha256_text_lf,
    _site_packages_dirs,
    _utc_now,
    windows_silent_subprocess_kwargs,
)
from fractalpus.doctor_cells.banned_models import (
    _DEFAULT_BANNED_MODELS,
    _DEFAULT_CHILD_ONLY_BANNED_MODELS,
    _DEFAULT_TIER_REPLACEMENTS,
    _DEFAULT_UNIVERSAL_BANNED_MODELS,
    _FALLBACK_ALLOWED_MODELS,
    _KNOWN_CLI_MODEL_TIERS,
    _NON_MODEL_CONFIG_KEYS,
    _apply_banned_models_layer,
    _check_config_banned_models,
    _extract_bm_str_list,
    _is_model_banned_by_policy,
    _normalize_allow_overrides,
    _normalize_banned_models_layer,
    _pick_allowed_replacement_model,
    _union_bm_str_list,
)
from fractalpus.doctor_cells.config_policy import (
    _CAPTURE_GITIGNORE_PATTERNS,
    _LOCAL_CONFIG_GITIGNORE_PATTERNS,
    _OPS_GITIGNORE_PATTERNS,
    _TOPOLOGY_PARALLELISM_KEYS,
    _audit_hard_privacy_gitignore,
    _check_config_local_gitignored,
    _check_config_schema_valid,
    _iter_config_layer_paths,
    _load_config_layers,
    audit_topology_parallelism,
)
from fractalpus.doctor_cells.env_parity import (
    _PYPROJECT_NAME_RE,
    _PYPROJECT_VER_RE,
    _check_parity_live_runtime_plugin,
    _check_parity_ops_lock_json,
    _check_parity_plugin_root_order,
    _check_parity_release_semver,
    _detect_repo_version,
)
from fractalpus.doctor_cells.healer import (
    _build_parser,
    _colorize,
    _compute_exit_code,
    _marker,
    _use_color,
    format_human,
    main,
    run_doctor,
)
from fractalpus.doctor_cells.hooks_canary import (
    _DELEGATED_HOOK_SCRIPTS,
    _HOOK_SCRIPT_RE,
    _check_hooks_hash_runtime,
    _check_hooks_registration,
    _check_hooks_stripped_path_canary,
    _collect_hook_commands,
    _resolve_hook_canary_path,
)
from fractalpus.doctor_cells.leases import (
    _check_lease_heterarchy_audit,
    _check_lease_ops_expired,
    normalize_crlf_receipts,
)
from fractalpus.doctor_cells.locks import (
    _DEBRIS_RE,
    _check_lock_pip_debris,
    _check_lock_upgrade_stale,
)
from fractalpus.doctor_cells.mcp_smartscripts import (
    _CURRENT_TEMPLATE,
    _MISSION_TEMPLATE,
    _check_ops_state_files,
    _check_organ_runtime_activation,
    _check_smartscripts_integrity,
    _inspect_smartscripts_summary,
)
from fractalpus.doctor_cells.mojo_provenance import (
    _check_sovereign_mojo_provenance,
)
from fractalpus.doctor_cells.native_blood import (
    _DEFAULT_MIN_UNIFIED_MCP_TOOLS,
    _NATIVE_SUMS_FILENAMES,
    _SHA256_LINE_RE,
    _check_parity_split_brain,
    _find_native_binary,
    _lookup_native_sums_entry,
    _norm_semver,
    _probe_python_fractalpus_versions,
    audit_split_brain_parity,
)
from fractalpus.doctor_cells.plugins_env import (
    _check_env_path_shim_shadow,
    _check_plugin_legacy_conflicts,
)
from fractalpus.doctor_cells.toolchains_ghost import (
    _BROWSER_EXECUTABLES,
    _check_prereq_toolchains,
    _find_ghost_hands_binary,
    _probe_browser_cdp,
    audit_ghost_hands_readiness,
)
from fractalpus.doctor_cells.worktrees_shifts import (
    _check_shifts_orphaned_cards,
    _check_train_hygiene,
    _check_worktree_stale_merged,
)

_CHECK_REGISTRY = {
    "lock.upgrade_stale": _check_lock_upgrade_stale,
    "lock.pip_debris": _check_lock_pip_debris,
    "lease.ops_expired": _check_lease_ops_expired,
    "lease.heterarchy_audit": _check_lease_heterarchy_audit,
    "parity.split_brain": _check_parity_split_brain,
    "plugin.legacy_conflicts": _check_plugin_legacy_conflicts,
    "shifts.orphaned_cards": _check_shifts_orphaned_cards,
    "worktree.stale_merged": _check_worktree_stale_merged,
    "train.hygiene": _check_train_hygiene,
    "config.banned_models": _check_config_banned_models,
    "env.path_shim_shadow": _check_env_path_shim_shadow,
    "sovereign.mojo_provenance": _check_sovereign_mojo_provenance,
    **build_check_registry(),
}

if __name__ == "__main__":
    raise SystemExit(main())
