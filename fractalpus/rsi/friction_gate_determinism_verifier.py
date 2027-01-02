"""Determinism and Reason+Expiry verifier for RSI friction-to-gate synthesis.

Verifies that repeated or permuted runs of ``synthesize_pre_merge_gates`` and
``compile_scar_to_gate_specs`` produce byte-identical canonical gate digests,
and that every synthesized gate carries a non-empty sanitized ``reason`` and a
bounded, valid, non-expired expiry contract.

Pure Python 3.10+ stdlib plus package-qualified ``fractalpus.rsi.*`` imports.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.rsi._io import sha256_canonical_json
from fractalpus.rsi.friction_gate_synthesizer import (
    PreMergeGateSpec,
    _format_iso_utc,
    _parse_iso_utc,
    compile_scar_to_gate_specs,
    sanitize_public_text,
    synthesize_pre_merge_gates,
)

SCHEMA_VERSION = "1.0"
_VOLATILE_KEYS = frozenset({"elapsed_ms"})
_SORTED_LIST_KEYS = frozenset({"mast_tags", "target_globs", "source_scar_ids"})


def _normalize_value(value: Any) -> Any:
    """Recursively sort mapping keys and drop volatile timing fields."""
    if isinstance(value, Mapping):
        return {
            str(k): _normalize_value(v)
            for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))
            if str(k) not in _VOLATILE_KEYS
        }
    if isinstance(value, (list, tuple)):
        return [_normalize_value(item) for item in value]
    return value


def _extract_mapping(gate: PreMergeGateSpec | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(gate, PreMergeGateSpec):
        return gate.to_dict()
    if isinstance(gate, Mapping):
        return dict(gate)
    raise TypeError(f"Expected PreMergeGateSpec or Mapping, got {type(gate).__name__}")


def _make_finding(
    *,
    code: str,
    severity: str,
    gate_id: str,
    field: str,
    message: str,
) -> DeterminismFinding:
    return DeterminismFinding(
        code=code,
        severity=severity,
        gate_id=sanitize_public_text(str(gate_id)),
        field=field,
        message=sanitize_public_text(message),
    )


@dataclass(frozen=True)
class DeterminismFinding:
    """Single determinism, Reason+Expiry, or public-hygiene finding."""

    code: str
    severity: str
    gate_id: str
    field: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "gate_id": self.gate_id,
            "field": self.field,
            "message": self.message,
        }


@dataclass(frozen=True)
class ReasonExpiryCheckResult:
    """Aggregated result of Reason+Expiry validation across a batch of gates."""

    valid: bool
    checked_gates: int
    invalid_gates: int
    findings: tuple[DeterminismFinding, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "checked_gates": self.checked_gates,
            "invalid_gates": self.invalid_gates,
            "findings": [f.to_dict() for f in self.findings],
        }


@dataclass(frozen=True)
class DeterminismVerificationReport:
    """Verification report covering output determinism and Reason+Expiry validity."""

    passed: bool
    determinism_matches: bool
    reason_expiry_valid: bool
    digest: str
    run_digests: tuple[str, ...]
    gate_count: int
    findings: tuple[DeterminismFinding, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "passed": self.passed,
            "determinism_matches": self.determinism_matches,
            "reason_expiry_valid": self.reason_expiry_valid,
            "digest": self.digest,
            "run_digests": list(self.run_digests),
            "gate_count": self.gate_count,
            "findings": [f.to_dict() for f in self.findings],
        }

    def format_text(self) -> str:
        verdict = "PASS" if self.passed else "FAIL"
        lines = [
            f"Gate Determinism Verification: {verdict}",
            f"  Determinism matches: {self.determinism_matches} (runs={len(self.run_digests)})",
            f"  Reason+Expiry valid: {self.reason_expiry_valid}",
            f"  Gates checked: {self.gate_count}",
            f"  Canonical digest: {self.digest}",
            f"  Findings: {len(self.findings)}",
        ]
        for finding in self.findings:
            lines.append(
                f"  - [{finding.severity.upper()}] {finding.code} "
                f"(gate={finding.gate_id or '<unknown>'}, field={finding.field}): "
                f"{finding.message}"
            )
        return "\n".join(lines)


def canonicalize_gate_spec(gate: PreMergeGateSpec | Mapping[str, Any]) -> dict[str, Any]:
    """Return a deterministic, key-sorted dictionary representation of a gate spec.

    Sorts ``mast_tags``, ``target_globs``, and ``source_scar_ids`` so permuted
    input order produces identical canonical JSON, drops volatile fields such as
    ``elapsed_ms``, and normalizes ``expires_at`` / ``expires_at_utc`` without
    mutating the input object.
    """
    raw = _extract_mapping(gate)
    normalized: dict[str, Any] = {}
    for key in sorted(raw.keys(), key=str):
        k = str(key)
        if k in _VOLATILE_KEYS:
            continue
        val = raw[key]
        if k in _SORTED_LIST_KEYS and isinstance(val, (list, tuple)):
            normalized[k] = sorted(str(item) for item in val)
        else:
            normalized[k] = _normalize_value(val)

    for exp_key in ("expires_at_utc", "expires_at"):
        exp_val = normalized.get(exp_key)
        if isinstance(exp_val, str) and exp_val.strip():
            parsed = _parse_iso_utc(exp_val)
            if parsed is not None:
                normalized[exp_key] = _format_iso_utc(parsed)

    return dict(sorted(normalized.items(), key=lambda kv: kv[0]))


def compute_gate_specs_digest(
    gates: Sequence[PreMergeGateSpec | Mapping[str, Any]],
) -> str:
    """Compute a canonical SHA-256 hex digest over a sequence of gate specs."""
    canonical_entries: list[tuple[str, str, str, dict[str, Any]]] = []
    for gate in gates:
        canon = canonicalize_gate_spec(gate)
        gate_digest = sha256_canonical_json(canon)
        canonical_entries.append(
            (
                str(canon.get("gate_id", "")),
                str(canon.get("family", "")),
                gate_digest,
                canon,
            )
        )
    canonical_entries.sort(key=lambda item: (item[0], item[1], item[2]))
    return sha256_canonical_json([entry[3] for entry in canonical_entries])


def validate_reason_and_expiry(
    gates: Sequence[PreMergeGateSpec | Mapping[str, Any]],
    *,
    now_utc: str | None = None,
    current_wave: int | None = None,
    require_timestamp: bool = False,
    check_public_hygiene: bool = True,
) -> ReasonExpiryCheckResult:
    """Validate Reason+Expiry invariants and optional public hygiene on gate specs."""
    now_dt = _parse_iso_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    if now_dt is None:
        now_dt = datetime.now(timezone.utc)

    findings: list[DeterminismFinding] = []
    invalid_indices: set[int] = set()

    for idx, gate in enumerate(gates):
        if not isinstance(gate, (PreMergeGateSpec, Mapping)):
            invalid_indices.add(idx)
            findings.append(
                _make_finding(
                    code="invalid_gate_spec",
                    severity="error",
                    gate_id=f"<index:{idx}>",
                    field="gate",
                    message=(
                        f"Expected PreMergeGateSpec or Mapping at index {idx}, "
                        f"got {type(gate).__name__}."
                    ),
                )
            )
            continue

        data = gate.to_dict() if isinstance(gate, PreMergeGateSpec) else dict(gate)
        raw_gate_id = data.get("gate_id")
        gate_id_str = str(raw_gate_id) if raw_gate_id is not None else ""

        if check_public_hygiene and gate_id_str and sanitize_public_text(gate_id_str) != gate_id_str:
            invalid_indices.add(idx)
            findings.append(
                _make_finding(
                    code="unsanitized_text",
                    severity="error",
                    gate_id=gate_id_str,
                    field="gate_id",
                    message="gate_id contains unsanitized local path or secret token.",
                )
            )

        # Reason check.
        if "reason" not in data or data.get("reason") is None:
            invalid_indices.add(idx)
            findings.append(
                _make_finding(
                    code="missing_reason",
                    severity="error",
                    gate_id=gate_id_str,
                    field="reason",
                    message="Gate is missing required 'reason' field.",
                )
            )
        else:
            raw_reason = data.get("reason")
            if not isinstance(raw_reason, str):
                invalid_indices.add(idx)
                findings.append(
                    _make_finding(
                        code="blank_reason",
                        severity="error",
                        gate_id=gate_id_str,
                        field="reason",
                        message=f"Gate 'reason' must be a string, got {type(raw_reason).__name__}.",
                    )
                )
            elif not raw_reason.strip():
                invalid_indices.add(idx)
                findings.append(
                    _make_finding(
                        code="blank_reason",
                        severity="error",
                        gate_id=gate_id_str,
                        field="reason",
                        message="Gate 'reason' must not be empty or whitespace-only.",
                    )
                )
            elif check_public_hygiene and sanitize_public_text(raw_reason) != raw_reason:
                invalid_indices.add(idx)
                findings.append(
                    _make_finding(
                        code="unsanitized_text",
                        severity="error",
                        gate_id=gate_id_str,
                        field="reason",
                        message="Gate 'reason' contains unsanitized local path or secret token.",
                    )
                )

        # Expiry checks.
        has_ts_field = False
        ts_field_name = "expires_at_utc"
        raw_ts: Any = None
        if "expires_at_utc" in data and data.get("expires_at_utc") not in (None, ""):
            has_ts_field = True
            ts_field_name = "expires_at_utc"
            raw_ts = data.get("expires_at_utc")
        elif "expires_at" in data and data.get("expires_at") not in (None, ""):
            has_ts_field = True
            ts_field_name = "expires_at"
            raw_ts = data.get("expires_at")

        has_waves_field = "expires_after_waves" in data and data.get("expires_after_waves") is not None
        raw_waves = data.get("expires_after_waves")

        if not has_ts_field and not has_waves_field:
            invalid_indices.add(idx)
            findings.append(
                _make_finding(
                    code="missing_expiry",
                    severity="error",
                    gate_id=gate_id_str,
                    field="expires_at_utc",
                    message=(
                        "Gate is missing both timestamp expiry (expires_at_utc/expires_at) "
                        "and wave expiry (expires_after_waves)."
                    ),
                )
            )
            continue

        if require_timestamp and not has_ts_field:
            invalid_indices.add(idx)
            findings.append(
                _make_finding(
                    code="missing_expiry",
                    severity="error",
                    gate_id=gate_id_str,
                    field="expires_at_utc",
                    message="Gate is missing required timestamp expiry (expires_at_utc/expires_at).",
                )
            )

        if has_ts_field:
            if not isinstance(raw_ts, str):
                invalid_indices.add(idx)
                findings.append(
                    _make_finding(
                        code="malformed_expiry",
                        severity="error",
                        gate_id=gate_id_str,
                        field=ts_field_name,
                        message=f"Expiry timestamp must be an ISO-8601 string, got {type(raw_ts).__name__}.",
                    )
                )
            else:
                exp_dt = _parse_iso_utc(raw_ts)
                if exp_dt is None:
                    invalid_indices.add(idx)
                    findings.append(
                        _make_finding(
                            code="malformed_expiry",
                            severity="error",
                            gate_id=gate_id_str,
                            field=ts_field_name,
                            message=f"Malformed ISO-8601 expiry timestamp: {raw_ts!r}.",
                        )
                    )
                elif exp_dt <= now_dt:
                    invalid_indices.add(idx)
                    findings.append(
                        _make_finding(
                            code="expired_gate",
                            severity="error",
                            gate_id=gate_id_str,
                            field=ts_field_name,
                            message=(
                                f"Gate expired at {_format_iso_utc(exp_dt)} "
                                f"(now={_format_iso_utc(now_dt)})."
                            ),
                        )
                    )

        if has_waves_field:
            if isinstance(raw_waves, bool) or not isinstance(raw_waves, int):
                invalid_indices.add(idx)
                findings.append(
                    _make_finding(
                        code="invalid_waves",
                        severity="error",
                        gate_id=gate_id_str,
                        field="expires_after_waves",
                        message=f"expires_after_waves must be a positive int, got {raw_waves!r}.",
                    )
                )
            elif raw_waves <= 0:
                invalid_indices.add(idx)
                findings.append(
                    _make_finding(
                        code="unbounded_expiry",
                        severity="error",
                        gate_id=gate_id_str,
                        field="expires_after_waves",
                        message=f"expires_after_waves must be >= 1, got {raw_waves}.",
                    )
                )
            elif current_wave is not None:
                created_wave = data.get("created_wave")
                if (
                    isinstance(created_wave, int)
                    and not isinstance(created_wave, bool)
                    and (int(current_wave) - int(created_wave)) >= raw_waves
                ):
                    invalid_indices.add(idx)
                    findings.append(
                        _make_finding(
                            code="expired_gate",
                            severity="error",
                            gate_id=gate_id_str,
                            field="expires_after_waves",
                            message=(
                                f"Gate wave budget expired (current_wave={current_wave}, "
                                f"created_wave={created_wave}, expires_after_waves={raw_waves})."
                            ),
                        )
                    )

    invalid_count = len(invalid_indices)
    return ReasonExpiryCheckResult(
        valid=(invalid_count == 0),
        checked_gates=len(gates),
        invalid_gates=invalid_count,
        findings=tuple(findings),
    )


def verify_gate_outputs_determinism(
    outputs: Sequence[Sequence[PreMergeGateSpec | Mapping[str, Any]]],
    *,
    now_utc: str | None = None,
    current_wave: int | None = None,
    check_public_hygiene: bool = True,
) -> DeterminismVerificationReport:
    """Verify that pre-computed gate outputs match canonically and pass Reason+Expiry."""
    if not outputs:
        raise ValueError("outputs must contain at least one run")

    run_digests: list[str] = []
    findings: list[DeterminismFinding] = []
    for run in outputs:
        if any(not isinstance(g, (PreMergeGateSpec, Mapping)) for g in run):
            run_digests.append("")
        else:
            run_digests.append(compute_gate_specs_digest(run))

    expected_digest = run_digests[0]
    determinism_matches = True
    for idx, digest in enumerate(run_digests[1:], start=1):
        if digest != expected_digest:
            determinism_matches = False
            findings.append(
                _make_finding(
                    code="non_deterministic_output",
                    severity="error",
                    gate_id=f"<run:{idx}>",
                    field="digest",
                    message=(
                        f"Run {idx} digest {digest!r} diverged from "
                        f"baseline run 0 digest {expected_digest!r}."
                    ),
                )
            )

    baseline = outputs[0]
    expiry_result = validate_reason_and_expiry(
        baseline,
        now_utc=now_utc,
        current_wave=current_wave,
        check_public_hygiene=check_public_hygiene,
    )
    findings.extend(expiry_result.findings)

    return DeterminismVerificationReport(
        passed=(determinism_matches and expiry_result.valid),
        determinism_matches=determinism_matches,
        reason_expiry_valid=expiry_result.valid,
        digest=expected_digest,
        run_digests=tuple(run_digests),
        gate_count=len(baseline),
        findings=tuple(findings),
    )


def verify_gate_synthesis_determinism(
    sources_runs: Sequence[Sequence[Path | str]],
    *,
    now_utc: str,
    min_occurrences: int = 2,
    expiry_days: int = 14,
    expiry_waves: int = 5,
    current_wave: int = 0,
    prune: bool = False,
    check_public_hygiene: bool = True,
) -> DeterminismVerificationReport:
    """Run ``synthesize_pre_merge_gates`` across source runs and verify determinism."""
    if not sources_runs:
        raise ValueError("sources_runs must contain at least one source sequence")

    runs = list(sources_runs)
    if len(runs) == 1:
        runs = [runs[0], runs[0]]

    outputs: list[list[Mapping[str, Any]]] = []
    for sources in runs:
        payload = synthesize_pre_merge_gates(
            sources,
            min_occurrences=min_occurrences,
            expiry_days=expiry_days,
            expiry_waves=expiry_waves,
            current_wave=current_wave,
            now_utc=now_utc,
            prune=prune,
            dry_run=True,
        )
        outputs.append(list(payload.get("gates") or ()))

    return verify_gate_outputs_determinism(
        outputs,
        now_utc=now_utc,
        current_wave=current_wave,
        check_public_hygiene=check_public_hygiene,
    )


def verify_scar_compilation_determinism(
    scars_runs: Sequence[Sequence[Any]],
    *,
    now_utc: str,
    min_recurrence: int = 2,
    expiry_days: int = 14,
    expiry_waves: int = 5,
    current_wave: int = 0,
    check_public_hygiene: bool = True,
) -> DeterminismVerificationReport:
    """Run ``compile_scar_to_gate_specs`` across scar runs and verify determinism."""
    if not scars_runs:
        raise ValueError("scars_runs must contain at least one scar sequence")

    runs = list(scars_runs)
    if len(runs) == 1:
        runs = [runs[0], runs[0]]

    outputs: list[list[PreMergeGateSpec]] = []
    for scars in runs:
        specs = compile_scar_to_gate_specs(
            scars,
            min_recurrence=min_recurrence,
            expiry_days=expiry_days,
            expiry_waves=expiry_waves,
            current_wave=current_wave,
            now_utc=now_utc,
        )
        outputs.append(list(specs))

    return verify_gate_outputs_determinism(
        outputs,
        now_utc=now_utc,
        current_wave=current_wave,
        check_public_hygiene=check_public_hygiene,
    )
