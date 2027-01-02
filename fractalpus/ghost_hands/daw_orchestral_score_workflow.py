"""Live Canon Law 1 DAW orchestral score & WASAPI telemetry verification workflow.

All track creation, instrument/bus routing, transport playback, and mixer
inspection steps are expressed strictly as genuine OS hardware-level input
actions (mouse/keyboard) and read-only perception.

Fail-closed guard rejects banned bypass commands such as ``-renderproject``,
``fluidsynth`` CLI, headless ``reascript`` execution, and private OSC/RPC bypasses.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

from fractalpus.desktop_pool.native_wasapi_meter_bridge import (
    evaluate_score_playback_telemetry,
)
from fractalpus.ghost_hands.daw_score_canon_verifier import (
    DawScoreAction,
    DawScoreCanonReceipt,
    verify_daw_score_canon_compliance,
)

_DEFAULT_PLAN_TIMESTAMP_UTC = "1970-01-01T00:00:00+00:00"

CANON_LAW_1_MODE = "hardware_input_only"
WORKFLOW_NAME = "daw_orchestral_score_workflow"
WORKFLOW_VERSION = "1.0.0"

BANNED_BYPASS_TOKENS: tuple[str, ...] = (
    "-renderproject",
    "fluidsynth",
    "reascript",
    "osc_bypass",
    "rpc_bypass",
    "--background",
    "headless_render",
)

ALLOWED_HARDWARE_ACTION_KINDS: tuple[str, ...] = (
    "mouse_move",
    "mouse_click",
    "mouse_double_click",
    "mouse_drag",
    "mouse_scroll",
    "key_press",
    "hotkey",
    "type_text",
    "read_perception",
)


class BypassViolationError(ValueError):
    """Raised when a workflow step attempts a banned Canon Law 1 bypass."""


@dataclass(frozen=True)
class OrchestralTrackSpec:
    """Declarative specification for one orchestral track or bus in a DAW."""

    name: str
    role: str
    instrument: str
    bus: str = "MASTER"
    pan: float = 0.0
    volume_db: float = 0.0


@dataclass(frozen=True)
class HardwareActionStep:
    """A single genuine OS hardware input or read-only perception action."""

    step_id: str
    phase: str
    action_kind: str
    description: str
    target_label: str = ""
    shortcut: str = ""
    command_hint: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def default_orchestral_score_tracks() -> tuple[OrchestralTrackSpec, ...]:
    """Return a balanced starter orchestral score template."""
    return (
        OrchestralTrackSpec("Strings - Violins I", "melody", "orchestral_strings", "STRINGS_BUS", -0.35, -3.0),
        OrchestralTrackSpec("Strings - Cellos", "harmony", "orchestral_strings", "STRINGS_BUS", 0.25, -4.0),
        OrchestralTrackSpec("Brass - Horns", "counter", "orchestral_brass", "BRASS_BUS", -0.15, -5.0),
        OrchestralTrackSpec("Percussion - Timpani", "rhythm", "orchestral_perc", "PERC_BUS", 0.0, -6.0),
        OrchestralTrackSpec("STRINGS_BUS", "bus", "submix_bus", "MASTER", 0.0, -1.5),
        OrchestralTrackSpec("BRASS_BUS", "bus", "submix_bus", "MASTER", 0.0, -2.0),
        OrchestralTrackSpec("PERC_BUS", "bus", "submix_bus", "MASTER", 0.0, -2.5),
    )


def assert_no_banned_bypass(text: str, *, context: str = "workflow_step") -> None:
    """Fail closed if ``text`` references any banned headless/CLI/OSC bypass."""
    lowered = text.lower()
    for token in BANNED_BYPASS_TOKENS:
        if token in lowered:
            raise BypassViolationError(
                f"Canon Law 1 violation in {context}: banned bypass token {token!r} detected"
            )


def validate_hardware_action(step: HardwareActionStep) -> None:
    """Validate that a step uses only allowed hardware input or read-only perception."""
    if step.action_kind not in ALLOWED_HARDWARE_ACTION_KINDS:
        raise BypassViolationError(
            f"Canon Law 1 violation in {step.step_id}: disallowed action_kind {step.action_kind!r}"
        )
    assert_no_banned_bypass(step.command_hint, context=step.step_id)
    assert_no_banned_bypass(step.description, context=step.step_id)
    assert_no_banned_bypass(step.shortcut, context=step.step_id)


def build_orchestral_score_plan(
    *,
    score_title: str = "Epic Orchestral Cue",
    tracks: tuple[OrchestralTrackSpec, ...] | list[OrchestralTrackSpec] | None = None,
    command_overrides: list[str] | None = None,
) -> list[HardwareActionStep]:
    """Build a hardware-only DAW orchestral arrangement & inspection plan."""
    assert_no_banned_bypass(score_title, context="score_title")
    for cmd in command_overrides or ():
        assert_no_banned_bypass(cmd, context="command_override")

    track_specs = tuple(tracks) if tracks is not None else default_orchestral_score_tracks()
    steps: list[HardwareActionStep] = [
        HardwareActionStep(
            step_id="focus_daw",
            phase="setup",
            action_kind="mouse_click",
            description=f"Focus DAW window for score '{score_title}'",
            target_label="DAW Main Window",
        ),
        HardwareActionStep(
            step_id="inspect_initial_ui",
            phase="setup",
            action_kind="read_perception",
            description="Read-only window/accessibility snapshot before editing",
            target_label="Track Control Panel",
        ),
    ]

    for idx, track in enumerate(track_specs, start=1):
        assert_no_banned_bypass(track.name, context=f"track_{idx}_name")
        assert_no_banned_bypass(track.instrument, context=f"track_{idx}_instrument")
        steps.append(
            HardwareActionStep(
                step_id=f"track_{idx}_insert",
                phase="arrangement",
                action_kind="hotkey",
                description=f"Insert track '{track.name}' via hardware shortcut",
                target_label="Track Control Panel",
                shortcut="Ctrl+T",
                metadata={"track_name": track.name, "role": track.role},
            )
        )
        steps.append(
            HardwareActionStep(
                step_id=f"track_{idx}_name",
                phase="arrangement",
                action_kind="type_text",
                description=f"Label track '{track.name}'",
                target_label=f"Track {idx} Name",
                metadata={"text": track.name},
            )
        )
        steps.append(
            HardwareActionStep(
                step_id=f"track_{idx}_route",
                phase="routing",
                action_kind="mouse_drag",
                description=f"Route '{track.name}' send to bus '{track.bus}'",
                target_label=f"Route -> {track.bus}",
                metadata={"bus": track.bus, "pan": track.pan, "volume_db": track.volume_db},
            )
        )

    steps.extend(
        [
            HardwareActionStep(
                step_id="transport_play",
                phase="playback",
                action_kind="key_press",
                description="Start DAW transport playback via hardware spacebar",
                target_label="Transport Play",
                shortcut="Space",
            ),
            HardwareActionStep(
                step_id="mixer_inspect",
                phase="verification",
                action_kind="read_perception",
                description="Read-only mixer meter inspection during playback",
                target_label="Mixer Panel",
            ),
            HardwareActionStep(
                step_id="transport_stop",
                phase="verification",
                action_kind="key_press",
                description="Stop DAW transport playback via hardware spacebar",
                target_label="Transport Stop",
                shortcut="Space",
            ),
        ]
    )

    for step in steps:
        validate_hardware_action(step)
    return steps


def verify_orchestral_score_plan_canon(
    steps: Sequence[HardwareActionStep],
    *,
    expected_sha384: str | None = None,
) -> DawScoreCanonReceipt:
    """Convert workflow steps into ``DawScoreAction`` records and verify Canon Law 1."""
    actions: list[DawScoreAction] = []
    for idx, step in enumerate(steps):
        is_read_only = step.action_kind == "read_perception"
        metadata = dict(step.metadata)
        timestamp_utc = str(metadata.pop("timestamp_utc", _DEFAULT_PLAN_TIMESTAMP_UTC))
        actions.append(
            DawScoreAction(
                action_index=idx,
                action_kind=step.action_kind,
                transport="read_only_perception" if is_read_only else "os_hardware",
                target=step.target_label,
                payload={
                    "step_id": step.step_id,
                    "phase": step.phase,
                    "description": step.description,
                    "shortcut": step.shortcut,
                    "command_hint": step.command_hint,
                },
                metadata=metadata,
                timestamp_utc=timestamp_utc,
                read_only=is_read_only,
            )
        )
    return verify_daw_score_canon_compliance(
        actions,
        require_non_empty=True,
        expected_sha384=expected_sha384,
        require_contiguous_indices=True,
    )


def run_daw_orchestral_score_workflow(
    *,
    score_title: str = "Epic Orchestral Cue",
    tracks: tuple[OrchestralTrackSpec, ...] | list[OrchestralTrackSpec] | None = None,
    command_overrides: list[str] | None = None,
    now_ms: int,
    target_pids: list[int] | None = None,
    meter_samples: list[dict[str, Any]] | None = None,
    stale_after_ms: int = 1000,
    noise_floor: float = 0.005,
    min_active_peak: float = 0.01,
    max_allowed_clip_count: int = 0,
    live_hardware_executed: bool = False,
    binary_path: str | None = None,
    force_python: bool = False,
) -> dict[str, Any]:
    """Build hardware-only plan, evaluate WASAPI telemetry, and emit honest receipt.

    Distinguishes ``unit_verified`` (telemetry + plan validated without live OS input)
    from ``live_verified`` (explicitly marked ``live_hardware_executed=True``).
    """
    plan = build_orchestral_score_plan(
        score_title=score_title,
        tracks=tracks,
        command_overrides=command_overrides,
    )
    canon_receipt = verify_orchestral_score_plan_canon(plan)
    telemetry = evaluate_score_playback_telemetry(
        now_ms=now_ms,
        target_pids=target_pids,
        samples=meter_samples,
        stale_after_ms=stale_after_ms,
        noise_floor=noise_floor,
        min_active_peak=min_active_peak,
        max_allowed_clip_count=max_allowed_clip_count,
        binary_path=binary_path,
        force_python=force_python,
    )

    telemetry_ok = bool(telemetry.get("telemetry_ok", False))
    verification_level = "live_verified" if (live_hardware_executed and telemetry_ok) else "unit_verified"
    if not telemetry_ok:
        verification_level = "failed"

    return {
        "ok": telemetry_ok,
        "workflow": WORKFLOW_NAME,
        "version": WORKFLOW_VERSION,
        "canon_law_1_mode": CANON_LAW_1_MODE,
        "score_title": score_title,
        "verification_level": verification_level,
        "live_hardware_executed": bool(live_hardware_executed),
        "step_count": len(plan),
        "hardware_actions_validated": True,
        "banned_bypass_detected": False,
        "plan": [step.to_dict() for step in plan],
        "telemetry": telemetry,
        "canon_law_1_receipt": canon_receipt.to_dict(),
    }
