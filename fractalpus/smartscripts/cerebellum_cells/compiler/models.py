"""Public dataclasses for the Procedural Cerebellum Auto-Compiler."""

from __future__ import annotations

from collections.abc import Mapping
import copy
from dataclasses import dataclass, field
import hmac
import json
from pathlib import Path
from typing import Any

from fractalpus.smartscripts._primitives import (
    InputParamSpec,
    _canonical_json,
    _sha256_hex,
    _utc_now_iso,
)
from fractalpus.smartscripts.dag import (
    DagPlan,
    lift_plan,
)
from fractalpus.smartscripts.subplaybook import (
    detect_call_graph_cycles,
)
from fractalpus.smartscripts.trajectory_cerebellum import (
    CerebellumError,
    TrajectoryStep,
)

from .constants import (
    CEREBELLUM_BUNDLE_FORMAT,
    CEREBELLUM_DAG_SCHEMA_VERSION,
)
from .io_templates import (
    _atomic_write_json,
    _build_dag_plan_dict,
)


@dataclass
class OutcomeLabel:
    """Verification outcome label joined to traces by ``session_id``."""

    session_id: str
    succeeded: bool
    verified: bool
    rolled_back: bool = False
    source: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": str(self.session_id),
            "succeeded": bool(self.succeeded),
            "verified": bool(self.verified),
            "rolled_back": bool(self.rolled_back),
            "source": str(self.source),
            "metadata": copy.deepcopy(self.metadata),
        }


