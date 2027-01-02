"""Dataclass models for the sleep-consolidation reflex harvester."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class HarvestedScar:
    """Receipt-verified v2.0 graveyard scar promoted by the reflex harvester."""

    schema_version: str
    event: str
    id: str
    scar_id: str
    fingerprint: str
    created_utc: str
    valid_from: str
    expires_utc: str
    valid_to: str
    ttl_days: int
    ttl_waves: int
    invalid_at: str | None
    superseded_by: str | None
    trust_tier: str
    state: str
    status: str
    antibody_state: str
    active: bool
    severity: str
    source: str
    title: str
    symptom: str
    symptom_pattern: str
    antibody_advice: str
    do_instead: str
    falsifying_receipt_sha256: str
    falsifying_receipt: str
    file_line: str
    command: str
    exit_code: int | None
    globs: list[str] = field(default_factory=list)
    owned_globs: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)
    trigger_matcher: dict[str, Any] = field(default_factory=dict)
    hit_count: int = 1
    prevented_count: int = 0
    override_count: int = 0
    firing_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "event": self.event,
            "id": self.id,
            "scar_id": self.scar_id,
            "fingerprint": self.fingerprint,
            "created_utc": self.created_utc,
            "valid_from": self.valid_from,
            "expires_utc": self.expires_utc,
            "valid_to": self.valid_to,
            "ttl_days": int(self.ttl_days),
            "ttl_waves": int(self.ttl_waves),
            "invalid_at": self.invalid_at,
            "superseded_by": self.superseded_by,
            "trust_tier": self.trust_tier,
            "state": self.state,
            "status": self.status,
            "antibody_state": self.antibody_state,
            "active": bool(self.active),
            "severity": self.severity,
            "source": self.source,
            "title": self.title,
            "symptom": self.symptom,
            "symptom_pattern": self.symptom_pattern,
            "antibody_advice": self.antibody_advice,
            "do_instead": self.do_instead,
            "falsifying_receipt_sha256": self.falsifying_receipt_sha256,
            "falsifying_receipt": self.falsifying_receipt,
            "file_line": self.file_line,
            "command": self.command,
            "exit_code": self.exit_code,
            "globs": list(self.globs),
            "owned_globs": list(self.owned_globs),
            "tags": list(self.tags),
            "tools": list(self.tools),
            "trigger_matcher": dict(self.trigger_matcher),
            "hit_count": int(self.hit_count),
            "prevented_count": int(self.prevented_count),
            "override_count": int(self.override_count),
            "firing_count": int(self.firing_count),
        }


@dataclass
class GraveyardHarvestReport:
    """Summary report returned by ``harvest_graveyard_antibodies``."""

    schema_version: str
    dry_run: bool
    ops_dir: str
    sources_scanned: list[str]
    candidates_seen: int
    scars_promoted: int
    scars_deduplicated: int
    scars_rejected_unverified: int
    scars_expired: int
    active_scars_count: int
    graveyard_path: str
    index_path: str
    promoted_scars: list[dict[str, Any]]
    rejected_reasons: list[dict[str, str]]
    elapsed_ms: float
    rejection_summary: dict[str, int] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "dry_run": bool(self.dry_run),
            "ops_dir": self.ops_dir,
            "sources_scanned": list(self.sources_scanned),
            "candidates_seen": int(self.candidates_seen),
            "scars_promoted": int(self.scars_promoted),
            "scars_deduplicated": int(self.scars_deduplicated),
            "scars_rejected_unverified": int(self.scars_rejected_unverified),
            "scars_expired": int(self.scars_expired),
            "active_scars_count": int(self.active_scars_count),
            "graveyard_path": self.graveyard_path,
            "index_path": self.index_path,
            "promoted_scars": list(self.promoted_scars),
            "rejected_reasons": list(self.rejected_reasons),
            "rejection_summary": dict(self.rejection_summary),
            "warnings": list(self.warnings),
            "elapsed_ms": float(self.elapsed_ms),
        }


@dataclass
class CompiledSmartScriptCandidate:
    """Compiled and 2x-shadow-verified SmartScript candidate."""

    skill_id: str
    workflow_name: str
    version: int
    provenance: str
    step_count: int
    occurrences: int
    motif: list[str]
    script_sha256: str
    manifest_sha256: str
    shadow_verified: bool
    canonical: bool
    skill_dir: str
    manifest: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "workflow_name": self.workflow_name,
            "version": int(self.version),
            "provenance": self.provenance,
            "step_count": int(self.step_count),
            "occurrences": int(self.occurrences),
            "motif": list(self.motif),
            "script_sha256": self.script_sha256,
            "manifest_sha256": self.manifest_sha256,
            "shadow_verified": bool(self.shadow_verified),
            "canonical": bool(self.canonical),
            "skill_dir": self.skill_dir,
            "manifest": dict(self.manifest),
        }


@dataclass
class TraceCompilerReport:
    """Summary report returned by ``compile_traces_to_smartscripts``."""

    schema_version: str
    dry_run: bool
    traces_path: str
    smartscripts_dir: str
    lines_scanned: int
    corrupt_lines_skipped: int
    sessions_segmented: int
    motifs_discovered: int
    candidates_compiled: int
    candidates_shadow_verified: int
    candidates_rejected: int
    skills_written: list[str]
    scan_elapsed_ms: float
    total_elapsed_ms: float
    candidates: list[dict[str, Any]]
    rejected_reasons: list[dict[str, str]]
    capability_index_path: str
    rejected_samples: list[dict[str, str]] = field(default_factory=list)
    rejected_by_reason: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "dry_run": bool(self.dry_run),
            "traces_path": self.traces_path,
            "smartscripts_dir": self.smartscripts_dir,
            "lines_scanned": int(self.lines_scanned),
            "corrupt_lines_skipped": int(self.corrupt_lines_skipped),
            "sessions_segmented": int(self.sessions_segmented),
            "motifs_discovered": int(self.motifs_discovered),
            "candidates_compiled": int(self.candidates_compiled),
            "candidates_shadow_verified": int(self.candidates_shadow_verified),
            "candidates_rejected": int(self.candidates_rejected),
            "skills_written": list(self.skills_written),
            "scan_elapsed_ms": float(self.scan_elapsed_ms),
            "total_elapsed_ms": float(self.total_elapsed_ms),
            "candidates": list(self.candidates),
            "rejected_reasons": list(self.rejected_reasons),
            "rejected_samples": list(self.rejected_samples),
            "rejected_by_reason": dict(self.rejected_by_reason),
            "capability_index_path": self.capability_index_path,
        }
