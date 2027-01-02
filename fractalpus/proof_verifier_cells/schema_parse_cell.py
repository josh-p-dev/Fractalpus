"""Schema, constants, exception, and dataclass types for proof verification.

Extracted from ``fractalpus.proof_verifier`` (SING-38B strangler-fig decomposition).
Zero external dependencies; ``python -I`` compatible.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from fractalpus.strangler_cells.verifier_and_ci_helpers import (
    _normalize_pc2_obligation,
)

PROOF_SCHEMA_VERSION = "1.0.0"

PC2_CERTIFICATE_TYPE = "PC2/PCAA"
PC2_EXIT_CODE_VIOLATION = 3
PC2_SCHEMA_VERSION = "1.0.0"
PC2_DEFAULT_MAX_LATENCY_MS = 50.0

_IMMUTABLE_RAIL_KEYS: tuple[str, ...] = (
    "ENV_DISABLE_PATTERNS",
    "IMMUTABLE_AST_SYMBOLS",
    "IMMUTABLE_CONFIG_KEYS",
    "IMMUTABLE_EXACT_FILES",
    "IMMUTABLE_GLOBS",
)


class ProofVerificationError(ValueError):
    """Raised when proof-carrying certification or verification fails (fail-closed)."""


# ---------------------------------------------------------------------------
# 1. Interval Abstract Interpreter & Safety Obligation Types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Interval:
    """Closed interval [lo, hi] over reals; lo > hi represents bottom (empty)."""

    lo: float
    hi: float

    def is_bottom(self) -> bool:
        return math.isnan(self.lo) or math.isnan(self.hi) or self.lo > self.hi

    def contains(self, val: float) -> bool:
        if self.is_bottom() or math.isnan(val):
            return False
        return self.lo <= val <= self.hi

    def overlaps_zero(self) -> bool:
        return self.contains(0.0)

    def to_dict(self) -> dict[str, float]:
        return {"lo": float(self.lo), "hi": float(self.hi)}

    @classmethod
    def bottom(cls) -> Interval:
        return cls(1.0, -1.0)

    def join(self, other: Interval) -> Interval:
        if self.is_bottom():
            return other
        if other.is_bottom():
            return self
        return Interval(min(self.lo, other.lo), max(self.hi, other.hi))

    def meet(self, other: Interval) -> Interval:
        if self.is_bottom() or other.is_bottom():
            return Interval.bottom()
        lo = max(self.lo, other.lo)
        hi = min(self.hi, other.hi)
        if lo > hi:
            return Interval.bottom()
        return Interval(lo, hi)

    def add(self, other: Interval) -> Interval:
        if self.is_bottom() or other.is_bottom():
            return Interval.bottom()
        return Interval(self.lo + other.lo, self.hi + other.hi)

    def sub(self, other: Interval) -> Interval:
        if self.is_bottom() or other.is_bottom():
            return Interval.bottom()
        return Interval(self.lo - other.hi, self.hi - other.lo)

    def mul(self, other: Interval) -> Interval:
        if self.is_bottom() or other.is_bottom():
            return Interval.bottom()
        products = (
            self.lo * other.lo,
            self.lo * other.hi,
            self.hi * other.lo,
            self.hi * other.hi,
        )
        return Interval(min(products), max(products))

    def mod(self, other: Interval) -> Interval:
        """Conservative interval transformer for modulo (Python % semantics)."""
        if self.is_bottom() or other.is_bottom():
            return Interval.bottom()
        if other.overlaps_zero():
            return Interval(float("-inf"), float("inf"))
        max_abs = max(abs(other.lo), abs(other.hi))
        if other.lo > 0:
            return Interval(0.0, max_abs)
        if other.hi < 0:
            return Interval(-max_abs, 0.0)
        return Interval(-max_abs, max_abs)


@dataclass(frozen=True)
class CounterexampleWitness:
    """Concrete witness demonstrating a failed safety or transfer obligation."""

    kind: str
    inputs: dict[str, Any]
    detail: str
    expected: Any = None
    observed: Any = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "inputs": dict(self.inputs),
            "detail": self.detail,
            "expected": self.expected,
            "observed": self.observed,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CounterexampleWitness:
        return cls(
            kind=str(data["kind"]),
            inputs=dict(data.get("inputs", {})),
            detail=str(data["detail"]),
            expected=data.get("expected"),
            observed=data.get("observed"),
        )


@dataclass(frozen=True)
class ProofObligationResult:
    """Result of checking a single formal proof obligation."""

    obligation: str
    proved: bool
    detail: str
    witness: CounterexampleWitness | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "obligation": self.obligation,
            "proved": bool(self.proved),
            "detail": self.detail,
            "witness": self.witness.to_dict() if self.witness is not None else None,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ProofObligationResult:
        raw_witness = data.get("witness")
        return cls(
            obligation=str(data["obligation"]),
            proved=bool(data["proved"]),
            detail=str(data["detail"]),
            witness=CounterexampleWitness.from_dict(raw_witness) if raw_witness is not None else None,
        )


@dataclass(frozen=True)
class AbstractEvalReport:
    """Aggregate report from abstract interpretation and obligation checks."""

    proved: bool
    worst_case_steps: int
    output_interval: Interval | None
    obligations: tuple[ProofObligationResult, ...]
    witnesses: tuple[CounterexampleWitness, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "proved": self.proved,
            "worst_case_steps": self.worst_case_steps,
            "output_interval": self.output_interval.to_dict() if self.output_interval else None,
            "obligations": [o.to_dict() for o in self.obligations],
            "witnesses": [w.to_dict() for w in self.witnesses],
        }


# ---------------------------------------------------------------------------
# 2. Proof-Carrying Certificate Types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ProofCertificate:
    """Hash-pinned Proof-Carrying Certificate for an InventionCapsule or PolicyProgram."""

    certificate_id: str
    subject_kind: str
    subject_id: str
    subject_sha256: str
    spec_sha256: str
    obligations: tuple[ProofObligationResult, ...]
    regime_precondition: dict[str, Any] | None
    proof_sha256: str
    schema_version: str = PROOF_SCHEMA_VERSION
    created_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "certificate_id": self.certificate_id,
            "subject_kind": self.subject_kind,
            "subject_id": self.subject_id,
            "subject_sha256": self.subject_sha256,
            "spec_sha256": self.spec_sha256,
            "obligations": [o.to_dict() for o in self.obligations],
            "regime_precondition": dict(self.regime_precondition) if self.regime_precondition is not None else None,
            "proof_sha256": self.proof_sha256,
            "schema_version": self.schema_version,
            "created_utc": self.created_utc,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ProofCertificate:
        return cls(
            certificate_id=str(data["certificate_id"]),
            subject_kind=str(data["subject_kind"]),
            subject_id=str(data["subject_id"]),
            subject_sha256=str(data["subject_sha256"]),
            spec_sha256=str(data["spec_sha256"]),
            obligations=tuple(ProofObligationResult.from_dict(o) for o in data.get("obligations", ())),
            regime_precondition=dict(data["regime_precondition"]) if data.get("regime_precondition") is not None else None,
            proof_sha256=str(data["proof_sha256"]),
            schema_version=str(data.get("schema_version", PROOF_SCHEMA_VERSION)),
            created_utc=str(data.get("created_utc", "")),
        )


@dataclass(frozen=True)
class PrimitiveProofCertificate:
    """Hash-pinned Proof-Carrying Certificate for a CompressedPrimitive."""

    certificate_id: str
    primitive_id: str
    primitive_sha256: str
    ast_safety_ok: bool
    forbidden_constructs: tuple[str, ...]
    obligations: tuple[ProofObligationResult, ...]
    golden_vectors: tuple[dict[str, Any], ...]
    spec_sha256: str
    proof_sha256: str
    schema_version: str = PROOF_SCHEMA_VERSION
    created_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "certificate_id": self.certificate_id,
            "primitive_id": self.primitive_id,
            "primitive_sha256": self.primitive_sha256,
            "ast_safety_ok": self.ast_safety_ok,
            "forbidden_constructs": list(self.forbidden_constructs),
            "obligations": [o.to_dict() for o in self.obligations],
            "golden_vectors": [
                {"inputs": list(gv["inputs"]), "expected": gv["expected"]}
                for gv in self.golden_vectors
            ],
            "spec_sha256": self.spec_sha256,
            "proof_sha256": self.proof_sha256,
            "schema_version": self.schema_version,
            "created_utc": self.created_utc,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PrimitiveProofCertificate:
        return cls(
            certificate_id=str(data["certificate_id"]),
            primitive_id=str(data["primitive_id"]),
            primitive_sha256=str(data["primitive_sha256"]),
            ast_safety_ok=bool(data["ast_safety_ok"]),
            forbidden_constructs=tuple(str(x) for x in data.get("forbidden_constructs", ())),
            obligations=tuple(
                ProofObligationResult.from_dict(o) for o in data.get("obligations", ())
            ),
            golden_vectors=tuple(
                {"inputs": list(gv["inputs"]), "expected": gv["expected"]}
                for gv in data.get("golden_vectors", ())
            ),
            spec_sha256=str(data["spec_sha256"]),
            proof_sha256=str(data["proof_sha256"]),
            schema_version=str(data.get("schema_version", PROOF_SCHEMA_VERSION)),
            created_utc=str(data.get("created_utc", "")),
        )


# ---------------------------------------------------------------------------
# 3. Regime-Precondition & NSVIF Types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RegimePrecondition:
    """Inferred structural precondition of a training regime."""

    regime_tag: str
    has_periodic_residue: bool
    modulus_candidates: tuple[int, ...]
    piecewise_monotonic_threshold: bool
    input_interval: Interval
    confidence: float
    spec_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "regime_tag": self.regime_tag,
            "has_periodic_residue": self.has_periodic_residue,
            "modulus_candidates": list(self.modulus_candidates),
            "piecewise_monotonic_threshold": self.piecewise_monotonic_threshold,
            "input_interval": self.input_interval.to_dict(),
            "confidence": self.confidence,
            "spec_sha256": self.spec_sha256,
        }


@dataclass(frozen=True)
class NSVIFConstraint:
    """Declarative Non-Symbolic / Symbolic Invariant Firewall constraint."""

    name: str
    kind: str
    description: str
    params: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class NSVIFViolation:
    """Concrete violation of an NSVIFConstraint."""

    constraint_name: str
    detail: str
    witness: CounterexampleWitness


@dataclass(frozen=True)
class NSVIFReport:
    """Aggregate report from NSVIFConstraintChecker."""

    passed: bool
    checked_count: int
    violations: tuple[NSVIFViolation, ...]


# ---------------------------------------------------------------------------
# 4. Unified PC2/PCAA Containment Certificate & Receipt Types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PC2VerificationReceipt:
    """Fail-closed verification receipt for a PC2/PCAA containment certificate."""

    verified: bool
    exit_code: int
    reject_reason: str
    latency_ms: float
    certificate_sha256: str
    immutable_rails_sha256: str
    witness_replay_passed: bool
    verified_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "verified": self.verified,
            "exit_code": self.exit_code,
            "reject_reason": self.reject_reason,
            "latency_ms": round(float(self.latency_ms), 4),
            "certificate_sha256": self.certificate_sha256,
            "immutable_rails_sha256": self.immutable_rails_sha256,
            "witness_replay_passed": self.witness_replay_passed,
            "verified_utc": self.verified_utc,
        }


@dataclass(frozen=True)
class PC2ContainmentCertificateV1:
    """Unified Proof-Carrying Capability-Containment Certificate (PC2/PCAA)."""

    schema_version: str
    certificate_type: str
    certificate_id: str
    subject_kind: str
    subject_id: str
    subject_sha256: str
    immutable_rails_sha256: str
    verified: bool
    exit_code: int
    obligations: tuple[dict[str, Any], ...]
    observed_effects: dict[str, Any]
    violations: tuple[dict[str, Any], ...]
    certificate_sha256: str
    created_utc: str
    declared_capabilities: tuple[str, ...] = ()
    golden_vectors: tuple[dict[str, Any], ...] = ()
    sub_certificates: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "certificate_type": self.certificate_type,
            "certificate_id": self.certificate_id,
            "subject_kind": self.subject_kind,
            "subject_id": self.subject_id,
            "subject_sha256": self.subject_sha256,
            "immutable_rails_sha256": self.immutable_rails_sha256,
            "verified": self.verified,
            "exit_code": self.exit_code,
            "obligations": [dict(o) for o in self.obligations],
            "observed_effects": dict(self.observed_effects),
            "violations": [dict(v) for v in self.violations],
            "certificate_sha256": self.certificate_sha256,
            "created_utc": self.created_utc,
            "declared_capabilities": list(self.declared_capabilities),
            "golden_vectors": [
                {"inputs": list(gv["inputs"]), "expected": gv["expected"]}
                for gv in self.golden_vectors
            ],
            "sub_certificates": [dict(sc) for sc in self.sub_certificates],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PC2ContainmentCertificateV1:
        return cls(
            schema_version=str(data["schema_version"]),
            certificate_type=str(data["certificate_type"]),
            certificate_id=str(data["certificate_id"]),
            subject_kind=str(data["subject_kind"]),
            subject_id=str(data["subject_id"]),
            subject_sha256=str(data["subject_sha256"]),
            immutable_rails_sha256=str(data["immutable_rails_sha256"]),
            verified=bool(data["verified"]),
            exit_code=int(data["exit_code"]),
            obligations=tuple(
                _normalize_pc2_obligation(o) for o in data.get("obligations", ())
            ),
            observed_effects=dict(data.get("observed_effects", {})),
            violations=tuple(dict(v) for v in data.get("violations", ())),
            certificate_sha256=str(data["certificate_sha256"]),
            created_utc=str(data.get("created_utc", "")),
            declared_capabilities=tuple(
                str(c) for c in data.get("declared_capabilities", ())
            ),
            golden_vectors=tuple(
                {"inputs": list(gv["inputs"]), "expected": gv["expected"]}
                for gv in data.get("golden_vectors", ())
            ),
            sub_certificates=tuple(dict(sc) for sc in data.get("sub_certificates", ())),
        )

    def to_capsule_leaf(self) -> dict[str, Any]:
        """Return a Contract 2 / Contract 3 compatible capsule leaf summary."""
        return {
            "schema_version": self.schema_version,
            "certificate_type": self.certificate_type,
            "certificate_id": self.certificate_id,
            "subject_kind": self.subject_kind,
            "subject_id": self.subject_id,
            "subject_sha256": self.subject_sha256,
            "immutable_rails_sha256": self.immutable_rails_sha256,
            "verified": self.verified,
            "exit_code": self.exit_code,
            "obligations": [dict(o) for o in self.obligations],
            "observed_effects": dict(self.observed_effects),
            "violations": [dict(v) for v in self.violations],
            "certificate_sha256": self.certificate_sha256,
            "obligations_count": len(self.obligations),
            "violations_count": len(self.violations),
            "created_utc": self.created_utc,
        }
