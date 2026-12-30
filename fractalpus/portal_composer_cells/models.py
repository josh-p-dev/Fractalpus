from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fractalpus.portal_composer_cells.io_utils import (
    _sanitize_path_text,
    _sanitize_value,
)


@dataclass(frozen=True)
class RepoProfileFacts:
    repo_name: str
    is_fractalpus_self: bool
    stacks: tuple[str, ...]
    legacy_rule_files: tuple[str, ...]
    has_ops_dir: bool
    has_active_mission: bool
    has_git_dir: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo_name": self.repo_name,
            "is_fractalpus_self": self.is_fractalpus_self,
            "stacks": list(self.stacks),
            "legacy_rule_files": list(self.legacy_rule_files),
            "has_ops_dir": self.has_ops_dir,
            "has_active_mission": self.has_active_mission,
            "has_git_dir": self.has_git_dir,
        }


@dataclass(frozen=True)
class OrganNode:
    organ_id: str
    display_name: str
    category: str
    status: str
    available: bool
    actuated: bool
    receipt_count: int
    latest_receipt_utc: str | None
    receipt_age_hours: float | None
    cost_usd_est: float | None
    evidence: dict[str, Any]
    activation_command: str
    evidence_class: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "organ_id": self.organ_id,
            "display_name": self.display_name,
            "category": self.category,
            "status": self.status,
            "available": self.available,
            "actuated": self.actuated,
            "receipt_count": self.receipt_count,
            "latest_receipt_utc": self.latest_receipt_utc,
            "receipt_age_hours": self.receipt_age_hours,
            "cost_usd_est": self.cost_usd_est,
            "evidence": _sanitize_value(self.evidence),
            "activation_command": _sanitize_path_text(self.activation_command),
            "evidence_class": self.evidence_class,
        }


@dataclass(frozen=True)
class OrganGraph:
    schema_version: str
    generated_utc: str
    repo_name: str
    repo_profile: RepoProfileFacts
    organs: dict[str, OrganNode]
    summary: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "generated_utc": self.generated_utc,
            "repo_name": self.repo_name,
            "repo_profile": self.repo_profile.to_dict(),
            "organs": {oid: node.to_dict() for oid, node in self.organs.items()},
            "summary": _sanitize_value(self.summary),
        }


@dataclass(frozen=True)
class DormancyFinding:
    code: str
    severity: str
    organ_id: str
    title: str
    detail: str
    evidence: dict[str, Any]
    activation_command: str
    unlocks_portal_combos: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "organ_id": self.organ_id,
            "title": self.title,
            "detail": _sanitize_path_text(self.detail),
            "evidence": _sanitize_value(self.evidence),
            "activation_command": _sanitize_path_text(self.activation_command),
            "unlocks_portal_combos": list(self.unlocks_portal_combos),
        }


@dataclass(frozen=True)
class PortalCombo:
    combo_id: str
    title: str
    organs: tuple[str, ...]
    live_organs: tuple[str, ...]
    actuated_organs: tuple[str, ...]
    missing_organs: tuple[str, ...]
    readiness: str
    synergy_score: float
    trajectory: str
    domain_fit: tuple[str, ...]
    why_impossible_alone: str
    first_action_command: str
    activation_steps: tuple[str, ...]
    source: str
    rationale: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "combo_id": self.combo_id,
            "title": self.title,
            "organs": list(self.organs),
            "live_organs": list(self.live_organs),
            "actuated_organs": list(self.actuated_organs),
            "missing_organs": list(self.missing_organs),
            "readiness": self.readiness,
            "synergy_score": round(float(self.synergy_score), 4),
            "trajectory": _sanitize_path_text(self.trajectory),
            "domain_fit": list(self.domain_fit),
            "why_impossible_alone": _sanitize_path_text(self.why_impossible_alone),
            "first_action_command": _sanitize_path_text(self.first_action_command),
            "activation_steps": [_sanitize_path_text(s) for s in self.activation_steps],
            "source": self.source,
            "rationale": _sanitize_path_text(self.rationale),
        }


@dataclass(frozen=True)
class SkillReflexEntry:
    skill_id: str
    trigger_reason: str
    priority: int
    micro_instruction: str
    backing_organs: tuple[str, ...]
    source: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "trigger_reason": _sanitize_path_text(self.trigger_reason),
            "priority": int(self.priority),
            "micro_instruction": _sanitize_path_text(self.micro_instruction),
            "backing_organs": list(self.backing_organs),
            "source": self.source,
        }


@dataclass(frozen=True)
class SquadRecommendation:
    squad_id: str
    name: str
    origin: str
    domain: str
    roles: tuple[str, ...]
    overlay_ids: tuple[str, ...]
    rationale: str
    activation_hint: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "squad_id": self.squad_id,
            "name": self.name,
            "origin": self.origin,
            "domain": self.domain,
            "roles": list(self.roles),
            "overlay_ids": list(self.overlay_ids),
            "rationale": _sanitize_path_text(self.rationale),
            "activation_hint": _sanitize_path_text(self.activation_hint),
        }


@dataclass(frozen=True)
class AutonomicReflexCapsule:
    schema_version: str
    generated_utc: str
    repo_name: str
    latency_ms: float
    evaluator_used: str
    active_skills: tuple[SkillReflexEntry, ...]
    portal_combos: tuple[PortalCombo, ...]
    dormancy_alerts: tuple[DormancyFinding, ...]
    recommended_squad: SquadRecommendation | None
    persisted_squads_count: int
    active_overlays_count: int
    hook_injection_text: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "generated_utc": self.generated_utc,
            "repo_name": self.repo_name,
            "latency_ms": round(float(self.latency_ms), 3),
            "evaluator_used": self.evaluator_used,
            "active_skills": [s.to_dict() for s in self.active_skills],
            "portal_combos": [c.to_dict() for c in self.portal_combos],
            "dormancy_alerts": [d.to_dict() for d in self.dormancy_alerts],
            "recommended_squad": (
                self.recommended_squad.to_dict()
                if self.recommended_squad is not None
                else None
            ),
            "persisted_squads_count": int(self.persisted_squads_count),
            "active_overlays_count": int(self.active_overlays_count),
            "hook_injection_text": _sanitize_path_text(self.hook_injection_text),
        }
