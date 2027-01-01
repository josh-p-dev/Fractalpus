"""Deterministic reproducibility & SHA-384 receipt verifier for RSI experiments.

Provides:
- Canonical JSON serialization (sorted keys, compact separators, ASCII, no NaN/Inf)
  and constant-time SHA-384 digest binding over ``(hypothesis, config, inputs, receipt)``.
- Strict finite numeric validation delegating to ``fractalpus.rsi.experiment._require_finite_float``.
- Immutable ``VerificationFinding``, ``ExperimentReproReceipt``, and ``ReproVerificationReport``.
- ``build_repro_receipt``, ``verify_receipt_binding``, and ``verify_experiment_reproducibility``.
- CLI ``main()`` supporting binding-only verification and full deterministic replay.

Pure Python 3.10+ standard library core.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.rsi.experiment import (
    VALID_VERDICTS,
    ExperimentReceipt,
    ExperimentScientist,
    PreRegisteredHypothesis,
    _load_benchmark_input,
    _require_finite_float,
)
from fractalpus.rsi.telemetry_miner import TraceBundle

REPRO_RECEIPT_SCHEMA_VERSION = "ExperimentReproReceiptV1"
SHA384_HEX_LEN = 96
DEFAULT_FLOAT_TOLERANCE = 1e-12

_HEX_CHARS = frozenset("0123456789abcdefABCDEF")

_EXACT_RECEIPT_FIELDS = (
    "hypothesis_id",
    "hypothesis_hash",
    "pre_registered_utc",
    "seed",
    "num_pairs",
    "wins",
    "losses",
    "ties",
    "verdict",
)

_FLOAT_RECEIPT_FIELDS = (
    "final_e_value",
    "demotion_e_value",
    "p_anytime",
    "effect_size",
)

_REQUIRED_RECEIPT_FIELDS = (
    "hypothesis_id",
    "hypothesis_hash",
    "pre_registered_utc",
    "evaluated_utc",
    "seed",
    "num_pairs",
    "wins",
    "losses",
    "ties",
    "betting_martingale_trajectory",
    "final_e_value",
    "demotion_e_value",
    "p_anytime",
    "effect_size",
    "ci_95",
    "verdict",
    "provenance_sha256",
)

_REQUIRED_HYPOTHESIS_FIELDS = (
    "hypothesis_id",
    "title",
    "null_hypothesis",
    "alternative_hypothesis",
    "alpha",
    "p1",
    "seed",
    "pre_registered_utc",
    "hypothesis_hash",
)

__all__ = [
    "DEFAULT_FLOAT_TOLERANCE",
    "REPRO_RECEIPT_SCHEMA_VERSION",
    "SHA384_HEX_LEN",
    "ExperimentReproReceipt",
    "ReproVerificationReport",
    "VerificationFinding",
    "build_repro_receipt",
    "canonical_json_bytes",
    "compute_binding_sha384",
    "compute_inputs_sha384",
    "compute_sha384",
    "main",
    "require_finite_float",
    "verify_experiment_reproducibility",
    "verify_receipt_binding",
]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def require_finite_float(value: Any, *, field_name: str = "value") -> float:
    """Strict numeric validation delegating to ``experiment._require_finite_float``."""
    return _require_finite_float(value, field_name=field_name)


def _is_valid_hex_digest(value: Any, length: int) -> bool:
    return isinstance(value, str) and len(value) == length and all(ch in _HEX_CHARS for ch in value)


def _normalize_for_canonical_json(value: Any, *, field_name: str = "value") -> Any:
    """Recursively normalize values for canonical JSON and reject NaN/Inf or non-str keys."""
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return require_finite_float(value, field_name=field_name)
    if isinstance(value, Mapping):
        normalized: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError(f"non_string_key_{field_name}: expected str key, got {type(key).__name__}")
            normalized[key] = _normalize_for_canonical_json(item, field_name=f"{field_name}.{key}")
        return normalized
    if hasattr(value, "to_dict") and callable(value.to_dict):
        return _normalize_for_canonical_json(value.to_dict(), field_name=field_name)
    if isinstance(value, (list, tuple)):
        return [
            _normalize_for_canonical_json(item, field_name=f"{field_name}[{idx}]")
            for idx, item in enumerate(value)
        ]
    raise TypeError(f"unsupported_type_{field_name}: {type(value).__name__}")


def canonical_json_bytes(payload: Any) -> bytes:
    """Serialize ``payload`` to deterministic canonical UTF-8 JSON bytes."""
    normalized = _normalize_for_canonical_json(payload, field_name="payload")
    return json.dumps(
        normalized,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("utf-8")


def compute_sha384(payload: Any) -> str:
    """Compute SHA-384 hex digest of the canonical JSON representation of ``payload``."""
    return hashlib.sha384(canonical_json_bytes(payload)).hexdigest()


def _serialize_dataset(data: TraceBundle | Sequence[Any], *, field_name: str) -> Any:
    if isinstance(data, TraceBundle):
        return _normalize_for_canonical_json(data.to_dict(), field_name=field_name)
    if isinstance(data, (str, bytes)) or not isinstance(data, Sequence):
        raise TypeError(f"{field_name} must be a TraceBundle or sequence, got {type(data).__name__}")
    return _normalize_for_canonical_json(list(data), field_name=field_name)


def compute_inputs_sha384(
    baseline: TraceBundle | Sequence[Any],
    candidate: TraceBundle | Sequence[Any],
) -> str:
    """Compute SHA-384 digest binding both baseline and candidate input datasets."""
    payload = {
        "baseline": _serialize_dataset(baseline, field_name="baseline"),
        "candidate": _serialize_dataset(candidate, field_name="candidate"),
    }
    return compute_sha384(payload)


def _as_mapping(obj: Any, *, field_name: str) -> dict[str, Any]:
    if isinstance(obj, Mapping):
        return dict(obj)
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        result = obj.to_dict()
        if isinstance(result, Mapping):
            return dict(result)
    raise TypeError(f"{field_name} must be a Mapping or expose to_dict(), got {type(obj).__name__}")


def compute_binding_sha384(
    *,
    hypothesis: PreRegisteredHypothesis | Mapping[str, Any],
    config: Mapping[str, Any],
    inputs_digest_sha384: str,
    receipt: ExperimentReceipt | Mapping[str, Any],
    schema_version: str = REPRO_RECEIPT_SCHEMA_VERSION,
) -> str:
    """Compute SHA-384 binding digest over schema, hypothesis, config, inputs, and receipt."""
    payload = {
        "schema_version": schema_version,
        "hypothesis": _as_mapping(hypothesis, field_name="hypothesis"),
        "config": dict(config) if isinstance(config, Mapping) else {},
        "inputs_digest_sha384": inputs_digest_sha384,
        "receipt": _as_mapping(receipt, field_name="receipt"),
    }
    return compute_sha384(payload)


@dataclass(frozen=True)
class VerificationFinding:
    """Structured finding emitted by reproducibility or binding verification."""

    code: str
    severity: str
    field: str
    message: str
    expected: Any = None
    actual: Any = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "field": self.field,
            "message": self.message,
            "expected": self.expected,
            "actual": self.actual,
        }


@dataclass(frozen=True)
class ExperimentReproReceipt:
    """Immutable SHA-384-bound reproducibility receipt for a paired RSI experiment."""

    schema_version: str
    hypothesis: dict[str, Any]
    config: dict[str, Any]
    inputs_digest_sha384: str
    receipt: dict[str, Any]
    binding_sha384: str
    created_utc: str = field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "hypothesis": _normalize_for_canonical_json(self.hypothesis, field_name="hypothesis"),
            "config": _normalize_for_canonical_json(self.config, field_name="config"),
            "inputs_digest_sha384": self.inputs_digest_sha384,
            "receipt": _normalize_for_canonical_json(self.receipt, field_name="receipt"),
            "binding_sha384": self.binding_sha384,
            "created_utc": self.created_utc,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ExperimentReproReceipt:
        if not isinstance(data, Mapping):
            raise TypeError(f"ExperimentReproReceipt.from_dict expects Mapping, got {type(data).__name__}")
        return cls(
            schema_version=data.get("schema_version", ""),
            hypothesis=dict(data["hypothesis"]) if isinstance(data.get("hypothesis"), Mapping) else {},
            config=dict(data["config"]) if isinstance(data.get("config"), Mapping) else {},
            inputs_digest_sha384=data.get("inputs_digest_sha384", ""),
            receipt=dict(data["receipt"]) if isinstance(data.get("receipt"), Mapping) else {},
            binding_sha384=data.get("binding_sha384", ""),
            created_utc=str(data.get("created_utc", "")),
        )


@dataclass(frozen=True)
class ReproVerificationReport:
    """Immutable report returned by binding and full reproducibility verifiers."""

    passed: bool
    findings: tuple[VerificationFinding, ...]
    expected_sha384: str | None = None
    actual_sha384: str | None = None
    replay_matches: bool | None = None
    schema_version: str = REPRO_RECEIPT_SCHEMA_VERSION
    checked_utc: str = field(default_factory=_utc_now_iso)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "findings": [f.to_dict() for f in self.findings],
            "expected_sha384": self.expected_sha384,
            "actual_sha384": self.actual_sha384,
            "replay_matches": self.replay_matches,
            "schema_version": self.schema_version,
            "checked_utc": self.checked_utc,
            "metadata": dict(self.metadata),
        }


def build_repro_receipt(
    hypothesis: PreRegisteredHypothesis | Mapping[str, Any],
    baseline: TraceBundle | Sequence[Any],
    candidate: TraceBundle | Sequence[Any],
    receipt: ExperimentReceipt | Mapping[str, Any],
    *,
    config: Mapping[str, Any] | None = None,
    created_utc: str | None = None,
) -> ExperimentReproReceipt:
    """Build an immutable ``ExperimentReproReceipt`` bound by SHA-384."""
    hyp_dict = _normalize_for_canonical_json(
        _as_mapping(hypothesis, field_name="hypothesis"),
        field_name="hypothesis",
    )
    cfg_dict = _normalize_for_canonical_json(
        dict(config) if config is not None else {},
        field_name="config",
    )
    rcpt_dict = _normalize_for_canonical_json(
        _as_mapping(receipt, field_name="receipt"),
        field_name="receipt",
    )
    inputs_digest = compute_inputs_sha384(baseline, candidate)
    binding_digest = compute_binding_sha384(
        hypothesis=hyp_dict,
        config=cfg_dict,
        inputs_digest_sha384=inputs_digest,
        receipt=rcpt_dict,
        schema_version=REPRO_RECEIPT_SCHEMA_VERSION,
    )
    return ExperimentReproReceipt(
        schema_version=REPRO_RECEIPT_SCHEMA_VERSION,
        hypothesis=hyp_dict,
        config=cfg_dict,
        inputs_digest_sha384=inputs_digest,
        receipt=rcpt_dict,
        binding_sha384=binding_digest,
        created_utc=created_utc or _utc_now_iso(),
    )


def _validate_receipt_mapping(rcpt: Mapping[str, Any], findings: list[VerificationFinding]) -> bool:
    ok = True
    for req_field in _REQUIRED_RECEIPT_FIELDS:
        if req_field not in rcpt or rcpt[req_field] is None:
            findings.append(
                VerificationFinding(
                    code="MISSING_FIELD",
                    severity="error",
                    field=f"receipt.{req_field}",
                    message=f"Required receipt field '{req_field}' is missing or null.",
                )
            )
            ok = False

    if "verdict" in rcpt and rcpt["verdict"] is not None and rcpt["verdict"] not in VALID_VERDICTS:
        findings.append(
            VerificationFinding(
                code="INVALID_VERDICT",
                severity="error",
                field="receipt.verdict",
                message=f"Invalid verdict {rcpt['verdict']!r}.",
                expected=sorted(VALID_VERDICTS),
                actual=rcpt["verdict"],
            )
        )
        ok = False

    for int_field in ("seed", "num_pairs", "wins", "losses", "ties"):
        if int_field in rcpt and rcpt[int_field] is not None:
            val = rcpt[int_field]
            if isinstance(val, bool) or not isinstance(val, int) or (int_field != "seed" and val < 0):
                findings.append(
                    VerificationFinding(
                        code="INVALID_INTEGER_FIELD",
                        severity="error",
                        field=f"receipt.{int_field}",
                        message=f"Field 'receipt.{int_field}' must be a valid integer.",
                        actual=repr(val),
                    )
                )
                ok = False

    for flt_field in _FLOAT_RECEIPT_FIELDS:
        if flt_field in rcpt and rcpt[flt_field] is not None:
            try:
                require_finite_float(rcpt[flt_field], field_name=flt_field)
            except ValueError as exc:
                findings.append(
                    VerificationFinding(
                        code="NON_FINITE_OR_INVALID_NUMBER",
                        severity="error",
                        field=f"receipt.{flt_field}",
                        message=str(exc),
                        actual=repr(rcpt[flt_field]),
                    )
                )
                ok = False

    if "ci_95" in rcpt and rcpt["ci_95"] is not None:
        ci = rcpt["ci_95"]
        if isinstance(ci, (str, bytes)) or not isinstance(ci, Sequence) or len(ci) != 2:
            findings.append(
                VerificationFinding(
                    code="INVALID_FIELD_TYPE",
                    severity="error",
                    field="receipt.ci_95",
                    message="receipt.ci_95 must be a 2-item sequence.",
                    actual=repr(ci),
                )
            )
            ok = False
        else:
            for idx, item in enumerate(ci):
                try:
                    require_finite_float(item, field_name=f"ci_95[{idx}]")
                except ValueError as exc:
                    findings.append(
                        VerificationFinding(
                            code="NON_FINITE_OR_INVALID_NUMBER",
                            severity="error",
                            field=f"receipt.ci_95[{idx}]",
                            message=str(exc),
                            actual=repr(item),
                        )
                    )
                    ok = False

    if "betting_martingale_trajectory" in rcpt and rcpt["betting_martingale_trajectory"] is not None:
        traj = rcpt["betting_martingale_trajectory"]
        if isinstance(traj, (str, bytes)) or not isinstance(traj, Sequence):
            findings.append(
                VerificationFinding(
                    code="INVALID_FIELD_TYPE",
                    severity="error",
                    field="receipt.betting_martingale_trajectory",
                    message="receipt.betting_martingale_trajectory must be a sequence.",
                    actual=repr(traj),
                )
            )
            ok = False
        else:
            for idx, item in enumerate(traj):
                try:
                    require_finite_float(item, field_name=f"betting_martingale_trajectory[{idx}]")
                except ValueError as exc:
                    findings.append(
                        VerificationFinding(
                            code="NON_FINITE_OR_INVALID_NUMBER",
                            severity="error",
                            field=f"receipt.betting_martingale_trajectory[{idx}]",
                            message=str(exc),
                            actual=repr(item),
                        )
                    )
                    ok = False

    return ok


def verify_receipt_binding(
    repro_receipt: ExperimentReproReceipt | Mapping[str, Any],
) -> ReproVerificationReport:
    """Validate structure, embedded SHA-256 hashes, and constant-time SHA-384 binding."""
    findings: list[VerificationFinding] = []
    if isinstance(repro_receipt, ExperimentReproReceipt):
        raw = {
            "schema_version": repro_receipt.schema_version,
            "hypothesis": repro_receipt.hypothesis,
            "config": repro_receipt.config,
            "inputs_digest_sha384": repro_receipt.inputs_digest_sha384,
            "receipt": repro_receipt.receipt,
            "binding_sha384": repro_receipt.binding_sha384,
            "created_utc": repro_receipt.created_utc,
        }
    elif isinstance(repro_receipt, Mapping):
        raw = dict(repro_receipt)
    else:
        findings.append(
            VerificationFinding(
                code="INVALID_FIELD_TYPE",
                severity="error",
                field="repro_receipt",
                message=f"Expected ExperimentReproReceipt or Mapping, got {type(repro_receipt).__name__}.",
            )
        )
        return ReproVerificationReport(passed=False, findings=tuple(findings))

    schema_version = raw.get("schema_version")
    if not schema_version:
        findings.append(
            VerificationFinding(
                code="MISSING_FIELD",
                severity="error",
                field="schema_version",
                message="Required field 'schema_version' is missing.",
            )
        )
    elif schema_version != REPRO_RECEIPT_SCHEMA_VERSION:
        findings.append(
            VerificationFinding(
                code="INVALID_SCHEMA_VERSION",
                severity="error",
                field="schema_version",
                message=f"Unsupported schema_version {schema_version!r}.",
                expected=REPRO_RECEIPT_SCHEMA_VERSION,
                actual=schema_version,
            )
        )

    for digest_field in ("inputs_digest_sha384", "binding_sha384"):
        val = raw.get(digest_field)
        if not val:
            findings.append(
                VerificationFinding(
                    code="MISSING_FIELD",
                    severity="error",
                    field=digest_field,
                    message=f"Required field '{digest_field}' is missing.",
                )
            )
        elif not _is_valid_hex_digest(val, SHA384_HEX_LEN):
            findings.append(
                VerificationFinding(
                    code="INVALID_DIGEST_FORMAT",
                    severity="error",
                    field=digest_field,
                    message=f"Field '{digest_field}' must be a {SHA384_HEX_LEN}-char hex SHA-384 digest.",
                    actual=val,
                )
            )

    hyp_raw = raw.get("hypothesis")
    if not isinstance(hyp_raw, Mapping) or not hyp_raw:
        findings.append(
            VerificationFinding(
                code="MISSING_FIELD",
                severity="error",
                field="hypothesis",
                message="Required mapping field 'hypothesis' is missing or empty.",
            )
        )
    else:
        hyp_missing = False
        for req_h in _REQUIRED_HYPOTHESIS_FIELDS:
            if req_h not in hyp_raw or hyp_raw[req_h] is None:
                findings.append(
                    VerificationFinding(
                        code="MISSING_FIELD",
                        severity="error",
                        field=f"hypothesis.{req_h}",
                        message=f"Required hypothesis field '{req_h}' is missing or null.",
                    )
                )
                hyp_missing = True
        if not hyp_missing:
            try:
                hyp_obj = PreRegisteredHypothesis.from_dict(hyp_raw)
                expected_h_hash = hyp_obj.compute_hash()
                if not hmac.compare_digest(expected_h_hash.lower(), str(hyp_obj.hypothesis_hash).lower()):
                    findings.append(
                        VerificationFinding(
                            code="HYPOTHESIS_HASH_MISMATCH",
                            severity="error",
                            field="hypothesis.hypothesis_hash",
                            message="Embedded hypothesis SHA-256 hash does not match hypothesis payload.",
                            expected=expected_h_hash,
                            actual=hyp_obj.hypothesis_hash,
                        )
                    )
            except (TypeError, ValueError) as exc:
                findings.append(
                    VerificationFinding(
                        code="INVALID_HYPOTHESIS",
                        severity="error",
                        field="hypothesis",
                        message=str(exc),
                    )
                )

    rcpt_raw = raw.get("receipt")
    if not isinstance(rcpt_raw, Mapping) or not rcpt_raw:
        findings.append(
            VerificationFinding(
                code="MISSING_FIELD",
                severity="error",
                field="receipt",
                message="Required mapping field 'receipt' is missing or empty.",
            )
        )
    else:
        rcpt_fields_ok = _validate_receipt_mapping(rcpt_raw, findings)
        if rcpt_fields_ok:
            try:
                rcpt_obj = ExperimentReceipt.from_dict(rcpt_raw)
                expected_prov = rcpt_obj.compute_provenance_sha256()
                if not hmac.compare_digest(expected_prov.lower(), str(rcpt_obj.provenance_sha256).lower()):
                    findings.append(
                        VerificationFinding(
                            code="RECEIPT_PROVENANCE_MISMATCH",
                            severity="error",
                            field="receipt.provenance_sha256",
                            message="Embedded receipt provenance SHA-256 does not match receipt payload.",
                            expected=expected_prov,
                            actual=rcpt_obj.provenance_sha256,
                        )
                    )
            except (TypeError, ValueError) as exc:
                findings.append(
                    VerificationFinding(
                        code="INVALID_RECEIPT",
                        severity="error",
                        field="receipt",
                        message=str(exc),
                    )
                )

    expected_sha384 = raw.get("binding_sha384") if isinstance(raw.get("binding_sha384"), str) else None
    actual_sha384: str | None = None
    if isinstance(hyp_raw, Mapping) and isinstance(rcpt_raw, Mapping) and isinstance(raw.get("inputs_digest_sha384"), str):
        try:
            cfg = raw.get("config") if isinstance(raw.get("config"), Mapping) else {}
            actual_sha384 = compute_binding_sha384(
                hypothesis=hyp_raw,
                config=cfg,
                inputs_digest_sha384=raw["inputs_digest_sha384"],
                receipt=rcpt_raw,
                schema_version=str(schema_version or REPRO_RECEIPT_SCHEMA_VERSION),
            )
            if expected_sha384 and _is_valid_hex_digest(expected_sha384, SHA384_HEX_LEN) and not hmac.compare_digest(
                expected_sha384.lower(), actual_sha384.lower()
            ):
                findings.append(
                    VerificationFinding(
                        code="BINDING_SHA384_MISMATCH",
                        severity="error",
                        field="binding_sha384",
                        message="Computed SHA-384 binding digest does not match recorded binding_sha384.",
                        expected=expected_sha384,
                        actual=actual_sha384,
                    )
                )
        except (TypeError, ValueError) as exc:
            findings.append(
                VerificationFinding(
                    code="NON_FINITE_OR_INVALID_NUMBER",
                    severity="error",
                    field="binding_sha384",
                    message=str(exc),
                )
            )

    return ReproVerificationReport(
        passed=not any(f.severity == "error" for f in findings),
        findings=tuple(findings),
        expected_sha384=expected_sha384,
        actual_sha384=actual_sha384,
        replay_matches=None,
    )


def _compare_receipts(
    expected: Mapping[str, Any],
    replayed: Mapping[str, Any],
    *,
    float_tolerance: float,
    findings: list[VerificationFinding],
) -> bool:
    matches = True
    for fld in _EXACT_RECEIPT_FIELDS:
        exp_val = expected.get(fld)
        act_val = replayed.get(fld)
        if exp_val != act_val:
            findings.append(
                VerificationFinding(
                    code="REPLAY_FIELD_MISMATCH",
                    severity="error",
                    field=f"receipt.{fld}",
                    message=f"Replayed value for 'receipt.{fld}' does not match expected receipt.",
                    expected=exp_val,
                    actual=act_val,
                )
            )
            matches = False

    for fld in _FLOAT_RECEIPT_FIELDS:
        try:
            exp_f = require_finite_float(expected.get(fld), field_name=f"expected.{fld}")
            act_f = require_finite_float(replayed.get(fld), field_name=f"replayed.{fld}")
        except ValueError as exc:
            findings.append(
                VerificationFinding(
                    code="NON_FINITE_OR_INVALID_NUMBER",
                    severity="error",
                    field=f"receipt.{fld}",
                    message=str(exc),
                )
            )
            matches = False
            continue
        if abs(exp_f - act_f) > float_tolerance:
            findings.append(
                VerificationFinding(
                    code="REPLAY_FLOAT_MISMATCH",
                    severity="error",
                    field=f"receipt.{fld}",
                    message=f"Replayed float 'receipt.{fld}' exceeds tolerance {float_tolerance}.",
                    expected=exp_f,
                    actual=act_f,
                )
            )
            matches = False

    exp_ci = expected.get("ci_95")
    act_ci = replayed.get("ci_95")
    if (
        isinstance(exp_ci, Sequence)
        and isinstance(act_ci, Sequence)
        and not isinstance(exp_ci, (str, bytes))
        and not isinstance(act_ci, (str, bytes))
        and len(exp_ci) == 2
        and len(act_ci) == 2
    ):
        for idx in range(2):
            try:
                ef = require_finite_float(exp_ci[idx], field_name=f"expected.ci_95[{idx}]")
                af = require_finite_float(act_ci[idx], field_name=f"replayed.ci_95[{idx}]")
                if abs(ef - af) > float_tolerance:
                    findings.append(
                        VerificationFinding(
                            code="REPLAY_FLOAT_MISMATCH",
                            severity="error",
                            field=f"receipt.ci_95[{idx}]",
                            message=f"Replayed ci_95[{idx}] exceeds tolerance {float_tolerance}.",
                            expected=ef,
                            actual=af,
                        )
                    )
                    matches = False
            except ValueError as exc:
                findings.append(
                    VerificationFinding(
                        code="NON_FINITE_OR_INVALID_NUMBER",
                        severity="error",
                        field=f"receipt.ci_95[{idx}]",
                        message=str(exc),
                    )
                )
                matches = False
    else:
        findings.append(
            VerificationFinding(
                code="REPLAY_FIELD_MISMATCH",
                severity="error",
                field="receipt.ci_95",
                message="ci_95 structure mismatch between expected and replayed receipts.",
                expected=exp_ci,
                actual=act_ci,
            )
        )
        matches = False

    exp_traj = expected.get("betting_martingale_trajectory")
    act_traj = replayed.get("betting_martingale_trajectory")
    if (
        isinstance(exp_traj, Sequence)
        and isinstance(act_traj, Sequence)
        and not isinstance(exp_traj, (str, bytes))
        and not isinstance(act_traj, (str, bytes))
        and len(exp_traj) == len(act_traj)
    ):
        for idx, (e_item, a_item) in enumerate(zip(exp_traj, act_traj)):
            try:
                ef = require_finite_float(e_item, field_name=f"expected.trajectory[{idx}]")
                af = require_finite_float(a_item, field_name=f"replayed.trajectory[{idx}]")
                if abs(ef - af) > float_tolerance:
                    findings.append(
                        VerificationFinding(
                            code="REPLAY_FLOAT_MISMATCH",
                            severity="error",
                            field=f"receipt.betting_martingale_trajectory[{idx}]",
                            message=f"Replayed trajectory[{idx}] exceeds tolerance {float_tolerance}.",
                            expected=ef,
                            actual=af,
                        )
                    )
                    matches = False
            except ValueError as exc:
                findings.append(
                    VerificationFinding(
                        code="NON_FINITE_OR_INVALID_NUMBER",
                        severity="error",
                        field=f"receipt.betting_martingale_trajectory[{idx}]",
                        message=str(exc),
                    )
                )
                matches = False
    else:
        findings.append(
            VerificationFinding(
                code="REPLAY_FIELD_MISMATCH",
                severity="error",
                field="receipt.betting_martingale_trajectory",
                message="Trajectory length/type mismatch between expected and replayed receipts.",
                expected=len(exp_traj) if isinstance(exp_traj, Sequence) else type(exp_traj).__name__,
                actual=len(act_traj) if isinstance(act_traj, Sequence) else type(act_traj).__name__,
            )
        )
        matches = False

    return matches


def verify_experiment_reproducibility(
    hypothesis: PreRegisteredHypothesis | Mapping[str, Any],
    baseline: TraceBundle | Sequence[Any],
    candidate: TraceBundle | Sequence[Any],
    expected_receipt: ExperimentReceipt | Mapping[str, Any],
    *,
    config: Mapping[str, Any] | None = None,
    repro_receipt: ExperimentReproReceipt | Mapping[str, Any] | None = None,
    expected_binding_sha384: str | None = None,
    scorer: Callable[[Any], float] | None = None,
    blind_assignments: bool = True,
    float_tolerance: float = DEFAULT_FLOAT_TOLERANCE,
    replay_fn: Callable[..., ExperimentReceipt | Mapping[str, Any]] | None = None,
) -> ReproVerificationReport:
    """Re-run deterministic paired evaluation and verify outputs + SHA-384 binding."""
    tol = require_finite_float(float_tolerance, field_name="float_tolerance")
    if tol < 0.0:
        raise ValueError(f"float_tolerance must be >= 0, got {float_tolerance!r}")

    findings: list[VerificationFinding] = []
    hyp_obj = hypothesis if isinstance(hypothesis, PreRegisteredHypothesis) else PreRegisteredHypothesis.from_dict(hypothesis)
    exp_dict = _as_mapping(expected_receipt, field_name="expected_receipt")
    cfg_dict = dict(config) if config is not None else {}

    if repro_receipt is not None:
        binding_report = verify_receipt_binding(repro_receipt)
        findings.extend(binding_report.findings)
        rr_dict = repro_receipt.to_dict() if isinstance(repro_receipt, ExperimentReproReceipt) else dict(repro_receipt)
        actual_inputs_sha384 = compute_inputs_sha384(baseline, candidate)
        recorded_inputs_sha384 = str(rr_dict.get("inputs_digest_sha384", ""))
        if _is_valid_hex_digest(recorded_inputs_sha384, SHA384_HEX_LEN) and not hmac.compare_digest(
            recorded_inputs_sha384.lower(), actual_inputs_sha384.lower()
        ):
            findings.append(
                VerificationFinding(
                    code="INPUTS_SHA384_MISMATCH",
                    severity="error",
                    field="inputs_digest_sha384",
                    message="Current baseline/candidate inputs digest does not match recorded inputs_digest_sha384.",
                    expected=recorded_inputs_sha384,
                    actual=actual_inputs_sha384,
                )
            )
    else:
        actual_inputs_sha384 = compute_inputs_sha384(baseline, candidate)

    actual_binding = compute_binding_sha384(
        hypothesis=hyp_obj,
        config=cfg_dict,
        inputs_digest_sha384=actual_inputs_sha384,
        receipt=exp_dict,
        schema_version=REPRO_RECEIPT_SCHEMA_VERSION,
    )
    if expected_binding_sha384 is not None and not hmac.compare_digest(
        expected_binding_sha384.lower(), actual_binding.lower()
    ):
        findings.append(
            VerificationFinding(
                code="BINDING_SHA384_MISMATCH",
                severity="error",
                field="binding_sha384",
                message="Expected binding SHA-384 does not match computed binding SHA-384.",
                expected=expected_binding_sha384,
                actual=actual_binding,
            )
        )

    if replay_fn is not None:
        replayed_obj = replay_fn(
            hyp_obj,
            baseline,
            candidate,
            scorer=scorer,
            blind_assignments=blind_assignments,
        )
    else:
        replayed_obj = ExperimentScientist().evaluate_paired_blind(
            hyp_obj,
            baseline,
            candidate,
            scorer=scorer,
            blind_assignments=blind_assignments,
            evaluated_utc=str(exp_dict.get("evaluated_utc", "")),
            notes=str(exp_dict.get("notes", "")),
        )
    replayed_dict = _as_mapping(replayed_obj, field_name="replayed_receipt")
    replay_matches = _compare_receipts(exp_dict, replayed_dict, float_tolerance=tol, findings=findings)

    return ReproVerificationReport(
        passed=not any(f.severity == "error" for f in findings),
        findings=tuple(findings),
        expected_sha384=expected_binding_sha384
        or (
            (repro_receipt.binding_sha384 if isinstance(repro_receipt, ExperimentReproReceipt) else repro_receipt.get("binding_sha384"))
            if repro_receipt is not None
            else actual_binding
        ),
        actual_sha384=actual_binding,
        replay_matches=replay_matches,
        metadata={"inputs_digest_sha384": actual_inputs_sha384, "float_tolerance": tol},
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify ExperimentReproReceipt SHA-384 binding and optional deterministic replay."
    )
    parser.add_argument("--repro-receipt", type=Path, required=True, help="Path to ExperimentReproReceipt JSON.")
    parser.add_argument("--baseline", type=Path, default=None, help="Optional baseline TraceBundle or JSON list.")
    parser.add_argument("--candidate", type=Path, default=None, help="Optional candidate TraceBundle or JSON list.")
    parser.add_argument(
        "--tolerance",
        type=float,
        default=DEFAULT_FLOAT_TOLERANCE,
        help="Absolute float tolerance for replay comparisons.",
    )
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if (args.baseline is None) != (args.candidate is None):
        print("error: --baseline and --candidate must both be provided for full replay.", file=sys.stderr)
        return 2

    try:
        raw_data = json.loads(args.repro_receipt.read_text(encoding="utf-8"))
        repro_receipt = ExperimentReproReceipt.from_dict(raw_data)
    except (OSError, ValueError, TypeError) as exc:
        print(json.dumps({"passed": False, "error": str(exc)}))
        return 1

    if args.baseline is not None and args.candidate is not None:
        try:
            baseline = _load_benchmark_input(args.baseline)
            candidate = _load_benchmark_input(args.candidate)
            report = verify_experiment_reproducibility(
                repro_receipt.hypothesis,
                baseline,
                candidate,
                repro_receipt.receipt,
                config=repro_receipt.config,
                repro_receipt=repro_receipt,
                float_tolerance=args.tolerance,
            )
        except (OSError, ValueError, TypeError) as exc:
            print(json.dumps({"passed": False, "error": str(exc)}))
            return 1
    else:
        report = verify_receipt_binding(repro_receipt)

    print(json.dumps(report.to_dict(), sort_keys=True, allow_nan=False))
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
