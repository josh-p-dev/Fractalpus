"""Deep merge, fast cloning, immutable view, and mtime/size/env-keyed config cache."""
from __future__ import annotations

import copy
import os
import threading
from pathlib import Path
from types import MappingProxyType
from typing import Any

_CACHE_LOCK = threading.RLock()
# Maps full cache key -> (mutable_snapshot_dict, readonly_mapping_proxy)
_CONFIG_CACHE: dict[tuple[Any, ...], tuple[dict[str, Any], MappingProxyType[str, Any]]] = {}
# Fast-path plan cache when facade path/discovery functions are unpatched:
# Maps (id(facade), cwd_str, plugin_root_str, user_cfg_str, explicit_cfg_str, inherit, env_sig)
#   -> (watched_path_strs, watched_stat_sigs, mutable_snapshot_dict, readonly_mapping_proxy)
_PLAN_CACHE: dict[
    tuple[Any, ...],
    tuple[
        tuple[str, ...],
        tuple[tuple[bool, int, int, int], ...],
        dict[str, Any],
        MappingProxyType[str, Any],
    ],
] = {}

# Exact set of env vars read during load_config() resolution.
RELEVANT_ENV_VARS: tuple[str, ...] = (
    "FRACTALPUS_ROOT",
    "PLUGIN_ROOT",
    "FRACTALPUS_USER_CONFIG",
    "FRACTALPUS_CONFIG",
    "FRACTALPUS_DISABLE_WORKTREE_CONFIG_INHERIT",
    "FRACTALPUS_MODEL_LOCK",
    "FRACTALPUS_MODEL_L0",
    "FRACTALPUS_MODEL_L1",
    "FRACTALPUS_MODEL_L2",
    "FRACTALPUS_MODEL_L3",
    "FRACTALPUS_MODEL_L3_SUBAGENT",
    "FRACTALPUS_MODEL_WORKER",
    "FRACTALPUS_MODEL_SUBAGENT",
    "FRACTALPUS_MODEL_PEER_SNIPER",
    "FRACTALPUS_PEER_SNIPER_EFFORT",
    "FRACTALPUS_BANNED_MODELS",
    "FRACTALPUS_BANNED_MODELS_MODE",
    "FRACTALPUS_UNBAN_MODELS",
    "FRACTALPUS_WORKTREE_ROOT",
    "FRACTALPUS_OPS_RUNTIME_DIR",
    "FRACTALPUS_CURRENT_STATE_PATH",
    "FRACTALPUS_SHIFTS_DIR",
    "FRACTALPUS_GITHUB_REPO",
    "ANTIGRAVITY_PROJECT_ID",
)


def fast_clone(obj: Any) -> Any:
    """Fast recursive clone for JSON-like config trees without copy.deepcopy overhead."""
    t = type(obj)
    if t is dict:
        out = {}
        for k, v in obj.items():
            vt = type(v)
            if vt is str or vt is int or vt is float or vt is bool or v is None:
                out[k] = v
            elif vt is dict:
                out[k] = fast_clone(v)
            elif vt is list:
                out[k] = [
                    x
                    if (
                        type(x) is str
                        or type(x) is int
                        or type(x) is float
                        or type(x) is bool
                        or x is None
                    )
                    else fast_clone(x)
                    for x in v
                ]
            else:
                out[k] = fast_clone(v)
        return out
    if t is list:
        return [
            x
            if (
                type(x) is str
                or type(x) is int
                or type(x) is float
                or type(x) is bool
                or x is None
            )
            else fast_clone(x)
            for x in obj
        ]
    if t is str or t is int or t is float or t is bool or obj is None:
        return obj
    if t is tuple:
        return tuple(fast_clone(v) for v in obj)
    if t is set:
        return {fast_clone(v) for v in obj}
    if t is frozenset:
        return frozenset(fast_clone(v) for v in obj)
    return copy.deepcopy(obj)


