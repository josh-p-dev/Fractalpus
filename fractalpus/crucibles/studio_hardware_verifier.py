"""Pure-Python Canon Law 1 verification harness for studio hardware runs.

Verifies that automated studio runs produce genuine OS hardware input receipts,
avoid hollowing/API/CLI bypasses, preserve Desktop-1 zero-focus-theft, and keep
media artifacts strictly inside local gitignored capture directories.

Pure Python stdlib only. Zero app hardcoding. Zero concurrency caps.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

from fractalpus.crucibles.hardware_input_audit import (
    DEFAULT_DESKTOP_1_IDS,
    GENUINE_HARDWARE_SOURCES,
    GENUINE_INPUT_EVENT_TYPES,
    HardwareInputProvenanceAuditor,  # noqa: F401
    audit_hardware_input_stream,
)

DEFAULT_ALLOWED_CAPTURE_PREFIXES: tuple[str, ...] = (".ops/captures/", ".ops/")

FOCUS_THEFT_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "foreground_change",
        "desktop_switch",
        "focus_theft",
        "window_activated",
    }
)


@dataclass(frozen=True)
class HollowingRule:
    """Generic regex rule detecting a hollowing or bypass action in traces."""

    rule_id: str
    pattern: str
    description: str
    severity: str = "error"
    flags: int = re.IGNORECASE

    def compiled(self) -> re.Pattern[str]:
        return re.compile(self.pattern, self.flags)


DEFAULT_HOLLOWING_RULES: tuple[HollowingRule, ...] = (
    HollowingRule(
        rule_id="HOLLOW_BLENDER_HEADLESS",
        pattern=r"\bblender\b[^\n]*?(?:--background|\s-b\b|--python\b)",
        description="Headless Blender CLI execution bypasses interactive studio UI.",
    ),
    HollowingRule(
        rule_id="HOLLOW_BPY_BYPASS",
        pattern=r"(?:\bimport\s+bpy\b|\bbpy\.(?:ops|context|data)\.)",
        description="Direct bpy scripting bypasses genuine OS hardware input.",
    ),
    HollowingRule(
        rule_id="HOLLOW_FLUIDSYNTH_CLI",
        pattern=r"\bfluidsynth\b",
        description="Headless FluidSynth CLI synthesis bypasses interactive studio UI.",
    ),
    HollowingRule(
        rule_id="HOLLOW_REAPER_RENDER",
        pattern=r"\breaper\b[^\n]*?-renderproject\b",
        description="REAPER headless -renderproject CLI bypasses interactive studio UI.",
    ),
    HollowingRule(
        rule_id="HOLLOW_CDP_JS_INJECT",
        pattern=r"(?:\bRuntime\.evaluate\b|\bcdp\b[^\n]*?\bevaluate\b)",
        description="CDP JavaScript injection bypasses genuine OS hardware input.",
    ),
    HollowingRule(
        rule_id="HOLLOW_WIN32_SETTEXT",
        pattern=r"\bWM_SETTEXT\b",
        description="Win32 WM_SETTEXT message injection bypasses genuine keyboard input.",
    ),
    HollowingRule(
        rule_id="HOLLOW_API_BYPASS",
        pattern=r"(?:\bcurl\b|\bwget\b|\burllib\.request\b|\brequests\.(?:get|post|put|delete)\b)",
        description="Direct HTTP/API client invocation bypasses interactive UI.",
    ),
    HollowingRule(
        rule_id="HOLLOW_OSC_RPC_BYPASS",
        pattern=r"(?:\bosc_send\b|\bpythonosc\b|\bjsonrpc\b|\bxmlrpc\b|\brpc_bypass\b)",
        description="Direct OSC/RPC protocol injection bypasses genuine OS hardware input.",
    ),
)


@dataclass(frozen=True)
class HardwareInputReceipt:
    """Receipt attesting a single input event delivered to the OS."""

    source: str
    event_type: str
    target_desktop: str = ""
    timestamp_utc: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def is_genuine(
        self,
        allowed_sources: frozenset[str] = GENUINE_HARDWARE_SOURCES,
        allowed_event_types: frozenset[str] = GENUINE_INPUT_EVENT_TYPES,
    ) -> bool:
        return (
            self.source.strip().lower() in allowed_sources
            and self.event_type.strip().lower() in allowed_event_types
        )


@dataclass(frozen=True)
class DeliverableArtifact:
    """Artifact produced by a studio run, subject to existence and privacy checks."""

    path: str
    kind: str = "generic"
    exists: bool = False
    size_bytes: int = 0
    is_tracked: bool = False
    sha256: str = ""


@dataclass(frozen=True)
class FocusTelemetryEvent:
    """Focus or desktop-switch telemetry event observed during a run."""

    event_type: str
    desktop_id: str = ""
    authorized: bool = False
    window_title: str = ""
    timestamp_utc: str = ""


@dataclass(frozen=True)
class Violation:
    """A single verification failure recorded against a studio run."""

    rule_id: str
    category: str
    message: str
    severity: str = "error"
    evidence: str = ""


@dataclass(frozen=True)
class StudioRunEvidence:
    """Input evidence bundle evaluated by StudioHardwareVerifier."""

    run_id: str
    action_traces: Sequence[str] = ()
    hardware_inputs: Sequence[HardwareInputReceipt] = ()
    artifacts: Sequence[DeliverableArtifact] = ()
    focus_events: Sequence[FocusTelemetryEvent] = ()
    focus_theft_count: int = 0
    tracked_paths: Sequence[str] = ()
    evidence_tier: str = "simulated"
    timestamp_utc: str = ""


@dataclass(frozen=True)
class StudioVerificationReceipt:
    """Structured Honesty-Ladder verification receipt for a studio run."""

    schema_version: str
    run_id: str
    verdict: str
    passed: bool
    evidence_tier: str
    timestamp_utc: str
    hardware_input_count: int
    genuine_hardware_input_count: int
    artifact_count: int
    violation_count: int
    focus_theft_count: int
    violations: tuple[Violation, ...] = ()
    checked_rules: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict preserving all receipt fields."""
        return asdict(self)

    def to_json(self, indent: int = 2) -> str:
        """Serialize the receipt to formatted JSON."""
        return json.dumps(self.to_dict(), indent=indent, sort_keys=False)


