"""Dynamic skills reflex mesh package."""

from __future__ import annotations

from typing import Any

__doc_only_note__ = "Keep package init minimal and lazy for sibling leaf PRs."

_MANIFEST_EXPORTS = frozenset(
    {
        "DEFAULT_INDEX_RELPATH",
        "SCHEMA_VERSION",
        "build_skills_mesh_index",
        "derive_handoff_edges",
        "discover_skill_files",
        "load_skills_mesh_index",
        "parse_skill_frontmatter",
        "write_skills_mesh_index",
    }
)


def __getattr__(name: str) -> Any:
    if name in _MANIFEST_EXPORTS:
        from fractalpus.skills_mesh import manifest_indexer

        return getattr(manifest_indexer, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
