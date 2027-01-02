"""Model tier resolution, alias expansion, banned-model enforcement, and gear model lookup."""
from __future__ import annotations

import copy
import importlib.util
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any


def extract_ban_list(raw: Any, field_name: str, config_error_cls: type[Exception]) -> list[str]:
    """Validate and normalize a ban substring list; never iterate characters of a string."""
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        raise config_error_cls(
            f"{field_name} must be a list of non-empty strings, got {type(raw).__name__}."
        )
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise config_error_cls(
                f"{field_name} entries must be strings, got {type(item).__name__}."
            )
        cleaned = item.strip().lower()
        if cleaned and cleaned not in out:
            out.append(cleaned)
    return out


def normalize_allow_overrides(
    raw: Any,
    field_name: str,
    config_error_cls: type[Exception],
) -> list[str] | dict[str, list[str]]:
    """Normalize `banned_models.allow_overrides` accepting both list[str] and dict[str, list[str]]."""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        return extract_ban_list(raw, field_name, config_error_cls)
    if isinstance(raw, Mapping):
        out: dict[str, list[str]] = {}
        for k, v in raw.items():
            key = str(k).strip().lower()
            if not key:
                continue
            out[key] = extract_ban_list(v, f"{field_name}.{k}", config_error_cls)
        return out
    raise config_error_cls(
        f"{field_name} must be a list of strings or an object mapping tiers to lists of strings, "
        f"got {type(raw).__name__}."
    )


def normalize_banned_models(raw: Any, config_error_cls: type[Exception]) -> dict[str, Any]:
    """Normalize canonical dict or legacy list `banned_models` into canonical dict."""
    empty: dict[str, Any] = {
        "mode": "merge",
        "universal_substrings": [],
        "child_only_substrings": [],
        "unban_substrings": [],
        "child_only_unban_substrings": [],
        "allow_overrides": [],
    }
    if raw is None:
        return empty
    if isinstance(raw, (list, tuple)):
        return {
            "mode": "merge",
            "universal_substrings": extract_ban_list(raw, "banned_models", config_error_cls),
            "child_only_substrings": [],
            "unban_substrings": [],
            "child_only_unban_substrings": [],
            "allow_overrides": [],
        }
    if not isinstance(raw, Mapping):
        raise config_error_cls(
            f"banned_models must be an object or list of strings, got {type(raw).__name__}."
        )
    raw_mode = raw.get("mode", "merge")
    if raw_mode is None:
        mode = "merge"
    elif isinstance(raw_mode, str):
        mode = raw_mode.strip().lower() or "merge"
    else:
        raise config_error_cls(
            f"banned_models.mode must be 'merge' or 'replace', got {type(raw_mode).__name__}."
        )
    if mode not in ("merge", "replace"):
        raise config_error_cls(
            f"banned_models.mode must be 'merge' or 'replace', got {mode!r}."
        )
    return {
        "mode": mode,
        "universal_substrings": extract_ban_list(
            raw.get("universal_substrings"), "banned_models.universal_substrings", config_error_cls
        ),
        "child_only_substrings": extract_ban_list(
            raw.get("child_only_substrings"), "banned_models.child_only_substrings", config_error_cls
        ),
        "unban_substrings": extract_ban_list(
            raw.get("unban_substrings"), "banned_models.unban_substrings", config_error_cls
        ),
        "child_only_unban_substrings": extract_ban_list(
            raw.get("child_only_unban_substrings"),
            "banned_models.child_only_unban_substrings",
            config_error_cls,
        ),
        "allow_overrides": normalize_allow_overrides(
            raw.get("allow_overrides"), "banned_models.allow_overrides", config_error_cls
        ),
    }


def union_str_list(
    base: Any,
    extra: Any,
    field_name: str,
    config_error_cls: type[Exception],
) -> list[str]:
    merged: list[str] = []
    for src in (base, extra):
        for item in extract_ban_list(src, field_name, config_error_cls):
            if item not in merged:
                merged.append(item)
    return merged


