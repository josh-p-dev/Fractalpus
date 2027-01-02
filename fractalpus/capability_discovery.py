"""Cross-harness capability discovery, primitive gap analysis, and bridge exporter.

Pure Python stdlib. Security guarantees:
- Never reads `.env`, credentials, tokens, or private files.
- Never emits machine-local usernames or absolute home/binary paths in reports.
- Generated cross-harness bridges are idempotent, managed-block scoped, and leak-free.
"""
from __future__ import annotations

import copy
import importlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.strangler_cells.capability_discovery_helpers import (
    BRIDGE_END,  # noqa: F401
    BRIDGE_START,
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
    action_index_cache_key as _action_index_cache_key,
)
from fractalpus.strangler_cells.capability_discovery_helpers import (
    assemble_capability_context_packet as _assemble_capability_context_packet,
)
from fractalpus.strangler_cells.capability_discovery_helpers import (
    atomic_write_text as _atomic_write_text,
)
from fractalpus.strangler_cells.capability_discovery_helpers import (
    bridge_target as _bridge_target,
)
from fractalpus.strangler_cells.capability_discovery_helpers import (
    deep_merge_dicts as _deep_merge_dicts,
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
    merge_managed_block as _merge_managed_block,
)
from fractalpus.strangler_cells.capability_discovery_helpers import (
    parse_ledger_summary_tail as _parse_ledger_summary_tail_impl,
)
from fractalpus.strangler_cells.capability_discovery_helpers import (
    render_capability_compass_from_catalog as _render_capability_compass_from_catalog,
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
    extract_str_list as _extract_str_list,
)
from fractalpus.strangler_cells.upgrade_and_capability_helpers import (
    normalize_provenance_and_metadata as _normalize_provenance_and_metadata_impl,
)
from fractalpus.strangler_cells.upgrade_and_capability_helpers import (
    parse_yaml_frontmatter as _parse_yaml_frontmatter,
)
from fractalpus.strangler_cells.upgrade_and_capability_helpers import (
    sanitize_provider_entry as _sanitize_provider_entry,
)
from fractalpus.strangler_cells.upgrade_and_capability_helpers import (
    score_capability as _score_capability_impl,
)
from fractalpus.strangler_cells.upgrade_and_capability_helpers import (
    tokenize_context as _tokenize_context_impl,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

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


def _load_optional_script(module_name: str) -> Any | None:
    """Load an optional plugin helper without bare ``from scripts`` imports or ``sys.path`` mutations."""
    try:
        from fractalpus._paths import load_plugin_script

        return load_plugin_script(module_name)
    except Exception:
        pass
    candidates: list[Path] = []
    try:
        from fractalpus._paths import get_scripts_dir

        candidates.append((get_scripts_dir() / f"{module_name}.py").resolve())
    except Exception:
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
        except Exception:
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

DEFAULT_BANNED_MODEL_SUBSTRINGS: tuple[str, ...] = (
    "claude",
    "anthropic",
    "opus",
    "sonnet",
    "haiku",
    "flash_lite",
    "flash-lite",
    "hydrogen",
)

_HARNESS_SPECS: dict[str, dict[str, Any]] = {
    "antigravity": {
        "binaries": ("antigravity", "ag"),
        "repo_markers": (".antigravity",),
        "home_markers": (".antigravity", ".gemini/antigravity"),
    },
    "codex": {
        "binaries": ("codex",),
        "repo_markers": (".codex",),
        "home_markers": (".codex",),
    },
    "claude-code": {
        "binaries": ("claude", "claude-code"),
        "repo_markers": (".claude", "CLAUDE.md"),
        "home_markers": (".claude",),
    },
    "cursor": {
        "binaries": ("cursor", "cursor-agent"),
        "repo_markers": (".cursor", ".cursorrules"),
        "home_markers": (".cursor",),
    },
    "gemini-cli": {
        "binaries": ("gemini", "gemini-cli"),
        "repo_markers": (".gemini", "GEMINI.md"),
        "home_markers": (".gemini",),
    },
    "opencode": {
        "binaries": ("opencode",),
        "repo_markers": (".opencode", "opencode.json"),
        "home_markers": (".opencode",),
    },
}

_TOOLCHAIN_SPECS: dict[str, tuple[str, ...]] = {
    "git": ("git",),
    "gh": ("gh",),
    "python": ("python", "python3"),
    "pytest": ("pytest",),
    "cargo": ("cargo",),
    "node": ("node",),
    "npm": ("npm",),
    "uv": ("uv",),
    "docker": ("docker",),
    "rustc": ("rustc",),
}

_PRIORITY_ORDER = {"p0": 0, "p1": 1, "p2": 2}


_JSON_CACHE = MtimeJsonCache(max_entries=128)
_CAPABILITY_INDEX_CACHE = CapabilityIndexCache(max_entries=64)
_SURFACE_CATALOG_CACHE = CapabilityIndexCache(max_entries=32)


def _read_json_safe(path: Path) -> dict[str, Any]:
    return _JSON_CACHE.get(path)


def _normalize_git_repo_root(repo_root: Path) -> Path:
    """Normalize a path inside a git repository or linked worktree to its top-level root."""
    cur = Path(repo_root).expanduser().resolve()
    if cur.is_file():
        cur = cur.parent
    for anc in (cur, *cur.parents):
        if (anc / ".git").exists():
            return anc
    if os.environ.get("GIT_DIR") or os.environ.get("GIT_WORK_TREE"):
        try:
            proc = subprocess.run(
                ["git", "-C", str(cur), "rev-parse", "--show-toplevel"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return Path(proc.stdout.strip()).resolve()
        except (OSError, subprocess.SubprocessError):
            pass
    return cur


_PRIMARY_REPO_ROOT_CACHE: dict[tuple[str, int | None, str], Path | None] = {}


def _resolve_primary_repo_root_safe(repo_root: Path) -> Path | None:
    """Resolve the primary repo root for a linked worktree, if applicable."""
    norm_root = _normalize_git_repo_root(repo_root)
    dot_git = norm_root / ".git"
    git_dir_env = os.environ.get("GIT_DIR") or ""
    if not dot_git.is_file() and not git_dir_env:
        return None
    try:
        dot_git_mtime_ns: int | None = dot_git.stat().st_mtime_ns
    except OSError:
        dot_git_mtime_ns = None
    cache_key = (str(norm_root), dot_git_mtime_ns, git_dir_env)
    if cache_key in _PRIMARY_REPO_ROOT_CACHE:
        return _PRIMARY_REPO_ROOT_CACHE[cache_key]

    result: Path | None = None
    primary_fn = getattr(_config_loader, "resolve_primary_repo_root", None) if _config_loader is not None else None
    if callable(primary_fn):
        try:
            primary = primary_fn(norm_root)
            if primary is not None:
                p = Path(primary).resolve()
                if p != norm_root and p.is_dir():
                    result = p
        except Exception:
            pass
    if result is None and dot_git.is_file():
        try:
            proc = subprocess.run(
                ["git", "-C", str(norm_root), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            if proc.returncode == 0 and proc.stdout.strip():
                raw_common = Path(proc.stdout.strip())
                common_dir = raw_common.resolve() if raw_common.is_absolute() else (norm_root / raw_common).resolve()
                if common_dir.is_dir() and common_dir.name == ".git":
                    candidate = common_dir.parent
                    if candidate != norm_root and (candidate / ".git").is_dir():
                        result = candidate
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    if len(_PRIMARY_REPO_ROOT_CACHE) >= 128:
        _PRIMARY_REPO_ROOT_CACHE.clear()
    _PRIMARY_REPO_ROOT_CACHE[cache_key] = result
    return result


def _resolve_ops_dir(repo_root: Path, *, filename: str | None = None) -> Path:
    """Resolve ``.ops/`` for a repo or linked worktree, preferring worktree-local overrides.

    Uses ``fractalpus.config_loader.resolve_ops_root`` when available; otherwise falls back
    to worktree-aware ``--git-common-dir`` / ``resolve_primary_repo_root`` resolution.
    """
    norm_root = _normalize_git_repo_root(Path(repo_root).expanduser().resolve())
    local_ops = norm_root / ".ops"
    if not (norm_root / ".git").is_file() and not os.environ.get("GIT_DIR"):
        return local_ops

    external_resolver = getattr(_config_loader, "resolve_ops_root", None) if _config_loader is not None else None
    if callable(external_resolver):
        try:
            resolved = external_resolver(norm_root, filename=filename)
            if resolved is not None:
                return Path(resolved)
        except Exception:
            pass

    if filename is not None and (local_ops / filename).exists():
        return local_ops

    primary_root = _resolve_primary_repo_root_safe(norm_root)
    if primary_root is not None:
        primary_ops = primary_root / ".ops"
        if filename is not None:
            if (primary_ops / filename).exists():
                return primary_ops
        else:
            if not local_ops.is_dir() and primary_ops.is_dir():
                return primary_ops
            if local_ops.is_dir():
                return local_ops

    return local_ops


def _read_effective_ops_config(repo_root: Path) -> dict[str, Any]:
    """Read ``.ops/fractalpus.json``, merging primary and worktree-local overrides if both exist."""
    norm_root = _normalize_git_repo_root(Path(repo_root).expanduser().resolve())
    resolved_ops = _resolve_ops_dir(norm_root, filename="fractalpus.json")
    resolved_cfg = _read_json_safe(resolved_ops / "fractalpus.json")
    primary_root = _resolve_primary_repo_root_safe(norm_root)
    if primary_root is not None and resolved_ops == norm_root / ".ops":
        primary_cfg = _read_json_safe(primary_root / ".ops" / "fractalpus.json")
        if primary_cfg and resolved_cfg:
            return _deep_merge_dicts(primary_cfg, resolved_cfg)
        return resolved_cfg or primary_cfg
    return resolved_cfg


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
    subs: list[str] | None = None
    global_allow: set[str] = set()
    provider_allow: dict[str, set[str]] = {}

    if isinstance(banned_models, (list, tuple)) and not isinstance(banned_models, (str, bytes)):
        return tuple(_extract_str_list(banned_models)), frozenset(), {}

    if isinstance(banned_models, dict):
        raw_mode = banned_models.get("mode")
        mode = str(raw_mode).strip().lower() if isinstance(raw_mode, str) else None
        has_explicit_univ = (
            "universal_substrings" in banned_models
            and banned_models.get("universal_substrings") is not None
        )
        if has_explicit_univ and mode != "merge":
            subs = _extract_str_list(banned_models.get("universal_substrings"))
            layer_for_rest = {k: v for k, v in banned_models.items() if k != "universal_substrings"}
            layer_for_rest["mode"] = "merge"
            subs = _apply_banned_policy_layer(subs, global_allow, provider_allow, layer_for_rest)
            return (
                tuple(subs) if subs is not None else DEFAULT_BANNED_MODEL_SUBSTRINGS,
                frozenset(global_allow),
                {k: frozenset(v) for k, v in provider_allow.items()},
            )

    plugin_cfg_path = _get_plugin_config_path()
    plugin_cfg = _read_json_safe(plugin_cfg_path)
    if "banned_models" in plugin_cfg:
        bm = plugin_cfg.get("banned_models")
        if isinstance(bm, dict) and isinstance(bm.get("universal_substrings"), (list, tuple, set)):
            subs = _extract_str_list(bm.get("universal_substrings"))
            subs = _apply_banned_policy_layer(
                subs,
                global_allow,
                provider_allow,
                {k: v for k, v in bm.items() if k != "universal_substrings"},
            )
        elif isinstance(bm, (list, tuple)):
            subs = _extract_str_list(bm)

    if repo_root is not None:
        norm_root = _normalize_git_repo_root(Path(repo_root).expanduser().resolve())
        repo_cfg_path = norm_root / "fractalpus.config.json"
        if repo_cfg_path != plugin_cfg_path and repo_cfg_path.is_file():
            repo_cfg = _read_json_safe(repo_cfg_path)
            if "banned_models" in repo_cfg:
                subs = _apply_banned_policy_layer(
                    subs, global_allow, provider_allow, repo_cfg.get("banned_models")
                )
        ops_cfg = _read_effective_ops_config(norm_root)
        if "banned_models" in ops_cfg:
            subs = _apply_banned_policy_layer(
                subs, global_allow, provider_allow, ops_cfg.get("banned_models")
            )

    if isinstance(banned_models, dict):
        subs = _apply_banned_policy_layer(subs, global_allow, provider_allow, banned_models)

    effective_subs = tuple(subs) if subs is not None else DEFAULT_BANNED_MODEL_SUBSTRINGS
    return (
        effective_subs,
        frozenset(global_allow),
        {k: frozenset(v) for k, v in provider_allow.items()},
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
    """Deep-copy peer reviewer metadata and scrub banned ``default_model`` values on disabled providers.

    Handles both summary dicts (with ``providers`` and/or top-level provider dicts)
    and bare provider maps. Explicitly ``enabled: True`` opt-in providers are untouched.
    """
    out = copy.deepcopy(peer_reviewers)
    if not isinstance(out, dict):
        return out
    banned_subs, global_allow, provider_allow = _resolve_effective_banned_policy(
        repo_root=repo_root,
        banned_models=banned_models,
    )
    if not banned_subs:
        return out
    providers_map = out.get("providers")
    if isinstance(providers_map, dict):
        for prov_name, prov_info in providers_map.items():
            if isinstance(prov_info, dict):
                _sanitize_provider_entry(
                    str(prov_name), prov_info, banned_subs, global_allow, provider_allow
                )
    for key, val in out.items():
        if key == "providers" or not isinstance(val, dict):
            continue
        if "enabled" in val or "default_model" in val:
            _sanitize_provider_entry(
                str(key), val, banned_subs, global_allow, provider_allow
            )
    return out


scrub_banned_models_from_peer_reviewers = sanitize_peer_reviewers_metadata


def resolve_repo_config_version(repo_root: Path) -> dict[str, str]:
    """Resolve config and lock version metadata via worktree-aware ``.ops/`` inheritance."""
    norm_root = _normalize_git_repo_root(Path(repo_root).expanduser().resolve())
    cfg = _read_effective_ops_config(norm_root)
    lock_ops = _resolve_ops_dir(norm_root, filename="fractalpus.lock.json")
    lock = _read_json_safe(lock_ops / "fractalpus.lock.json")

    schema_ver = str(cfg.get("schema_version") or "").strip()
    lock_ver = str(
        lock.get("installed_version")
        or lock.get("lock_version")
        or lock.get("version")
        or ""
    ).strip()
    lock_schema_ver = str(lock.get("schema_version") or "").strip()

    return {
        "schema_version": schema_ver,
        "lock_version": lock_ver,
        "lock_schema_version": lock_schema_ver,
    }


def probe_worktree_gc_subsystem(
    repo_root: Path | None = None,
    *,
    find_spec: Callable[[str], Any] = importlib.util.find_spec,
) -> dict[str, Any]:
    """Probe wheel-safe availability of the packaged ``fractalpus.worktree_ops`` subsystem."""
    _ = repo_root
    spec = None
    try:
        spec = find_spec("fractalpus.worktree_ops")
    except (ImportError, ValueError, ModuleNotFoundError):
        spec = None
    sibling_exists = (Path(__file__).resolve().parent / "worktree_ops.py").is_file()
    available = spec is not None or sibling_exists
    return {
        "available": available,
        "enabled": available,
        "host_supported": True,
        "reason": "module present" if available else "module not found",
        "module": "fractalpus.worktree_ops",
    }


def _has_python_source(
    repo_root: Path,
    *,
    max_depth: int = 3,
    max_entries: int = 2000,
) -> bool:
    """Return True if any Python manifest or ``.py`` file exists within bounded limits."""
    return _scan_repo_languages(repo_root, max_depth=max_depth, max_entries=max_entries)["python"]


def _detect_repo_signals(repo_root: Path) -> dict[str, Any]:
    workflows_dir = repo_root / ".github" / "workflows"
    workflow_files: list[str] = []
    if workflows_dir.is_dir():
        workflow_files = sorted(
            p.name
            for p in workflows_dir.iterdir()
            if p.is_file() and p.suffix in {".yml", ".yaml"}
        )

    lang_flags = _scan_repo_languages(repo_root)
    is_python = lang_flags["python"]
    is_rust = lang_flags["rust"]
    is_node = lang_flags["node_ts"]
    is_go = lang_flags["go"]

    languages: list[str] = []
    if is_python:
        languages.append("python")
    if is_rust:
        languages.append("rust")
    if is_node:
        languages.append("node_ts")
    if is_go:
        languages.append("go")

    has_ops_config = (_resolve_ops_dir(repo_root, filename="fractalpus.json") / "fractalpus.json").is_file()
    has_agents_md = (repo_root / "AGENTS.md").is_file()
    has_graveyard = (_resolve_ops_dir(repo_root, filename="graveyard.jsonl") / "graveyard.jsonl").is_file()
    has_routing_ledger = (_resolve_ops_dir(repo_root, filename="routing_ledger.jsonl") / "routing_ledger.jsonl").is_file()

    return {
        "languages": languages,
        "python": is_python,
        "rust": is_rust,
        "node_ts": is_node,
        "go": is_go,
        "github_actions": bool(workflow_files),
        "workflow_count": len(workflow_files),
        "workflow_files": workflow_files,
        "fractalpus_cartridge": has_ops_config and has_agents_md,
        "has_ops_config": has_ops_config,
        "has_agents_md": has_agents_md,
        "has_graveyard": has_graveyard,
        "has_routing_ledger": has_routing_ledger,
    }


def get_organ_activation_summary(
    repo_root: Path,
    *,
    include_subpackage_wiring: bool = True,
) -> dict[str, Any]:
    """Return a compact JSON-serializable summary of core organ runtime activation."""
    try:
        from fractalpus import organ_activation_audit  # type: ignore[import-not-found]
    except ImportError:
        return {
            "available": False,
            "ok": None,
            "summary": {},
            "failing_organs": [],
            "error": "organ_activation_audit module unavailable",
        }
    try:
        fast_ids: list[str] = []
        if not include_subpackage_wiring:
            fast_ids = [
                str(o["id"])
                for o in getattr(organ_activation_audit, "ORGANS_REGISTRY", ())
                if isinstance(o, dict) and o.get("id") and o.get("id") != "subpackage_wiring_coverage"
            ]
        if fast_ids:
            try:
                report = organ_activation_audit.run_organ_activation_audit(
                    repo_root=Path(repo_root),
                    include_downstream_init=False,
                    organ_ids=fast_ids,
                )
            except TypeError:
                report = organ_activation_audit.run_organ_activation_audit(
                    repo_root=Path(repo_root),
                    include_downstream_init=False,
                )
        else:
            report = organ_activation_audit.run_organ_activation_audit(
                repo_root=Path(repo_root),
                include_downstream_init=False,
            )
    except Exception as exc:
        return {
            "available": True,
            "ok": None,
            "summary": {},
            "failing_organs": [],
            "error": f"{type(exc).__name__}: {exc}",
        }
    if not isinstance(report, dict):
        return {
            "available": True,
            "ok": None,
            "summary": {},
            "failing_organs": [],
            "error": f"unexpected report type: {type(report).__name__}",
        }
    raw_summary = report.get("summary")
    summary = dict(raw_summary) if isinstance(raw_summary, dict) else {}
    raw_failing = report.get("failing_organs")
    failing_organs = (
        [str(oid) for oid in raw_failing if oid]
        if isinstance(raw_failing, list)
        else []
    )
    elapsed_ms = report.get("elapsed_ms")
    return {
        "available": True,
        "ok": bool(report.get("ok")) if report.get("ok") is not None else None,
        "summary": summary,
        "failing_organs": failing_organs,
        "elapsed_ms": elapsed_ms if isinstance(elapsed_ms, (int, float)) else None,
    }


_PROBE_SECTION_JOIN_TIMEOUT_S = 15.0


def _fast_which_available(candidates: set[str]) -> set[str]:
    """Return the subset of ``candidates`` found as executables on ``PATH``."""
    if not candidates:
        return set()
    is_windows = os.name == "nt"
    if is_windows:
        target_map: dict[str, set[str]] = {}
        for c in candidates:
            target_map.setdefault(c.lower(), set()).add(c)
        raw_pathext = os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD")
        pathext_set = {ext.strip().lower() for ext in raw_pathext.split(os.pathsep) if ext.strip()}
    else:
        target_map = {c: {c} for c in candidates}
        pathext_set = set()

    found: set[str] = set()
    remaining_keys = set(target_map.keys())
    path_dirs = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    if is_windows and "NoDefaultCurrentDirectoryInExePath" not in os.environ:
        path_dirs.insert(0, os.getcwd())
    seen_dirs: set[str] = set()

    for raw_dir in path_dirs:
        if not remaining_keys:
            break
        dir_key = raw_dir.lower() if is_windows else raw_dir
        if dir_key in seen_dirs:
            continue
        seen_dirs.add(dir_key)
        try:
            with os.scandir(raw_dir) as it:
                for entry in it:
                    name = entry.name
                    if is_windows:
                        low = name.lower()
                        matched_key: str | None = None
                        if low in remaining_keys:
                            matched_key = low
                        else:
                            dot_idx = low.rfind(".")
                            if dot_idx > 0 and low[dot_idx:] in pathext_set and low[:dot_idx] in remaining_keys:
                                matched_key = low[:dot_idx]
                        if matched_key is None:
                            continue
                        try:
                            if entry.is_file():
                                found.update(target_map[matched_key])
                                remaining_keys.discard(matched_key)
                                if not remaining_keys:
                                    return found
                        except OSError:
                            continue
                    elif name in remaining_keys:
                        try:
                            if entry.is_file() and os.access(entry.path, os.X_OK):
                                found.update(target_map[name])
                                remaining_keys.discard(name)
                                if not remaining_keys:
                                    return found
                        except OSError:
                            continue
        except OSError:
            continue
    return found


def _discover_harness_binary_extra(name: str) -> str | None:
    """Discover harness binaries outside PATH using peer_reviewer rules."""
    if name == "codex":
        env_p = os.environ.get("CODEX_CLI_PATH", "").strip()
        if env_p and Path(env_p).is_file():
            return Path(env_p).stem if os.name == "nt" else Path(env_p).name
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            codex_bin_dir = Path(local_app_data) / "OpenAI" / "Codex" / "bin"
            if codex_bin_dir.is_dir():
                try:
                    for p in codex_bin_dir.glob("*/codex.exe"):
                        if p.is_file():
                            return "codex"
                except OSError:
                    pass
    elif name == "claude-code":
        env_p = os.environ.get("CLAUDE_CLI_PATH", "").strip()
        if env_p and Path(env_p).is_file():
            return Path(env_p).stem if os.name == "nt" else Path(env_p).name
    return None


def probe_environment(
    repo_root: Path,
    *,
    probe_bin: Callable[[str], str | None] = shutil.which,
    home_dir: Path | None = None,
    include_organ_activation: bool = True,
    include_subpackage_wiring: bool = True,
) -> dict[str, Any]:
    """Probe available agent harnesses, developer toolchains, and repo signals.

    Never reads secrets/credentials and never emits absolute machine or home paths.
    """
    t_total = time.perf_counter()
    root = Path(repo_root).expanduser().resolve()
    home = Path(home_dir).expanduser().resolve() if home_dir is not None else Path.home()

    section_elapsed_ms: dict[str, float] = {
        "harnesses": 0.0,
        "toolchains": 0.0,
        "repo_signals": 0.0,
        "repo_config_version": 0.0,
        "subsystems": 0.0,
        "organ_activation": 0.0,
    }
    section_results: dict[str, Any] = {}
    threads: list[tuple[str, threading.Thread]] = []

    def _run_section(name: str, fn: Callable[[], Any]) -> None:
        t0 = time.perf_counter()
        try:
            section_results[name] = fn()
        except Exception as exc:
            if name == "organ_activation":
                section_results[name] = {
                    "available": True,
                    "ok": None,
                    "summary": {},
                    "failing_organs": [],
                    "error": f"{type(exc).__name__}: {exc}",
                }
            else:
                section_results[name] = {"__error__": exc}
        finally:
            section_elapsed_ms[name] = round((time.perf_counter() - t0) * 1000.0, 2)

    def _start_section(name: str, fn: Callable[[], Any]) -> None:
        t = threading.Thread(
            target=_run_section,
            args=(name, fn),
            name=f"probe_{name}",
            daemon=True,
        )
        t.start()
        threads.append((name, t))

    _start_section("repo_signals", lambda: _detect_repo_signals(root))
    _start_section("repo_config_version", lambda: resolve_repo_config_version(root))
    _start_section("subsystems", lambda: {"worktree_gc": probe_worktree_gc_subsystem(root)})
    if include_organ_activation:
        _start_section(
            "organ_activation",
            lambda: get_organ_activation_summary(
                root,
                include_subpackage_wiring=include_subpackage_wiring,
            ),
        )

    # Deduplicate binary lookups across harnesses and toolchains.
    # For the default ``shutil.which`` prober, perform a single PATH scandir pass;
    # for custom callables (e.g. unit test mocks), invoke sequentially with caching
    # so non-thread-safe mocks remain completely safe.
    bin_cache: dict[str, str | None] = {}
    fast_found: set[str] | None = None
    if probe_bin is shutil.which:
        all_candidates: set[str] = set()
        for spec in _HARNESS_SPECS.values():
            all_candidates.update(spec["binaries"])
        for candidates in _TOOLCHAIN_SPECS.values():
            all_candidates.update(candidates)
        fast_found = _fast_which_available(all_candidates)

    def _probe_bin_cached(candidate: str) -> bool:
        if fast_found is not None:
            return candidate in fast_found
        if candidate not in bin_cache:
            bin_cache[candidate] = probe_bin(candidate)
        return bool(bin_cache[candidate])

    t_harnesses = time.perf_counter()
    harnesses: dict[str, dict[str, Any]] = {}
    for name, spec in _HARNESS_SPECS.items():
        found_bin: str | None = None
        for candidate in spec["binaries"]:
            if _probe_bin_cached(candidate):
                found_bin = candidate
                break
        if found_bin is None and probe_bin is shutil.which:
            found_bin = _discover_harness_binary_extra(name)
        repo_markers = [m for m in spec["repo_markers"] if (root / m).exists()]
        home_markers = [m for m in spec["home_markers"] if (home / m).exists()]
        detected = bool(found_bin or repo_markers or home_markers)
        harnesses[name] = {
            "detected": detected,
            "binary_available": found_bin is not None,
            "binary_name": found_bin,
            "repo_markers": sorted(repo_markers),
            "home_markers_present": sorted(home_markers),
        }
    section_elapsed_ms["harnesses"] = round((time.perf_counter() - t_harnesses) * 1000.0, 2)

    t_toolchains = time.perf_counter()
    toolchains: dict[str, dict[str, Any]] = {}
    for name, candidates in _TOOLCHAIN_SPECS.items():
        found_bin = None
        for candidate in candidates:
            if _probe_bin_cached(candidate):
                found_bin = candidate
                break
        toolchains[name] = {
            "available": found_bin is not None,
            "binary_name": found_bin,
        }
    section_elapsed_ms["toolchains"] = round((time.perf_counter() - t_toolchains) * 1000.0, 2)

    deadline = time.perf_counter() + _PROBE_SECTION_JOIN_TIMEOUT_S
    for name, t in threads:
        remaining = max(0.0, deadline - time.perf_counter())
        t.join(timeout=remaining)
        if t.is_alive():
            if name == "organ_activation":
                section_results[name] = {
                    "available": True,
                    "ok": None,
                    "summary": {},
                    "failing_organs": [],
                    "error": f"timed out after {_PROBE_SECTION_JOIN_TIMEOUT_S:.1f}s",
                }
            elif name == "repo_config_version":
                section_results[name] = {
                    "schema_version": "",
                    "lock_version": "",
                    "lock_schema_version": "",
                }
            elif name == "subsystems":
                section_results[name] = {}
            elif name == "repo_signals":
                section_results[name] = {
                    "languages": [],
                    "python": False,
                    "rust": False,
                    "node_ts": False,
                    "go": False,
                    "github_actions": False,
                    "workflow_count": 0,
                    "workflow_files": [],
                    "fractalpus_cartridge": False,
                    "has_ops_config": False,
                    "has_agents_md": False,
                    "has_graveyard": False,
                    "has_routing_ledger": False,
                }
            section_elapsed_ms[name] = round(
                max(section_elapsed_ms.get(name, 0.0), _PROBE_SECTION_JOIN_TIMEOUT_S * 1000.0),
                2,
            )

    for key in ("repo_signals", "repo_config_version", "subsystems"):
        val = section_results.get(key)
        if isinstance(val, dict) and "__error__" in val:
            raise val["__error__"]

    repo_signals = section_results["repo_signals"]
    repo_config_version = section_results["repo_config_version"]
    subsystems = section_results["subsystems"]
    detected_harnesses = sorted(k for k, v in harnesses.items() if v["detected"])
    available_toolchains = sorted(k for k, v in toolchains.items() if v["available"])

    organ_activation = (
        section_results["organ_activation"]
        if include_organ_activation
        else {"available": True, "skipped": True, "reason": "fast_mode"}
    )
    elapsed_ms = round((time.perf_counter() - t_total) * 1000.0, 2)

    return {
        "schema_version": "1.0",
        "elapsed_ms": elapsed_ms,
        "section_elapsed_ms": section_elapsed_ms,
        "repo_name": root.name,
        "repo_config_version": repo_config_version,
        "harnesses": harnesses,
        "detected_harnesses": detected_harnesses,
        "toolchains": toolchains,
        "available_toolchains": available_toolchains,
        "repo_signals": repo_signals,
        "subsystems": subsystems,
        "organ_activation": organ_activation,
    }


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
    root = Path(repo_root).expanduser().resolve()
    probe = env_probe if isinstance(env_probe, dict) else probe_environment(root)
    signals = probe.get("repo_signals") if isinstance(probe.get("repo_signals"), dict) else _detect_repo_signals(root)
    cfg = _read_effective_ops_config(root)
    agents_text = ""
    agents_path = root / "AGENTS.md"
    if agents_path.is_file():
        try:
            agents_text = _read_text_with_bom_detection(agents_path).lower()
        except OSError:
            agents_text = ""
    workflow_files = list(signals.get("workflow_files") or [])
    wf_blob = _workflow_text_blob(root, workflow_files)

    gaps: list[dict[str, Any]] = []

    def _add(
        priority: str,
        primitive: str,
        status: str,
        rationale: str,
        evidence: str,
        recommended_command: str,
    ) -> None:
        gaps.append(
            {
                "priority": priority,
                "primitive": primitive,
                "status": status,
                "rationale": rationale,
                "evidence": evidence,
                "recommended_command": recommended_command,
            }
        )

    # 1. oss_shield
    if "oss-shield" in wf_blob or "oss_shield" in wf_blob:
        _add(
            "p2",
            "oss_shield",
            "configured",
            "OSS leakage shield is wired in GitHub Actions workflows.",
            "workflow references oss-shield",
            "fractalpus oss-shield",
        )
    else:
        _add(
            "p0",
            "oss_shield",
            "missing",
            "No CI workflow runs OSS leakage shield checks against secrets or local paths.",
            "not found in .github/workflows/",
            "fractalpus oss-shield",
        )

    # 2. symbol_guard
    if "symbol_guard" in wf_blob or "symbol_guard" in agents_text or (cfg.get("symbol_guard") or {}).get("enabled"):
        _add(
            "p2",
            "symbol_guard",
            "configured",
            "symbol_guard is referenced in repo configuration or workflows.",
            "configured in AGENTS.md/.ops/fractalpus.json/workflows",
            "fractalpus doctor",
        )
    else:
        _add(
            "p1",
            "symbol_guard",
            "under_utilized",
            "No symbol_guard reference found to guard public API signatures across PRs.",
            "not referenced in .ops/fractalpus.json or AGENTS.md",
            "fractalpus doctor",
        )

    # 3. worktree_gc (implemented in fractalpus/worktree_ops.py)
    wt_gc_ops = _resolve_ops_dir(root, filename="worktree_gc.json")
    if "worktree" in wf_blob or (wt_gc_ops / "worktree_gc.json").is_file():
        _add(
            "p2",
            "worktree_gc",
            "configured",
            "Worktree garbage collection (fractalpus/worktree_ops.py) is active or configured.",
            "worktree gc configuration present",
            "fractalpus worktree gc --dry-run",
        )
    else:
        _add(
            "p2",
            "worktree_gc",
            "under_utilized",
            "Run periodic worktree garbage collection (fractalpus/worktree_ops.py) to prevent stale checkout buildup.",
            "no worktree gc marker found",
            "fractalpus worktree gc --dry-run",
        )

    # 4. merge_train
    mt_cfg = cfg.get("merge_train") if isinstance(cfg.get("merge_train"), dict) else {}
    if mt_cfg.get("enabled") is True:
        _add(
            "p2",
            "merge_train",
            "configured",
            "Merge train is enabled in .ops/fractalpus.json.",
            "merge_train.enabled=true",
            "fractalpus ship --help",
        )
    else:
        _add(
            "p1",
            "merge_train",
            "missing",
            "Merge train is not enabled in .ops/fractalpus.json for serialized PR verification.",
            "merge_train.enabled not true",
            "fractalpus init --repo .",
        )

    # 5. eval_firewall
    if "eval_firewall" in wf_blob or (cfg.get("eval_firewall") or {}).get("enabled"):
        _add(
            "p2",
            "eval_firewall",
            "configured",
            "Eval firewall is enabled for automated regression gating.",
            "eval_firewall configured",
            "fractalpus ci-local",
        )
    else:
        _add(
            "p1",
            "eval_firewall",
            "under_utilized",
            "Eval firewall is not explicitly configured in repo config or CI.",
            "not found in .ops/fractalpus.json or workflows",
            "fractalpus ci-local",
        )

    # 6. budget_ledger
    budget_ops = _resolve_ops_dir(root, filename="budget_ledger.jsonl")
    if (budget_ops / "budget_ledger.jsonl").is_file() or (cfg.get("budget_ledger") or {}).get("enabled"):
        _add(
            "p2",
            "budget_ledger",
            "configured",
            "BudgetLedger telemetry is active in .ops/.",
            ".ops/budget_ledger.jsonl or config present",
            "fractalpus metrics",
        )
    else:
        _add(
            "p2",
            "budget_ledger",
            "under_utilized",
            "No BudgetLedger file detected for cross-wave cost and token tracking.",
            ".ops/budget_ledger.jsonl absent",
            "fractalpus metrics",
        )

    # 7. polyglot_onboard
    languages = list(signals.get("languages") or [])
    if len(languages) > 1 and not signals.get("has_ops_config"):
        _add(
            "p0",
            "polyglot_onboard",
            "missing",
            f"Multi-language repo ({', '.join(languages)}) lacks .ops/fractalpus.json cartridge.",
            f"languages={','.join(languages)}",
            "fractalpus onboard --repo .",
        )
    elif not signals.get("fractalpus_cartridge"):
        _add(
            "p0",
            "polyglot_onboard",
            "missing",
            "Repository is missing core Fractalpus cartridge files (.ops/fractalpus.json and/or AGENTS.md).",
            f"has_ops_config={signals.get('has_ops_config')}, has_agents_md={signals.get('has_agents_md')}",
            "fractalpus onboard --repo .",
        )

    # 8. cross_harness_bridges
    bridge_files = [
        p
        for p in (
            root / ".codex" / "instructions.md",
            root / "CLAUDE.md",
            root / ".cursor" / "rules" / "fractalpus.mdc",
        )
        if p.is_file() and BRIDGE_START in _read_text_with_bom_detection(p)
    ]
    if bridge_files:
        _add(
            "p2",
            "cross_harness_bridges",
            "configured",
            f"{len(bridge_files)} managed cross-harness bridge(s) present.",
            ", ".join(p.relative_to(root).as_posix() for p in bridge_files),
            "fractalpus discover --export-bridges --check",
        )
    else:
        _add(
            "p1",
            "cross_harness_bridges",
            "missing",
            "No managed cross-harness bridges found for Codex, Claude Code, or Cursor.",
            "no FRACTALPUS:BRIDGE markers in repo",
            "fractalpus discover --export-bridges",
        )

    # 9. gh_visual_qa (Ghost Hands)
    gh_ops = _resolve_ops_dir(root, filename="ghost_hands.json")
    gh_cfg = cfg.get("ghost_hands") or cfg.get("ghost_hands") or {}
    if gh_cfg.get("enabled") or (gh_ops / "ghost_hands.json").is_file():
        _add(
            "p2",
            "gh_visual_qa",
            "configured",
            "Ghost Hands visual QA is configured for desktop/window verification.",
            "ghost_hands config present",
            "fractalpus hands status",
        )
    else:
        _add(
            "p2",
            "gh_visual_qa",
            "under_utilized",
            "Ghost Hands visual QA is not configured (optional unless verifying desktop/GUI apps).",
            "no ghost_hands config in .ops/fractalpus.json",
            "fractalpus hands status",
        )

    gaps.sort(key=lambda item: (_PRIORITY_ORDER.get(item["priority"], 99), item["primitive"]))
    return gaps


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
    """Generate, preview, or drift-check managed cross-harness bridges.

    Returns a dict with ``ok``, ``exit_code``, ``actions``, ``up_to_date``,
    ``drifted``, ``missing``, and ``generic_ok``.
    """
    root = Path(repo_root).expanduser().resolve()
    targets = _resolve_requested_harnesses(root, harnesses)

    actions: list[dict[str, Any]] = []
    up_to_date: list[str] = []
    drifted: list[str] = []
    missing: list[str] = []
    generic_ok = True

    for h in targets:
        if h == "generic":
            agents_path = root / "AGENTS.md"
            present = agents_path.is_file()
            generic_ok = present
            rel = "AGENTS.md"
            if present:
                up_to_date.append(rel)
                actions.append({"harness": "generic", "path": rel, "status": "up_to_date"})
            else:
                missing.append(rel)
                actions.append({"harness": "generic", "path": rel, "status": "missing"})
            continue

        target_path, header = _bridge_target(root, h)
        rel = target_path.relative_to(root).as_posix()
        existed = target_path.is_file()
        existing_text = _read_text_with_bom_detection(target_path) if existed else ""
        desired_text = _merge_managed_block(existing_text, header=header)

        if not existed:
            missing.append(rel)
            status = "create"
        elif existing_text != desired_text:
            drifted.append(rel)
            status = "update"
        else:
            up_to_date.append(rel)
            status = "up_to_date"

        if status != "up_to_date" and not dry_run and not check:
            _atomic_write_text(target_path, desired_text)
            actions.append({"harness": h, "path": rel, "status": f"written:{status}"})
        else:
            actions.append({"harness": h, "path": rel, "status": status})

    if check:
        has_drift = bool(missing or drifted)
        return {
            "ok": not has_drift,
            "exit_code": 2 if has_drift else 0,
            "mode": "check",
            "harnesses": targets,
            "generic_ok": generic_ok,
            "up_to_date": up_to_date,
            "drifted": drifted,
            "missing": missing,
            "actions": actions,
        }

    return {
        "ok": True,
        "exit_code": 0,
        "mode": "dry_run" if dry_run else "write",
        "harnesses": targets,
        "generic_ok": generic_ok,
        "up_to_date": up_to_date,
        "drifted": drifted,
        "missing": missing,
        "actions": actions,
    }


_LEDGER_STATES = (
    "available",
    "enabled",
    "discovered",
    "selected",
    "invoked",
    "executed",
    "effective",
    "verified",
)
PROVENANCE_LIVE: str = "live_execution"
PROVENANCE_SYNTHETIC: str = "synthetic_test"
PROVENANCE_UNKNOWN: str = "unknown"
VALID_PROVENANCES: frozenset[str] = frozenset({PROVENANCE_LIVE, PROVENANCE_SYNTHETIC})
_NON_LIVE_FLAGS: tuple[str, ...] = ("dry_run", "fixture", "synthetic_test")
_NON_LIVE_SOURCES: frozenset[str] = frozenset({
    PROVENANCE_SYNTHETIC,
    PROVENANCE_UNKNOWN,
    "dry_run",
    "fixture",
    "test",
    "mock",
    "stub",
})
_LEDGER_TAIL_BYTES = 262_144  # 256 KB tail-bounded read for <50ms lookup
_LEDGER_CACHE = LedgerSummaryCache(max_entries=32)
_TOKEN_RE = re.compile(r"[a-z0-9_]{2,}")
_STOPWORDS: frozenset[str] = frozenset(
    {
        "of", "and", "the", "vs", "to", "in", "for", "a", "an", "on", "at", "by",
        "with", "from", "as", "is", "are", "be", "or", "it", "this", "that",
        "was", "were", "been", "being", "have", "has", "had", "do", "does",
        "did", "but", "if", "not", "no", "so", "than", "too", "very", "can",
        "will", "just", "into", "out", "up", "down", "about", "over", "under",
        "also", "its", "our", "your", "their", "my", "we", "you", "they",
        "he", "she",
    }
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
    out = dict(record)
    raw_prov = out.get("provenance")
    raw_detail = out.get("detail") if isinstance(out.get("detail"), Mapping) else None
    raw_details = out.get("details") if isinstance(out.get("details"), Mapping) else None
    raw_metadata = out.get("metadata") if isinstance(out.get("metadata"), Mapping) else None
    canonical_prov, merged_meta = _normalize_provenance_and_metadata(
        raw_prov if isinstance(raw_prov, (str, Mapping)) else None,
        detail=raw_detail,
        details=raw_details,
        metadata=raw_metadata,
        promote_legacy_dict_to_live=False,
    )
    out["provenance"] = canonical_prov
    if merged_meta or "detail" in out or "metadata" in out:
        out["detail"] = merged_meta
        out["metadata"] = dict(merged_meta)
    state = out.get("state") or out.get("stage") or out.get("status")
    if isinstance(state, str) and state.strip():
        norm_state = state.strip()
        out.setdefault("state", norm_state)
        out.setdefault("stage", norm_state)
    return out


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


_HEAD_TEXT_CACHE = HeadTextCache(max_entries=256)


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
    """Record a single capability lifecycle event with 1-to-1 execution provenance.

    Validates ``stage`` against the 8 canonical states, assigns a distinct ``event_id``,
    prevents duplicate ``invoked`` events for the same ``execution_id``, and ALWAYS
    emits canonical string ``provenance`` (``"live_execution"`` / ``"synthetic_test"``)
    with structured metadata placed in ``detail`` and ``metadata``.
    """
    if stage not in _LEDGER_STATES:
        raise ValueError(f"Invalid capability ledger stage: {stage!r}")
    if not capability_id or not execution_id:
        raise ValueError("capability_id and execution_id must be non-empty")

    root = Path(repo_root).expanduser().resolve()
    ledger_path = root / ".ops" / "capability_ledger.jsonl"
    ledger_path.parent.mkdir(parents=True, exist_ok=True)

    # Never emit duplicate 'invoked' events for one execution_id
    if stage == "invoked" and ledger_path.is_file():
        try:
            with ledger_path.open("rb") as fh:
                st = fh.seek(0, 2)
                if st > _LEDGER_TAIL_BYTES:
                    fh.seek(st - _LEDGER_TAIL_BYTES)
                    fh.readline()
                else:
                    fh.seek(0)
                for line in fh.read().decode("utf-8", errors="ignore").splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if (
                        isinstance(rec, dict)
                        and rec.get("execution_id") == execution_id
                        and (rec.get("stage") == "invoked" or rec.get("state") == "invoked")
                    ):
                        return {
                            **normalize_ledger_record(rec),
                            "emitted": False,
                            "duplicate": True,
                        }
        except OSError:
            pass

    canonical_prov, meta_payload = _normalize_provenance_and_metadata(
        provenance,
        detail=detail,
        details=details,
        metadata=metadata,
        promote_legacy_dict_to_live=True,
    )
    event_id = f"evt_{uuid.uuid4().hex[:16]}"
    record: dict[str, Any] = {
        "schema_version": "1.0",
        "event_id": event_id,
        "execution_id": execution_id,
        "parent_event_id": parent_event_id,
        "capability_id": capability_id,
        "stage": stage,
        "state": stage,
        "provenance": canonical_prov,
        "detail": meta_payload,
        "metadata": dict(meta_payload),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    if kind:
        record["kind"] = str(kind)
    with ledger_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")

    _LEDGER_CACHE.invalidate(str(ledger_path))
    return {**record, "emitted": True, "duplicate": False}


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
    files: list[Path] = [
        root / "fractalpus.config.json",
        resolved_cfg_path,
        local_ops_dir / "fractalpus.json",
        ledger_path,
        receipts_path,
    ]
    if primary_ops_dir is not None and primary_ops_dir != local_ops_dir:
        files.append(primary_ops_dir / "fractalpus.json")
    for ops_dir in (local_ops_dir, primary_ops_dir):
        if ops_dir is not None:
            files.append(ops_dir / "fractalpus.local.json")
            files.append(ops_dir / "ORG_CONFIG.json")

    nested_ss: tuple[Path, ...] = () if skip_untracked_ops_smartscripts else (smartscripts_dir,)
    nested_skills: tuple[Path, ...] = (root / ".agents" / "skills",) if has_task_context else ()
    dirs: tuple[Path, ...] = (
        (
            root / "pcp" / "roles",
            ops_roles_dir,
            root / "fractalpus" / "commands",
            root / "fractalpus-native",
            root / "compiler",
            root / "blood",
            local_ops_dir / "blood",
        )
        if has_task_context
        else ()
    )
    return collect_capability_manifest(
        files=files,
        dirs=dirs,
        nested_skill_dirs=nested_skills,
        nested_smartscript_dirs=nested_ss,
        read_bytes_for_hash=False,
    )


def build_action_time_capability_index(
    repo_root: Path | str,
    task_context: str | dict[str, Any] | None = None,
    *,
    max_hints: int = 6,
    budget_ms: float = 50.0,
) -> dict[str, Any]:
    """Build a fast (<50ms), pure-stdlib action-time capability & SmartScript index.

    Scans ``<repo_root>/.ops/smartscripts/``, ``<repo_root>/fractalpus.config.json``,
    ``<repo_root>/.ops/fractalpus.json``, and ``<repo_root>/.ops/capability_ledger.jsonl``
    without heavy imports, secret reads, or machine-local path leakage.
    When ``task_context`` is provided, also scores and ranks skills, SmartScripts,
    roles, and tools by situational relevance.
    """
    t0 = time.perf_counter()
    root = _normalize_git_repo_root(Path(repo_root).expanduser().resolve())
    local_ops_dir = root / ".ops"
    primary_root = _resolve_primary_repo_root_safe(root)
    primary_ops_dir = (primary_root / ".ops") if primary_root is not None else None
    is_worktree_env = primary_root is not None or bool(os.environ.get("GIT_DIR")) or (root / ".git").is_file()

    def _ops_dir_for(filename: str) -> Path:
        if not is_worktree_env:
            return local_ops_dir
        return _resolve_ops_dir(root, filename=filename)

    smartscripts_dir = _ops_dir_for("smartscripts") / "smartscripts"
    is_sync_docs = _is_called_from_sync_living_docs()
    skip_untracked_ops_smartscripts = is_sync_docs and (
        _is_ops_gitignored(root)
        or (primary_ops_dir is not None and smartscripts_dir.parent == primary_ops_dir)
    )
    resolved_cfg_path = _ops_dir_for("fractalpus.json") / "fractalpus.json"
    ledger_path = _ops_dir_for("capability_ledger.jsonl") / "capability_ledger.jsonl"
    receipts_path = smartscripts_dir / "exec_receipts.jsonl"
    ops_roles_dir = _ops_dir_for("roles") / "roles"
    ctx_tokens_probe, _ = _extract_context_tokens(task_context)

    cache_key = _action_index_cache_key(
        root, task_context, max_hints, is_sync_docs=is_sync_docs
    )

    def _manifest_fn() -> dict[str, Any]:
        return _action_index_manifest(
            root,
            local_ops_dir=local_ops_dir,
            primary_ops_dir=primary_ops_dir,
            smartscripts_dir=smartscripts_dir,
            ledger_path=ledger_path,
            receipts_path=receipts_path,
            resolved_cfg_path=resolved_cfg_path,
            ops_roles_dir=ops_roles_dir,
            skip_untracked_ops_smartscripts=skip_untracked_ops_smartscripts,
            has_task_context=bool(ctx_tokens_probe),
        )

    def _build_fn() -> dict[str, Any]:
        return _build_action_time_capability_index_uncached(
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
        )

    result = load_or_build_capability_index(
        cache_key,
        manifest_fn=_manifest_fn,
        build_fn=_build_fn,
        cache=_CAPABILITY_INDEX_CACHE,
        persist=False,
    )
    result["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
    return result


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
    # 1. Scan .ops/smartscripts/ (worktree-local overrides primary)
    smartscripts: list[dict[str, Any]] = []
    smartscripts_meta: dict[str, str] = {}
    if not skip_untracked_ops_smartscripts and smartscripts_dir.is_dir():
        for entry in sorted(smartscripts_dir.iterdir(), key=lambda p: p.name):
            if entry.name == "capability_index.json":
                continue  # Compiler metadata, never an executable SmartScript.
            if entry.is_file() and entry.suffix == ".json" and not entry.name.startswith("."):
                # Flat SmartScript JSON promoted by session_end_octopus_hook.
                doc = _read_json_safe(entry)
                if not doc:
                    continue
                skill_id = str(doc.get("slug") or entry.stem)
                if any(s["skill_id"] == skill_id for s in smartscripts):
                    continue
                status = str(doc.get("status") or "enabled").strip().lower()
                enabled = status not in {"disabled", "degraded", "quarantined", "retired"}
                smartscripts.append(
                    {
                        "skill_id": skill_id,
                        "active_version": doc.get("schema_version", "1.0"),
                        "enabled": enabled,
                        "degraded": status == "degraded",
                        "status": "enabled" if enabled else status,
                    }
                )
                smartscripts_meta[skill_id] = " ".join(
                    str(x) for x in (doc.get("pattern", ""), doc.get("command", ""), doc.get("description", "")) if x
                )
                continue
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            skill_id = entry.name
            active = _read_json_safe(entry / "active.json")
            health = _read_json_safe(entry / "health.json")
            active_version = active.get("active_version", active.get("version"))
            manifest: dict[str, Any] = {}
            if active_version is not None:
                ver_num = str(active_version).lstrip("v")
                manifest = _read_json_safe(entry / f"v{ver_num}.manifest.json")

            has_active = bool(active)
            rollback_disabled = bool(
                active.get("rollback_disabled")
                or manifest.get("rollback_disabled")
                or health.get("rollback_disabled")
            )
            health_state = str(
                health.get("health_state")
                or active.get("health_state")
                or manifest.get("health_state")
                or ""
            ).strip().lower()
            degraded = bool(
                active.get("degraded")
                or manifest.get("degraded")
                or health.get("degraded")
                or active.get("status") == "degraded"
                or manifest.get("status") == "degraded"
                or health_state in {"degraded", "quarantined", "retired"}
            )
            enabled = bool(active.get("enabled", manifest.get("enabled", has_active)))
            if rollback_disabled:
                enabled = False
                status = "rollback_disabled"
            elif health_state in {"quarantined", "retired", "cooling"}:
                enabled = False
                status = health_state
            else:
                status = "degraded" if degraded else ("enabled" if enabled else "disabled")
            smartscripts.append(
                {
                    "skill_id": skill_id,
                    "active_version": active_version,
                    "enabled": enabled,
                    "degraded": degraded,
                    "rollback_disabled": rollback_disabled,
                    "health_state": health_state or status,
                    "status": status,
                }
            )
            smartscripts_meta[skill_id] = " ".join(
                str(x)
                for x in (
                    manifest.get("workflow_name", ""),
                    manifest.get("description", ""),
                    active.get("description", ""),
                )
                if x
            )

    # 2. Scan config (fractalpus.config.json + primary .ops/fractalpus.json + local .ops/fractalpus.json)
    capabilities: dict[str, bool] = {}
    loaded_cfgs: list[dict[str, Any]] = []
    cfg_paths: list[Path] = [root / "fractalpus.config.json"]
    if primary_ops_dir is not None and primary_ops_dir != local_ops_dir:
        cfg_paths.append(primary_ops_dir / "fractalpus.json")
    if resolved_cfg_path not in cfg_paths:
        cfg_paths.append(resolved_cfg_path)
    local_cfg_path = local_ops_dir / "fractalpus.json"
    if local_cfg_path not in cfg_paths:
        cfg_paths.append(local_cfg_path)
    for cfg_path in cfg_paths:
        cfg = _read_json_safe(cfg_path)
        if not cfg:
            continue
        loaded_cfgs.append(cfg)
        for section_key in ("capabilities", "features"):
            section = cfg.get(section_key)
            if isinstance(section, dict):
                for k, v in section.items():
                    if isinstance(v, bool):
                        capabilities[str(k)] = v
        for k, v in cfg.items():
            if isinstance(v, bool):
                capabilities[str(k)] = v

    # 3. Summarize .ops/capability_ledger.jsonl (via ledger_bridge, fail-soft to fast tail summary)
    savings_summary: dict[str, Any] = {
        "tokens_saved": 0,
        "ms_saved": 0.0,
        "usd_saved": 0.0,
    }
    try:
        from fractalpus.smartscripts import ledger_bridge  # type: ignore[import-not-found]

        bridge_summary = ledger_bridge.summarize_capability_ledger(
            root,
            smartscripts=smartscripts,
            ledger_path=ledger_path,
            receipts_path=receipts_path,
        )
        ledger_summary = dict(bridge_summary["counts"])
        savings_summary = dict(bridge_summary["savings"])
    except Exception:
        ledger_summary = _read_ledger_summary_fast(ledger_path)

    # 3b. Resolve peer_reviewers config & availability (opt-in auto-leverage)
    peer_cfg: dict[str, Any] = {}
    override_ops_dirs = [local_ops_dir]
    if primary_ops_dir is not None and primary_ops_dir != local_ops_dir:
        override_ops_dirs.append(primary_ops_dir)
    has_external_cfg_override = bool(
        os.environ.get("FRACTALPUS_CONFIG")
        or os.environ.get("FRACTALPUS_USER_CONFIG")
        or any(
            (d / fname).is_file()
            for d in override_ops_dirs
            for fname in ("fractalpus.local.json", "ORG_CONFIG.json")
        )
    )
    if has_external_cfg_override and callable(resolve_peer_reviewers_config):
        try:
            res = resolve_peer_reviewers_config(cwd=root)
            if isinstance(res, dict):
                peer_cfg = res
        except Exception:
            peer_cfg = {}
    else:
        for cfg in loaded_cfgs:
            pr = cfg.get("peer_reviewers")
            if isinstance(pr, dict):
                for k, v in pr.items():
                    if isinstance(v, dict) and isinstance(peer_cfg.get(k), dict):
                        merged = dict(peer_cfg[k])
                        merged.update(v)
                        peer_cfg[k] = merged
                    else:
                        peer_cfg[k] = v

    if peer_cfg:
        peer_cfg = sanitize_peer_reviewers_metadata(peer_cfg, repo_root=root)

    any_peer_enabled = bool(
        peer_cfg.get("auto_leverage_when_enabled", False)
        and any(
            isinstance(peer_cfg.get(provider), dict) and bool(peer_cfg[provider].get("enabled"))
            for provider in ("claude_code", "codex")
        )
    )
    peer_detected: dict[str, Any] = {}
    if any_peer_enabled and callable(detect_peer_reviewers):
        try:
            det = detect_peer_reviewers(cwd=root)
            if isinstance(det, dict):
                peer_detected = sanitize_peer_reviewers_metadata(det, repo_root=root)
        except Exception:
            peer_detected = {}

    active_peer_reviewers: list[str] = []
    if peer_cfg.get("auto_leverage_when_enabled", False):
        for provider in ("claude_code", "codex"):
            p_cfg = peer_cfg.get(provider)
            p_det = peer_detected.get(provider)
            is_enabled = isinstance(p_cfg, dict) and bool(p_cfg.get("enabled"))
            is_available = isinstance(p_det, dict) and bool(
                p_det.get("available") or p_det.get("binary_available")
            )
            if is_enabled and is_available:
                active_peer_reviewers.append(provider)

    ledger_events_emitted = 0
    if active_peer_reviewers:
        exec_id = f"capidx_{uuid.uuid4().hex[:12]}"
        for provider in active_peer_reviewers:
            try:
                evt = record_capability_event(
                    root,
                    stage="discovered",
                    capability_id=f"peer_reviewer:{provider}",
                    execution_id=exec_id,
                    provenance=PROVENANCE_LIVE,
                    detail={
                        "provider": provider,
                        "auto_leverage_when_enabled": True,
                        "source": "build_action_time_capability_index",
                    },
                )
                if evt.get("emitted"):
                    ledger_events_emitted += 1
            except OSError:
                pass

    # 4. Situational relevance ranking when task_context is provided
    ranked_capabilities: list[dict[str, Any]] = []
    ctx_tokens, ctx_blob = _extract_context_tokens(task_context)
    if ctx_tokens:
        candidates: list[dict[str, Any]] = []
        for s in smartscripts:
            sid = s["skill_id"]
            candidates.append(
                _score_capability(
                    sid, "smartscript", s["status"], smartscripts_meta.get(sid, ""), ctx_tokens, ctx_blob
                )
            )
        for cap_name, cap_val in capabilities.items():
            candidates.append(
                _score_capability(
                    cap_name,
                    "tool",
                    "enabled" if cap_val else "disabled",
                    cap_name,
                    ctx_tokens,
                    ctx_blob,
                )
            )
        skills_dir = root / ".agents" / "skills"
        if skills_dir.is_dir():
            for entry in skills_dir.iterdir():
                if (time.perf_counter() - t0) * 1000.0 > budget_ms * 0.8:
                    break
                if entry.is_dir() and not entry.name.startswith("."):
                    head = _read_head_text(entry / "SKILL.md")
                    candidates.append(
                        _score_capability(entry.name, "skill", "available", head, ctx_tokens, ctx_blob)
                    )
        for roles_dir in (root / "pcp" / "roles", ops_roles_dir):
            if roles_dir.is_dir():
                for entry in roles_dir.iterdir():
                    if entry.is_file() and entry.suffix in {".md", ".json", ".yaml", ".yml"}:
                        head = _read_head_text(entry)
                        candidates.append(
                            _score_capability(entry.stem, "role", "available", head, ctx_tokens, ctx_blob)
                        )
        # Native Blood crates / binaries / kernels
        seen_blood: set[str] = set()
        for blood_root in (root / "fractalpus-native", root / "compiler", root / "blood", local_ops_dir / "blood"):
            if not blood_root.is_dir():
                continue
            for entry in sorted(blood_root.iterdir(), key=lambda p: p.name):
                if entry.name.startswith("."):
                    continue
                if entry.is_dir() and any(
                    (entry / m).is_file() for m in ("package.blood", "blood.toml", "main.blood")
                ):
                    bid = f"blood:{entry.name}"
                    if bid not in seen_blood:
                        seen_blood.add(bid)
                        candidates.append(
                            _score_capability(bid, "blood", "available", f"blood native {entry.name}", ctx_tokens, ctx_blob)
                        )
                elif entry.is_file() and entry.suffix in {".blood", ".exe", ""}:
                    if entry.suffix == "" and not os.access(entry, os.X_OK):
                        continue
                    bid = f"blood:{entry.stem}"
                    if bid not in seen_blood:
                        seen_blood.add(bid)
                        candidates.append(
                            _score_capability(bid, "blood", "available", f"blood native {entry.name}", ctx_tokens, ctx_blob)
                        )
        # Living MCP tools (fail-open)
        try:
            from fractalpus.mcp_server.tools import list_tools as _list_mcp_tools

            for tool_def in _list_mcp_tools():
                tname = str(tool_def.get("name") or "").strip()
                if not tname:
                    continue
                tdesc = str(tool_def.get("description") or "")
                candidates.append(
                    _score_capability(tname, "mcp_tool", "enabled", tdesc, ctx_tokens, ctx_blob)
                )
        except Exception:
            pass
        # CLI organs (fractalpus/commands/*.py)
        commands_dir = root / "fractalpus" / "commands"
        if commands_dir.is_dir():
            for entry in sorted(commands_dir.iterdir(), key=lambda p: p.name):
                if not entry.is_file() or entry.suffix != ".py" or entry.name.startswith("_"):
                    continue
                head = _read_head_text(entry)
                cmd_id = entry.stem.removesuffix("_cmd").removesuffix("_cell")
                candidates.append(
                    _score_capability(cmd_id, "cli", "available", f"{entry.stem} {head}", ctx_tokens, ctx_blob)
                )
        # Availability adjusts the ordering of matches but cannot create one.
        ranked_capabilities = sorted(
            (item for item in candidates if item["match_reasons"]),
            key=lambda item: (-item["relevance_score"], item["capability_id"]),
        )

    # 5. Build structured hints (capped at max_hints) & compact prompt_block (<= 600 chars)
    hints: list[dict[str, Any]] = []
    for provider in active_peer_reviewers:
        if len(hints) >= max_hints:
            break
        hints.append(
            {
                "id": f"peer_reviewer:{provider}",
                "kind": "peer_reviewer",
                "title": f"Peer Reviewer ({provider})",
                "invoke_hint": f"peer_reviewer:{provider} (arch/PR/security/forensics)",
                "relevance": 10.0,
                "status": "enabled",
            }
        )
    if ctx_blob.strip():
        for item in ranked_capabilities[: max(0, max_hints - len(hints))]:
            kind = item["kind"]
            cid = item["capability_id"]
            invoke_hint = (
                f"smartscript:{cid}"
                if kind == "smartscript"
                else (f"skill:{cid}" if kind == "skill" else cid)
            )
            hints.append(
                {
                    "id": cid,
                    "kind": kind,
                    "title": cid,
                    "invoke_hint": invoke_hint,
                    "relevance": float(item["relevance_score"]),
                    "status": "enabled" if item["status"] == "enabled" else "available",
                }
            )
    else:
        for s in smartscripts:
            if len(hints) >= max_hints:
                break
            if s["enabled"] and not s["degraded"]:
                hints.append(
                    {
                        "id": s["skill_id"],
                        "kind": "smartscript",
                        "title": s["skill_id"],
                        "invoke_hint": f"smartscript:{s['skill_id']}",
                        "relevance": 1.0,
                        "status": "enabled",
                    }
                )
        for cap_name in sorted(k for k, v in capabilities.items() if v):
            if len(hints) >= max_hints:
                break
            hints.append(
                {
                    "id": cap_name,
                    "kind": "tool",
                    "title": cap_name,
                    "invoke_hint": cap_name,
                    "relevance": 0.5,
                    "status": "enabled",
                }
            )

    if hints:
        lines = ["[Capabilities]"]
        for h in hints:
            lines.append(f"- {h['kind']}:{h['id']} ({h['status']}) -> {h['invoke_hint']}")
        prompt_block = "\n".join(lines)[:600]
    else:
        prompt_block = ""

    # 6. Build compact decision-boundary hints
    decision_hints: list[str] = []
    enabled_scripts = [s["skill_id"] for s in smartscripts if s["enabled"] and not s["degraded"]]
    degraded_scripts = [s["skill_id"] for s in smartscripts if s["degraded"]]
    if enabled_scripts:
        decision_hints.append(
            f"SmartScripts active ({len(enabled_scripts)}): {', '.join(enabled_scripts)}"
        )
    if degraded_scripts:
        decision_hints.append(
            f"Degraded SmartScripts ({len(degraded_scripts)}): {', '.join(degraded_scripts)}"
        )
    enabled_caps = sorted(k for k, v in capabilities.items() if v)
    if enabled_caps:
        decision_hints.append(f"Enabled capabilities: {', '.join(enabled_caps[:6])}")
    if any(ledger_summary.values()):
        ledger_hint = (
            "Capability ledger: "
            f"available={ledger_summary['available']}, "
            f"enabled={ledger_summary['enabled']}, "
            f"invoked={ledger_summary['invoked']}, "
            f"effective={ledger_summary['effective']}"
        )
        if ledger_summary["effective"] > 0 and savings_summary.get("tokens_saved", 0) > 0:
            ledger_hint += (
                f" (saved ~{savings_summary['tokens_saved']} tok / "
                f"{savings_summary['ms_saved']:.0f}ms / "
                f"${savings_summary['usd_saved']:.4f})"
            )
        decision_hints.append(ledger_hint)
    if active_peer_reviewers:
        decision_hints.append(
            f"Peer reviewers ({', '.join(active_peer_reviewers)}) enabled & available: "
            "leverage at architectural planning, PR review, security/concurrency verification, "
            "and root-cause forensics decision boundaries."
        )

    context_packet = _assemble_capability_context_packet(
        smartscripts=smartscripts,
        capabilities=capabilities,
        ranked_capabilities=ranked_capabilities,
        active_peer_reviewers=active_peer_reviewers,
        has_task_context=bool(ctx_tokens),
        max_items=max_hints,
        max_chars=CAPABILITY_CONTEXT_PACKET_MAX_CHARS,
    )
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "schema_version": "1.0",
        "elapsed_ms": elapsed_ms,
        "hints": hints,
        "prompt_block": prompt_block,
        "context_packet": context_packet,
        "ledger_events_emitted": ledger_events_emitted,
        "smartscripts": smartscripts,
        "capabilities": capabilities,
        "decision_hints": decision_hints,
        "ledger_summary": ledger_summary,
        "savings_summary": savings_summary,
        "ranked_capabilities": ranked_capabilities,
        "relevant_capabilities": ranked_capabilities,
    }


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
    idx = build_action_time_capability_index(
        repo_root,
        task_context=task_context,
        max_hints=max(max_items * 2, 6),
    )
    active_peers = [
        str(h["id"]).split(":", 1)[1]
        for h in (idx.get("hints") or [])
        if isinstance(h, Mapping)
        and h.get("kind") == "peer_reviewer"
        and str(h.get("id") or "").startswith("peer_reviewer:")
    ]
    ctx_tokens, _ = _extract_context_tokens(task_context)
    return _assemble_capability_context_packet(
        smartscripts=idx.get("smartscripts") or (),
        capabilities=idx.get("capabilities") or {},
        ranked_capabilities=idx.get("ranked_capabilities") or (),
        active_peer_reviewers=active_peers,
        has_task_context=bool(ctx_tokens),
        decision_boundary=decision_boundary,
        radar_pings=radar_pings,
        max_items=max_items,
        max_chars=max_chars,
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
    presets: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    # Builtin presets via dynamic import (graceful fallback if unavailable)
    try:
        from fractalpus.prompts.presets import list_builtin_presets  # type: ignore[import-not-found]

        builtin_items = list_builtin_presets()
    except (ImportError, OSError, RuntimeError, ValueError, TypeError):
        builtin_items = []

    if isinstance(builtin_items, Sequence) and not isinstance(builtin_items, (str, bytes)):
        for item in builtin_items:
            name = ""
            desc = ""
            if isinstance(item, Mapping):
                name = str(item.get("name") or item.get("id") or "").strip()
                desc = " ".join(str(item.get("description") or item.get("summary") or "").split())[:160]
            elif isinstance(item, str):
                name = item.strip()
            else:
                name = str(getattr(item, "name", "") or getattr(item, "id", "") or "").strip()
                desc = " ".join(str(getattr(item, "description", "") or "").split())[:160]
            if not name or ("builtin", name) in seen:
                continue
            seen.add(("builtin", name))
            entry: dict[str, str] = {"name": name, "source": "builtin"}
            if desc:
                entry["description"] = desc
            presets.append(entry)

    allowed_exts = {".md", ".txt", ".json"}
    ops_dir = _resolve_ops_dir(repo_root)
    scan_dirs: list[tuple[str, Path]] = [
        ("repo", ops_dir / "prompts"),
        (
            "user",
            Path(user_prompts_dir)
            if user_prompts_dir is not None
            else (Path.home() / ".config" / "fractalpus" / "prompts"),
        ),
    ]
    for source, pdir in scan_dirs:
        if not pdir.is_dir():
            continue
        try:
            files = sorted(pdir.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for fpath in files:
            if not fpath.is_file() or fpath.suffix.lower() not in allowed_exts:
                continue
            if fpath.name.startswith("."):
                continue
            name = fpath.stem.strip()
            if not name or (source, name) in seen:
                continue
            seen.add((source, name))
            entry = {"name": name, "source": source}
            desc = _extract_prompt_description(fpath)
            if desc:
                entry["description"] = desc
            presets.append(entry)

    return presets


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
    invoked = {str(x).strip().lower() for x in (ledger.get("invoked") or ())}
    skill_names = {str(s.get("name") or "").strip().lower() for s in skills}
    preset_names = {str(p.get("name") or "").strip().lower() for p in prompt_presets}
    languages = [str(x) for x in (repo_context.get("languages") or ())]
    lang_label = ", ".join(languages) if languages else "this repository"
    candidates: list[dict[str, str]] = [
        {"id": "guide", "title": "Interactive Capability Guide", "reason": f"Surface tailored workflows and untapped tools for {lang_label}.", "launch_command": "[guide](slashCommand;guide)"},
        {"id": "pcp-ambitionmaxx", "title": "AmbitionMaxx Prompt Upgrade", "reason": "Elevate underspecified tasks into rigorous, verified execution plans.", "launch_command": "[pcp](slashCommand;pcp) @prompt:AmbitionMaxx"},
        {"id": "megaswarm", "title": "Disjoint Parallel MegaSwarm", "reason": f"Fan out independent workstreams across {lang_label} with disjoint file ownership.", "launch_command": "[megaswarm](slashCommand;megaswarm)"},
        {"id": "brainstorm", "title": "Divergent Brainstorm", "reason": "Explore alternative architectures before committing to an implementation.", "launch_command": "[brainstorm](slashCommand;brainstorm)"},
        {"id": "mega-plan", "title": "Structured Mega-Plan", "reason": "Decompose multi-subsystem goals into small, verifiable PR slices.", "launch_command": "[mega-plan](slashCommand;mega-plan)"},
        {"id": "anti-monkey-paw", "title": "Anti-Monkey-Paw Audit", "reason": "Catch silent shortcuts, brittle assumptions, and unintended side effects.", "launch_command": "[anti-monkey-paw](slashCommand;anti-monkey-paw)"},
        {"id": "pp", "title": "Prompt Preset Picker", "reason": "Apply curated prompt presets to sharpen task framing.", "launch_command": "[pp](slashCommand;pp)"},
    ]
    if "python" in languages and "pytest" not in invoked:
        candidates.append({"id": "fractalpus-doctor", "title": "Health & Cartridge Doctor", "reason": "Verify Python cartridge health, model tiers, and live capabilities.", "launch_command": "fractalpus doctor"})
    if not repo_context.get("github_actions"):
        candidates.append({"id": "fractalpus-feedback", "title": "Continuous Feedback Loop", "reason": "Capture friction and improvement ideas directly into the repo loop.", "launch_command": "[fractalpus-feedback](slashCommand;fractalpus-feedback)"})
    untapped: list[dict[str, str]] = []
    for item in candidates:
        cid = item["id"].lower()
        if cid in invoked or f"/{cid}" in invoked:
            continue
        if cid == "pcp-ambitionmaxx" and ("ambitionmaxx" in invoked or "/ambitionmaxx" in invoked) and "ambitionmaxx" in preset_names:
            continue
        if cid in skill_names and cid in invoked:
            continue
        untapped.append(item)
    return untapped


def build_surface_catalog(
    repo_root: str | Path,
    *,
    plugin_root: Path | None = None,
    user_prompts_dir: Path | None = None,
) -> dict[str, Any]:
    """Build a JSON-serializable catalog dynamically discovering Fractalpus surfaces."""
    root = Path(repo_root).expanduser().resolve()
    p_root = Path(plugin_root).expanduser().resolve() if plugin_root is not None else _resolve_default_plugin_root()
    u_prompts = (
        Path(user_prompts_dir).expanduser().resolve()
        if user_prompts_dir is not None
        else (Path.home() / ".config" / "fractalpus" / "prompts")
    )
    ops_dir = _resolve_ops_dir(root)
    cache_key = json.dumps(
        (root.as_posix(), p_root.as_posix(), u_prompts.as_posix()),
        separators=(",", ":"),
    )

    def _manifest_fn() -> dict[str, Any]:
        return collect_capability_manifest(
            files=(
                root / "AGENTS.md",
                ops_dir / "fractalpus.json",
                ops_dir / "capability_ledger.json",
                ops_dir / "capability_ledger.jsonl",
                ops_dir / "graveyard.jsonl",
                ops_dir / "routing_ledger.jsonl",
            ),
            dirs=(
                ops_dir / "prompts",
                u_prompts,
                p_root / "fractalpus" / "commands",
                root / ".github" / "workflows",
            ),
            nested_skill_dirs=(p_root / "skills", root / "skills"),
            nested_smartscript_dirs=(ops_dir / "smartscripts", p_root / "smartscripts"),
            read_bytes_for_hash=False,
        )

    def _build_fn() -> dict[str, Any]:
        skills = _discover_skills(root, p_root)
        smartscripts = _discover_smartscripts(root, p_root)
        prompt_presets = _discover_prompt_presets(root, user_prompts_dir=user_prompts_dir)
        cli_commands = _discover_cli_commands(p_root)
        repo_signals = _detect_repo_signals(root)
        ledger = _summarize_capability_ledger(root)
        repo_context: dict[str, Any] = dict(repo_signals)
        repo_context["capability_ledger"] = ledger
        recommended_untapped = _build_recommended_untapped(
            repo_context,
            skills=skills,
            prompt_presets=prompt_presets,
            ledger=ledger,
        )
        return {
            "schema": "FractalpusSurfaceCatalog.v1",
            "skills": skills,
            "smartscripts": smartscripts,
            "prompt_presets": prompt_presets,
            "cli_commands": cli_commands,
            "repo_context": repo_context,
            "recommended_untapped": recommended_untapped,
        }

    return load_or_build_capability_index(
        cache_key,
        manifest_fn=_manifest_fn,
        build_fn=_build_fn,
        cache=_SURFACE_CATALOG_CACHE,
        persist=False,
    )


def render_capability_compass(
    repo_root: str | Path,
    *,
    max_tokens: int = 240,
    plugin_root: Path | None = None,
) -> str:
    """Render a compact Dynamic Capability Compass guaranteed to be strictly <250 tokens."""
    catalog = build_surface_catalog(repo_root, plugin_root=plugin_root)
    return _render_capability_compass_from_catalog(catalog, max_tokens=max_tokens)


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