def freeze_readonly(obj: Any) -> Any:
    """Recursively wrap config containers as immutable MappingProxyType/tuple/frozenset."""
    if isinstance(obj, dict):
        return MappingProxyType({k: freeze_readonly(v) for k, v in obj.items()})
    if isinstance(obj, list):
        return tuple(freeze_readonly(v) for v in obj)
    if isinstance(obj, set):
        return frozenset(freeze_readonly(v) for v in obj)
    if isinstance(obj, tuple):
        return tuple(freeze_readonly(v) for v in obj)
    return obj


def _stat_sig_str(p_str: str) -> tuple[bool, int, int, int]:
    """Return (exists, mtime_ns, size, ino) using os.stat on a raw string path."""
    try:
        st = os.stat(p_str)
    except OSError:
        return (False, 0, 0, 0)
    return (True, st.st_mtime_ns, st.st_size, st.st_ino)


def file_stat_sig(path: Path) -> tuple[str, bool, int, int, int]:
    """Return (path_str, exists, mtime_ns, size, ino) for cache invalidation."""
    p_str = str(path)
    exists, mtime_ns, size, ino = _stat_sig_str(p_str)
    return (p_str, exists, mtime_ns, size, ino)


def relevant_env_sig() -> tuple[tuple[str, str], ...]:
    """Return snapshot tuple of all env vars that affect config resolution."""
    env = os.environ
    return tuple((k, env.get(k, "")) for k in RELEVANT_ENV_VARS)


def clear_config_cache() -> None:
    """Clear the in-process mtime/size/env-keyed config cache."""
    with _CACHE_LOCK:
        _CONFIG_CACHE.clear()
        _PLAN_CACHE.clear()


def _union_pattern_list(base: Any, extra: Any) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()
    for src in (base, extra):
        if isinstance(src, (list, tuple)):
            for item in src:
                if isinstance(item, str) and item.strip() and item not in seen:
                    seen.add(item)
                    merged.append(item)
    return merged


def _normalize_live_hooks_dict(d: dict[str, Any]) -> dict[str, Any]:
    return {str(hk).strip(): fast_clone(hv) for hk, hv in d.items() if str(hk).strip()}


