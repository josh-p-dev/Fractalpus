"""Deterministic dogfood receipt evaluation and Honesty Ladder scoring.

Extracted from ``fractalpus/self_host_dogfood.py`` (ED-2 #8728 Strangler-Fig).
Pure Python 3.10+ standard library only — zero circular imports with
``fractalpus.self_host_dogfood``.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from fractalpus.epistemic.honesty_ladder_auditor import (
    HONESTY_LADDER_ERROR_CODE,
    HonestyAuditResult,
    HonestyLadderViolationError,
    audit_honesty_ladder,
)

SCHEMA_VERSION = "1.0"

EvidenceClass = Literal[
    "live_external_receipt",
    "live_local_os_or_fs",
    "synthetic_smoke",
    "mock_only",
    "degraded",
]
EVIDENCE_CLASSES: tuple[str, ...] = (
    "live_external_receipt",
    "live_local_os_or_fs",
    "synthetic_smoke",
    "mock_only",
    "degraded",
)
NON_LIVE_EVIDENCE_CLASSES: frozenset[str] = frozenset(
    {"synthetic_smoke", "mock_only", "degraded"}
)
SYNTHETIC_THEATER_ERROR_CODE = "SYNTHETIC_THEATER_VIOLATION"

ONBOARD_CONCURRENCY_KEYS: tuple[tuple[str, str], ...] = (
    ("topology", "max_parallel_l1"),
    ("topology", "max_parallel_l2_per_l1"),
    ("topology", "max_parallel_l3_per_l2"),
    ("topology", "max_subagents_per_l3"),
    ("topology", "max_workers_per_l2"),
    ("planning", "default_max_l2_per_l1"),
)
ONBOARD_GHOST_HANDS_KEYS: tuple[str, ...] = (
    "enabled",
    "tier_a_autonomous",
    "tier_b_require_human_confirm",
    "hard_privacy_rail",
    "captures_outside_git",
)
ONBOARD_GITIGNORE_ENTRIES: tuple[str, ...] = (
    ".ops/",
    ".ops/captures/",
    "*.gh-capture.png",
    "*.gh-capture.mp4",
)


class SyntheticTheaterViolationError(RuntimeError):
    """Raised when a stage claims live_verified=True on non-live evidence."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def validate_stage_honesty(receipt: EngineStageReceipt) -> None:
    """Validate that a stage receipt obeys the Honesty Ladder."""
    if receipt.evidence_class not in EVIDENCE_CLASSES:
        raise ValueError(
            f"Invalid evidence_class {receipt.evidence_class!r} for stage {receipt.engine_id!r}; "
            f"expected one of {EVIDENCE_CLASSES}"
        )
    if receipt.live_verified and receipt.evidence_class in NON_LIVE_EVIDENCE_CLASSES:
        raise SyntheticTheaterViolationError(
            f"{SYNTHETIC_THEATER_ERROR_CODE}: stage {receipt.engine_id!r} cannot claim "
            f"live_verified=True with evidence_class={receipt.evidence_class!r}"
        )


@dataclass(frozen=True)
class EngineStageReceipt:
    """Structured execution receipt for a single dogfood engine stage."""

    engine_id: str
    stage_name: str
    status: str  # "ok" | "degraded" | "error" | "skipped"
    unit_verified: bool
    live_verified: bool
    latency_ms: float
    metrics: dict[str, Any] = field(default_factory=dict)
    artifacts: list[str] = field(default_factory=list)
    measured_benefit: dict[str, Any] = field(default_factory=dict)
    modeled_benefit: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    evidence_class: EvidenceClass = "synthetic_smoke"
    synthetic_smoke_ok: bool = False
    provenance_summary: str = ""

    def __post_init__(self) -> None:
        validate_stage_honesty(self)

    def to_dict(self) -> dict[str, Any]:
        return {
            "engine_id": self.engine_id,
            "stage_name": self.stage_name,
            "status": self.status,
            "unit_verified": self.unit_verified,
            "live_verified": self.live_verified,
            "latency_ms": round(self.latency_ms, 3),
            "metrics": self.metrics,
            "artifacts": list(self.artifacts),
            "measured_benefit": self.measured_benefit,
            "modeled_benefit": self.modeled_benefit,
            "error": self.error,
            "evidence_class": self.evidence_class,
            "synthetic_smoke_ok": self.synthetic_smoke_ok,
            "provenance_summary": self.provenance_summary,
        }


