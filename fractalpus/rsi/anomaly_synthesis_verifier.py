"""Deterministic anomaly classification & SHA-384 synthesis receipt verifier for RSI.

Provides:
- Canonical JSON serialization (sorted keys, compact separators, ASCII, no NaN/Inf)
  and constant-time SHA-384 digest verification.
- Deterministic anomaly severity classification from ``score / threshold``.
- Immutable ``VerificationFinding``, ``SynthesisReceipt``, and ``SynthesisVerificationReport``.
- ``build_synthesis_receipt``, ``verify_synthesis_receipt``, and ``verify_synthesis_determinism``.
- CLI ``main()`` supporting ``--receipt`` and ``--verify``.

Pure Python 3.10+ standard library core.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import math
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.rsi.anomaly_and_synthesis import (
    AnomalyEvent,
    validate_identifier,
)

SYNTHESIS_RECEIPT_SCHEMA_VERSION = "AnomalySynthesisReceiptV1"
SHA384_HEX_LEN = 96
VALID_SEVERITIES: tuple[str, ...] = ("low", "medium", "high", "critical")

_HEX_CHARS = frozenset("0123456789abcdefABCDEF")
_EPHEMERAL_KEYS = frozenset({"created_at", "expires_at", "uuid", "filename", "verified_utc"})

__all__ = [
    "SHA384_HEX_LEN",
    "SYNTHESIS_RECEIPT_SCHEMA_VERSION",
    "VALID_SEVERITIES",
    "SynthesisReceipt",
    "SynthesisVerificationReport",
    "VerificationFinding",
    "build_synthesis_receipt",
    "canonical_json_bytes",
    "classify_anomaly_severity",
    "compute_inputs_sha384",
    "compute_sha384",
    "compute_synthesis_sha384",
    "main",
    "verify_digest_sha384",
    "verify_synthesis_determinism",
    "verify_synthesis_receipt",
]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _require_finite_float(value: Any, *, field_name: str = "value") -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a finite number, got {type(value).__name__}")  # noqa: TRY004
    num = float(value)
    if not math.isfinite(num):
        raise ValueError(f"{field_name} must be finite, got {value!r}")
    return num


def _is_valid_hex_digest(value: Any, length: int = SHA384_HEX_LEN) -> bool:
    return isinstance(value, str) and len(value) == length and all(ch in _HEX_CHARS for ch in value)


def _normalize_for_canonical_json(value: Any, *, field_name: str = "value") -> Any:
    """Recursively normalize values for canonical JSON and reject NaN/Inf or non-str keys."""
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return _require_finite_float(value, field_name=field_name)
    if isinstance(value, Mapping):
        normalized: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError(
                    f"non_string_key_{field_name}: expected str key, got {type(key).__name__}"
                )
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


def _strip_ephemeral(value: Any) -> Any:
    """Recursively remove ephemeral timestamp/uuid/filename keys from mappings."""
    if isinstance(value, Mapping):
        return {
            key: _strip_ephemeral(item)
            for key, item in value.items()
            if key not in _EPHEMERAL_KEYS
        }
    if isinstance(value, list):
        return [_strip_ephemeral(item) for item in value]
    if isinstance(value, tuple):
        return [_strip_ephemeral(item) for item in value]
    return value


def canonical_json_bytes(value: Any) -> bytes:
    """Serialize *value* to canonical UTF-8 JSON bytes (sorted keys, compact, ASCII, finite)."""
    normalized = _normalize_for_canonical_json(value, field_name="value")
    return json.dumps(
        normalized,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("utf-8")


def compute_sha384(data: bytes | str | Any) -> str:
    """Compute a lowercase 96-char SHA-384 hex digest."""
    if isinstance(data, bytes):
        raw = data
    elif isinstance(data, str):
        raw = data.encode("utf-8")
    else:
        raw = canonical_json_bytes(data)
    return hashlib.sha384(raw).hexdigest()


def verify_digest_sha384(expected: str, actual: str) -> bool:
    """Constant-time SHA-384 comparison with strict 96-char hex validation."""
    if not _is_valid_hex_digest(expected, SHA384_HEX_LEN):
        return False
    if not _is_valid_hex_digest(actual, SHA384_HEX_LEN):
        return False
    return hmac.compare_digest(expected.lower(), actual.lower())


def _anomaly_to_dict(anomaly: AnomalyEvent | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(anomaly, AnomalyEvent):
        return dict(anomaly.to_dict())
    if isinstance(anomaly, Mapping):
        return dict(anomaly)
    if hasattr(anomaly, "to_dict") and callable(anomaly.to_dict):
        result = anomaly.to_dict()
        if isinstance(result, Mapping):
            return dict(result)
    raise TypeError(f"anomaly must be AnomalyEvent or Mapping, got {type(anomaly).__name__}")


def classify_anomaly_severity(anomaly: AnomalyEvent | Mapping[str, Any]) -> str:
    """Deterministically classify anomaly severity from ``score / threshold``."""
    data = _anomaly_to_dict(anomaly)
    if "score" not in data:
        raise ValueError("anomaly missing required field 'score'")
    if "threshold" not in data:
        raise ValueError("anomaly missing required field 'threshold'")

    score = _require_finite_float(data["score"], field_name="anomaly.score")
    threshold = _require_finite_float(data["threshold"], field_name="anomaly.threshold")
    if threshold <= 0.0:
        raise ValueError(f"anomaly.threshold must be > 0, got {threshold!r}")
    if score < 0.0:
        raise ValueError(f"anomaly.score must be >= 0, got {score!r}")

    ratio = score / threshold
    if not math.isfinite(ratio):
        raise ValueError(f"anomaly severity ratio must be finite, got {ratio!r}")
    if ratio >= 3.0:
        return "critical"
    if ratio >= 2.0:
        return "high"
    if ratio >= 1.25:
        return "medium"
    return "low"


def _default_dedup_key(
    symbol: str,
    event_type: str,
    baseline_mode: str,
    recommendation: str,
) -> str:
    raw_key = f"{symbol}|{event_type}|{baseline_mode}|{recommendation}"
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def compute_inputs_sha384(
    symbol: str,
    anomaly: AnomalyEvent | Mapping[str, Any],
    *,
    recommendation: str = "",
    reason: str = "",
    dedup_key: str | None = None,
    provenance: Mapping[str, Any] | None = None,
    smartscript_gate: Mapping[str, Any] | None = None,
) -> str:
    """Compute key-order-independent SHA-384 over deterministic synthesis inputs."""
    anomaly_dict = _strip_ephemeral(_normalize_for_canonical_json(_anomaly_to_dict(anomaly), field_name="anomaly"))
    event_type = str(anomaly_dict.get("event_type", "unknown"))
    baseline_mode = str(anomaly_dict.get("baseline_mode", "unknown"))
    effective_rec = str(recommendation)
    effective_reason = (
        str(reason).strip()
        or str(anomaly_dict.get("message", "")).strip()
        or f"anomaly_detected:{event_type}"
    )
    effective_dedup = (
        _default_dedup_key(symbol, event_type, baseline_mode, effective_rec)
        if dedup_key is None
        else str(dedup_key)
    )
    payload: dict[str, Any] = {
        "symbol": symbol,
        "anomaly": anomaly_dict,
        "recommendation": effective_rec,
        "reason": effective_reason,
        "dedup_key": effective_dedup,
        "provenance": _strip_ephemeral(
            _normalize_for_canonical_json(dict(provenance) if provenance is not None else {}, field_name="provenance")
        ),
        "smartscript_gate": _strip_ephemeral(
            _normalize_for_canonical_json(
                dict(smartscript_gate) if smartscript_gate is not None else {},
                field_name="smartscript_gate",
            )
        ),
    }
    return compute_sha384(payload)


def compute_synthesis_sha384(
    *,
    schema_version: str = SYNTHESIS_RECEIPT_SCHEMA_VERSION,
    symbol: str,
    event_type: str,
    baseline_mode: str,
    severity: str,
    recommendation: str,
    reason: str,
    dedup_key: str,
    inputs_sha384: str,
) -> str:
    """Compute key-order-independent SHA-384 over deterministic receipt fields."""
    payload = {
        "schema_version": schema_version,
        "symbol": symbol,
        "event_type": event_type,
        "baseline_mode": baseline_mode,
        "severity": severity,
        "recommendation": recommendation,
        "reason": reason,
        "dedup_key": dedup_key,
        "inputs_sha384": inputs_sha384,
    }
    return compute_sha384(payload)


@dataclass(frozen=True)
class VerificationFinding:
    """Structured finding emitted by synthesis receipt or determinism verification."""

    code: str
    severity: str
    field: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "field": self.field,
            "message": self.message,
        }


@dataclass(frozen=True)
class SynthesisReceipt:
    """Immutable SHA-384-bound receipt for an RSI anomaly synthesis output."""

    schema_version: str
    symbol: str
    event_type: str
    baseline_mode: str
    severity: str
    recommendation: str
    reason: str
    dedup_key: str
    inputs_sha384: str
    synthesis_sha384: str
    verified_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "symbol": self.symbol,
            "event_type": self.event_type,
            "baseline_mode": self.baseline_mode,
            "severity": self.severity,
            "recommendation": self.recommendation,
            "reason": self.reason,
            "dedup_key": self.dedup_key,
            "inputs_sha384": self.inputs_sha384,
            "synthesis_sha384": self.synthesis_sha384,
            "verified_utc": self.verified_utc,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SynthesisReceipt:
        if not isinstance(data, Mapping):
            raise TypeError(f"SynthesisReceipt.from_dict expects Mapping, got {type(data).__name__}")
        return cls(
            schema_version=str(data.get("schema_version", "")),
            symbol=str(data.get("symbol", "")),
            event_type=str(data.get("event_type", "")),
            baseline_mode=str(data.get("baseline_mode", "")),
            severity=str(data.get("severity", "")),
            recommendation=str(data.get("recommendation", "")),
            reason=str(data.get("reason", "")),
            dedup_key=str(data.get("dedup_key", "")),
            inputs_sha384=str(data.get("inputs_sha384", "")),
            synthesis_sha384=str(data.get("synthesis_sha384", "")),
            verified_utc=str(data.get("verified_utc", "")),
        )


@dataclass(frozen=True)
class SynthesisVerificationReport:
    """Immutable report returned by synthesis receipt and determinism verifiers."""

    ok: bool
    symbol: str
    expected_sha384: str | None
    actual_sha384: str | None
    findings: tuple[VerificationFinding, ...]
    receipt: SynthesisReceipt | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "symbol": self.symbol,
            "expected_sha384": self.expected_sha384,
            "actual_sha384": self.actual_sha384,
            "findings": [f.to_dict() for f in self.findings],
            "receipt": self.receipt.to_dict() if self.receipt is not None else None,
        }


def build_synthesis_receipt(
    symbol: str,
    anomaly: AnomalyEvent | Mapping[str, Any],
    *,
    recommendation: str = "",
    reason: str = "",
    dedup_key: str | None = None,
    provenance: Mapping[str, Any] | None = None,
    smartscript_gate: Mapping[str, Any] | None = None,
    severity: str | None = None,
    verified_utc: str | None = None,
) -> SynthesisReceipt:
    """Build a deterministic SHA-384-bound ``SynthesisReceipt``."""
    validate_identifier(symbol)
    anomaly_dict = _normalize_for_canonical_json(_anomaly_to_dict(anomaly), field_name="anomaly")

    event_type = str(anomaly_dict.get("event_type", "unknown"))
    baseline_mode = str(anomaly_dict.get("baseline_mode", "unknown"))
    effective_rec = str(recommendation)
    effective_reason = (
        str(reason).strip()
        or str(anomaly_dict.get("message", "")).strip()
        or f"anomaly_detected:{event_type}"
    )
    effective_dedup = (
        _default_dedup_key(symbol, event_type, baseline_mode, effective_rec)
        if dedup_key is None
        else str(dedup_key)
    )

    if severity is None:
        effective_severity = classify_anomaly_severity(anomaly_dict)
    else:
        if not isinstance(severity, str) or severity not in VALID_SEVERITIES:
            raise ValueError(f"Invalid severity {severity!r}: must be one of {VALID_SEVERITIES}")
        effective_severity = severity

    inputs_sha384 = compute_inputs_sha384(
        symbol,
        anomaly_dict,
        recommendation=effective_rec,
        reason=effective_reason,
        dedup_key=effective_dedup,
        provenance=provenance,
        smartscript_gate=smartscript_gate,
    )
    synthesis_sha384 = compute_synthesis_sha384(
        schema_version=SYNTHESIS_RECEIPT_SCHEMA_VERSION,
        symbol=symbol,
        event_type=event_type,
        baseline_mode=baseline_mode,
        severity=effective_severity,
        recommendation=effective_rec,
        reason=effective_reason,
        dedup_key=effective_dedup,
        inputs_sha384=inputs_sha384,
    )
    return SynthesisReceipt(
        schema_version=SYNTHESIS_RECEIPT_SCHEMA_VERSION,
        symbol=symbol,
        event_type=event_type,
        baseline_mode=baseline_mode,
        severity=effective_severity,
        recommendation=effective_rec,
        reason=effective_reason,
        dedup_key=effective_dedup,
        inputs_sha384=inputs_sha384,
        synthesis_sha384=synthesis_sha384,
        verified_utc=verified_utc if verified_utc is not None else _utc_now_iso(),
    )


def verify_synthesis_receipt(
    receipt_or_dict: SynthesisReceipt | Mapping[str, Any],
    *,
    expected_inputs: Mapping[str, Any] | None = None,
    expected_synthesis_sha384: str | None = None,
) -> SynthesisVerificationReport:
    """Validate a ``SynthesisReceipt`` (or dict) for schema, severity, and SHA-384 integrity."""
    findings: list[VerificationFinding] = []
    if isinstance(receipt_or_dict, SynthesisReceipt):
        raw = receipt_or_dict.to_dict()
        receipt_obj: SynthesisReceipt | None = receipt_or_dict
    elif isinstance(receipt_or_dict, Mapping):
        raw = dict(receipt_or_dict)
        receipt_obj = None
    else:
        findings.append(
            VerificationFinding(
                code="INVALID_FIELD_TYPE",
                severity="error",
                field="receipt",
                message=f"Expected SynthesisReceipt or Mapping, got {type(receipt_or_dict).__name__}.",
            )
        )
        return SynthesisVerificationReport(
            ok=False,
            symbol="",
            expected_sha384=expected_synthesis_sha384,
            actual_sha384=None,
            findings=tuple(findings),
            receipt=None,
        )

    symbol = raw.get("symbol")
    symbol_str = symbol if isinstance(symbol, str) else ""
    if not symbol_str:
        findings.append(
            VerificationFinding(
                code="MISSING_FIELD",
                severity="error",
                field="symbol",
                message="Required field 'symbol' is missing or empty.",
            )
        )
    else:
        try:
            validate_identifier(symbol_str)
        except ValueError as exc:
            findings.append(
                VerificationFinding(
                    code="INVALID_IDENTIFIER",
                    severity="error",
                    field="symbol",
                    message=str(exc),
                )
            )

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
    elif schema_version != SYNTHESIS_RECEIPT_SCHEMA_VERSION:
        findings.append(
            VerificationFinding(
                code="INVALID_SCHEMA_VERSION",
                severity="error",
                field="schema_version",
                message=f"Unsupported schema_version {schema_version!r}; expected {SYNTHESIS_RECEIPT_SCHEMA_VERSION!r}.",
            )
        )

    sev = raw.get("severity")
    if sev is None or (isinstance(sev, str) and not sev.strip()):
        findings.append(
            VerificationFinding(
                code="MISSING_SEVERITY",
                severity="error",
                field="severity",
                message="Required field 'severity' is missing or empty.",
            )
        )
    elif not isinstance(sev, str) or sev not in VALID_SEVERITIES:
        findings.append(
            VerificationFinding(
                code="INVALID_SEVERITY",
                severity="error",
                field="severity",
                message=f"Invalid severity {sev!r}; expected one of {VALID_SEVERITIES}.",
            )
        )

    for str_field in ("event_type", "baseline_mode", "dedup_key", "recommendation", "reason"):
        if str_field not in raw or not isinstance(raw[str_field], str):
            findings.append(
                VerificationFinding(
                    code="MISSING_FIELD",
                    severity="error",
                    field=str_field,
                    message=f"Required string field '{str_field}' is missing or not a string.",
                )
            )

    inputs_digest = raw.get("inputs_sha384")
    if not inputs_digest:
        findings.append(
            VerificationFinding(
                code="MISSING_FIELD",
                severity="error",
                field="inputs_sha384",
                message="Required field 'inputs_sha384' is missing.",
            )
        )
    elif not _is_valid_hex_digest(inputs_digest, SHA384_HEX_LEN):
        findings.append(
            VerificationFinding(
                code="INVALID_DIGEST_FORMAT",
                severity="error",
                field="inputs_sha384",
                message=f"Field 'inputs_sha384' must be a {SHA384_HEX_LEN}-char hex SHA-384 digest.",
            )
        )

    recorded_synth = raw.get("synthesis_sha384")
    if not recorded_synth:
        findings.append(
            VerificationFinding(
                code="MISSING_FIELD",
                severity="error",
                field="synthesis_sha384",
                message="Required field 'synthesis_sha384' is missing.",
            )
        )
    elif not _is_valid_hex_digest(recorded_synth, SHA384_HEX_LEN):
        findings.append(
            VerificationFinding(
                code="INVALID_DIGEST_FORMAT",
                severity="error",
                field="synthesis_sha384",
                message=f"Field 'synthesis_sha384' must be a {SHA384_HEX_LEN}-char hex SHA-384 digest.",
            )
        )

    # Reject any non-finite floats anywhere in raw payload (e.g. extra tampered keys).
    try:
        _normalize_for_canonical_json(raw, field_name="receipt")
    except (TypeError, ValueError) as exc:
        findings.append(
            VerificationFinding(
                code="NON_FINITE_OR_INVALID_NUMBER",
                severity="error",
                field="receipt",
                message=str(exc),
            )
        )

    actual_synth: str | None = None
    try:
        actual_synth = compute_synthesis_sha384(
            schema_version=str(schema_version or ""),
            symbol=symbol_str,
            event_type=str(raw.get("event_type", "")),
            baseline_mode=str(raw.get("baseline_mode", "")),
            severity=str(sev or ""),
            recommendation=str(raw.get("recommendation", "")),
            reason=str(raw.get("reason", "")),
            dedup_key=str(raw.get("dedup_key", "")),
            inputs_sha384=str(inputs_digest or ""),
        )
    except (TypeError, ValueError) as exc:
        findings.append(
            VerificationFinding(
                code="NON_FINITE_OR_INVALID_NUMBER",
                severity="error",
                field="synthesis_sha384",
                message=str(exc),
            )
        )

    if (
        actual_synth is not None
        and isinstance(recorded_synth, str)
        and _is_valid_hex_digest(recorded_synth, SHA384_HEX_LEN)
        and not verify_digest_sha384(recorded_synth, actual_synth)
    ):
        findings.append(
            VerificationFinding(
                code="SYNTHESIS_SHA384_MISMATCH",
                severity="error",
                field="synthesis_sha384",
                message="Computed synthesis SHA-384 digest does not match recorded synthesis_sha384.",
            )
        )

    if expected_synthesis_sha384 is not None:
        if not _is_valid_hex_digest(expected_synthesis_sha384, SHA384_HEX_LEN):
            findings.append(
                VerificationFinding(
                    code="INVALID_DIGEST_FORMAT",
                    severity="error",
                    field="expected_synthesis_sha384",
                    message=f"expected_synthesis_sha384 must be a {SHA384_HEX_LEN}-char hex SHA-384 digest.",
                )
            )
        elif actual_synth is None or not verify_digest_sha384(expected_synthesis_sha384, actual_synth):
            findings.append(
                VerificationFinding(
                    code="EXPECTED_SYNTHESIS_SHA384_MISMATCH",
                    severity="error",
                    field="synthesis_sha384",
                    message="Computed synthesis SHA-384 does not match expected_synthesis_sha384.",
                )
            )

    if expected_inputs is not None:
        try:
            exp_inputs_sha = compute_inputs_sha384(
                str(expected_inputs.get("symbol", symbol_str)),
                expected_inputs.get("anomaly", {}),
                recommendation=str(expected_inputs.get("recommendation", raw.get("recommendation", ""))),
                reason=str(expected_inputs.get("reason", raw.get("reason", ""))),
                dedup_key=expected_inputs.get("dedup_key", raw.get("dedup_key")),
                provenance=expected_inputs.get("provenance"),
                smartscript_gate=expected_inputs.get("smartscript_gate"),
            )
            if (
                isinstance(inputs_digest, str)
                and _is_valid_hex_digest(inputs_digest, SHA384_HEX_LEN)
                and not verify_digest_sha384(exp_inputs_sha, inputs_digest)
            ):
                findings.append(
                    VerificationFinding(
                        code="INPUTS_SHA384_MISMATCH",
                        severity="error",
                        field="inputs_sha384",
                        message="Recorded inputs_sha384 does not match expected inputs digest.",
                    )
                )
        except (TypeError, ValueError) as exc:
            findings.append(
                VerificationFinding(
                    code="NON_FINITE_OR_INVALID_NUMBER",
                    severity="error",
                    field="expected_inputs",
                    message=str(exc),
                )
            )

    if receipt_obj is None and not any(f.severity == "error" for f in findings):
        receipt_obj = SynthesisReceipt.from_dict(raw)

    return SynthesisVerificationReport(
        ok=not any(f.severity == "error" for f in findings),
        symbol=symbol_str,
        expected_sha384=(
            expected_synthesis_sha384
            if expected_synthesis_sha384 is not None
            else (recorded_synth if isinstance(recorded_synth, str) else None)
        ),
        actual_sha384=actual_synth,
        findings=tuple(findings),
        receipt=receipt_obj,
    )


def verify_synthesis_determinism(
    runs: Sequence[Mapping[str, Any] | SynthesisReceipt],
) -> SynthesisVerificationReport:
    """Verify 2+ synthesis runs yield identical ``inputs_sha384``, ``synthesis_sha384``, and ``severity``."""
    findings: list[VerificationFinding] = []
    if len(runs) < 2:
        findings.append(
            VerificationFinding(
                code="INSUFFICIENT_RUNS",
                severity="error",
                field="runs",
                message=f"At least 2 synthesis runs are required for determinism check, got {len(runs)}.",
            )
        )
        return SynthesisVerificationReport(
            ok=False,
            symbol="",
            expected_sha384=None,
            actual_sha384=None,
            findings=tuple(findings),
            receipt=None,
        )

    receipts: list[SynthesisReceipt] = []
    for idx, run in enumerate(runs):
        if isinstance(run, SynthesisReceipt):
            rep = verify_synthesis_receipt(run)
            if not rep.ok:
                for f in rep.findings:
                    findings.append(
                        VerificationFinding(
                            code=f.code,
                            severity=f.severity,
                            field=f"runs[{idx}].{f.field}",
                            message=f.message,
                        )
                    )
                continue
            receipts.append(run)
        elif isinstance(run, Mapping):
            if "synthesis_sha384" in run:
                rep = verify_synthesis_receipt(run)
                if not rep.ok or rep.receipt is None:
                    for f in rep.findings:
                        findings.append(
                            VerificationFinding(
                                code=f.code,
                                severity=f.severity,
                                field=f"runs[{idx}].{f.field}",
                                message=f.message,
                            )
                        )
                    continue
                receipts.append(rep.receipt)
            else:
                try:
                    rcpt = build_synthesis_receipt(
                        str(run.get("symbol", "")),
                        run.get("anomaly", {}),
                        recommendation=str(run.get("recommendation", "")),
                        reason=str(run.get("reason", "")),
                        dedup_key=run.get("dedup_key"),
                        provenance=run.get("provenance") if isinstance(run.get("provenance"), Mapping) else None,
                        smartscript_gate=(
                            run.get("smartscript_gate")
                            if isinstance(run.get("smartscript_gate"), Mapping)
                            else None
                        ),
                        severity=run.get("severity") if isinstance(run.get("severity"), str) else None,
                    )
                    receipts.append(rcpt)
                except (TypeError, ValueError) as exc:
                    findings.append(
                        VerificationFinding(
                            code="INVALID_RUN_PAYLOAD",
                            severity="error",
                            field=f"runs[{idx}]",
                            message=str(exc),
                        )
                    )
        else:
            findings.append(
                VerificationFinding(
                    code="INVALID_FIELD_TYPE",
                    severity="error",
                    field=f"runs[{idx}]",
                    message=f"Expected Mapping or SynthesisReceipt, got {type(run).__name__}.",
                )
            )

    if len(receipts) < 2:
        return SynthesisVerificationReport(
            ok=False,
            symbol=receipts[0].symbol if receipts else "",
            expected_sha384=receipts[0].synthesis_sha384 if receipts else None,
            actual_sha384=receipts[-1].synthesis_sha384 if receipts else None,
            findings=tuple(findings),
            receipt=receipts[0] if receipts else None,
        )

    baseline = receipts[0]
    for idx, rcpt in enumerate(receipts[1:], start=1):
        if not verify_digest_sha384(baseline.inputs_sha384, rcpt.inputs_sha384):
            findings.append(
                VerificationFinding(
                    code="INPUTS_DRIFT",
                    severity="error",
                    field=f"runs[{idx}].inputs_sha384",
                    message="inputs_sha384 drifted from baseline run.",
                )
            )
        if not verify_digest_sha384(baseline.synthesis_sha384, rcpt.synthesis_sha384):
            findings.append(
                VerificationFinding(
                    code="SYNTHESIS_DRIFT",
                    severity="error",
                    field=f"runs[{idx}].synthesis_sha384",
                    message="synthesis_sha384 drifted from baseline run.",
                )
            )
        if baseline.severity != rcpt.severity:
            findings.append(
                VerificationFinding(
                    code="SEVERITY_DRIFT",
                    severity="error",
                    field=f"runs[{idx}].severity",
                    message=f"severity drifted from {baseline.severity!r} to {rcpt.severity!r}.",
                )
            )

    return SynthesisVerificationReport(
        ok=not any(f.severity == "error" for f in findings),
        symbol=baseline.symbol,
        expected_sha384=baseline.synthesis_sha384,
        actual_sha384=receipts[-1].synthesis_sha384,
        findings=tuple(findings),
        receipt=baseline,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify AnomalySynthesisReceiptV1 SHA-384 integrity and determinism."
    )
    parser.add_argument("--receipt", type=Path, required=True, help="Path to SynthesisReceipt JSON.")
    parser.add_argument("--verify", action="store_true", help="Verify the receipt SHA-384 binding.")
    parser.add_argument(
        "--expected-sha384",
        type=str,
        default=None,
        help="Optional expected synthesis SHA-384 digest.",
    )
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    try:
        raw_data = json.loads(args.receipt.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, sort_keys=True))
        return 1

    report = verify_synthesis_receipt(
        raw_data,
        expected_synthesis_sha384=args.expected_sha384,
    )
    print(json.dumps(report.to_dict(), sort_keys=True, allow_nan=False))
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
