"""Shift budget, context window, and per-level watchdog threshold resolution."""
from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

VALID_SHIFT_BUDGET_LEVELS: dict[str, str] = {
    "l0": "L0",
    "l1": "L1",
    "l2": "L2",
    "l3": "L3",
    "worker": "worker",
}


def normalize_shift_budget_level(level: Any) -> str | None:
    """Normalize a tier key to canonical ``L0``, ``L1``, ``L2``, ``L3``, or ``worker``."""
    if not isinstance(level, str):
        return None
    return VALID_SHIFT_BUDGET_LEVELS.get(level.strip().lower())


def validate_shift_budgets_by_level(raw_budgets: Any, fallback_shift_budgets: Mapping[str, Any]) -> list[str]:
    """Validate optional ``shift_budgets.by_level`` overrides and return error strings."""
    if not isinstance(raw_budgets, Mapping):
        return []
    by_level = raw_budgets.get("by_level")
    if by_level is None:
        return []
    if not isinstance(by_level, Mapping):
        return ["shift_budgets.by_level must be an object"]
    allowed_keys = set(fallback_shift_budgets.keys())
    errors: list[str] = []
    for raw_lvl, tier_ov in by_level.items():
        norm_lvl = normalize_shift_budget_level(raw_lvl)
        if norm_lvl is None:
            errors.append(
                f"shift_budgets.by_level has unknown level key {raw_lvl!r} "
                "(expected L0, L1, L2, L3, or worker)"
            )
            continue
        if not isinstance(tier_ov, Mapping):
            errors.append(f"shift_budgets.by_level.{raw_lvl} must be an object")
            continue
        for k, v in tier_ov.items():
            if k not in allowed_keys:
                errors.append(
                    f"shift_budgets.by_level.{raw_lvl}.{k} is not a recognized shift_budgets key"
                )
            elif not isinstance(v, (int, float)) or isinstance(v, bool):
                errors.append(f"shift_budgets.by_level.{raw_lvl}.{k} must be a number")
    return errors


def _get_effective_cfg(
    facade: Any,
    cwd: str | Path | None,
    cfg: Mapping[str, Any] | None,
) -> Mapping[str, Any]:
    if cfg is not None:
        return cfg
    if facade.load_config is getattr(facade, "_ORIG_LOAD_CONFIG", None):
        return facade.load_config_readonly(cwd)
    return facade.load_config(cwd)


def resolve_context_window_tokens(
    facade: Any,
    model_name: str | None = None,
    *,
    cfg: Mapping[str, Any] | None = None,
    cwd: str | Path | None = None,
) -> int:
    """Resolve context window size dynamically for *model_name* (default 1M)."""
    loaded = _get_effective_cfg(facade, cwd, cfg)
    sb = loaded.get("shift_budgets") if isinstance(loaded, Mapping) else None
    configured = sb.get("context_window_tokens") if isinstance(sb, Mapping) else None
    if isinstance(configured, (int, float)) and not isinstance(configured, bool) and configured > 0:
        default_window = int(configured)
    else:
        default_window = int(facade._FALLBACK_DEFAULTS["shift_budgets"]["context_window_tokens"])
    if not model_name:
        return default_window
    low = str(model_name).strip().lower()
    if "gemini" in low or "neon" in low or "helium" in low or "carbon" in low:
        return max(default_window, 1_000_000)
    if "deepseek" in low:
        return max(default_window, 1_048_576)
    return default_window


def resolve_shift_budgets(
    facade: Any,
    cwd: str | Path | None = None,
    cfg: Mapping[str, Any] | None = None,
    level: str | None = None,
) -> dict[str, float]:
    """Resolve shift budgets using the zero-copy readonly fast path when unpatched."""
    loaded = _get_effective_cfg(facade, cwd, cfg)
    fb_sb = facade._FALLBACK_DEFAULTS["shift_budgets"]
    base = {k: float(v) for k, v in fb_sb.items() if not isinstance(v, bool)}
    base["context_first_when_tokens_present"] = (
        1.0 if bool(fb_sb.get("context_first_when_tokens_present", False)) else 0.0
    )
    ov = loaded.get("shift_budgets")
    if isinstance(ov, Mapping):
        for k in base:
            if k in ov:
                if isinstance(ov[k], bool):
                    base[k] = 1.0 if ov[k] else 0.0
                elif isinstance(ov[k], (int, float)):
                    base[k] = float(ov[k])
    norm_level = normalize_shift_budget_level(level)
    if norm_level is not None:
        by_level = ov.get("by_level") if isinstance(ov, Mapping) else None
        if isinstance(by_level, Mapping):
            for raw_lvl, tier_ov in by_level.items():
                if normalize_shift_budget_level(raw_lvl) == norm_level and isinstance(tier_ov, Mapping):
                    for k in base:
                        if k in tier_ov:
                            if isinstance(tier_ov[k], bool):
                                base[k] = 1.0 if tier_ov[k] else 0.0
                            elif isinstance(tier_ov[k], (int, float)):
                                base[k] = float(tier_ov[k])
                    break
    return base
