"""Pure-Python Canon Law 1 hardware input provenance auditor.

Validates that studio automation input event streams originate from genuine OS
hardware input sources, preserve monotonic timing and Desktop-1 isolation, and
contain no hollowing/API/CLI/synthetic-message bypasses across event metadata or
companion action traces.

Pure Python stdlib only. Zero app hardcoding. Zero concurrency caps.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any

GENUINE_HARDWARE_SOURCES: frozenset[str] = frozenset(
    {
        "sendinput",
        "win32_sendinput",
        "uinput",
        "evdev",
        "cgevent",
        "quartz_cgevent",
        "xdotool_xtest",
        "hid_device",
        "os_hardware_input",
    }
)

GENUINE_INPUT_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "mouse_move",
        "mouse_down",
        "mouse_up",
        "mouse_click",
        "mouse_drag",
        "mouse_wheel",
        "key_down",
        "key_up",
        "key_press",
        "key_combo",
        "touch_down",
        "touch_move",
        "touch_up",
        "pen_input",
    }
)

DEFAULT_DESKTOP_1_IDS: frozenset[str] = frozenset(
    {
        "desktop-1",
        "desktop_1",
        "desktop1",
        "primary",
        "1",
        "0",
    }
)

_HOLLOWING_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "HOLLOW_BLENDER_HEADLESS",
        "Headless Blender CLI execution bypasses interactive studio UI.",
        re.compile(r"\bblender\b[^\n]*?(?:--background|\s-b\b|--python\b)", re.IGNORECASE),
    ),
    (
        "HOLLOW_BPY_BYPASS",
        "Direct bpy scripting bypasses genuine OS hardware input.",
        re.compile(r"(?:\bimport\s+bpy\b|\bbpy\.(?:ops|context|data)\.)", re.IGNORECASE),
    ),
    (
        "HOLLOW_FLUIDSYNTH_CLI",
        "Headless FluidSynth CLI synthesis bypasses interactive studio UI.",
        re.compile(r"\bfluidsynth\b", re.IGNORECASE),
    ),
    (
        "HOLLOW_REAPER_RENDER",
        "REAPER headless -renderproject CLI bypasses interactive studio UI.",
        re.compile(r"\breaper\b[^\n]*?-renderproject\b", re.IGNORECASE),
    ),
    (
        "HOLLOW_CDP_JS_INJECT",
        "CDP JavaScript injection bypasses genuine OS hardware input.",
        re.compile(r"(?:\bRuntime\.evaluate\b|\bcdp\b[^\n]*?\bevaluate\b)", re.IGNORECASE),
    ),
    (
        "HOLLOW_WIN32_SETTEXT",
        "Win32 WM_SETTEXT message injection bypasses genuine keyboard input.",
        re.compile(r"\bWM_SETTEXT\b", re.IGNORECASE),
    ),
    (
        "HOLLOW_WIN32_SYNTHETIC_MSG",
        "Win32 PostMessage/SendMessage synthetic posting bypasses genuine OS hardware input.",
        re.compile(r"\b(?:PostMessage|SendMessage)[AW]?\b", re.IGNORECASE),
    ),
    (
        "HOLLOW_API_BYPASS",
        "Direct HTTP/API client invocation bypasses interactive UI.",
        re.compile(
            r"(?:\bcurl\b|\bwget\b|\burllib\.request\b|\burllib\b|\brequests\.(?:get|post|put|delete)\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "HOLLOW_OSC_RPC_BYPASS",
        "Direct OSC/RPC protocol injection bypasses genuine OS hardware input.",
        re.compile(
            r"(?:\bosc_send\b|\bpythonosc\b|\bjsonrpc\b|\bxmlrpc\b|\brpc_bypass\b)",
            re.IGNORECASE,
        ),
    ),
)


@dataclass(frozen=True)
class InputProvenanceFinding:
    """Single provenance or hollowing finding emitted by the auditor."""

    rule_id: str
    severity: str
    message: str
    event_index: int | None = None
    evidence: str = ""


@dataclass(frozen=True)
class InputProvenanceReceipt:
    """Structured audit receipt for a hardware input stream."""

    schema_version: str
    passed: bool
    verdict: str
    total_events: int
    genuine_events: int
    rejected_events: int
    findings: tuple[InputProvenanceFinding, ...]
    stream_sha256: str

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict preserving all receipt fields."""
        return asdict(self)


