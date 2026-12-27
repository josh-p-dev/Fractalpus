"""Curated Auto-Composer portal packs (``smartscript.v2`` / ``portal.composition.v1``)."""

from __future__ import annotations

from typing import Any

from .catalog import (
    CURATED_PORTAL_PACK_IDS,
    get_curated_portal_pack,
    list_curated_portal_packs,
    match_curated_portal_for_command,
    validate_curated_portal_packs,
)


def get_curated_pack_registry() -> dict[str, Any]:
    """Return the active registry surface for curated Auto-Composer portal packs."""
    return {
        "pack_ids": CURATED_PORTAL_PACK_IDS,
        "list_packs": list_curated_portal_packs,
        "get_pack": get_curated_portal_pack,
        "validate_packs": validate_curated_portal_packs,
        "match_command": match_curated_portal_for_command,
    }


__all__ = [
    "CURATED_PORTAL_PACK_IDS",
    "get_curated_pack_registry",
    "get_curated_portal_pack",
    "list_curated_portal_packs",
    "match_curated_portal_for_command",
    "validate_curated_portal_packs",
]