def deep_merge(
    base: dict[str, Any],
    override: dict[str, Any],
    *,
    apply_banned_models_layer: Any,
    normalize_shift_budget_level: Any,
) -> dict[str, Any]:
    """Deep-merge config layers preserving banned_models, safety_rails, gear_state, and shift_budgets invariants."""
    out = fast_clone(base)
    for k, v in override.items():
        if k == "banned_models":
            if v is None:
                continue
            out["banned_models"] = apply_banned_models_layer(out.get("banned_models"), v)
        elif k == "safety_rails":
            if not isinstance(v, dict):
                continue
            if isinstance(out.get(k), dict):
                base_patterns = out[k].get("forbidden_path_patterns")
                merged_sr = deep_merge(
                    out[k],
                    v,
                    apply_banned_models_layer=apply_banned_models_layer,
                    normalize_shift_budget_level=normalize_shift_budget_level,
                )
                if "forbidden_path_patterns" in v or base_patterns is not None:
                    merged_sr["forbidden_path_patterns"] = _union_pattern_list(
                        base_patterns,
                        v.get("forbidden_path_patterns"),
                    )
                out["safety_rails"] = merged_sr
            else:
                merged_sr = fast_clone(v)
                if "forbidden_path_patterns" in merged_sr:
                    merged_sr["forbidden_path_patterns"] = _union_pattern_list(
                        None,
                        merged_sr.get("forbidden_path_patterns"),
                    )
                out["safety_rails"] = merged_sr
        elif k == "gear_state" and isinstance(v, dict) and isinstance(out.get(k), dict):
            merged_gs = deep_merge(
                out[k],
                v,
                apply_banned_models_layer=apply_banned_models_layer,
                normalize_shift_budget_level=normalize_shift_budget_level,
            )
            ov_has_active = isinstance(v.get("active_gear"), str) and bool(v["active_gear"].strip())
            ov_has_default = isinstance(v.get("default"), str) and bool(v["default"].strip())
            if ov_has_active:
                merged_gs["default"] = merged_gs["active_gear"]
            elif ov_has_default:
                merged_gs["active_gear"] = merged_gs["default"]
            out["gear_state"] = merged_gs
        elif k == "shift_budgets" and isinstance(v, dict) and isinstance(out.get(k), dict):
            merged_sb = deep_merge(
                out[k],
                v,
                apply_banned_models_layer=apply_banned_models_layer,
                normalize_shift_budget_level=normalize_shift_budget_level,
            )
            explicit_top = {
                bk
                for bk, bv in v.items()
                if bk != "by_level" and isinstance(bv, (int, float)) and not isinstance(bv, bool)
            }
            if explicit_top and isinstance(merged_sb.get("by_level"), dict):
                v_by_level_raw = v.get("by_level") if isinstance(v.get("by_level"), dict) else {}
                v_by_level_keys: dict[str, set[str]] = {}
                for raw_lvl, raw_tier in v_by_level_raw.items():
                    norm_lvl = normalize_shift_budget_level(raw_lvl)
                    if norm_lvl is not None and isinstance(raw_tier, dict):
                        v_by_level_keys.setdefault(norm_lvl, set()).update(raw_tier.keys())
                for lvl_key, tier_dict in merged_sb["by_level"].items():
                    if not isinstance(tier_dict, dict):
                        continue
                    norm_lvl = normalize_shift_budget_level(lvl_key)
                    explicit_lvl_keys = (
                        v_by_level_keys.get(norm_lvl, set()) if norm_lvl is not None else set()
                    )
                    for bk in explicit_top:
                        if bk in tier_dict and bk not in explicit_lvl_keys:
                            del tier_dict[bk]
            out["shift_budgets"] = merged_sb
        elif k == "live_hooks" and isinstance(v, dict):
            norm_v = _normalize_live_hooks_dict(v)
            if isinstance(out.get(k), dict):
                merged_hooks = _normalize_live_hooks_dict(out[k])
                merged_hooks.update(norm_v)
                out[k] = merged_hooks
            else:
                out[k] = norm_v
        elif isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(
                out[k],
                v,
                apply_banned_models_layer=apply_banned_models_layer,
                normalize_shift_budget_level=normalize_shift_budget_level,
            )
        else:
            out[k] = fast_clone(v)
    return out


def _resolve_layers_plan(
    facade: Any,
    cwd: str | Path | None = None,
    *,
    plugin_root: Path | None = None,
    user_config_path: str | Path | None = None,
    explicit_config_path: str | Path | None = None,
    inherit_worktree_config: bool = True,
) -> tuple[Path, list[Path], list[Path], Path | None, tuple[tuple[str, bool, int, int, int], ...]]:
    proot = facade.resolve_plugin_root(plugin_root)
    plugin_cfg_path = proot / "fractalpus.config.json"

    ucfg_paths = (
        [Path(user_config_path)] if user_config_path else list(facade._default_user_config_paths())
    )

    repo_root = facade.find_repo_root(cwd) if cwd is not None else facade.find_repo_root()
    repo_roots: list[Path] = []
    if repo_root is not None:
        should_inherit = inherit_worktree_config and not facade._is_truthy_env(
            "FRACTALPUS_DISABLE_WORKTREE_CONFIG_INHERIT"
        )
        primary_root = facade.resolve_primary_repo_root(repo_root) if should_inherit else None
        if primary_root is not None:
            repo_roots.append(primary_root)
        repo_roots.append(repo_root)

    exp = (
        Path(explicit_config_path)
        if explicit_config_path
        else (
            Path(os.environ["FRACTALPUS_CONFIG"])
            if os.environ.get("FRACTALPUS_CONFIG", "").strip()
            else None
        )
    )

    watched: list[tuple[str, bool, int, int, int]] = [file_stat_sig(plugin_cfg_path)]
    for ucfg_path in ucfg_paths:
        watched.append(file_stat_sig(ucfg_path))
    for cur_root in repo_roots:
        ops_dir = cur_root / ".ops"
        for fname in facade.REPO_CONFIG_FILENAMES:
            watched.append(file_stat_sig(ops_dir / fname))
    if exp is not None:
        watched.append(file_stat_sig(exp))

    return proot, ucfg_paths, repo_roots, exp, tuple(watched)


