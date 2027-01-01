"""Canon Law 1 hardware action gate for Fractalpus quality verification.

Enforces:
- Hybrid Read: UIA/AX inspection, window bounds, pixels/WGC/DXGI screenshots.
- 100% Hardware Write: genuine OS mouse move/click/drag/scroll and keyboard input.

Fail-closed rejects known hollowing shortcuts that bypass real UI/hardware actuation.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

BLENDER_HEADLESS_BYPASS = "BLENDER_HEADLESS_BYPASS"
FLUIDSYNTH_CLI_BYPASS = "FLUIDSYNTH_CLI_BYPASS"
REAPER_RENDERPROJECT_BYPASS = "REAPER_RENDERPROJECT_BYPASS"
CDP_JS_INJECTION_BYPASS = "CDP_JS_INJECTION_BYPASS"
WM_SETTEXT_BYPASS = "WM_SETTEXT_BYPASS"
API_CLI_DOWNLOAD_BYPASS = "API_CLI_DOWNLOAD_BYPASS"
NO_HARDWARE_ACTIONS = "NO_HARDWARE_ACTIONS"

_NESTED_SEQUENCE_KEYS: tuple[str, ...] = (
    "actions",
    "commands",
    "traces",
    "events",
    "steps",
)

_HARDWARE_ACTION_RE = re.compile(
    r"\b("
    r"mouse(?:_move|_click|_down|_up|_drag|_scroll)?"
    r"|click|double_click|right_click|drag|scroll"
    r"|key(?:_press|_down|_up|board(?:_press|_down|_up|_type|_input)?)"
    r"|type_text|hotkey|send_keys|hardware_(?:mouse|key|click|type|drag|scroll)"
    r"|move_to|pointer_move"
    r")\b",
    re.IGNORECASE,
)

_RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        BLENDER_HEADLESS_BYPASS,
        "headless_3d_bypass",
        re.compile(
            r"(?i)(?:\bblender(?:\.exe)?\b[^\n\r]*(?:\s--background\b|\s-b\b|\s--python-expr\b|\s--python\b|\s-P\b)"
            r"|\bimport\s+bpy\b|\bbpy\.)",
        ),
    ),
    (
        FLUIDSYNTH_CLI_BYPASS,
        "audio_cli_bypass",
        re.compile(r"(?i)\bfluidsynth(?:\.exe)?\b"),
    ),
    (
        REAPER_RENDERPROJECT_BYPASS,
        "daw_headless_bypass",
        re.compile(r"(?i)\breaper(?:\.exe)?\b[^\n\r]*\s--?renderproject\b"),
    ),
    (
        CDP_JS_INJECTION_BYPASS,
        "browser_js_injection_bypass",
        re.compile(
            r"(?i)(?:\bRuntime\.evaluate\b|\bPage\.addScriptToEvaluateOnNewDocument\b|\bcdp_eval\b|\bevaluate_script\b)",
        ),
    ),
    (
        WM_SETTEXT_BYPASS,
        "win32_message_bypass",
        re.compile(r"\bWM_SETTEXT\b", re.IGNORECASE),
    ),
    (
        API_CLI_DOWNLOAD_BYPASS,
        "cli_download_bypass",
        re.compile(
            r"(?i)(?:\bcurl(?:\.exe)?\b|\bwget(?:\.exe)?\b|\burllib\.request\b|\burlretrieve\b|\burllib\.urlopen\b)",
        ),
    ),
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class HardwareActionViolation:
    """Single Canon Law 1 violation detected during gate evaluation."""

    code: str
    category: str
    evidence: str
    source_index: int
    field: str
    severity: str = "error"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class HardwareActionGateReceiptV1:
    """Versioned receipt emitted by :func:`evaluate_hardware_action_gate`."""

    ok: bool
    status: str
    violations: list[HardwareActionViolation]
    violation_codes: list[str]
    inspected_entries: int
    allowed_entries: int
    schema_version: str = "HardwareActionGateReceiptV1"
    timestamp_utc: str = field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "status": self.status,
            "violations": [v.to_dict() for v in self.violations],
            "violation_codes": list(self.violation_codes),
            "inspected_entries": self.inspected_entries,
            "allowed_entries": self.allowed_entries,
            "schema_version": self.schema_version,
            "timestamp_utc": self.timestamp_utc,
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, sort_keys=True)


def _flatten_entries(
    entries: Sequence[Mapping[str, Any] | str] | Mapping[str, Any] | str | None,
) -> list[tuple[int, str, Any]]:
    """Expand mappings with nested action/command/trace/event/step lists."""
    if entries is None:
        return []
    if isinstance(entries, str):
        return [(0, "entry", entries)]
    if isinstance(entries, Mapping):
        flattened: list[tuple[int, str, Any]] = []
        nested_found = False
        idx = 0
        for key in _NESTED_SEQUENCE_KEYS:
            value = entries.get(key)
            if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
                nested_found = True
                for item in value:
                    flattened.append((idx, key, item))
                    idx += 1
        if not nested_found:
            flattened.append((0, "entry", entries))
        else:
            # Also inspect top-level scalar/string fields of the container mapping.
            for key, value in entries.items():
                if key in _NESTED_SEQUENCE_KEYS:
                    continue
                if isinstance(value, str) and value.strip():
                    flattened.append((idx, str(key), value))
                    idx += 1
        return flattened
    if isinstance(entries, Sequence):
        return [(i, "entry", item) for i, item in enumerate(entries)]
    return [(0, "entry", str(entries))]


def _iter_text_fields(value: Any, prefix: str) -> list[tuple[str, str]]:
    """Extract (field_name, text) pairs from an entry for rule inspection."""
    fields: list[tuple[str, str]] = []
    if isinstance(value, str):
        fields.append((prefix, value))
    elif isinstance(value, Mapping):
        for key, item in value.items():
            child_prefix = f"{prefix}.{key}" if prefix else str(key)
            if isinstance(item, str):
                fields.append((child_prefix, item))
            elif isinstance(item, Mapping):
                fields.extend(_iter_text_fields(item, child_prefix))
            elif isinstance(item, Sequence) and not isinstance(item, (bytes, bytearray)):
                for i, elem in enumerate(item):
                    fields.extend(_iter_text_fields(elem, f"{child_prefix}[{i}]"))
    elif isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        for i, elem in enumerate(value):
            fields.extend(_iter_text_fields(elem, f"{prefix}[{i}]"))
    return fields


def _truncate_evidence(text: str, limit: int = 240) -> str:
    compact = " ".join(text.split())
    if len(compact) <= limit:
        return compact
    return compact[: limit - 3] + "..."


def evaluate_hardware_action_gate(
    entries: Sequence[Mapping[str, Any] | str] | Mapping[str, Any] | str | None,
    *,
    require_hardware_actions: bool = False,
) -> HardwareActionGateReceiptV1:
    """Evaluate action entries/traces/receipts against Canon Law 1.

    Allows read-only perception (UIA/AX inspection, window bounds, screenshot
    capture) and genuine OS hardware actions (mouse move/click/drag/scroll,
    keyboard input). Fail-closed rejects banned hollowing shortcuts.
    """
    flattened = _flatten_entries(entries)
    violations: list[HardwareActionViolation] = []
    allowed_entries = 0
    saw_hardware_action = False

    for source_index, root_field, item in flattened:
        text_fields = _iter_text_fields(item, root_field)
        entry_violations: list[HardwareActionViolation] = []
        entry_has_hardware_action = False

        for field_name, text in text_fields:
            if not text:
                continue
            if _HARDWARE_ACTION_RE.search(text):
                entry_has_hardware_action = True
            for code, category, pattern in _RULES:
                match = pattern.search(text)
                if match is not None:
                    entry_violations.append(
                        HardwareActionViolation(
                            code=code,
                            category=category,
                            evidence=_truncate_evidence(match.group(0)),
                            source_index=source_index,
                            field=field_name,
                        )
                    )

        if entry_violations:
            violations.extend(entry_violations)
        else:
            allowed_entries += 1
            if entry_has_hardware_action:
                saw_hardware_action = True

    if require_hardware_actions and not saw_hardware_action:
        violations.append(
            HardwareActionViolation(
                code=NO_HARDWARE_ACTIONS,
                category="missing_hardware_actions",
                evidence="no genuine OS hardware write actions observed",
                source_index=-1,
                field="entries",
            )
        )

    violation_codes = sorted({v.code for v in violations})
    ok = not violations
    return HardwareActionGateReceiptV1(
        ok=ok,
        status="pass" if ok else "fail",
        violations=violations,
        violation_codes=violation_codes,
        inspected_entries=len(flattened),
        allowed_entries=allowed_entries,
    )


__all__ = [
    "API_CLI_DOWNLOAD_BYPASS",
    "BLENDER_HEADLESS_BYPASS",
    "CDP_JS_INJECTION_BYPASS",
    "FLUIDSYNTH_CLI_BYPASS",
    "NO_HARDWARE_ACTIONS",
    "REAPER_RENDERPROJECT_BYPASS",
    "WM_SETTEXT_BYPASS",
    "HardwareActionGateReceiptV1",
    "HardwareActionViolation",
    "evaluate_hardware_action_gate",
]
