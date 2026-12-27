"""Seedable $0 SmartScript pack for model whitelisting & provider auto-routing.

Exposes the ``model-whitelist-autoroute`` SmartScript manifest so both
Fractalpus and downstream repositories can invoke the repeatable onboarding
workflow (whitelist -> route -> verify) as a first-class SmartScript.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

__all__ = [
    "MODEL_AUTOROUTE_SMARTSCRIPT_ID",
    "build_model_autoroute_manifest",
    "materialize_model_autoroute_smartscript",
]

MODEL_AUTOROUTE_SMARTSCRIPT_ID = "model-whitelist-autoroute"


def build_model_autoroute_manifest() -> dict[str, Any]:
    """Return the canonical $0 SmartScript manifest for model whitelist & routing."""
    return {
        "id": MODEL_AUTOROUTE_SMARTSCRIPT_ID,
        "name": "Model Whitelist & OpenRouter Provider Auto-Route",
        "version": "1.0.0",
        "cost_tier": "$0-local",
        "enabled": True,
        "description": (
            "Whitelist deepseek/deepseek-v4.1-flash-1214 (Recommended) in repo & global "
            "configs, preview task-aware OpenRouter 59-provider routing, and verify "
            "configured OpenRouter + Jev keys."
        ),
        "tags": ["onboarding", "keys", "openrouter", "jev", "routing", "whitelist"],
        "steps": [
            {
                "id": "whitelist_recommended",
                "title": "Whitelist recommended DeepSeek v4.1 Flash 1214 model family",
                "command": ["fractalpus", "keys", "whitelist", "--recommended", "--json"],
            },
            {
                "id": "preview_balanced_route",
                "title": "Preview balanced OpenRouter provider auto-route",
                "command": [
                    "fractalpus",
                    "keys",
                    "route",
                    "--task",
                    "general",
                    "--explain",
                    "--json",
                ],
            },
            {
                "id": "verify_keys",
                "title": "Verify OpenRouter and Jev API keys",
                "command": ["fractalpus", "keys", "verify", "--provider", "all", "--json"],
            },
        ],
    }


def materialize_model_autoroute_smartscript(
    store_dir: Path | str,
    *,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Write ``model-whitelist-autoroute.json`` into *store_dir*."""
    target_dir = Path(store_dir).expanduser().resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = target_dir / f"{MODEL_AUTOROUTE_SMARTSCRIPT_ID}.json"
    manifest = build_model_autoroute_manifest()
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
