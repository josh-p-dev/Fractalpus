"""Gen-3 organ cell package for Fractalpus living MCP singularity."""

from __future__ import annotations

from typing import Any

from fractalpus.mcp_server.gen3_organs import (
    cerebellum_status_organ,
    cone_context_organ,
    depot_explain_organ,
    do_organ,
    github_bot_organ,
    handoff_capsule_organ,
    replay_cards_organ,
    rsi_cockpit_organ,
    speculative_race_organ,
    truth_check_organ,
)

BUILTIN_GEN3_ORGAN_MODULES = (
    cerebellum_status_organ,
    cone_context_organ,
    depot_explain_organ,
    do_organ,
    github_bot_organ,
    handoff_capsule_organ,
    replay_cards_organ,
    rsi_cockpit_organ,
    speculative_race_organ,
    truth_check_organ,
)


def load_builtin_gen3_organs() -> list[dict[str, Any]]:
    """Return normalized descriptors for all built-in Gen-3 organ cells."""
    organs: list[dict[str, Any]] = []
    for mod in BUILTIN_GEN3_ORGAN_MODULES:
        meta = getattr(mod, "ORGAN_META", None)
        handle_fn = getattr(mod, "handle", None)
        if not isinstance(meta, dict) or not callable(handle_fn):
            continue
        stem = mod.__name__.rsplit(".", 1)[-1]
        name = str(meta.get("name", stem)).strip() or stem
        description = str(meta.get("description", ""))
        try:
            priority = int(meta.get("priority", 100))
        except (TypeError, ValueError):
            priority = 100
        raw_tags = meta.get("tags", ())
        tags = tuple(str(t) for t in raw_tags) if isinstance(raw_tags, (list, tuple, set)) else ()
        organs.append(
            {
                "name": name,
                "description": description,
                "priority": priority,
                "tags": tags,
                "module": mod,
                "handle": handle_fn,
                "meta": dict(meta),
            }
        )
    organs.sort(key=lambda o: (o["priority"], o["name"]))
    return organs


def discover_gen3_organs(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
    """Delegate dynamic Gen-3 organ discovery to ``fractalpus.mcp_server.discovery``."""
    from fractalpus.mcp_server.discovery import discover_gen3_organs as _discover

    return _discover(*args, **kwargs)


__all__ = [
    "BUILTIN_GEN3_ORGAN_MODULES",
    "cerebellum_status_organ",
    "cone_context_organ",
    "depot_explain_organ",
    "discover_gen3_organs",
    "do_organ",
    "github_bot_organ",
    "handoff_capsule_organ",
    "load_builtin_gen3_organs",
    "replay_cards_organ",
    "rsi_cockpit_organ",
    "speculative_race_organ",
    "truth_check_organ",
]
