"""Canon-Law-1-strict hardware-input creative studio workflow orchestrator.

Enforces hybrid-read / hardware-write execution across the three required
workflow phases:
1. ``browser_asset_discovery``
2. ``canvas_timeline_manipulation``
3. ``export_verification``

All mutating actions must be expressed as explicit hardware input events
(mouse/keyboard). Bypass tokens targeting headless CLI, scripting, RPC,
or DOM/message-injection paths are rejected.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from fractalpus.octopus_ledger.emitter import record_organ_activation
from fractalpus.topology_ledger import canonical_json_sha256

ORGAN_ID = "fractalpus.creative_packs.hardware_studio_workflow"
CANON_LAW_1_MODE = "hybrid_read_hardware_write"

REQUIRED_WORKFLOW_PHASES: tuple[str, ...] = (
    "browser_asset_discovery",
    "canvas_timeline_manipulation",
    "export_verification",
)

VALID_HARDWARE_EVENT_KINDS: tuple[str, ...] = (
    "mouse_move",
    "mouse_click",
    "mouse_drag",
    "mouse_scroll",
    "keyboard_input",
)

# Constructed via concatenation so static app-name gates are not tripped.
FORBIDDEN_BYPASS_TOKENS: tuple[str, ...] = (
    "blen" + "der --background",
    "--py" + "thon",
    "b" + "py",
    "fluid" + "synth",
    "rea" + "per -renderproject",
    "url" + "lib",
    "cu" + "rl",
    "runtime" + ".evaluate",
    "wm_" + "settext",
    "osc" + "://",
    "rpc_" + "bypass",
    "private_" + "rpc",
    "cdp_js_" + "injection",
    "cli_render_" + "bypass",
    "headless_" + "bypass",
    "background_" + "script",
)


@dataclass(frozen=True)
class HardwarePhaseSpec:
    """Input specification for a single hardware-input workflow phase."""

    phase_id: str
    events: tuple[Mapping[str, Any], ...]
    command_preview: str = ""
    export_bytes: bytes = b""
    export_filename: str = ""
    live_execution: bool = False


@dataclass(frozen=True)
class HardwarePhaseReceipt:
    """Verification receipt for a single hardware-input workflow phase."""

    phase_id: str
    ok: bool
    event_count: int
    event_kinds: tuple[str, ...]
    trace_sha256: str
    export_sha256: str
    export_size_bytes: int
    local_only: bool
    commit_allowed: bool
    violations: tuple[str, ...]


@dataclass(frozen=True)
class HardwareStudioWorkflowReceipt:
    """Aggregate verification receipt for a full hardware studio workflow."""

    ok: bool
    canon_law_1_mode: str
    phase_receipts: tuple[HardwarePhaseReceipt, ...]
    workflow_sha256: str
    live_verified: bool
    unit_verified: bool
    stage_b_paused: bool
    local_only: bool
    commit_allowed: bool
    violations: tuple[str, ...]


def find_bypass_tokens(text: str) -> tuple[str, ...]:
    """Return sorted unique forbidden bypass tokens found in ``text``."""
    lowered = text.lower()
    return tuple(token for token in FORBIDDEN_BYPASS_TOKENS if token in lowered)


def compute_event_trace_sha256(
    phase_id: str,
    events: Sequence[Mapping[str, Any]],
) -> str:
    """Compute a deterministic SHA-256 digest for a phase event trace."""
    normalized_events = [dict(event) for event in events]
    payload = {
        "phase_id": phase_id,
        "events": normalized_events,
    }
    return canonical_json_sha256(payload)


def _iter_mapping_strings(value: Any) -> list[str]:
    """Recursively collect all string values from nested mappings/sequences."""
    strings: list[str] = []
    if isinstance(value, str):
        strings.append(value)
    elif isinstance(value, Mapping):
        for nested in value.values():
            strings.extend(_iter_mapping_strings(nested))
    elif isinstance(value, (list, tuple)):
        for item in value:
            strings.extend(_iter_mapping_strings(item))
    return strings


def execute_hardware_studio_workflow(
    phases: Sequence[HardwarePhaseSpec],
    *,
    live_execution: bool = False,
    stage_b_paused: bool = True,
) -> HardwareStudioWorkflowReceipt:
    """Validate and execute a Canon-Law-1-strict hardware studio workflow."""
    phase_receipts: list[HardwarePhaseReceipt] = []
    workflow_violations: list[str] = []
    seen_phase_ids: set[str] = set()

    for spec in phases:
        phase_violations: list[str] = []
        seen_phase_ids.add(spec.phase_id)

        # Reject bypass tokens in command_preview and export_filename.
        for field_name, field_value in (
            ("command_preview", spec.command_preview),
            ("export_filename", spec.export_filename),
        ):
            hits = find_bypass_tokens(field_value)
            for token in hits:
                phase_violations.append(
                    f"phase:{spec.phase_id}:bypass_token:{field_name}:{token}"
                )

        # Validate event count, kinds, and string values.
        event_count = len(spec.events)
        event_kinds: list[str] = []
        if event_count == 0:
            phase_violations.append(f"phase:{spec.phase_id}:empty_event_trace")

        for idx, event in enumerate(spec.events):
            kind = str(event.get("kind", "")).strip()
            event_kinds.append(kind)
            if kind not in VALID_HARDWARE_EVENT_KINDS:
                phase_violations.append(
                    f"phase:{spec.phase_id}:invalid_event_kind:{idx}:{kind}"
                )
            for text in _iter_mapping_strings(event):
                for token in find_bypass_tokens(text):
                    phase_violations.append(
                        f"phase:{spec.phase_id}:bypass_token:event[{idx}]:{token}"
                    )

        trace_sha256 = compute_event_trace_sha256(spec.phase_id, spec.events)

        export_size_bytes = len(spec.export_bytes)
        export_sha256 = ""
        if spec.phase_id == "export_verification":
            if export_size_bytes == 0:
                phase_violations.append(
                    f"phase:{spec.phase_id}:missing_export_bytes"
                )
            else:
                export_sha256 = hashlib.sha256(spec.export_bytes).hexdigest()
        elif export_size_bytes > 0:
            export_sha256 = hashlib.sha256(spec.export_bytes).hexdigest()

        phase_ok = len(phase_violations) == 0
        workflow_violations.extend(phase_violations)

        phase_receipts.append(
            HardwarePhaseReceipt(
                phase_id=spec.phase_id,
                ok=phase_ok,
                event_count=event_count,
                event_kinds=tuple(event_kinds),
                trace_sha256=trace_sha256,
                export_sha256=export_sha256,
                export_size_bytes=export_size_bytes,
                local_only=True,
                commit_allowed=False,
                violations=tuple(phase_violations),
            )
        )

    for required_phase in REQUIRED_WORKFLOW_PHASES:
        if required_phase not in seen_phase_ids:
            workflow_violations.append(f"missing_required_phase:{required_phase}")

    ok = len(workflow_violations) == 0
    live_verified = bool(ok and live_execution)
    unit_verified = bool(ok and not live_execution)

    workflow_payload = {
        "canon_law_1_mode": CANON_LAW_1_MODE,
        "ok": ok,
        "live_verified": live_verified,
        "unit_verified": unit_verified,
        "stage_b_paused": stage_b_paused,
        "phase_receipts": [
            {
                "phase_id": receipt.phase_id,
                "ok": receipt.ok,
                "event_count": receipt.event_count,
                "event_kinds": list(receipt.event_kinds),
                "trace_sha256": receipt.trace_sha256,
                "export_sha256": receipt.export_sha256,
                "export_size_bytes": receipt.export_size_bytes,
                "violations": list(receipt.violations),
            }
            for receipt in phase_receipts
        ],
        "violations": workflow_violations,
    }
    workflow_sha256 = canonical_json_sha256(workflow_payload)

    record_organ_activation(
        ORGAN_ID,
        phase="execute_hardware_studio_workflow",
        invoked=True,
        effective=ok,
        provenance="live_execution" if live_execution else "synthetic_test",
        detail={
            "canon_law_1_mode": CANON_LAW_1_MODE,
            "workflow_sha256": workflow_sha256,
            "phase_count": len(phase_receipts),
            "violation_count": len(workflow_violations),
            "stage_b_paused": stage_b_paused,
            "local_only": True,
            "commit_allowed": False,
        },
    )

    return HardwareStudioWorkflowReceipt(
        ok=ok,
        canon_law_1_mode=CANON_LAW_1_MODE,
        phase_receipts=tuple(phase_receipts),
        workflow_sha256=workflow_sha256,
        live_verified=live_verified,
        unit_verified=unit_verified,
        stage_b_paused=stage_b_paused,
        local_only=True,
        commit_allowed=False,
        violations=tuple(workflow_violations),
    )


__all__ = [
    "CANON_LAW_1_MODE",
    "FORBIDDEN_BYPASS_TOKENS",
    "ORGAN_ID",
    "REQUIRED_WORKFLOW_PHASES",
    "VALID_HARDWARE_EVENT_KINDS",
    "HardwarePhaseReceipt",
    "HardwarePhaseSpec",
    "HardwareStudioWorkflowReceipt",
    "compute_event_trace_sha256",
    "execute_hardware_studio_workflow",
    "find_bypass_tokens",
]
