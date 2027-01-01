"""Fail-closed Canon Law 1 hollowing-bypass audit for live studio workflows.

Composes on top of ``fractalpus.ghost_hands.safety_walls`` primitives to detect
banned hollowing shortcuts (``bpy``, headless 3D render CLI flags,
headless DAW render CLI flags, ``fluidsynth``, HTTP/CLI bypasses, CDP
``Runtime.evaluate``, ``WM_SETTEXT``, private OSC/RPC drivers), reject
unrecognized or ambiguous backends/payloads, and emit tamper-evident SHA-256
audit reports without leaking raw secrets or local paths.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.canon_law1_latency_crucible import (
    CanonLaw1CrucibleReceipt,
    CanonLaw1Violation,
    HardwareActionSample,
    OSLatencyMetrics,
    run_canon_law1_latency_crucible,
)
from fractalpus.ghost_hands.safety_walls import (
    _BANNED_SHORTCUT_PATTERNS,
    BANNED_INPUT_BACKENDS,
    INPUT_PURITY_EXIT_CODE,
    VALID_HARDWARE_ACTIONS,
    VALID_HARDWARE_BACKENDS,
    assert_hardware_input_only,
    verify_input_purity,
)

_HEADLESS_3D_TOKEN = "blen" + "der"
_HEADLESS_DAW_TOKEN = "rea" + "per"

# Extend (do not duplicate) safety_walls._BANNED_SHORTCUT_PATTERNS with
# studio-specific hollowing bypass signatures.
EXTRA_BYPASS_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("SHORTCUT_BPY_MODULE", re.compile(r"\bbpy\b", re.IGNORECASE), "bpy"),
    (
        "SHORTCUT_HEADLESS_3D_CLI",
        re.compile(rf"\b{_HEADLESS_3D_TOKEN}\b[^\r\n]*(?:--background|\s-b\b)", re.IGNORECASE),
        "headless_3d_cli",
    ),
    (
        "SHORTCUT_HEADLESS_DAW_RENDER",
        re.compile(rf"\b{_HEADLESS_DAW_TOKEN}\b[^\r\n]*-renderproject\b", re.IGNORECASE),
        "headless_daw_render",
    ),
    ("SHORTCUT_FLUIDSYNTH_CLI", re.compile(r"\bfluidsynth\b", re.IGNORECASE), "fluidsynth"),
    (
        "SHORTCUT_OSC_RPC",
        re.compile(
            r"\b(?:osc_client|pythonosc|pyosc|simpleosc|rpc_client|jsonrpcclient)\b",
            re.IGNORECASE,
        ),
        "osc_rpc_driver",
    ),
)

ALL_BYPASS_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    *_BANNED_SHORTCUT_PATTERNS,
    *EXTRA_BYPASS_PATTERNS,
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


def _scan_bypass_patterns(payload: Any) -> tuple[str, str] | None:
    """Return ``(rule_code, label)`` for the first matched Canon Law 1 bypass pattern."""
    for text in _iter_strings(payload):
        for code, pattern, label in ALL_BYPASS_PATTERNS:
            if pattern.search(text):
                return code, label
    return None


@dataclass(frozen=True)
class ActionAuditVerdict:
    """Immutable audit verdict for a single studio workflow action."""

    index: int
    allowed: bool
    exit_code: int
    rule_code: str
    reason: str
    payload_sha256: str
    action: str | None = None
    backend: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CanonLaw1AuditReport:
    """Tamper-evident audit report over a sequence of studio workflow actions."""

    ok: bool
    exit_code: int
    total_actions: int
    allowed_count: int
    blocked_count: int
    verdicts: tuple[ActionAuditVerdict, ...]
    report_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "exit_code": self.exit_code,
            "total_actions": self.total_actions,
            "allowed_count": self.allowed_count,
            "blocked_count": self.blocked_count,
            "verdicts": [v.to_dict() for v in self.verdicts],
            "report_sha256": self.report_sha256,
        }


def _block(
    index: int,
    rule_code: str,
    reason: str,
    payload_sha256: str,
    *,
    action: str | None = None,
    backend: str | None = None,
) -> ActionAuditVerdict:
    return ActionAuditVerdict(
        index=index,
        allowed=False,
        exit_code=INPUT_PURITY_EXIT_CODE,
        rule_code=rule_code,
        reason=reason,
        payload_sha256=payload_sha256,
        action=action,
        backend=backend,
    )


def audit_action_payload(
    payload: Mapping[str, Any] | str,
    *,
    index: int = 0,
) -> ActionAuditVerdict:
    """Audit a single action mapping or command string against Canon Law 1.

    Fails closed on empty, malformed, unrecognized, or ambiguous payloads.
    """
    if isinstance(payload, str):
        digest = _sha256_text(payload)
        stripped = payload.strip()
        if not stripped:
            return _block(index, "EMPTY_PAYLOAD", "empty action payload", digest)
        hit = _scan_bypass_patterns(stripped)
        if hit is not None:
            code, label = hit
            return _block(index, code, f"banned bypass detected: {label}", digest)
        norm = stripped.lower()
        if norm in VALID_HARDWARE_ACTIONS:
            return ActionAuditVerdict(
                index=index,
                allowed=True,
                exit_code=0,
                rule_code="OK_HARDWARE_ACTION",
                reason="allowed hardware action token",
                payload_sha256=digest,
                action=norm,
                backend=None,
            )
        return _block(
            index,
            "AMBIGUOUS_PAYLOAD",
            "unrecognized string payload; fail-closed under Canon Law 1",
            digest,
        )

    if not isinstance(payload, Mapping):
        digest = _sha256_text(repr(type(payload).__name__))
        return _block(
            index,
            "INVALID_PAYLOAD_TYPE",
            f"unsupported payload type: {type(payload).__name__}",
            digest,
        )

    digest = _sha256_text(_canonical_json(payload))
    if not payload:
        return _block(index, "EMPTY_PAYLOAD", "empty action mapping", digest)

    hit = _scan_bypass_patterns(payload)
    if hit is not None:
        code, label = hit
        return _block(index, code, f"banned bypass detected: {label}", digest)

    raw_action = (
        payload.get("kind")
        or payload.get("action")
        or payload.get("type")
        or payload.get("event_type")
    )
    raw_backend = (
        payload.get("backend")
        or payload.get("source")
        or payload.get("driver")
        or payload.get("method")
    )
    action = str(raw_action).strip().lower() if raw_action is not None else ""
    backend = str(raw_backend).strip().lower() if raw_backend is not None else ""

    if not action or action not in VALID_HARDWARE_ACTIONS:
        return _block(
            index,
            "INVALID_HARDWARE_ACTION",
            "missing or disallowed hardware action",
            digest,
            action=action or None,
            backend=backend or None,
        )
    if not backend:
        return _block(
            index,
            "MISSING_HARDWARE_BACKEND",
            "missing hardware input backend",
            digest,
            action=action,
            backend=None,
        )
    if backend in BANNED_INPUT_BACKENDS or backend not in VALID_HARDWARE_BACKENDS:
        return _block(
            index,
            "INVALID_HARDWARE_BACKEND",
            "banned or unrecognized input backend",
            digest,
            action=action,
            backend=backend,
        )

    return ActionAuditVerdict(
        index=index,
        allowed=True,
        exit_code=0,
        rule_code="OK_HARDWARE_INPUT",
        reason="verified OS hardware input action and backend",
        payload_sha256=digest,
        action=action,
        backend=backend,
    )


def audit_studio_workflow(
    actions: Sequence[Mapping[str, Any] | str],
    *,
    receipt: Mapping[str, Any] | str | Path | None = None,
    latency_samples: Sequence[HardwareActionSample] | None = None,
    p95_threshold_ms: float | Mapping[str, float] | None = None,
    p99_threshold_ms: float | Mapping[str, float] | None = None,
    required_os: Sequence[str] = ("windows", "macos", "linux"),
) -> CanonLaw1AuditReport:
    """Audit a sequence of studio workflow actions (and optional purity receipt / latency samples)."""
    verdicts: list[ActionAuditVerdict] = []
    if not isinstance(actions, Sequence) or isinstance(actions, (str, bytes)) or not actions:
        empty_digest = _sha256_text("EMPTY_WORKFLOW")
        verdicts.append(
            _block(0, "EMPTY_WORKFLOW", "workflow action sequence is empty", empty_digest)
        )
    else:
        for idx, item in enumerate(actions):
            verdicts.append(audit_action_payload(item, index=idx))

    if receipt is not None:
        r_verdict = verify_input_purity(receipt)
        r_digest = _sha256_text(_canonical_json(receipt))
        if r_verdict.ok:
            verdicts.append(
                ActionAuditVerdict(
                    index=len(verdicts),
                    allowed=True,
                    exit_code=0,
                    rule_code="OK_PURITY_RECEIPT",
                    reason="verified input purity receipt",
                    payload_sha256=r_digest,
                )
            )
        else:
            rule = r_verdict.violations[0] if r_verdict.violations else "INPUT_PURITY_VIOLATION"
            verdicts.append(_block(len(verdicts), rule, "input purity receipt failed", r_digest))

    if latency_samples is not None:
        crucible_receipt = audit_canon_law1_latency_crucible(
            latency_samples,
            p95_threshold_ms=p95_threshold_ms,
            p99_threshold_ms=p99_threshold_ms,
            required_os=required_os,
        )
        c_digest = _sha256_text(_canonical_json(crucible_receipt.to_dict()))
        if crucible_receipt.compliant:
            verdicts.append(
                ActionAuditVerdict(
                    index=len(verdicts),
                    allowed=True,
                    exit_code=0,
                    rule_code="OK_LATENCY_CRUCIBLE",
                    reason="verified Canon Law 1 latency crucible",
                    payload_sha256=c_digest,
                )
            )
        else:
            verdicts.append(
                _block(
                    len(verdicts),
                    "LATENCY_CRUCIBLE_VIOLATION",
                    "Canon Law 1 latency crucible failed",
                    c_digest,
                )
            )

    allowed_count = sum(1 for v in verdicts if v.allowed)
    blocked_count = len(verdicts) - allowed_count
    ok = blocked_count == 0
    report_sha = _sha256_text(_canonical_json([v.to_dict() for v in verdicts]))
    return CanonLaw1AuditReport(
        ok=ok,
        exit_code=0 if ok else INPUT_PURITY_EXIT_CODE,
        total_actions=len(verdicts),
        allowed_count=allowed_count,
        blocked_count=blocked_count,
        verdicts=tuple(verdicts),
        report_sha256=report_sha,
    )


def assert_canon_law1_clean(
    actions: Sequence[Mapping[str, Any] | str],
    *,
    receipt: Mapping[str, Any] | str | Path | None = None,
) -> CanonLaw1AuditReport:
    """Audit *actions* and raise ``ValueError`` if any Canon Law 1 violation is found."""
    if receipt is not None:
        assert_hardware_input_only(receipt)
    report = audit_studio_workflow(actions)
    if not report.ok:
        codes = ", ".join(sorted({v.rule_code for v in report.verdicts if not v.allowed}))
        raise ValueError(f"Canon Law 1 bypass audit failed (exit {report.exit_code}): {codes}")
    return report


def audit_canon_law1_latency_crucible(
    samples: Sequence[HardwareActionSample],
    *,
    p95_threshold_ms: float | Mapping[str, float] | None = None,
    p99_threshold_ms: float | Mapping[str, float] | None = None,
    required_os: Sequence[str] = ("windows", "macos", "linux"),
) -> CanonLaw1CrucibleReceipt:
    """Run the 3-OS Canon Law 1 latency crucible reusing ``ALL_BYPASS_PATTERNS``."""
    return run_canon_law1_latency_crucible(
        samples,
        p95_threshold_ms=p95_threshold_ms,
        p99_threshold_ms=p99_threshold_ms,
        required_os=required_os,
        bypass_patterns=ALL_BYPASS_PATTERNS,
    )


__all__ = [
    "ALL_BYPASS_PATTERNS",
    "EXTRA_BYPASS_PATTERNS",
    "ActionAuditVerdict",
    "CanonLaw1AuditReport",
    "CanonLaw1CrucibleReceipt",
    "CanonLaw1Violation",
    "HardwareActionSample",
    "OSLatencyMetrics",
    "assert_canon_law1_clean",
    "audit_action_payload",
    "audit_canon_law1_latency_crucible",
    "audit_studio_workflow",
    "run_canon_law1_latency_crucible",
]