def union_pattern_list(base: Any, extra: Any) -> list[str]:
    """Set-preserving union of nonblank regex pattern lists, preserving order and verbatim text."""
    merged: list[str] = []
    seen: set[str] = set()
    for src in (base, extra):
        if isinstance(src, (list, tuple)):
            for item in src:
                if isinstance(item, str) and item.strip() and item not in seen:
                    seen.add(item)
                    merged.append(item)
    return merged


def apply_banned_models_layer(
    base_raw: Any,
    override_raw: Any,
    config_error_cls: type[Exception],
) -> dict[str, Any]:
    """Merge a higher-precedence `banned_models` layer onto `base_raw`."""
    norm_base = normalize_banned_models(base_raw, config_error_cls)
    norm_ov = normalize_banned_models(override_raw, config_error_cls)
    if norm_ov["mode"] == "replace":
        univ = list(norm_ov["universal_substrings"])
        child = list(norm_ov["child_only_substrings"])
        allow: list[str] | dict[str, list[str]] = copy.deepcopy(norm_ov["allow_overrides"])
    else:
        univ = union_str_list(
            norm_base["universal_substrings"],
            norm_ov["universal_substrings"],
            "banned_models.universal_substrings",
            config_error_cls,
        )
        child = union_str_list(
            norm_base["child_only_substrings"],
            norm_ov["child_only_substrings"],
            "banned_models.child_only_substrings",
            config_error_cls,
        )
        base_allow = norm_base["allow_overrides"]
        ov_allow = norm_ov["allow_overrides"]
        if isinstance(base_allow, dict) and isinstance(ov_allow, dict):
            allow_dict: dict[str, list[str]] = {k: list(v) for k, v in base_allow.items()}
            for k, v in ov_allow.items():
                allow_dict[k] = union_str_list(
                    allow_dict.get(k, []),
                    v,
                    f"banned_models.allow_overrides.{k}",
                    config_error_cls,
                )
            allow = allow_dict
        elif isinstance(base_allow, dict) and isinstance(ov_allow, list):
            allow_dict = {k: list(v) for k, v in base_allow.items()}
            if ov_allow:
                allow_dict["*"] = union_str_list(
                    allow_dict.get("*", []),
                    ov_allow,
                    "banned_models.allow_overrides.*",
                    config_error_cls,
                )
            allow = allow_dict
        elif isinstance(base_allow, list) and isinstance(ov_allow, dict):
            allow_dict = {k: list(v) for k, v in ov_allow.items()}
            if base_allow:
                allow_dict["*"] = union_str_list(
                    allow_dict.get("*", []),
                    base_allow,
                    "banned_models.allow_overrides.*",
                    config_error_cls,
                )
            allow = allow_dict
        else:
            allow = union_str_list(
                base_allow,
                ov_allow,
                "banned_models.allow_overrides",
                config_error_cls,
            )
    unban_all = set(norm_ov["unban_substrings"])
    if unban_all:
        univ = [s for s in univ if s not in unban_all]
        child = [s for s in child if s not in unban_all]
    unban_child = set(norm_ov["child_only_unban_substrings"])
    if unban_child:
        child = [s for s in child if s not in unban_child]
    return {
        "mode": norm_ov["mode"],
        "universal_substrings": univ,
        "child_only_substrings": child,
        "unban_substrings": [],
        "child_only_unban_substrings": [],
        "allow_overrides": allow,
    }


def strip_locked_model_overrides(
    rcfg_norm: dict[str, Any],
    *,
    tier_keys: tuple[str, ...],
    allowlist_keys: tuple[str, ...],
    extra_keys: tuple[str, ...],
) -> dict[str, Any]:
    """Strip model tier, allowlist, and alias overrides from a repo config when model_lock is active."""
    filtered = copy.deepcopy(rcfg_norm)
    filtered.pop("model_lock", None)
    if "models" not in filtered:
        return filtered
    f_models = filtered["models"]
    if not isinstance(f_models, dict):
        filtered.pop("models", None)
        return filtered
    for key in tier_keys:
        f_models.pop(key, None)
    for key in allowlist_keys:
        f_models.pop(key, None)
    for key in extra_keys:
        f_models.pop(key, None)
    if not f_models:
        filtered.pop("models", None)
    return filtered


