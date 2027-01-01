"""5-Harness Capability Matrix Auditor (FU-2 #9030).

Fail-closed auditor verifying that all 5 canonical harnesses
(``antigravity``, ``claude-code``, ``codex``, ``cursor``, ``gemini-cli``)
declare:

- required hook events (default: ``PreToolUse``, ``SessionStart``),
- an active fail-closed guard (``fail_closed_guard is True``), and
- required core MCP capabilities (default: ``tools``, ``resources``, ``prompts``).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from fractalpus.native_cutover.harness_hook_compiler import SUPPORTED_TARGETS

REQUIRED_HARNESSES: tuple[str, ...] = tuple(sorted(SUPPORTED_TARGETS))
REQUIRED_HOOK_EVENTS: tuple[str, ...] = ("PreToolUse", "SessionStart")
DEFAULT_CORE_MCP_CAPABILITIES: tuple[str, ...] = ("prompts", "resources", "tools")


@dataclass(frozen=True)
class CapabilityViolation:
    """Single deterministic compliance violation discovered during audit."""

    harness: str
    category: str
    item: str
    detail: str

    def to_dict(self) -> dict[str, str]:
        return {
            "harness": self.harness,
            "category": self.category,
            "item": self.item,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class HarnessCapabilityAuditResult:
    """Per-harness capability compliance result."""

    harness: str
    compliant: bool
    missing_hooks: tuple[str, ...]
    fail_closed_guard_ok: bool
    missing_mcp_capabilities: tuple[str, ...]
    violations: tuple[CapabilityViolation, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "harness": self.harness,
            "compliant": self.compliant,
            "missing_hooks": list(self.missing_hooks),
            "fail_closed_guard_ok": self.fail_closed_guard_ok,
            "missing_mcp_capabilities": list(self.missing_mcp_capabilities),
            "violations": [violation.to_dict() for violation in self.violations],
        }


@dataclass(frozen=True)
class FiveHarnessCapabilityAuditReport:
    """Aggregate 5-harness capability audit report."""

    audited_utc: str
    all_harnesses_compliant: bool
    compliant_harnesses: tuple[str, ...]
    non_compliant_harnesses: tuple[str, ...]
    results: dict[str, HarnessCapabilityAuditResult]
    violations: tuple[CapabilityViolation, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "audited_utc": self.audited_utc,
            "all_harnesses_compliant": self.all_harnesses_compliant,
            "compliant_harnesses": list(self.compliant_harnesses),
            "non_compliant_harnesses": list(self.non_compliant_harnesses),
            "results": {name: result.to_dict() for name, result in self.results.items()},
            "violations": [violation.to_dict() for violation in self.violations],
        }


def default_five_harness_capability_matrix() -> dict[str, dict[str, Any]]:
    """Return a complete, compliant 5-harness capability matrix."""
    return {
        harness: {
            "hooks": {event: True for event in REQUIRED_HOOK_EVENTS},
            "fail_closed_guard": True,
            "mcp_capabilities": list(DEFAULT_CORE_MCP_CAPABILITIES),
        }
        for harness in REQUIRED_HARNESSES
    }


def _extract_present_hooks(raw_hooks: Any) -> set[str]:
    if isinstance(raw_hooks, Mapping):
        return {
            str(key).strip()
            for key, value in raw_hooks.items()
            if str(key).strip() and bool(value)
        }
    if isinstance(raw_hooks, Sequence) and not isinstance(raw_hooks, (str, bytes, bytearray)):
        return {str(item).strip() for item in raw_hooks if str(item).strip()}
    return set()


def _extract_present_mcp_capabilities(raw_caps: Any) -> set[str]:
    if isinstance(raw_caps, Mapping):
        return {
            str(key).strip()
            for key, value in raw_caps.items()
            if str(key).strip() and bool(value)
        }
    if isinstance(raw_caps, Sequence) and not isinstance(raw_caps, (str, bytes, bytearray)):
        return {str(item).strip() for item in raw_caps if str(item).strip()}
    if isinstance(raw_caps, (set, frozenset)):
        return {str(item).strip() for item in raw_caps if str(item).strip()}
    return set()


def _normalize_required(items: Sequence[str] | None, default: tuple[str, ...]) -> tuple[str, ...]:
    source = default if items is None else items
    return tuple(sorted({str(item).strip() for item in source if str(item).strip()}))


def _sort_violations(violations: list[CapabilityViolation]) -> tuple[CapabilityViolation, ...]:
    return tuple(
        sorted(
            violations,
            key=lambda v: (v.harness, v.category, v.item, v.detail),
        )
    )


def audit_five_harness_capabilities(
    capability_matrix: Mapping[str, Mapping[str, Any]] | None,
    *,
    required_hooks: Sequence[str] | None = None,
    required_mcp_capabilities: Sequence[str] | None = None,
) -> FiveHarnessCapabilityAuditReport:
    """Audit a 5-harness capability matrix with strict fail-closed semantics."""
    audited_utc = datetime.now(timezone.utc).isoformat()
    norm_hooks = _normalize_required(required_hooks, REQUIRED_HOOK_EVENTS)
    norm_caps = _normalize_required(required_mcp_capabilities, DEFAULT_CORE_MCP_CAPABILITIES)

    if not capability_matrix or not isinstance(capability_matrix, Mapping):
        empty_violation = CapabilityViolation(
            harness="<matrix>",
            category="matrix",
            item="empty_matrix",
            detail="Capability matrix is None or empty; failing closed.",
        )
        return FiveHarnessCapabilityAuditReport(
            audited_utc=audited_utc,
            all_harnesses_compliant=False,
            compliant_harnesses=(),
            non_compliant_harnesses=REQUIRED_HARNESSES,
            results={},
            violations=(empty_violation,),
        )

    all_violations: list[CapabilityViolation] = []
    results: dict[str, HarnessCapabilityAuditResult] = {}
    compliant: list[str] = []
    non_compliant: list[str] = []

    required_set = set(REQUIRED_HARNESSES)
    present_keys = sorted(str(key) for key in capability_matrix)

    # Check unknown harnesses first (fail closed).
    for key in present_keys:
        if key not in required_set:
            violation = CapabilityViolation(
                harness=key,
                category="matrix",
                item="unknown_harness",
                detail=f"Unknown harness '{key}' present in capability matrix.",
            )
            all_violations.append(violation)
            results[key] = HarnessCapabilityAuditResult(
                harness=key,
                compliant=False,
                missing_hooks=(),
                fail_closed_guard_ok=False,
                missing_mcp_capabilities=(),
                violations=(violation,),
            )
            non_compliant.append(key)

    # Check every required harness deterministically.
    for harness in REQUIRED_HARNESSES:
        if harness not in capability_matrix:
            violation = CapabilityViolation(
                harness=harness,
                category="matrix",
                item="missing_harness",
                detail=f"Required harness '{harness}' is missing from capability matrix.",
            )
            all_violations.append(violation)
            results[harness] = HarnessCapabilityAuditResult(
                harness=harness,
                compliant=False,
                missing_hooks=norm_hooks,
                fail_closed_guard_ok=False,
                missing_mcp_capabilities=norm_caps,
                violations=(violation,),
            )
            non_compliant.append(harness)
            continue

        entry = capability_matrix[harness]
        if not isinstance(entry, Mapping):
            violation = CapabilityViolation(
                harness=harness,
                category="matrix",
                item="invalid_entry",
                detail=f"Harness '{harness}' capability entry must be a mapping.",
            )
            all_violations.append(violation)
            results[harness] = HarnessCapabilityAuditResult(
                harness=harness,
                compliant=False,
                missing_hooks=norm_hooks,
                fail_closed_guard_ok=False,
                missing_mcp_capabilities=norm_caps,
                violations=(violation,),
            )
            non_compliant.append(harness)
            continue

        harness_violations: list[CapabilityViolation] = []

        present_hooks = _extract_present_hooks(entry.get("hooks"))
        missing_hooks = tuple(sorted(hook for hook in norm_hooks if hook not in present_hooks))
        for hook in missing_hooks:
            harness_violations.append(
                CapabilityViolation(
                    harness=harness,
                    category="hook",
                    item=hook,
                    detail=f"Harness '{harness}' is missing required hook '{hook}'.",
                )
            )

        fail_closed_guard_ok = entry.get("fail_closed_guard", False) is True
        if not fail_closed_guard_ok:
            harness_violations.append(
                CapabilityViolation(
                    harness=harness,
                    category="fail_closed_guard",
                    item="fail_closed_guard",
                    detail=f"Harness '{harness}' does not have fail_closed_guard enabled.",
                )
            )

        present_caps = _extract_present_mcp_capabilities(entry.get("mcp_capabilities"))
        missing_caps = tuple(sorted(cap for cap in norm_caps if cap not in present_caps))
        for cap in missing_caps:
            harness_violations.append(
                CapabilityViolation(
                    harness=harness,
                    category="mcp_capability",
                    item=cap,
                    detail=f"Harness '{harness}' is missing required MCP capability '{cap}'.",
                )
            )

        sorted_harness_violations = _sort_violations(harness_violations)
        all_violations.extend(sorted_harness_violations)
        is_compliant = len(sorted_harness_violations) == 0
        results[harness] = HarnessCapabilityAuditResult(
            harness=harness,
            compliant=is_compliant,
            missing_hooks=missing_hooks,
            fail_closed_guard_ok=fail_closed_guard_ok,
            missing_mcp_capabilities=missing_caps,
            violations=sorted_harness_violations,
        )
        if is_compliant:
            compliant.append(harness)
        else:
            non_compliant.append(harness)

    sorted_all = _sort_violations(all_violations)
    ordered_results = {name: results[name] for name in sorted(results)}
    return FiveHarnessCapabilityAuditReport(
        audited_utc=audited_utc,
        all_harnesses_compliant=len(sorted_all) == 0,
        compliant_harnesses=tuple(sorted(compliant)),
        non_compliant_harnesses=tuple(sorted(non_compliant)),
        results=ordered_results,
        violations=sorted_all,
    )


__all__ = [
    "DEFAULT_CORE_MCP_CAPABILITIES",
    "REQUIRED_HARNESSES",
    "REQUIRED_HOOK_EVENTS",
    "CapabilityViolation",
    "FiveHarnessCapabilityAuditReport",
    "HarnessCapabilityAuditResult",
    "audit_five_harness_capabilities",
    "default_five_harness_capability_matrix",
]
