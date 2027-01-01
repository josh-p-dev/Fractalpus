"""Seedable 3-Gear Composable SmartScript pack for model whitelisting & provider auto-routing.
# cli-only-intentional: reason=WW-1 scope restricts edits to 4 files; live seam wiring tracked in follow-up expiry=2027-06-30

Exposes the ``model-whitelist-autoroute`` SmartScript manifest with an ARMOR
anti-flattening 3-gear envelope (S0 deterministic + S1 hosted Jev calibrated
gating + S2 DeepSeek reasoning/healing + programmatic subscription harnesses
``codex_astra`` / ``gemini_cli``) and live ``depot://`` seam metadata.
"""

from __future__ import annotations

import json
import os
import shutil
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.smartscripts.pack_loader import load_declarative_pack

try:
    from fractalpus.config_loader import (
        MODEL_SLUG_JEV_1_16_0,
        is_model_banned,
    )
except ModuleNotFoundError:
    from fractalpus.config_loader import (
        MODEL_SLUG_JEV_1_16_0,
        is_model_banned,
    )

__all__ = [
    "MODEL_AUTOROUTE_DEPOT_URIS",
    "MODEL_AUTOROUTE_S2_MODEL",
    "MODEL_AUTOROUTE_SMARTSCRIPT_ID",
    "MODEL_AUTOROUTE_SUBSCRIPTION_HARNESSES",
    "build_model_autoroute_manifest",
    "build_model_autoroute_three_gear_envelope",
    "materialize_model_autoroute_smartscript",
    "resolve_model_autoroute_tier_receipt",
    "validate_model_autoroute_manifest",
]

MODEL_AUTOROUTE_SMARTSCRIPT_ID = "model-whitelist-autoroute"
MODEL_AUTOROUTE_S2_MODEL = "deepseek-v4.1-flash-1214:floor"
MODEL_AUTOROUTE_SUBSCRIPTION_HARNESSES: tuple[str, ...] = ("codex_astra", "gemini_cli")
MODEL_AUTOROUTE_DEPOT_URIS: tuple[str, ...] = (
    "depot://meta/do",
    "depot://meta/smartscript-composer",
    "depot://hunter/three_gear_shift_pulse",
)
_CLOUD_KEY_ENV_NAMES: tuple[str, ...] = (
    "JEV_API_KEY",
    "OPENROUTER_API_KEY",
    "GEMINI_API_KEY",
)


def build_model_autoroute_three_gear_envelope() -> dict[str, Any]:
    """Return the canonical 3-gear ARMOR anti-flattening envelope."""
    return {
        "cognitive_architecture": "three_gear_composable",
        "s0": {"engine": "blood_or_python_deterministic", "role": "structural_validation"},
        "s1": {"model": MODEL_SLUG_JEV_1_16_0, "role": "calibrated_gating"},
        "s2": {"model": MODEL_AUTOROUTE_S2_MODEL, "role": "reasoning_and_healing"},
        "subscription_harnesses": list(MODEL_AUTOROUTE_SUBSCRIPTION_HARNESSES),
        "depot_uris": list(MODEL_AUTOROUTE_DEPOT_URIS),
        "armor_envelope": {
            "anti_flattening": True,
            "require_honest_tier_receipt": True,
            "allow_offline_s0_only_as_live": False,
        },
    }


