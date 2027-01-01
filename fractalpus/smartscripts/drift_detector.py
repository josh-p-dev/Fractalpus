"""Deterministic SmartScript drift detector and canary anomaly classifier.

Classifies selector, UI, schema, integrity, and runtime/breaker drift signals
into typed, JSON-serializable ``DriftReport`` objects with deterministic
precedence rules.

Pure Python 3.10+ stdlib only; zero import-time side effects.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from fractalpus.smartscripts._primitives import _utc_now_iso

__all__ = [
    "DriftFinding",
    "DriftKind",
    "DriftReport",
    "DriftSeverity",
    "detect_drift",
]


class DriftKind(str, Enum):
    """Canonical drift categories ordered by classification precedence."""

    NONE = "none"
    UI_DRIFT = "ui_drift"
    SELECTOR_DRIFT = "selector_drift"
    SCHEMA_DRIFT = "schema_drift"
    INTEGRITY_DRIFT = "integrity_drift"
    RUNTIME_DRIFT = "runtime_drift"


class DriftSeverity(str, Enum):
    """Canonical severity levels ordered from lowest to highest."""

    INFO = "info"
    WARNING = "warning"
    CRITICAL = "critical"


_KIND_PRECEDENCE: dict[DriftKind, int] = {
    DriftKind.INTEGRITY_DRIFT: 50,
    DriftKind.SCHEMA_DRIFT: 40,
    DriftKind.SELECTOR_DRIFT: 30,
    DriftKind.UI_DRIFT: 20,
    DriftKind.RUNTIME_DRIFT: 10,
    DriftKind.NONE: 0,
}

_SEVERITY_PRECEDENCE: dict[DriftSeverity, int] = {
    DriftSeverity.CRITICAL: 30,
    DriftSeverity.WARNING: 20,
    DriftSeverity.INFO: 10,
}

_VALID_ACTIVE_BREAKER_STATES = frozenset({"closed", "half_open"})


def _safe_copy(value: Any) -> Any:
    try:
        return copy.deepcopy(value)
    except Exception:  # noqa: BLE001
        return str(value)


def _is_bool_int_mismatch(expected: Any, observed: Any) -> bool:
    """Return True when exactly one value is ``bool`` (since ``isinstance(True, int)``)."""
    return isinstance(expected, bool) != isinstance(observed, bool)


def _values_equal(expected: Any, observed: Any) -> bool:
    """Strict equality that treats ``bool`` and ``int`` as distinct types."""
    if _is_bool_int_mismatch(expected, observed):
        return False
    if type(expected) is not type(observed):
        return False
    if isinstance(expected, Mapping) and isinstance(observed, Mapping):
        if set(expected.keys()) != set(observed.keys()):
            return False
        return all(_values_equal(expected[k], observed[k]) for k in expected)
    if isinstance(expected, list) and isinstance(observed, list):
        if len(expected) != len(observed):
            return False
        return all(_values_equal(a, b) for a, b in zip(expected, observed, strict=True))
    return expected == observed


@dataclass(frozen=True)
class DriftFinding:
    """Single deterministic drift finding."""

    kind: DriftKind
    severity: DriftSeverity
    target: str
    message: str
    expected: Any = None
    observed: Any = None
    recommended_action: str = "recompile"

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "severity": self.severity.value,
            "target": self.target,
            "message": self.message,
            "expected": _safe_copy(self.expected),
            "observed": _safe_copy(self.observed),
            "recommended_action": self.recommended_action,
        }


@dataclass(frozen=True)
class DriftReport:
    """Aggregated drift classification report for a SmartScript skill."""

    skill_id: str
    drifted: bool
    primary_kind: DriftKind
    severity: DriftSeverity
    recommended_action: str
    findings: tuple[DriftFinding, ...] = ()
    timestamp_utc: str = ""
    schema_version: str = "1.0"
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "drifted": self.drifted,
            "primary_kind": self.primary_kind.value,
            "severity": self.severity.value,
            "recommended_action": self.recommended_action,
            "findings": [f.to_dict() for f in self.findings],
            "timestamp_utc": self.timestamp_utc,
            "schema_version": self.schema_version,
            "details": _safe_copy(self.details),
        }


def _classify_selectors(
    expected_selectors: Mapping[str, Any] | None,
    observed_selectors: Mapping[str, Any] | None,
) -> list[DriftFinding]:
    if expected_selectors is None or observed_selectors is None:
        return []
    findings: list[DriftFinding] = []
    exp_keys = {str(k): expected_selectors[k] for k in expected_selectors}
    obs_keys = {str(k): observed_selectors[k] for k in observed_selectors}

    for key in sorted(exp_keys.keys()):
        if key not in obs_keys:
            findings.append(
                DriftFinding(
                    kind=DriftKind.SELECTOR_DRIFT,
                    severity=DriftSeverity.CRITICAL,
                    target=f"selector.{key}",
                    message=f"missing selector: {key}",
                    expected=exp_keys[key],
                    observed=None,
                    recommended_action="recompile",
                )
            )
        elif not _values_equal(exp_keys[key], obs_keys[key]):
            findings.append(
                DriftFinding(
                    kind=DriftKind.SELECTOR_DRIFT,
                    severity=DriftSeverity.CRITICAL,
                    target=f"selector.{key}",
                    message=f"selector changed: {key}",
                    expected=exp_keys[key],
                    observed=obs_keys[key],
                    recommended_action="recompile",
                )
            )

    for key in sorted(obs_keys.keys() - exp_keys.keys()):
        findings.append(
            DriftFinding(
                kind=DriftKind.SELECTOR_DRIFT,
                severity=DriftSeverity.WARNING,
                target=f"selector.{key}",
                message=f"unexpected extra selector: {key}",
                expected=None,
                observed=obs_keys[key],
                recommended_action="review",
            )
        )
    return findings


def _classify_ui_mapping(
    expected_ui: Mapping[str, Any],
    observed_ui: Mapping[str, Any],
    prefix: str,
) -> list[DriftFinding]:
    findings: list[DriftFinding] = []
    exp_keys = {str(k): expected_ui[k] for k in expected_ui}
    obs_keys = {str(k): observed_ui[k] for k in observed_ui}

    for key in sorted(exp_keys.keys()):
        target = f"{prefix}.{key}"
        if key not in obs_keys:
            findings.append(
                DriftFinding(
                    kind=DriftKind.UI_DRIFT,
                    severity=DriftSeverity.CRITICAL,
                    target=target,
                    message=f"missing UI element: {target}",
                    expected=exp_keys[key],
                    observed=None,
                    recommended_action="recompile",
                )
            )
            continue
        exp_val = exp_keys[key]
        obs_val = obs_keys[key]
        if isinstance(exp_val, Mapping) and isinstance(obs_val, Mapping):
            findings.extend(_classify_ui_mapping(exp_val, obs_val, target))
        elif not _values_equal(exp_val, obs_val):
            findings.append(
                DriftFinding(
                    kind=DriftKind.UI_DRIFT,
                    severity=DriftSeverity.WARNING,
                    target=target,
                    message=f"UI descriptor changed: {target}",
                    expected=exp_val,
                    observed=obs_val,
                    recommended_action="recompile",
                )
            )

    for key in sorted(obs_keys.keys() - exp_keys.keys()):
        target = f"{prefix}.{key}"
        findings.append(
            DriftFinding(
                kind=DriftKind.UI_DRIFT,
                severity=DriftSeverity.WARNING,
                target=target,
                message=f"unexpected UI element: {target}",
                expected=None,
                observed=obs_keys[key],
                recommended_action="review",
            )
        )
    return findings


def _classify_schema_mapping(
    expected_schema: Mapping[str, Any],
    observed_schema: Mapping[str, Any],
    prefix: str,
) -> list[DriftFinding]:
    findings: list[DriftFinding] = []
    exp_keys = {str(k): expected_schema[k] for k in expected_schema}
    obs_keys = {str(k): observed_schema[k] for k in observed_schema}

    for key in sorted(exp_keys.keys()):
        target = f"{prefix}.{key}"
        if key not in obs_keys:
            findings.append(
                DriftFinding(
                    kind=DriftKind.SCHEMA_DRIFT,
                    severity=DriftSeverity.CRITICAL,
                    target=target,
                    message=f"missing required schema key: {target}",
                    expected=exp_keys[key],
                    observed=None,
                    recommended_action="recompile",
                )
            )
            continue
        exp_val = exp_keys[key]
        obs_val = obs_keys[key]
        if _is_bool_int_mismatch(exp_val, obs_val) or type(exp_val) is not type(obs_val):
            findings.append(
                DriftFinding(
                    kind=DriftKind.SCHEMA_DRIFT,
                    severity=DriftSeverity.CRITICAL,
                    target=target,
                    message=(
                        f"schema type mismatch at {target}: "
                        f"expected {type(exp_val).__name__}, got {type(obs_val).__name__}"
                    ),
                    expected=exp_val,
                    observed=obs_val,
                    recommended_action="recompile",
                )
            )
            continue
        if isinstance(exp_val, Mapping) and isinstance(obs_val, Mapping):
            findings.extend(_classify_schema_mapping(exp_val, obs_val, target))
        elif not _values_equal(exp_val, obs_val):
            findings.append(
                DriftFinding(
                    kind=DriftKind.SCHEMA_DRIFT,
                    severity=DriftSeverity.WARNING,
                    target=target,
                    message=f"schema value mismatch at {target}",
                    expected=exp_val,
                    observed=obs_val,
                    recommended_action="recompile",
                )
            )

    for key in sorted(obs_keys.keys() - exp_keys.keys()):
        target = f"{prefix}.{key}"
        findings.append(
            DriftFinding(
                kind=DriftKind.SCHEMA_DRIFT,
                severity=DriftSeverity.WARNING,
                target=target,
                message=f"unexpected schema key: {target}",
                expected=None,
                observed=obs_keys[key],
                recommended_action="review",
            )
        )
    return findings


def _select_primary_kind(findings: Sequence[DriftFinding]) -> DriftKind:
    if not findings:
        return DriftKind.NONE
    return max(
        (f.kind for f in findings),
        key=lambda kind: _KIND_PRECEDENCE.get(kind, 0),
    )


def _select_severity(findings: Sequence[DriftFinding]) -> DriftSeverity:
    if not findings:
        return DriftSeverity.INFO
    return max(
        (f.severity for f in findings),
        key=lambda sev: _SEVERITY_PRECEDENCE.get(sev, 0),
    )


def _select_recommended_action(
    findings: Sequence[DriftFinding],
    primary_kind: DriftKind,
) -> str:
    if not findings or primary_kind == DriftKind.NONE:
        return "none"
    for finding in findings:
        if finding.kind == primary_kind and finding.recommended_action == "recompile":
            return "recompile"
    for finding in findings:
        if finding.recommended_action == "recompile":
            return "recompile"
    for finding in findings:
        if finding.kind == primary_kind and finding.recommended_action:
            return finding.recommended_action
    return "recompile"


def detect_drift(
    skill_id: str,
    *,
    expected_selectors: Mapping[str, Any] | None = None,
    observed_selectors: Mapping[str, Any] | None = None,
    expected_ui: Mapping[str, Any] | None = None,
    observed_ui: Mapping[str, Any] | None = None,
    expected_schema: Mapping[str, Any] | None = None,
    observed_schema: Mapping[str, Any] | None = None,
    schema_errors: Sequence[str] | None = None,
    dry_run_ok: bool = True,
    dry_run_error: str = "",
    integrity_ok: bool = True,
    integrity_error: str = "",
    breaker_state: str = "closed",
    error: str = "",
    details: Mapping[str, Any] | None = None,
) -> DriftReport:
    """Deterministically classify drift signals for a SmartScript skill."""
    findings: list[DriftFinding] = []

    if not integrity_ok:
        int_msg = str(integrity_error or "").strip() or "integrity verification failed"
        findings.append(
            DriftFinding(
                kind=DriftKind.INTEGRITY_DRIFT,
                severity=DriftSeverity.CRITICAL,
                target="manifest.integrity",
                message=int_msg,
                expected="valid_integrity",
                observed=int_msg,
                recommended_action="recompile",
            )
        )

    if schema_errors:
        for idx, raw_err in enumerate(schema_errors):
            err_msg = str(raw_err or "").strip()
            if not err_msg:
                continue
            findings.append(
                DriftFinding(
                    kind=DriftKind.SCHEMA_DRIFT,
                    severity=DriftSeverity.CRITICAL,
                    target=f"cli_schema[{idx}]",
                    message=err_msg,
                    expected="valid_cli_schema",
                    observed=err_msg,
                    recommended_action="recompile",
                )
            )

    if expected_schema is not None and observed_schema is not None:
        findings.extend(_classify_schema_mapping(expected_schema, observed_schema, "schema"))

    findings.extend(_classify_selectors(expected_selectors, observed_selectors))

    if expected_ui is not None and observed_ui is not None:
        findings.extend(_classify_ui_mapping(expected_ui, observed_ui, "ui"))

    state = str(breaker_state or "").strip()
    if state == "demoted":
        findings.append(
            DriftFinding(
                kind=DriftKind.RUNTIME_DRIFT,
                severity=DriftSeverity.CRITICAL,
                target="breaker.state",
                message="circuit breaker demoted",
                expected="closed",
                observed=state,
                recommended_action="recompile",
            )
        )
    elif state == "open":
        findings.append(
            DriftFinding(
                kind=DriftKind.RUNTIME_DRIFT,
                severity=DriftSeverity.WARNING,
                target="breaker.state",
                message="circuit breaker open",
                expected="closed",
                observed=state,
                recommended_action="recompile",
            )
        )
    elif state not in _VALID_ACTIVE_BREAKER_STATES:
        findings.append(
            DriftFinding(
                kind=DriftKind.RUNTIME_DRIFT,
                severity=DriftSeverity.CRITICAL,
                target="breaker.state",
                message=f"invalid circuit breaker state: {state!r}",
                expected="closed",
                observed=state,
                recommended_action="recompile",
            )
        )

    if not dry_run_ok:
        dry_msg = str(dry_run_error or "").strip() or "dry-run validation failed"
        findings.append(
            DriftFinding(
                kind=DriftKind.RUNTIME_DRIFT,
                severity=DriftSeverity.WARNING,
                target="runtime.dry_run",
                message=dry_msg,
                expected=True,
                observed=False,
                recommended_action="recompile",
            )
        )

    err_text = str(error or "").strip()
    if err_text:
        already_captured = any(
            f.kind in (DriftKind.INTEGRITY_DRIFT, DriftKind.SCHEMA_DRIFT, DriftKind.RUNTIME_DRIFT)
            and (f.message == err_text or f.message in err_text)
            for f in findings
        )
        if not already_captured:
            findings.append(
                DriftFinding(
                    kind=DriftKind.RUNTIME_DRIFT,
                    severity=DriftSeverity.WARNING,
                    target="runtime.error",
                    message=err_text,
                    expected="no_error",
                    observed=err_text,
                    recommended_action="recompile",
                )
            )

    primary_kind = _select_primary_kind(findings)
    severity = _select_severity(findings)
    drifted = len(findings) > 0
    recommended_action = _select_recommended_action(findings, primary_kind)

    return DriftReport(
        skill_id=skill_id,
        drifted=drifted,
        primary_kind=primary_kind,
        severity=severity,
        recommended_action=recommended_action,
        findings=tuple(findings),
        timestamp_utc=_utc_now_iso(),
        details=_safe_copy(dict(details)) if details is not None else {},
    )
