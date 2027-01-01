"""Live 3-OS Ghost Hands input-latency and read-only accessibility compliance crucible.

Validates hardware-write input latency distributions (p95/p99/max) across
``windows``, ``macos``, and ``linux`` profiles while enforcing Canon Law 1:
- genuine OS hardware-write backends and actions only
- strictly read-only accessibility hooks (UIA, AX, AT-SPI)
- zero hollowing/bypass commands (reusing ``safety_walls`` and
  ``canon_law1_bypass_audit.ALL_BYPASS_PATTERNS`` with zero regex duplication)
- fail-closed validation with tamper-evident SHA-256 receipts.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from fractalpus.ghost_hands.safety_walls import (
    BANNED_INPUT_BACKENDS,
    INPUT_PURITY_EXIT_CODE,
    VALID_HARDWARE_ACTIONS,
    VALID_HARDWARE_BACKENDS,
)

SUPPORTED_OS_PROFILES: tuple[str, ...] = ("windows", "macos", "linux")
_SUPPORTED_OS_SET: frozenset[str] = frozenset(SUPPORTED_OS_PROFILES)

VALID_A11Y_HOOKS: frozenset[str] = frozenset(
    {"uia", "ax", "at-spi", "at_spi", "atspi", "accessibility"}
)

READ_ONLY_A11Y_MODES: frozenset[str] = frozenset(
    {"read_only", "read", "readonly", "observe", "inspect", "snapshot", "passive_read"}
)

_A11Y_MUTATION_MODES: frozenset[str] = frozenset(
    {
        "write",
        "mutate",
        "set_value",
        "setvalue",
        "invoke",
        "invoke_mutate",
        "read_write",
        "readwrite",
        "rw",
        "edit",
        "modify",
        "send_keys",
        "set_text",
        "settext",
        "replace",
        "click_via_a11y",
        "type_via_a11y",
    }
)

_A11Y_MUTATION_TOKENS: frozenset[str] = frozenset(
    {"write", "mutate", "mutating", "invoke", "setvalue", "settext", "edit", "modify", "replace"}
)


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _iter_strings(obj: Any) -> list[str]:
    found: list[str] = []
    if isinstance(obj, str):
        found.append(obj)
    elif isinstance(obj, Mapping):
        for k, v in obj.items():
            if isinstance(k, str):
                found.append(k)
            found.extend(_iter_strings(v))
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            found.extend(_iter_strings(item))
    return found


def _get_bypass_patterns(
    bypass_patterns: Sequence[tuple[str, re.Pattern[str], str]] | None,
) -> Sequence[tuple[str, re.Pattern[str], str]]:
    if bypass_patterns is not None:
        return bypass_patterns
    from fractalpus.ghost_hands.canon_law1_bypass_audit import ALL_BYPASS_PATTERNS

    return ALL_BYPASS_PATTERNS


def _scan_bypass_patterns(
    payload: Any,
    patterns: Sequence[tuple[str, re.Pattern[str], str]],
) -> tuple[str, str] | None:
    """Return ``(rule_code, label)`` for the first matched bypass pattern."""
    for text in _iter_strings(payload):
        for code, pattern, label in patterns:
            if pattern.search(text):
                return code, label
    return None


def _percentile(values: Sequence[float], pct: float) -> float:
    """Compute exact nearest-rank percentile for a non-empty sequence."""
    ordered = sorted(values)
    rank = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return float(ordered[rank])


def _is_valid_latency(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value) and float(value) >= 0.0


def _resolve_threshold(
    threshold: float | Mapping[str, float] | None,
    os_name: str,
) -> tuple[float | None, bool]:
    """Return ``(threshold_value, is_valid)`` for *os_name*."""
    if threshold is None:
        return None, True
    if isinstance(threshold, Mapping):
        lowered = {str(k).strip().lower(): v for k, v in threshold.items()}
        if os_name not in lowered:
            return None, True
        val = lowered[os_name]
        if val is None:
            return None, True
        if not _is_valid_latency(val):
            return None, False
        return float(val), True
    if not _is_valid_latency(threshold):
        return None, False
    return float(threshold), True


def _is_a11y_mutation_mode(norm_mode: str) -> bool:
    if norm_mode in _A11Y_MUTATION_MODES:
        return True
    tokens = {tok for tok in re.split(r"[^a-z0-9]+", norm_mode) if tok}
    return bool(tokens & _A11Y_MUTATION_TOKENS)


@dataclass(frozen=True)
class HardwareActionSample:
    """Single hardware-write action sample captured for Canon Law 1 latency crucible."""

    sample_id: str
    os_name: str
    action: str
    backend: str
    latency_ms: float
    a11y_hook: str | None = None
    a11y_mode: str | None = None
    command: str | None = None
    metadata: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class CanonLaw1Violation:
    """Structured violation emitted when a crucible check fails closed."""

    code: str
    sample_id: str | None
    os_name: str | None
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "sample_id": self.sample_id,
            "os_name": self.os_name,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class OSLatencyMetrics:
    """Per-OS hardware-write latency summary."""

    os_name: str
    sample_count: int
    p95_ms: float
    p99_ms: float
    max_ms: float
    threshold_p95_ms: float | None
    threshold_p99_ms: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "os_name": self.os_name,
            "sample_count": self.sample_count,
            "p95_ms": self.p95_ms,
            "p99_ms": self.p99_ms,
            "max_ms": self.max_ms,
            "threshold_p95_ms": self.threshold_p95_ms,
            "threshold_p99_ms": self.threshold_p99_ms,
        }


@dataclass(frozen=True)
class CanonLaw1CrucibleReceipt:
    """Tamper-evident SHA-256 receipt for a 3-OS Canon Law 1 latency crucible run."""

    compliant: bool
    exit_code: int
    timestamp_utc: str
    required_os_profiles: tuple[str, ...]
    per_os_metrics: dict[str, OSLatencyMetrics]
    violations: tuple[CanonLaw1Violation, ...]
    offending_sample_ids: tuple[str, ...]
    receipt_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "compliant": self.compliant,
            "exit_code": self.exit_code,
            "timestamp_utc": self.timestamp_utc,
            "required_os_profiles": list(self.required_os_profiles),
            "per_os_metrics": {k: v.to_dict() for k, v in sorted(self.per_os_metrics.items())},
            "violations": [v.to_dict() for v in self.violations],
            "offending_sample_ids": list(self.offending_sample_ids),
            "receipt_sha256": self.receipt_sha256,
        }


def _record_violation(
    violations: list[CanonLaw1Violation],
    offending_ids: list[str],
    *,
    code: str,
    sample_id: str | None,
    os_name: str | None,
    detail: str,
) -> None:
    violations.append(
        CanonLaw1Violation(code=code, sample_id=sample_id, os_name=os_name, detail=detail)
    )
    if sample_id and sample_id not in offending_ids:
        offending_ids.append(sample_id)


def _validate_sample_a11y(
    sample: HardwareActionSample,
    norm_os: str | None,
    violations: list[CanonLaw1Violation],
    offending_ids: list[str],
) -> None:
    hook = sample.a11y_hook.strip().lower() if isinstance(sample.a11y_hook, str) else ""
    mode = sample.a11y_mode.strip().lower() if isinstance(sample.a11y_mode, str) else ""

    if not hook and not mode:
        return

    if hook and not mode:
        _record_violation(
            violations,
            offending_ids,
            code="A11Y_NON_READONLY_HOOK",
            sample_id=sample.sample_id,
            os_name=norm_os,
            detail=f"accessibility hook '{hook}' missing explicit read-only mode",
        )
        return

    if _is_a11y_mutation_mode(mode):
        _record_violation(
            violations,
            offending_ids,
            code="A11Y_MUTATION_VIOLATION",
            sample_id=sample.sample_id,
            os_name=norm_os,
            detail=f"accessibility hook '{hook or 'unspecified'}' attempted mutation mode '{mode}'",
        )
        return

    if mode not in READ_ONLY_A11Y_MODES:
        _record_violation(
            violations,
            offending_ids,
            code="A11Y_NON_READONLY_HOOK",
            sample_id=sample.sample_id,
            os_name=norm_os,
            detail=f"accessibility hook '{hook or 'unspecified'}' uses non-read-only mode '{mode}'",
        )


def _build_receipt(
    *,
    timestamp_utc: str,
    required_os_profiles: tuple[str, ...],
    per_os_metrics: dict[str, OSLatencyMetrics],
    violations: list[CanonLaw1Violation],
    offending_ids: list[str],
) -> CanonLaw1CrucibleReceipt:
    compliant = len(violations) == 0
    exit_code = 0 if compliant else INPUT_PURITY_EXIT_CODE
    body = {
        "compliant": compliant,
        "exit_code": exit_code,
        "timestamp_utc": timestamp_utc,
        "required_os_profiles": list(required_os_profiles),
        "per_os_metrics": {k: v.to_dict() for k, v in sorted(per_os_metrics.items())},
        "violations": [v.to_dict() for v in violations],
        "offending_sample_ids": list(offending_ids),
    }
    digest = _sha256_text(_canonical_json(body))
    return CanonLaw1CrucibleReceipt(
        compliant=compliant,
        exit_code=exit_code,
        timestamp_utc=timestamp_utc,
        required_os_profiles=required_os_profiles,
        per_os_metrics=per_os_metrics,
        violations=tuple(violations),
        offending_sample_ids=tuple(offending_ids),
        receipt_sha256=digest,
    )


def run_canon_law1_latency_crucible(
    samples: Sequence[HardwareActionSample],
    *,
    p95_threshold_ms: float | Mapping[str, float] | None = None,
    p99_threshold_ms: float | Mapping[str, float] | None = None,
    required_os: Sequence[str] = SUPPORTED_OS_PROFILES,
    bypass_patterns: Sequence[tuple[str, re.Pattern[str], str]] | None = None,
) -> CanonLaw1CrucibleReceipt:
    """Execute the 3-OS Canon Law 1 input-latency and read-only a11y crucible."""
    timestamp_utc = datetime.datetime.now(datetime.timezone.utc).isoformat()
    req_os = tuple(str(os_id).strip().lower() for os_id in required_os)
    violations: list[CanonLaw1Violation] = []
    offending_ids: list[str] = []
    patterns = _get_bypass_patterns(bypass_patterns)

    if not samples:
        _record_violation(
            violations,
            offending_ids,
            code="EMPTY_SAMPLES",
            sample_id=None,
            os_name=None,
            detail="no hardware action samples provided to crucible",
        )
        return _build_receipt(
            timestamp_utc=timestamp_utc,
            required_os_profiles=req_os,
            per_os_metrics={},
            violations=violations,
            offending_ids=offending_ids,
        )

    per_os_entries: dict[str, list[tuple[str, float]]] = {}
    seen_os: set[str] = set()

    for sample in samples:
        sid = str(sample.sample_id) if sample.sample_id is not None else ""
        norm_os = sample.os_name.strip().lower() if isinstance(sample.os_name, str) else ""
        if norm_os not in _SUPPORTED_OS_SET:
            _record_violation(
                violations,
                offending_ids,
                code="INVALID_OS_PROFILE",
                sample_id=sid or None,
                os_name=norm_os or None,
                detail=f"unsupported or invalid os_name '{norm_os}'",
            )
            os_key: str | None = None
        else:
            seen_os.add(norm_os)
            os_key = norm_os

        # Latency validation
        if not _is_valid_latency(sample.latency_ms):
            _record_violation(
                violations,
                offending_ids,
                code="INVALID_LATENCY",
                sample_id=sid or None,
                os_name=os_key,
                detail=f"invalid latency_ms value: {sample.latency_ms!r}",
            )
        elif os_key is not None:
            per_os_entries.setdefault(os_key, []).append((sid, float(sample.latency_ms)))

        # Hardware action validation
        norm_action = sample.action.strip().lower() if isinstance(sample.action, str) else ""
        if not norm_action or norm_action not in VALID_HARDWARE_ACTIONS:
            _record_violation(
                violations,
                offending_ids,
                code="INVALID_HARDWARE_ACTION",
                sample_id=sid or None,
                os_name=os_key,
                detail=f"missing or disallowed hardware action '{norm_action}'",
            )

        # Hardware backend validation
        norm_backend = sample.backend.strip().lower() if isinstance(sample.backend, str) else ""
        if not norm_backend:
            _record_violation(
                violations,
                offending_ids,
                code="MISSING_HARDWARE_BACKEND",
                sample_id=sid or None,
                os_name=os_key,
                detail="missing hardware input backend",
            )
        elif norm_backend in BANNED_INPUT_BACKENDS or norm_backend not in VALID_HARDWARE_BACKENDS:
            _record_violation(
                violations,
                offending_ids,
                code="INVALID_HARDWARE_BACKEND",
                sample_id=sid or None,
                os_name=os_key,
                detail=f"banned or unrecognized hardware backend '{norm_backend}'",
            )

        # Accessibility read-only enforcement
        _validate_sample_a11y(sample, os_key, violations, offending_ids)

        # Banned bypass / hollowing scan across command, action, backend, a11y, metadata
        scan_payload: list[Any] = [
            sample.action,
            sample.backend,
            sample.a11y_hook,
            sample.a11y_mode,
            sample.command,
            sample.metadata,
        ]
        hit = _scan_bypass_patterns(scan_payload, patterns)
        if hit is not None:
            rule_code, label = hit
            _record_violation(
                violations,
                offending_ids,
                code=rule_code,
                sample_id=sid or None,
                os_name=os_key,
                detail=f"banned bypass detected: {label}",
            )

    # Verify required OS profiles are all present
    for os_name in req_os:
        if os_name not in _SUPPORTED_OS_SET:
            _record_violation(
                violations,
                offending_ids,
                code="INVALID_OS_PROFILE",
                sample_id=None,
                os_name=os_name,
                detail=f"unsupported required OS profile '{os_name}'",
            )
        elif os_name not in seen_os:
            _record_violation(
                violations,
                offending_ids,
                code="MISSING_OS_PROFILE",
                sample_id=None,
                os_name=os_name,
                detail=f"missing required OS profile '{os_name}'",
            )

    # Compute per-OS latency distributions and check caller-supplied thresholds
    per_os_metrics: dict[str, OSLatencyMetrics] = {}
    for os_name, entries in sorted(per_os_entries.items()):
        latencies = [lat for _, lat in entries]
        p95 = _percentile(latencies, 95.0)
        p99 = _percentile(latencies, 99.0)
        max_lat = float(max(latencies))

        thresh_p95, p95_valid = _resolve_threshold(p95_threshold_ms, os_name)
        thresh_p99, p99_valid = _resolve_threshold(p99_threshold_ms, os_name)

        if not p95_valid:
            _record_violation(
                violations,
                offending_ids,
                code="INVALID_THRESHOLD",
                sample_id=None,
                os_name=os_name,
                detail="invalid p95 latency threshold supplied",
            )
        elif thresh_p95 is not None and p95 > thresh_p95:
            spikes = [sid for sid, lat in entries if lat > thresh_p95]
            if spikes:
                for sid in spikes:
                    _record_violation(
                        violations,
                        offending_ids,
                        code="LATENCY_P95_EXCEEDED",
                        sample_id=sid or None,
                        os_name=os_name,
                        detail=f"p95 {p95:.3f}ms exceeded threshold {thresh_p95:.3f}ms",
                    )
            else:
                _record_violation(
                    violations,
                    offending_ids,
                    code="LATENCY_P95_EXCEEDED",
                    sample_id=None,
                    os_name=os_name,
                    detail=f"p95 {p95:.3f}ms exceeded threshold {thresh_p95:.3f}ms",
                )

        if not p99_valid:
            _record_violation(
                violations,
                offending_ids,
                code="INVALID_THRESHOLD",
                sample_id=None,
                os_name=os_name,
                detail="invalid p99 latency threshold supplied",
            )
        elif thresh_p99 is not None and p99 > thresh_p99:
            spikes = [sid for sid, lat in entries if lat > thresh_p99]
            if spikes:
                for sid in spikes:
                    _record_violation(
                        violations,
                        offending_ids,
                        code="LATENCY_P99_EXCEEDED",
                        sample_id=sid or None,
                        os_name=os_name,
                        detail=f"p99 {p99:.3f}ms exceeded threshold {thresh_p99:.3f}ms",
                    )
            else:
                _record_violation(
                    violations,
                    offending_ids,
                    code="LATENCY_P99_EXCEEDED",
                    sample_id=None,
                    os_name=os_name,
                    detail=f"p99 {p99:.3f}ms exceeded threshold {thresh_p99:.3f}ms",
                )

        per_os_metrics[os_name] = OSLatencyMetrics(
            os_name=os_name,
            sample_count=len(entries),
            p95_ms=p95,
            p99_ms=p99,
            max_ms=max_lat,
            threshold_p95_ms=thresh_p95,
            threshold_p99_ms=thresh_p99,
        )

    return _build_receipt(
        timestamp_utc=timestamp_utc,
        required_os_profiles=req_os,
        per_os_metrics=per_os_metrics,
        violations=violations,
        offending_ids=offending_ids,
    )


__all__ = [
    "READ_ONLY_A11Y_MODES",
    "SUPPORTED_OS_PROFILES",
    "VALID_A11Y_HOOKS",
    "CanonLaw1CrucibleReceipt",
    "CanonLaw1Violation",
    "HardwareActionSample",
    "OSLatencyMetrics",
    "run_canon_law1_latency_crucible",
]
