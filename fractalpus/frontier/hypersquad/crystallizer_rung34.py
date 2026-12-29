"""4-Rung Crystallizer Graduation Engine with Fail-Closed Shadow-Canary Gate and N-1 Rollback."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any


class CrystallizerRung(IntEnum):
    """Four-rung progression from ad-hoc ephemeral execution to verified deterministic organ."""

    AD_HOC = 1
    REPEATED_PATTERN = 2
    PARAMETERIZED_CANDIDATE = 3
    VERIFIED_ORGAN = 4


@dataclass(frozen=True)
class ShadowCanaryResult:
    """Shadow-canary verification metrics required before Rung 4 graduation."""

    total_runs: int
    passed_runs: int
    baseline_pass_rate: float
    min_pass_rate: float = 0.95
    verified: bool = True

    @property
    def pass_rate(self) -> float:
        if self.total_runs <= 0:
            return 0.0
        return self.passed_runs / float(self.total_runs)


@dataclass(frozen=True)
class GraduationVerdict:
    """Outcome of a rung promotion or graduation attempt."""

    workflow_id: str
    previous_rung: int
    current_rung: int
    promoted: bool
    reason: str
    version: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "workflow_id": self.workflow_id,
            "previous_rung": self.previous_rung,
            "current_rung": self.current_rung,
            "promoted": self.promoted,
            "reason": self.reason,
            "version": self.version,
        }


@dataclass(frozen=True)
class RollbackReceipt:
    """Structured N-1 rollback receipt restoring the previous active rung and version."""

    workflow_id: str
    rolled_back_from_rung: int
    restored_rung: int
    rolled_back_from_version: int
    restored_version: int
    reason: str
    receipt_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "workflow_id": self.workflow_id,
            "rolled_back_from_rung": self.rolled_back_from_rung,
            "restored_rung": self.restored_rung,
            "rolled_back_from_version": self.rolled_back_from_version,
            "restored_version": self.restored_version,
            "reason": self.reason,
            "receipt_hash": self.receipt_hash,
        }


@dataclass
class WorkflowSnapshot:
    """Immutable-style checkpoint stored for atomic N-1 rollback."""

    rung: CrystallizerRung
    version: int
    template_schema: dict[str, Any]


@dataclass
class WorkflowRecord:
    """Tracked ephemeral workflow state across Crystallizer Rungs 1..4."""

    workflow_id: str
    signature: str
    rung: CrystallizerRung = CrystallizerRung.AD_HOC
    version: int = 1
    observations: int = 0
    template_schema: dict[str, Any] = field(default_factory=dict)
    history: list[WorkflowSnapshot] = field(default_factory=list)


def _normalize_signature(steps: list[str]) -> str:
    canonical = json.dumps([s.strip().lower() for s in steps if s.strip()], separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


class CrystallizerEngine:
    """Promotes repeated ephemeral mind workflows across Rungs 1..4 with fail-closed canary gating."""

    def __init__(self, *, recurrence_threshold: int = 3) -> None:
        if recurrence_threshold < 2:
            raise ValueError("recurrence_threshold must be >= 2")
        self._recurrence_threshold = int(recurrence_threshold)
        self._records: dict[str, WorkflowRecord] = {}

    def get(self, workflow_id: str) -> WorkflowRecord | None:
        return self._records.get(workflow_id)

    def observe(self, workflow_id: str, steps: list[str]) -> GraduationVerdict:
        """Record an ad-hoc execution (Rung 1) and auto-promote to Rung 2 on recurrence."""
        sig = _normalize_signature(steps)
        rec = self._records.get(workflow_id)
        if rec is None:
            rec = WorkflowRecord(workflow_id=workflow_id, signature=sig, rung=CrystallizerRung.AD_HOC)
            self._records[workflow_id] = rec

        prev_rung = int(rec.rung)
        rec.observations += 1

        if rec.rung == CrystallizerRung.AD_HOC and rec.observations >= self._recurrence_threshold:
            rec.history.append(
                WorkflowSnapshot(
                    rung=rec.rung,
                    version=rec.version,
                    template_schema=dict(rec.template_schema),
                )
            )
            rec.rung = CrystallizerRung.REPEATED_PATTERN
            rec.version += 1
            return GraduationVerdict(
                workflow_id=workflow_id,
                previous_rung=prev_rung,
                current_rung=int(rec.rung),
                promoted=True,
                reason="recurrence_threshold_reached",
                version=rec.version,
            )

        return GraduationVerdict(
            workflow_id=workflow_id,
            previous_rung=prev_rung,
            current_rung=int(rec.rung),
            promoted=False,
            reason="observation_recorded",
            version=rec.version,
        )

    def parameterize(
        self,
        workflow_id: str,
        *,
        template_schema: dict[str, Any],
    ) -> GraduationVerdict:
        """Promote a Rung 2 repeated pattern to a Rung 3 parameterized SmartScript candidate."""
        rec = self._records.get(workflow_id)
        if rec is None:
            raise KeyError(f"Unknown workflow_id: {workflow_id!r}")
        prev_rung = int(rec.rung)
        if rec.rung < CrystallizerRung.REPEATED_PATTERN:
            return GraduationVerdict(
                workflow_id=workflow_id,
                previous_rung=prev_rung,
                current_rung=prev_rung,
                promoted=False,
                reason="must_reach_rung_2_before_parameterization",
                version=rec.version,
            )
        if not template_schema or not isinstance(template_schema, dict):
            return GraduationVerdict(
                workflow_id=workflow_id,
                previous_rung=prev_rung,
                current_rung=prev_rung,
                promoted=False,
                reason="invalid_empty_template_schema",
                version=rec.version,
            )

        rec.history.append(
            WorkflowSnapshot(
                rung=rec.rung,
                version=rec.version,
                template_schema=dict(rec.template_schema),
            )
        )
        rec.template_schema = dict(template_schema)
        rec.rung = CrystallizerRung.PARAMETERIZED_CANDIDATE
        rec.version += 1
        return GraduationVerdict(
            workflow_id=workflow_id,
            previous_rung=prev_rung,
            current_rung=int(rec.rung),
            promoted=True,
            reason="parameterized_smartscript_candidate_ready",
            version=rec.version,
        )

    def graduate_to_rung4(
        self,
        workflow_id: str,
        canary: ShadowCanaryResult,
    ) -> GraduationVerdict:
        """Fail-closed Rung 4 graduation gate requiring passing shadow-canary without regression."""
        rec = self._records.get(workflow_id)
        if rec is None:
            raise KeyError(f"Unknown workflow_id: {workflow_id!r}")
        prev_rung = int(rec.rung)
        if rec.rung < CrystallizerRung.PARAMETERIZED_CANDIDATE:
            return GraduationVerdict(
                workflow_id=workflow_id,
                previous_rung=prev_rung,
                current_rung=prev_rung,
                promoted=False,
                reason="must_reach_rung_3_before_rung_4_graduation",
                version=rec.version,
            )
        if not canary.verified or canary.total_runs <= 0:
            return GraduationVerdict(
                workflow_id=workflow_id,
                previous_rung=prev_rung,
                current_rung=prev_rung,
                promoted=False,
                reason="shadow_canary_unverified",
                version=rec.version,
            )
        if canary.pass_rate < canary.min_pass_rate:
            return GraduationVerdict(
                workflow_id=workflow_id,
                previous_rung=prev_rung,
                current_rung=prev_rung,
                promoted=False,
                reason=(
                    f"shadow_canary_below_threshold:"
                    f"{canary.pass_rate:.4f}<{canary.min_pass_rate:.4f}"
                ),
                version=rec.version,
            )
        if canary.pass_rate < canary.baseline_pass_rate:
            return GraduationVerdict(
                workflow_id=workflow_id,
                previous_rung=prev_rung,
                current_rung=prev_rung,
                promoted=False,
                reason=(
                    f"shadow_canary_regressed_below_baseline:"
                    f"{canary.pass_rate:.4f}<{canary.baseline_pass_rate:.4f}"
                ),
                version=rec.version,
            )

        rec.history.append(
            WorkflowSnapshot(
                rung=rec.rung,
                version=rec.version,
                template_schema=dict(rec.template_schema),
            )
        )
        rec.rung = CrystallizerRung.VERIFIED_ORGAN
        rec.version += 1
        return GraduationVerdict(
            workflow_id=workflow_id,
            previous_rung=prev_rung,
            current_rung=int(rec.rung),
            promoted=True,
            reason="shadow_canary_verified_rung_4",
            version=rec.version,
        )

    def rollback(self, workflow_id: str, *, reason: str = "canary_regression") -> RollbackReceipt:
        """Atomically restore the N-1 rung and version, returning a structured rollback receipt."""
        rec = self._records.get(workflow_id)
        if rec is None:
            raise KeyError(f"Unknown workflow_id: {workflow_id!r}")
        if not rec.history:
            raise RuntimeError(f"Workflow {workflow_id!r} has no N-1 snapshot to roll back to")

        from_rung = int(rec.rung)
        from_version = rec.version
        snapshot = rec.history.pop()
        rec.rung = snapshot.rung
        rec.version = snapshot.version
        rec.template_schema = dict(snapshot.template_schema)

        payload = {
            "workflow_id": workflow_id,
            "from_rung": from_rung,
            "restored_rung": int(rec.rung),
            "from_version": from_version,
            "restored_version": rec.version,
            "reason": reason,
        }
        digest = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()[:24]

        return RollbackReceipt(
            workflow_id=workflow_id,
            rolled_back_from_rung=from_rung,
            restored_rung=int(rec.rung),
            rolled_back_from_version=from_version,
            restored_version=rec.version,
            reason=reason,
            receipt_hash=digest,
        )
