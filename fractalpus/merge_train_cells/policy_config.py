from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Sequence

from ._common import (
    _AUTO_ON_GEARS,
    _DEFAULT_ASTRA_EFFORT,
    _DEFAULT_ASTRA_MODEL,
    _DEFAULT_GEAR_RANKS,
    _facade_attr,
    _load_fractalpus_submodule,
    _load_sibling_module,
    _resolve_scripts_dir,
)


def resolve_jev_live_config(config_path: Path | None = None) -> dict[str, Any]:
    """Resolve Jev live API configuration metadata without exposing secrets."""
    cfg_file = config_path if config_path is not None else (Path.home() / ".fractalpus" / "config.json")
    raw_cfg: dict[str, Any] = {}
    try:
        if cfg_file.is_file():
            loaded = json.loads(cfg_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                raw_cfg = loaded
    except Exception:
        raw_cfg = {}

    jev_section = raw_cfg.get("jev") if isinstance(raw_cfg.get("jev"), dict) else {}

    def _clean_str(val: Any) -> str | None:
        if isinstance(val, str):
            s = val.strip()
            return s if s else None
        return None

    endpoint = (
        _clean_str(jev_section.get("endpoint"))
        or _clean_str(jev_section.get("base_url"))
        or _clean_str(raw_cfg.get("endpoint"))
        or _clean_str(raw_cfg.get("base_url"))
    )
    model = _clean_str(jev_section.get("model")) or _clean_str(raw_cfg.get("model"))

    env_key = os.environ.get("JEV_API_KEY")
    if isinstance(env_key, str) and env_key.strip():
        return {
            "configured": True,
            "source": "env",
            "endpoint": endpoint,
            "model": model,
        }

    cfg_key = (
        _clean_str(jev_section.get("api_key"))
        or _clean_str(raw_cfg.get("JEV_API_KEY"))
        or _clean_str(raw_cfg.get("api_key"))
    )
    if cfg_key:
        return {
            "configured": True,
            "source": "config",
            "endpoint": endpoint,
            "model": model,
        }

    try:
        load_sibling = _facade_attr("_load_sibling_module", _load_sibling_module)
        scripts_dir = _facade_attr("_resolve_scripts_dir", _resolve_scripts_dir)()
        _jev = load_sibling("jev_adapter", base_dir=scripts_dir)
        if callable(getattr(_jev, "is_configured", None)) and _jev.is_configured():
            return {
                "configured": True,
                "source": "jev_adapter",
                "endpoint": endpoint,
                "model": model,
            }
    except Exception:
        pass

    return {
        "configured": False,
        "source": "none",
        "endpoint": endpoint,
        "model": model,
    }


def _iter_config_paths(repo_root: Path) -> list[Path]:
    return [
        repo_root / ".ops" / "fractalpus.json",
        repo_root / "fractalpus.config.json",
        Path.home() / ".config" / "fractalpus" / "config.json",
    ]


def _load_raw_json_config(path: Path) -> dict[str, Any]:
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def _resolve_active_gear(repo_root: Path) -> tuple[str, int]:
    """Resolve active gear (name, rank) cleanly without raising KeyError."""
    gear_name: str | None = None
    gears_map: dict[str, Any] = {}
    gs_module: Any = None
    load_sibling = _facade_attr("_load_sibling_module", _load_sibling_module)
    scripts_dir = _facade_attr("_resolve_scripts_dir", _resolve_scripts_dir)()
    default_gear_ranks = _facade_attr("_DEFAULT_GEAR_RANKS", _DEFAULT_GEAR_RANKS)
    try:
        gs_module = load_sibling("gear_shifting", base_dir=scripts_dir)
    except Exception:
        gs_module = None

    try:
        config_loader = load_sibling("config_loader", base_dir=scripts_dir)
        cfg = config_loader.load_config(cwd=repo_root) if hasattr(config_loader, "load_config") else {}
        if isinstance(cfg, dict):
            if isinstance(cfg.get("gears"), dict):
                gears_map.update(cfg["gears"])
            gs = cfg.get("gear_state")
            if isinstance(gs, dict):
                active = gs.get("active_gear")
                if isinstance(active, str) and active.strip():
                    gear_name = active.strip().lower()
                elif gs_module is not None and hasattr(gs_module, "resolve_gear"):
                    resolved = gs_module.resolve_gear(cfg)
                    if isinstance(resolved, dict):
                        rg = resolved.get("gear")
                        if isinstance(rg, str) and rg.strip():
                            gear_name = rg.strip().lower()
                if not gear_name:
                    for key in ("active_gear", "default", "current"):
                        val = gs.get(key)
                        if isinstance(val, str) and val.strip():
                            gear_name = val.strip().lower()
                            break
    except Exception:
        pass

    if not gear_name:
        iter_paths = _facade_attr("_iter_config_paths", _iter_config_paths)
        load_raw = _facade_attr("_load_raw_json_config", _load_raw_json_config)
        for cfg_path in iter_paths(repo_root):
            raw = load_raw(cfg_path)
            if not raw:
                continue
            if isinstance(raw.get("gears"), dict):
                for k, v in raw["gears"].items():
                    gears_map.setdefault(k, v)
            gs = raw.get("gear_state")
            if isinstance(gs, dict):
                for key in ("active_gear", "default", "current"):
                    val = gs.get(key)
                    if isinstance(val, str) and val.strip():
                        gear_name = val.strip().lower()
                        break
            if gear_name:
                break

    if not gear_name:
        return ("cruise", default_gear_ranks["cruise"])

    # Determine rank safely.
    rank: int | None = None
    entry = gears_map.get(gear_name)
    if isinstance(entry, dict) and isinstance(entry.get("rank"), int) and not isinstance(entry.get("rank"), bool):
        rank = entry["rank"]
    if rank is None and gs_module is not None:
        default_ranks = getattr(gs_module, "DEFAULT_GEAR_RANKS", None)
        if isinstance(default_ranks, dict) and isinstance(default_ranks.get(gear_name), int):
            rank = default_ranks[gear_name]
    if rank is None and gear_name in default_gear_ranks:
        rank = default_gear_ranks[gear_name]
    if rank is None:
        custom_default = getattr(gs_module, "CUSTOM_GEAR_DEFAULT_RANK", 50) if gs_module is not None else 50
        rank = custom_default if isinstance(custom_default, int) else 50
    return (gear_name, rank)


def _resolve_astra_policy(
    repo_root: Path,
    astra_audit: bool,
    astra_policy: str | None,
) -> dict[str, Any]:
    gear_name, gear_rank = _facade_attr("_resolve_active_gear", _resolve_active_gear)(repo_root)
    auto_on_gears = _facade_attr("_AUTO_ON_GEARS", _AUTO_ON_GEARS)
    auto_on = (gear_name in auto_on_gears) or (gear_rank >= 30)
    if astra_policy == "off":
        return {
            "enabled": False,
            "auto_on_gear": gear_name if auto_on else None,
            "policy": "off",
            "reason": "policy_off",
            "gear_name": gear_name,
            "gear_rank": gear_rank,
        }
    if astra_audit or auto_on:
        effective_policy = astra_policy if astra_policy is not None else ("gate" if auto_on else "warn")
        return {
            "enabled": True,
            "auto_on_gear": gear_name if auto_on else None,
            "policy": effective_policy,
            "reason": "auto_on_gear" if (auto_on and not astra_audit) else "explicit_flag",
            "gear_name": gear_name,
            "gear_rank": gear_rank,
        }
    return {
        "enabled": False,
        "auto_on_gear": None,
        "policy": astra_policy or "off",
        "reason": "gear_below_threshold" if astra_policy is not None else "disabled",
        "gear_name": gear_name,
        "gear_rank": gear_rank,
    }


def _resolve_jev_hook_flags(repo_root: Path, hook_names: Sequence[str]) -> dict[str, bool]:
    """Resolve jev.live_hooks flags from config_loader + raw JSON precedence fallback."""
    resolved: dict[str, bool] = {}
    enabled_seen = False
    used_merged_jev = False
    load_sibling = _facade_attr("_load_sibling_module", _load_sibling_module)
    scripts_dir = _facade_attr("_resolve_scripts_dir", _resolve_scripts_dir)()
    try:
        config_loader = load_sibling("config_loader", base_dir=scripts_dir)
        jev_cfg: Any = None
        if hasattr(config_loader, "resolve_jev_config"):
            jev_cfg = config_loader.resolve_jev_config(cwd=repo_root)
        else:
            cfg = config_loader.load_config(cwd=repo_root)
            if isinstance(cfg, dict) and isinstance(cfg.get("jev"), dict):
                jev_cfg = cfg["jev"]
        if isinstance(jev_cfg, dict) and jev_cfg:
            used_merged_jev = True
            if "enabled" in jev_cfg:
                enabled_seen = True
                if jev_cfg["enabled"] is not True:
                    return {name: False for name in hook_names}
            live_hooks = jev_cfg.get("live_hooks")
            if isinstance(live_hooks, dict):
                for name in hook_names:
                    if name in live_hooks:
                        resolved[name] = (live_hooks[name] is True)
    except Exception:
        pass

    if not used_merged_jev:
        # Fallback raw JSON files in precedence order (higher precedence wins, incl. explicit False).
        iter_paths = _facade_attr("_iter_config_paths", _iter_config_paths)
        load_raw = _facade_attr("_load_raw_json_config", _load_raw_json_config)
        for cfg_path in iter_paths(repo_root):
            if all(name in resolved for name in hook_names) and enabled_seen:
                break
            raw = load_raw(cfg_path)
            jev_raw = raw.get("jev")
            if not isinstance(jev_raw, dict):
                continue
            if not enabled_seen and "enabled" in jev_raw:
                enabled_seen = True
                if jev_raw["enabled"] is not True:
                    return {name: False for name in hook_names}
            live_hooks = jev_raw.get("live_hooks")
            if isinstance(live_hooks, dict):
                for name in hook_names:
                    if name not in resolved and name in live_hooks:
                        resolved[name] = (live_hooks[name] is True)

    for name in hook_names:
        resolved.setdefault(name, False)
    return resolved
