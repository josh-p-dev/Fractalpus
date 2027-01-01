"""Hardware-isolation verifier and tamper-evident SHA-384 receipts for Zero-Focus-Steal proofs.

Enforces Canon Law 1 (hardware-only input, zero synthetic hollowing bypasses) and
deterministic focus-regression detection on ``ZeroFocusStealProofReport`` payloads.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

RECEIPT_SCHEMA_VERSION = "1.0"

# Canon Law 1 hollowing / synthetic-bypass markers (case-insensitive matching).
SYNTHETIC_BYPASS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("wm_settext", re.compile(r"\bwm_settext\b", re.IGNORECASE)),
    ("runtime.evaluate", re.compile(r"\bruntime\.evaluate\b", re.IGNORECASE)),
    ("cdp_js_inject", re.compile(r"\bcdp_js_inject\b", re.IGNORECASE)),
    ("cdp_bypass", re.compile(r"\bcdp_bypass\b", re.IGNORECASE)),
    ("bpy", re.compile(r"\bbpy\b", re.IGNORECASE)),
    ("blender --background", re.compile(r"blender\s+--background", re.IGNORECASE)),
    ("reaper -renderproject", re.compile(r"reaper\s+-renderproject", re.IGNORECASE)),
    ("fluidsynth", re.compile(r"\bfluidsynth\b", re.IGNORECASE)),
    ("synthetic_input", re.compile(r"\bsynthetic_input\b", re.IGNORECASE)),
    ("rpc_bypass", re.compile(r"\brpc_bypass\b", re.IGNORECASE)),
    ("osc_bypass", re.compile(r"\bosc_bypass\b", re.IGNORECASE)),
    ("sendmessage_bypass", re.compile(r"\bsendmessage_bypass\b", re.IGNORECASE)),
    ("postmessage_bypass", re.compile(r"\bpostmessage_bypass\b", re.IGNORECASE)),
)


def canonical_json(data: Any) -> str:
    """Serialize *data* to deterministic canonical JSON for cryptographic hashing."""
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sha384_hex(data: Any) -> str:
    """Compute the lowercase hex SHA-384 digest of canonical JSON for *data*."""
    return hashlib.sha384(canonical_json(data).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class IsolationViolation:
    """Structured violation emitted by focus-regression or synthetic-bypass checks."""

    code: str
    severity: str
    message: str
    source: str
    matched_marker: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "code": self.code,
            "severity": self.severity,
            "message": self.message,
            "source": self.source,
        }
        if self.matched_marker is not None:
            payload["matched_marker"] = self.matched_marker
        if self.detail:
            payload["detail"] = dict(self.detail)
        return payload


@dataclass(frozen=True)
class ZeroFocusStealVerificationReceipt:
    """Tamper-evident SHA-384-bound receipt for a zero-focus-steal proof verification."""

    schema_version: str
    verified: bool
    focus_regression_detected: bool
    synthetic_bypass_detected: bool
    violations: tuple[IsolationViolation, ...]
    proof_payload: dict[str, Any]
    proof_digest_sha384: str
    verdict_digest_sha384: str
    receipt_digest_sha384: str
    verified_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "verified": self.verified,
            "focus_regression_detected": self.focus_regression_detected,
            "synthetic_bypass_detected": self.synthetic_bypass_detected,
            "violations": [violation.to_dict() for violation in self.violations],
            "proof_payload": self.proof_payload,
            "proof_digest_sha384": self.proof_digest_sha384,
            "verdict_digest_sha384": self.verdict_digest_sha384,
            "receipt_digest_sha384": self.receipt_digest_sha384,
            "verified_at_utc": self.verified_at_utc,
        }


def _coerce_proof_payload(proof: Any) -> dict[str, Any]:
    if hasattr(proof, "to_dict") and callable(proof.to_dict):
        raw = proof.to_dict()
    elif isinstance(proof, Mapping):
        raw = dict(proof)
    else:
        raise TypeError("proof must be a Mapping or expose a callable to_dict() method")
    # Round-trip through canonical JSON to detach callers' mutable containers.
    return json.loads(canonical_json(raw))


def detect_focus_regressions(payload: Mapping[str, Any]) -> list[IsolationViolation]:
    """Deterministically detect unauthorized foreground window/focus regressions."""
    violations: list[IsolationViolation] = []

    hwnd_before = payload.get("foreground_hwnd_before")
    hwnd_after = payload.get("foreground_hwnd_after")
    if payload.get("foreground_hwnd_changed") is True:
        violations.append(
            IsolationViolation(
                code="FOREGROUND_HWND_CHANGED",
                severity="critical",
                message="Foreground window handle changed during proof execution.",
                source="report",
                detail={
                    "foreground_hwnd_before": hwnd_before,
                    "foreground_hwnd_after": hwnd_after,
                },
            )
        )

    if hwnd_before is not None and hwnd_after is not None and hwnd_before != hwnd_after:
        violations.append(
            IsolationViolation(
                code="FOREGROUND_HWND_MISMATCH",
                severity="critical",
                message="foreground_hwnd_before does not match foreground_hwnd_after.",
                source="report",
                detail={
                    "foreground_hwnd_before": hwnd_before,
                    "foreground_hwnd_after": hwnd_after,
                },
            )
        )

    focus_steals_observed = payload.get("focus_steals_observed", 0)
    if (
        isinstance(focus_steals_observed, (int, float))
        and not isinstance(focus_steals_observed, bool)
        and focus_steals_observed > 0
    ):
        violations.append(
            IsolationViolation(
                code="FOCUS_STEALS_OBSERVED",
                severity="critical",
                message=f"Observed {focus_steals_observed} focus steal(s) in proof report.",
                source="report",
                detail={"focus_steals_observed": focus_steals_observed},
            )
        )

    outcomes = payload.get("outcomes")
    if isinstance(outcomes, Sequence) and not isinstance(outcomes, (str, bytes)):
        for idx, outcome in enumerate(outcomes):
            if not isinstance(outcome, Mapping):
                continue
            case_id = str(outcome.get("case_id", f"index_{idx}"))
            source = f"outcome:{case_id}"
            if outcome.get("focus_steal_observed") is True:
                violations.append(
                    IsolationViolation(
                        code="PROBE_FOCUS_STEAL_OBSERVED",
                        severity="critical",
                        message=f"Focus steal observed on probe case '{case_id}'.",
                        source=source,
                        detail={"case_id": case_id},
                    )
                )
            if outcome.get("is_focus_steal_probe") is True and outcome.get("actual_allow") is True:
                violations.append(
                    IsolationViolation(
                        code="PROBE_FOCUS_STEAL_ALLOWED",
                        severity="critical",
                        message=f"Focus-steal probe case '{case_id}' unexpectedly returned allow=True.",
                        source=source,
                        detail={"case_id": case_id, "actual_allow": True},
                    )
                )

    violations.sort(key=lambda v: (v.source, v.code))
    return violations


def _scan_value_for_bypasses(
    value: Any,
    source: str,
    violations: list[IsolationViolation],
    seen: set[tuple[str, str]],
) -> None:
    if isinstance(value, str):
        for marker, pattern in SYNTHETIC_BYPASS_PATTERNS:
            if pattern.search(value) and (source, marker) not in seen:
                seen.add((source, marker))
                violations.append(
                    IsolationViolation(
                        code="SYNTHETIC_BYPASS_MARKER",
                        severity="critical",
                        message=f"Canon Law 1 synthetic bypass marker '{marker}' detected at '{source}'.",
                        source=source,
                        matched_marker=marker,
                    )
                )
    elif isinstance(value, Mapping):
        for key in sorted(value.keys(), key=str):
            child_source = f"{source}.{key}" if source else str(key)
            _scan_value_for_bypasses(str(key), child_source, violations, seen)
            _scan_value_for_bypasses(value[key], child_source, violations, seen)
    elif isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        for idx, item in enumerate(value):
            child_source = f"{source}[{idx}]"
            _scan_value_for_bypasses(item, child_source, violations, seen)


def detect_synthetic_bypass_markers(
    payload: Mapping[str, Any],
    *,
    metadata: Mapping[str, Any] | None = None,
    trace: Sequence[Any] | None = None,
) -> list[IsolationViolation]:
    """Scan proof payload, optional metadata, and trace for Canon Law 1 bypass markers."""
    violations: list[IsolationViolation] = []
    seen: set[tuple[str, str]] = set()
    _scan_value_for_bypasses(payload, "proof_payload", violations, seen)
    if metadata is not None:
        _scan_value_for_bypasses(metadata, "metadata", violations, seen)
    if trace is not None:
        _scan_value_for_bypasses(trace, "trace", violations, seen)
    violations.sort(key=lambda v: (v.source, v.matched_marker or ""))
    return violations


def _build_verdict_payload(
    *,
    verified: bool,
    focus_regression_detected: bool,
    synthetic_bypass_detected: bool,
    violations: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    return {
        "verified": verified,
        "focus_regression_detected": focus_regression_detected,
        "synthetic_bypass_detected": synthetic_bypass_detected,
        "violations": list(violations),
    }


def _build_receipt_body(
    *,
    schema_version: str,
    verified: bool,
    focus_regression_detected: bool,
    synthetic_bypass_detected: bool,
    violations: Sequence[Mapping[str, Any]],
    proof_payload: dict[str, Any],
    proof_digest_sha384: str,
    verdict_digest_sha384: str,
    verified_at_utc: str,
) -> dict[str, Any]:
    return {
        "schema_version": schema_version,
        "verified": verified,
        "focus_regression_detected": focus_regression_detected,
        "synthetic_bypass_detected": synthetic_bypass_detected,
        "violations": list(violations),
        "proof_payload": proof_payload,
        "proof_digest_sha384": proof_digest_sha384,
        "verdict_digest_sha384": verdict_digest_sha384,
        "verified_at_utc": verified_at_utc,
    }


def verify_zero_focus_steal_proof(
    proof: Any,
    *,
    metadata: Mapping[str, Any] | None = None,
    trace: Sequence[Any] | None = None,
    verified_at_utc: str | None = None,
) -> ZeroFocusStealVerificationReceipt:
    """Verify hardware isolation of *proof* and emit a SHA-384-bound receipt."""
    proof_payload = _coerce_proof_payload(proof)
    focus_violations = detect_focus_regressions(proof_payload)
    bypass_violations = detect_synthetic_bypass_markers(
        proof_payload,
        metadata=metadata,
        trace=trace,
    )
    all_violations = tuple(focus_violations + bypass_violations)
    focus_regression_detected = bool(focus_violations)
    synthetic_bypass_detected = bool(bypass_violations)
    verified = not all_violations
    timestamp = (
        verified_at_utc
        if verified_at_utc is not None
        else datetime.now(timezone.utc).isoformat()
    )

    violation_dicts = [violation.to_dict() for violation in all_violations]
    proof_digest_sha384 = sha384_hex(proof_payload)
    verdict_digest_sha384 = sha384_hex(
        _build_verdict_payload(
            verified=verified,
            focus_regression_detected=focus_regression_detected,
            synthetic_bypass_detected=synthetic_bypass_detected,
            violations=violation_dicts,
        )
    )
    receipt_digest_sha384 = sha384_hex(
        _build_receipt_body(
            schema_version=RECEIPT_SCHEMA_VERSION,
            verified=verified,
            focus_regression_detected=focus_regression_detected,
            synthetic_bypass_detected=synthetic_bypass_detected,
            violations=violation_dicts,
            proof_payload=proof_payload,
            proof_digest_sha384=proof_digest_sha384,
            verdict_digest_sha384=verdict_digest_sha384,
            verified_at_utc=timestamp,
        )
    )

    return ZeroFocusStealVerificationReceipt(
        schema_version=RECEIPT_SCHEMA_VERSION,
        verified=verified,
        focus_regression_detected=focus_regression_detected,
        synthetic_bypass_detected=synthetic_bypass_detected,
        violations=all_violations,
        proof_payload=proof_payload,
        proof_digest_sha384=proof_digest_sha384,
        verdict_digest_sha384=verdict_digest_sha384,
        receipt_digest_sha384=receipt_digest_sha384,
        verified_at_utc=timestamp,
    )


def verify_zero_focus_steal_receipt(
    receipt: ZeroFocusStealVerificationReceipt | Mapping[str, Any],
) -> bool:
    """Recompute and validate all SHA-384 digests on a verification receipt."""
    if isinstance(receipt, ZeroFocusStealVerificationReceipt):
        data = receipt.to_dict()
    elif isinstance(receipt, Mapping):
        data = dict(receipt)
    else:
        return False

    required_keys = (
        "schema_version",
        "verified",
        "focus_regression_detected",
        "synthetic_bypass_detected",
        "violations",
        "proof_payload",
        "proof_digest_sha384",
        "verdict_digest_sha384",
        "receipt_digest_sha384",
        "verified_at_utc",
    )
    if any(key not in data for key in required_keys):
        return False

    proof_payload = data["proof_payload"]
    violations = data["violations"]
    if not isinstance(proof_payload, Mapping) or not isinstance(violations, list):
        return False

    recorded_proof_digest = data["proof_digest_sha384"]
    recorded_verdict_digest = data["verdict_digest_sha384"]
    recorded_receipt_digest = data["receipt_digest_sha384"]
    if not all(
        isinstance(digest, str) and len(digest) == 96
        for digest in (recorded_proof_digest, recorded_verdict_digest, recorded_receipt_digest)
    ):
        return False

    expected_proof_digest = sha384_hex(proof_payload)
    expected_verdict_digest = sha384_hex(
        _build_verdict_payload(
            verified=data["verified"],
            focus_regression_detected=data["focus_regression_detected"],
            synthetic_bypass_detected=data["synthetic_bypass_detected"],
            violations=violations,
        )
    )
    expected_receipt_digest = sha384_hex(
        _build_receipt_body(
            schema_version=data["schema_version"],
            verified=data["verified"],
            focus_regression_detected=data["focus_regression_detected"],
            synthetic_bypass_detected=data["synthetic_bypass_detected"],
            violations=violations,
            proof_payload=dict(proof_payload),
            proof_digest_sha384=expected_proof_digest,
            verdict_digest_sha384=expected_verdict_digest,
            verified_at_utc=data["verified_at_utc"],
        )
    )

    return (
        hmac.compare_digest(recorded_proof_digest, expected_proof_digest)
        and hmac.compare_digest(recorded_verdict_digest, expected_verdict_digest)
        and hmac.compare_digest(recorded_receipt_digest, expected_receipt_digest)
    )


verify_receipt = verify_zero_focus_steal_receipt
