"""Canon Law 1 hardware-driven 3D DCC GPU Cycles fight-scene staging & mosaic capture workflow.

All scene setup, camera framing, lighting/Cycles viewport toggles, and capture steps
are expressed strictly as genuine OS hardware-level input actions (mouse move/click/drag/scroll,
keyboard shortcuts) and read-only pixel/UIA perception. Any headless or scripting bypass
(e.g., ``--background``, ``--python``, ``bpy.ops``) is rejected fail-closed.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.cycles_workflow_canon_verifier import (
    verify_cycles_workflow_plan,
)
from fractalpus.ghost_hands.mosaic_recorder import (
    MosaicRecorder,
    SeatFrameInput,
    validate_capture_output_path,
)

BANNED_BYPASS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("dcc_3d_background", re.compile(r"\bdcc_3d\b[^\n]*(--background|-b)\b|(?:^|\s)(?:--background|-b)\s+\S+\.(?:blend|scene)\b", re.IGNORECASE)),
    ("dcc_3d_python_flag", re.compile(r"--python(?:-expr)?\b", re.IGNORECASE)),
    ("bpy_module_usage", re.compile(r"\b(?:import\s+bpy|from\s+bpy\b|bpy\.(?:ops|data|context|types))\b", re.IGNORECASE)),
    ("wm_settext_bypass", re.compile(r"\bWM_SETTEXT\b", re.IGNORECASE)),
    ("cdp_runtime_evaluate", re.compile(r"\bRuntime\.evaluate\b", re.IGNORECASE)),
    ("daw_renderproject", re.compile(r"\bdaw_audio\b[^\n]*-renderproject\b|-renderproject\b", re.IGNORECASE)),
    ("fluidsynth_cli", re.compile(r"\bfluidsynth\b", re.IGNORECASE)),
)

VALID_ACTION_KINDS: frozenset[str] = frozenset(
    {
        "mouse_move",
        "mouse_click",
        "mouse_drag",
        "mouse_scroll",
        "key_press",
        "key_chord",
        "type_text",
        "uia_read",
        "pixel_capture",
    }
)

READ_ONLY_ACTION_KINDS: frozenset[str] = frozenset({"uia_read", "pixel_capture"})

VALID_HONESTY_LEVELS: tuple[str, ...] = ("plan_ready", "unit_verified", "live_verified")


class CyclesBypassError(ValueError):
    """Raised when a workflow step or command attempts a banned non-hardware bypass."""


@dataclass(frozen=True)
class HardwareActionStep:
    """Single Canon Law 1 hardware input or read-only perception step."""

    step_id: str
    stage: str
    action_kind: str
    target: str
    params: dict[str, Any] = field(default_factory=dict)
    description: str = ""
    read_only: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize the step to a plain JSON-serializable dictionary."""
        return asdict(self)


@dataclass(frozen=True)
class WorkflowStagePlan:
    """Ordered hardware steps belonging to one stage of the Cycles workflow."""

    stage_id: str
    title: str
    description: str
    steps: tuple[HardwareActionStep, ...]
    expected_visual_cue: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize the stage plan to a plain JSON-serializable dictionary."""
        return {
            "stage_id": self.stage_id,
            "title": self.title,
            "description": self.description,
            "steps": [step.to_dict() for step in self.steps],
            "expected_visual_cue": self.expected_visual_cue,
        }


@dataclass(frozen=True)
class CyclesWorkflowPlan:
    """Complete Canon Law 1 plan for staging and capturing a 3D DCC Cycles fight scene."""

    workflow_id: str
    scene_name: str
    honesty_level: str
    created_at_utc: str
    stages: tuple[WorkflowStagePlan, ...]
    privacy_zone_verified: bool
    output_path: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize the workflow plan to a plain JSON-serializable dictionary."""
        return {
            "workflow_id": self.workflow_id,
            "scene_name": self.scene_name,
            "honesty_level": self.honesty_level,
            "created_at_utc": self.created_at_utc,
            "stages": [stage.to_dict() for stage in self.stages],
            "privacy_zone_verified": self.privacy_zone_verified,
            "output_path": self.output_path,
        }