def _normalize_event(event: Any) -> dict[str, Any]:
    """Normalize a HardwareInputReceipt-like object or Mapping into a dict."""
    if isinstance(event, Mapping):
        source = event.get("source", "")
        event_type = event.get("event_type", "")
        target_desktop = event.get("target_desktop", "")
        timestamp_utc = event.get("timestamp_utc", "")
        metadata = event.get("metadata", {})
    else:
        source = getattr(event, "source", "")
        event_type = getattr(event, "event_type", "")
        target_desktop = getattr(event, "target_desktop", "")
        timestamp_utc = getattr(event, "timestamp_utc", "")
        metadata = getattr(event, "metadata", {})

    return {
        "source": "" if source is None else str(source),
        "event_type": "" if event_type is None else str(event_type),
        "target_desktop": "" if target_desktop is None else str(target_desktop),
        "timestamp_utc": "" if timestamp_utc is None else timestamp_utc,
        "metadata": dict(metadata) if isinstance(metadata, Mapping) else {},
    }


def _parse_timestamp_epoch(raw: Any) -> tuple[float | None, str | None]:
    """Parse ISO-8601 timezone.utc string or numeric epoch into float seconds.

    Returns (epoch_seconds, error_message). Empty/None returns (None, None).
    """
    if raw is None:
        return None, None
    if isinstance(raw, bool):
        return None, f"Invalid boolean timestamp: {raw!r}"
    if isinstance(raw, (int, float)):
        val = float(raw)
        if not math.isfinite(val):
            return None, f"Non-finite numeric timestamp: {raw!r}"
        return val, None

    text = str(raw).strip()
    if not text:
        return None, None

    iso_text = f"{text[:-1]}+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(iso_text)
    except ValueError:
        return None, f"Unparseable timestamp: {text!r}"

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp(), None


def _scan_hollowing(
    text: str,
    *,
    event_index: int | None,
) -> list[InputProvenanceFinding]:
    """Return hollowing findings detected in a text blob."""
    if not text:
        return []
    hits: list[InputProvenanceFinding] = []
    snippet = text[:300]
    for rule_id, message, pattern in _HOLLOWING_PATTERNS:
        if pattern.search(text):
            hits.append(
                InputProvenanceFinding(
                    rule_id=rule_id,
                    severity="error",
                    message=message,
                    event_index=event_index,
                    evidence=snippet,
                )
            )
    return hits


