"""Cutover gate receipt dataclasses and organ activation telemetry cell."""
from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from fractalpus.native_cutover.oracle_cells.common import (
    DEFAULT_E_VALUE_THRESHOLD,
    SCHEMA_VERSION,
    _sha256_canonical,
)

_ORACLE_GATE_ORGAN_ID = "fractalpus.native_cutover.oracle_gate"
_ORACLE_GATE_CONSUMER_ID = "native_cutover.manager_oracle_consumer"
_ORACLE_GATE_ACTIVATION_MECHANISM = (
    "fractalpus/native_cutover/manager.py:NativeCutoverManager.evaluate_oracle"
)
_ORACLE_GATE_SURFACE = "session_start"
_ORACLE_GATE_EVENT_VERIFIED = "native_cutover.oracle_gate.verdict_verified"
_ORACLE_GATE_EVENT_RECEIPT_WRITTEN = "native_cutover.oracle_gate.receipt_written"
_ORACLE_GATE_EVENT = _ORACLE_GATE_EVENT_VERIFIED


@dataclass(frozen=True)
class TargetGateReport:
    """Structured per-target NativeParetoOracle evaluation report."""

    target: str
    candidate_path: str
    binary_sha256: str
    verdict: str
    promoted: bool
    pareto_dominates: bool
    parity_passed: int
    parity_total: int
    parity_rate: float
    parity_exact_match: bool
    python_p50_ms: float
    native_p50_ms: float
    speedup_p50: float
    e_value: float
    e_value_threshold: float
    gate_decision: str
    receipt_sha256: str
    reasons: tuple[str, ...]
    verdict_dict: dict[str, Any]
    formal_proofs: dict[str, Any] | None = None
    expected_vectors: int = 0
    partial_coverage: bool = False
    limit: int | None = None
    passed_vectors: int = 0
    parity_mismatches: int = 0

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "target": self.target,
            "candidate_path": self.candidate_path,
            "binary_sha256": self.binary_sha256,
            "verdict": self.verdict,
            "promoted": self.promoted,
            "pareto_dominates": self.pareto_dominates,
            "parity_passed": self.parity_passed,
            "parity_total": self.parity_total,
            "parity_rate": round(self.parity_rate, 6),
            "parity_exact_match": self.parity_exact_match,
            "python_p50_ms": round(self.python_p50_ms, 6),
            "native_p50_ms": round(self.native_p50_ms, 6),
            "speedup_p50": round(self.speedup_p50, 6),
            "e_value": round(self.e_value, 6),
            "e_value_threshold": round(self.e_value_threshold, 6),
            "gate_decision": self.gate_decision,
            "receipt_sha256": self.receipt_sha256,
            "reasons": list(self.reasons),
            "verdict_dict": dict(self.verdict_dict),
            "expected_vectors": self.expected_vectors,
            "partial_coverage": self.partial_coverage,
            "limit": self.limit,
            "passed_vectors": self.passed_vectors,
            "parity_mismatches": self.parity_mismatches,
        }
        if self.formal_proofs is not None:
            data["formal_proofs"] = dict(self.formal_proofs)
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TargetGateReport:
        fp = data.get("formal_proofs")
        parity_passed = int(data["parity_passed"])
        parity_total = int(data["parity_total"])
        raw_limit = data.get("limit")
        return cls(
            target=str(data["target"]),
            candidate_path=str(data["candidate_path"]),
            binary_sha256=str(data["binary_sha256"]),
            verdict=str(data["verdict"]),
            promoted=bool(data["promoted"]),
            pareto_dominates=bool(data["pareto_dominates"]),
            parity_passed=parity_passed,
            parity_total=parity_total,
            parity_rate=float(data["parity_rate"]),
            parity_exact_match=bool(data["parity_exact_match"]),
            python_p50_ms=float(data["python_p50_ms"]),
            native_p50_ms=float(data["native_p50_ms"]),
            speedup_p50=float(data["speedup_p50"]),
            e_value=float(data["e_value"]),
            e_value_threshold=float(data["e_value_threshold"]),
            gate_decision=str(data["gate_decision"]),
            receipt_sha256=str(data["receipt_sha256"]),
            reasons=tuple(str(r) for r in (data.get("reasons") or ())),
            verdict_dict=dict(data.get("verdict_dict") or {}),
            formal_proofs=dict(fp) if isinstance(fp, Mapping) else None,
            expected_vectors=int(data.get("expected_vectors", parity_total)),
            partial_coverage=bool(data.get("partial_coverage", False)),
            limit=int(raw_limit) if raw_limit is not None else None,
            passed_vectors=int(data.get("passed_vectors", parity_passed)),
            parity_mismatches=int(
                data.get("parity_mismatches", max(0, parity_total - parity_passed))
            ),
        )


