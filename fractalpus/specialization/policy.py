"""Config-driven banned-model policy helpers (pure stdlib, L1)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Mapping, Sequence

from ._helpers import _repo_root
from .constants import (
    VALID_COST_PROVENANCES,
    _DEFAULT_CHILD_ONLY_BANNED,
    _DEFAULT_TIER_MODELS,
    _DEFAULT_UNIVERSAL_BANNED,
    _TIER_ALIASES,
)


def _normalize_tier_key(tier: str) -> str:
    key = str(tier or "").strip().lower()
    if not key:
        return ""
    return _TIER_ALIASES.get(key, key)


def _normalize_cost_provenance(raw: Any, cost_usd: float = 0.0) -> str:
    """Normalize cost provenance honestly; never label hosted API as local/$0."""
    val = str(raw or "").strip().lower()
    if val in VALID_COST_PROVENANCES:
        return val
    if val in ("deterministic", "rule", "local_rule", "offline_rule"):
        return "deterministic_rule"
    if val in ("api_receipt", "receipt", "measured", "billed", "hosted_api"):
        return "hosted_api_receipt"
    if "jev" in val and ("local" in val or "free" in val or "zero" in val):
        return "hosted_api_receipt" if cost_usd > 0.0 else "unmeasured"
    if cost_usd > 0.0:
        return "hosted_api_receipt"
    return "unmeasured"


def _read_json_mapping_safe(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    return dict(raw) if isinstance(raw, Mapping) else {}


def _extract_lower_str_list(raw: Any) -> list[str]:
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[str] = []
    for item in raw:
        if isinstance(item, str):
            cleaned = item.strip().lower()
            if cleaned and cleaned not in out:
                out.append(cleaned)
    return out


def _union_lower_lists(base: Sequence[str], extra: Sequence[str]) -> list[str]:
    out: list[str] = []
    for src in (base, extra):
        for item in src:
            cleaned = str(item).strip().lower()
            if cleaned and cleaned not in out:
                out.append(cleaned)
    return out


def _normalize_allow_overrides_value(raw: Any) -> list[str] | dict[str, list[str]]:
    if isinstance(raw, (list, tuple)):
        return _extract_lower_str_list(raw)
    if isinstance(raw, Mapping):
        out: dict[str, list[str]] = {}
        for k, v in raw.items():
            key = _normalize_tier_key(str(k))
            if not key:
                continue
            out[key] = _extract_lower_str_list(v)
        return out
    return []


def _normalize_banned_policy_layer(raw: Any) -> dict[str, Any]:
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
            "universal_substrings": _extract_lower_str_list(raw),
            "child_only_substrings": [],
            "unban_substrings": [],
            "child_only_unban_substrings": [],
            "allow_overrides": [],
        }
    if not isinstance(raw, Mapping):
        return empty
    raw_mode = raw.get("mode", "merge")
    mode = str(raw_mode).strip().lower() if isinstance(raw_mode, str) else "merge"
    if mode not in ("merge", "replace"):
        mode = "merge"
    return {
        "mode": mode,
        "universal_substrings": _extract_lower_str_list(raw.get("universal_substrings")),
        "child_only_substrings": _extract_lower_str_list(raw.get("child_only_substrings")),
        "unban_substrings": _extract_lower_str_list(raw.get("unban_substrings")),
        "child_only_unban_substrings": _extract_lower_str_list(
            raw.get("child_only_unban_substrings")
        ),
        "allow_overrides": _normalize_allow_overrides_value(raw.get("allow_overrides")),
    }


def _apply_banned_policy_layer(base_raw: Mapping[str, Any], override_raw: Any) -> dict[str, Any]:
    norm_base = _normalize_banned_policy_layer(base_raw)
    norm_ov = _normalize_banned_policy_layer(override_raw)
    if norm_ov["mode"] == "replace":
        univ = list(norm_ov["universal_substrings"])
        child = list(norm_ov["child_only_substrings"])
        raw_allow = norm_ov["allow_overrides"]
        allow: list[str] | dict[str, list[str]] = (
            {k: list(v) for k, v in raw_allow.items()}
            if isinstance(raw_allow, dict)
            else list(raw_allow)
        )
    else:
        univ = _union_lower_lists(
            norm_base["universal_substrings"], norm_ov["universal_substrings"]
        )
        child = _union_lower_lists(
            norm_base["child_only_substrings"], norm_ov["child_only_substrings"]
        )
        base_allow = norm_base["allow_overrides"]
        ov_allow = norm_ov["allow_overrides"]
        if isinstance(base_allow, dict) and isinstance(ov_allow, dict):
            merged_allow: dict[str, list[str]] = {k: list(v) for k, v in base_allow.items()}
            for k, v in ov_allow.items():
                merged_allow[k] = _union_lower_lists(merged_allow.get(k, []), v)
            allow = merged_allow
        elif isinstance(base_allow, dict) and isinstance(ov_allow, list):
            merged_allow = {k: list(v) for k, v in base_allow.items()}
            if ov_allow:
                merged_allow["*"] = _union_lower_lists(merged_allow.get("*", []), ov_allow)
            allow = merged_allow
        elif isinstance(base_allow, list) and isinstance(ov_allow, dict):
            merged_allow = {k: list(v) for k, v in ov_allow.items()}
            if base_allow:
                merged_allow["*"] = _union_lower_lists(merged_allow.get("*", []), base_allow)
            allow = merged_allow
        else:
            allow = _union_lower_lists(base_allow, ov_allow)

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


def _resolve_model_alias_from_map(model: str, aliases: Mapping[str, str]) -> str:
    raw = str(model or "").strip()
    if not raw or not aliases:
        return raw
    ci_map = {
        str(k).strip().lower(): str(v).strip()
        for k, v in aliases.items()
        if str(k).strip() and str(v).strip()
    }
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


def _discover_config_layers() -> list[dict[str, Any]]:
    """Read fractalpus.config.json and .ops overrides from cwd or repo root."""
    candidates: list[Path] = []
    cwd = Path.cwd().resolve()
    repo_root: Path | None = None
    for anc in (cwd, *cwd.parents):
        if (anc / ".ops").is_dir() or (anc / ".git").exists() or (
            anc / "fractalpus.config.json"
        ).is_file():
            repo_root = anc
            break
    pkg_root = _repo_root()

    roots: list[Path] = []
    for root in (pkg_root, repo_root):
        if root is not None and root not in roots:
            roots.append(root)

    for root in roots:
        candidates.append(root / "fractalpus.config.json")
    for root in roots:
        ops = root / ".ops"
        candidates.append(ops / "ORG_CONFIG.json")
        candidates.append(ops / "fractalpus.json")
        candidates.append(ops / "fractalpus.local.json")

    layers: list[dict[str, Any]] = []
    seen: set[str] = set()
    for path in candidates:
        norm = os.path.normcase(os.path.abspath(str(path)))
        if norm in seen:
            continue
        seen.add(norm)
        data = _read_json_mapping_safe(path)
        if data:
            layers.append(data)
    return layers


def _resolve_effective_banned_policy(
    config: Mapping[str, Any] | None = None,
    *,
    is_child: bool = True,
) -> dict[str, Any]:
    """Internal policy resolver retaining dict-shaped allow_overrides for tier scoping."""
    bm_state: dict[str, Any] = {
        "mode": "merge",
        "universal_substrings": list(_DEFAULT_UNIVERSAL_BANNED),
        "child_only_substrings": list(_DEFAULT_CHILD_ONLY_BANNED),
        "unban_substrings": [],
        "child_only_unban_substrings": [],
        "allow_overrides": [],
    }
    tier_models: dict[str, str] = dict(_DEFAULT_TIER_MODELS)
    aliases: dict[str, str] = {}

    layers = [dict(config)] if config is not None else _discover_config_layers()
    for layer in layers:
        if "banned_models" in layer and layer["banned_models"] is not None:
            bm_state = _apply_banned_policy_layer(bm_state, layer["banned_models"])
        models_raw = layer.get("models")
        if isinstance(models_raw, Mapping):
            for k, v in models_raw.items():
                if k == "aliases" and isinstance(v, Mapping):
                    for ak, av in v.items():
                        if isinstance(ak, str) and isinstance(av, str):
                            aks, avs = ak.strip(), av.strip()
                            if aks and avs:
                                aliases[aks] = avs
                elif (
                    isinstance(k, str)
                    and isinstance(v, str)
                    and v.strip()
                    and _normalize_tier_key(k) in _DEFAULT_TIER_MODELS
                ):
                    tier_models[_normalize_tier_key(k)] = v.strip()

    if aliases:
        tier_models = {
            k: _resolve_model_alias_from_map(v, aliases) for k, v in tier_models.items()
        }

    univ = tuple(dict.fromkeys(bm_state["universal_substrings"]))
    child_only = tuple(dict.fromkeys(bm_state["child_only_substrings"]))
    effective = tuple(dict.fromkeys(univ + child_only)) if is_child else univ
    raw_allow = bm_state["allow_overrides"]
    if isinstance(raw_allow, dict):
        allow_map: dict[str, tuple[str, ...]] = {
            k: tuple(dict.fromkeys(v)) for k, v in raw_allow.items()
        }
        flat_allow = list(allow_map.get("*", ()))
        if not is_child:
            for item in allow_map.get("l0", ()):
                if item not in flat_allow:
                    flat_allow.append(item)
        allow_tuple = tuple(dict.fromkeys(flat_allow))
    else:
        allow_tuple = tuple(dict.fromkeys(raw_allow))
        allow_map = {"*": allow_tuple} if allow_tuple else {}

    return {
        "banned_substrings": effective,
        "universal_substrings": univ,
        "child_only_substrings": child_only,
        "allow_overrides": allow_tuple,
        "allow_overrides_map": allow_map,
        "tier_models": tier_models,
        "aliases": aliases,
    }


def load_banned_models_from_config(
    config: Mapping[str, Any] | None = None,
    *,
    is_child: bool = True,
) -> dict[str, Any]:
    """Load effective banned-model policy and tier model map from config (no sys.path hacks)."""
    resolved = _resolve_effective_banned_policy(config, is_child=is_child)
    return {
        "banned_substrings": resolved["banned_substrings"],
        "universal_substrings": resolved["universal_substrings"],
        "child_only_substrings": resolved["child_only_substrings"],
        "allow_overrides": resolved["allow_overrides"],
        "tier_models": resolved["tier_models"],
    }


def is_model_or_tier_banned(
    model_or_tier: str,
    banned_substrings: Sequence[str] | None = None,
    *,
    allow_overrides: Sequence[str] = (),
    is_child: bool = True,
    config: Mapping[str, Any] | None = None,
) -> tuple[bool, str]:
    """Check whether a model name or tier key is banned fail-closed.

    Checks both the raw input string and any configured tier model (including aliases).
    Honors ``allow_overrides`` (list or dict), ``unban_substrings``,
    ``child_only_unban_substrings``, and universal/child-only bans.
    """
    raw = str(model_or_tier or "").strip()
    if not raw:
        return (False, "")

    resolved = _resolve_effective_banned_policy(config, is_child=is_child)
    tier_models: dict[str, str] = resolved["tier_models"]
    aliases: dict[str, str] = resolved["aliases"]

    raw_low = raw.lower()
    tier_key = _normalize_tier_key(raw)
    mapped_model = tier_models.get(tier_key, "")
    canonical_raw = _resolve_model_alias_from_map(raw, aliases)
    canonical_mapped = _resolve_model_alias_from_map(mapped_model, aliases) if mapped_model else ""

    if banned_substrings is None:
        active_bans = tuple(resolved["banned_substrings"])
    else:
        active_bans = tuple(
            dict.fromkeys(
                str(s).strip().lower() for s in banned_substrings if str(s).strip()
            )
        )

    if not active_bans:
        return (False, "")

    allow_map: dict[str, tuple[str, ...]] = resolved["allow_overrides_map"]
    allow_set: set[str] = set(allow_map.get("*", ()))
    if tier_key in tier_models and tier_key in allow_map:
        allow_set.update(allow_map[tier_key])
    if not is_child and "l0" in allow_map:
        allow_set.update(allow_map["l0"])

    if isinstance(allow_overrides, Mapping):
        for item in _extract_lower_str_list(allow_overrides.get("*")):
            allow_set.add(item)
        if tier_key in tier_models:
            for item in _extract_lower_str_list(allow_overrides.get(tier_key)):
                allow_set.add(item)
        if not is_child:
            for item in _extract_lower_str_list(allow_overrides.get("l0")):
                allow_set.add(item)
    else:
        for item in allow_overrides:
            cleaned = str(item).strip().lower()
            if cleaned:
                allow_set.add(cleaned)

    check_candidates = [raw_low]
    for cand in (canonical_raw, mapped_model, canonical_mapped):
        cand_low = cand.strip().lower()
        if cand_low and cand_low not in check_candidates:
            check_candidates.append(cand_low)

    if any(c in allow_set for c in check_candidates):
        return (False, "")

    for cand in check_candidates:
        for sub in active_bans:
            if sub in cand:
                if mapped_model and cand == mapped_model.lower() and mapped_model.lower() != raw_low:
                    return (
                        True,
                        f"banned_substring:{sub}:tier={raw},model={mapped_model}",
                    )
                return (True, f"banned_substring:{sub}:model={cand}")
    return (False, "")
