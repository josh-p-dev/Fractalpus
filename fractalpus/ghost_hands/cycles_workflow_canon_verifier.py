"""Canon Law 1 verifier for 3D DCC GPU Cycles fight-scene workflows (HW-2, #9383).

Statically and structurally verifies that Cycles fight-scene workflow plans and
commands use strictly genuine OS hardware-level input and read-only perception
(UIA/pixel capture), blocking all headless, scripting, and non-hardware bypasses.
Emits deterministic SHA-384 receipts over canonicalized JSON payloads.

Python 3.10+ pure stdlib only (uses ``datetime.timezone.utc``).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

SCHEMA_VERSION = "hw2.cycles_workflow_canon.v1"

ALLOWED_HARDWARE_INPUT_KINDS: frozenset[str] = frozenset(
    {
        "mouse_move",
        "mouse_click",
        "mouse_drag",
        "mouse_scroll",
        "key_press",
        "key_chord",
        "type_text",
    }
)

ALLOWED_READ_ONLY_KINDS: frozenset[str] = frozenset({"uia_read", "pixel_capture"})

ALLOWED_ACTION_KINDS: frozenset[str] = (
    ALLOWED_HARDWARE_INPUT_KINDS | ALLOWED_READ_ONLY_KINDS
)

CYCLES_BANNED_BYPASS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "dcc_3d_background",
        re.compile(
            r"\bblender\b[^\n]*(?:--background|-b)\b|\bdcc_3d\b[^\n]*(?:--background|-b)\b|(?:^|\s)(?:--background|-b)\s+\S+\.(?:blend|scene)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "dcc_3d_python_flag",
        re.compile(
            r"\bblender\b[^\n]*(?:--python(?:-expr)?|-P)\b|--python(?:-expr)?\b|(?:^|\s)-P\s+\S+\.py\b",
            re.IGNORECASE,
        ),
    ),
    (
        "bpy_module_usage",
        re.compile(
            r"\b(?:import\s+bpy|from\s+bpy(?:\.\w+)*\s+import|bpy\.[a-zA-Z_]\w*)",
            re.IGNORECASE,
        ),
    ),
    ("wm_settext_bypass", re.compile(r"\bWM_SETTEXT\b", re.IGNORECASE)),
    ("cdp_runtime_evaluate", re.compile(r"\bRuntime\.evaluate\b", re.IGNORECASE)),
    (
        "daw_audio_renderproject",
        re.compile(
            r"\breaper\b[^\n]*-renderproject\b|\bdaw_audio\b[^\n]*-renderproject\b|-renderproject\b",
            re.IGNORECASE,
        ),
    ),
    ("fluidsynth_cli", re.compile(r"\bfluidsynth\b", re.IGNORECASE)),
    (
        "private_osc_rpc_bypass",
        re.compile(
            r"\b(?:private\s+(?:osc|rpc)|(?:osc|rpc)\s+(?:bypass|inject|driver)|send_osc_raw|raw_rpc_call)\b",
            re.IGNORECASE,
        ),
    ),
)

__all__ = [
    "ALLOWED_ACTION_KINDS",
    "ALLOWED_HARDWARE_INPUT_KINDS",
    "ALLOWED_READ_ONLY_KINDS",
    "CYCLES_BANNED_BYPASS_PATTERNS",
    "SCHEMA_VERSION",
    "CyclesCanonViolation",
    "CyclesWorkflowCanonReceipt",
    "detect_cycles_bypass_violations",
    "verify_cycles_command_text",
    "verify_cycles_workflow_plan",
]


@dataclass(frozen=True)
class CyclesCanonViolation:
    """Single Canon Law 1 violation finding."""

    code: str
    location: str
    pattern: str
    detail: str

    def to_dict(self) -> dict[str, str]:
        """Serialize the violation to a plain dictionary."""
        return {
            "code": self.code,
            "location": self.location,
            "pattern": self.pattern,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class CyclesWorkflowCanonReceipt:
    """Deterministic SHA-384 audit receipt for a Cycles workflow plan."""

    schema_version: str
    workflow_id: str
    scene_name: str
    ok: bool
    hardware_input_steps: int
    read_only_steps: int
    total_steps: int
    stage_count: int
    violations: tuple[CyclesCanonViolation, ...]
    passed_checks: tuple[str, ...]
    receipt_sha384: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize the receipt to a JSON-compatible dictionary."""
        return {
            "schema_version": self.schema_version,
            "workflow_id": self.workflow_id,
            "scene_name": self.scene_name,
            "ok": self.ok,
            "hardware_input_steps": self.hardware_input_steps,
            "read_only_steps": self.read_only_steps,
            "total_steps": self.total_steps,
            "stage_count": self.stage_count,
            "violations": [v.to_dict() for v in self.violations],
            "passed_checks": list(self.passed_checks),
            "receipt_sha384": self.receipt_sha384,
        }