@dataclass(frozen=True)
class CutoverGateSummary:
    """SHA-256-hashed fail-closed summary across all evaluated native targets."""

    schema_version: str
    release_tag: str
    commit_sha: str
    evaluated_utc: str
    promoted: bool
    e_value_threshold: float
    reasons: tuple[str, ...]
    targets: dict[str, TargetGateReport] = field(default_factory=dict)
    binary_hashes: dict[str, str] = field(default_factory=dict)
    receipt_sha256: str = ""

    def __post_init__(self) -> None:
        if not self.receipt_sha256:
            digest = _sha256_canonical(self.canonical_payload())
            object.__setattr__(self, "receipt_sha256", digest)

    def canonical_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "release_tag": self.release_tag,
            "commit_sha": self.commit_sha,
            "evaluated_utc": self.evaluated_utc,
            "promoted": self.promoted,
            "e_value_threshold": round(self.e_value_threshold, 6),
            "reasons": list(self.reasons),
            "targets": {
                k: v.to_dict() for k, v in sorted(self.targets.items())
            },
            "binary_hashes": dict(sorted(self.binary_hashes.items())),
        }

    def to_dict(self) -> dict[str, Any]:
        data = self.canonical_payload()
        data["receipt_sha256"] = self.receipt_sha256
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CutoverGateSummary:
        raw_targets = data.get("targets") or {}
        targets = {
            str(k): TargetGateReport.from_dict(v)
            for k, v in dict(raw_targets).items()
            if isinstance(v, Mapping)
        }
        raw_hashes = data.get("binary_hashes") or {}
        return cls(
            schema_version=str(data.get("schema_version", SCHEMA_VERSION)),
            release_tag=str(data.get("release_tag", "unreleased")),
            commit_sha=str(data.get("commit_sha", "unknown")),
            evaluated_utc=str(data.get("evaluated_utc", "")),
            promoted=bool(data.get("promoted", False)),
            e_value_threshold=float(
                data.get("e_value_threshold", DEFAULT_E_VALUE_THRESHOLD)
            ),
            reasons=tuple(str(r) for r in (data.get("reasons") or ())),
            targets=targets,
            binary_hashes={str(k): str(v) for k, v in dict(raw_hashes).items()},
            receipt_sha256=str(data.get("receipt_sha256", "")),
        )


def _emit_oracle_gate_decision_effect(
    *,
    effective: bool,
    before: str,
    after: str,
    receipt_id: str,
    phase: str = "session_start",
    detail: Mapping[str, Any] | None = None,
    crashed: bool = False,
    event: str = _ORACLE_GATE_EVENT_VERIFIED,
) -> dict[str, Any] | None:
    if not os.environ.get("FRACTALPUS_OPS_DIR"):
        return None
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        merged_detail: dict[str, Any] = {
            "surface": _ORACLE_GATE_SURFACE,
        }
        if detail:
            for key, value in detail.items():
                if key != "target":
                    merged_detail[key] = value
        merged_detail["event"] = str(event)
        return record_organ_activation(
            _ORACLE_GATE_ORGAN_ID,
            phase=phase,
            invoked=True,
            effective=bool(effective),
            detail=merged_detail,
            ops_dir=None,
            provenance="live_execution",
            decision_contract={
                "schema_version": "DecisionContractV1",
                "producer_id": _ORACLE_GATE_ORGAN_ID,
                "identified_consumer": _ORACLE_GATE_CONSUMER_ID,
                "activation_mechanism": _ORACLE_GATE_ACTIVATION_MECHANISM,
                "default_on": True,
            },
            decision_effect={
                "schema_version": "DecisionEffectV1",
                "producer_id": _ORACLE_GATE_ORGAN_ID,
                "claimed_state": "EFFECTIVE" if effective else "INVOKED",
                "provenance": "live_execution",
                "crash_count": 1 if crashed else 0,
                "behavioral_delta": {
                    "changed": bool(effective),
                    "before": str(before),
                    "after": str(after),
                    "receipt_id": str(receipt_id),
                },
            },
        )
    except Exception:  # noqa: BLE001 - best-effort telemetry must never break gate
        return None