def _build_merged_config(
    facade: Any,
    proot: Path,
    ucfg_paths: list[Path],
    repo_roots: list[Path],
    exp: Path | None,
) -> dict[str, Any]:
    plugin_defaults = facade._read_json_dict(proot / "fractalpus.config.json")
    cfg = facade._deep_merge(
        facade._FALLBACK_DEFAULTS,
        facade._normalize_legacy_keys(plugin_defaults),
    )

    for ucfg_path in ucfg_paths:
        ucfg = facade._read_json_dict(ucfg_path)
        if ucfg:
            cfg = facade._deep_merge(cfg, facade._normalize_legacy_keys(ucfg))

    model_lock_active = facade._is_model_lock_active(cfg)
    for cur_root in repo_roots:
        ops_dir = cur_root / ".ops"
        for fname in facade.REPO_CONFIG_FILENAMES:
            rcfg = facade._read_json_dict(ops_dir / fname)
            if rcfg:
                rcfg_norm = facade._normalize_legacy_keys(rcfg)
                rcfg_norm.pop("model_lock", None)
                if model_lock_active:
                    rcfg_norm = facade._strip_locked_model_overrides(rcfg_norm)
                base_cfg = cfg
                cfg = facade._deep_merge(base_cfg, rcfg_norm)
                if "preset_name" in rcfg_norm:
                    cfg = facade._enforce_overlay_invariants(
                        base_cfg,
                        cfg,
                        is_preset_or_explicit=True,
                    )

    if exp is not None:
        ecfg = facade._read_json_dict(exp)
        if ecfg:
            base_cfg = cfg
            cfg = facade._deep_merge(base_cfg, facade._normalize_legacy_keys(ecfg))
            cfg = facade._enforce_overlay_invariants(
                base_cfg,
                cfg,
                is_preset_or_explicit=True,
            )

    return facade._apply_env_overrides(cfg)


def _can_use_cache(facade: Any) -> bool:
    orig_reader = getattr(facade, "_ORIG_READ_JSON_DICT", None)
    orig_defaults = getattr(facade, "_ORIG_FALLBACK_DEFAULTS", None)
    orig_merge = getattr(facade, "_ORIG_DEEP_MERGE", None)
    orig_env = getattr(facade, "_ORIG_APPLY_ENV_OVERRIDES", None)
    return (
        facade._read_json_dict is orig_reader
        and facade._FALLBACK_DEFAULTS is orig_defaults
        and facade._deep_merge is orig_merge
        and facade._apply_env_overrides is orig_env
    )


def _can_use_plan_cache(facade: Any) -> bool:
    return (
        _can_use_cache(facade)
        and facade.resolve_plugin_root is getattr(facade, "_ORIG_RESOLVE_PLUGIN_ROOT", None)
        and facade._default_user_config_paths
        is getattr(facade, "_ORIG_DEFAULT_USER_CONFIG_PATHS", None)
        and facade.find_repo_root is getattr(facade, "_ORIG_FIND_REPO_ROOT", None)
        and facade.resolve_primary_repo_root
        is getattr(facade, "_ORIG_RESOLVE_PRIMARY_REPO_ROOT", None)
    )