def _canonical_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha384_hex(payload: Mapping[str, Any]) -> str:
    return hashlib.sha384(_canonical_json(payload).encode("utf-8")).hexdigest()


def _iter_tagged_strings(value: Any, location: str) -> list[tuple[str, str]]:
    if isinstance(value, str):
        return [(location, value)]
    if isinstance(value, Mapping):
        items: list[tuple[str, str]] = []
        for k, v in value.items():
            key_loc = f"{location}.{k}"
            items.extend(_iter_tagged_strings(k, f"{key_loc}[key]"))
            items.extend(_iter_tagged_strings(v, key_loc))
        return items
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        items = []
        for idx, entry in enumerate(value):
            items.extend(_iter_tagged_strings(entry, f"{location}[{idx}]"))
        return items
    return []


def verify_cycles_command_text(
    text: str,
    *,
    location: str = "command",
) -> tuple[CyclesCanonViolation, ...]:
    """Scan a single command or text string for banned Canon Law 1 bypasses."""
    if not isinstance(text, str) or not text:
        return ()
    violations: list[CyclesCanonViolation] = []
    for label, pattern in CYCLES_BANNED_BYPASS_PATTERNS:
        if pattern.search(text):
            violations.append(
                CyclesCanonViolation(
                    code="BANNED_BYPASS_PATTERN",
                    location=location,
                    pattern=label,
                    detail=f"Banned non-hardware bypass ({label}) detected in {location}.",
                )
            )
    return tuple(violations)


def detect_cycles_bypass_violations(
    value: Any,
    *,
    location: str = "input",
) -> tuple[CyclesCanonViolation, ...]:
    """Recursively scan nested strings, mappings, and sequences for banned bypasses."""
    violations: list[CyclesCanonViolation] = []
    for loc, text in _iter_tagged_strings(value, location):
        violations.extend(verify_cycles_command_text(text, location=loc))
    return tuple(violations)


def _extract_plan_dict(plan: Any) -> dict[str, Any]:
    if isinstance(plan, Mapping):
        return dict(plan)
    to_dict = getattr(plan, "to_dict", None)
    if callable(to_dict):
        data = to_dict()
        if isinstance(data, Mapping):
            return dict(data)
    raise TypeError(
        f"Expected CyclesWorkflowPlan or mapping, got {type(plan).__name__}."
    )