def resolve_model_alias(model: str, cfg: Mapping[str, Any], builtin_aliases: Mapping[str, str]) -> str:
    """Resolve model alias case-insensitively across multiple hops with cycle guard."""
    raw = str(model or "").strip()
    if not raw:
        return model
    ci_map: dict[str, str] = dict(builtin_aliases)
    models_cfg = cfg.get("models") if isinstance(cfg, Mapping) else None
    aliases = models_cfg.get("aliases") if isinstance(models_cfg, Mapping) else None
    if isinstance(aliases, Mapping):
        for k, v in aliases.items():
            if isinstance(k, str) and isinstance(v, str):
                ks = k.strip().lower()
                vs = v.strip()
                if ks and vs:
                    ci_map[ks] = vs
    cur = raw
    visited: set[str] = set()
    while True:
        low = cur.lower()
        if low in visited:
            return raw
        visited.add(low)
        nxt = ci_map.get(low)
        if not nxt:
            return cur
        cur = nxt


def normalize_tier_key(tier: str) -> str:
    key = str(tier or "").strip().lower()
    if key in ("0", "level0", "level-0"):
        return "l0"
    if key in ("1", "level1", "level-1"):
        return "l1"
    if key in ("2", "level2", "level-2"):
        return "l2"
    if key in ("3", "level3", "level-3", "level_3"):
        return "l3"
    if key in ("l3_subagent", "l3-subagent"):
        return "l3_subagent"
    if key in ("swarm", "swarm_worker", "specialist"):
        return "worker"
    return key