def _load_cached_pair(
    facade: Any,
    cwd: str | Path | None = None,
    *,
    plugin_root: Path | None = None,
    user_config_path: str | Path | None = None,
    explicit_config_path: str | Path | None = None,
    inherit_worktree_config: bool = True,
) -> tuple[dict[str, Any], MappingProxyType[str, Any]]:
    env_sig = relevant_env_sig()
    use_plan_cache = _can_use_plan_cache(facade)
    plan_key: tuple[Any, ...] | None = None
    if use_plan_cache:
        cwd_str = os.fspath(cwd) if cwd is not None else os.getcwd()
        plan_key = (
            id(facade),
            cwd_str,
            os.fspath(plugin_root) if plugin_root is not None else "",
            os.fspath(user_config_path) if user_config_path is not None else "",
            os.fspath(explicit_config_path) if explicit_config_path is not None else "",
            bool(inherit_worktree_config),
            env_sig,
        )
        plan_hit = _PLAN_CACHE.get(plan_key)
        if plan_hit is not None:
            watched_paths, watched_sigs, raw_hit, ro_hit = plan_hit
            # Verify every watched config file (existence, mtime_ns, size, inode).
            valid = True
            for idx, p_str in enumerate(watched_paths):
                if _stat_sig_str(p_str) != watched_sigs[idx]:
                    valid = False
                    break
            if valid:
                return raw_hit, ro_hit

    proot, ucfg_paths, repo_roots, exp, watched = _resolve_layers_plan(
        facade,
        cwd=cwd,
        plugin_root=plugin_root,
        user_config_path=user_config_path,
        explicit_config_path=explicit_config_path,
        inherit_worktree_config=inherit_worktree_config,
    )
    if not _can_use_cache(facade):
        fresh = _build_merged_config(facade, proot, ucfg_paths, repo_roots, exp)
        return fresh, freeze_readonly(fresh)

    key = (
        id(facade),
        bool(inherit_worktree_config),
        str(proot),
        tuple(str(p) for p in ucfg_paths),
        tuple(str(r) for r in repo_roots),
        str(exp) if exp is not None else "",
        watched,
        env_sig,
    )
    with _CACHE_LOCK:
        hit = _CONFIG_CACHE.get(key)
    if hit is None:
        fresh = _build_merged_config(facade, proot, ucfg_paths, repo_roots, exp)
        hit = (fresh, freeze_readonly(fresh))
        with _CACHE_LOCK:
            _CONFIG_CACHE[key] = hit
    if plan_key is not None:
        watched_paths = tuple(w[0] for w in watched)
        watched_sigs = tuple((w[1], w[2], w[3], w[4]) for w in watched)
        with _CACHE_LOCK:
            _PLAN_CACHE[plan_key] = (watched_paths, watched_sigs, hit[0], hit[1])
    return hit


def load_config_cached(
    facade: Any,
    cwd: str | Path | None = None,
    *,
    plugin_root: Path | None = None,
    user_config_path: str | Path | None = None,
    explicit_config_path: str | Path | None = None,
    inherit_worktree_config: bool = True,
) -> dict[str, Any]:
    """Load merged config dict using mtime/size/env-invalidated cache and fast clone isolation."""
    raw, _ = _load_cached_pair(
        facade,
        cwd=cwd,
        plugin_root=plugin_root,
        user_config_path=user_config_path,
        explicit_config_path=explicit_config_path,
        inherit_worktree_config=inherit_worktree_config,
    )
    return fast_clone(raw)


def load_config_readonly_cached(
    facade: Any,
    cwd: str | Path | None = None,
    *,
    plugin_root: Path | None = None,
    user_config_path: str | Path | None = None,
    explicit_config_path: str | Path | None = None,
    inherit_worktree_config: bool = True,
) -> MappingProxyType[str, Any]:
    """Return an immutable MappingProxyType snapshot view with zero cloning overhead."""
    _, ro = _load_cached_pair(
        facade,
        cwd=cwd,
        plugin_root=plugin_root,
        user_config_path=user_config_path,
        explicit_config_path=explicit_config_path,
        inherit_worktree_config=inherit_worktree_config,
    )
    return ro