@dataclass(frozen=True)
class DogfoodCycleReport:
    """Top-level report returned by dogfood cycle execution."""

    schema_version: str
    ts_utc: str
    repo_root: str
    ops_dir: str
    live_mode: bool
    overall_status: str
    unit_verified: bool
    live_verified: bool
    measured_benefit: dict[str, Any]
    modeled_benefit: dict[str, Any]
    stages: list[EngineStageReceipt]
    honesty_ladder: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "ts_utc": self.ts_utc,
            "repo_root": self.repo_root,
            "ops_dir": self.ops_dir,
            "live_mode": self.live_mode,
            "overall_status": self.overall_status,
            "unit_verified": self.unit_verified,
            "live_verified": self.live_verified,
            "measured_benefit": self.measured_benefit,
            "modeled_benefit": self.modeled_benefit,
            "stages": [stage.to_dict() for stage in self.stages],
            "honesty_ladder": self.honesty_ladder,
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, sort_keys=True, ensure_ascii=False) + "\n"


def summarize_stage_receipt(receipt: EngineStageReceipt) -> dict[str, Any]:
    """Return a compact honesty-checked summary dict for a stage receipt."""
    validate_stage_honesty(receipt)
    return {
        "status": receipt.status,
        "unit_verified": receipt.unit_verified,
        "live_verified": receipt.live_verified,
        "evidence_class": receipt.evidence_class,
        "metrics": receipt.metrics,
    }


def audit_stage_honesty_ladder(
    receipt: EngineStageReceipt,
    *,
    raise_on_violation: bool = False,
) -> HonestyAuditResult:
    """Audit a stage receipt using the strict Honesty Ladder provenance auditor."""
    claimed_level = "live_verified" if receipt.live_verified else (
        "unit_verified" if receipt.unit_verified else "mock_only"
    )
    sha_artifacts = receipt.metrics.get("artifact_hashes")
    if isinstance(sha_artifacts, Sequence) and not isinstance(sha_artifacts, (str, bytes)):
        artifacts: Sequence[Any] = sha_artifacts
    else:
        artifacts = list(receipt.artifacts)
    evidence: dict[str, Any] = {
        "evidence_class": receipt.evidence_class,
        "command": receipt.metrics.get("command"),
        "exit_code": receipt.metrics.get("exit_code"),
        "unit_verified": receipt.unit_verified,
        "is_live": receipt.live_verified and receipt.evidence_class not in NON_LIVE_EVIDENCE_CLASSES,
        "synthetic_smoke": receipt.evidence_class == "synthetic_smoke",
        "mocked": receipt.evidence_class == "mock_only",
        "artifacts": artifacts,
    }
    return audit_honesty_ladder(
        claimed_level,
        evidence,
        raise_on_violation=raise_on_violation,
    )