def resolve_model_autoroute_tier_receipt(
    *,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Build a fail-closed, honest tier receipt based on live key/harness presence."""
    source = os.environ if env is None else env
    available_keys = [name for name in _CLOUD_KEY_ENV_NAMES if str(source.get(name, "")).strip()]
    available_harnesses = [
        harness
        for harness, binary in (("codex_astra", "codex"), ("gemini_cli", "gemini"))
        if shutil.which(binary) is not None
    ]
    tiers_available: list[str] = ["s0_deterministic"]
    if "JEV_API_KEY" in available_keys:
        tiers_available.append("s1_jev")
    if "OPENROUTER_API_KEY" in available_keys:
        tiers_available.append("s2_deepseek")
    if available_harnesses:
        tiers_available.append("subscription_harness")

    online = bool(
        "JEV_API_KEY" in available_keys
        or "OPENROUTER_API_KEY" in available_keys
        or "GEMINI_API_KEY" in available_keys
        or available_harnesses
    )
    return {
        "depot_uris": list(MODEL_AUTOROUTE_DEPOT_URIS),
        "online": online,
        "mode": "online_three_gear" if online else "offline_fail_closed",
        "available_keys": available_keys,
        "available_harnesses": available_harnesses,
        "tiers_available": tiers_available,
        "tiers_executed": ["s0_deterministic"],
        "s1_model": MODEL_SLUG_JEV_1_16_0,
        "s2_model": MODEL_AUTOROUTE_S2_MODEL,
        "fail_closed_reason": (
            None
            if online
            else "No live cloud API keys (JEV_API_KEY, OPENROUTER_API_KEY, GEMINI_API_KEY) "
            "or subscription harnesses (codex_astra, gemini_cli) detected; S1/S2 not fabricated."
        ),
    }


def _collect_manifest_models(manifest: Mapping[str, Any]) -> list[tuple[str, str]]:
    """Collect ``(location, model_slug)`` pairs declared in an autoroute manifest."""
    found: list[tuple[str, str]] = []
    raw_model = manifest.get("model")
    if isinstance(raw_model, str) and raw_model.strip():
        found.append(("model", raw_model.strip()))

    for key in ("models", "model_tiers", "tiers"):
        container = manifest.get(key)
        if isinstance(container, Mapping):
            for tier, val in container.items():
                if isinstance(val, str) and val.strip():
                    found.append((f"{key}.{tier}", val.strip()))
        elif isinstance(container, list):
            for idx, val in enumerate(container):
                if isinstance(val, str) and val.strip():
                    found.append((f"{key}[{idx}]", val.strip()))

    steps = manifest.get("steps")
    if isinstance(steps, list):
        for idx, step in enumerate(steps):
            if isinstance(step, Mapping):
                step_model = step.get("model")
                if isinstance(step_model, str) and step_model.strip():
                    found.append((f"steps[{idx}].model", step_model.strip()))
    return found


def validate_model_autoroute_manifest(
    manifest: Mapping[str, Any],
    *,
    required_tiers: Sequence[str] = (),
    banned_models: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Fail-closed validation of model-autoroute manifests against banned/missing tiers."""
    if not isinstance(manifest, Mapping):
        raise TypeError("model autoroute manifest must be a mapping")
    manifest_id = manifest.get("id")
    if not isinstance(manifest_id, str) or not manifest_id.strip():
        raise ValueError("model autoroute manifest requires a non-empty string 'id'")
    steps = manifest.get("steps")
    if not isinstance(steps, list) or len(steps) == 0:
        raise ValueError("model autoroute manifest requires a non-empty 'steps' list")

    if required_tiers:
        tier_map = manifest.get("model_tiers")
        if not isinstance(tier_map, Mapping):
            tier_map = manifest.get("tiers")
        if not isinstance(tier_map, Mapping):
            raise ValueError(
                f"model autoroute manifest missing required tier mapping for {list(required_tiers)}"
            )
        for tier in required_tiers:
            val = tier_map.get(tier)
            if not isinstance(val, str) or not val.strip():
                raise ValueError(
                    f"model autoroute manifest missing required model tier {tier!r}"
                )

    extra_banned = tuple(
        dict.fromkeys(str(x).strip().lower() for x in (banned_models or ()) if str(x).strip())
    )
    for location, slug in _collect_manifest_models(manifest):
        lowered_slug = slug.lower()
        banned, banned_reason = is_model_banned(slug)
        if banned or any(b in lowered_slug for b in extra_banned):
            detail = f" ({banned_reason})" if banned_reason else ""
            raise ValueError(
                f"model autoroute manifest references banned model {slug!r}{detail} at {location}"
            )
    return dict(manifest)


def build_model_autoroute_manifest(
    *,
    required_tiers: Sequence[str] = (),
    banned_models: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Return the canonical 3-Gear SmartScript manifest loaded from declarative JSON."""
    manifest = load_declarative_pack(MODEL_AUTOROUTE_SMARTSCRIPT_ID)
    validated = validate_model_autoroute_manifest(
        manifest,
        required_tiers=required_tiers,
        banned_models=banned_models,
    )
    validated["three_gear_envelope"] = build_model_autoroute_three_gear_envelope()
    validated["tier_receipt"] = resolve_model_autoroute_tier_receipt(env=env)
    return validated


def materialize_model_autoroute_smartscript(
    store_dir: Path | str,
    *,
    overwrite: bool = False,
    required_tiers: Sequence[str] = (),
    banned_models: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Write ``model-whitelist-autoroute.json`` into *store_dir* after fail-closed gating."""
    target_dir = Path(store_dir).expanduser().resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = target_dir / f"{MODEL_AUTOROUTE_SMARTSCRIPT_ID}.json"
    manifest = build_model_autoroute_manifest(
        required_tiers=required_tiers,
        banned_models=banned_models,
    )
    if manifest_path.is_file() and not overwrite:
        return {
            "id": MODEL_AUTOROUTE_SMARTSCRIPT_ID,
            "path": str(manifest_path),
            "changed": False,
            "enabled": True,
        }
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return {
        "id": MODEL_AUTOROUTE_SMARTSCRIPT_ID,
        "path": str(manifest_path),
        "changed": True,
        "enabled": True,
    }
