"""Seedable $0 SmartScript pack for model whitelisting & provider auto-routing.
# cli-only-intentional: reason=VI-3 scope restricts edits to model_autoroute_pack.py; live seam wiring tracked in follow-up expiry=2027-06-30

Exposes the ``model-whitelist-autoroute`` SmartScript manifest so both
Fractalpus and downstream repositories can invoke the repeatable onboarding
workflow (whitelist -> route -> verify) as a first-class SmartScript.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.smartscripts.pack_loader import load_declarative_pack

try:
    from scripts.config_loader import is_model_banned
except ModuleNotFoundError:
    from fractalpus.config_loader import is_model_banned

__all__ = [
    "MODEL_AUTOROUTE_SMARTSCRIPT_ID",
    "build_model_autoroute_manifest",
    "materialize_model_autoroute_smartscript",
    "validate_model_autoroute_manifest",
]

MODEL_AUTOROUTE_SMARTSCRIPT_ID = "model-whitelist-autoroute"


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
) -> dict[str, Any]:
    """Return the canonical $0 SmartScript manifest loaded from declarative JSON."""
    manifest = load_declarative_pack(MODEL_AUTOROUTE_SMARTSCRIPT_ID)
    return validate_model_autoroute_manifest(
        manifest,
        required_tiers=required_tiers,
        banned_models=banned_models,
    )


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