def evaluate_dogfood_receipts(
    stages: Sequence[EngineStageReceipt],
    *,
    live_mode: bool = True,
    require_artifacts: bool = False,
    require_sha384_provenance: bool = False,
) -> dict[str, Any]:
    """Evaluate a sequence of stage receipts with fail-closed honesty semantics.

    Missing receipts (empty sequence) and missing declared artifacts (when
    ``require_artifacts=True``) never score as a neutral pass.
    """
    if not stages:
        return {
            "overall_status": "error",
            "unit_verified": False,
            "live_verified": False,
            "synthetic_smoke_ok": False,
            "missing_receipts": True,
            "missing_artifacts": [],
            "stages_ok": 0,
            "stages_total": 0,
        }

    for stage in stages:
        validate_stage_honesty(stage)
        if require_sha384_provenance and stage.live_verified:
            audit_stage_honesty_ladder(stage, raise_on_violation=True)

    missing_artifacts: list[dict[str, str]] = []
    if require_artifacts:
        for stage in stages:
            for artifact in stage.artifacts:
                if not artifact or not Path(artifact).exists():
                    missing_artifacts.append(
                        {"engine_id": stage.engine_id, "artifact": str(artifact)}
                    )

    statuses = {s.status for s in stages}
    if "error" in statuses:
        overall_status = "error"
    elif "degraded" in statuses or missing_artifacts:
        overall_status = "degraded"
    else:
        overall_status = "ok"

    has_missing = bool(missing_artifacts)
    unit_verified = (not has_missing) and all(s.unit_verified for s in stages)
    live_verified = (
        bool(live_mode)
        and (not has_missing)
        and all(
            s.live_verified and s.evidence_class not in NON_LIVE_EVIDENCE_CLASSES
            for s in stages
        )
    )
    synthetic_smoke_ok = (not has_missing) and all(s.synthetic_smoke_ok for s in stages)

    return {
        "overall_status": overall_status,
        "unit_verified": unit_verified,
        "live_verified": live_verified,
        "synthetic_smoke_ok": synthetic_smoke_ok,
        "missing_receipts": False,
        "missing_artifacts": missing_artifacts,
        "stages_ok": sum(1 for s in stages if s.status == "ok"),
        "stages_total": len(stages),
    }


def build_dogfood_cycle_report(
    *,
    repo_root: str | Path,
    ops_dir: str | Path,
    live_mode: bool,
    stages: Sequence[EngineStageReceipt],
    rsi_empirical_summary: dict[str, Any] | None = None,
    downstream_onboarding_summary: dict[str, Any] | None = None,
    downstream_mission_summary: dict[str, Any] | None = None,
    ts_utc: str | None = None,
    require_artifacts: bool = False,
) -> DogfoodCycleReport:
    """Assemble a validated :class:`DogfoodCycleReport` from stage receipts."""
    stage_list = list(stages)
    verdict = evaluate_dogfood_receipts(
        stage_list,
        live_mode=live_mode,
        require_artifacts=require_artifacts,
    )

    measured_benefit: dict[str, Any] = {
        "stages_ok": verdict["stages_ok"],
        "stages_total": verdict["stages_total"],
        "by_stage": {s.engine_id: s.measured_benefit for s in stage_list},
    }
    if rsi_empirical_summary is not None:
        measured_benefit["rsi_empirical_checks"] = rsi_empirical_summary
    if downstream_onboarding_summary is not None:
        measured_benefit["downstream_onboarding_checks"] = downstream_onboarding_summary
    if downstream_mission_summary is not None:
        measured_benefit["downstream_repo_mission_dogfood"] = downstream_mission_summary

    modeled_benefit: dict[str, Any] = {
        "is_modeled": True,
        "note": "Modeled estimates are explicitly separated from measured runtime receipts.",
        "estimated_tokens_saved_total": sum(
            int(s.modeled_benefit.get("estimated_tokens_saved", 0)) for s in stage_list
        ),
        "by_stage": {s.engine_id: s.modeled_benefit for s in stage_list},
    }

    honesty_ladder: dict[str, Any] = {
        "intended": True,
        "implemented": True,
        "unit_verified": verdict["unit_verified"],
        "live_verified": verdict["live_verified"],
        "synthetic_smoke_ok": verdict["synthetic_smoke_ok"],
        "evidence_classes": {s.engine_id: s.evidence_class for s in stage_list},
    }
    if rsi_empirical_summary is not None:
        honesty_ladder["rsi_empirical_checks"] = rsi_empirical_summary
    if downstream_onboarding_summary is not None:
        honesty_ladder["downstream_onboarding_checks"] = downstream_onboarding_summary
    if downstream_mission_summary is not None:
        honesty_ladder["downstream_repo_mission_dogfood"] = downstream_mission_summary
    honesty_ladder["merged"] = False
    honesty_ladder["notes"] = (
        "Synthetic, mock, and degraded stages never report live_verified=True. "
        "Ghost Hands built-in drivers execute in isolated control-plane simulated mode "
        "(no physical OS input). Shadow evolution promotes/rejects strictly by "
        "deterministic held-out rubric."
    )

    return DogfoodCycleReport(
        schema_version=SCHEMA_VERSION,
        ts_utc=ts_utc if ts_utc is not None else _utc_now_iso(),
        repo_root=str(repo_root),
        ops_dir=str(ops_dir),
        live_mode=bool(live_mode),
        overall_status=verdict["overall_status"],
        unit_verified=verdict["unit_verified"],
        live_verified=verdict["live_verified"],
        measured_benefit=measured_benefit,
        modeled_benefit=modeled_benefit,
        stages=stage_list,
        honesty_ladder=honesty_ladder,
    )