def _normalize_posix_path(raw_path: str) -> str:
    """Normalize a path string to POSIX slashes without leading './' segments."""
    normalized = raw_path.strip().replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def _is_windows_drive_path(path: str) -> bool:
    """Return True if path begins with a Windows drive letter prefix like 'X:'."""
    return len(path) >= 2 and path[0].isalpha() and path[1] == ":"


def is_path_in_allowed_capture_dir(
    path: str,
    allowed_prefixes: Sequence[str] = DEFAULT_ALLOWED_CAPTURE_PREFIXES,
) -> tuple[bool, str | None]:
    """Validate that a capture/artifact path stays inside allowed relative prefixes.

    Rejects empty paths, path traversal ('..'), absolute/drive paths, and paths
    that do not start with one of the configured allowed_prefixes.
    """
    if not path or not path.strip():
        return False, "Artifact path is empty."

    normalized = _normalize_posix_path(path)
    parts = [p for p in normalized.split("/") if p]
    if ".." in parts:
        return False, f"Path traversal ('..') is forbidden: {path!r}"

    if normalized.startswith("/") or _is_windows_drive_path(normalized):
        return False, f"Absolute or drive-letter path is forbidden outside allowed relative prefixes: {path!r}"

    norm_prefixes = tuple(
        p if p.endswith("/") else f"{p}/"
        for p in (_normalize_posix_path(pref) for pref in allowed_prefixes)
        if p
    )
    if not norm_prefixes:
        return False, "No allowed capture prefixes configured."

    if any(normalized.startswith(prefix) for prefix in norm_prefixes):
        return True, None

    return (
        False,
        f"Artifact path {path!r} is outside allowed capture prefixes {norm_prefixes!r}.",
    )


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class StudioHardwareVerifier:
    """Canon Law 1 verifier enforcing genuine input, focus isolation, and privacy."""

    def __init__(
        self,
        rules: Sequence[HollowingRule] | None = None,
        extra_rules: Sequence[HollowingRule] = (),
        allowed_capture_prefixes: Sequence[str] = DEFAULT_ALLOWED_CAPTURE_PREFIXES,
        required_artifact_kinds: Sequence[str] = (),
        desktop_1_ids: frozenset[str] | Sequence[str] = DEFAULT_DESKTOP_1_IDS,
    ) -> None:
        base_rules = DEFAULT_HOLLOWING_RULES if rules is None else tuple(rules)
        self.rules: tuple[HollowingRule, ...] = (*base_rules, *extra_rules)
        self._compiled_rules: tuple[tuple[HollowingRule, re.Pattern[str]], ...] = tuple(
            (rule, rule.compiled()) for rule in self.rules
        )
        self.allowed_capture_prefixes: tuple[str, ...] = tuple(allowed_capture_prefixes)
        self.required_artifact_kinds: tuple[str, ...] = tuple(required_artifact_kinds)
        self.desktop_1_ids: frozenset[str] = frozenset(
            item.strip().lower() for item in desktop_1_ids
        )

    def verify(self, evidence: StudioRunEvidence) -> StudioVerificationReceipt:
        """Verify studio run evidence (fail closed) and return a structured receipt."""
        violations: list[Violation] = []

        # 1. Canon Law 1: check action traces against hollowing rules
        for trace in evidence.action_traces:
            if not trace:
                continue
            for rule, pattern in self._compiled_rules:
                if pattern.search(trace):
                    violations.append(
                        Violation(
                            rule_id=rule.rule_id,
                            category="canon_law_1_hollowing",
                            message=rule.description,
                            severity=rule.severity,
                            evidence=trace[:300],
                        )
                    )

        # 1b. Require at least 1 genuine OS hardware input receipt
        genuine_count = sum(1 for inp in evidence.hardware_inputs if inp.is_genuine())
        if genuine_count < 1:
            violations.append(
                Violation(
                    rule_id="MISSING_GENUINE_HARDWARE_INPUT",
                    category="canon_law_1_input",
                    message=(
                        "At least 1 genuine OS hardware input receipt is required "
                        f"(observed {genuine_count} of {len(evidence.hardware_inputs)})."
                    ),
                )
            )

        # 1b-audit. Wire in hardware input provenance auditor without duplicating
        # violations already recorded for the same (rule_id, evidence).
        seen_violation_keys = {(v.rule_id, v.evidence) for v in violations}
        seen_rule_ids = {v.rule_id for v in violations}
        provenance_receipt = audit_hardware_input_stream(
            evidence.hardware_inputs,
            action_traces=evidence.action_traces,
            require_non_empty=False,
            desktop_1_ids=self.desktop_1_ids,
        )
        for finding in provenance_receipt.findings:
            key = (finding.rule_id, finding.evidence)
            if key in seen_violation_keys or (
                finding.event_index is None and finding.rule_id in seen_rule_ids
            ):
                continue
            if finding.rule_id.startswith("HOLLOW_"):
                category = "canon_law_1_hollowing"
            elif finding.rule_id == "INPUT_DESKTOP_1_TARGET":
                category = "focus_isolation"
            else:
                category = "canon_law_1_input"
            violations.append(
                Violation(
                    rule_id=finding.rule_id,
                    category=category,
                    message=finding.message,
                    severity=finding.severity,
                    evidence=finding.evidence,
                )
            )
            seen_violation_keys.add(key)
            seen_rule_ids.add(finding.rule_id)

        # 1c. Require at least 1 valid artifact + any required_artifact_kinds
        valid_artifacts = [
            art for art in evidence.artifacts if art.exists and art.size_bytes > 0
        ]
        if len(valid_artifacts) < 1:
            violations.append(
                Violation(
                    rule_id="MISSING_VALID_ARTIFACT",
                    category="canon_law_1_artifact",
                    message="At least 1 existing artifact with size_bytes > 0 is required.",
                )
            )

        present_kinds = {art.kind.strip().lower() for art in valid_artifacts}
        for req_kind in self.required_artifact_kinds:
            if req_kind.strip().lower() not in present_kinds:
                violations.append(
                    Violation(
                        rule_id="MISSING_REQUIRED_ARTIFACT_KIND",
                        category="canon_law_1_artifact",
                        message=f"Required artifact kind {req_kind!r} is missing or invalid.",
                    )
                )

        # 2. Desktop-1 Zero-Focus-Theft (fail closed)
        detected_focus_thefts = 0
        for evt in evidence.focus_events:
            if (
                not evt.authorized
                and evt.desktop_id.strip().lower() in self.desktop_1_ids
                and evt.event_type.strip().lower() in FOCUS_THEFT_EVENT_TYPES
            ):
                detected_focus_thefts += 1
                violations.append(
                    Violation(
                        rule_id="DESKTOP_1_FOCUS_THEFT",
                        category="focus_isolation",
                        message=(
                            f"Unauthorized focus event {evt.event_type!r} targeted "
                            f"Desktop-1 ({evt.desktop_id!r})."
                        ),
                        evidence=evt.window_title[:200],
                    )
                )

        effective_focus_theft_count = max(evidence.focus_theft_count, detected_focus_thefts)
        if evidence.focus_theft_count > 0:
            violations.append(
                Violation(
                    rule_id="DESKTOP_1_FOCUS_THEFT_COUNT",
                    category="focus_isolation",
                    message=(
                        f"Reported focus_theft_count is {evidence.focus_theft_count} "
                        "(must be 0 for Desktop-1 zero-focus-theft)."
                    ),
                )
            )

        # 3. Local-Only Gitignored Media Privacy (fail closed)
        tracked_set = {_normalize_posix_path(p) for p in evidence.tracked_paths if p}
        for art in evidence.artifacts:
            ok, reason = is_path_in_allowed_capture_dir(
                art.path,
                self.allowed_capture_prefixes,
            )
            if not ok:
                violations.append(
                    Violation(
                        rule_id="PRIVACY_DISALLOWED_CAPTURE_PATH",
                        category="media_privacy",
                        message=reason or f"Disallowed artifact path: {art.path!r}",
                        evidence=art.path,
                    )
                )

            norm_art_path = _normalize_posix_path(art.path)
            if art.is_tracked or norm_art_path in tracked_set:
                violations.append(
                    Violation(
                        rule_id="PRIVACY_TRACKED_MEDIA_ARTIFACT",
                        category="media_privacy",
                        message=f"Artifact path {art.path!r} must not be git-tracked.",
                        evidence=art.path,
                    )
                )

        # 4. Honesty Ladder receipt assembly
        passed = len(violations) == 0
        evidence_tier = (
            evidence.evidence_tier
            if evidence.evidence_tier in {"simulated", "live_verified"}
            else "simulated"
        )
        timestamp_utc = evidence.timestamp_utc.strip() or _utc_now_iso()

        return StudioVerificationReceipt(
            schema_version="1.0",
            run_id=evidence.run_id,
            verdict="passed" if passed else "failed",
            passed=passed,
            evidence_tier=evidence_tier,
            timestamp_utc=timestamp_utc,
            hardware_input_count=len(evidence.hardware_inputs),
            genuine_hardware_input_count=genuine_count,
            artifact_count=len(evidence.artifacts),
            violation_count=len(violations),
            focus_theft_count=effective_focus_theft_count,
            violations=tuple(violations),
            checked_rules=tuple(rule.rule_id for rule in self.rules),
        )


def verify_studio_run(
    evidence: StudioRunEvidence,
    *,
    rules: Sequence[HollowingRule] | None = None,
    extra_rules: Sequence[HollowingRule] = (),
    allowed_capture_prefixes: Sequence[str] = DEFAULT_ALLOWED_CAPTURE_PREFIXES,
    required_artifact_kinds: Sequence[str] = (),
    desktop_1_ids: frozenset[str] | Sequence[str] = DEFAULT_DESKTOP_1_IDS,
) -> StudioVerificationReceipt:
    """Convenience helper wrapping StudioHardwareVerifier.verify."""
    verifier = StudioHardwareVerifier(
        rules=rules,
        extra_rules=extra_rules,
        allowed_capture_prefixes=allowed_capture_prefixes,
        required_artifact_kinds=required_artifact_kinds,
        desktop_1_ids=desktop_1_ids,
    )
    return verifier.verify(evidence)
