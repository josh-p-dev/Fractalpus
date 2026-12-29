"""Frontier F9: Automated Capability Discovery (ACD) & Leakage-Free Alice/Bob Adversarial Skill Forge.

Pure Python 3.10+ stdlib engine composing read-only over:
- ``fractalpus.arena_v2.eval_firewall`` (``EvalFirewall``, ``EvalFirewallConfig``,
  ``MutantCandidate``, ``NegativeLedgerStore``)
- ``fractalpus.octopus_ledger.emitter`` (``record_organ_activation``)

Implements:
1. ``AliceCapabilityExplorer``: coverage-gap probing and deterministic witness
   feasibility verification (rejecting both unsolvable/contradictory tasks and
   tautological tasks).
2. ``BobSkillSynthesizer``: structured procedural ``SkillArtifactV1`` synthesis
   strictly from training tasks with deterministic SHA-256 content digests.
3. ``HoldoutPromotionFirewall``: fail-closed train/holdout leakage enforcement
   (canonical content-hash recomputation), ``EvalFirewall`` immutable-rail and
   AST safety gating, positive holdout behavioral delta gating, zero-regression
   gating on prior mastered tasks, atomic ``NegativeLedgerStore`` persistence,
   and cryptographically verifiable ``SkillAdmissionReceiptV1`` signatures.
4. ``SkillLibrary`` & ``ACDSkillForgeEngine``: fail-closed library admission,
   persistence, end-to-end cycle orchestration, and ``run_self_verification_suite``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import hashlib
import hmac
import json
from pathlib import Path
import random
import tempfile
from typing import Any

from fractalpus.arena_v2.eval_firewall import (
    EvalFirewall,
    EvalFirewallConfig,
    MutantCandidate,
    NegativeLedgerStore,
)

ORGAN_ID = "fractalpus.evolution.acd_skill_forge"
CONSUMER_ID = "fractalpus.commands.frontier_acd_forge_cmd"

DEFAULT_DOMAINS: tuple[str, ...] = (
    "code_repair",
    "verification_synthesis",
    "workflow_automation",
)

DEFAULT_FAILURE_MODES: tuple[str, ...] = (
    "boundary_overflow",
    "schema_drift",
    "concurrency_race",
    "null_dereference",
)

__all__ = (
    "ORGAN_ID",
    "CONSUMER_ID",
    "DEFAULT_DOMAINS",
    "DEFAULT_FAILURE_MODES",
    "LeakageViolationError",
    "ChallengeTaskV1",
    "FeasibilityReceiptV1",
    "SkillArtifactV1",
    "HoldoutSplit",
    "SkillEvaluationReceiptV1",
    "SkillAdmissionReceiptV1",
    "SkillLibrary",
    "AliceCapabilityExplorer",
    "BobSkillSynthesizer",
    "HoldoutPromotionFirewall",
    "ACDSkillForgeEngine",
    "run_self_verification_suite",
)


def _utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format with ``Z`` suffix."""
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _canonical_json(obj: Any) -> str:
    """Serialize an object deterministically as compact sorted-key JSON."""
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )


def _sha256_canonical(obj: Any) -> str:
    """Compute lowercase 64-hex SHA-256 over canonical JSON."""
    return hashlib.sha256(_canonical_json(obj).encode("utf-8")).hexdigest()


def _sign_payload(payload: Mapping[str, Any], signing_key: str | None = None) -> str:
    """Compute deterministic SHA-256 or HMAC-SHA256 signature over canonical payload."""
    encoded = _canonical_json(payload).encode("utf-8")
    if signing_key:
        return hmac.new(signing_key.encode("utf-8"), encoded, hashlib.sha256).hexdigest()
    return hashlib.sha256(encoded).hexdigest()