def evaluate_onboarding_payload(
    *,
    config: dict[str, Any],
    gitignore_text: str,
    doctor_clean_ok: bool,
    synthesize_consistent: bool,
    concurrency_keys: Sequence[tuple[str, str]] = ONBOARD_CONCURRENCY_KEYS,
    ghost_hands_keys: Sequence[str] = ONBOARD_GHOST_HANDS_KEYS,
    gitignore_entries: Sequence[str] = ONBOARD_GITIGNORE_ENTRIES,
) -> dict[str, Any]:
    """Deterministically evaluate a downstream onboarding verification payload."""
    missing_or_capped_concurrency_keys: list[str] = []
    for section_name, key in concurrency_keys:
        section = config.get(section_name)
        if not (isinstance(section, dict) and key in section and section[key] is None):
            missing_or_capped_concurrency_keys.append(f"{section_name}.{key}")
    all_6_concurrency_keys_unlimited = len(missing_or_capped_concurrency_keys) == 0

    ghost_hands = config.get("ghost_hands")
    ghost_hands_failed_keys: list[str] = []
    if not isinstance(ghost_hands, dict):
        ghost_hands_failed_keys = [f"ghost_hands.{k}" for k in ghost_hands_keys]
    else:
        for key in ghost_hands_keys:
            if ghost_hands.get(key) is not True:
                ghost_hands_failed_keys.append(f"ghost_hands.{key}")
    ghost_hands_default_on = len(ghost_hands_failed_keys) == 0

    gitignore_lines = {line.strip() for line in gitignore_text.splitlines()}
    missing_gitignore_entries = [
        entry for entry in gitignore_entries if entry not in gitignore_lines
    ]
    gitignore_hard_privacy_ok = len(missing_gitignore_entries) == 0

    return {
        "all_6_concurrency_keys_unlimited": all_6_concurrency_keys_unlimited,
        "missing_or_capped_concurrency_keys": missing_or_capped_concurrency_keys,
        "ghost_hands_default_on": ghost_hands_default_on,
        "ghost_hands_failed_keys": ghost_hands_failed_keys,
        "gitignore_hard_privacy_ok": gitignore_hard_privacy_ok,
        "missing_gitignore_entries": missing_gitignore_entries,
        "doctor_clean_ok": bool(doctor_clean_ok),
        "synthesize_consistent": bool(synthesize_consistent),
    }


__all__ = [
    "EVIDENCE_CLASSES",
    "HONESTY_LADDER_ERROR_CODE",
    "NON_LIVE_EVIDENCE_CLASSES",
    "ONBOARD_CONCURRENCY_KEYS",
    "ONBOARD_GHOST_HANDS_KEYS",
    "ONBOARD_GITIGNORE_ENTRIES",
    "SCHEMA_VERSION",
    "SYNTHETIC_THEATER_ERROR_CODE",
    "DogfoodCycleReport",
    "EngineStageReceipt",
    "EvidenceClass",
    "HonestyAuditResult",
    "HonestyLadderViolationError",
    "SyntheticTheaterViolationError",
    "audit_stage_honesty_ladder",
    "build_dogfood_cycle_report",
    "evaluate_dogfood_receipts",
    "evaluate_onboarding_payload",
    "summarize_stage_receipt",
    "validate_stage_honesty",
]
