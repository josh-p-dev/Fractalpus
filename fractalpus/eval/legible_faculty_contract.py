"""Unified recursive LegibleFacultyContract schema, validator, and portable FacultyBundle.

Spans Mind, SmartScript, and Org scales with substrate-agnostic canonical JSON
serialization, SHA-256 tamper detection, and strict zero-harness/host-leakage
validation.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import math
import re
from typing import Any, Mapping

VALID_SCALES = frozenset({"mind", "smartscript", "org"})
VALID_OPERATORS = frozenset({"contains_any", "equals", "in", "gte"})

_HOST_PATH_PATTERNS = (
    re.compile(r"[A-Za-z]:\\"),
    re.compile(r"(?:^|[\s\"'])/(?:Users|home|var|etc|opt|root)/"),
)
_HARNESS_LEAK_TOKENS = (
    "antigravity",
    "claude_code",
    "codex_cli",
    "cursor_ide",
    "vscode_host",
    "anthropic_api_key",
    "openai_api_key",
    "openrouter_api_key",
    "bearer ",
)


def _assert_finite(value: Any, path: str = "value") -> None:
    """Recursively reject NaN/Inf floats fail-closed."""
    if isinstance(value, bool):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"Non-finite float at {path}: {value!r}")
    elif isinstance(value, Mapping):
        for k, v in value.items():
            _assert_finite(v, f"{path}.{k}")
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _assert_finite(item, f"{path}[{idx}]")


def _scan_non_finite(value: Any, path: str, violations: list[str]) -> None:
    """Collect validation violations for any NaN/Inf floats."""
    if isinstance(value, bool):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            violations.append(f"non_finite_float:{path}:{value!r}")
    elif isinstance(value, Mapping):
        for k, v in value.items():
            _scan_non_finite(v, f"{path}.{k}", violations)
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _scan_non_finite(item, f"{path}[{idx}]", violations)


def _canonical_sha256(payload: Any) -> str:
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class DecisionPredicate:
    """Substrate-agnostic deterministic decision predicate."""

    predicate_id: str
    match_field: str
    operator: str
    value: Any
    action: str = "flag"

    def evaluate(self, record: Mapping[str, Any]) -> bool:
        target = record.get(self.match_field)
        if self.operator == "equals":
            return str(target or "").lower() == str(self.value).lower()
        if self.operator == "in":
            allowed = {str(v).lower() for v in self.value} if isinstance(self.value, (list, tuple, set)) else set()
            return str(target or "").lower() in allowed
        if self.operator == "contains_any":
            haystack = (
                " ".join(str(x).lower() for x in target)
                if isinstance(target, (list, tuple, set))
                else str(target or "").lower()
            )
            needles = [str(v).lower() for v in self.value] if isinstance(self.value, (list, tuple)) else [str(self.value).lower()]
            return any(n and n in haystack for n in needles)
        if self.operator == "gte":
            if isinstance(target, bool) or isinstance(self.value, bool):
                return False
            try:
                t_val = float(target)
                v_val = float(self.value)
            except (TypeError, ValueError):
                return False
            if not (math.isfinite(t_val) and math.isfinite(v_val)):
                return False
            return t_val >= v_val
        return False

    def to_dict(self) -> dict[str, Any]:
        return {
            "predicate_id": self.predicate_id,
            "match_field": self.match_field,
            "operator": self.operator,
            "value": list(self.value) if isinstance(self.value, tuple) else self.value,
            "action": self.action,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DecisionPredicate:
        if not isinstance(data, Mapping):
            raise TypeError(f"DecisionPredicate must be a mapping, got {type(data).__name__}")
        val = data.get("value")
        _assert_finite(val, "predicate.value")
        return cls(
            predicate_id=str(data.get("predicate_id", "")).strip(),
            match_field=str(data.get("match_field", "")).strip(),
            operator=str(data.get("operator", "")).strip(),
            value=val,
            action=str(data.get("action", "flag")).strip() or "flag",
        )


@dataclass(frozen=True)
class LegibleFacultyContract:
    """Recursive substrate-agnostic faculty contract spanning mind, smartscript, and org scales."""

    contract_id: str
    name: str
    scale: str
    version: int
    description: str
    decision_predicates: tuple[DecisionPredicate, ...]
    evidence_dag_root: str
    evidence_node_ids: tuple[str, ...]
    uplift_receipt_digest: str
    child_contracts: tuple[LegibleFacultyContract, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)

    def evaluate_record(self, record: Mapping[str, Any]) -> str:
        """Evaluate predicates deterministically and return decided action."""
        for pred in self.decision_predicates:
            if pred.evaluate(record):
                return pred.action
        for child in self.child_contracts:
            child_action = child.evaluate_record(record)
            if child_action != "allow":
                return child_action
        return "allow"

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract_id": self.contract_id,
            "name": self.name,
            "scale": self.scale,
            "version": self.version,
            "description": self.description,
            "decision_predicates": [p.to_dict() for p in self.decision_predicates],
            "evidence_dag_root": self.evidence_dag_root,
            "evidence_node_ids": list(self.evidence_node_ids),
            "uplift_receipt_digest": self.uplift_receipt_digest,
            "child_contracts": [c.to_dict() for c in self.child_contracts],
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LegibleFacultyContract:
        if not isinstance(data, Mapping):
            raise TypeError(f"LegibleFacultyContract must be a mapping, got {type(data).__name__}")
        raw_version = data.get("version", 1)
        if isinstance(raw_version, bool) or not isinstance(raw_version, int):
            raise TypeError(f"Contract version must be an int, got {raw_version!r}")
        preds_raw = data.get("decision_predicates", ())
        if isinstance(preds_raw, (str, bytes, Mapping)) or not hasattr(preds_raw, "__iter__"):
            raise ValueError("decision_predicates must be a sequence")
        children_raw = data.get("child_contracts", ())
        if isinstance(children_raw, (str, bytes, Mapping)) or not hasattr(children_raw, "__iter__"):
            raise ValueError("child_contracts must be a sequence")
        nodes_raw = data.get("evidence_node_ids", ())
        if isinstance(nodes_raw, (str, bytes, Mapping)) or not hasattr(nodes_raw, "__iter__"):
            raise ValueError("evidence_node_ids must be a sequence")
        meta_raw = data.get("metadata", {})
        if meta_raw is None:
            meta_dict: dict[str, Any] = {}
        elif isinstance(meta_raw, Mapping):
            _assert_finite(meta_raw, "contract.metadata")
            meta_dict = dict(meta_raw)
        else:
            raise ValueError(f"metadata must be a mapping, got {type(meta_raw).__name__}")
        return cls(
            contract_id=str(data.get("contract_id", "")).strip(),
            name=str(data.get("name", "")).strip(),
            scale=str(data.get("scale", "")).strip(),
            version=raw_version,
            description=str(data.get("description", "")).strip(),
            decision_predicates=tuple(DecisionPredicate.from_dict(p) for p in preds_raw),
            evidence_dag_root=str(data.get("evidence_dag_root", "")).strip(),
            evidence_node_ids=tuple(str(n).strip() for n in nodes_raw),
            uplift_receipt_digest=str(data.get("uplift_receipt_digest", "")).strip(),
            child_contracts=tuple(cls.from_dict(c) for c in children_raw),
            metadata=meta_dict,
        )


@dataclass(frozen=True)
class FacultyBundle:
    """Portable substrate-agnostic faculty bundle with canonical SHA-256 integrity digest."""

    bundle_id: str
    contracts: tuple[LegibleFacultyContract, ...]
    evidence_dag_root: str
    schema_version: str = "LegibleFacultyBundleV1"
    integrity_digest: str = ""

    def _unsigned_payload(self) -> dict[str, Any]:
        return {
            "bundle_id": self.bundle_id,
            "schema_version": self.schema_version,
            "evidence_dag_root": self.evidence_dag_root,
            "contracts": [c.to_dict() for c in self.contracts],
        }

    def compute_digest(self) -> str:
        return _canonical_sha256(self._unsigned_payload())

    def with_computed_digest(self) -> FacultyBundle:
        return FacultyBundle(
            bundle_id=self.bundle_id,
            contracts=self.contracts,
            evidence_dag_root=self.evidence_dag_root,
            schema_version=self.schema_version,
            integrity_digest=self.compute_digest(),
        )

    def to_dict(self) -> dict[str, Any]:
        digest = self.integrity_digest or self.compute_digest()
        return {
            **self._unsigned_payload(),
            "integrity_digest": digest,
        }

    def serialize(self) -> str:
        """Serialize bundle to deterministic canonical JSON with SHA-256 integrity digest."""
        return json.dumps(
            self.to_dict(),
            indent=2,
            sort_keys=True,
            ensure_ascii=True,
            allow_nan=False,
        )

    @classmethod
    def deserialize(cls, raw_json: str, *, verify_digest: bool = True) -> FacultyBundle:
        """Deserialize portable JSON bundle and verify SHA-256 integrity digest."""
        data = json.loads(raw_json)
        if not isinstance(data, Mapping):
            raise TypeError("FacultyBundle JSON must be an object")
        contracts_raw = data.get("contracts", ())
        if isinstance(contracts_raw, (str, bytes, Mapping)) or not hasattr(contracts_raw, "__iter__"):
            raise ValueError("FacultyBundle contracts must be a sequence")
        bundle = cls(
            bundle_id=str(data.get("bundle_id", "")).strip(),
            schema_version=str(data.get("schema_version", "LegibleFacultyBundleV1")).strip(),
            evidence_dag_root=str(data.get("evidence_dag_root", "")).strip(),
            contracts=tuple(LegibleFacultyContract.from_dict(c) for c in contracts_raw),
            integrity_digest=str(data.get("integrity_digest", "")).strip(),
        )
        if verify_digest:
            expected = bundle.compute_digest()
            if not bundle.integrity_digest or bundle.integrity_digest != expected:
                raise ValueError(
                    f"FacultyBundle integrity digest mismatch: expected {expected}, got {bundle.integrity_digest!r}"
                )
        return bundle


@dataclass(frozen=True)
class ValidationResult:
    """Structured validation result for contracts and bundles."""

    valid: bool
    violations: tuple[str, ...]
    checked_contracts: int
    zero_harness_leakage: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "violations": list(self.violations),
            "checked_contracts": self.checked_contracts,
            "zero_harness_leakage": self.zero_harness_leakage,
        }


def _scan_for_leakage(value: Any, path: str, violations: list[str]) -> None:
    if isinstance(value, str):
        lowered = value.lower()
        for pat in _HOST_PATH_PATTERNS:
            if pat.search(value):
                violations.append(f"host_path_leakage:{path}")
                break
        for token in _HARNESS_LEAK_TOKENS:
            if token in lowered:
                violations.append(f"harness_or_secret_leakage:{path}:{token.strip()}")
                break
    elif isinstance(value, Mapping):
        for k, v in value.items():
            _scan_for_leakage(str(k), f"{path}.key({k})", violations)
            _scan_for_leakage(v, f"{path}.{k}", violations)
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _scan_for_leakage(item, f"{path}[{idx}]", violations)


def _validate_contract_recursive(
    contract: LegibleFacultyContract,
    violations: list[str],
    seen_ids: set[str],
) -> int:
    count = 1
    prefix = f"contract[{contract.contract_id or 'unnamed'}]"
    if not contract.contract_id:
        violations.append(f"{prefix}:missing_contract_id")
    elif contract.contract_id in seen_ids:
        violations.append(f"{prefix}:duplicate_contract_id")
    else:
        seen_ids.add(contract.contract_id)

    if not contract.name:
        violations.append(f"{prefix}:missing_name")
    if contract.scale not in VALID_SCALES:
        violations.append(f"{prefix}:invalid_scale:{contract.scale!r}")
    if isinstance(contract.version, bool) or not isinstance(contract.version, int) or contract.version < 1:
        violations.append(f"{prefix}:invalid_version:{contract.version!r}")
    if not contract.evidence_dag_root:
        violations.append(f"{prefix}:missing_evidence_dag_root")
    if not contract.evidence_node_ids:
        violations.append(f"{prefix}:missing_evidence_node_ids")
    if not contract.uplift_receipt_digest:
        violations.append(f"{prefix}:missing_uplift_receipt_digest")
    if not contract.decision_predicates and not contract.child_contracts:
        violations.append(f"{prefix}:empty_predicates_and_children")

    for pred in contract.decision_predicates:
        if not pred.predicate_id:
            violations.append(f"{prefix}:missing_predicate_id")
        if pred.operator not in VALID_OPERATORS:
            violations.append(f"{prefix}:invalid_predicate_operator:{pred.operator!r}")
        if not pred.match_field:
            violations.append(f"{prefix}:missing_predicate_match_field")
        if pred.operator == "gte":
            if isinstance(pred.value, bool):
                violations.append(f"{prefix}:invalid_gte_value:{pred.value!r}")
            else:
                try:
                    if not math.isfinite(float(pred.value)):
                        violations.append(f"{prefix}:non_finite_gte_value:{pred.value!r}")
                except (TypeError, ValueError):
                    violations.append(f"{prefix}:invalid_gte_value:{pred.value!r}")

    contract_dict = contract.to_dict()
    _scan_non_finite(contract_dict, prefix, violations)
    _scan_for_leakage(contract_dict, prefix, violations)

    for child in contract.child_contracts:
        count += _validate_contract_recursive(child, violations, seen_ids)
    return count


def validate_contract(contract: LegibleFacultyContract) -> ValidationResult:
    """Validate a single recursive LegibleFacultyContract."""
    violations: list[str] = []
    checked = _validate_contract_recursive(contract, violations, set())
    leakage_free = not any("leakage" in v for v in violations)
    return ValidationResult(
        valid=len(violations) == 0,
        violations=tuple(violations),
        checked_contracts=checked,
        zero_harness_leakage=leakage_free,
    )


def validate_bundle(bundle: FacultyBundle) -> ValidationResult:
    """Validate a portable FacultyBundle including digest integrity and zero harness leakage."""
    violations: list[str] = []
    if not bundle.bundle_id:
        violations.append("bundle:missing_bundle_id")
    if not bundle.evidence_dag_root:
        violations.append("bundle:missing_evidence_dag_root")
    if not bundle.contracts:
        violations.append("bundle:empty_contracts")

    expected_digest = bundle.compute_digest()
    if bundle.integrity_digest and bundle.integrity_digest != expected_digest:
        violations.append("bundle:integrity_digest_mismatch")

    seen_ids: set[str] = set()
    checked = 0
    for contract in bundle.contracts:
        checked += _validate_contract_recursive(contract, violations, seen_ids)

    leakage_free = not any("leakage" in v for v in violations)
    return ValidationResult(
        valid=len(violations) == 0,
        violations=tuple(violations),
        checked_contracts=checked,
        zero_harness_leakage=leakage_free,
    )
