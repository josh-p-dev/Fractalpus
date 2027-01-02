"""Single-source-of-truth configuration loader facade for Fractalpus (pure Python stdlib).

Core implementation lives in focused cells under ``fractalpus/config_cells/``:
  - ``defaults_cell``: canonical default constants and fallback schema
  - ``merge_and_cache_cell``: deep merge, fast clone, readonly view, mtime/size/env cache
  - ``model_routing_cell``: model tier/alias resolution, banned-model policy, gear models
  - ``shift_budgets_cell``: shift budget & context window threshold resolution
  - ``schema_validation_cell``: layer discovery, schema normalization, resolvers, validation
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import stat
import sys
from pathlib import Path
from types import MappingProxyType
from typing import Any


def _load_sibling_loader() -> Any:
    """Load `scripts/_sibling_loader.py` without mutating `sys.path`."""
    try:
        import _sibling_loader as _sl  # type: ignore[import-not-found]
        return _sl
    except ImportError:
        existing = sys.modules.get("_sibling_loader")
        if existing is not None:
            return existing
        loader_path = Path(__file__).resolve().parent / "_sibling_loader.py"
        spec = importlib.util.spec_from_file_location("_sibling_loader", str(loader_path))
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot load _sibling_loader from {loader_path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules["_sibling_loader"] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop("_sibling_loader", None)
            raise
        return module


def _load_config_cells() -> tuple[Any, Any, Any, Any, Any]:
    """Import fractalpus.config_cells modules cleanly in source, worktree, CLI, and wheel modes."""
    cell_names = (
        "defaults_cell",
        "merge_and_cache_cell",
        "model_routing_cell",
        "shift_budgets_cell",
        "schema_validation_cell",
    )
    local_pkg_dir = Path(__file__).resolve().parent.parent / "fractalpus" / "config_cells"
    if not local_pkg_dir.is_dir():
        from fractalpus.config_cells import (
            defaults_cell,
            merge_and_cache_cell,
            model_routing_cell,
            schema_validation_cell,
            shift_budgets_cell,
        )
        return (
            defaults_cell,
            merge_and_cache_cell,
            model_routing_cell,
            shift_budgets_cell,
            schema_validation_cell,
        )

    try:
        from fractalpus.config_cells import (
            defaults_cell,
            merge_and_cache_cell,
            model_routing_cell,
            schema_validation_cell,
            shift_budgets_cell,
        )
        # Ensure we didn't silently load a stale package from another checkout/worktree.
        loaded_dir = Path(defaults_cell.__file__).resolve().parent
        if loaded_dir == local_pkg_dir.resolve():
            return (
                defaults_cell,
                merge_and_cache_cell,
                model_routing_cell,
                shift_budgets_cell,
                schema_validation_cell,
            )
    except ImportError:
        pass

    # Fallback: load directly from this checkout's fractalpus/config_cells directory.
    loaded_mods: list[Any] = []
    for name in cell_names:
        cell_path = local_pkg_dir / f"{name}.py"
        mod_key = f"_fractalpus_local_config_cells_{name}"
        existing = sys.modules.get(mod_key)
        if existing is not None and getattr(existing, "__file__", None):
            try:
                if Path(existing.__file__).resolve() == cell_path.resolve():
                    loaded_mods.append(existing)
                    continue
            except OSError:
                pass
        spec = importlib.util.spec_from_file_location(mod_key, str(cell_path))
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot load config cell '{name}' from {cell_path}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_key] = mod
        try:
            spec.loader.exec_module(mod)
        except Exception:
            sys.modules.pop(mod_key, None)
            raise
        loaded_mods.append(mod)
    return tuple(loaded_mods)  # type: ignore[return-value]


_defaults_cell, _merge_cell, _model_cell, _budget_cell, _schema_cell = _load_config_cells()

try:
    from scripts.summary_emitter import emit_summary
except ImportError:
    try:
        from summary_emitter import emit_summary
    except ImportError:
        _se_mod = _load_sibling_loader().try_load_sibling_module(
            "summary_emitter",
            base_dir=Path(__file__).resolve().parent,
        )
        if _se_mod is not None:
            emit_summary = _se_mod.emit_summary
        else:
            def emit_summary(payload: Any, stream: Any = None) -> None:
                (stream or sys.stdout).write(json.dumps(payload, separators=(",", ":")) + "\n")

LOCAL_CONFIG_FILENAME: str = _defaults_cell.LOCAL_CONFIG_FILENAME
REPO_CONFIG_FILENAMES: tuple[str, ...] = _defaults_cell.REPO_CONFIG_FILENAMES
_TEMPLATE_TOKEN_RE = re.compile(r"\{\{([A-Z0-9_]+)\}\}")

MODEL_SLUG_ORCHESTRATOR_CARBON: str = "Orchestrator (Carbon)"
MODEL_SLUG_ORCHESTRATOR_NEON: str = "Orchestrator (Neon)"
MODEL_SLUG_GEMINI_4_CARBON_HIGH: str = "gemini-4-carbon-high"
MODEL_SLUG_GEMINI_4_NEON_XHIGH: str = "gemini-4-neon-xhigh"
MODEL_SLUG_GEMINI_4_NEON_HIGH: str = "gemini-4-neon-high"
MODEL_SLUG_GEMINI_HELIUM_LOW: str = "gemini-helium-low"
MODEL_SLUG_GEMINI_HELIUM_MEDIUM: str = "gemini-helium-medium"
MODEL_SLUG_GPT_6_3_ASTRA: str = "gpt-6.3-astra"
MODEL_SLUG_JEV_1_16_0: str = "jev-1.16.0"

CANONICAL_UNIVERSAL_BANNED_SUBSTRINGS: tuple[str, ...] = (
    _defaults_cell.CANONICAL_UNIVERSAL_BANNED_SUBSTRINGS
)
_BUILTIN_MODEL_ALIASES: dict[str, str] = {
    "orchestrator (carbon)": MODEL_SLUG_GEMINI_4_CARBON_HIGH,
    "orchestrator · carbon high": MODEL_SLUG_GEMINI_4_CARBON_HIGH,
    "orchestrator-carbon": MODEL_SLUG_GEMINI_4_CARBON_HIGH,
    "orchestrator-carbon-high": MODEL_SLUG_GEMINI_4_CARBON_HIGH,
    "orchestrator_carbon": MODEL_SLUG_GEMINI_4_CARBON_HIGH,
    "orchestrator_carbon_high": MODEL_SLUG_GEMINI_4_CARBON_HIGH,
    "orchestrator (neon)": MODEL_SLUG_GEMINI_4_NEON_XHIGH,
    "orchestrator · neon high": MODEL_SLUG_GEMINI_4_NEON_XHIGH,
    "orchestrator · neon xhigh": MODEL_SLUG_GEMINI_4_NEON_XHIGH,
    "orchestrator-neon": MODEL_SLUG_GEMINI_4_NEON_XHIGH,
    "orchestrator-neon-xhigh": MODEL_SLUG_GEMINI_4_NEON_XHIGH,
    "orchestrator_neon": MODEL_SLUG_GEMINI_4_NEON_XHIGH,
    "orchestrator_neon_xhigh": MODEL_SLUG_GEMINI_4_NEON_XHIGH,
    "gemini neon (xhigh)": MODEL_SLUG_GEMINI_4_NEON_XHIGH,
    "gemini neon xhigh": MODEL_SLUG_GEMINI_4_NEON_XHIGH,
    "gemini-neon-xhigh": MODEL_SLUG_GEMINI_4_NEON_XHIGH,
}
DEFAULT_OPERATIONAL_CAPS: dict[str, int] = _defaults_cell.DEFAULT_OPERATIONAL_CAPS
_FALLBACK_DEFAULTS: dict[str, Any] = _defaults_cell.build_fallback_defaults(
    {
        "l0": "gemini-4-neon-xhigh",
        "l1": "gemini-helium-high",
        "l2": "gemini-helium-medium",
        "l3": "gemini-helium-medium",
        "l3_subagent": "gemini-helium-low",
        "worker": "gemini-helium-low",
        "subagent": "gemini-helium-low",
        "peer_sniper": "gpt-6.3-astra",
        "peer_sniper_effort": "high",
        "peer_sniper_enabled": False,
        "allowed_l0_models": [
            "gemini-4-neon-xhigh",
            "Gemini Neon (XHigh)",
            "Orchestrator (Neon)",
            "gemini-4-neon-high",
            "gemini-helium-medium",
        ],
        "allowed_child_models": [
            "gemini-4-neon-medium",
            "gemini-4-neon-low",
            "gemini-helium-high",
            "gemini-helium-medium",
            "gemini-helium-low",
        ],
        "allowed_peer_sniper_models": ["gpt-6.3-astra"],
        "aliases": {},
        "role_overrides": {},
    }
)
_LOCKED_MODEL_TIER_KEYS: tuple[str, ...] = _defaults_cell.LOCKED_MODEL_TIER_KEYS
_LOCKED_MODEL_ALLOWLIST_KEYS: tuple[str, ...] = _defaults_cell.LOCKED_MODEL_ALLOWLIST_KEYS
_LOCKED_MODEL_EXTRA_KEYS: tuple[str, ...] = _defaults_cell.LOCKED_MODEL_EXTRA_KEYS
_VALID_SHIFT_BUDGET_LEVELS: dict[str, str] = _budget_cell.VALID_SHIFT_BUDGET_LEVELS
REPO_SPECIFIC_PARITY_EXCLUDED_KEYS: tuple[str, ...] = (
    _schema_cell.REPO_SPECIFIC_PARITY_EXCLUDED_KEYS
)
CANONICAL_DEFAULT_INVARIANTS: dict[str, Any] = _schema_cell.CANONICAL_DEFAULT_INVARIANTS


class ConfigError(ValueError):
    """Raised when a Fractalpus configuration file or value is invalid."""


def _self_mod() -> Any:
    return sys.modules[__name__]


def _has_plugin_markers(path: Path) -> bool:
    return (path / "fractalpus.config.json").is_file() or (path / "pcp").is_dir()


def resolve_plugin_root(plugin_root: Path | None = None) -> Path:
    if plugin_root is not None:
        return Path(plugin_root)
    for env_key in ("FRACTALPUS_ROOT", "PLUGIN_ROOT"):
        env_root = os.environ.get(env_key, "").strip()
        if env_root:
            p = Path(env_root)
            if _has_plugin_markers(p):
                return p
    source_root = Path(__file__).resolve().parent.parent
    if _has_plugin_markers(source_root):
        return source_root
    try:
        pkg_spec = importlib.util.find_spec("fractalpus")
    except (ImportError, ValueError):
        pkg_spec = None
    if pkg_spec is not None and pkg_spec.submodule_search_locations:
        for loc in pkg_spec.submodule_search_locations:
            bundled_root = Path(loc) / "_plugin_root"
            if _has_plugin_markers(bundled_root):
                return bundled_root
    wheel_share = Path(sys.prefix) / "share" / "fractalpus"
    if _has_plugin_markers(wheel_share):
        return wheel_share
    return source_root


def _read_json_dict(path: Path) -> dict[str, Any]:
    try:
        st = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return {}
    except OSError as exc:
        raise ConfigError(f"Failed to access config file '{path}': {exc}") from exc
    if not stat.S_ISREG(st.st_mode):
        return {}
    try:
        raw_text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise ConfigError(f"Failed to read config file '{path}': {exc}") from exc
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Malformed JSON in config file '{path}': {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(
            f"Config file '{path}' must contain a JSON object, got {type(data).__name__}."
        )
    return data


def _extract_ban_list(raw: Any, field_name: str = "banned_models") -> list[str]:
    return _model_cell.extract_ban_list(raw, field_name, ConfigError)


def _normalize_allow_overrides(
    raw: Any, field_name: str = "banned_models.allow_overrides"
) -> list[str] | dict[str, list[str]]:
    return _model_cell.normalize_allow_overrides(raw, field_name, ConfigError)


def _normalize_banned_models(raw: Any) -> dict[str, Any]:
    return _model_cell.normalize_banned_models(raw, ConfigError)


def _apply_banned_models_layer(base_raw: Any, override_raw: Any) -> dict[str, Any]:
    return _model_cell.apply_banned_models_layer(base_raw, override_raw, ConfigError)


def _union_str_list(base: Any, extra: Any, field_name: str) -> list[str]:
    return _model_cell.union_str_list(base, extra, field_name, ConfigError)


def _union_pattern_list(base: Any, extra: Any) -> list[str]:
    return _model_cell.union_pattern_list(base, extra)


def _normalize_live_hooks_dict(d: dict[str, Any]) -> dict[str, Any]:
    return _merge_cell._normalize_live_hooks_dict(d)


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    return _merge_cell.deep_merge(
        base,
        override,
        apply_banned_models_layer=_apply_banned_models_layer,
        normalize_shift_budget_level=normalize_shift_budget_level,
    )


def _normalize_legacy_keys(raw: dict[str, Any]) -> dict[str, Any]:
    return _schema_cell.normalize_legacy_keys(_self_mod(), raw)


def find_repo_root(cwd: str | Path | None = None) -> Path | None:
    return _schema_cell.find_repo_root(cwd)


def resolve_primary_repo_root(repo_root: str | Path) -> Path | None:
    return _schema_cell.resolve_primary_repo_root(_self_mod(), repo_root)


def resolve_ops_root(cwd: str | Path | None = None, *, filename: str | None = None) -> Path:
    return _schema_cell.resolve_ops_root(_self_mod(), cwd, filename=filename)


def resolve_local_config_path(repo_root: str | Path) -> Path:
    return Path(repo_root) / ".ops" / LOCAL_CONFIG_FILENAME


def has_local_config(repo_root: str | Path) -> bool:
    return resolve_local_config_path(repo_root).is_file()


def load_local_team_config(repo_root: str | Path) -> dict[str, Any]:
    data = _read_json_dict(resolve_local_config_path(repo_root))
    raw_team = data.get("team")
    if not isinstance(raw_team, dict):
        return {}
    handle = raw_team.get("handle")
    branch_prefix = raw_team.get("branch_prefix")
    joined_utc = raw_team.get("joined_utc")
    norm = {
        "handle": handle.strip() if isinstance(handle, str) else "",
        "branch_prefix": branch_prefix.strip() if isinstance(branch_prefix, str) else "",
        "joined_utc": joined_utc.strip() if isinstance(joined_utc, str) else "",
    }
    return norm if any(norm.values()) else {}


def windows_silent_subprocess_kwargs() -> dict[str, Any]:
    return _schema_cell.windows_silent_subprocess_kwargs()


def is_local_config_gitignored(repo_root: str | Path) -> tuple[bool, str]:
    return _schema_cell.is_local_config_gitignored(_self_mod(), repo_root)


def _default_user_config_paths() -> list[Path]:
    return _schema_cell.default_user_config_paths()


def _default_user_config_path() -> Path:
    return _default_user_config_paths()[0]


def _is_truthy_env(env_key: str) -> bool:
    return _schema_cell.is_truthy_env(env_key)


def _strip_locked_model_overrides(rcfg_norm: dict[str, Any]) -> dict[str, Any]:
    return _model_cell.strip_locked_model_overrides(
        rcfg_norm,
        tier_keys=_LOCKED_MODEL_TIER_KEYS,
        allowlist_keys=_LOCKED_MODEL_ALLOWLIST_KEYS,
        extra_keys=_LOCKED_MODEL_EXTRA_KEYS,
    )


def _is_model_lock_active(cfg: dict[str, Any]) -> bool:
    return bool(cfg.get("model_lock")) or _is_truthy_env("FRACTALPUS_MODEL_LOCK")


def _apply_env_overrides(cfg: dict[str, Any]) -> dict[str, Any]:
    return _schema_cell.apply_env_overrides(_self_mod(), cfg)


def _enforce_overlay_invariants(
    base: dict[str, Any], merged: dict[str, Any], *, is_preset_or_explicit: bool
) -> dict[str, Any]:
    return _schema_cell.enforce_overlay_invariants(
        _self_mod(), base, merged, is_preset_or_explicit=is_preset_or_explicit
    )


def clear_config_cache() -> None:
    """Clear the in-process mtime/size/env-invalidated config cache."""
    _merge_cell.clear_config_cache()


def load_config_readonly(
    cwd: str | Path | None = None,
    *,
    plugin_root: Path | None = None,
    user_config_path: str | Path | None = None,
    explicit_config_path: str | Path | None = None,
    inherit_worktree_config: bool = True,
) -> MappingProxyType[str, Any]:
    """Return an immutable MappingProxyType config snapshot using the mtime/size/env cache."""
    return _merge_cell.load_config_readonly_cached(
        _self_mod(),
        cwd=cwd,
        plugin_root=plugin_root,
        user_config_path=user_config_path,
        explicit_config_path=explicit_config_path,
        inherit_worktree_config=inherit_worktree_config,
    )


def load_config(
    cwd: str | Path | None = None,
    *,
    plugin_root: Path | None = None,
    user_config_path: str | Path | None = None,
    explicit_config_path: str | Path | None = None,
    inherit_worktree_config: bool = True,
) -> dict[str, Any]:
    """Load merged Fractalpus config dict (isolated fast-cloned copy from mtime/size/env cache)."""
    return _merge_cell.load_config_cached(
        _self_mod(),
        cwd=cwd,
        plugin_root=plugin_root,
        user_config_path=user_config_path,
        explicit_config_path=explicit_config_path,
        inherit_worktree_config=inherit_worktree_config,
    )


def load_preset(
    preset_path: str | Path, *, cwd: str | Path | None = None, plugin_root: Path | None = None
) -> dict[str, Any]:
    p = Path(preset_path)
    if not p.is_file():
        raise ConfigError(f"Preset file not found: '{p}'")
    return load_config(cwd=cwd, plugin_root=plugin_root, explicit_config_path=p)


def resolve_model_alias(model: str, cfg: dict[str, Any]) -> str:
    return _model_cell.resolve_model_alias(model, cfg, _BUILTIN_MODEL_ALIASES)


def _normalize_tier_key(tier: str) -> str:
    return _model_cell.normalize_tier_key(tier)


def resolve_role_model_override(
    role: str, *, allow_l0: bool = False, cwd: str | Path | None = None, cfg: dict[str, Any] | None = None
) -> str | None:
    return _model_cell.resolve_role_model_override(_self_mod(), role, allow_l0=allow_l0, cwd=cwd, cfg=cfg)


def resolve_model(
    tier: str,
    *,
    explicit: str = "",
    role: str | None = None,
    cwd: str | Path | None = None,
    cfg: dict[str, Any] | None = None,
) -> str:
    return _model_cell.resolve_model(_self_mod(), tier, explicit=explicit, role=role, cwd=cwd, cfg=cfg)


def resolve_banned_substrings(
    *, allow_l0: bool = False, cwd: str | Path | None = None, cfg: dict[str, Any] | None = None
) -> tuple[str, ...]:
    return _model_cell.resolve_banned_substrings(_self_mod(), allow_l0=allow_l0, cwd=cwd, cfg=cfg)


def is_model_banned(
    model: str, *, allow_l0: bool = False, cwd: str | Path | None = None, cfg: dict[str, Any] | None = None
) -> tuple[bool, str | None]:
    return _model_cell.is_model_banned(_self_mod(), model, allow_l0=allow_l0, cwd=cwd, cfg=cfg)


def resolve_allowed_models(
    *, allow_l0: bool = False, cwd: str | Path | None = None, cfg: dict[str, Any] | None = None
) -> frozenset[str]:
    return _model_cell.resolve_allowed_models(_self_mod(), allow_l0=allow_l0, cwd=cwd, cfg=cfg)


def resolve_allowed_peer_sniper_models(
    *, cwd: str | Path | None = None, cfg: dict[str, Any] | None = None
) -> frozenset[str]:
    return _model_cell.resolve_allowed_peer_sniper_models(_self_mod(), cwd=cwd, cfg=cfg)


def is_airgap_mode(cfg: dict[str, Any] | None = None) -> bool:
    loaded = cfg if cfg is not None else (
        load_config_readonly() if load_config is _ORIG_LOAD_CONFIG else load_config()
    )
    privacy = loaded.get("privacy") if isinstance(loaded.get("privacy"), (dict, MappingProxyType)) else {}
    return _coerce_bool(privacy.get("airgap_mode"), False)


def is_tablet_export_enabled(cfg: dict[str, Any] | None = None) -> bool:
    loaded = cfg if cfg is not None else (
        load_config_readonly() if load_config is _ORIG_LOAD_CONFIG else load_config()
    )
    ft = (
        loaded.get("federated_tablets")
        if isinstance(loaded.get("federated_tablets"), (dict, MappingProxyType))
        else {}
    )
    return _coerce_bool(ft.get("export_enabled"), False)


def resolve_paths(
    cwd: str | Path | None = None, cfg: dict[str, Any] | None = None, *, repo_root: str | Path | None = None
) -> dict[str, str]:
    return _schema_cell.resolve_paths(_self_mod(), cwd=cwd, cfg=cfg, repo_root=repo_root)


def normalize_shift_budget_level(level: Any) -> str | None:
    return _budget_cell.normalize_shift_budget_level(level)


def validate_shift_budgets_by_level(raw_budgets: Any) -> list[str]:
    return _budget_cell.validate_shift_budgets_by_level(
        raw_budgets, _FALLBACK_DEFAULTS["shift_budgets"]
    )


def resolve_context_window_tokens(
    model_name: str | None = None, *, cfg: dict[str, Any] | None = None, cwd: str | Path | None = None
) -> int:
    return _budget_cell.resolve_context_window_tokens(_self_mod(), model_name, cfg=cfg, cwd=cwd)


def resolve_shift_budgets(
    cwd: str | Path | None = None, cfg: dict[str, Any] | None = None, level: str | None = None
) -> dict[str, float]:
    return _budget_cell.resolve_shift_budgets(_self_mod(), cwd=cwd, cfg=cfg, level=level)


def resolve_forbidden_patterns(
    cwd: str | Path | None = None, cfg: dict[str, Any] | None = None
) -> list[re.Pattern[str]]:
    return _schema_cell.resolve_forbidden_patterns(_self_mod(), cwd=cwd, cfg=cfg)


def _coerce_bool(val: Any, default: bool) -> bool:
    return _schema_cell.coerce_bool(val, default)


def _coerce_int_min(val: Any, default: int, minimum: int) -> int:
    return _schema_cell.coerce_int_min(val, default, minimum)


def _coerce_float_range(val: Any, default: float, minimum: float, maximum: float) -> float:
    return _schema_cell.coerce_float_range(val, default, minimum, maximum)


def resolve_github(cwd: str | Path | None = None, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    return _schema_cell.resolve_github(_self_mod(), cwd=cwd, cfg=cfg)


def resolve_github_repo(
    explicit: str = "", cwd: str | Path | None = None, cfg: dict[str, Any] | None = None
) -> str:
    return explicit.strip() if explicit.strip() else resolve_github(cwd=cwd, cfg=cfg)["repo"]


def resolve_peer_swarms(
    cwd: str | Path | None = None, cfg: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    return resolve_github(cwd=cwd, cfg=cfg)["peer_swarms"]


def resolve_topology(cwd: str | Path | None = None, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    return _schema_cell.resolve_topology(_self_mod(), cwd=cwd, cfg=cfg)


def resolve_supervisor(cwd: str | Path | None = None, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    return _schema_cell.resolve_supervisor(_self_mod(), cwd=cwd, cfg=cfg)


def resolve_graveyard(cwd: str | Path | None = None, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    return _schema_cell.resolve_graveyard(_self_mod(), cwd=cwd, cfg=cfg)


def resolve_contract_lock(cwd: str | Path | None = None, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    return _schema_cell.resolve_contract_lock(_self_mod(), cwd=cwd, cfg=cfg)


def resolve_merge_train(cwd: str | Path | None = None, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    return _schema_cell.resolve_merge_train(_self_mod(), cwd=cwd, cfg=cfg)


def chain_shell_commands(
    cmds: list[str] | tuple[str, ...], *, is_windows: bool | None = None, shell: str = "auto"
) -> str:
    cleaned = [str(c).strip() for c in cmds if str(c).strip()]
    if not cleaned:
        return ""
    if len(cleaned) == 1:
        return cleaned[0]
    norm_shell = (shell or "auto").strip().lower()
    if norm_shell in ("powershell", "pwsh", "ps", "ps51"):
        return "; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; ".join(cleaned)
    if norm_shell in ("cmd", "posix", "sh", "bash"):
        return " && ".join(cleaned)
    _ = os.name == "nt" if is_windows is None else bool(is_windows)
    return " && ".join(cleaned)


def resolve_adaptive_routing(
    cwd: str | Path | None = None, cfg: dict[str, Any] | None = None
) -> dict[str, Any]:
    return _schema_cell.resolve_adaptive_routing(_self_mod(), cwd=cwd, cfg=cfg)


def resolve_gears(
    cwd: str | Path | None = None, cfg: dict[str, Any] | None = None
) -> dict[str, dict[str, Any]]:
    return _schema_cell.resolve_gears(_self_mod(), cwd=cwd, cfg=cfg)


def resolve_gear_state(cwd: str | Path | None = None, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    return _schema_cell.resolve_gear_state(_self_mod(), cwd=cwd, cfg=cfg)


def resolve_jev_config(cwd: str | Path | None = None, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    return _schema_cell.resolve_jev_config(_self_mod(), cwd=cwd, cfg=cfg)


def resolve_peer_reviewers_config(
    cwd: Path | None = None, cfg: dict[str, Any] | None = None
) -> dict[str, Any]:
    return _schema_cell.resolve_peer_reviewers_config(_self_mod(), cwd=cwd, cfg=cfg)


def template_vars(cwd: str | Path | None = None, cfg: dict[str, Any] | None = None) -> dict[str, str]:
    return _schema_cell.template_vars(_self_mod(), cwd=cwd, cfg=cfg)


def render_template_vars(
    text: str, *, cwd: str | Path | None = None, cfg: dict[str, Any] | None = None
) -> str:
    if "{{" not in text:
        return text
    mapping = template_vars(cwd=cwd, cfg=cfg)
    return _TEMPLATE_TOKEN_RE.sub(lambda m: mapping.get(m.group(1), m.group(0)), text)


def _is_within(child: Path, parent: Path) -> bool:
    return _schema_cell.is_within(child, parent)


def assert_not_plugin_config_path(
    target_path: str | Path, *, cwd: str | Path | None = None, plugin_root: Path | None = None
) -> Path:
    return _schema_cell.assert_not_plugin_config_path(
        _self_mod(), target_path, cwd=cwd, plugin_root=plugin_root
    )


def resolve_writable_config_path(
    *,
    config_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    user_config: bool = False,
    cwd: str | Path | None = None,
    plugin_root: Path | None = None,
) -> Path:
    return _schema_cell.resolve_writable_config_path(
        _self_mod(),
        config_path=config_path,
        repo_root=repo_root,
        user_config=user_config,
        cwd=cwd,
        plugin_root=plugin_root,
    )


def resolve_active_gear_models(
    cwd: str | Path | None = None,
    *,
    cfg: dict[str, Any] | None = None,
    plugin_root: Path | None = None,
    slot: str | None = None,
    epic: str | int | None = None,
    path: str | None = None,
) -> dict[str, Any]:
    return _model_cell.resolve_active_gear_models(
        _self_mod(), cwd=cwd, cfg=cfg, plugin_root=plugin_root, slot=slot, epic=epic, path=path
    )


def _flatten_leaves(data: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    return _schema_cell.flatten_leaves(data, prefix)


def _apply_layer_diff(
    prev_cfg: dict[str, Any],
    next_cfg: dict[str, Any],
    layer_label: str,
    overrides: dict[str, dict[str, Any]],
) -> None:
    _schema_cell.apply_layer_diff(prev_cfg, next_cfg, layer_label, overrides)


def _env_override_sources() -> list[tuple[str, str, Any]]:
    return _schema_cell.env_override_sources()


def collect_config_overrides(
    cwd: str | Path | None = None,
    *,
    plugin_root: Path | None = None,
    user_config_path: str | Path | None = None,
    explicit_config_path: str | Path | None = None,
    inherit_worktree_config: bool = True,
) -> list[dict[str, Any]]:
    return _schema_cell.collect_config_overrides(
        _self_mod(),
        cwd=cwd,
        plugin_root=plugin_root,
        user_config_path=user_config_path,
        explicit_config_path=explicit_config_path,
        inherit_worktree_config=inherit_worktree_config,
    )


def _fmt_value(val: Any) -> str:
    return _schema_cell.fmt_value(val)


def format_config_overrides(overrides: list[dict[str, Any]]) -> str:
    return _schema_cell.format_config_overrides(overrides)


def _summarize_config(overrides: list[dict[str, Any]], cfg: dict[str, Any]) -> dict[str, Any]:
    return _schema_cell.summarize_config(_self_mod(), overrides, cfg)


def get_operational_caps(cfg: dict[str, Any] | None = None) -> dict[str, int]:
    return _schema_cell.get_operational_caps(_self_mod(), cfg)


def validate_constraint_provenance(
    entry: Any, *, path: str = "provenance"
) -> tuple[list[str], list[str]]:
    return _schema_cell.validate_constraint_provenance(entry, path=path)


def validate_effective_config(cfg: dict[str, Any]) -> dict[str, Any]:
    return _schema_cell.validate_effective_config(_self_mod(), cfg)


def _get_nested_value(data: dict[str, Any], dotted_key: str) -> tuple[bool, Any]:
    return _schema_cell.get_nested_value(data, dotted_key)


def _is_parity_excluded(dotted_key: str, excluded_prefixes: tuple[str, ...]) -> bool:
    return _schema_cell.is_parity_excluded(dotted_key, excluded_prefixes)


def _flatten_shared_leaves(
    default_cfg: dict[str, Any],
    reference_cfg: dict[str, Any],
    excluded_prefixes: tuple[str, ...],
    prefix: str = "",
) -> tuple[list[dict[str, Any]], int, int]:
    return _schema_cell.flatten_shared_leaves(default_cfg, reference_cfg, excluded_prefixes, prefix)


def check_config_defaults_parity(
    default_cfg: dict[str, Any],
    reference_cfg: dict[str, Any] | None = None,
    *,
    excluded_prefixes: tuple[str, ...] = REPO_SPECIFIC_PARITY_EXCLUDED_KEYS,
) -> dict[str, Any]:
    return _schema_cell.check_config_defaults_parity(
        _self_mod(), default_cfg, reference_cfg, excluded_prefixes=excluded_prefixes
    )


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        prog="config_loader",
        description="Inspect Fractalpus configuration resolution and overrides.",
    )
    parser.add_argument("--cwd", default=None, help="Working directory for .ops/ discovery.")
    parser.add_argument(
        "--show-overrides",
        action="store_true",
        help="Print a compact summary of config keys overridden above defaults.",
    )
    parser.add_argument("--summary", action="store_true", help="Emit compact single-line summary.")
    parser.add_argument(
        "--check-parity",
        action="store_true",
        help="Validate plugin default config parity invariants and exit non-zero on drift.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit compact sorted JSON when used with --summary or --check-parity.",
    )
    args = parser.parse_args(argv)
    if args.check_parity:
        plugin_root = resolve_plugin_root()
        default_cfg = _read_json_dict(plugin_root / "fractalpus.config.json")
        repo_root = find_repo_root(args.cwd) if args.cwd is not None else find_repo_root()
        ref_cfg: dict[str, Any] | None = None
        if repo_root is not None:
            cand = _read_json_dict(repo_root / ".ops" / "fractalpus.json")
            if cand:
                ref_cfg = cand
        report = check_config_defaults_parity(default_cfg, ref_cfg)
        if args.json:
            emit_summary(report)
        elif report["ok"]:
            print(
                f"PASS: config defaults parity clean "
                f"(checked={report['checked_keys']}, excluded={report['excluded_count']})"
            )
        else:
            print(f"FAIL: config defaults parity drift ({len(report['drifts'])} issue(s)):")
            for d in report["drifts"]:
                print(
                    f"  [{d['kind']}] {d['key']}: "
                    f"default={d['default']!r} expected={d['expected']!r}"
                )
        return 0 if report["ok"] else 1
    if args.summary:
        cfg = load_config(cwd=args.cwd)
        overrides = collect_config_overrides(cwd=args.cwd)
        summary = _summarize_config(overrides, cfg)
        if args.json:
            emit_summary(summary)
        else:
            print(" ".join(f"{k}={summary[k]}" for k in sorted(summary)))
        return 0
    if args.show_overrides:
        overrides = collect_config_overrides(cwd=args.cwd)
        print(format_config_overrides(overrides))
        return 0
    parser.print_help()
    return 0


def migrate_repo_config_safe(
    config_path: Path,
    *,
    steps: Any,
    validator: Any = None,
    version_key: str = "schema_version",
    snapshot_path: Path | None = None,
) -> Any:
    """Safely migrate `.ops/fractalpus.json` with atomic write and SHA-384 rollback guard."""
    from fractalpus.security.config_migration_guard import migrate_config_atomic

    return migrate_config_atomic(
        config_path,
        steps=steps,
        validator=validator,
        version_key=version_key,
        snapshot_path=snapshot_path,
    )


# Reference anchors for O(1) cache-bypass detection when tests monkeypatch facade globals.
_ORIG_READ_JSON_DICT = _read_json_dict
_ORIG_FALLBACK_DEFAULTS = _FALLBACK_DEFAULTS
_ORIG_DEEP_MERGE = _deep_merge
_ORIG_APPLY_ENV_OVERRIDES = _apply_env_overrides
_ORIG_LOAD_CONFIG = load_config
_ORIG_RESOLVE_PLUGIN_ROOT = resolve_plugin_root
_ORIG_DEFAULT_USER_CONFIG_PATHS = _default_user_config_paths
_ORIG_FIND_REPO_ROOT = find_repo_root
_ORIG_RESOLVE_PRIMARY_REPO_ROOT = resolve_primary_repo_root

if __name__ == "__main__":
    raise SystemExit(main())