def verify_cycles_workflow_plan(
    plan: Any,
    *,
    fail_closed: bool = False,
) -> CyclesWorkflowCanonReceipt:
    """Verify a Cycles workflow plan against Canon Law 1 and emit a SHA-384 receipt."""
    plan_dict = _extract_plan_dict(plan)
    workflow_id = str(plan_dict.get("workflow_id", ""))
    scene_name = str(plan_dict.get("scene_name", ""))
    output_path = plan_dict.get("output_path", "")
    raw_stages = plan_dict.get("stages", ())

    violations: list[CyclesCanonViolation] = []
    passed_checks: list[str] = []

    if not scene_name.strip():
        violations.append(
            CyclesCanonViolation(
                code="EMPTY_SCENE_NAME",
                location="plan.scene_name",
                pattern="scene_name",
                detail="scene_name must not be empty.",
            )
        )
    else:
        violations.extend(
            detect_cycles_bypass_violations(scene_name, location="plan.scene_name")
        )

    if output_path:
        violations.extend(
            detect_cycles_bypass_violations(output_path, location="plan.output_path")
        )

    hardware_input_steps = 0
    read_only_steps = 0
    stage_count = 0

    if not isinstance(raw_stages, Sequence) or isinstance(
        raw_stages, (str, bytes, bytearray)
    ):
        violations.append(
            CyclesCanonViolation(
                code="INVALID_STAGES",
                location="plan.stages",
                pattern="stages",
                detail="plan.stages must be a sequence of stage definitions.",
            )
        )
        stages_seq: Sequence[Any] = ()
    else:
        stages_seq = raw_stages
        stage_count = len(stages_seq)
        if stage_count == 0:
            violations.append(
                CyclesCanonViolation(
                    code="EMPTY_STAGES",
                    location="plan.stages",
                    pattern="stages",
                    detail="Workflow plan must contain at least one stage.",
                )
            )
        else:
            passed_checks.append("non_empty_stages")

    for s_idx, stage in enumerate(stages_seq):
        if not isinstance(stage, Mapping):
            violations.append(
                CyclesCanonViolation(
                    code="INVALID_STAGE",
                    location=f"plan.stages[{s_idx}]",
                    pattern="stage",
                    detail="Stage entry must be a mapping.",
                )
            )
            continue

        stage_id = str(stage.get("stage_id", f"stage_{s_idx}"))
        stage_loc = f"stage:{stage_id}"
        for field_name in ("title", "description", "expected_visual_cue"):
            if field_name in stage:
                violations.extend(
                    detect_cycles_bypass_violations(
                        stage.get(field_name), location=f"{stage_loc}.{field_name}"
                    )
                )

        raw_steps = stage.get("steps", ())
        if (
            not isinstance(raw_steps, Sequence)
            or isinstance(raw_steps, (str, bytes, bytearray))
            or len(raw_steps) == 0
        ):
            violations.append(
                CyclesCanonViolation(
                    code="EMPTY_STAGE_STEPS",
                    location=f"{stage_loc}.steps",
                    pattern="steps",
                    detail=f"Stage {stage_id!r} must contain at least one step.",
                )
            )
            continue

        for p_idx, step in enumerate(raw_steps):
            if not isinstance(step, Mapping):
                violations.append(
                    CyclesCanonViolation(
                        code="INVALID_STEP",
                        location=f"{stage_loc}.steps[{p_idx}]",
                        pattern="step",
                        detail="Step entry must be a mapping.",
                    )
                )
                continue

            step_id = str(step.get("step_id", f"step_{p_idx}"))
            step_loc = f"{stage_loc}.step:{step_id}"
            action_kind = step.get("action_kind")
            read_only = step.get("read_only", False)

            if not isinstance(action_kind, str) or action_kind not in ALLOWED_ACTION_KINDS:
                violations.append(
                    CyclesCanonViolation(
                        code="INVALID_ACTION_KIND",
                        location=f"{step_loc}.action_kind",
                        pattern=str(action_kind),
                        detail=(
                            f"Unsupported action_kind {action_kind!r}; expected one of "
                            f"{sorted(ALLOWED_ACTION_KINDS)}."
                        ),
                    )
                )
            elif action_kind in ALLOWED_READ_ONLY_KINDS:
                read_only_steps += 1
                if read_only is not True:
                    violations.append(
                        CyclesCanonViolation(
                            code="READ_ONLY_FLAG_MISMATCH",
                            location=f"{step_loc}.read_only",
                            pattern=action_kind,
                            detail=f"Read-only action {action_kind!r} must set read_only=True.",
                        )
                    )
            else:
                hardware_input_steps += 1
                if read_only is not False:
                    violations.append(
                        CyclesCanonViolation(
                            code="READ_ONLY_FLAG_MISMATCH",
                            location=f"{step_loc}.read_only",
                            pattern=action_kind,
                            detail=f"Hardware input action {action_kind!r} must set read_only=False.",
                        )
                    )

            for field_name in ("target", "description", "params"):
                if field_name in step:
                    violations.extend(
                        detect_cycles_bypass_violations(
                            step.get(field_name), location=f"{step_loc}.{field_name}"
                        )
                    )

    total_steps = hardware_input_steps + read_only_steps
    if not any(v.code == "BANNED_BYPASS_PATTERN" for v in violations):
        passed_checks.append("no_bypass_patterns")
    if not any(v.code == "INVALID_ACTION_KIND" for v in violations):
        passed_checks.append("valid_action_kinds")
    if not any(v.code == "READ_ONLY_FLAG_MISMATCH" for v in violations):
        passed_checks.append("read_only_semantics")

    ok = len(violations) == 0
    receipt_body: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "workflow_id": workflow_id,
        "scene_name": scene_name,
        "ok": ok,
        "hardware_input_steps": hardware_input_steps,
        "read_only_steps": read_only_steps,
        "total_steps": total_steps,
        "stage_count": stage_count,
        "violations": [v.to_dict() for v in violations],
        "passed_checks": passed_checks,
    }
    digest = _sha384_hex(receipt_body)

    receipt = CyclesWorkflowCanonReceipt(
        schema_version=SCHEMA_VERSION,
        workflow_id=workflow_id,
        scene_name=scene_name,
        ok=ok,
        hardware_input_steps=hardware_input_steps,
        read_only_steps=read_only_steps,
        total_steps=total_steps,
        stage_count=stage_count,
        violations=tuple(violations),
        passed_checks=tuple(passed_checks),
        receipt_sha384=digest,
    )
    if fail_closed and not receipt.ok:
        first = receipt.violations[0]
        raise ValueError(
            f"Canon Law 1 verification failed ({first.code} at {first.location}): {first.detail}"
        )
    return receipt
