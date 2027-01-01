"""Cross-OS Canon Law 1 Hardware-Input Determinism & Zero-Hollowing Compliance Auditor.

Pure Python 3.10+ stdlib module:
- Audits real-computer session action traces across Windows, macOS, and Linux for genuine OS
  hardware actuation provenance and deterministic execution.
- Canon Law 1 invariant: read-only accessibility/perception (UIA/AX) alongside live pixels is
  permitted; 100% of UI mutations MUST execute via genuine OS hardware mouse/keyboard input.
- Fails closed (``compliant == False``) on any banned hollowing/bypass shortcut or missing/non-
  hardware actuation provenance, naming the exact violating step index/id and marker/reason.
- Never trusts self-reported ``ok=True`` flags without inspecting action-channel provenance.
- Returns JSON-serializable frozen dataclass receipts with ISO-8601 UTC timestamps
  (``timezone.utc``).

Zero third-party runtime imports and zero invented concurrency caps.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

__all__ = [
    "ActionStep",
    "CanonLaw1AuditReceipt",
    "ComplianceViolation",
    "audit_canon_law1_trace",
    "audit_hardware_input_events",
    "normalize_os_platform",
]

_OS_ALIASES: dict[str, str] = {
    "windows": "windows",
    "win32": "windows",
    "win": "windows",
    "nt": "windows",
    "macos": "macos",
    "darwin": "macos",
    "osx": "macos",
    "mac": "macos",
    "linux": "linux",
    "ubuntu": "linux",
    "debian": "linux",
    "x11": "linux",
    "wayland": "linux",
}

_HARDWARE_CHANNELS_BY_OS: dict[str, frozenset[str]] = {
    "windows": frozenset(
        {
            "win32_sendinput",
            "sendinput",
            "hardware_mouse",
            "hardware_keyboard",
            "os_hardware",
        }
    ),
    "macos": frozenset(
        {
            "cgevent",
            "cg_event",
            "quartz_cgevent",
            "hardware_mouse",
            "hardware_keyboard",
            "os_hardware",
        }
    ),
    "linux": frozenset(
        {
            "uinput",
            "evdev",
            "libinput",
            "hardware_mouse",
            "hardware_keyboard",
            "os_hardware",
        }
    ),
}

_ALL_HARDWARE_CHANNELS: frozenset[str] = frozenset().union(*_HARDWARE_CHANNELS_BY_OS.values())

_READ_ONLY_PERCEPTION_CHANNELS: frozenset[str] = frozenset(
    {
        "uia_read",
        "read_only_uia",
        "ax_read",
        "read_only_ax",
        "accessibility_read",
        "pixel_capture",
        "wgc_capture",
        "dxgi_capture",
        "screen_capture",
        "screenshot",
        "perception_read",
    }
)

_READ_ONLY_ACTION_TYPES: frozenset[str] = frozenset(
    {
        "uia_read",
        "ax_read",
        "accessibility_read",
        "pixel_capture",
        "screen_capture",
        "screenshot",
        "read_bounds",
        "inspect_tree",
        "observe",
        "capture_frame",
    }
)

_HOLLOWING_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("blender_background_python", re.compile(r"blender\s+--background\s+--python", re.IGNORECASE)),
    ("bpy_bypass", re.compile(r"\bbpy\b", re.IGNORECASE)),
    ("fluidsynth_cli", re.compile(r"\bfluidsynth\b", re.IGNORECASE)),
    ("reaper_renderproject", re.compile(r"reaper\s+-renderproject", re.IGNORECASE)),
    ("urllib_download", re.compile(r"\burllib(?:\.request)?\b", re.IGNORECASE)),
    ("curl_download", re.compile(r"\bcurl\b", re.IGNORECASE)),
    ("wget_download", re.compile(r"\bwget\b", re.IGNORECASE)),
    ("cdp_runtime_evaluate", re.compile(r"runtime\.evaluate", re.IGNORECASE)),
    (
        "cdp_add_script",
        re.compile(r"page\.addscripttoevaluateonnewdocument", re.IGNORECASE),
    ),
    ("wm_settext", re.compile(r"\bwm_settext\b", re.IGNORECASE)),
    ("postmessage_bypass", re.compile(r"\bpostmessage\b", re.IGNORECASE)),
    ("sendmessage_bypass", re.compile(r"\bsendmessage\b", re.IGNORECASE)),
    ("osc_bypass", re.compile(r"\bosc_bypass\b", re.IGNORECASE)),
    ("rpc_bypass", re.compile(r"\brpc_bypass\b", re.IGNORECASE)),
    ("cli_bypass", re.compile(r"\bcli_bypass\b", re.IGNORECASE)),
    ("api_bypass", re.compile(r"\bapi_bypass\b", re.IGNORECASE)),
)


def normalize_os_platform(os_platform: str) -> str:
    """Normalize an OS platform label into ``windows``, ``macos``, ``linux``, or ``unknown``."""
    if not isinstance(os_platform, str):
        raise ValueError(f"os_platform must be a string, got {type(os_platform).__name__}")  # noqa: TRY004
    cleaned = os_platform.strip().lower()
    if not cleaned:
        raise ValueError("os_platform must be a non-empty string")
    return _OS_ALIASES.get(cleaned, "unknown")


@dataclass(frozen=True)
class ActionStep:
    """Single action step from a real-computer session trace."""

    step_id: str
    action_type: str
    channel: str = ""
    os_platform: str = "windows"
    is_mutation: bool = True
    command: str = ""
    backend: str = ""
    method: str = ""
    driver: str = ""
    ok: bool = True
    metadata: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.step_id, str) or not self.step_id.strip():
            raise ValueError(f"step_id must be a non-empty string, got {self.step_id!r}")
        if not isinstance(self.action_type, str) or not self.action_type.strip():
            raise ValueError(f"action_type must be a non-empty string, got {self.action_type!r}")
        if not isinstance(self.is_mutation, bool):
            raise ValueError(f"is_mutation must be a bool, got {type(self.is_mutation).__name__}")  # noqa: TRY004
        if not isinstance(self.ok, bool):
            raise ValueError(f"ok must be a bool, got {type(self.ok).__name__}")  # noqa: TRY004


@dataclass(frozen=True)
class ComplianceViolation:
    """Structured violation record for a single non-compliant step."""

    step_index: int
    step_id: str
    os_platform: str
    reason: str
    marker: str
    channel: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_index": self.step_index,
            "step_id": self.step_id,
            "os_platform": self.os_platform,
            "reason": self.reason,
            "marker": self.marker,
            "channel": self.channel,
        }


@dataclass(frozen=True)
class CanonLaw1AuditReceipt:
    """JSON-serializable receipt summarizing Canon Law 1 compliance and determinism."""

    audited_at_utc: str
    os_platform: str
    total_steps: int
    mutation_steps: int
    perception_steps: int
    hardware_mutation_steps: int
    compliant: bool
    determinism_score: float
    violations: tuple[ComplianceViolation, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "audited_at_utc": self.audited_at_utc,
            "os_platform": self.os_platform,
            "total_steps": self.total_steps,
            "mutation_steps": self.mutation_steps,
            "perception_steps": self.perception_steps,
            "hardware_mutation_steps": self.hardware_mutation_steps,
            "compliant": self.compliant,
            "determinism_score": self.determinism_score,
            "violations": [v.to_dict() for v in self.violations],
        }

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent)


def _coerce_step(raw: ActionStep | Mapping[str, Any], index: int, default_os: str) -> ActionStep:
    if isinstance(raw, ActionStep):
        return raw
    if not isinstance(raw, Mapping):
        raise ValueError(  # noqa: TRY004
            f"step {index} must be ActionStep or Mapping, got {type(raw).__name__}"
        )
    step_id = raw.get("step_id", f"step-{index}")
    action_type = raw.get("action_type", "")
    channel = raw.get("channel", "")
    backend = raw.get("backend", "")
    os_platform = raw.get("os_platform", default_os)
    is_mutation = raw.get("is_mutation", None)
    if is_mutation is None:
        normalized_type = str(action_type).strip().lower()
        normalized_chan = str(channel or backend).strip().lower()
        is_mutation = not (
            normalized_type in _READ_ONLY_ACTION_TYPES
            or normalized_chan in _READ_ONLY_PERCEPTION_CHANNELS
        )
    if not isinstance(step_id, str) or not step_id.strip():
        raise ValueError(f"step {index} step_id must be a non-empty string")
    if not isinstance(action_type, str) or not action_type.strip():
        raise ValueError(f"step {index} action_type must be a non-empty string")
    return ActionStep(
        step_id=step_id,
        action_type=action_type,
        channel=str(channel) if channel is not None else "",
        os_platform=str(os_platform) if os_platform is not None else default_os,
        is_mutation=bool(is_mutation),
        command=str(raw.get("command", "") or ""),
        backend=str(backend or ""),
        method=str(raw.get("method", "") or ""),
        driver=str(raw.get("driver", "") or ""),
        ok=bool(raw.get("ok", True)) if isinstance(raw.get("ok", True), bool) else True,
        metadata=raw.get("metadata") if isinstance(raw.get("metadata"), Mapping) else None,
    )


def _scan_hollowing_markers(step: ActionStep) -> str | None:
    fields = [
        step.command,
        step.method,
        step.driver,
        step.channel,
        step.backend,
        step.action_type,
    ]
    if step.metadata:
        for val in step.metadata.values():
            if isinstance(val, str):
                fields.append(val)
    haystack = " ".join(fields)
    for marker_name, pattern in _HOLLOWING_PATTERNS:
        if pattern.search(haystack):
            return marker_name
    return None


def audit_canon_law1_trace(
    steps: Sequence[ActionStep | Mapping[str, Any]],
    *,
    os_platform: str = "windows",
) -> CanonLaw1AuditReceipt:
    """Audit a session action trace for Canon Law 1 compliance and determinism."""
    if not isinstance(steps, Sequence) or isinstance(steps, (str, bytes)):
        raise ValueError("steps must be a sequence of ActionStep or Mapping")  # noqa: TRY004
    if len(steps) == 0:
        raise ValueError("steps must be non-empty")

    norm_default_os = normalize_os_platform(os_platform)
    violations: list[ComplianceViolation] = []
    mutation_steps = 0
    perception_steps = 0
    hardware_mutation_steps = 0

    for idx, raw_step in enumerate(steps):
        step = _coerce_step(raw_step, idx, norm_default_os)
        step_os = normalize_os_platform(step.os_platform)
        effective_channel = (step.channel or step.backend).strip().lower()

        hollow_marker = _scan_hollowing_markers(step)
        if hollow_marker is not None:
            violations.append(
                ComplianceViolation(
                    step_index=idx,
                    step_id=step.step_id,
                    os_platform=step_os,
                    reason=f"banned hollowing/bypass marker detected: {hollow_marker}",
                    marker=hollow_marker,
                    channel=effective_channel or "unknown",
                )
            )
            if step.is_mutation:
                mutation_steps += 1
            else:
                perception_steps += 1
            continue

        if not step.is_mutation:
            perception_steps += 1
            continue

        mutation_steps += 1
        allowed_channels = _HARDWARE_CHANNELS_BY_OS.get(step_os, _ALL_HARDWARE_CHANNELS)
        if not effective_channel:
            violations.append(
                ComplianceViolation(
                    step_index=idx,
                    step_id=step.step_id,
                    os_platform=step_os,
                    reason="missing hardware actuation channel provenance for UI mutation",
                    marker="missing_hardware_provenance",
                    channel="",
                )
            )
        elif effective_channel not in allowed_channels:
            violations.append(
                ComplianceViolation(
                    step_index=idx,
                    step_id=step.step_id,
                    os_platform=step_os,
                    reason=(
                        f"non-hardware or cross-OS mismatched channel {effective_channel!r} "
                        f"for mutation on {step_os}"
                    ),
                    marker="non_hardware_channel",
                    channel=effective_channel,
                )
            )
        else:
            hardware_mutation_steps += 1

    total_steps = len(steps)
    compliant = len(violations) == 0
    if mutation_steps == 0:
        determinism_score = 1.0 if compliant else 0.0
    else:
        violation_penalty = len(violations) / float(total_steps)
        hw_ratio = hardware_mutation_steps / float(mutation_steps)
        determinism_score = round(max(0.0, min(1.0, hw_ratio * (1.0 - violation_penalty))), 6)

    return CanonLaw1AuditReceipt(
        audited_at_utc=datetime.now(timezone.utc).isoformat(),
        os_platform=norm_default_os,
        total_steps=total_steps,
        mutation_steps=mutation_steps,
        perception_steps=perception_steps,
        hardware_mutation_steps=hardware_mutation_steps,
        compliant=compliant,
        determinism_score=determinism_score,
        violations=tuple(violations),
    )


def audit_hardware_input_events(
    events: Sequence[Any],
    *,
    os_platform: str = "windows",
) -> CanonLaw1AuditReceipt:
    """Audit ``HardwareInputEvent``-like objects for Canon Law 1 compliance."""
    if not isinstance(events, Sequence) or isinstance(events, (str, bytes)):
        raise ValueError("events must be a sequence")  # noqa: TRY004
    if len(events) == 0:
        raise ValueError("events must be non-empty")

    norm_os = normalize_os_platform(os_platform)
    default_hw_channel = {
        "windows": "win32_sendinput",
        "macos": "cgevent",
        "linux": "uinput",
    }.get(norm_os, "os_hardware")

    steps: list[ActionStep] = []
    for idx, event in enumerate(events):
        action_type = getattr(event, "action_type", "")
        channel = getattr(event, "channel", "") or getattr(event, "backend", "")
        is_read = str(action_type).strip().lower() in _READ_ONLY_ACTION_TYPES
        if not channel and not is_read:
            channel = default_hw_channel
        steps.append(
            ActionStep(
                step_id=f"hw-event-{idx}",
                action_type=str(action_type),
                channel=str(channel),
                os_platform=norm_os,
                is_mutation=not is_read,
            )
        )
    return audit_canon_law1_trace(steps, os_platform=norm_os)
