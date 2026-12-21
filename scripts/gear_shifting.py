"""Automatic Transmission Gear Shifting for Fractalpus.

Implements Epic E / Sub-Issue #181:
- Gear ladder schema: ``eco``, ``cruise``, ``high``, ``overdrive``.
- Deterministic precedence:
  1. Explicit human/CLI override (may adjust ``[min_gear, max_gear]`` envelope).
  2. Narrowest matching scope: ``slot:`` > ``epic:`` > ``path:`` > ``org``.
  3. Autonomous agent / Jev System-1 shift clamped to ``[min_gear, max_gear]``.
  4. Hard safety clamp: ``banned_models`` always wins.
- Audit receipt logging to ``.ops/routing_ledger.jsonl``.
"""

from __future__ import annotations

import argparse
import copy
from datetime import datetime, timezone
import fnmatch
import importlib.util as _importlib_util
import json
import math
import os
from pathlib import Path
import re
import sys
from typing import Any, Mapping, Sequence

def _load_sibling_loader() -> Any:
    """Load `scripts/_sibling_loader.py` without mutating `sys.path` or adding non-stdlib imports."""
    existing = sys.modules.get("_sibling_loader")
    if existing is not None:
        return existing
    loader_path = Path(__file__).resolve().parent / "_sibling_loader.py"
    spec = _importlib_util.spec_from_file_location("_sibling_loader", loader_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load _sibling_loader from {loader_path}")
    mod = _importlib_util.module_from_spec(spec)
    sys.modules["_sibling_loader"] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop("_sibling_loader", None)
        raise
    return mod


_load_sibling_module = _load_sibling_loader().load_sibling_module
_se_mod = _load_sibling_module("summary_emitter", base_dir=Path(__file__).resolve().parent)
emit_summary = _se_mod.emit_summary

GEAR_ORDER: tuple[str, ...] = ("eco", "cruise", "high", "overdrive")
GEAR_INDEX: dict[str, int] = {name: idx for idx, name in enumerate(GEAR_ORDER)}
GEAR_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
DEFAULT_GEAR_RANKS: dict[str, int] = {
    "eco": 10,
    "cruise": 20,
    "high": 30,
    "overdrive": 40,
}
CUSTOM_GEAR_DEFAULT_RANK: int = 50
MODEL_TIERS: tuple[str, ...] = ("l0", "l1", "l2", "l3", "worker", "peer_sniper")

DEFAULT_GEARS: dict[str, dict[str, Any]] = {
    "eco": {
        "models": {
            "l0": ["gemini-helium-medium"],
            "l1": ["gemini-helium-low"],
            "l2": ["gemini-helium-low"],
            "l3": ["gemini-helium-low"],
            "worker": ["gemini-helium-low"],
            "peer_sniper": ["gpt-6.3-astra"],
        },
        "intelligence_range": ["low", "medium"],
        "shift_up_when": {
            "noul_min": 0.80,
            "score_min": 0.80,
            "risk_globs": ["hooks/**", "*secret*", "*contract*"],
            "repeated_errors_min": 2,
        },
        "shift_down_when": {
            "mechanical_globs": ["docs/**", "*.md", "tests/**"],
            "confidence_min": 0.85,
        },
        "max_escalation_pct": 5,
        "rationale": "Quota-stretch default: keep children on helium-low and escalate only critical hooks/secrets/contracts (<5%) to peer_sniper.",
    },
    "cruise": {
        "models": {
            "l0": ["gemini-helium-medium"],
            "l1": ["gemini-helium-medium"],
            "l2": ["gemini-helium-low", "gemini-helium-medium"],
            "l3": ["gemini-helium-low", "gemini-helium-medium"],
            "worker": ["gemini-helium-low"],
            "peer_sniper": ["gpt-6.3-astra"],
        },
        "intelligence_range": ["low", "medium"],
        "shift_up_when": {
            "noul_min": 0.50,
            "score_min": 0.50,
            "risk_globs": ["scripts/**", "hooks/**"],
            "repeated_errors_min": 2,
        },
        "shift_down_when": {
            "mechanical_globs": ["docs/**", "*.md"],
            "confidence_min": 0.80,
        },
        "max_escalation_pct": 15,
        "rationale": "Balanced default: L0/L1 on helium-medium, L2/L3/worker on helium-low with auto-shift up on elevated 0.50-0.79 risk or repeated failures.",
    },
    "high": {
        "models": {
            "l0": ["gemini-4-neon-high", "gemini-helium-medium"],
            "l1": ["gemini-4-neon-medium", "gemini-helium-medium"],
            "l2": ["gemini-helium-high", "gemini-helium-medium"],
            "l3": ["gemini-helium-medium"],
            "worker": ["gemini-helium-low", "gemini-helium-medium"],
            "peer_sniper": ["gpt-6.3-astra"],
        },
        "intelligence_range": ["medium", "high"],
        "shift_up_when": {
            "noul_min": 0.35,
            "score_min": 0.40,
            "risk_globs": ["scripts/**", "hooks/**", "src/**"],
            "repeated_errors_min": 1,
        },
        "shift_down_when": {
            "mechanical_globs": ["docs/**", "*.md"],
            "confidence_min": 0.90,
        },
        "max_escalation_pct": 35,
        "rationale": "High-velocity complex work: upper bucket on L1/L2, tighter Jev PR/receipt gates, and proactive peer_sniper audits on core changes.",
    },
    "overdrive": {
        "models": {
            "l0": ["gemini-4-neon-high"],
            "l1": ["gemini-4-neon-medium"],
            "l2": ["gemini-helium-high"],
            "l3": ["gemini-helium-high", "gemini-helium-medium"],
            "worker": ["gemini-helium-medium"],
            "peer_sniper": ["gpt-6.3-astra"],
        },
        "intelligence_range": ["high", "high"],
        "shift_up_when": {
            "noul_min": 0.0,
            "score_min": 0.0,
            "risk_globs": ["**"],
            "repeated_errors_min": 1,
        },
        "shift_down_when": {
            "mechanical_globs": [],
            "confidence_min": 1.0,
        },
        "max_escalation_pct": 100,
        "rationale": "Max capability within banned_models for hardest architecture/proof sprints (explicit human opt-in).",
    },
}

DEFAULT_GEAR_STATE: dict[str, Any] = {
    "default": "cruise",
    "min_gear": "eco",
    "max_gear": "high",
    "scopes": {},
}

_SCOPE_PREFIX_RANK: dict[str, int] = {
    "org": 0,
    "path": 1,
    "epic": 2,
    "slot": 3,
}


def validate_gear_name(name: str, *, cfg: dict[str, Any] | None = None) -> str:
    """Normalize and validate a gear name against the effective catalog."""
    norm = str(name or "").strip().lower()
    if not GEAR_NAME_RE.match(norm):
        order = get_gear_order(cfg)
        raise ValueError(f"invalid gear {name!r}; expected one of: {', '.join(order)}")
    catalog = get_gears_catalog(cfg)
    if norm not in catalog:
        order = get_gear_order(cfg)
        raise ValueError(f"invalid gear {name!r}; expected one of: {', '.join(order)}")
    return norm


def normalize_scope(scope: str | None) -> str:
    """Validate and normalize a gear scope string."""
    raw = str(scope or "org").strip()
    if not raw or raw.lower() == "org":
        return "org"
    if ":" not in raw:
        raise ValueError(
            f"invalid scope {scope!r}; expected 'org', 'epic:<N>', 'slot:<name>', or 'path:<glob>'"
        )
    prefix, value = raw.split(":", 1)
    prefix_l = prefix.strip().lower()
    value_s = value.strip()
    if prefix_l not in ("epic", "slot", "path") or not value_s:
        raise ValueError(
            f"invalid scope {scope!r}; expected 'org', 'epic:<N>', 'slot:<name>', or 'path:<glob>'"
        )
    return f"{prefix_l}:{value_s}"


def _require_order_index(
    name: str,
    order_idx: dict[str, int],
    order: tuple[str, ...],
) -> int:
    """Return the index of *name* in *order_idx* or raise a clear ``ValueError``."""
    if name not in order_idx:
        raise ValueError(
            f"gear {name!r} is missing from explicit gear_order: {', '.join(order)}"
        )
    return order_idx[name]


def clamp_gear(
    gear: str,
    min_gear: str = "eco",
    max_gear: str = "overdrive",
    *,
    cfg: dict[str, Any] | None = None,
) -> str:
    """Clamp *gear* inclusively inside ``[min_gear, max_gear]``."""
    order = get_gear_order(cfg)
    order_idx = {name: idx for idx, name in enumerate(order)}
    g = validate_gear_name(gear, cfg=cfg)
    lo = validate_gear_name(min_gear, cfg=cfg)
    hi = validate_gear_name(max_gear, cfg=cfg)
    g_idx = _require_order_index(g, order_idx, order)
    lo_idx = _require_order_index(lo, order_idx, order)
    hi_idx = _require_order_index(hi, order_idx, order)
    if lo_idx > hi_idx:
        raise ValueError(f"invalid gear envelope: min_gear={lo!r} > max_gear={hi!r}")
    if g_idx < lo_idx:
        return lo
    if g_idx > hi_idx:
        return hi
    return g


def get_gears_catalog(cfg: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    """Return the effective gear definitions merged with ``DEFAULT_GEARS``."""
    raw = (cfg or {}).get("gears")
    catalog: dict[str, dict[str, Any]] = {}
    for name in GEAR_ORDER:
        base = json.loads(json.dumps(DEFAULT_GEARS[name]))
        if isinstance(raw, dict) and isinstance(raw.get(name), dict):
            override = raw[name]
            for key, val in override.items():
                if key == "models" and isinstance(val, dict):
                    base_models = base.get("models", {})
                    for tier, mval in val.items():
                        base_models[str(tier)] = list(mval) if isinstance(mval, list) else [str(mval)]
                    base["models"] = base_models
                else:
                    base[key] = val
        catalog[name] = base
    if isinstance(raw, dict):
        for raw_name, custom_def in raw.items():
            norm = str(raw_name or "").strip().lower()
            if not norm or norm in catalog or not GEAR_NAME_RE.match(norm):
                continue
            if not isinstance(custom_def, dict):
                continue
            entry = json.loads(json.dumps(custom_def))
            if isinstance(entry.get("models"), dict):
                norm_models: dict[str, list[str]] = {}
                for tier, mval in entry["models"].items():
                    norm_models[str(tier)] = list(mval) if isinstance(mval, list) else [str(mval)]
                entry["models"] = norm_models
            catalog[norm] = entry
    return catalog


def get_gear_order(cfg: dict[str, Any] | None = None) -> tuple[str, ...]:
    """Return the ordered gear ladder including any custom gears in *cfg*."""
    catalog = get_gears_catalog(cfg)

    def _rank_key(name: str) -> tuple[int | float, str]:
        gdef = catalog.get(name) or {}
        raw_rank = gdef.get("rank")
        if isinstance(raw_rank, bool):
            rank: int | float = DEFAULT_GEAR_RANKS.get(name, CUSTOM_GEAR_DEFAULT_RANK)
        elif isinstance(raw_rank, int):
            rank = raw_rank
        elif isinstance(raw_rank, float) and math.isfinite(raw_rank):
            rank = raw_rank
        else:
            rank = DEFAULT_GEAR_RANKS.get(name, CUSTOM_GEAR_DEFAULT_RANK)
        return (rank, name)

    raw_order = (cfg or {}).get("gear_order")
    if isinstance(raw_order, list):
        ordered: list[str] = []
        seen: set[str] = set()
        for item in raw_order:
            norm = str(item or "").strip().lower()
            if norm in catalog and norm not in seen:
                ordered.append(norm)
                seen.add(norm)
        if ordered:
            if tuple(ordered) == GEAR_ORDER and len(ordered) < len(catalog):
                return tuple(sorted(catalog.keys(), key=_rank_key))
            return tuple(ordered)
    return tuple(sorted(catalog.keys(), key=_rank_key))


def get_gear_state(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Extract normalized ``gear_state`` from config."""
    raw = (cfg or {}).get("gear_state")
    state: dict[str, Any] = {
        "default": DEFAULT_GEAR_STATE["default"],
        "min_gear": DEFAULT_GEAR_STATE["min_gear"],
        "max_gear": DEFAULT_GEAR_STATE["max_gear"],
        "scopes": {},
    }
    if isinstance(raw, dict):
        state = copy.deepcopy(raw)
        if raw.get("active_gear"):
            active_val = validate_gear_name(raw["active_gear"], cfg=cfg)
            state["active_gear"] = active_val
            state["default"] = active_val
        elif raw.get("default"):
            state["default"] = validate_gear_name(raw["default"], cfg=cfg)
        else:
            state["default"] = DEFAULT_GEAR_STATE["default"]
        state["min_gear"] = (
            validate_gear_name(raw["min_gear"], cfg=cfg)
            if raw.get("min_gear")
            else DEFAULT_GEAR_STATE["min_gear"]
        )
        state["max_gear"] = (
            validate_gear_name(raw["max_gear"], cfg=cfg)
            if raw.get("max_gear")
            else DEFAULT_GEAR_STATE["max_gear"]
        )
        state["scopes"] = copy.deepcopy(raw["scopes"]) if isinstance(raw.get("scopes"), dict) else {}
    return state


def find_banned_substring(
    model: str,
    cfg: dict[str, Any] | None = None,
    *,
    allow_l0: bool = False,
) -> str | None:
    """Return the first matching banned substring for *model*, or ``None``."""
    model_l = str(model or "").strip().lower()
    if not model_l:
        return None
    if cfg is not None:
        try:
            import config_loader
        except ImportError:
            config_loader = None
        if config_loader is not None and hasattr(config_loader, "is_model_banned"):
            banned, sub = config_loader.is_model_banned(model, allow_l0=allow_l0, cfg=cfg)
            return sub if banned else None
    bm = (cfg or {}).get("banned_models")
    if not isinstance(bm, dict):
        return None
    allow_overrides = {
        str(item).strip().lower()
        for item in (bm.get("allow_overrides") or [])
        if str(item).strip()
    }
    if model_l in allow_overrides:
        return None
    universal = bm.get("universal_substrings") or []
    for sub in universal:
        s = str(sub).strip().lower()
        if s and s in model_l:
            return str(sub)
    if not allow_l0:
        child_only = bm.get("child_only_substrings") or []
        for sub in child_only:
            s = str(sub).strip().lower()
            if s and s in model_l:
                return str(sub)
    return None


def _fallback_candidates_for_tier(
    tier: str,
    catalog: dict[str, dict[str, Any]],
    cfg: dict[str, Any] | None = None,
) -> list[str]:
    """Collect deduplicated fallback candidates ordered from highest gear downward."""
    tier_l = str(tier).strip().lower()
    seen: set[str] = set()
    ordered: list[str] = []

    def _add(model: Any) -> None:
        m = str(model or "").strip()
        if m and m not in seen:
            seen.add(m)
            ordered.append(m)

    # First check the same tier across gears from highest to lowest.
    gear_order = get_gear_order(cfg)
    for gear_name in reversed(gear_order):
        gmodels = (catalog.get(gear_name) or {}).get("models") or {}
        cands = gmodels.get(tier_l) or []
        if not isinstance(cands, list):
            cands = [str(cands)]
        for c in cands:
            _add(c)

    # Next check sibling tiers (keeping peer_sniper isolated unless requested).
    tier_order = ("peer_sniper",) if tier_l == "peer_sniper" else ("l0", "l1", "l2", "l3", "worker")
    for gear_name in reversed(gear_order):
        gmodels = (catalog.get(gear_name) or {}).get("models") or {}
        for other_tier in tier_order:
            if other_tier == tier_l:
                continue
            cands = gmodels.get(other_tier) or []
            if not isinstance(cands, list):
                cands = [str(cands)]
            for c in cands:
                _add(c)

    # Finally check top-level configured models map if present.
    cfg_models = (cfg or {}).get("models")
    if isinstance(cfg_models, dict):
        for other_tier in tier_order:
            val = cfg_models.get(other_tier)
            if isinstance(val, str):
                _add(val)
            elif isinstance(val, list):
                for c in val:
                    _add(c)

    return ordered


def filter_models_for_tier(
    candidates: list[str],
    tier: str,
    cfg: dict[str, Any] | None = None,
) -> list[str]:
    """Filter model candidates against ``banned_models`` hard safety clamp."""
    allow_l0 = str(tier).strip().lower() in ("l0", "peer_sniper")
    allowed: list[str] = []
    for model in candidates:
        if find_banned_substring(model, cfg, allow_l0=allow_l0) is None:
            allowed.append(model)
    return allowed


def _scope_matches(
    scope_key: str,
    *,
    slot: str | None = None,
    epic: str | int | None = None,
    path: str | None = None,
) -> tuple[bool, int, int]:
    """Return ``(matches, prefix_rank, specificity)`` for *scope_key*."""
    norm = normalize_scope(scope_key)
    if norm == "org":
        return True, _SCOPE_PREFIX_RANK["org"], 0
    prefix, val = norm.split(":", 1)
    if prefix == "slot":
        if slot and str(slot).strip() == val:
            return True, _SCOPE_PREFIX_RANK["slot"], len(val)
        return False, -1, 0
    if prefix == "epic":
        if epic is not None and str(epic).strip().lstrip("#") == val.lstrip("#"):
            return True, _SCOPE_PREFIX_RANK["epic"], len(val)
        return False, -1, 0
    if prefix == "path":
        if path and fnmatch.fnmatch(str(path).replace("\\", "/"), val.replace("\\", "/")):
            return True, _SCOPE_PREFIX_RANK["path"], len(val)
        return False, -1, 0
    return False, -1, 0


def _match_gear_scope(
    state: dict[str, Any],
    cfg: dict[str, Any],
    *,
    slot: str | None = None,
    epic: str | int | None = None,
    path: str | None = None,
) -> tuple[str, str, str, str]:
    """Return ``(matched_scope, base_gear, min_gear, max_gear)`` for the given target."""
    matched_scope = "org"
    base_gear = state["default"]
    min_gear = state["min_gear"]
    max_gear = state["max_gear"]
    best_rank = (-1, -1)

    for scope_key, entry in state["scopes"].items():
        if not isinstance(entry, dict):
            continue
        ok, rank, spec = _scope_matches(scope_key, slot=slot, epic=epic, path=path)
        if not ok:
            continue
        if (rank, spec) > best_rank:
            best_rank = (rank, spec)
            matched_scope = normalize_scope(scope_key)
            if entry.get("gear"):
                base_gear = validate_gear_name(entry["gear"], cfg=cfg)
            min_gear = validate_gear_name(entry.get("min_gear", state["min_gear"]), cfg=cfg)
            max_gear = validate_gear_name(entry.get("max_gear", state["max_gear"]), cfg=cfg)

    return matched_scope, base_gear, min_gear, max_gear


def resolve_gear(
    cfg: dict[str, Any] | None = None,
    *,
    slot: str | None = None,
    epic: str | int | None = None,
    path: str | None = None,
    requested_gear: str | None = None,
    override: bool = False,
) -> dict[str, Any]:
    """Resolve the active gear and safe model buckets using deterministic precedence.

    Precedence:
      1. Explicit human/CLI override (bypasses ``[min_gear, max_gear]`` clamp).
      2. Narrowest matching scope: ``slot:`` > ``epic:`` > ``path:`` > ``org``.
      3. Autonomous agent / Jev shift request clamped to ``[min_gear, max_gear]``.
      4. Hard safety clamp: ``banned_models`` always wins.
    """
    cfg = cfg or {}
    state = get_gear_state(cfg)
    catalog = get_gears_catalog(cfg)

    matched_scope, base_gear, min_gear, max_gear = _match_gear_scope(
        state,
        cfg,
        slot=slot,
        epic=epic,
        path=path,
    )

    clamped = False
    reason = f"scope:{matched_scope}"
    if requested_gear is not None:
        req = validate_gear_name(requested_gear, cfg=cfg)
        if override:
            effective_gear = req
            reason = "explicit_override"
        else:
            effective_gear = clamp_gear(req, min_gear=min_gear, max_gear=max_gear, cfg=cfg)
            clamped = effective_gear != req
            reason = "autonomous_shift_clamped" if clamped else "autonomous_shift"
    else:
        effective_gear = base_gear

    gear_def = catalog[effective_gear]
    raw_models = gear_def.get("models") or {}
    safe_models: dict[str, list[str]] = {}
    dropped_banned: dict[str, list[str]] = {}
    fallback_reason: dict[str, str] = {}
    for tier in MODEL_TIERS:
        candidates = raw_models.get(tier) or []
        if not isinstance(candidates, list):
            candidates = [str(candidates)]
        allowed = filter_models_for_tier(candidates, tier, cfg)
        dropped = [m for m in candidates if m not in allowed]
        if dropped:
            dropped_banned[tier] = dropped
        if not allowed:
            fb_candidates = _fallback_candidates_for_tier(tier, catalog, cfg)
            fb_allowed = filter_models_for_tier(fb_candidates, tier, cfg)
            if fb_allowed:
                chosen = fb_allowed[0]
                allowed = [chosen]
                fallback_reason[tier] = (
                    f"primary bucket for {effective_gear}.{tier} emptied by banned_models; "
                    f"fell back to {chosen}"
                )
        safe_models[tier] = allowed

    return {
        "gear": effective_gear,
        "scope": matched_scope,
        "min_gear": min_gear,
        "max_gear": max_gear,
        "clamped": clamped,
        "override": bool(override and requested_gear is not None),
        "reason": reason,
        "models": safe_models,
        "dropped_banned": dropped_banned,
        "fallback_reason": fallback_reason,
        "rationale": gear_def.get("rationale", ""),
    }


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _assert_not_plugin_ledger_path(
    ledger_path: Path | str,
    *,
    cwd: Path | str | None = None,
    plugin_root: Path | None = None,
) -> Path:
    """Reject ledger writes inside the installed plugin root from outside it."""
    try:
        import config_loader
    except ImportError:
        try:
            from . import config_loader  # type: ignore[no-redef]
        except ImportError:
            config_loader = None
    if config_loader is not None and hasattr(config_loader, "assert_not_plugin_config_path"):
        try:
            return config_loader.assert_not_plugin_config_path(
                ledger_path,
                cwd=cwd,
                plugin_root=plugin_root,
            )
        except config_loader.ConfigError as exc:
            raise ValueError(str(exc)) from exc
    target = Path(ledger_path).expanduser().resolve()
    proot = (
        Path(plugin_root).expanduser().resolve()
        if plugin_root is not None
        else Path(__file__).resolve().parent.parent
    )
    cur = Path(cwd).expanduser().resolve() if cwd is not None else Path.cwd().resolve()
    if (
        _is_within(target, (proot / ".ops").resolve())
        or target == (proot / "fractalpus.config.json").resolve()
    ) and not _is_within(cur, proot):
        raise ValueError(
            f"Refusing to mutate installed plugin path '{target}' from outside the plugin repo ('{cur}')."
        )
    return target


def append_gear_ledger_entry(
    ledger_path: Path | str,
    *,
    actor_slot: str,
    scope: str,
    from_gear: str | None,
    to_gear: str,
    reason: str,
    jev_status: str = "manual",
    confidence: float | None = None,
    cfg: dict[str, Any] | None = None,
    cwd: Path | str | None = None,
    plugin_root: Path | None = None,
) -> dict[str, Any]:
    """Append a compact gear-shift audit receipt to ``routing_ledger.jsonl``."""
    entry: dict[str, Any] = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "event": "gear_shift",
        "actor_slot": str(actor_slot or "human"),
        "scope": normalize_scope(scope),
        "from_gear": validate_gear_name(from_gear, cfg=cfg) if from_gear else None,
        "to_gear": validate_gear_name(to_gear, cfg=cfg),
        "reason": str(reason or ""),
        "jev_status": str(jev_status or "manual"),
        "confidence": float(confidence) if confidence is not None else None,
    }
    p = _assert_not_plugin_ledger_path(ledger_path, cwd=cwd, plugin_root=plugin_root)
    p.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(entry, sort_keys=True) + "\n"
    with open(p, "a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()
    return entry


def apply_gear_set(
    cfg: dict[str, Any],
    *,
    gear: str,
    scope: str = "org",
    min_gear: str | None = None,
    max_gear: str | None = None,
    override: bool = False,
    actor_slot: str = "human",
    reason: str = "cli gear set",
    ledger_path: Path | str | None = None,
) -> dict[str, Any]:
    """Mutate *cfg* in memory to set a gear/envelope for *scope* and return a receipt."""
    norm_scope = normalize_scope(scope)
    order = get_gear_order(cfg)
    order_idx = {name: idx for idx, name in enumerate(order)}
    target_gear = validate_gear_name(gear, cfg=cfg)
    new_state = copy.deepcopy(get_gear_state(cfg))

    if norm_scope == "org":
        old_gear = new_state["default"]
        new_min = validate_gear_name(min_gear, cfg=cfg) if min_gear else new_state["min_gear"]
        new_max = validate_gear_name(max_gear, cfg=cfg) if max_gear else new_state["max_gear"]
        target_idx = _require_order_index(target_gear, order_idx, order)
        min_idx = _require_order_index(new_min, order_idx, order)
        max_idx = _require_order_index(new_max, order_idx, order)
        if override:
            if target_idx < min_idx:
                new_min = target_gear
            if target_idx > max_idx:
                new_max = target_gear
        final_gear = target_gear if override else clamp_gear(target_gear, new_min, new_max, cfg=cfg)
        new_state["default"] = final_gear
        new_state["active_gear"] = final_gear
        new_state["min_gear"] = new_min
        new_state["max_gear"] = new_max
    else:
        existing = (
            new_state["scopes"].get(norm_scope)
            if isinstance(new_state["scopes"].get(norm_scope), dict)
            else {}
        )
        old_gear = existing.get("gear") or new_state["default"]
        new_min = (
            validate_gear_name(min_gear, cfg=cfg)
            if min_gear
            else validate_gear_name(existing.get("min_gear", new_state["min_gear"]), cfg=cfg)
        )
        new_max = (
            validate_gear_name(max_gear, cfg=cfg)
            if max_gear
            else validate_gear_name(existing.get("max_gear", new_state["max_gear"]), cfg=cfg)
        )
        target_idx = _require_order_index(target_gear, order_idx, order)
        min_idx = _require_order_index(new_min, order_idx, order)
        max_idx = _require_order_index(new_max, order_idx, order)
        if override:
            if target_idx < min_idx:
                new_min = target_gear
            if target_idx > max_idx:
                new_max = target_gear
        final_gear = target_gear if override else clamp_gear(target_gear, new_min, new_max, cfg=cfg)
        new_state["scopes"][norm_scope] = {
            "gear": final_gear,
            "min_gear": new_min,
            "max_gear": new_max,
            "override": bool(override),
        }

    receipt = {
        "scope": norm_scope,
        "from_gear": old_gear,
        "to_gear": final_gear,
        "min_gear": new_min,
        "max_gear": new_max,
        "override": bool(override),
        "clamped": (final_gear != target_gear),
    }
    if ledger_path is not None:
        append_gear_ledger_entry(
            ledger_path,
            actor_slot=actor_slot,
            scope=norm_scope,
            from_gear=old_gear,
            to_gear=final_gear,
            reason=reason,
            jev_status="override" if override else "manual",
            cfg=cfg,
        )

    cfg["gear_state"] = new_state
    if "gears" not in cfg:
        cfg["gears"] = json.loads(json.dumps(DEFAULT_GEARS))
    return receipt


def _compute_budget_multiplier(gear_def: dict[str, Any]) -> float:
    """Derive a deterministic numeric budget multiplier from a gear definition."""
    ratios = gear_def.get("ratios")
    if isinstance(ratios, dict) and ratios:
        numeric_ratios = [
            float(v)
            for v in ratios.values()
            if isinstance(v, (int, float)) and not isinstance(v, bool)
        ]
        if numeric_ratios:
            return round(max(numeric_ratios), 4)
    max_esc = gear_def.get("max_escalation_pct")
    if isinstance(max_esc, (int, float)) and not isinstance(max_esc, bool):
        return round(float(max_esc) / 100.0, 4)
    return 1.0


def explain_gear(
    cfg: dict[str, Any] | None = None,
    *,
    slot: str | None = None,
    epic: str | int | None = None,
    path: str | None = None,
    requested_gear: str | None = None,
    override: bool = False,
) -> dict[str, Any]:
    """Return a deterministic, JSON-serializable explanation of gear resolution."""
    cfg = cfg or {}
    state = get_gear_state(cfg)
    catalog = get_gears_catalog(cfg)
    _, base_gear, _, _ = _match_gear_scope(
        state,
        cfg,
        slot=slot,
        epic=epic,
        path=path,
    )
    resolved = resolve_gear(
        cfg,
        slot=slot,
        epic=epic,
        path=path,
        requested_gear=requested_gear,
        override=override,
    )
    effective_gear = resolved["gear"]
    gear_def = catalog[effective_gear]

    return {
        "inputs": {
            "slot": slot,
            "epic": epic,
            "path": path,
            "requested_gear": requested_gear,
            "override": bool(override),
        },
        "gear_order": list(get_gear_order(cfg)),
        "envelope": {
            "default_gear": state["default"],
            "min_gear": resolved["min_gear"],
            "max_gear": resolved["max_gear"],
            "matched_scope": resolved["scope"],
            "base_gear": base_gear,
        },
        "thresholds": {
            "shift_up_when": copy.deepcopy(gear_def.get("shift_up_when", {})),
            "shift_down_when": copy.deepcopy(gear_def.get("shift_down_when", {})),
            "max_escalation_pct": gear_def.get("max_escalation_pct"),
            "intelligence_range": list(gear_def.get("intelligence_range", [])),
        },
        "current_gear": effective_gear,
        "gear": effective_gear,
        "budget_multiplier": _compute_budget_multiplier(gear_def),
        "clamped": resolved["clamped"],
        "override": resolved["override"],
        "reason": resolved["reason"],
        "rationale": resolved["rationale"],
        "models": resolved["models"],
        "dropped_banned": resolved["dropped_banned"],
        "fallback_reason": resolved["fallback_reason"],
    }


def _render_aligned_table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    """Render an aligned plain-text table with `` | `` column separators."""
    str_headers = [str(h) for h in headers]
    str_rows = [[str(cell) for cell in row] for row in rows]
    widths = [len(h) for h in str_headers]
    for row in str_rows:
        for idx, cell in enumerate(row):
            if idx < len(widths) and len(cell) > widths[idx]:
                widths[idx] = len(cell)
    header_line = " | ".join(h.ljust(widths[i]) for i, h in enumerate(str_headers))
    sep_line = "-+-".join("-" * widths[i] for i in range(len(str_headers)))
    body_lines = [
        " | ".join(row[i].ljust(widths[i]) for i in range(len(str_headers)))
        for row in str_rows
    ]
    return "\n".join([header_line, sep_line, *body_lines])


def _format_models_summary(models: Any) -> str:
    """Format a tier->models mapping into a compact single-line summary."""
    if not isinstance(models, Mapping) or not models:
        return "(none)"
    parts: list[str] = []
    for tier, vals in models.items():
        if isinstance(vals, Sequence) and not isinstance(vals, (str, bytes)):
            val_str = ",".join(str(v) for v in vals)
        else:
            val_str = str(vals)
        parts.append(f"{tier}={val_str}")
    return "; ".join(parts)


def format_gear_table(payload: Mapping[str, Any]) -> str:
    """Format a ``gear_shifting`` payload as a compact aligned 2-column table."""
    if "envelope" in payload and "thresholds" in payload:
        envelope = payload.get("envelope") or {}
        thresholds = payload.get("thresholds") or {}
        rows: list[tuple[str, Any]] = [
            ("envelope.default_gear", envelope.get("default_gear", "")),
            ("envelope.min_gear", envelope.get("min_gear", "")),
            ("envelope.max_gear", envelope.get("max_gear", "")),
            ("envelope.matched_scope", envelope.get("matched_scope", "")),
            ("envelope.base_gear", envelope.get("base_gear", "")),
            ("thresholds.shift_up_when", json.dumps(thresholds.get("shift_up_when", {}), sort_keys=True)),
            ("thresholds.shift_down_when", json.dumps(thresholds.get("shift_down_when", {}), sort_keys=True)),
            ("thresholds.max_escalation_pct", thresholds.get("max_escalation_pct", "")),
            ("thresholds.intelligence_range", json.dumps(thresholds.get("intelligence_range", []))),
            ("gear", payload.get("gear", payload.get("current_gear", ""))),
            ("clamped", payload.get("clamped", False)),
            ("override", payload.get("override", False)),
            ("reason", payload.get("reason", "")),
            ("budget_multiplier", payload.get("budget_multiplier", "")),
            ("models", _format_models_summary(payload.get("models"))),
        ]
        return _render_aligned_table(("Field", "Value"), rows)

    rows = [
        ("matched_scope", payload.get("scope", "")),
        ("min_gear", payload.get("min_gear", "")),
        ("max_gear", payload.get("max_gear", "")),
        ("gear", payload.get("gear", "")),
        ("clamped", payload.get("clamped", False)),
        ("override", payload.get("override", False)),
        ("reason", payload.get("reason", "")),
        ("models", _format_models_summary(payload.get("models"))),
    ]
    return _render_aligned_table(("Field", "Value"), rows)


def _summarize_gear_result(result: Mapping[str, Any]) -> dict[str, Any]:
    """Return a compact single-line-friendly summary of a gear resolution or explain payload."""
    is_explain = "envelope" in result
    envelope = (result.get("envelope") or {}) if is_explain else {}
    models_raw = result.get("models")
    models_primary: dict[str, str | None] = {}
    if isinstance(models_raw, Mapping):
        for tier, vals in models_raw.items():
            if isinstance(vals, list) and vals:
                models_primary[str(tier)] = vals[0]
            else:
                models_primary[str(tier)] = None
    summary: dict[str, Any] = {
        "mode": "explain" if is_explain else "resolve",
        "gear": result.get("gear", result.get("current_gear", "")),
        "scope": result.get("scope") if "scope" in result else envelope.get("matched_scope", ""),
        "min_gear": result.get("min_gear") if "min_gear" in result else envelope.get("min_gear", ""),
        "max_gear": result.get("max_gear") if "max_gear" in result else envelope.get("max_gear", ""),
        "clamped": bool(result.get("clamped", False)),
        "override": bool(result.get("override", False)),
        "reason": str(result.get("reason", "")),
    }
    if "budget_multiplier" in result:
        summary["budget_multiplier"] = result["budget_multiplier"]
    summary["models_primary"] = models_primary
    summary["dropped_banned_count"] = sum(
        len(v) for v in (result.get("dropped_banned") or {}).values()
    )
    summary["fallback_count"] = len(result.get("fallback_reason") or {})
    return summary


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for inspecting or explaining gear resolution."""
    parser = argparse.ArgumentParser(prog="gear_shifting")
    parser.add_argument("--explain", action="store_true")
    parser.add_argument("--config")
    parser.add_argument("--slot")
    parser.add_argument("--epic")
    parser.add_argument("--path")
    parser.add_argument("--requested-gear")
    parser.add_argument("--override", action="store_true")
    parser.add_argument(
        "--format",
        choices=("json", "table"),
        default="json",
        help="Output format: 'json' (default, machine-readable) or 'table' (aligned human-readable summary).",
    )
    parser.add_argument("--summary", action="store_true", help="Emit compact single-line JSON summary (<2KB).")
    args = parser.parse_args(argv)

    cfg: dict[str, Any] = {}
    if args.config:
        cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))

    if args.explain:
        result = explain_gear(
            cfg,
            slot=args.slot,
            epic=args.epic,
            path=args.path,
            requested_gear=args.requested_gear,
            override=args.override,
        )
    else:
        result = resolve_gear(
            cfg,
            slot=args.slot,
            epic=args.epic,
            path=args.path,
            requested_gear=args.requested_gear,
            override=args.override,
        )

    if args.summary:
        emit_summary(_summarize_gear_result(result))
    elif args.format == "table":
        print(format_gear_table(result))
    else:
        print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