def _get_effective_cfg(facade: Any, cwd: str | Path | None, cfg: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if cfg is not None:
        return cfg
    if facade.load_config is getattr(facade, "_ORIG_LOAD_CONFIG", None):
        return facade.load_config_readonly(cwd)
    return facade.load_config(cwd)


def resolve_role_model_override(
    facade: Any,
    role: str,
    *,
    allow_l0: bool = False,
    cwd: str | Path | None = None,
    cfg: Mapping[str, Any] | None = None,
) -> str | None:
    """Resolve optional `models.role_overrides[<role>]` honoring tier aliases and bans."""
    raw_role = str(role or "").strip().lower()
    if not raw_role:
        return None
    loaded = _get_effective_cfg(facade, cwd, cfg)
    models = loaded.get("models") or {}
    overrides = models.get("role_overrides")
    if not isinstance(overrides, Mapping):
        return None

    norm_role = raw_role.replace("-", "_").replace(" ", "_")
    target = ""
    for candidate_key in (raw_role, norm_role):
        val = overrides.get(candidate_key)
        if isinstance(val, str) and val.strip():
            target = val.strip()
            break
    if not target:
        for k, v in overrides.items():
            if (
                isinstance(k, str)
                and k.strip().lower().replace("-", "_").replace(" ", "_") == norm_role
                and isinstance(v, str)
                and v.strip()
            ):
                target = v.strip()
                break
    if not target:
        return None

    tier_key = normalize_tier_key(target)
    if tier_key in ("l0", "l1", "l2", "l3", "l3_subagent", "worker", "subagent", "peer_sniper"):
        tier_val = str(models.get(tier_key) or "").strip()
        resolved = facade.resolve_model_alias(tier_val, loaded) if tier_val else ""
    else:
        resolved = facade.resolve_model_alias(target, loaded)

    if not resolved:
        return None
    banned, _ = facade.is_model_banned(resolved, allow_l0=allow_l0, cfg=loaded)
    if banned:
        return None
    return resolved


def resolve_model(
    facade: Any,
    tier: str,
    *,
    explicit: str = "",
    role: str | None = None,
    cwd: str | Path | None = None,
    cfg: Mapping[str, Any] | None = None,
) -> str:
    loaded = _get_effective_cfg(facade, cwd, cfg)
    key = normalize_tier_key(tier)
    allow_l0 = key == "l0"
    if explicit.strip():
        resolved = facade.resolve_model_alias(explicit.strip(), loaded)
        banned, sub = facade.is_model_banned(resolved, allow_l0=allow_l0, cfg=loaded)
        if banned:
            raise ValueError(
                f"Model '{resolved}' (explicit='{explicit.strip()}') is banned by policy substring '{sub}'."
            )
        return resolved
    routing = loaded.get("routing") if isinstance(loaded.get("routing"), Mapping) else {}
    respect_overrides = facade._coerce_bool(routing.get("respect_role_overrides", True), True)
    if role and respect_overrides:
        override = facade.resolve_role_model_override(role, allow_l0=allow_l0, cfg=loaded)
        if override:
            return override
    models = loaded.get("models") or {}
    if key == "peer_sniper":
        raw_ps = (
            models.get("peer_sniper")
            if "peer_sniper" in models
            else facade._FALLBACK_DEFAULTS["models"].get("peer_sniper")
        )
        val = str(raw_ps).strip() if raw_ps is not None else ""
        if not val:
            raise ValueError(
                "No available model for tier 'peer_sniper' (explicitly disabled or empty; refusing L2 fallback)."
            )
    else:
        val = str(models.get(key) or models.get("l2") or "").strip()
        if not val:
            fb_models = facade._FALLBACK_DEFAULTS["models"]
            val = str(fb_models.get(key) or fb_models.get("l2") or "").strip()
    resolved = facade.resolve_model_alias(val, loaded)
    banned, sub = facade.is_model_banned(resolved, allow_l0=allow_l0, cfg=loaded)
    if banned:
        raise ValueError(
            f"Model '{resolved}' for tier '{key}' is banned by policy substring '{sub}'."
        )
    return resolved


def resolve_banned_substrings(
    facade: Any,
    *,
    allow_l0: bool = False,
    cwd: str | Path | None = None,
    cfg: Mapping[str, Any] | None = None,
) -> tuple[str, ...]:
    loaded = _get_effective_cfg(facade, cwd, cfg)
    bm = facade._normalize_banned_models(loaded.get("banned_models"))
    univ = bm["universal_substrings"]
    if allow_l0:
        return tuple(dict.fromkeys(univ))
    child_only = bm["child_only_substrings"]
    return tuple(dict.fromkeys(univ + child_only))


def is_model_banned(
    facade: Any,
    model: str,
    *,
    allow_l0: bool = False,
    cwd: str | Path | None = None,
    cfg: Mapping[str, Any] | None = None,
) -> tuple[bool, str | None]:
    raw = str(model or "").strip()
    if not raw:
        return False, None
    loaded = _get_effective_cfg(facade, cwd, cfg)
    canonical = facade.resolve_model_alias(raw, loaded)
    bm = facade._normalize_banned_models(loaded.get("banned_models"))
    raw_allow = bm["allow_overrides"]
    if isinstance(raw_allow, list):
        allow_set = set(raw_allow)
    elif isinstance(raw_allow, Mapping):
        wildcard = raw_allow.get("*")
        allow_set = set(wildcard) if isinstance(wildcard, (list, tuple)) else set()
    else:
        allow_set = set()
    raw_low = raw.lower()
    canon_low = canonical.lower()
    if raw_low in allow_set or canon_low in allow_set:
        return False, None
    candidates = [raw_low]
    if canon_low != raw_low:
        candidates.append(canon_low)
    subs = facade.resolve_banned_substrings(allow_l0=allow_l0, cfg=loaded)
    for cand in candidates:
        for sub in subs:
            if sub in cand:
                return True, sub
    if not allow_l0:
        unban_all = set(bm["unban_substrings"]) | set(bm["child_only_unban_substrings"])
        if "orchestrator" not in unban_all and any("orchestrator" in cand for cand in candidates):
            return True, "orchestrator"
    return False, None


def resolve_allowed_models(
    facade: Any,
    *,
    allow_l0: bool = False,
    cwd: str | Path | None = None,
    cfg: Mapping[str, Any] | None = None,
) -> frozenset[str]:
    loaded = _get_effective_cfg(facade, cwd, cfg)
    models = loaded.get("models") or {}
    if allow_l0:
        base = [
            facade.resolve_model_alias(str(m).strip(), loaded)
            for m in (models.get("allowed_l0_models") or [])
            if str(m).strip()
        ]
        configured = str(models.get("l0") or "").strip()
        if configured:
            base.append(facade.resolve_model_alias(configured, loaded))
        return frozenset(
            m for m in base if not facade.is_model_banned(m, allow_l0=True, cfg=loaded)[0]
        )

    raw_child_candidates: list[str] = [
        str(m).strip()
        for m in (models.get("allowed_child_models") or [])
        if str(m).strip()
    ]
    for tier in ("l1", "l2", "l3", "l3_subagent", "worker", "subagent"):
        configured = str(models.get(tier) or "").strip()
        if configured:
            raw_child_candidates.append(configured)
    return frozenset(
        facade.resolve_model_alias(m, loaded)
        for m in raw_child_candidates
        if not facade.is_model_banned(m, allow_l0=False, cfg=loaded)[0]
    )


def resolve_allowed_peer_sniper_models(
    facade: Any,
    *,
    cwd: str | Path | None = None,
    cfg: Mapping[str, Any] | None = None,
) -> frozenset[str]:
    loaded = _get_effective_cfg(facade, cwd, cfg)
    models = loaded.get("models") or {}
    base = [
        facade.resolve_model_alias(str(m).strip(), loaded)
        for m in (models.get("allowed_peer_sniper_models") or [])
        if str(m).strip()
    ]
    configured = str(models.get("peer_sniper") or "").strip()
    if configured:
        base.append(facade.resolve_model_alias(configured, loaded))
    return frozenset(
        m for m in base if not facade.is_model_banned(m, allow_l0=True, cfg=loaded)[0]
    )


def resolve_active_gear_models(
    facade: Any,
    cwd: str | Path | None = None,
    *,
    cfg: Mapping[str, Any] | None = None,
    plugin_root: Path | None = None,
    slot: str | None = None,
    epic: str | int | None = None,
    path: str | None = None,
) -> dict[str, Any]:
    """Resolve active gear metadata and primary model per tier via `gear_shifting.resolve_gear`."""
    loaded = cfg if cfg is not None else facade.load_config(cwd=cwd, plugin_root=plugin_root)
    gear_shifting: Any = None
    _base_dir = Path(facade.__file__).resolve().parent
    try:
        from scripts._sibling_loader import try_load_sibling_module  # type: ignore[import-not-found]
    except ImportError:
        try:
            from _sibling_loader import try_load_sibling_module  # type: ignore[import-not-found]
        except ImportError:
            _sl_path = _base_dir / "_sibling_loader.py"
            _sl_spec = importlib.util.spec_from_file_location("_sibling_loader", _sl_path)
            if _sl_spec is None or _sl_spec.loader is None:
                try_load_sibling_module = None
            else:
                _sl_mod = importlib.util.module_from_spec(_sl_spec)
                sys.modules.setdefault("_sibling_loader", _sl_mod)
                _sl_spec.loader.exec_module(_sl_mod)
                try_load_sibling_module = _sl_mod.try_load_sibling_module

    if try_load_sibling_module is not None:
        gear_shifting = try_load_sibling_module("gear_shifting", base_dir=_base_dir)

    if gear_shifting is None:
        tiers = ("l0", "l1", "l2", "l3", "worker", "peer_sniper")
        primary = {t: facade.resolve_model(t, cfg=loaded) for t in tiers}
        primary["l3_subagent"] = primary.get("l3", "")
        primary["subagent"] = primary.get("worker", "")
        return {
            "gear": "",
            "scope": "fallback",
            "models": primary,
            "model_buckets": {},
        }

    res = gear_shifting.resolve_gear(loaded, slot=slot, epic=epic, path=path)
    buckets = res.get("models") if isinstance(res.get("models"), Mapping) else {}
    primary = {}
    for tier in ("l0", "l1", "l2", "l3", "worker", "peer_sniper"):
        bucket = buckets.get(tier)
        if isinstance(bucket, (list, tuple)) and bucket and isinstance(bucket[0], str) and bucket[0].strip():
            primary[tier] = bucket[0].strip()
        elif tier == "peer_sniper":
            primary[tier] = ""
        else:
            primary[tier] = facade.resolve_model(tier, cfg=loaded)
    primary["l3_subagent"] = primary.get("l3", "")
    primary["subagent"] = primary.get("worker", "")
    return {
        "gear": res["gear"],
        "scope": res["scope"],
        "models": primary,
        "model_buckets": res["models"],
    }