@dataclass(frozen=True)
class CyclesCaptureReceipt:
    """Verifiable receipt emitted after capturing a Cycles workflow stage into a mosaic."""

    ok: bool
    workflow_id: str
    scene_name: str
    stage_id: str
    honesty_level: str
    frames_recorded: int
    output_path: str
    sha256: str
    mosaic_receipt: dict[str, Any] | None
    bypass_audit_passed: bool
    privacy_zone_verified: bool
    created_at_utc: str
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize the capture receipt to a plain JSON-serializable dictionary."""
        return asdict(self)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _iter_strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, Mapping):
        items: list[str] = []
        for k, v in value.items():
            items.extend(_iter_strings(k))
            items.extend(_iter_strings(v))
        return items
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        items = []
        for entry in value:
            items.extend(_iter_strings(entry))
        return items
    return []


def validate_no_bypass_commands(value: Any) -> None:
    """Fail-closed guard rejecting banned headless, scripting, or bypass commands."""
    for text in _iter_strings(value):
        for label, pattern in BANNED_BYPASS_PATTERNS:
            if pattern.search(text):
                raise CyclesBypassError(
                    f"Banned non-hardware bypass detected ({label}): {text!r}"
                )


def validate_hardware_action_step(step: HardwareActionStep) -> None:
    """Validate that a single step obeys Canon Law 1 hardware-only semantics."""
    if step.action_kind not in VALID_ACTION_KINDS:
        raise CyclesBypassError(
            f"Unsupported action_kind {step.action_kind!r}; expected one of {sorted(VALID_ACTION_KINDS)}."
        )
    if step.action_kind in READ_ONLY_ACTION_KINDS and not step.read_only:
        raise CyclesBypassError(
            f"Action {step.action_kind!r} on step {step.step_id!r} must set read_only=True."
        )
    if step.action_kind not in READ_ONLY_ACTION_KINDS and step.read_only:
        raise CyclesBypassError(
            f"Hardware mutation action {step.action_kind!r} on step {step.step_id!r} cannot be read_only=True."
        )
    validate_no_bypass_commands(step.target)
    validate_no_bypass_commands(step.description)
    validate_no_bypass_commands(step.params)


def _validate_honesty_level(honesty_level: str) -> str:
    level = (honesty_level or "").strip().lower()
    if level not in VALID_HONESTY_LEVELS:
        raise ValueError(
            f"Invalid honesty_level {honesty_level!r}; expected one of {VALID_HONESTY_LEVELS}."
        )
    return level


def build_cycles_fight_scene_plan(
    scene_name: str = "cycles_fight_scene",
    *,
    output_path: str | Path,
    repo_root: str | Path | None = None,
    honesty_level: str = "plan_ready",
) -> CyclesWorkflowPlan:
    """Build and validate a Canon Law 1 3D DCC GPU Cycles fight-scene workflow plan.

    Enforces the local privacy rail on ``output_path`` via
    ``mosaic_recorder.validate_capture_output_path`` and validates every step against
    banned bypass patterns.
    """
    clean_name = (scene_name or "").strip()
    if not clean_name:
        raise ValueError("scene_name must not be empty.")
    validate_no_bypass_commands(clean_name)

    validated_level = _validate_honesty_level(honesty_level)
    validated_output = validate_capture_output_path(output_path, repo_root=repo_root)
    workflow_id = f"za1-{uuid.uuid4().hex[:12]}"

    stages = (
        WorkflowStagePlan(
            stage_id="stage_open_scene",
            title="Focus 3D DCC & Frame Viewport",
            description="Read 3D DCC window title via UIA and focus the 3D viewport with hardware input.",
            steps=(
                HardwareActionStep(
                    step_id="open-1",
                    stage="stage_open_scene",
                    action_kind="uia_read",
                    target="dcc_3d_main_window",
                    params={"property": "Name"},
                    description="Verify 3D DCC window is active via read-only UIA tree.",
                    read_only=True,
                ),
                HardwareActionStep(
                    step_id="open-2",
                    stage="stage_open_scene",
                    action_kind="mouse_click",
                    target="viewport_3d_center",
                    params={"button": "left", "nx": 0.5, "ny": 0.5},
                    description="Click inside the 3D viewport to acquire focus.",
                ),
                HardwareActionStep(
                    step_id="open-3",
                    stage="stage_open_scene",
                    action_kind="key_press",
                    target="viewport_3d_center",
                    params={"key": "Home"},
                    description="Frame all scene geometry in the 3D viewport.",
                ),
            ),
            expected_visual_cue="3D DCC viewport focused with fight-scene rigs visible.",
        ),
        WorkflowStagePlan(
            stage_id="stage_fight_blocking",
            title="Stage Fight-Scene Blocking & Camera",
            description="Orbit, zoom, and position camera for the fight-scene framing using mouse/keyboard.",
            steps=(
                HardwareActionStep(
                    step_id="block-1",
                    stage="stage_fight_blocking",
                    action_kind="mouse_drag",
                    target="viewport_3d_center",
                    params={"button": "middle", "dx": 140, "dy": -35},
                    description="Orbit viewport to a dramatic low-angle three-quarter shot.",
                ),
                HardwareActionStep(
                    step_id="block-2",
                    stage="stage_fight_blocking",
                    action_kind="mouse_scroll",
                    target="viewport_3d_center",
                    params={"delta": 3},
                    description="Zoom in slightly to tighten character framing.",
                ),
                HardwareActionStep(
                    step_id="block-3",
                    stage="stage_fight_blocking",
                    action_kind="key_chord",
                    target="viewport_3d_center",
                    params={"keys": ["Ctrl", "Alt", "Numpad0"]},
                    description="Snap active camera to current viewport framing.",
                ),
            ),
            expected_visual_cue="Camera framed on opposing fighters in three-quarter action angle.",
        ),
        WorkflowStagePlan(
            stage_id="stage_cycles_lighting",
            title="Enable GPU Cycles Rendered Preview",
            description="Switch viewport shading to Rendered mode and verify Cycles GPU output pixels.",
            steps=(
                HardwareActionStep(
                    step_id="cycles-1",
                    stage="stage_cycles_lighting",
                    action_kind="key_press",
                    target="viewport_3d_center",
                    params={"key": "z"},
                    description="Open viewport shading pie menu.",
                ),
                HardwareActionStep(
                    step_id="cycles-2",
                    stage="stage_cycles_lighting",
                    action_kind="mouse_click",
                    target="shading_pie_rendered",
                    params={"button": "left", "nx": 0.5, "ny": 0.35},
                    description="Select Rendered shading mode via hardware click.",
                ),
                HardwareActionStep(
                    step_id="cycles-3",
                    stage="stage_cycles_lighting",
                    action_kind="pixel_capture",
                    target="viewport_3d_center",
                    params={"region": "viewport_3d"},
                    description="Capture read-only viewport frame to verify Cycles lighting convergence.",
                    read_only=True,
                ),
            ),
            expected_visual_cue="Rendered viewport shows GPU Cycles key/rim lighting and contact shadows.",
        ),
        WorkflowStagePlan(
            stage_id="stage_mosaic_capture",
            title="Record Multi-Angle Mosaic Capture",
            description="Capture read-only frames for mosaic composition inside the local privacy zone.",
            steps=(
                HardwareActionStep(
                    step_id="cap-1",
                    stage="stage_mosaic_capture",
                    action_kind="pixel_capture",
                    target="viewport_3d_center",
                    params={"region": "viewport_3d", "tag": "hero_angle"},
                    description="Capture primary hero angle for mosaic tile.",
                    read_only=True,
                ),
                HardwareActionStep(
                    step_id="cap-2",
                    stage="stage_mosaic_capture",
                    action_kind="key_press",
                    target="timeline_panel",
                    params={"key": "Right"},
                    description="Step animation timeline forward for motion verification.",
                ),
                HardwareActionStep(
                    step_id="cap-3",
                    stage="stage_mosaic_capture",
                    action_kind="pixel_capture",
                    target="viewport_3d_center",
                    params={"region": "viewport_3d", "tag": "action_beat"},
                    description="Capture subsequent action beat frame for mosaic tile.",
                    read_only=True,
                ),
            ),
            expected_visual_cue="Synchronized mosaic frame written strictly inside local capture zone.",
        ),
    )

    for stage in stages:
        for step in stage.steps:
            validate_hardware_action_step(step)

    plan = CyclesWorkflowPlan(
        workflow_id=workflow_id,
        scene_name=clean_name,
        honesty_level=validated_level,
        created_at_utc=_utc_now_iso(),
        stages=stages,
        privacy_zone_verified=True,
        output_path=str(validated_output),
    )
    canon_receipt = verify_cycles_workflow_plan(plan)
    if not canon_receipt.ok:
        first = canon_receipt.violations[0]
        raise CyclesBypassError(
            f"Canon Law 1 workflow verification failed ({first.code} at {first.location}): {first.detail}"
        )
    return plan


def stage_capture_to_mosaic(
    plan: CyclesWorkflowPlan,
    stage_id: str,
    seat_frames: Sequence[SeatFrameInput],
    *,
    recorder: MosaicRecorder | None = None,
    honesty_level: str = "unit_verified",
) -> CyclesCaptureReceipt:
    """Record a Cycles workflow stage's frames into a mosaic artifact with a verifiable receipt."""
    stage_ids = {s.stage_id for s in plan.stages}
    if stage_id not in stage_ids:
        raise ValueError(f"Unknown stage_id {stage_id!r}; expected one of {sorted(stage_ids)}.")

    validated_level = _validate_honesty_level(honesty_level)
    for stage in plan.stages:
        for step in stage.steps:
            validate_hardware_action_step(step)
    canon_receipt = verify_cycles_workflow_plan(plan)
    if not canon_receipt.ok:
        first = canon_receipt.violations[0]
        raise CyclesBypassError(
            f"Canon Law 1 workflow verification failed ({first.code} at {first.location}): {first.detail}"
        )

    output_path = validate_capture_output_path(plan.output_path)
    active = recorder or MosaicRecorder()
    meta = active.record_cycles_workflow_frame(
        seat_frames,
        workflow_id=plan.workflow_id,
        stage_id=stage_id,
        honesty_level=validated_level,
    )

    mosaic_receipt_dict: dict[str, Any] | None = None
    if output_path.suffix.lower() == ".mp4":
        mp4_receipt = active.finalize_mp4(output_path)
        mosaic_receipt_dict = mp4_receipt.to_dict()
        sha256 = mp4_receipt.sha256
    else:
        saved_path = active.save_latest_png(output_path)
        sha256 = hashlib.sha256(saved_path.read_bytes()).hexdigest()

    return CyclesCaptureReceipt(
        ok=True,
        workflow_id=plan.workflow_id,
        scene_name=plan.scene_name,
        stage_id=stage_id,
        honesty_level=validated_level,
        frames_recorded=int(meta["frame_index"]) + 1,
        output_path=str(output_path),
        sha256=sha256,
        mosaic_receipt=mosaic_receipt_dict,
        bypass_audit_passed=True,
        privacy_zone_verified=True,
        created_at_utc=_utc_now_iso(),
        note=f"Captured {stage_id} via Canon Law 1 hardware-only plan.",
    )


__all__ = [
    "BANNED_BYPASS_PATTERNS",
    "READ_ONLY_ACTION_KINDS",
    "VALID_ACTION_KINDS",
    "VALID_HONESTY_LEVELS",
    "CyclesBypassError",
    "CyclesCaptureReceipt",
    "CyclesWorkflowPlan",
    "HardwareActionStep",
    "WorkflowStagePlan",
    "build_cycles_fight_scene_plan",
    "stage_capture_to_mosaic",
    "validate_hardware_action_step",
    "validate_no_bypass_commands",
]
