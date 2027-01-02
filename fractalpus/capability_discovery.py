"""Cross-harness capability discovery, primitive gap analysis, and bridge exporter.

Pure Python stdlib. Security guarantees:
- Never reads `.env`, credentials, tokens, or private files.
- Never emits machine-local usernames or absolute home/binary paths in reports.
- Generated cross-harness bridges are idempotent, managed-block scoped, and leak-free.

Decomposed via Strangler-Fig into cohesive cells under
``fractalpus.capability_discovery_cells``; this module acts as the stable facade.
"""
from __future__ import annotations

import copy  # noqa: F401
import importlib
import importlib.util
import json
import os  # noqa: F401
import re  # noqa: F401
import shutil
import subprocess  # noqa: F401
import sys
import threading  # noqa: F401
import time  # noqa: F401
import uuid  # noqa: F401
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone  # noqa: F401
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fractalpus.capability_discovery_cells import (
    action_index as _action_index_cell,
)
from fractalpus.capability_discovery_cells import (
    environment_probe as _env_probe_cell,
)
from fractalpus.capability_discovery_cells import (
    gap_analysis_and_bridges as _gap_bridges_cell,
)
from fractalpus.capability_discovery_cells import (
    policy_and_ledger as _policy_ledger_cell,
)
from fractalpus.capability_discovery_cells import (
    surface_catalog as _surface_catalog_cell,
)
from fractalpus.strangler_cells.capability_discovery_helpers import (
    BRIDGE_END,  # noqa: F401
    BRIDGE_START,  # noqa: F401
    CAPABILITY_CONTEXT_PACKET_MAX_CHARS,
    estimate_tokens,  # noqa: F401
)
from fractalpus.strangler_cells.capability_discovery_helpers import (
    HARNESS_BRIDGE_ALIASES as _HARNESS_BRIDGE_ALIASES,  # noqa: F401
)
from fractalpus.strangler_cells.capability_discovery_helpers import (
    MANAGED_BRIDGE_BODY as _MANAGED_BRIDGE_BODY,  # noqa: F401
)
from fractalpus.strangler_cells.capability_discovery_helpers import (
    NODE_EXTS as _NODE_EXTS,  # noqa: F401
)
from fractalpus.strangler_cells.capability_discovery_helpers import (
    NODE_MARKERS as _NODE_MARKERS,  # noqa: F401
)
from fractalpus.strangler_cells.capability_discovery_helpers import (
    OPS_GITIGNORE_PATTERNS as _OPS_GITIGNORE_PATTERNS,  # noqa: F401
)
from fractalpus.strangler_cells.capability_discovery_helpers import (
    PY_SCAN_SKIP_DIRS as _PY_SCAN_SKIP_DIRS,  # noqa: F401
)
from fractalpus.strangler_cells.capability_discovery_helpers import (
    PYTHON_MARKER_FILENAMES as FILENAME_TUPLE_PYPROJECT_TOML_REQUIREMENTS_TXT_SETUP_CFG_SETUP_P,  # noqa: F401
)
from fractalpus.strangler_cells.capability_discovery_helpers import (
    PYTHON_MARKERS as _PYTHON_MARKERS,  # noqa: F401
)
from fractalpus.strangler_cells.capability_discovery_helpers import (
    UNHEALTHY_CAP_STATUSES as _UNHEALTHY_CAP_STATUSES,  # noqa: F401
)
from fractalpus.strangler_cells.capability_discovery_helpers import (
    action_index_cache_key as _action_index_cache_key,  # noqa: F401
)
from fractalpus.strangler_cells.capability_discovery_helpers import (
    assemble_capability_context_packet as _assemble_capability_context_packet,  # noqa: F401
)
from fractalpus.strangler_cells.capability_discovery_helpers import (
    atomic_write_text as _atomic_write_text,  # noqa: F401
)
from fractalpus.strangler_cells.capability_discovery_helpers import (
    bridge_target as _bridge_target,  # noqa: F401
)
from fractalpus.strangler_cells.capability_discovery_helpers import (
    deep_merge_dicts as _deep_merge_dicts,  # noqa: F401
)
from fractalpus.strangler_cells.capability_discovery_helpers import (
    discover_cli_commands as _discover_cli_commands_impl,
)
from fractalpus.strangler_cells.capability_discovery_helpers import (
    discover_skills as _discover_skills_impl,
)
from fractalpus.strangler_cells.capability_discovery_helpers import (
    discover_smartscripts as _discover_smartscripts_impl,
)
from fractalpus.strangler_cells.capability_discovery_helpers import (
    extract_prompt_description as _extract_prompt_description_impl,
)
from fractalpus.strangler_cells.capability_discovery_helpers import (
    is_ops_gitignored as _is_ops_gitignored_impl,
)
from fractalpus.strangler_cells.capability_discovery_helpers import (
    merge_managed_block as _merge_managed_block,  # noqa: F401
)
from fractalpus.strangler_cells.capability_discovery_helpers import (
    parse_ledger_summary_tail as _parse_ledger_summary_tail_impl,
)
from fractalpus.strangler_cells.capability_discovery_helpers import (
    render_capability_compass_from_catalog as _render_capability_compass_from_catalog,  # noqa: F401
)
from fractalpus.strangler_cells.capability_discovery_helpers import (
    render_managed_block as _render_managed_block,  # noqa: F401
)
from fractalpus.strangler_cells.capability_discovery_helpers import (
    resolve_requested_harnesses as _resolve_requested_harnesses_impl,
)
from fractalpus.strangler_cells.capability_discovery_helpers import (
    scan_repo_languages as _scan_repo_languages,
)
from fractalpus.strangler_cells.capability_discovery_helpers import (
    summarize_capability_ledger_files as _summarize_capability_ledger_files_impl,
)
from fractalpus.strangler_cells.capability_discovery_helpers import (
    workflow_text_blob as _workflow_text_blob_impl,
)
from fractalpus.strangler_cells.upgrade_and_capability_helpers import (
    apply_banned_policy_layer as _apply_banned_policy_layer_impl,
)
from fractalpus.strangler_cells.upgrade_and_capability_helpers import (
    extract_context_tokens as _extract_context_tokens_impl,
)
from fractalpus.strangler_cells.upgrade_and_capability_helpers import (
    extract_str_list as _extract_str_list,  # noqa: F401
)
from fractalpus.strangler_cells.upgrade_and_capability_helpers import (
    normalize_provenance_and_metadata as _normalize_provenance_and_metadata_impl,
)
from fractalpus.strangler_cells.upgrade_and_capability_helpers import (
    parse_yaml_frontmatter as _parse_yaml_frontmatter,
)
from fractalpus.strangler_cells.upgrade_and_capability_helpers import (
    sanitize_provider_entry as _sanitize_provider_entry,  # noqa: F401
)
from fractalpus.strangler_cells.upgrade_and_capability_helpers import (
    score_capability as _score_capability_impl,
)
from fractalpus.strangler_cells.upgrade_and_capability_helpers import (
    tokenize_context as _tokenize_context_impl,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs  # noqa: F401

try:
    from fractalpus.octopus_ledger.capability_index_cache import (
        CapabilityIndexCache,
        HeadTextCache,
        LedgerSummaryCache,
        MtimeJsonCache,
        collect_capability_manifest,
        load_or_build_capability_index,
    )
    from fractalpus.octopus_ledger.capability_index_cache import (
        read_text_with_bom_detection as _read_text_with_bom_detection,
    )
except ImportError:
    _cache_reg_name = "_fractalpus_capability_index_cache"
    _cache_mod = sys.modules.get(_cache_reg_name)
    if _cache_mod is None:
        _cache_path = Path(__file__).resolve().parent / "octopus_ledger" / "capability_index_cache.py"
        _cache_spec = importlib.util.spec_from_file_location(_cache_reg_name, str(_cache_path))
        if _cache_spec is None or _cache_spec.loader is None:
            raise
        _cache_mod = importlib.util.module_from_spec(_cache_spec)
        sys.modules[_cache_reg_name] = _cache_mod
        _cache_spec.loader.exec_module(_cache_mod)
    CapabilityIndexCache = _cache_mod.CapabilityIndexCache
    HeadTextCache = _cache_mod.HeadTextCache
    LedgerSummaryCache = _cache_mod.LedgerSummaryCache
    MtimeJsonCache = _cache_mod.MtimeJsonCache
    collect_capability_manifest = _cache_mod.collect_capability_manifest
    load_or_build_capability_index = _cache_mod.load_or_build_capability_index
    _read_text_with_bom_detection = _cache_mod.read_text_with_bom_detection


def _facade() -> Any:
    """Return the active facade module so cells honor monkeypatches."""
    mod = sys.modules.get(__name__)
    return mod if mod is not None else SimpleNamespace(**globals())


def _load_optional_script(module_name: str) -> Any | None:
    """Load an optional plugin helper without bare ``from scripts`` imports or ``sys.path`` mutations."""
    try:
        from fractalpus._paths import load_plugin_script

        return load_plugin_script(module_name)
    except Exception:  # noqa: BLE001, S110
        pass
    candidates: list[Path] = []
    try:
        from fractalpus._paths import get_scripts_dir

        candidates.append((get_scripts_dir() / f"{module_name}.py").resolve())
    except Exception:  # noqa: BLE001, S110
        pass
    local_candidate = (
        Path(__file__).resolve().parent.parent / "scripts" / f"{module_name}.py"
    ).resolve()
    if local_candidate not in candidates:
        candidates.append(local_candidate)
    reg_name = f"_fractalpus_opt_{module_name}"
    existing = sys.modules.get(reg_name)
    if existing is not None:
        return existing
    for script_path in candidates:
        if not script_path.is_file():
            continue
        spec = importlib.util.spec_from_file_location(reg_name, str(script_path))
        if spec is None or spec.loader is None:
            continue
        mod = importlib.util.module_from_spec(spec)
        sys.modules[reg_name] = mod
        try:
            spec.loader.exec_module(mod)
            return mod
        except Exception:  # noqa: BLE001
            sys.modules.pop(reg_name, None)
            continue
    return None


_config_loader = _load_optional_script("config_loader")
if _config_loader is None:
    try:
        from fractalpus import config_loader as _config_loader  # type: ignore[no-redef]
    except ImportError:
        _config_loader = None  # type: ignore[assignment]

_peer_reviewer_mod = _load_optional_script("peer_reviewer")
detect_peer_reviewers = (
    getattr(_peer_reviewer_mod, "detect_peer_reviewers", None)
    if _peer_reviewer_mod is not None
    else None
)
resolve_peer_reviewers_config = (
    getattr(_config_loader, "resolve_peer_reviewers_config", None)
    if _config_loader is not None
    else None
)

# Re-exported policy / probe / ledger constants
DEFAULT_BANNED_MODEL_SUBSTRINGS = _policy_ledger_cell.DEFAULT_BANNED_MODEL_SUBSTRINGS
_HARNESS_SPECS = _env_probe_cell.HARNESS_SPECS
_TOOLCHAIN_SPECS = _env_probe_cell.TOOLCHAIN_SPECS
_PRIORITY_ORDER = _gap_bridges_cell.PRIORITY_ORDER
_PROBE_SECTION_JOIN_TIMEOUT_S = _env_probe_cell.PROBE_SECTION_JOIN_TIMEOUT_S
_LEDGER_STATES = _policy_ledger_cell.LEDGER_STATES
PROVENANCE_LIVE: str = _policy_ledger_cell.PROVENANCE_LIVE
PROVENANCE_SYNTHETIC: str = _policy_ledger_cell.PROVENANCE_SYNTHETIC
PROVENANCE_UNKNOWN: str = _policy_ledger_cell.PROVENANCE_UNKNOWN
VALID_PROVENANCES: frozenset[str] = _policy_ledger_cell.VALID_PROVENANCES
_NON_LIVE_FLAGS: tuple[str, ...] = _policy_ledger_cell.NON_LIVE_FLAGS
_NON_LIVE_SOURCES: frozenset[str] = _policy_ledger_cell.NON_LIVE_SOURCES
_LEDGER_TAIL_BYTES = _policy_ledger_cell.LEDGER_TAIL_BYTES
_TOKEN_RE = _policy_ledger_cell.TOKEN_RE
_STOPWORDS: frozenset[str] = _policy_ledger_cell.STOPWORDS

# Module-level caches
_JSON_CACHE = MtimeJsonCache(max_entries=128)
_CAPABILITY_INDEX_CACHE = CapabilityIndexCache(max_entries=64)
_SURFACE_CATALOG_CACHE = CapabilityIndexCache(max_entries=32)
_PRIMARY_REPO_ROOT_CACHE: dict[tuple[str, int | None, str], Path | None] = {}
_LEDGER_CACHE = LedgerSummaryCache(max_entries=32)
_HEAD_TEXT_CACHE = HeadTextCache(max_entries=256)


def _read_json_safe(path: Path) -> dict[str, Any]:
    return _JSON_CACHE.get(path)


def _normalize_git_repo_root(repo_root: Path) -> Path:
    return _policy_ledger_cell.normalize_git_repo_root(repo_root)


def _resolve_primary_repo_root_safe(repo_root: Path) -> Path | None:
    return _policy_ledger_cell.resolve_primary_repo_root_safe(repo_root, facade=_facade())


def _resolve_ops_dir(repo_root: Path, *, filename: str | None = None) -> Path:
    return _policy_ledger_cell.resolve_ops_dir(repo_root, filename=filename, facade=_facade())


def _read_effective_ops_config(repo_root: Path) -> dict[str, Any]:
    return _policy_ledger_cell.read_effective_ops_config(repo_root, facade=_facade())


def _get_plugin_config_path() -> Path:
    try:
        from fractalpus._paths import get_plugin_root

        return get_plugin_root() / "fractalpus.config.json"
    except (ImportError, OSError, RuntimeError, ValueError):
        return Path(__file__).resolve().parent.parent / "fractalpus.config.json"


def _apply_banned_policy_layer(
    subs: list[str] | None,
    global_allow: set[str],
    provider_allow: dict[str, set[str]],
    layer: Any,
) -> list[str] | None:
    return _apply_banned_policy_layer_impl(
        subs,
        global_allow,
        provider_allow,
        layer,
        default_banned_substrings=DEFAULT_BANNED_MODEL_SUBSTRINGS,
    )


def _resolve_effective_banned_policy(
    repo_root: Path | str | None = None,
    banned_models: Sequence[str] | dict[str, Any] | None = None,
) -> tuple[tuple[str, ...], frozenset[str], dict[str, frozenset[str]]]:
    return _policy_ledger_cell.resolve_effective_banned_policy(
        repo_root=repo_root,
        banned_models=banned_models,
        facade=_facade(),
    )


def _resolve_effective_banned_model_substrings(
    repo_root: Path | None = None,
    banned_models: Sequence[str] | dict[str, Any] | None = None,
) -> tuple[str, ...]:
    """Resolve effective banned model substrings from repo/plugin config or defaults."""
    subs, _global_allow, _provider_allow = _resolve_effective_banned_policy(
        repo_root=repo_root,
        banned_models=banned_models,
    )
    return subs


def sanitize_peer_reviewers_metadata(
    peer_reviewers: dict[str, Any],
    *,
    repo_root: Path | str | None = None,
    banned_models: Sequence[str] | dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Deep-copy peer reviewer metadata and scrub banned ``default_model`` values on disabled providers."""
    return _policy_ledger_cell.sanitize_peer_reviewers_metadata(
        peer_reviewers,
        repo_root=repo_root,
        banned_models=banned_models,
        facade=_facade(),
    )


scrub_banned_models_from_peer_reviewers = sanitize_peer_reviewers_metadata


def resolve_repo_config_version(repo_root: Path) -> dict[str, str]:
    """Resolve config and lock version metadata via worktree-aware ``.ops/`` inheritance."""
    return _policy_ledger_cell.resolve_repo_config_version(repo_root, facade=_facade())


def probe_worktree_gc_subsystem(
    repo_root: Path | None = None,
    *,
    find_spec: Callable[[str], Any] = importlib.util.find_spec,
) -> dict[str, Any]:
    """Probe wheel-safe availability of the packaged ``fractalpus.worktree_ops`` subsystem."""
    return _env_probe_cell.probe_worktree_gc_subsystem(
        repo_root,
        find_spec=find_spec,
        package_dir=Path(__file__).resolve().parent,
    )


def _has_python_source(
    repo_root: Path,
    *,
    max_depth: int = 3,
    max_entries: int = 2000,
) -> bool:
    """Return True if any Python manifest or ``.py`` file exists within bounded limits."""
    return _scan_repo_languages(repo_root, max_depth=max_depth, max_entries=max_entries)["python"]


def _detect_repo_signals(repo_root: Path) -> dict[str, Any]:
    return _env_probe_cell.detect_repo_signals(repo_root, facade=_facade())


def get_organ_activation_summary(
    repo_root: Path,
    *,
    include_subpackage_wiring: bool = True,
) -> dict[str, Any]:
    """Return a compact JSON-serializable summary of core organ runtime activation."""
    return _env_probe_cell.get_organ_activation_summary(
        repo_root,
        include_subpackage_wiring=include_subpackage_wiring,
    )


def _fast_which_available(candidates: set[str]) -> set[str]:
    return _env_probe_cell.fast_which_available(candidates)


def _discover_harness_binary_extra(name: str) -> str | None:
    return _env_probe_cell.discover_harness_binary_extra(name)


def probe_environment(
    repo_root: Path,
    *,
    probe_bin: Callable[[str], str | None] = shutil.which,
    home_dir: Path | None = None,
    include_organ_activation: bool = True,
    include_subpackage_wiring: bool = True,
) -> dict[str, Any]:
    """Probe available agent harnesses, developer toolchains, and repo signals."""
    return _env_probe_cell.probe_environment(
        repo_root,
        probe_bin=probe_bin,
        home_dir=home_dir,
        include_organ_activation=include_organ_activation,
        include_subpackage_wiring=include_subpackage_wiring,
        facade=_facade(),
    )


def _workflow_text_blob(repo_root: Path, workflow_files: list[str]) -> str:
    return _workflow_text_blob_impl(
        repo_root,
        workflow_files,
        read_text_fn=_read_text_with_bom_detection,
    )


def analyze_primitive_gaps(
    repo_root: Path,
    env_probe: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Identify missing or under-utilized Fractalpus primitives in ``repo_root``."""
    return _gap_bridges_cell.analyze_primitive_gaps(
        repo_root,
        env_probe=env_probe,
        facade=_facade(),
    )


def _resolve_requested_harnesses(repo_root: Path, harnesses: list[str] | None) -> list[str]:
    return _resolve_requested_harnesses_impl(
        repo_root,
        harnesses,
        probe_fn=probe_environment,
    )


def export_harness_bridges(
    repo_root: Path,
    harnesses: list[str] | None = None,
    *,
    dry_run: bool = False,
    check: bool = False,
) -> dict[str, Any]:
    """Generate, preview, or drift-check managed cross-harness bridges."""
    return _gap_bridges_cell.export_harness_bridges(
        repo_root,
        harnesses=harnesses,
        dry_run=dry_run,
        check=check,
        facade=_facade(),
    )


def _tokenize_context(text: str) -> set[str]:
    return _tokenize_context_impl(text, token_re=_TOKEN_RE, stopwords=_STOPWORDS)


def _extract_context_tokens(task_context: str | dict[str, Any] | None) -> tuple[set[str], str]:
    return _extract_context_tokens_impl(
        task_context, token_re=_TOKEN_RE, stopwords=_STOPWORDS
    )


def _normalize_provenance_and_metadata(
    provenance: str | Mapping[str, Any] | None = None,
    *,
    detail: Mapping[str, Any] | None = None,
    details: Mapping[str, Any] | None = None,
    metadata: Mapping[str, Any] | None = None,
    promote_legacy_dict_to_live: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Normalize provenance into a canonical string without promoting non-live inputs."""
    return _normalize_provenance_and_metadata_impl(
        provenance,
        detail=detail,
        details=details,
        metadata=metadata,
        promote_legacy_dict_to_live=promote_legacy_dict_to_live,
        provenance_unknown=PROVENANCE_UNKNOWN,
        provenance_live=PROVENANCE_LIVE,
        valid_provenances=VALID_PROVENANCES,
        non_live_sources=_NON_LIVE_SOURCES,
        non_live_flags=_NON_LIVE_FLAGS,
    )


def normalize_ledger_record(record: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize a capability ledger row (including legacy dict-in-provenance rows) safely."""
    return _policy_ledger_cell.normalize_ledger_record(record, facade=_facade())


def _parse_ledger_summary_tail(ledger_path: Path, tail_bytes: int) -> dict[str, int]:
    return _parse_ledger_summary_tail_impl(
        ledger_path,
        tail_bytes,
        states=_LEDGER_STATES,
        normalize_record_fn=normalize_ledger_record,
    )


def _read_ledger_summary_fast(ledger_path: Path) -> dict[str, int]:
    return _LEDGER_CACHE.get(
        ledger_path,
        parse_fn=_parse_ledger_summary_tail,
        states=_LEDGER_STATES,
        tail_bytes=_LEDGER_TAIL_BYTES,
    )


def _read_head_text(path: Path, max_bytes: int = 512) -> str:
    return _HEAD_TEXT_CACHE.get(path, max_bytes=max_bytes)


def _score_capability(
    capability_id: str,
    kind: str,
    status: str,
    meta_text: str,
    ctx_tokens: set[str],
    ctx_blob: str,
) -> dict[str, Any]:
    return _score_capability_impl(
        capability_id,
        kind,
        status,
        meta_text,
        ctx_tokens,
        ctx_blob,
        token_re=_TOKEN_RE,
        stopwords=_STOPWORDS,
    )


def record_capability_event(
    repo_root: str | Path,
    *,
    stage: str,
    capability_id: str,
    execution_id: str,
    parent_event_id: str | None = None,
    provenance: str | Mapping[str, Any] | None = PROVENANCE_LIVE,
    detail: Mapping[str, Any] | None = None,
    details: Mapping[str, Any] | None = None,
    metadata: Mapping[str, Any] | None = None,
    kind: str | None = None,
) -> dict[str, Any]:
    """Record a single capability lifecycle event with 1-to-1 execution provenance."""
    return _policy_ledger_cell.record_capability_event(
        repo_root,
        stage=stage,
        capability_id=capability_id,
        execution_id=execution_id,
        parent_event_id=parent_event_id,
        provenance=provenance,
        detail=detail,
        details=details,
        metadata=metadata,
        kind=kind,
        facade=_facade(),
    )


def _is_called_from_sync_living_docs() -> bool:
    """Return True when invoked from ``scripts/sync_living_docs.py``."""
    if __name__.startswith("_fractalpus_sync_"):
        return True
    getframe = getattr(sys, "_getframe", None)
    if not callable(getframe):
        return False
    for depth in range(1, 9):
        try:
            frame = getframe(depth)
        except ValueError:
            break
        if frame.f_code.co_name == "_collect_capability_index":
            return True
        if "sync_living_docs" in str(frame.f_globals.get("__name__", "")):
            return True
        if Path(frame.f_code.co_filename).name == "sync_living_docs.py":
            return True
    return False


def _is_ops_gitignored(repo_root: Path) -> bool:
    """Fast stdlib check (no subprocesses) for whether ``.ops`` is gitignored."""
    return _is_ops_gitignored_impl(repo_root, read_text_fn=_read_text_with_bom_detection)


def _action_index_manifest(
    root: Path,
    *,
    local_ops_dir: Path,
    primary_ops_dir: Path | None,
    smartscripts_dir: Path,
    ledger_path: Path,
    receipts_path: Path,
    resolved_cfg_path: Path,
    ops_roles_dir: Path,
    skip_untracked_ops_smartscripts: bool,
    has_task_context: bool,
) -> dict[str, Any]:
    return _action_index_cell.action_index_manifest(
        root,
        local_ops_dir=local_ops_dir,
        primary_ops_dir=primary_ops_dir,
        smartscripts_dir=smartscripts_dir,
        ledger_path=ledger_path,
        receipts_path=receipts_path,
        resolved_cfg_path=resolved_cfg_path,
        ops_roles_dir=ops_roles_dir,
        skip_untracked_ops_smartscripts=skip_untracked_ops_smartscripts,
        has_task_context=has_task_context,
        facade=_facade(),
    )


def build_action_time_capability_index(
    repo_root: Path | str,
    task_context: str | dict[str, Any] | None = None,
    *,
    max_hints: int = 6,
    budget_ms: float = 50.0,
) -> dict[str, Any]:
    """Build a fast (<50ms), pure-stdlib action-time capability & SmartScript index."""
    return _action_index_cell.build_action_time_capability_index(
        repo_root,
        task_context=task_context,
        max_hints=max_hints,
        budget_ms=budget_ms,
        facade=_facade(),
    )


def _build_action_time_capability_index_uncached(
    *,
    root: Path,
    local_ops_dir: Path,
    primary_ops_dir: Path | None,
    smartscripts_dir: Path,
    skip_untracked_ops_smartscripts: bool,
    resolved_cfg_path: Path,
    ledger_path: Path,
    receipts_path: Path,
    ops_roles_dir: Path,
    task_context: str | dict[str, Any] | None,
    max_hints: int,
    budget_ms: float,
    t0: float,
) -> dict[str, Any]:
    return _action_index_cell.build_action_time_capability_index_uncached(
        root=root,
        local_ops_dir=local_ops_dir,
        primary_ops_dir=primary_ops_dir,
        smartscripts_dir=smartscripts_dir,
        skip_untracked_ops_smartscripts=skip_untracked_ops_smartscripts,
        resolved_cfg_path=resolved_cfg_path,
        ledger_path=ledger_path,
        receipts_path=receipts_path,
        ops_roles_dir=ops_roles_dir,
        task_context=task_context,
        max_hints=max_hints,
        budget_ms=budget_ms,
        t0=t0,
        facade=_facade(),
    )


def build_capability_context_packet(
    repo_root: str | Path,
    *,
    task_context: str | dict[str, Any] | None = None,
    decision_boundary: str = "",
    radar_pings: Sequence[Mapping[str, Any]] | None = None,
    max_items: int = 6,
    max_chars: int = CAPABILITY_CONTEXT_PACKET_MAX_CHARS,
) -> dict[str, Any]:
    """Build a standalone <=800-char ``CapabilityContextPacket.v1`` for a decision boundary."""
    return _action_index_cell.build_capability_context_packet(
        repo_root,
        task_context=task_context,
        decision_boundary=decision_boundary,
        radar_pings=radar_pings,
        max_items=max_items,
        max_chars=max_chars,
        facade=_facade(),
    )


def _resolve_default_plugin_root() -> Path:
    """Resolve the Fractalpus plugin root directory without leaking absolute paths in output."""
    try:
        from fractalpus._paths import get_plugin_root

        return Path(get_plugin_root()).resolve()
    except (ImportError, OSError, RuntimeError, ValueError):
        return Path(__file__).resolve().parent.parent


def _discover_skills(repo_root: Path, plugin_root: Path) -> list[dict[str, str]]:
    """Dynamically discover SKILL.md entries from plugin and repo roots, deduped by name."""
    return _discover_skills_impl(
        repo_root,
        plugin_root,
        read_text_fn=_read_text_with_bom_detection,
        parse_frontmatter_fn=_parse_yaml_frontmatter,
    )


def _discover_smartscripts(repo_root: Path, plugin_root: Path) -> list[str]:
    """Discover SmartScript pack IDs (basename/stem only, no absolute paths)."""
    return _discover_smartscripts_impl(_resolve_ops_dir(repo_root), plugin_root)


def _extract_prompt_description(path: Path) -> str:
    """Extract a short optional description from a prompt preset file without leaking paths."""
    return _extract_prompt_description_impl(
        path,
        read_text_fn=_read_text_with_bom_detection,
        parse_frontmatter_fn=_parse_yaml_frontmatter,
    )


def _discover_prompt_presets(
    repo_root: Path,
    *,
    user_prompts_dir: Path | None = None,
) -> list[dict[str, str]]:
    """Discover builtin, repo, and user prompt presets emitting only name/source/description."""
    return _surface_catalog_cell.discover_prompt_presets(
        repo_root,
        user_prompts_dir=user_prompts_dir,
        facade=_facade(),
    )


def _discover_cli_commands(plugin_root: Path) -> list[str]:
    """Dynamically discover CLI command names from ``<plugin_root>/fractalpus/commands/*_cmd.py``."""
    return _discover_cli_commands_impl(plugin_root, Path(__file__).resolve().parent)


def _summarize_capability_ledger(repo_root: Path) -> dict[str, Any]:
    """Read ``.ops/capability_ledger.json`` or ``.ops/capability_ledger.jsonl`` if present."""
    ops_json = _resolve_ops_dir(repo_root, filename="capability_ledger.json") / "capability_ledger.json"
    ops_jsonl = _resolve_ops_dir(repo_root, filename="capability_ledger.jsonl") / "capability_ledger.jsonl"
    return _summarize_capability_ledger_files_impl(
        ops_json,
        ops_jsonl,
        read_json_fn=_read_json_safe,
        read_text_fn=_read_text_with_bom_detection,
    )


def _build_recommended_untapped(
    repo_context: Mapping[str, Any],
    *,
    skills: Sequence[Mapping[str, str]],
    prompt_presets: Sequence[Mapping[str, str]],
    ledger: Mapping[str, Any],
) -> list[dict[str, str]]:
    """Recommend untapped high-leverage superpowers tailored to the repo stack and usage ledger."""
    return _surface_catalog_cell.build_recommended_untapped(
        repo_context,
        skills=skills,
        prompt_presets=prompt_presets,
        ledger=ledger,
    )


def build_surface_catalog(
    repo_root: str | Path,
    *,
    plugin_root: Path | None = None,
    user_prompts_dir: Path | None = None,
) -> dict[str, Any]:
    """Build a JSON-serializable catalog dynamically discovering Fractalpus surfaces."""
    return _surface_catalog_cell.build_surface_catalog(
        repo_root,
        plugin_root=plugin_root,
        user_prompts_dir=user_prompts_dir,
        facade=_facade(),
    )


def render_capability_compass(
    repo_root: str | Path,
    *,
    max_tokens: int = 240,
    plugin_root: Path | None = None,
) -> str:
    """Render a compact Dynamic Capability Compass guaranteed to be strictly <250 tokens."""
    return _surface_catalog_cell.render_capability_compass(
        repo_root,
        max_tokens=max_tokens,
        plugin_root=plugin_root,
        facade=_facade(),
    )


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for ``capability_discovery`` surface catalog and compass rendering."""
    import argparse

    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.capability_discovery",
        description="Dynamic Fractalpus surface catalog and compact capability compass.",
    )
    parser.add_argument("--surface-catalog", action="store_true", help="Emit JSON surface catalog.")
    parser.add_argument("--compass", action="store_true", help="Emit compact capability compass.")
    parser.add_argument("--repo-root", default=".", help="Repository root path (default: current directory).")
    parser.add_argument("--max-tokens", type=int, default=240, help="Maximum token budget for --compass (capped at 249).")
    args = parser.parse_args(argv)

    if args.surface_catalog:
        catalog = build_surface_catalog(args.repo_root)
        print(json.dumps(catalog, indent=2, sort_keys=False))
        return 0
    if args.compass:
        print(render_capability_compass(args.repo_root, max_tokens=args.max_tokens))
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
