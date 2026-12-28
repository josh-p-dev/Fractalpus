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

_SKILL_SYNC_EXPORTS = frozenset(
    {
        "END_MARKER",
        "START_MARKER",
        "SkillSyncDriftReport",
        "SkillSyncResult",
        "discover_slash_commands",
        "render_slash_commands_block",
        "sync_agents_slash_commands",
        "sync_plugin_manifest",
        "sync_skills_surface",
        "verify_skills_sync_drift",
    }
)

_MESH_TELEMETRY_EXPORTS = frozenset(
    {
        "DEFAULT_TELEMETRY_RELPATH",
        "EFFECTIVENESS_STAGES",
        "EVENT_KINDS",
        "STAGE_ALIASES",
        "TRIGGER_MODES",
        "EffectivenessSummary",
        "SkillsMeshTelemetryLedger",
        "TelemetryEvent",
        "detect_stuck_capabilities",
        "export_autopilot_feedback",
        "export_tune_jev_feedback",
        "normalize_stage",
        "record_dispatch_event",
        "record_handoff_event",
        "record_stage_transition",
        "summarize_mesh_telemetry",
    }
)


def __getattr__(name: str) -> Any:
    if name in _MANIFEST_EXPORTS:
        from fractalpus.skills_mesh import manifest_indexer

        return getattr(manifest_indexer, name)
    if name in _SKILL_SYNC_EXPORTS:
        from fractalpus.skills_mesh import skill_sync

        return getattr(skill_sync, name)
    if name in _MESH_TELEMETRY_EXPORTS:
        from fractalpus.skills_mesh import mesh_telemetry

        return getattr(mesh_telemetry, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