@dataclass
class FactoredSubPlaybook:
    """SHA-256-sealed reusable sub-DAG module factored from recurring motifs."""

    playbook_id: str
    workflow_name: str
    version: int = 1
    input_schema: list[InputParamSpec] = field(default_factory=list)
    steps: list[TrajectoryStep] = field(default_factory=list)
    dag_plan: dict[str, Any] = field(default_factory=dict)
    dag_sha256: str = ""
    support_count: int = 0

    def compute_sha256(self) -> str:
        content = {
            "playbook_id": str(self.playbook_id),
            "workflow_name": str(self.workflow_name),
            "version": int(self.version),
            "input_schema": [s.to_dict() for s in self.input_schema],
            "steps": [s.to_dict() for s in self.steps],
            "dag_plan": copy.deepcopy(self.dag_plan),
            "support_count": int(self.support_count),
        }
        return _sha256_hex(_canonical_json(content))

    def seal(self) -> FactoredSubPlaybook:
        if not self.dag_plan:
            self.dag_plan = _build_dag_plan_dict(
                plan_id=self.playbook_id,
                steps=self.steps,
                metadata={"kind": "factored_subplaybook", "workflow_name": self.workflow_name},
            )
        self.dag_sha256 = self.compute_sha256()
        return self

    def verify_seal(self) -> tuple[bool, str]:
        if not self.dag_sha256 or not isinstance(self.dag_sha256, str):
            return False, f"subplaybook '{self.playbook_id}' missing dag_sha256 seal"
        expected = self.compute_sha256()
        if not hmac.compare_digest(self.dag_sha256, expected):
            return (
                False,
                f"subplaybook '{self.playbook_id}' sha256 mismatch: expected {expected}, got {self.dag_sha256}",
            )
        return True, "ok"

    def to_dict(self) -> dict[str, Any]:
        return {
            "playbook_id": str(self.playbook_id),
            "workflow_name": str(self.workflow_name),
            "version": int(self.version),
            "input_schema": [s.to_dict() for s in self.input_schema],
            "steps": [s.to_dict() for s in self.steps],
            "dag_plan": copy.deepcopy(self.dag_plan),
            "dag_sha256": str(self.dag_sha256),
            "support_count": int(self.support_count),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FactoredSubPlaybook:
        if not isinstance(data, Mapping):
            raise CerebellumError("FactoredSubPlaybook must be a mapping")
        return cls(
            playbook_id=str(data["playbook_id"]),
            workflow_name=str(data["workflow_name"]),
            version=int(data.get("version", 1)),
            input_schema=[InputParamSpec.from_dict(dict(s)) for s in (data.get("input_schema") or [])],
            steps=[TrajectoryStep.from_dict(s) for s in (data.get("steps") or [])],
            dag_plan=copy.deepcopy(dict(data.get("dag_plan") or {})),
            dag_sha256=str(data.get("dag_sha256", "")),
            support_count=int(data.get("support_count", 0)),
        )


@dataclass
class CompiledCerebellumDag:
    """SHA-256-sealed ``smartscript.v2`` Hybrid DAG bundle."""

    dag_id: str
    workflow_name: str
    version: int = 1
    schema_version: str = CEREBELLUM_DAG_SCHEMA_VERSION
    bundle_format: str = CEREBELLUM_BUNDLE_FORMAT
    fingerprint: str = ""
    provenance: str = "live_execution"
    support_count: int = 0
    source_trajectory_ids: list[str] = field(default_factory=list)
    input_schema: list[InputParamSpec] = field(default_factory=list)
    dag_plan: dict[str, Any] = field(default_factory=dict)
    steps: list[TrajectoryStep] = field(default_factory=list)
    subplaybooks: dict[str, FactoredSubPlaybook] = field(default_factory=dict)
    compiled_at_utc: str = ""
    dag_sha256: str = ""
    demoted_sequences_count: int = 0
    demoted_steps_count: int = 0
    original_gui_steps_count: int = 0
    demotion_ratio: float = 0.0
    demotion_rules_applied: list[str] = field(default_factory=list)
    demotion_receipts: list[dict[str, Any]] = field(default_factory=list)
    blocked_unsafe_demotions: list[dict[str, Any]] = field(default_factory=list)
    drift_resolver: Any = field(default=None, repr=False, compare=False)

    def compute_sha256(self) -> str:
        content: dict[str, Any] = {
            "dag_id": str(self.dag_id),
            "workflow_name": str(self.workflow_name),
            "version": int(self.version),
            "schema_version": str(self.schema_version),
            "bundle_format": str(self.bundle_format),
            "fingerprint": str(self.fingerprint),
            "provenance": str(self.provenance),
            "support_count": int(self.support_count),
            "source_trajectory_ids": list(self.source_trajectory_ids),
            "input_schema": [s.to_dict() for s in self.input_schema],
            "dag_plan": copy.deepcopy(self.dag_plan),
            "steps": [s.to_dict() for s in self.steps],
            "subplaybooks": {
                k: self.subplaybooks[k].to_dict() for k in sorted(self.subplaybooks.keys())
            },
        }
        if self.demoted_sequences_count > 0 or self.demotion_receipts:
            content["demotion"] = {
                "demoted_sequences_count": int(self.demoted_sequences_count),
                "demoted_steps_count": int(self.demoted_steps_count),
                "original_gui_steps_count": int(self.original_gui_steps_count),
                "demotion_ratio": round(float(self.demotion_ratio), 6),
                "demotion_rules_applied": list(self.demotion_rules_applied),
                "demotion_receipts": copy.deepcopy(self.demotion_receipts),
            }
        return _sha256_hex(_canonical_json(content))

    def seal(self) -> CompiledCerebellumDag:
        for sp in self.subplaybooks.values():
            sp.seal()
        if not self.dag_plan:
            self.dag_plan = _build_dag_plan_dict(
                plan_id=self.dag_id,
                steps=self.steps,
                metadata={
                    "workflow_name": self.workflow_name,
                    "fingerprint": self.fingerprint,
                    "bundle_format": self.bundle_format,
                },
            )
        if not self.compiled_at_utc:
            self.compiled_at_utc = _utc_now_iso()
        self.dag_sha256 = self.compute_sha256()
        return self

    def verify_seal(self) -> tuple[bool, str]:
        if not self.dag_sha256 or not isinstance(self.dag_sha256, str):
            return False, "missing dag_sha256 seal"
        expected = self.compute_sha256()
        if not hmac.compare_digest(self.dag_sha256, expected):
            return False, f"dag_sha256 mismatch: expected {expected}, got {self.dag_sha256}"

        # Verify every factored subplaybook seal.
        for sp_id, sp in sorted(self.subplaybooks.items()):
            ok, reason = sp.verify_seal()
            if not ok:
                return False, reason

        # Verify SubPlaybookAnchor SHA-256 pins and build call graph edges.
        edges: dict[str, list[str]] = {self.dag_id: []}
        for sp_id, sp in self.subplaybooks.items():
            edges[sp_id] = []
            for step in sp.steps:
                if step.sub_playbook_anchor is not None:
                    target_id = step.sub_playbook_anchor.target_playbook_id
                    edges[sp_id].append(target_id)
                    if target_id in self.subplaybooks:
                        pin = step.sub_playbook_anchor.target_sha256.strip().lower()
                        actual = self.subplaybooks[target_id].dag_sha256.strip().lower()
                        if not pin or not hmac.compare_digest(pin, actual):
                            return (
                                False,
                                f"subplaybook '{sp_id}' anchor pin mismatch for '{target_id}': "
                                f"expected {actual}, got {pin}",
                            )

        for step in self.steps:
            if step.sub_playbook_anchor is not None:
                target_id = step.sub_playbook_anchor.target_playbook_id
                edges[self.dag_id].append(target_id)
                if target_id in self.subplaybooks:
                    pin = step.sub_playbook_anchor.target_sha256.strip().lower()
                    actual = self.subplaybooks[target_id].dag_sha256.strip().lower()
                    if not pin or not hmac.compare_digest(pin, actual):
                        return (
                            False,
                            f"root DAG anchor pin mismatch for '{target_id}': "
                            f"expected {actual}, got {pin}",
                        )

        cycles = detect_call_graph_cycles(edges)
        if cycles:
            return False, f"call graph cycle detected: {' -> '.join(cycles[0])}"

        try:
            lift_plan(self.dag_plan)
        except Exception as exc:
            return False, f"invalid dag_plan: {exc}"

        return True, "ok"

    def to_dag_plan(self) -> DagPlan:
        return lift_plan(self.dag_plan)

    def to_dict(self) -> dict[str, Any]:
        return {
            "dag_id": str(self.dag_id),
            "workflow_name": str(self.workflow_name),
            "version": int(self.version),
            "schema_version": str(self.schema_version),
            "bundle_format": str(self.bundle_format),
            "fingerprint": str(self.fingerprint),
            "provenance": str(self.provenance),
            "support_count": int(self.support_count),
            "source_trajectory_ids": list(self.source_trajectory_ids),
            "input_schema": [s.to_dict() for s in self.input_schema],
            "dag_plan": copy.deepcopy(self.dag_plan),
            "steps": [s.to_dict() for s in self.steps],
            "subplaybooks": {
                k: self.subplaybooks[k].to_dict() for k in sorted(self.subplaybooks.keys())
            },
            "compiled_at_utc": str(self.compiled_at_utc),
            "dag_sha256": str(self.dag_sha256),
            "demoted_sequences_count": int(self.demoted_sequences_count),
            "demoted_steps_count": int(self.demoted_steps_count),
            "original_gui_steps_count": int(self.original_gui_steps_count),
            "demotion_ratio": round(float(self.demotion_ratio), 6),
            "demotion_rules_applied": list(self.demotion_rules_applied),
            "demotion_receipts": copy.deepcopy(self.demotion_receipts),
            "blocked_unsafe_demotions": copy.deepcopy(self.blocked_unsafe_demotions),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CompiledCerebellumDag:
        if not isinstance(data, Mapping):
            raise CerebellumError("CompiledCerebellumDag must be a mapping")
        raw_subs = data.get("subplaybooks") or {}
        subplaybooks = {
            str(k): FactoredSubPlaybook.from_dict(v)
            for k, v in raw_subs.items()
        }
        return cls(
            dag_id=str(data["dag_id"]),
            workflow_name=str(data["workflow_name"]),
            version=int(data.get("version", 1)),
            schema_version=str(data.get("schema_version", CEREBELLUM_DAG_SCHEMA_VERSION)),
            bundle_format=str(data.get("bundle_format", CEREBELLUM_BUNDLE_FORMAT)),
            fingerprint=str(data.get("fingerprint", "")),
            provenance=str(data.get("provenance", "live_execution")),
            support_count=int(data.get("support_count", 0)),
            source_trajectory_ids=[str(t) for t in (data.get("source_trajectory_ids") or [])],
            input_schema=[InputParamSpec.from_dict(dict(s)) for s in (data.get("input_schema") or [])],
            dag_plan=copy.deepcopy(dict(data.get("dag_plan") or {})),
            steps=[TrajectoryStep.from_dict(s) for s in (data.get("steps") or [])],
            subplaybooks=subplaybooks,
            compiled_at_utc=str(data.get("compiled_at_utc", "")),
            dag_sha256=str(data.get("dag_sha256", "")),
            demoted_sequences_count=int(data.get("demoted_sequences_count", 0)),
            demoted_steps_count=int(data.get("demoted_steps_count", 0)),
            original_gui_steps_count=int(data.get("original_gui_steps_count", 0)),
            demotion_ratio=float(data.get("demotion_ratio", 0.0)),
            demotion_rules_applied=[str(r) for r in (data.get("demotion_rules_applied") or [])],
            demotion_receipts=copy.deepcopy(list(data.get("demotion_receipts") or [])),
            blocked_unsafe_demotions=copy.deepcopy(list(data.get("blocked_unsafe_demotions") or [])),
        )

    def save(self, path: Path | str) -> Path:
        return _atomic_write_json(Path(path), self.to_dict())

    @classmethod
    def load(cls, path: Path | str) -> CompiledCerebellumDag:
        target = Path(path)
        raw = json.loads(target.read_text(encoding="utf-8"))
        return cls.from_dict(raw)


@dataclass
class CerebellumCompileReport:
    """Structured report emitted by :meth:`CerebellumAutoCompiler.compile`."""

    compiled_dags: list[CompiledCerebellumDag] = field(default_factory=list)
    subplaybooks: dict[str, FactoredSubPlaybook] = field(default_factory=dict)
    rejected_unverified: list[dict[str, Any]] = field(default_factory=list)
    blocked_tier_b: list[dict[str, Any]] = field(default_factory=list)
    total_ingested: int = 0
    total_clusters: int = 0
    persisted_paths: list[str] = field(default_factory=list)
    demoted_sequences_count: int = 0
    demoted_steps_count: int = 0
    original_gui_steps_count: int = 0
    demotion_ratio: float = 0.0
    demotion_rules_applied: list[str] = field(default_factory=list)
    demotion_receipts: list[dict[str, Any]] = field(default_factory=list)
    blocked_unsafe_demotions: list[dict[str, Any]] = field(default_factory=list)
    drift_resolver: Any = field(default=None, repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "compiled_dags": [d.to_dict() for d in self.compiled_dags],
            "subplaybooks": {
                k: self.subplaybooks[k].to_dict() for k in sorted(self.subplaybooks.keys())
            },
            "rejected_unverified": copy.deepcopy(self.rejected_unverified),
            "blocked_tier_b": copy.deepcopy(self.blocked_tier_b),
            "total_ingested": int(self.total_ingested),
            "total_clusters": int(self.total_clusters),
            "persisted_paths": list(self.persisted_paths),
            "demoted_sequences_count": int(self.demoted_sequences_count),
            "demoted_steps_count": int(self.demoted_steps_count),
            "original_gui_steps_count": int(self.original_gui_steps_count),
            "demotion_ratio": round(float(self.demotion_ratio), 6),
            "demotion_rules_applied": list(self.demotion_rules_applied),
            "demotion_receipts": copy.deepcopy(self.demotion_receipts),
            "blocked_unsafe_demotions": copy.deepcopy(self.blocked_unsafe_demotions),
        }


@dataclass
class CerebellumReplayReceipt:
    """Aggregate receipt returned by :meth:`CerebellumDagRunner.replay`."""

    dag_id: str
    dag_sha256: str
    status: str
    execution_tier: str
    elapsed_ms: float
    under_50ms_sla: bool
    tokens_used: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_usd: float = 0.0
    hosted_jev_used: bool = False
    jev_call_id: str | None = None
    jev_model_id: str | None = None
    heal_strategy: str | None = None
    heal_confidence: float | None = None
    steps_executed: int = 0
    drift_signals: list[dict[str, Any]] = field(default_factory=list)
    outputs: dict[str, Any] = field(default_factory=dict)
    subplaybook_receipts: list[dict[str, Any]] = field(default_factory=list)
    escalation_handoff: dict[str, Any] | None = None
    error: str = ""
    timestamp_utc: str = ""
    wall_time_ms: float = 0.0
    step_pass_rate: float = 0.0
    steps_total: int = 0
    steps_passed: int = 0
    tier0_hits: int = 0
    tier1_heals: int = 0
    tier2_heals: int = 0
    hosted_jev_calls: int = 0
    total_cost_usd_est: float = 0.0
    speedup_vs_open_loop: float | None = None
    llm_call_reduction_pct: float | None = None
    heal_provenance_receipts: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "dag_id": str(self.dag_id),
            "dag_sha256": str(self.dag_sha256),
            "status": str(self.status),
            "execution_tier": str(self.execution_tier),
            "elapsed_ms": round(float(self.elapsed_ms), 4),
            "under_50ms_sla": bool(self.under_50ms_sla),
            "tokens_used": int(self.tokens_used),
            "input_tokens": int(self.input_tokens),
            "output_tokens": int(self.output_tokens),
            "estimated_cost_usd": float(self.estimated_cost_usd),
            "hosted_jev_used": bool(self.hosted_jev_used),
            "jev_call_id": self.jev_call_id,
            "jev_model_id": self.jev_model_id,
            "heal_strategy": self.heal_strategy,
            "heal_confidence": self.heal_confidence,
            "steps_executed": int(self.steps_executed),
            "drift_signals": copy.deepcopy(self.drift_signals),
            "outputs": copy.deepcopy(self.outputs),
            "subplaybook_receipts": copy.deepcopy(self.subplaybook_receipts),
            "escalation_handoff": copy.deepcopy(self.escalation_handoff),
            "error": str(self.error),
            "timestamp_utc": str(self.timestamp_utc),
            "wall_time_ms": round(float(self.wall_time_ms), 4),
            "step_pass_rate": float(self.step_pass_rate),
            "steps_total": int(self.steps_total),
            "steps_passed": int(self.steps_passed),
            "tier0_hits": int(self.tier0_hits),
            "tier1_heals": int(self.tier1_heals),
            "tier2_heals": int(self.tier2_heals),
            "hosted_jev_calls": int(self.hosted_jev_calls),
            "total_cost_usd_est": float(self.total_cost_usd_est),
            "speedup_vs_open_loop": self.speedup_vs_open_loop,
            "llm_call_reduction_pct": self.llm_call_reduction_pct,
            "heal_provenance_receipts": copy.deepcopy(self.heal_provenance_receipts),
        }