class HardwareInputProvenanceAuditor:
    """Fail-closed auditor for OS hardware input provenance and stream integrity."""

    def __init__(
        self,
        *,
        allowed_sources: frozenset[str] = GENUINE_HARDWARE_SOURCES,
        allowed_event_types: frozenset[str] = GENUINE_INPUT_EVENT_TYPES,
        desktop_1_ids: frozenset[str] = DEFAULT_DESKTOP_1_IDS,
    ) -> None:
        self.allowed_sources: frozenset[str] = frozenset(
            item.strip().lower() for item in allowed_sources
        )
        self.allowed_event_types: frozenset[str] = frozenset(
            item.strip().lower() for item in allowed_event_types
        )
        self.desktop_1_ids: frozenset[str] = frozenset(
            item.strip().lower() for item in desktop_1_ids
        )

    def audit(
        self,
        events: Sequence[Any],
        *,
        action_traces: Sequence[str] = (),
        require_non_empty: bool = True,
    ) -> InputProvenanceReceipt:
        """Audit a sequence of hardware input events and optional action traces."""
        findings: list[InputProvenanceFinding] = []
        normalized_events = [_normalize_event(ev) for ev in events]
        normalized_traces = ["" if t is None else str(t) for t in action_traces]

        canonical_payload = json.dumps(
            {"events": normalized_events, "action_traces": normalized_traces},
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
        stream_sha256 = hashlib.sha256(canonical_payload).hexdigest()

        if require_non_empty and len(normalized_events) == 0:
            findings.append(
                InputProvenanceFinding(
                    rule_id="INPUT_EMPTY_STREAM",
                    severity="error",
                    message="Hardware input event stream must be non-empty.",
                )
            )

        genuine_events = 0
        rejected_events = 0
        prev_epoch: float | None = None

        for idx, ev in enumerate(normalized_events):
            event_failed = False
            source_norm = ev["source"].strip().lower()
            event_type_norm = ev["event_type"].strip().lower()
            target_norm = ev["target_desktop"].strip().lower()

            if source_norm not in self.allowed_sources:
                event_failed = True
                findings.append(
                    InputProvenanceFinding(
                        rule_id="INPUT_NON_GENUINE_SOURCE",
                        severity="error",
                        message=(
                            f"Input event source {ev['source']!r} is not a genuine "
                            "OS hardware input source."
                        ),
                        event_index=idx,
                        evidence=ev["source"][:200],
                    )
                )

            if event_type_norm not in self.allowed_event_types:
                event_failed = True
                findings.append(
                    InputProvenanceFinding(
                        rule_id="INPUT_NON_GENUINE_EVENT_TYPE",
                        severity="error",
                        message=(
                            f"Input event type {ev['event_type']!r} is not a genuine "
                            "OS hardware input event type."
                        ),
                        event_index=idx,
                        evidence=ev["event_type"][:200],
                    )
                )

            epoch, ts_err = _parse_timestamp_epoch(ev["timestamp_utc"])
            if ts_err is not None:
                event_failed = True
                findings.append(
                    InputProvenanceFinding(
                        rule_id="INPUT_INVALID_TIMESTAMP",
                        severity="error",
                        message=ts_err,
                        event_index=idx,
                        evidence=str(ev["timestamp_utc"])[:200],
                    )
                )
            elif epoch is not None:
                if prev_epoch is not None and epoch < prev_epoch:
                    event_failed = True
                    findings.append(
                        InputProvenanceFinding(
                            rule_id="INPUT_NON_MONOTONIC_TIMESTAMP",
                            severity="error",
                            message=(
                                f"Timestamp at event {idx} went backwards "
                                f"({epoch} < {prev_epoch})."
                            ),
                            event_index=idx,
                            evidence=str(ev["timestamp_utc"])[:200],
                        )
                    )
                prev_epoch = epoch

            if target_norm and target_norm in self.desktop_1_ids:
                event_failed = True
                findings.append(
                    InputProvenanceFinding(
                        rule_id="INPUT_DESKTOP_1_TARGET",
                        severity="error",
                        message=(
                            f"Input event {idx} targeted forbidden Desktop-1 "
                            f"({ev['target_desktop']!r})."
                        ),
                        event_index=idx,
                        evidence=ev["target_desktop"][:200],
                    )
                )

            serialized_meta = json.dumps(
                ev["metadata"], sort_keys=True, separators=(",", ":"), default=str
            )
            for field_text in (ev["source"], ev["event_type"], serialized_meta):
                hollow_hits = _scan_hollowing(field_text, event_index=idx)
                if hollow_hits:
                    event_failed = True
                    findings.extend(hollow_hits)

            if event_failed:
                rejected_events += 1
            else:
                genuine_events += 1

        for trace in normalized_traces:
            if trace:
                findings.extend(_scan_hollowing(trace, event_index=None))

        passed = len(findings) == 0
        return InputProvenanceReceipt(
            schema_version="1.0",
            passed=passed,
            verdict="passed" if passed else "failed",
            total_events=len(normalized_events),
            genuine_events=genuine_events,
            rejected_events=rejected_events,
            findings=tuple(findings),
            stream_sha256=stream_sha256,
        )


def audit_hardware_input_stream(
    events: Sequence[Any],
    *,
    action_traces: Sequence[str] = (),
    require_non_empty: bool = True,
    desktop_1_ids: frozenset[str] = DEFAULT_DESKTOP_1_IDS,
) -> InputProvenanceReceipt:
    """Convenience helper wrapping HardwareInputProvenanceAuditor.audit."""
    auditor = HardwareInputProvenanceAuditor(desktop_1_ids=desktop_1_ids)
    return auditor.audit(
        events,
        action_traces=action_traces,
        require_non_empty=require_non_empty,
    )