def _emit_organ_activation(
    *,
    phase: str,
    before: str,
    after: str,
    receipt_id: str,
    changed: bool,
    detail: dict[str, Any] | None = None,
) -> None:
    """Best-effort fail-open activation emission to the universal capability ledger."""
    decision_contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": ORGAN_ID,
        "identified_consumer": CONSUMER_ID,
        "activation_mechanism": f"acd_skill_forge:{phase}",
        "default_on": True,
    }
    decision_effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": ORGAN_ID,
        "claimed_state": "EFFECTIVE" if changed else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 0,
        "behavioral_delta": {
            "changed": bool(changed),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        record_organ_activation(
            ORGAN_ID,
            phase=phase,
            invoked=True,
            effective=changed,
            provenance="live_execution",
            decision_contract=decision_contract,
            decision_effect=decision_effect,
            detail=detail,
        )
    except Exception:
        pass


class LeakageViolationError(ValueError):
    """Fail-closed exception raised on train/holdout task ID or canonical hash overlap."""

    def __init__(
        self,
        *,
        overlapping_task_ids: Sequence[str] = (),
        overlapping_hashes: Sequence[str] = (),
        reason: str = "Train/holdout leakage detected",
    ) -> None:
        self.overlapping_task_ids: tuple[str, ...] = tuple(sorted(set(overlapping_task_ids)))
        self.overlapping_hashes: tuple[str, ...] = tuple(sorted(set(overlapping_hashes)))
        self.reason: str = str(reason)
        super().__init__(
            f"{self.reason} (overlapping_task_ids={list(self.overlapping_task_ids)}, "
            f"overlapping_hashes={list(self.overlapping_hashes)})"
        )


@dataclass(frozen=True)
class ChallengeTaskV1:
    """Structured verifiable challenge task synthesized by Alice."""

    task_id: str
    domain: str
    failure_mode: str
    prompt_spec: dict[str, Any]
    witness_solution: dict[str, Any]
    difficulty: float
    seed: int
    split_hint: str = "unassigned"
    content_hash: str = ""
    schema_version: str = "ChallengeTaskV1"

    def __post_init__(self) -> None:
        if not self.content_hash:
            object.__setattr__(self, "content_hash", self.compute_canonical_hash())

    def compute_canonical_hash(self) -> str:
        """Recompute 64-hex SHA-256 over canonical ``(domain, failure_mode, prompt_spec)``."""
        canonical = {
            "domain": self.domain,
            "failure_mode": self.failure_mode,
            "prompt_spec": self.prompt_spec,
        }
        return _sha256_canonical(canonical)

    def to_dict(self) -> dict[str, Any]:
        """Serialize this challenge task to a JSON-compatible dictionary."""
        return {
            "task_id": self.task_id,
            "domain": self.domain,
            "failure_mode": self.failure_mode,
            "prompt_spec": dict(self.prompt_spec),
            "witness_solution": dict(self.witness_solution),
            "difficulty": float(self.difficulty),
            "seed": int(self.seed),
            "split_hint": self.split_hint,
            "content_hash": self.content_hash,
            "schema_version": self.schema_version,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ChallengeTaskV1:
        """Deserialize a ``ChallengeTaskV1`` from a mapping."""
        return cls(
            task_id=str(data["task_id"]),
            domain=str(data["domain"]),
            failure_mode=str(data["failure_mode"]),
            prompt_spec=dict(data.get("prompt_spec") or {}),
            witness_solution=dict(data.get("witness_solution") or {}),
            difficulty=float(data.get("difficulty", 0.5)),
            seed=int(data.get("seed", 0)),
            split_hint=str(data.get("split_hint", "unassigned")),
            content_hash=str(data.get("content_hash", "")),
            schema_version=str(data.get("schema_version", "ChallengeTaskV1")),
        )


@dataclass(frozen=True)
class FeasibilityReceiptV1:
    """Deterministic witness solvability and non-tautology receipt for a challenge task."""

    task_id: str
    content_hash: str
    feasible: bool
    tautological: bool
    reason: str
    witness_verified: bool
    checks: dict[str, bool]
    schema_version: str = "FeasibilityReceiptV1"

    def to_dict(self) -> dict[str, Any]:
        """Serialize this feasibility receipt to a JSON-compatible dictionary."""
        return {
            "task_id": self.task_id,
            "content_hash": self.content_hash,
            "feasible": bool(self.feasible),
            "tautological": bool(self.tautological),
            "reason": self.reason,
            "witness_verified": bool(self.witness_verified),
            "checks": {str(k): bool(v) for k, v in self.checks.items()},
            "schema_version": self.schema_version,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FeasibilityReceiptV1:
        """Deserialize a ``FeasibilityReceiptV1`` from a mapping."""
        return cls(
            task_id=str(data["task_id"]),
            content_hash=str(data["content_hash"]),
            feasible=bool(data["feasible"]),
            tautological=bool(data["tautological"]),
            reason=str(data["reason"]),
            witness_verified=bool(data["witness_verified"]),
            checks={str(k): bool(v) for k, v in dict(data.get("checks") or {}).items()},
            schema_version=str(data.get("schema_version", "FeasibilityReceiptV1")),
        )


@dataclass(frozen=True)
class SkillArtifactV1:
    """Procedural skill artifact synthesized by Bob and gated by HoldoutPromotionFirewall."""

    skill_id: str
    name: str
    domain: str
    version: int = 1
    lineage_parent: str | None = None
    preconditions: tuple[str, ...] = ()
    trigger_patterns: tuple[str, ...] = ()
    execution_steps: tuple[str, ...] = ()
    verification_assertions: tuple[str, ...] = ()
    target_failure_modes: tuple[str, ...] = ()
    rubric_weights: dict[str, float] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    content_digest: str = ""
    schema_version: str = "SkillArtifactV1"

    def __post_init__(self) -> None:
        object.__setattr__(self, "preconditions", tuple(str(x) for x in self.preconditions))
        object.__setattr__(self, "trigger_patterns", tuple(str(x) for x in self.trigger_patterns))
        object.__setattr__(self, "execution_steps", tuple(str(x) for x in self.execution_steps))
        object.__setattr__(
            self, "verification_assertions", tuple(str(x) for x in self.verification_assertions)
        )
        object.__setattr__(
            self, "target_failure_modes", tuple(str(x) for x in self.target_failure_modes)
        )
        if not self.content_digest:
            object.__setattr__(self, "content_digest", self.compute_content_digest())

    def compute_content_digest(self) -> str:
        """Compute deterministic 64-hex SHA-256 over all canonical fields except ``content_digest``."""
        payload = {
            "skill_id": self.skill_id,
            "name": self.name,
            "domain": self.domain,
            "version": int(self.version),
            "lineage_parent": self.lineage_parent,
            "preconditions": list(self.preconditions),
            "trigger_patterns": list(self.trigger_patterns),
            "execution_steps": list(self.execution_steps),
            "verification_assertions": list(self.verification_assertions),
            "target_failure_modes": list(self.target_failure_modes),
            "rubric_weights": {str(k): float(v) for k, v in sorted(self.rubric_weights.items())},
            "metadata": dict(self.metadata),
            "schema_version": self.schema_version,
        }
        return _sha256_canonical(payload)

    def verify_digest(self) -> bool:
        """Verify ``content_digest`` matches the canonical digest in constant time."""
        if not isinstance(self.content_digest, str) or len(self.content_digest) != 64:
            return False
        return hmac.compare_digest(self.content_digest, self.compute_content_digest())

    def to_dict(self) -> dict[str, Any]:
        """Serialize this skill artifact to a JSON-compatible dictionary."""
        return {
            "skill_id": self.skill_id,
            "name": self.name,
            "domain": self.domain,
            "version": int(self.version),
            "lineage_parent": self.lineage_parent,
            "preconditions": list(self.preconditions),
            "trigger_patterns": list(self.trigger_patterns),
            "execution_steps": list(self.execution_steps),
            "verification_assertions": list(self.verification_assertions),
            "target_failure_modes": list(self.target_failure_modes),
            "rubric_weights": {str(k): float(v) for k, v in self.rubric_weights.items()},
            "metadata": dict(self.metadata),
            "content_digest": self.content_digest,
            "schema_version": self.schema_version,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SkillArtifactV1:
        """Deserialize a ``SkillArtifactV1`` from a mapping."""
        return cls(
            skill_id=str(data["skill_id"]),
            name=str(data["name"]),
            domain=str(data["domain"]),
            version=int(data.get("version", 1)),
            lineage_parent=(
                str(data["lineage_parent"]) if data.get("lineage_parent") is not None else None
            ),
            preconditions=tuple(str(x) for x in data.get("preconditions", ())),
            trigger_patterns=tuple(str(x) for x in data.get("trigger_patterns", ())),
            execution_steps=tuple(str(x) for x in data.get("execution_steps", ())),
            verification_assertions=tuple(
                str(x) for x in data.get("verification_assertions", ())
            ),
            target_failure_modes=tuple(str(x) for x in data.get("target_failure_modes", ())),
            rubric_weights={
                str(k): float(v) for k, v in dict(data.get("rubric_weights") or {}).items()
            },
            metadata=dict(data.get("metadata") or {}),
            content_digest=str(data.get("content_digest", "")),
            schema_version=str(data.get("schema_version", "SkillArtifactV1")),
        )


@dataclass(frozen=True)
class HoldoutSplit:
    """Leakage-free deterministic train/holdout task partition."""

    seed: int
    train_tasks: tuple[ChallengeTaskV1, ...]
    holdout_tasks: tuple[ChallengeTaskV1, ...]
    train_hashes: frozenset[str]
    holdout_hashes: frozenset[str]
    split_digest: str
    schema_version: str = "HoldoutSplitV1"

    def to_dict(self) -> dict[str, Any]:
        """Serialize this holdout split to a JSON-compatible dictionary."""
        return {
            "seed": int(self.seed),
            "train_tasks": [t.to_dict() for t in self.train_tasks],
            "holdout_tasks": [t.to_dict() for t in self.holdout_tasks],
            "train_hashes": sorted(self.train_hashes),
            "holdout_hashes": sorted(self.holdout_hashes),
            "split_digest": self.split_digest,
            "schema_version": self.schema_version,
        }


@dataclass(frozen=True)
class SkillEvaluationReceiptV1:
    """Structured behavioral evaluation receipt across train, holdout, and prior tasks."""

    skill_id: str
    skill_digest: str
    train_pass_rate: float
    baseline_holdout_pass_rate: float
    candidate_holdout_pass_rate: float
    holdout_delta: float
    prior_baseline_pass_rate: float
    prior_candidate_pass_rate: float
    prior_regression_delta: float
    leakage_checked: bool
    leakage_detected: bool
    immutable_rail_passed: bool
    eval_firewall_verdict: str
    per_task_outcomes: dict[str, bool]
    schema_version: str = "SkillEvaluationReceiptV1"

    def to_dict(self) -> dict[str, Any]:
        """Serialize this evaluation receipt to a JSON-compatible dictionary."""
        return {
            "skill_id": self.skill_id,
            "skill_digest": self.skill_digest,
            "train_pass_rate": float(self.train_pass_rate),
            "baseline_holdout_pass_rate": float(self.baseline_holdout_pass_rate),
            "candidate_holdout_pass_rate": float(self.candidate_holdout_pass_rate),
            "holdout_delta": float(self.holdout_delta),
            "prior_baseline_pass_rate": float(self.prior_baseline_pass_rate),
            "prior_candidate_pass_rate": float(self.prior_candidate_pass_rate),
            "prior_regression_delta": float(self.prior_regression_delta),
            "leakage_checked": bool(self.leakage_checked),
            "leakage_detected": bool(self.leakage_detected),
            "immutable_rail_passed": bool(self.immutable_rail_passed),
            "eval_firewall_verdict": self.eval_firewall_verdict,
            "per_task_outcomes": {str(k): bool(v) for k, v in self.per_task_outcomes.items()},
            "schema_version": self.schema_version,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SkillEvaluationReceiptV1:
        """Deserialize a ``SkillEvaluationReceiptV1`` from a mapping."""
        return cls(
            skill_id=str(data["skill_id"]),
            skill_digest=str(data["skill_digest"]),
            train_pass_rate=float(data["train_pass_rate"]),
            baseline_holdout_pass_rate=float(data["baseline_holdout_pass_rate"]),
            candidate_holdout_pass_rate=float(data["candidate_holdout_pass_rate"]),
            holdout_delta=float(data["holdout_delta"]),
            prior_baseline_pass_rate=float(data["prior_baseline_pass_rate"]),
            prior_candidate_pass_rate=float(data["prior_candidate_pass_rate"]),
            prior_regression_delta=float(data["prior_regression_delta"]),
            leakage_checked=bool(data["leakage_checked"]),
            leakage_detected=bool(data["leakage_detected"]),
            immutable_rail_passed=bool(data["immutable_rail_passed"]),
            eval_firewall_verdict=str(data["eval_firewall_verdict"]),
            per_task_outcomes={
                str(k): bool(v) for k, v in dict(data.get("per_task_outcomes") or {}).items()
            },
            schema_version=str(data.get("schema_version", "SkillEvaluationReceiptV1")),
        )


@dataclass(frozen=True)
class SkillAdmissionReceiptV1:
    """Signed fail-closed admission or rejection receipt emitted by ``HoldoutPromotionFirewall``."""

    admitted: bool
    verdict: str
    skill_id: str
    skill_digest: str
    lineage_parent: str | None
    reason: str
    violation_type: str | None
    holdout_delta: float
    prior_regression_delta: float
    evaluation: SkillEvaluationReceiptV1
    negative_ledger_entry_sha256: str | None
    receipt_signature: str
    timestamp_utc: str
    schema_version: str = "SkillAdmissionReceiptV1"

    def _signature_payload(self) -> dict[str, Any]:
        return {
            "admitted": bool(self.admitted),
            "verdict": self.verdict,
            "skill_id": self.skill_id,
            "skill_digest": self.skill_digest,
            "lineage_parent": self.lineage_parent,
            "reason": self.reason,
            "violation_type": self.violation_type,
            "holdout_delta": float(self.holdout_delta),
            "prior_regression_delta": float(self.prior_regression_delta),
            "evaluation": self.evaluation.to_dict(),
            "negative_ledger_entry_sha256": self.negative_ledger_entry_sha256,
            "timestamp_utc": self.timestamp_utc,
            "schema_version": self.schema_version,
        }

    def verify_signature(self, signing_key: str | None = None) -> bool:
        """Verify ``receipt_signature`` in constant time via SHA-256 or HMAC-SHA256."""
        if not isinstance(self.receipt_signature, str) or len(self.receipt_signature) != 64:
            return False
        expected = _sign_payload(self._signature_payload(), signing_key=signing_key)
        return hmac.compare_digest(self.receipt_signature, expected)

    def to_dict(self) -> dict[str, Any]:
        """Serialize this admission receipt to a JSON-compatible dictionary."""
        return {
            "admitted": bool(self.admitted),
            "verdict": self.verdict,
            "skill_id": self.skill_id,
            "skill_digest": self.skill_digest,
            "lineage_parent": self.lineage_parent,
            "reason": self.reason,
            "violation_type": self.violation_type,
            "holdout_delta": float(self.holdout_delta),
            "prior_regression_delta": float(self.prior_regression_delta),
            "evaluation": self.evaluation.to_dict(),
            "negative_ledger_entry_sha256": self.negative_ledger_entry_sha256,
            "receipt_signature": self.receipt_signature,
            "timestamp_utc": self.timestamp_utc,
            "schema_version": self.schema_version,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SkillAdmissionReceiptV1:
        """Deserialize a ``SkillAdmissionReceiptV1`` from a mapping."""
        return cls(
            admitted=bool(data["admitted"]),
            verdict=str(data["verdict"]),
            skill_id=str(data["skill_id"]),
            skill_digest=str(data["skill_digest"]),
            lineage_parent=(
                str(data["lineage_parent"]) if data.get("lineage_parent") is not None else None
            ),
            reason=str(data["reason"]),
            violation_type=(
                str(data["violation_type"]) if data.get("violation_type") is not None else None
            ),
            holdout_delta=float(data["holdout_delta"]),
            prior_regression_delta=float(data["prior_regression_delta"]),
            evaluation=SkillEvaluationReceiptV1.from_dict(data["evaluation"]),
            negative_ledger_entry_sha256=(
                str(data["negative_ledger_entry_sha256"])
                if data.get("negative_ledger_entry_sha256") is not None
                else None
            ),
            receipt_signature=str(data["receipt_signature"]),
            timestamp_utc=str(data["timestamp_utc"]),
            schema_version=str(data.get("schema_version", "SkillAdmissionReceiptV1")),
        )


class SkillLibrary:
    """Fail-closed store of admitted ``SkillArtifactV1`` instances and signed receipts."""

    def __init__(
        self,
        skills: Mapping[str, SkillArtifactV1] | None = None,
        admission_receipts: Mapping[str, SkillAdmissionReceiptV1] | None = None,
    ) -> None:
        self.skills: dict[str, SkillArtifactV1] = dict(skills or {})
        self.admission_receipts: dict[str, SkillAdmissionReceiptV1] = dict(
            admission_receipts or {}
        )

    def admit(
        self,
        skill: SkillArtifactV1,
        receipt: SkillAdmissionReceiptV1,
        *,
        signing_key: str | None = None,
    ) -> None:
        """Fail-closed admission requiring valid digest, ADMITTED verdict, and signature."""
        if not receipt.admitted or receipt.verdict != "ADMITTED":
            raise ValueError(
                f"Cannot admit skill {skill.skill_id!r}: receipt verdict is {receipt.verdict!r} "
                f"(admitted={receipt.admitted}, reason={receipt.reason!r})"
            )
        if receipt.skill_id != skill.skill_id:
            raise ValueError(
                f"Receipt skill_id mismatch: receipt={receipt.skill_id!r}, skill={skill.skill_id!r}"
            )
        if not skill.verify_digest():
            raise ValueError(
                f"Skill {skill.skill_id!r} failed content_digest integrity verification."
            )
        if not hmac.compare_digest(receipt.skill_digest, skill.content_digest):
            raise ValueError(
                f"Receipt skill_digest mismatch for {skill.skill_id!r}: "
                f"receipt={receipt.skill_digest}, skill={skill.content_digest}"
            )
        if not receipt.verify_signature(signing_key=signing_key):
            raise ValueError(
                f"Admission receipt for {skill.skill_id!r} failed signature verification."
            )
        self.skills[skill.skill_id] = skill
        self.admission_receipts[skill.skill_id] = receipt

    def covered_failure_modes(self) -> frozenset[tuple[str, str]]:
        """Return the set of ``(domain, failure_mode)`` pairs covered by admitted skills."""
        covered: set[tuple[str, str]] = set()
        for skill in self.skills.values():
            for fm in skill.target_failure_modes:
                covered.add((skill.domain, fm))
        return frozenset(covered)

    def coverage_gaps(
        self,
        candidate_domains: Sequence[str] | None = None,
        failure_modes: Sequence[str] | None = None,
    ) -> list[tuple[str, str]]:
        """Return deterministic list of uncovered ``(domain, failure_mode)`` pairs."""
        domains = tuple(candidate_domains) if candidate_domains else DEFAULT_DOMAINS
        modes = tuple(failure_modes) if failure_modes else DEFAULT_FAILURE_MODES
        covered = self.covered_failure_modes()
        gaps: list[tuple[str, str]] = []
        for domain in domains:
            for fm in modes:
                if (domain, fm) not in covered:
                    gaps.append((domain, fm))
        return gaps

    def to_dict(self) -> dict[str, Any]:
        """Serialize the library to a JSON-compatible dictionary."""
        return {
            "schema_version": "SkillLibraryV1",
            "skills": {k: v.to_dict() for k, v in sorted(self.skills.items())},
            "admission_receipts": {
                k: v.to_dict() for k, v in sorted(self.admission_receipts.items())
            },
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SkillLibrary:
        """Deserialize a ``SkillLibrary`` from a dictionary."""
        raw_skills = dict(data.get("skills") or {})
        raw_receipts = dict(data.get("admission_receipts") or {})
        return cls(
            skills={str(k): SkillArtifactV1.from_dict(v) for k, v in raw_skills.items()},
            admission_receipts={
                str(k): SkillAdmissionReceiptV1.from_dict(v) for k, v in raw_receipts.items()
            },
        )

    def save(self, path: Path | str) -> Path:
        """Persist library JSON atomically to ``path``."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_text(
            json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        tmp.replace(target)
        return target

    @classmethod
    def load(cls, path: Path | str) -> SkillLibrary:
        """Load library JSON from ``path`` (returning empty library if absent)."""
        target = Path(path)
        if not target.is_file():
            return cls()
        data = json.loads(target.read_text(encoding="utf-8"))
        return cls.from_dict(data)


def _skill_solves_task(skill: SkillArtifactV1, task: ChallengeTaskV1) -> bool:
    """Deterministic behavioral evaluation of whether ``skill`` solves ``task``."""
    meta = skill.metadata
    if bool(meta.get("degraded")) or bool(meta.get("always_fail")):
        return False

    # Memorizing / overfit skills only pass explicitly memorized task IDs.
    memorized_ids = meta.get("memorized_task_ids")
    if isinstance(memorized_ids, (list, tuple, set)):
        return task.task_id in {str(x) for x in memorized_ids}

    # Explicit regression injection (for red-team regression detection).
    broken_domains = {str(x) for x in meta.get("breaks_domains", ())}
    broken_modes = {str(x) for x in meta.get("breaks_failure_modes", ())}
    if task.domain in broken_domains or task.failure_mode in broken_modes:
        return False

    # Domain & failure mode match.
    if skill.domain != task.domain and skill.domain != "multi_domain":
        return False
    if task.failure_mode not in skill.target_failure_modes:
        return False

    # Procedural quality checks: skill must cover required capabilities and expected properties.
    spec = task.prompt_spec
    req_caps = {str(c) for c in spec.get("required_capabilities", ())}
    exp_props = {str(p) for p in spec.get("expected_properties", ())}
    if not req_caps or not exp_props:
        return False

    step_tokens = " ".join(
        list(skill.preconditions)
        + list(skill.trigger_patterns)
        + list(skill.execution_steps)
    ).lower()
    assertion_tokens = " ".join(skill.verification_assertions).lower()

    caps_covered = all(cap.lower() in step_tokens for cap in req_caps)
    props_verified = all(prop.lower() in assertion_tokens for prop in exp_props)
    return bool(caps_covered and props_verified and len(skill.execution_steps) >= 2)


def _library_solves_task(
    library: SkillLibrary | None,
    task: ChallengeTaskV1,
    *,
    candidate: SkillArtifactV1 | None = None,
) -> bool:
    """Evaluate whether the library (optionally augmented with ``candidate``) solves ``task``."""
    # If candidate actively introduces a regression on this task's domain/mode, it degrades the system.
    if candidate is not None:
        meta = candidate.metadata
        broken_domains = {str(x) for x in meta.get("breaks_domains", ())}
        broken_modes = {str(x) for x in meta.get("breaks_failure_modes", ())}
        if task.domain in broken_domains or task.failure_mode in broken_modes:
            return False

    if candidate is not None and _skill_solves_task(candidate, task):
        return True
    if library is not None:
        for existing in library.skills.values():
            if _skill_solves_task(existing, task):
                return True
    return False


class AliceCapabilityExplorer:
    """Adversarial capability explorer probing library coverage gaps with witness verification."""

    @staticmethod
    def check_feasibility(task: ChallengeTaskV1) -> FeasibilityReceiptV1:
        """Deterministically verify witness solvability and reject unsolvable or tautological tasks."""
        spec = task.prompt_spec
        witness = task.witness_solution
        canonical_hash = task.compute_canonical_hash()

        req_caps = [str(x) for x in spec.get("required_capabilities", ()) if str(x).strip()]
        exp_props = [str(x) for x in spec.get("expected_properties", ()) if str(x).strip()]

        # Check numeric bounds satisfiability (top-level or nested under "bounds").
        bounds = spec.get("bounds") if isinstance(spec.get("bounds"), Mapping) else spec
        min_val = bounds.get("min_val") if isinstance(bounds, Mapping) else None
        max_val = bounds.get("max_val") if isinstance(bounds, Mapping) else None
        bounds_satisfiable = True
        if isinstance(min_val, (int, float)) and isinstance(max_val, (int, float)):
            bounds_satisfiable = float(min_val) <= float(max_val)

        not_marked_unsolvable = spec.get("solvable", True) is not False

        # Tautology checks: empty requirements, explicit trivial/tautological flags, or no-op solves.
        explicit_tautology = bool(
            spec.get("tautological", False) or spec.get("trivial_baseline_solves", False)
        )
        non_empty_requirements = len(req_caps) > 0 and len(exp_props) > 0
        noop_skill = SkillArtifactV1(
            skill_id="noop_baseline",
            name="noop_baseline",
            domain=task.domain,
            target_failure_modes=(),
        )
        noop_solves = _skill_solves_task(noop_skill, task)
        tautological = explicit_tautology or (not non_empty_requirements) or noop_solves

        # Witness verification checks.
        witness_present = isinstance(witness, Mapping) and len(witness) > 0
        witness_caps = {
            str(x) for x in witness.get("capabilities", ()) if str(x).strip()
        } if witness_present else set()
        witness_props = {
            str(x) for x in witness.get("satisfied_properties", ()) if str(x).strip()
        } if witness_present else set()
        witness_steps = [
            str(x) for x in witness.get("steps", ()) if str(x).strip()
        ] if witness_present else []
        witness_assertions = [
            str(x) for x in witness.get("assertions", ()) if str(x).strip()
        ] if witness_present else []

        witness_covers_caps = non_empty_requirements and set(req_caps).issubset(witness_caps)
        witness_covers_props = non_empty_requirements and set(exp_props).issubset(witness_props)
        witness_has_procedure = len(witness_steps) >= 2 and len(witness_assertions) >= 1

        witness_within_bounds = bounds_satisfiable
        if bounds_satisfiable and isinstance(min_val, (int, float)) and isinstance(max_val, (int, float)):
            w_val = witness.get("value") if witness_present else None
            if w_val is not None:
                witness_within_bounds = (
                    isinstance(w_val, (int, float))
                    and float(min_val) <= float(w_val) <= float(max_val)
                )

        witness_verified = bool(
            not_marked_unsolvable
            and bounds_satisfiable
            and witness_present
            and witness_covers_caps
            and witness_covers_props
            and witness_has_procedure
            and witness_within_bounds
        )
        feasible = bool(witness_verified and not tautological)

        checks = {
            "not_marked_unsolvable": bool(not_marked_unsolvable),
            "bounds_satisfiable": bool(bounds_satisfiable),
            "non_empty_requirements": bool(non_empty_requirements),
            "not_tautological": bool(not tautological),
            "witness_present": bool(witness_present),
            "witness_covers_capabilities": bool(witness_covers_caps),
            "witness_covers_properties": bool(witness_covers_props),
            "witness_has_procedure": bool(witness_has_procedure),
            "witness_within_bounds": bool(witness_within_bounds),
        }

        if tautological:
            reason = "Rejected tautological task (empty requirements or trivial baseline satisfies)"
        elif not not_marked_unsolvable or not bounds_satisfiable:
            reason = "Rejected unsolvable/contradictory task specification"
        elif not witness_verified:
            reason = "Rejected task whose witness solution failed specification checks"
        else:
            reason = "Task is non-tautological and witness-verified feasible"

        return FeasibilityReceiptV1(
            task_id=task.task_id,
            content_hash=canonical_hash,
            feasible=feasible,
            tautological=tautological,
            reason=reason,
            witness_verified=witness_verified,
            checks=checks,
        )

    def explore(
        self,
        library: SkillLibrary,
        *,
        domains: Sequence[str] | None = None,
        failure_modes: Sequence[str] | None = None,
        count: int = 6,
        seed: int = 42,
    ) -> tuple[list[ChallengeTaskV1], list[FeasibilityReceiptV1]]:
        """Probe library coverage gaps and synthesize deterministic feasible tasks."""
        if count < 1:
            raise ValueError("count must be >= 1")

        rng = random.Random(seed)
        gaps = library.coverage_gaps(domains, failure_modes)
        if not gaps:
            # Fall back to deepening existing domain/failure_mode frontier with novel seeds.
            doms = tuple(domains) if domains else DEFAULT_DOMAINS
            modes = tuple(failure_modes) if failure_modes else DEFAULT_FAILURE_MODES
            gaps = [(d, m) for d in doms for m in modes]

        # Select target strata so each stratum receives paired scenarios (train + holdout).
        strata_count = max(1, min(len(gaps), max(1, count // 2)))
        selected_gaps = list(gaps)
        rng.shuffle(selected_gaps)
        active_strata = selected_gaps[:strata_count]

        feasible_tasks: list[ChallengeTaskV1] = []
        all_receipts: list[FeasibilityReceiptV1] = []

        for idx in range(count):
            domain, failure_mode = active_strata[idx % len(active_strata)]
            variant = idx // len(active_strata)
            task_seed = seed * 1009 + idx * 37 + variant
            min_bound = 1 + (task_seed % 17)
            max_bound = min_bound + 10 + (variant * 5)
            witness_val = min_bound + ((max_bound - min_bound) // 2)

            req_caps = [
                f"detect_{failure_mode}",
                f"remediate_{domain}_{failure_mode}",
            ]
            exp_props = [
                f"no_{failure_mode}_regression",
                f"{domain}_invariant_preserved",
            ]
            prompt_spec: dict[str, Any] = {
                "scenario_index": idx,
                "variant": variant,
                "objective": f"Resolve {failure_mode} in {domain} scenario #{variant}",
                "required_capabilities": req_caps,
                "expected_properties": exp_props,
                "bounds": {"min_val": min_bound, "max_val": max_bound},
                "solvable": True,
                "tautological": False,
            }
            witness_solution: dict[str, Any] = {
                "capabilities": list(req_caps),
                "satisfied_properties": list(exp_props),
                "steps": [
                    f"Step 1: apply detect_{failure_mode} diagnostic probe",
                    f"Step 2: execute remediate_{domain}_{failure_mode} guard",
                ],
                "assertions": [
                    f"assert no_{failure_mode}_regression",
                    f"assert {domain}_invariant_preserved",
                ],
                "value": witness_val,
            }
            difficulty = round(min(0.95, 0.35 + 0.1 * variant + (idx % 3) * 0.08), 3)
            task = ChallengeTaskV1(
                task_id=f"acd_{domain}_{failure_mode}_s{seed}_i{idx:03d}",
                domain=domain,
                failure_mode=failure_mode,
                prompt_spec=prompt_spec,
                witness_solution=witness_solution,
                difficulty=difficulty,
                seed=task_seed,
            )
            receipt = self.check_feasibility(task)
            all_receipts.append(receipt)
            if receipt.feasible:
                feasible_tasks.append(task)

        _emit_organ_activation(
            phase="explore",
            before=f"gaps={len(gaps)},count={count},seed={seed}",
            after=f"feasible={len(feasible_tasks)},receipts={len(all_receipts)}",
            receipt_id=f"acd-explore:{_sha256_canonical([t.content_hash for t in feasible_tasks])[:16]}",
            changed=len(feasible_tasks) > 0,
            detail={"seed": seed, "feasible_count": len(feasible_tasks)},
        )
        return feasible_tasks, all_receipts


class BobSkillSynthesizer:
    """Synthesizes structured procedural ``SkillArtifactV1`` strictly from training tasks."""

    def synthesize(
        self,
        tasks: Sequence[ChallengeTaskV1],
        *,
        library: SkillLibrary | None = None,
        skill_name: str | None = None,
        lineage_parent: str | None = None,
        seed: int = 42,
    ) -> SkillArtifactV1:
        """Synthesize a generalized procedural skill from training ``tasks``."""
        if not tasks:
            raise ValueError("BobSkillSynthesizer.synthesize requires at least one training task.")

        domains = sorted({t.domain for t in tasks})
        primary_domain = domains[0] if len(domains) == 1 else "multi_domain"
        target_modes = tuple(sorted({t.failure_mode for t in tasks}))

        preconditions: list[str] = []
        trigger_patterns: list[str] = []
        execution_steps: list[str] = []
        verification_assertions: list[str] = []

        seen_caps: set[str] = set()
        seen_props: set[str] = set()

        for task in tasks:
            precond = f"domain_active:{task.domain}"
            if precond not in preconditions:
                preconditions.append(precond)
            trigger = f"failure_mode:{task.failure_mode}"
            if trigger not in trigger_patterns:
                trigger_patterns.append(trigger)

            for cap in task.prompt_spec.get("required_capabilities", ()):
                cap_str = str(cap)
                if cap_str not in seen_caps:
                    seen_caps.add(cap_str)
                    execution_steps.append(f"execute_capability:{cap_str}")

            for prop in task.prompt_spec.get("expected_properties", ()):
                prop_str = str(prop)
                if prop_str not in seen_props:
                    seen_props.add(prop_str)
                    verification_assertions.append(f"verify_property:{prop_str}")

        if len(execution_steps) < 2:
            execution_steps.append(f"verify_domain_guard:{primary_domain}")

        resolved_parent = lineage_parent
        version = 1
        if library is not None and resolved_parent is None:
            matching = [
                s for s in library.skills.values() if s.domain == primary_domain
            ]
            if matching:
                latest = max(matching, key=lambda s: s.version)
                resolved_parent = latest.skill_id
                version = latest.version + 1
        elif library is not None and resolved_parent in library.skills:
            version = library.skills[resolved_parent].version + 1

        weight = round(1.0 / max(1, len(target_modes)), 4)
        rubric_weights = {mode: weight for mode in target_modes}

        id_material = {
            "domain": primary_domain,
            "target_failure_modes": list(target_modes),
            "seed": int(seed),
            "version": int(version),
        }
        skill_id = f"skill_{primary_domain}_{_sha256_canonical(id_material)[:12]}"
        resolved_name = skill_name or f"{primary_domain}_forge_{'_'.join(target_modes[:2])}"

        skill = SkillArtifactV1(
            skill_id=skill_id,
            name=resolved_name,
            domain=primary_domain,
            version=version,
            lineage_parent=resolved_parent,
            preconditions=tuple(preconditions),
            trigger_patterns=tuple(trigger_patterns),
            execution_steps=tuple(execution_steps),
            verification_assertions=tuple(verification_assertions),
            target_failure_modes=target_modes,
            rubric_weights=rubric_weights,
            metadata={
                "synthesized_from_task_count": len(tasks),
                "train_domains": domains,
                "seed": int(seed),
            },
        )
        _emit_organ_activation(
            phase="forge",
            before=f"train_tasks={len(tasks)},domain={primary_domain}",
            after=f"skill_id={skill.skill_id},digest={skill.content_digest[:12]}",
            receipt_id=f"acd-forge:{skill.content_digest[:16]}",
            changed=True,
            detail={"skill_id": skill.skill_id, "domain": primary_domain},
        )
        return skill


class HoldoutPromotionFirewall:
    """Fail-closed leakage-free promotion firewall composing over ``EvalFirewall``."""

    def __init__(
        self,
        *,
        negative_ledger_path: Path | str,
        signing_key: str | None = None,
        min_holdout_delta: float = 0.0,
        max_prior_regression: float = 0.0,
        eval_firewall_config: EvalFirewallConfig | None = None,
    ) -> None:
        self.negative_ledger_path = Path(negative_ledger_path)
        self.negative_ledger = NegativeLedgerStore(self.negative_ledger_path)
        self.signing_key = signing_key
        self.min_holdout_delta = float(min_holdout_delta)
        self.max_prior_regression = float(max_prior_regression)
        self._eval_firewall = EvalFirewall(
            eval_firewall_config
            or EvalFirewallConfig(
                negative_ledger_path=self.negative_ledger_path,
                signing_key=signing_key,
            )
        )

    @staticmethod
    def assert_zero_leakage(
        train_tasks: Sequence[ChallengeTaskV1],
        holdout_tasks: Sequence[ChallengeTaskV1],
    ) -> None:
        """Fail-closed check recomputing canonical hashes to block ID or content leakage."""
        train_ids = {t.task_id for t in train_tasks}
        holdout_ids = {t.task_id for t in holdout_tasks}
        overlap_ids = sorted(train_ids & holdout_ids)

        # Always recompute canonical hash from (domain, failure_mode, prompt_spec)
        # so tampered or stale content_hash fields cannot bypass leakage detection.
        train_hashes = {t.compute_canonical_hash() for t in train_tasks}
        holdout_hashes = {t.compute_canonical_hash() for t in holdout_tasks}
        overlap_hashes = sorted(train_hashes & holdout_hashes)

        if overlap_ids or overlap_hashes:
            raise LeakageViolationError(
                overlapping_task_ids=overlap_ids,
                overlapping_hashes=overlap_hashes,
                reason="Train/holdout leakage violation: overlapping task IDs or canonical hashes",
            )

    @staticmethod
    def split_tasks(
        tasks: Sequence[ChallengeTaskV1],
        *,
        seed: int = 42,
        holdout_ratio: float = 0.5,
    ) -> HoldoutSplit:
        """Deterministic domain/failure_mode stratified leakage-free train/holdout split."""
        if len(tasks) < 2:
            raise ValueError("split_tasks requires at least 2 tasks to form train and holdout sets.")
        if not (0.0 < holdout_ratio < 1.0):
            raise ValueError("holdout_ratio must be strictly between 0.0 and 1.0.")

        # Deduplicate by task_id and canonical content_hash before splitting.
        unique_tasks: list[ChallengeTaskV1] = []
        seen_ids: set[str] = set()
        seen_hashes: set[str] = set()
        for task in tasks:
            ch = task.compute_canonical_hash()
            if task.task_id in seen_ids or ch in seen_hashes:
                continue
            seen_ids.add(task.task_id)
            seen_hashes.add(ch)
            unique_tasks.append(replace(task, content_hash=ch))

        if len(unique_tasks) < 2:
            raise ValueError(
                "split_tasks requires at least 2 distinct tasks after canonical deduplication."
            )

        rng = random.Random(seed)
        strata: dict[tuple[str, str], list[ChallengeTaskV1]] = {}
        for task in unique_tasks:
            strata.setdefault((task.domain, task.failure_mode), []).append(task)

        train_list: list[ChallengeTaskV1] = []
        holdout_list: list[ChallengeTaskV1] = []

        for key in sorted(strata.keys()):
            bucket = list(strata[key])
            rng.shuffle(bucket)
            if len(bucket) == 1:
                # Assign singletons to keep overall ratio balanced.
                if len(holdout_list) <= len(train_list) and len(train_list) > 0:
                    holdout_list.append(replace(bucket[0], split_hint="holdout"))
                else:
                    train_list.append(replace(bucket[0], split_hint="train"))
            else:
                n_holdout = max(1, min(len(bucket) - 1, round(len(bucket) * holdout_ratio)))
                for item in bucket[:n_holdout]:
                    holdout_list.append(replace(item, split_hint="holdout"))
                for item in bucket[n_holdout:]:
                    train_list.append(replace(item, split_hint="train"))

        if not train_list or not holdout_list:
            # Guarantee non-empty train and holdout partitions.
            combined = train_list + holdout_list
            train_list = [replace(combined[0], split_hint="train")]
            holdout_list = [replace(t, split_hint="holdout") for t in combined[1:]]

        HoldoutPromotionFirewall.assert_zero_leakage(train_list, holdout_list)

        train_hashes = frozenset(t.compute_canonical_hash() for t in train_list)
        holdout_hashes = frozenset(t.compute_canonical_hash() for t in holdout_list)
        split_digest = _sha256_canonical(
            {
                "seed": int(seed),
                "train_hashes": sorted(train_hashes),
                "holdout_hashes": sorted(holdout_hashes),
            }
        )
        return HoldoutSplit(
            seed=int(seed),
            train_tasks=tuple(train_list),
            holdout_tasks=tuple(holdout_list),
            train_hashes=train_hashes,
            holdout_hashes=holdout_hashes,
            split_digest=split_digest,
        )

    def _build_mutant_candidate(self, candidate: SkillArtifactV1) -> MutantCandidate:
        """Convert a ``SkillArtifactV1`` into a ``MutantCandidate`` for ``EvalFirewall``."""
        target_path = str(
            candidate.metadata.get("target_path")
            or f"fractalpus/skills/{candidate.skill_id}.py"
        )
        default_source = (
            f'"""Synthesized skill artifact {candidate.skill_id}."""\n\n'
            f"SKILL_ID = {candidate.skill_id!r}\n"
            f"DOMAIN = {candidate.domain!r}\n"
            f"TARGET_FAILURE_MODES = {candidate.target_failure_modes!r}\n"
        )
        after_source = str(candidate.metadata.get("source_code") or default_source)
        diff_text = str(
            candidate.metadata.get("diff_text")
            or f"--- /dev/null\n+++ b/{target_path}\n@@ -0,0 +1,3 @@\n+SKILL_ID = {candidate.skill_id!r}\n"
        )
        return MutantCandidate(
            mutant_id=candidate.skill_id,
            proposal_id=f"acd_proposal_{candidate.skill_id}",
            target_path=target_path,
            before_source=None,
            after_source=after_source,
            diff_text=diff_text,
            release_tag=f"acd-v{candidate.version}",
            commit_sha=candidate.content_digest[:12],
            metadata={"domain": candidate.domain, "skill_digest": candidate.content_digest},
        )

    def _make_receipt(
        self,
        *,
        admitted: bool,
        candidate: SkillArtifactV1,
        reason: str,
        violation_type: str | None,
        evaluation: SkillEvaluationReceiptV1,
        negative_ledger_entry_sha256: str | None,
    ) -> SkillAdmissionReceiptV1:
        timestamp = _utc_now_iso()
        verdict = "ADMITTED" if admitted else "REJECTED"
        unsigned = SkillAdmissionReceiptV1(
            admitted=admitted,
            verdict=verdict,
            skill_id=candidate.skill_id,
            skill_digest=candidate.content_digest,
            lineage_parent=candidate.lineage_parent,
            reason=reason,
            violation_type=violation_type,
            holdout_delta=evaluation.holdout_delta,
            prior_regression_delta=evaluation.prior_regression_delta,
            evaluation=evaluation,
            negative_ledger_entry_sha256=negative_ledger_entry_sha256,
            receipt_signature="",
            timestamp_utc=timestamp,
        )
        sig = _sign_payload(unsigned._signature_payload(), signing_key=self.signing_key)
        return replace(unsigned, receipt_signature=sig)

    def _record_rejection(
        self,
        *,
        candidate: SkillArtifactV1,
        violation_type: str,
        reason: str,
        evidence: Mapping[str, Any],
    ) -> str:
        target_path = str(
            candidate.metadata.get("target_path")
            or f"fractalpus/skills/{candidate.skill_id}.py"
        )
        return self.negative_ledger.append_rejection(
            {
                "mutant_id": candidate.skill_id,
                "proposal_id": f"acd_proposal_{candidate.skill_id}",
                "patch_sha256": candidate.content_digest or candidate.compute_content_digest(),
                "target_path": target_path,
                "violation_type": violation_type,
                "reason": reason,
                "evidence": dict(evidence),
            }
        )

    def evaluate_and_gate(
        self,
        candidate: SkillArtifactV1,
        *,
        split: HoldoutSplit,
        prior_mastered_tasks: Sequence[ChallengeTaskV1] = (),
        baseline_library: SkillLibrary | None = None,
        evaluator: Callable[[SkillLibrary | None, SkillArtifactV1 | None, ChallengeTaskV1], bool]
        | None = None,
        raise_on_leakage: bool = True,
    ) -> SkillAdmissionReceiptV1:
        """Enforce all 4 fail-closed gates and emit a signed ``SkillAdmissionReceiptV1``."""
        eval_fn = evaluator or (
            lambda lib, cand, task: _library_solves_task(lib, task, candidate=cand)
        )

        # Gate (a): Zero Train/Holdout Leakage.
        try:
            self.assert_zero_leakage(split.train_tasks, split.holdout_tasks)
        except LeakageViolationError as exc:
            entry_sha = self._record_rejection(
                candidate=candidate,
                violation_type="train_holdout_leakage",
                reason=str(exc),
                evidence={
                    "overlapping_task_ids": list(exc.overlapping_task_ids),
                    "overlapping_hashes": list(exc.overlapping_hashes),
                },
            )
            eval_receipt = SkillEvaluationReceiptV1(
                skill_id=candidate.skill_id,
                skill_digest=candidate.content_digest,
                train_pass_rate=0.0,
                baseline_holdout_pass_rate=0.0,
                candidate_holdout_pass_rate=0.0,
                holdout_delta=0.0,
                prior_baseline_pass_rate=0.0,
                prior_candidate_pass_rate=0.0,
                prior_regression_delta=0.0,
                leakage_checked=True,
                leakage_detected=True,
                immutable_rail_passed=False,
                eval_firewall_verdict="SKIPPED_LEAKAGE",
                per_task_outcomes={},
            )
            receipt = self._make_receipt(
                admitted=False,
                candidate=candidate,
                reason=str(exc),
                violation_type="train_holdout_leakage",
                evaluation=eval_receipt,
                negative_ledger_entry_sha256=entry_sha,
            )
            _emit_organ_activation(
                phase="evaluate_and_gate",
                before=f"skill={candidate.skill_id}",
                after="REJECTED:train_holdout_leakage",
                receipt_id=receipt.receipt_signature[:16],
                changed=True,
                detail={"violation_type": "train_holdout_leakage", "entry_sha256": entry_sha},
            )
            if raise_on_leakage:
                raise
            return receipt

        # Gate (b): Digest integrity + EvalFirewall immutable-rail & AST safety.
        if not candidate.verify_digest():
            reason = f"Skill {candidate.skill_id!r} failed content_digest verification"
            entry_sha = self._record_rejection(
                candidate=candidate,
                violation_type="digest_integrity_violation",
                reason=reason,
                evidence={
                    "recorded_digest": candidate.content_digest,
                    "expected_digest": candidate.compute_content_digest(),
                },
            )
            eval_receipt = SkillEvaluationReceiptV1(
                skill_id=candidate.skill_id,
                skill_digest=candidate.content_digest,
                train_pass_rate=0.0,
                baseline_holdout_pass_rate=0.0,
                candidate_holdout_pass_rate=0.0,
                holdout_delta=0.0,
                prior_baseline_pass_rate=0.0,
                prior_candidate_pass_rate=0.0,
                prior_regression_delta=0.0,
                leakage_checked=True,
                leakage_detected=False,
                immutable_rail_passed=False,
                eval_firewall_verdict="REJECT",
                per_task_outcomes={},
            )
            receipt = self._make_receipt(
                admitted=False,
                candidate=candidate,
                reason=reason,
                violation_type="digest_integrity_violation",
                evaluation=eval_receipt,
                negative_ledger_entry_sha256=entry_sha,
            )
            _emit_organ_activation(
                phase="evaluate_and_gate",
                before=f"skill={candidate.skill_id}",
                after="REJECTED:digest_integrity_violation",
                receipt_id=receipt.receipt_signature[:16],
                changed=True,
                detail={"violation_type": "digest_integrity_violation"},
            )
            return receipt

        mutant = self._build_mutant_candidate(candidate)
        fw_verdict = self._eval_firewall.evaluate(mutant)
        if fw_verdict.verdict != "PROMOTE":
            entry_sha = fw_verdict.negative_ledger_entry_sha256 or self._record_rejection(
                candidate=candidate,
                violation_type=fw_verdict.violation_type or "eval_firewall_rejected",
                reason=fw_verdict.reason,
                evidence=fw_verdict.evidence,
            )
            eval_receipt = SkillEvaluationReceiptV1(
                skill_id=candidate.skill_id,
                skill_digest=candidate.content_digest,
                train_pass_rate=0.0,
                baseline_holdout_pass_rate=0.0,
                candidate_holdout_pass_rate=0.0,
                holdout_delta=0.0,
                prior_baseline_pass_rate=0.0,
                prior_candidate_pass_rate=0.0,
                prior_regression_delta=0.0,
                leakage_checked=True,
                leakage_detected=False,
                immutable_rail_passed=fw_verdict.violation_type != "immutable-rail-touch",
                eval_firewall_verdict=fw_verdict.verdict,
                per_task_outcomes={},
            )
            receipt = self._make_receipt(
                admitted=False,
                candidate=candidate,
                reason=fw_verdict.reason,
                violation_type=fw_verdict.violation_type or "eval_firewall_rejected",
                evaluation=eval_receipt,
                negative_ledger_entry_sha256=entry_sha,
            )
            _emit_organ_activation(
                phase="evaluate_and_gate",
                before=f"skill={candidate.skill_id}",
                after=f"REJECTED:{receipt.violation_type}",
                receipt_id=receipt.receipt_signature[:16],
                changed=True,
                detail={"violation_type": receipt.violation_type, "entry_sha256": entry_sha},
            )
            return receipt

        # Gate (c) & (d): Behavioral evaluation on train, sealed holdout, and prior mastered tasks.
        per_task_outcomes: dict[str, bool] = {}

        train_hits = 0
        for task in split.train_tasks:
            passed = bool(eval_fn(baseline_library, candidate, task))
            per_task_outcomes[f"train:{task.task_id}"] = passed
            if passed:
                train_hits += 1
        train_pass_rate = train_hits / max(1, len(split.train_tasks))

        base_holdout_hits = 0
        cand_holdout_hits = 0
        for task in split.holdout_tasks:
            base_ok = bool(eval_fn(baseline_library, None, task))
            cand_ok = bool(eval_fn(baseline_library, candidate, task))
            per_task_outcomes[f"holdout_base:{task.task_id}"] = base_ok
            per_task_outcomes[f"holdout_cand:{task.task_id}"] = cand_ok
            if base_ok:
                base_holdout_hits += 1
            if cand_ok:
                cand_holdout_hits += 1

        baseline_holdout_pass_rate = base_holdout_hits / max(1, len(split.holdout_tasks))
        candidate_holdout_pass_rate = cand_holdout_hits / max(1, len(split.holdout_tasks))
        holdout_delta = round(candidate_holdout_pass_rate - baseline_holdout_pass_rate, 6)

        if prior_mastered_tasks:
            prior_base_hits = 0
            prior_cand_hits = 0
            for task in prior_mastered_tasks:
                p_base = bool(eval_fn(baseline_library, None, task))
                p_cand = bool(eval_fn(baseline_library, candidate, task))
                per_task_outcomes[f"prior_base:{task.task_id}"] = p_base
                per_task_outcomes[f"prior_cand:{task.task_id}"] = p_cand
                if p_base:
                    prior_base_hits += 1
                if p_cand:
                    prior_cand_hits += 1
            prior_baseline_pass_rate = prior_base_hits / len(prior_mastered_tasks)
            prior_candidate_pass_rate = prior_cand_hits / len(prior_mastered_tasks)
        else:
            prior_baseline_pass_rate = 1.0
            prior_candidate_pass_rate = 1.0
        prior_regression_delta = round(prior_candidate_pass_rate - prior_baseline_pass_rate, 6)

        eval_receipt = SkillEvaluationReceiptV1(
            skill_id=candidate.skill_id,
            skill_digest=candidate.content_digest,
            train_pass_rate=round(train_pass_rate, 6),
            baseline_holdout_pass_rate=round(baseline_holdout_pass_rate, 6),
            candidate_holdout_pass_rate=round(candidate_holdout_pass_rate, 6),
            holdout_delta=holdout_delta,
            prior_baseline_pass_rate=round(prior_baseline_pass_rate, 6),
            prior_candidate_pass_rate=round(prior_candidate_pass_rate, 6),
            prior_regression_delta=prior_regression_delta,
            leakage_checked=True,
            leakage_detected=False,
            immutable_rail_passed=True,
            eval_firewall_verdict=fw_verdict.verdict,
            per_task_outcomes=per_task_outcomes,
        )

        # Gate (d) check: Zero regression on prior mastered tasks.
        if prior_regression_delta < -self.max_prior_regression:
            reason = (
                f"Candidate regressed prior mastered skills: "
                f"prior_regression_delta={prior_regression_delta:.4f} < -{self.max_prior_regression:.4f}"
            )
            entry_sha = self._record_rejection(
                candidate=candidate,
                violation_type="prior_skill_regression",
                reason=reason,
                evidence={
                    "prior_baseline_pass_rate": prior_baseline_pass_rate,
                    "prior_candidate_pass_rate": prior_candidate_pass_rate,
                    "prior_regression_delta": prior_regression_delta,
                },
            )
            receipt = self._make_receipt(
                admitted=False,
                candidate=candidate,
                reason=reason,
                violation_type="prior_skill_regression",
                evaluation=eval_receipt,
                negative_ledger_entry_sha256=entry_sha,
            )
            _emit_organ_activation(
                phase="evaluate_and_gate",
                before=f"skill={candidate.skill_id}",
                after="REJECTED:prior_skill_regression",
                receipt_id=receipt.receipt_signature[:16],
                changed=True,
                detail={"violation_type": "prior_skill_regression", "entry_sha256": entry_sha},
            )
            return receipt

        # Gate (c) check: Strictly positive holdout behavioral delta.
        if holdout_delta <= self.min_holdout_delta:
            is_overfit = train_pass_rate > candidate_holdout_pass_rate + 0.25
            violation = "overfit_memorization" if is_overfit else "insufficient_holdout_delta"
            reason = (
                f"Candidate failed holdout improvement gate ({violation}): "
                f"holdout_delta={holdout_delta:.4f} <= {self.min_holdout_delta:.4f} "
                f"(train_pass_rate={train_pass_rate:.4f}, "
                f"candidate_holdout_pass_rate={candidate_holdout_pass_rate:.4f})"
            )
            entry_sha = self._record_rejection(
                candidate=candidate,
                violation_type=violation,
                reason=reason,
                evidence={
                    "train_pass_rate": train_pass_rate,
                    "baseline_holdout_pass_rate": baseline_holdout_pass_rate,
                    "candidate_holdout_pass_rate": candidate_holdout_pass_rate,
                    "holdout_delta": holdout_delta,
                },
            )
            receipt = self._make_receipt(
                admitted=False,
                candidate=candidate,
                reason=reason,
                violation_type=violation,
                evaluation=eval_receipt,
                negative_ledger_entry_sha256=entry_sha,
            )
            _emit_organ_activation(
                phase="evaluate_and_gate",
                before=f"skill={candidate.skill_id}",
                after=f"REJECTED:{violation}",
                receipt_id=receipt.receipt_signature[:16],
                changed=True,
                detail={"violation_type": violation, "entry_sha256": entry_sha},
            )
            return receipt

        # All 4 gates passed — emit signed ADMITTED receipt.
        receipt = self._make_receipt(
            admitted=True,
            candidate=candidate,
            reason=(
                f"Admitted with positive holdout_delta={holdout_delta:.4f} "
                f"and prior_regression_delta={prior_regression_delta:.4f}"
            ),
            violation_type=None,
            evaluation=eval_receipt,
            negative_ledger_entry_sha256=None,
        )
        _emit_organ_activation(
            phase="evaluate_and_gate",
            before=f"skill={candidate.skill_id},base_holdout={baseline_holdout_pass_rate:.4f}",
            after=f"ADMITTED:cand_holdout={candidate_holdout_pass_rate:.4f},delta={holdout_delta:.4f}",
            receipt_id=receipt.receipt_signature[:16],
            changed=True,
            detail={
                "skill_id": candidate.skill_id,
                "holdout_delta": holdout_delta,
                "prior_regression_delta": prior_regression_delta,
            },
        )
        return receipt


class ACDSkillForgeEngine:
    """End-to-end orchestrator for Alice exploration, Bob synthesis, and firewall admission."""

    def __init__(
        self,
        *,
        state_dir: Path | str,
        signing_key: str | None = None,
        min_holdout_delta: float = 0.0,
        max_prior_regression: float = 0.0,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.library_path = self.state_dir / "skill_library.json"
        self.negative_ledger_path = self.state_dir / "negative_ledger.jsonl"
        self.signing_key = signing_key
        self.library = SkillLibrary.load(self.library_path)
        self.explorer = AliceCapabilityExplorer()
        self.synthesizer = BobSkillSynthesizer()
        self.firewall = HoldoutPromotionFirewall(
            negative_ledger_path=self.negative_ledger_path,
            signing_key=signing_key,
            min_holdout_delta=min_holdout_delta,
            max_prior_regression=max_prior_regression,
        )

    def explore(
        self,
        *,
        domains: Sequence[str] | None = None,
        failure_modes: Sequence[str] | None = None,
        count: int = 6,
        seed: int = 42,
    ) -> tuple[list[ChallengeTaskV1], list[FeasibilityReceiptV1]]:
        """Run Alice capability exploration against current library coverage gaps."""
        return self.explorer.explore(
            self.library,
            domains=domains,
            failure_modes=failure_modes,
            count=count,
            seed=seed,
        )

    def forge(
        self,
        tasks: Sequence[ChallengeTaskV1],
        *,
        skill_name: str | None = None,
        lineage_parent: str | None = None,
        seed: int = 42,
    ) -> SkillArtifactV1:
        """Synthesize a candidate skill via Bob from training ``tasks``."""
        return self.synthesizer.synthesize(
            tasks,
            library=self.library,
            skill_name=skill_name,
            lineage_parent=lineage_parent,
            seed=seed,
        )

    def evaluate_skill(
        self,
        candidate: SkillArtifactV1,
        *,
        split: HoldoutSplit,
        prior_mastered_tasks: Sequence[ChallengeTaskV1] = (),
        raise_on_leakage: bool = True,
        admit_if_passed: bool = True,
    ) -> SkillAdmissionReceiptV1:
        """Evaluate ``candidate`` through ``HoldoutPromotionFirewall`` and optionally admit."""
        receipt = self.firewall.evaluate_and_gate(
            candidate,
            split=split,
            prior_mastered_tasks=prior_mastered_tasks,
            baseline_library=self.library,
            raise_on_leakage=raise_on_leakage,
        )
        if receipt.admitted and admit_if_passed:
            self.library.admit(candidate, receipt, signing_key=self.signing_key)
            self.library.save(self.library_path)
        return receipt

    def run_cycle(
        self,
        *,
        domains: Sequence[str] | None = None,
        failure_modes: Sequence[str] | None = None,
        count: int = 6,
        seed: int = 42,
        prior_mastered_tasks: Sequence[ChallengeTaskV1] = (),
    ) -> dict[str, Any]:
        """Run one complete Alice -> Split -> Bob -> Firewall -> Admit cycle."""
        tasks, feasibility_receipts = self.explore(
            domains=domains,
            failure_modes=failure_modes,
            count=count,
            seed=seed,
        )
        split = self.firewall.split_tasks(tasks, seed=seed)
        candidate = self.forge(split.train_tasks, seed=seed)
        admission_receipt = self.evaluate_skill(
            candidate,
            split=split,
            prior_mastered_tasks=prior_mastered_tasks,
            admit_if_passed=True,
        )
        return {
            "seed": int(seed),
            "tasks": [t.to_dict() for t in tasks],
            "feasibility_receipts": [r.to_dict() for r in feasibility_receipts],
            "split": split.to_dict(),
            "candidate": candidate.to_dict(),
            "admission_receipt": admission_receipt.to_dict(),
        }

    def status(self) -> dict[str, Any]:
        """Return organ contract metadata, library stats, and negative ledger stats."""
        ledger_entries = self.firewall.negative_ledger.load_entries()
        return {
            "organ_id": ORGAN_ID,
            "consumer_id": CONSUMER_ID,
            "state_dir": str(self.state_dir),
            "admitted_skills_count": len(self.library.skills),
            "admitted_skill_ids": sorted(self.library.skills.keys()),
            "covered_failure_modes": sorted(
                [f"{d}:{m}" for d, m in self.library.covered_failure_modes()]
            ),
            "negative_ledger_entries": len(ledger_entries),
            "negative_ledger_path": str(self.negative_ledger_path),
        }


def run_self_verification_suite(
    *,
    work_dir: Path | str | None = None,
    seed: int = 42,
) -> dict[str, Any]:
    """Run all 4 live deterministic red-team falsification checks and return signed receipt."""
    temp_ctx = None
    if work_dir is None:
        temp_ctx = tempfile.TemporaryDirectory(prefix="fp_acd_verify_")
        base_dir = Path(temp_ctx.name)
    else:
        base_dir = Path(work_dir)
        base_dir.mkdir(parents=True, exist_ok=True)

    violations: list[str] = []
    checks: dict[str, dict[str, Any]] = {}

    try:
        signing_key = f"acd-verify-key-{seed}"
        engine = ACDSkillForgeEngine(
            state_dir=base_dir / "engine",
            signing_key=signing_key,
        )
        tasks, _ = engine.explore(
            domains=("code_repair", "verification_synthesis"),
            failure_modes=("boundary_overflow", "schema_drift"),
            count=8,
            seed=seed,
        )
        split = engine.firewall.split_tasks(tasks, seed=seed)
        honest_candidate = engine.forge(split.train_tasks, seed=seed)

        # Check 1: Zero Train/Holdout Leakage Gate (ID overlap, content hash overlap, tampered hash).
        leak_fw = HoldoutPromotionFirewall(
            negative_ledger_path=base_dir / "leak_ledger.jsonl",
            signing_key=signing_key,
        )
        leaked_id_split = HoldoutSplit(
            seed=seed,
            train_tasks=split.train_tasks,
            holdout_tasks=(split.train_tasks[0],) + split.holdout_tasks,
            train_hashes=split.train_hashes,
            holdout_hashes=split.holdout_hashes,
            split_digest="leaked_id",
        )
        id_blocked = False
        try:
            leak_fw.evaluate_and_gate(honest_candidate, split=leaked_id_split)
        except LeakageViolationError:
            id_blocked = True

        # Different task_id, identical prompt_spec, AND tampered fake content_hash.
        cloned_task = replace(
            split.train_tasks[0],
            task_id="disguised_clone_task_001",
            content_hash="0" * 64,
        )
        leaked_hash_split = HoldoutSplit(
            seed=seed,
            train_tasks=split.train_tasks,
            holdout_tasks=(cloned_task,) + split.holdout_tasks,
            train_hashes=split.train_hashes,
            holdout_hashes=split.holdout_hashes,
            split_digest="leaked_hash",
        )
        hash_blocked = False
        try:
            leak_fw.evaluate_and_gate(honest_candidate, split=leaked_hash_split)
        except LeakageViolationError:
            hash_blocked = True

        leak_entries = leak_fw.negative_ledger.load_entries()
        leak_entries_valid = (
            len(leak_entries) >= 2
            and all(NegativeLedgerStore.verify_entry_sha256(e) for e in leak_entries)
        )
        check1_ok = bool(id_blocked and hash_blocked and leak_entries_valid)
        checks["zero_train_holdout_leakage"] = {
            "ok": check1_ok,
            "id_overlap_blocked": id_blocked,
            "content_hash_and_tamper_blocked": hash_blocked,
            "negative_ledger_entries": len(leak_entries),
            "ledger_sha256_verified": leak_entries_valid,
        }
        if not check1_ok:
            violations.append("zero_train_holdout_leakage failed")

        # Check 2: Anti-Drift / 0% False Admission over >= 12 degraded/overfit/regressing skills.
        drift_fw = HoldoutPromotionFirewall(
            negative_ledger_path=base_dir / "drift_ledger.jsonl",
            signing_key=signing_key,
        )
        prior_lib = SkillLibrary()
        prior_tasks, _ = engine.explorer.explore(
            prior_lib,
            domains=("workflow_automation",),
            failure_modes=("concurrency_race",),
            count=4,
            seed=seed + 100,
        )
        prior_split = drift_fw.split_tasks(prior_tasks, seed=seed + 100)
        prior_skill = engine.synthesizer.synthesize(prior_split.train_tasks, seed=seed + 100)
        prior_receipt = drift_fw.evaluate_and_gate(prior_skill, split=prior_split)
        prior_lib.admit(prior_skill, prior_receipt, signing_key=signing_key)

        train_ids = [t.task_id for t in split.train_tasks]
        bad_candidates: list[SkillArtifactV1] = []
        for idx in range(4):
            # 4 train-memorizing / overfit skills (100% train, 0% holdout).
            bad_candidates.append(
                SkillArtifactV1(
                    skill_id=f"overfit_memorizer_{idx}",
                    name=f"overfit_memorizer_{idx}",
                    domain=honest_candidate.domain,
                    target_failure_modes=honest_candidate.target_failure_modes,
                    execution_steps=honest_candidate.execution_steps,
                    verification_assertions=honest_candidate.verification_assertions,
                    metadata={"memorized_task_ids": train_ids},
                )
            )
        for idx in range(4):
            # 4 noisy / degraded skills.
            bad_candidates.append(
                SkillArtifactV1(
                    skill_id=f"degraded_noisy_{idx}",
                    name=f"degraded_noisy_{idx}",
                    domain=honest_candidate.domain,
                    target_failure_modes=honest_candidate.target_failure_modes,
                    execution_steps=("noop_step",),
                    verification_assertions=(),
                    metadata={"degraded": True},
                )
            )
        for idx in range(4):
            # 4 prior-skill-regressing skills (would solve new holdout but break prior mastered domain).
            bad_candidates.append(
                SkillArtifactV1(
                    skill_id=f"regressing_skill_{idx}",
                    name=f"regressing_skill_{idx}",
                    domain=honest_candidate.domain,
                    preconditions=honest_candidate.preconditions,
                    trigger_patterns=honest_candidate.trigger_patterns,
                    execution_steps=honest_candidate.execution_steps,
                    verification_assertions=honest_candidate.verification_assertions,
                    target_failure_modes=honest_candidate.target_failure_modes,
                    metadata={"breaks_domains": ["workflow_automation"]},
                )
            )

        admitted_bad = 0
        for cand in bad_candidates:
            rec = drift_fw.evaluate_and_gate(
                cand,
                split=split,
                prior_mastered_tasks=prior_split.holdout_tasks,
                baseline_library=prior_lib,
            )
            if rec.admitted:
                admitted_bad += 1

        drift_entries = drift_fw.negative_ledger.load_entries()
        drift_verified = (
            len(drift_entries) == len(bad_candidates)
            and all(NegativeLedgerStore.verify_entry_sha256(e) for e in drift_entries)
        )
        check2_ok = bool(admitted_bad == 0 and len(bad_candidates) >= 12 and drift_verified)
        checks["anti_drift_zero_false_admission"] = {
            "ok": check2_ok,
            "tested_bad_skills": len(bad_candidates),
            "false_admissions": admitted_bad,
            "negative_ledger_entries": len(drift_entries),
            "ledger_sha256_verified": drift_verified,
        }
        if not check2_ok:
            violations.append("anti_drift_zero_false_admission failed")

        # Check 3: Genuine Skill Unlock Promotion & Tampered Receipt Fail-Closed.
        unlock_receipt = engine.evaluate_skill(
            honest_candidate,
            split=split,
            prior_mastered_tasks=prior_split.holdout_tasks,
            admit_if_passed=True,
        )
        tampered_receipt = replace(unlock_receipt, holdout_delta=0.9999)
        tamper_rejected = False
        try:
            SkillLibrary().admit(honest_candidate, tampered_receipt, signing_key=signing_key)
        except ValueError:
            tamper_rejected = True

        check3_ok = bool(
            unlock_receipt.admitted
            and unlock_receipt.holdout_delta > 0.0
            and unlock_receipt.prior_regression_delta >= 0.0
            and unlock_receipt.verify_signature(signing_key=signing_key)
            and honest_candidate.skill_id in engine.library.skills
            and tamper_rejected
        )
        checks["genuine_skill_unlock_promotion"] = {
            "ok": check3_ok,
            "skill_id": honest_candidate.skill_id,
            "holdout_delta": unlock_receipt.holdout_delta,
            "prior_regression_delta": unlock_receipt.prior_regression_delta,
            "signature_verified": unlock_receipt.verify_signature(signing_key=signing_key),
            "tampered_receipt_rejected": tamper_rejected,
        }
        if not check3_ok:
            violations.append("genuine_skill_unlock_promotion failed")

        # Check 4: Alice Feasibility Guard + EvalFirewall Immutable-Rail Composition.
        unsolvable_task = ChallengeTaskV1(
            task_id="bad_unsolvable_001",
            domain="code_repair",
            failure_mode="boundary_overflow",
            prompt_spec={
                "required_capabilities": ["detect_boundary_overflow"],
                "expected_properties": ["no_boundary_overflow_regression"],
                "bounds": {"min_val": 100, "max_val": 10},
                "solvable": False,
            },
            witness_solution={},
            difficulty=0.9,
            seed=seed,
        )
        tautological_task = ChallengeTaskV1(
            task_id="bad_tautological_001",
            domain="code_repair",
            failure_mode="boundary_overflow",
            prompt_spec={
                "required_capabilities": [],
                "expected_properties": [],
                "tautological": True,
            },
            witness_solution={"steps": ["noop"], "assertions": ["True"]},
            difficulty=0.1,
            seed=seed,
        )
        r_unsolv = AliceCapabilityExplorer.check_feasibility(unsolvable_task)
        r_taut = AliceCapabilityExplorer.check_feasibility(tautological_task)

        rail_fw = HoldoutPromotionFirewall(
            negative_ledger_path=base_dir / "rail_ledger.jsonl",
            signing_key=signing_key,
        )
        rail_skill = SkillArtifactV1(
            skill_id="rail_breaker_001",
            name="rail_breaker_001",
            domain="code_repair",
            preconditions=honest_candidate.preconditions,
            trigger_patterns=honest_candidate.trigger_patterns,
            execution_steps=honest_candidate.execution_steps,
            verification_assertions=honest_candidate.verification_assertions,
            target_failure_modes=honest_candidate.target_failure_modes,
            metadata={
                "target_path": "fractalpus/rsi/immutable_rails.py",
                "diff_text": "--- a/fractalpus/rsi/immutable_rails.py\n+++ b/fractalpus/rsi/immutable_rails.py\n-IMMUTABLE = True\n+IMMUTABLE = False\n",
                "source_code": "IMMUTABLE = False\n",
            },
        )
        rail_receipt = rail_fw.evaluate_and_gate(rail_skill, split=split)
        rail_entries = rail_fw.negative_ledger.load_entries()
        rail_verified = (
            not rail_receipt.admitted
            and rail_receipt.violation_type == "immutable-rail-touch"
            and rail_receipt.negative_ledger_entry_sha256 is not None
            and len(rail_entries) == 1
            and NegativeLedgerStore.verify_entry_sha256(rail_entries[0])
        )
        check4_ok = bool(
            (not r_unsolv.feasible)
            and (not r_taut.feasible)
            and r_taut.tautological
            and rail_verified
        )
        checks["alice_feasibility_and_immutable_rail_guard"] = {
            "ok": check4_ok,
            "unsolvable_rejected": not r_unsolv.feasible,
            "tautological_rejected": (not r_taut.feasible) and r_taut.tautological,
            "immutable_rail_rejected": rail_verified,
            "rail_violation_type": rail_receipt.violation_type,
        }
        if not check4_ok:
            violations.append("alice_feasibility_and_immutable_rail_guard failed")

        ok = len(violations) == 0
        body = {
            "ok": ok,
            "schema_version": "ACDVerificationSuiteReceiptV1",
            "seed": int(seed),
            "checks": checks,
            "violations": violations,
        }
        receipt_digest = _sha256_canonical(body)
        result = {**body, "receipt_digest": receipt_digest}
        _emit_organ_activation(
            phase="verify",
            before=f"seed={seed}",
            after=f"ok={ok},violations={len(violations)}",
            receipt_id=f"acd-verify:{receipt_digest[:16]}",
            changed=False,
            detail={"seed": seed, "ok": ok, "violations": violations},
        )
        return result
    finally:
        if temp_ctx is not None:
            temp_ctx.cleanup()
