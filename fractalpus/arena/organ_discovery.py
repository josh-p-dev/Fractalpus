"""Dynamic organ and arena submodule discovery via runtime introspection.

Pure Python 3.10+ stdlib-only module with zero hardcoded organ names or module lists.
"""

from __future__ import annotations

import importlib
import importlib.metadata
import pkgutil
from pathlib import Path
from typing import Any

from fractalpus.organ_probes import discover_organ_probes

__all__ = (
    "discover_registered_organs",
    "discover_arena_submodules",
    "build_dynamic_organ_inventory",
)

_ARENA_ENTRY_POINT_GROUP = "fractalpus.arena.submodules"


def _resolve_arena_search_paths(package_path: Path | str | None) -> list[str]:
    """Return filesystem search paths for arena submodule discovery."""
    if package_path is not None:
        return [str(Path(package_path).resolve())]
    arena_pkg = importlib.import_module("fractalpus.arena")
    return list(arena_pkg.__path__)


def discover_registered_organs(
    package_dir: Path | str | None = None,
) -> tuple[dict[str, Any], ...]:
    """Discover registered organs dynamically from organ probe modules."""
    records = discover_organ_probes(package_dir=package_dir)
    return tuple(
        {
            "id": str(rec["id"]),
            "name": str(rec["name"]),
            "required": bool(rec.get("required", True)),
            "optional_until_merged": bool(rec.get("optional_until_merged", False)),
            "order": int(rec.get("order", 100)),
            "module_name": str(rec.get("module_name", "")),
            "remediation": rec.get("remediation"),
        }
        for rec in records
    )


def discover_arena_submodules(
    package_path: Path | str | None = None,
    *,
    include_entry_points: bool | None = None,
) -> tuple[str, ...]:
    """Discover public arena submodules via pkgutil and optional entry points."""
    search_paths = _resolve_arena_search_paths(package_path)
    discovered = {
        module_info.name
        for module_info in pkgutil.iter_modules(search_paths)
        if not module_info.name.startswith("_")
    }

    should_check_eps = (
        include_entry_points if include_entry_points is not None else package_path is None
    )
    if should_check_eps:
        for entry_point in importlib.metadata.entry_points(group=_ARENA_ENTRY_POINT_GROUP):
            if not entry_point.name.startswith("_"):
                discovered.add(entry_point.name)

    return tuple(sorted(discovered))


def build_dynamic_organ_inventory(
    package_dir: Path | str | None = None,
    *,
    arena_package_path: Path | str | None = None,
) -> dict[str, Any]:
    """Build a JSON-serializable inventory of discovered organs and arena submodules."""
    organs = discover_registered_organs(package_dir=package_dir)
    submodules = discover_arena_submodules(package_path=arena_package_path)
    return {
        "discovery_source": "dynamic_introspection",
        "organ_count": len(organs),
        "required_organ_count": sum(1 for o in organs if o["required"]),
        "optional_organ_count": sum(1 for o in organs if o["optional_until_merged"]),
        "organ_ids": [o["id"] for o in organs],
        "organs": list(organs),
        "arena_submodule_count": len(submodules),
        "arena_submodules": list(submodules),
    }
