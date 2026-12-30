# cli-only-intentional: reason=Invoked by real_blender_chromium_driver CLI and Phase 31 showcase orchestrator (#5130) expiry=2027-06-30
"""Real Blender 3.4.1 GUI Scene Composer (Canon Law 1 Hardware-Input Only).

Composes multi-phase 3D scenes inside a real Blender GUI window using strictly
OS hardware-input events (``xdotool_xtest`` or ``uinput``), smooth ease-in-out
pointer trajectories, SHA-256 hash-chained purity receipts, Hard Privacy Rail
output directory validation, and honest hosted-Jev visual effect verification.
"""

from __future__ import annotations

import datetime as _dt
import json
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID
from fractalpus.ghost_hands.browser_hardware_proof import PurityReceiptChain
from fractalpus.ghost_hands.jev_verifier import JevVisualEffectVerifier

__all__ = [
    "BLENDER_TARGET_VERSION",
    "SCENE_COMPOSER_SCHEMA_VERSION",
    "SCENE_PHASES",
    "VALID_COMPOSER_BACKENDS",
    "VALID_RENDER_ENGINES",
    "BlenderScenePlan",
    "ScenePhaseSpec",
    "build_smooth_mouse_drag",
    "compose_blender_scene_phases",
    "compose_blender_scene_plan",
    "compose_blender_scene_steps",
    "run_real_blender_scene_composer",
    "verify_scene_phase_with_jev",
]

SCENE_COMPOSER_SCHEMA_VERSION: str = "RealBlenderSceneComposerV1"
BLENDER_TARGET_VERSION: str = "3.4.1"
VALID_COMPOSER_BACKENDS: frozenset[str] = frozenset({"xdotool_xtest", "uinput"})
VALID_RENDER_ENGINES: frozenset[str] = frozenset({"CYCLES", "EEVEE"})
SCENE_PHASES: tuple[str, ...] = (
    "viewport_init",
    "geometry_build",
    "lighting_and_pose",
    "keyframe_animation",
    "shading_and_render",
)

_RECEIPT_FILENAME: str = "real_blender_scene_composer_receipt.json"
_VALID_MOUSE_BUTTONS: frozenset[str] = frozenset({"left", "middle", "right"})


def _utc_now_iso() -> str:
    return _dt.datetime.now(tz=_dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _validate_backend(backend: str) -> str:
    norm = str(backend).strip().lower()
    if norm not in VALID_COMPOSER_BACKENDS:
        raise ValueError(
            f"backend must be one of {sorted(VALID_COMPOSER_BACKENDS)}, got {backend!r}"
        )
    return norm


def _validate_render_engine(render_engine: str) -> str:
    norm = str(render_engine).strip().upper()
    if norm not in VALID_RENDER_ENGINES:
        raise ValueError(
            f"render_engine must be one of {sorted(VALID_RENDER_ENGINES)}, got {render_engine!r}"
        )
    return norm


def _validate_frames(frames: int) -> int:
    count = int(frames)
    if count < 1:
        raise ValueError(f"frames must be >= 1, got {frames!r}")
    return count


def _validate_display(display: int) -> int:
    disp = int(display)
    if disp < 2:
        raise ValueError(f"display must be >= 2 for Desktop-1 isolation, got {display!r}")
    return disp


def _ease_in_out(t: float) -> float:
    """Cosine ease-in-out curve on [0.0, 1.0]."""
    clamped = max(0.0, min(1.0, float(t)))
    return 0.5 * (1.0 - math.cos(math.pi * clamped))


def _mouse_move(
    x: int,
    y: int,
    *,
    backend: str,
    description: str,
) -> dict[str, Any]:
    return {
        "action": "mouse_move",
        "backend": backend,
        "x": int(x),
        "y": int(y),
        "description": description,
    }


def _mouse_click(
    x: int,
    y: int,
    *,
    button: str = "left",
    backend: str,
    description: str,
) -> dict[str, Any]:
    return {
        "action": "mouse_click",
        "backend": backend,
        "x": int(x),
        "y": int(y),
        "button": button,
        "description": description,
    }


def _mouse_scroll(
    x: int,
    y: int,
    *,
    delta_y: int,
    backend: str,
    description: str,
) -> dict[str, Any]:
    return {
        "action": "mouse_scroll",
        "backend": backend,
        "x": int(x),
        "y": int(y),
        "delta_y": int(delta_y),
        "description": description,
    }


def _key_press(
    key: str,
    *,
    backend: str,
    description: str,
) -> dict[str, Any]:
    return {
        "action": "key_press",
        "backend": backend,
        "key": key,
        "description": description,
    }


def _key_type(
    text: str,
    *,
    backend: str,
    description: str,
) -> dict[str, Any]:
    return {
        "action": "key_type",
        "backend": backend,
        "text": text,
        "description": description,
    }


@dataclass(frozen=True)
class ScenePhaseSpec:
    """Single immutable phase of a real-Blender hardware-input scene composition."""

    phase: str
    description: str
    expected_visual_effect: str
    steps: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "phase": self.phase,
            "description": self.description,
            "expected_visual_effect": self.expected_visual_effect,
            "step_count": len(self.steps),
            "steps": [dict(step) for step in self.steps],
        }


@dataclass(frozen=True)
class BlenderScenePlan:
    """Complete Canon Law 1 execution plan for composing a Blender 3.4.1 scene."""

    scene_name: str
    blender_version: str
    render_engine: str
    frames: int
    backend: str
    display: int
    output_dir: str
    phases: tuple[ScenePhaseSpec, ...]
    all_steps: tuple[dict[str, Any], ...]
    xdotool_commands: tuple[list[str], ...]
    jev_model_id: str
    verification_level: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCENE_COMPOSER_SCHEMA_VERSION,
            "scene_name": self.scene_name,
            "blender_version": self.blender_version,
            "render_engine": self.render_engine,
            "frames": self.frames,
            "backend": self.backend,
            "display": self.display,
            "output_dir": self.output_dir,
            "phase_names": [p.phase for p in self.phases],
            "phases": [p.to_dict() for p in self.phases],
            "step_count": len(self.all_steps),
            "all_steps": [dict(step) for step in self.all_steps],
            "xdotool_commands": [list(cmd) for cmd in self.xdotool_commands],
            "jev_model_id": self.jev_model_id,
            "verification_level": self.verification_level,
        }


def build_smooth_mouse_drag(
    from_x: int,
    from_y: int,
    to_x: int,
    to_y: int,
    *,
    button: str = "middle",
    backend: str = "xdotool_xtest",
    segments: int = 4,
    description: str = "Smooth hardware mouse drag",
) -> list[dict[str, Any]]:
    """Build smooth ease-in-out ``mouse_move`` waypoints followed by a ``mouse_drag``.

    Emits at least ``segments`` intermediate ``mouse_move`` waypoints leading
    into the final ``mouse_drag`` step from ``(from_x, from_y)`` to
    ``(to_x, to_y)`` so the OS pointer never teleports.
    """
    eff_backend = _validate_backend(backend)
    eff_button = str(button).strip().lower()
    if eff_button not in _VALID_MOUSE_BUTTONS:
        raise ValueError(
            f"button must be one of {sorted(_VALID_MOUSE_BUTTONS)}, got {button!r}"
        )
    eff_segments = int(segments)
    if eff_segments < 2:
        raise ValueError(f"segments must be >= 2, got {segments!r}")

    x0, y0 = int(from_x), int(from_y)
    x1, y1 = int(to_x), int(to_y)

    steps: list[dict[str, Any]] = []
    # Smooth approach waypoints interpolated across the trajectory so pointer
    # motion is continuous before engaging the hardware drag.
    for idx in range(1, eff_segments + 1):
        frac = _ease_in_out(idx / float(eff_segments + 1))
        wx = round(x0 + (x1 - x0) * frac)
        wy = round(y0 + (y1 - y0) * frac)
        steps.append(
            _mouse_move(
                wx,
                wy,
                backend=eff_backend,
                description=f"{description} (smooth waypoint {idx}/{eff_segments})",
            )
        )

    steps.append(
        {
            "action": "mouse_drag",
            "backend": eff_backend,
            "from_x": x0,
            "from_y": y0,
            "to_x": x1,
            "to_y": y1,
            "button": eff_button,
            "description": description,
        }
    )
    return steps


def compose_blender_scene_phases(
    *,
    render_engine: str = "CYCLES",
    frames: int = 1,
    backend: str = "xdotool_xtest",
    scene_name: str = "battle_arena_hero",
) -> tuple[ScenePhaseSpec, ...]:
    """Compose all 5 Canon Law 1 hardware-input phases for a Blender 3.4.1 scene."""
    from fractalpus.ghost_hands.real_blender_chromium_driver import enforce_canon_law_1

    eff_engine = _validate_render_engine(render_engine)
    eff_frames = _validate_frames(frames)
    eff_backend = _validate_backend(backend)
    eff_scene = str(scene_name).strip() or "battle_arena_hero"

    # Phase 1: viewport_init
    viewport_init_steps: list[dict[str, Any]] = [
        _mouse_move(480, 280, backend=eff_backend, description="Approach Blender 3D viewport center"),
        _mouse_move(560, 320, backend=eff_backend, description="Smoothly enter Blender 3D viewport"),
        _mouse_move(640, 360, backend=eff_backend, description="Center cursor on Blender 3D viewport"),
        _mouse_click(
            640,
            360,
            button="left",
            backend=eff_backend,
            description="Dismiss Blender splash screen and focus 3D viewport",
        ),
        _key_press("Escape", backend=eff_backend, description="Ensure splash or modal menus are closed"),
        _key_press("a", backend=eff_backend, description="Select all default startup objects"),
        _key_press("x", backend=eff_backend, description="Open delete confirmation menu"),
        _key_press("Return", backend=eff_backend, description="Confirm deletion of default startup objects"),
    ]

    # Phase 2: geometry_build
    geometry_build_steps: list[dict[str, Any]] = [
        # Arena ground plane
        _key_press("Shift+a", backend=eff_backend, description="Open Add menu for arena ground plane"),
        _key_press("m", backend=eff_backend, description="Select Mesh submenu"),
        _key_press("p", backend=eff_backend, description="Add arena ground Plane"),
        _key_press("s", backend=eff_backend, description="Start scaling arena ground Plane"),
        _key_type("6", backend=eff_backend, description="Enter scale factor 6 for arena ground"),
        _key_press("Return", backend=eff_backend, description="Confirm arena ground scale"),
        # Hero Suzanne / Monkey
        _key_press("Shift+a", backend=eff_backend, description="Open Add menu for Hero Suzanne"),
        _key_press("m", backend=eff_backend, description="Select Mesh submenu"),
        _key_press("k", backend=eff_backend, description="Add Hero Suzanne/Monkey mesh"),
        _key_press("g", backend=eff_backend, description="Grab Hero Suzanne"),
        _key_press("z", backend=eff_backend, description="Lock Hero Suzanne move to Z axis"),
        _key_type("1.2", backend=eff_backend, description="Lift Hero Suzanne by 1.2 units on Z"),
        _key_press("Return", backend=eff_backend, description="Confirm Hero Suzanne Z position"),
        # Secondary Cylinder pillar
        _key_press("Shift+a", backend=eff_backend, description="Open Add menu for Cylinder pillar"),
        _key_press("m", backend=eff_backend, description="Select Mesh submenu"),
        _key_press("y", backend=eff_backend, description="Add Cylinder pillar mesh"),
        _key_press("g", backend=eff_backend, description="Grab Cylinder pillar"),
        _key_press("x", backend=eff_backend, description="Lock Cylinder pillar move to X axis"),
        _key_type("2.5", backend=eff_backend, description="Offset Cylinder pillar by 2.5 units on X"),
        _key_press("Return", backend=eff_backend, description="Confirm Cylinder pillar X position"),
        _key_press("s", backend=eff_backend, description="Scale Cylinder pillar"),
        _key_press("z", backend=eff_backend, description="Lock Cylinder pillar scale to Z axis"),
        _key_type("2.0", backend=eff_backend, description="Stretch Cylinder pillar by 2.0 on Z"),
        _key_press("Return", backend=eff_backend, description="Confirm Cylinder pillar Z scale"),
    ]

    # Phase 3: lighting_and_pose
    lighting_and_pose_steps: list[dict[str, Any]] = [
        # Area key light
        _key_press("Shift+a", backend=eff_backend, description="Open Add menu for Area key light"),
        _key_press("l", backend=eff_backend, description="Select Light submenu"),
        _key_press("a", backend=eff_backend, description="Add Area key light"),
        _key_press("g", backend=eff_backend, description="Grab Area key light"),
        _key_press("z", backend=eff_backend, description="Lock Area key light move to Z axis"),
        _key_type("4.0", backend=eff_backend, description="Raise Area key light by 4.0 units"),
        _key_press("Return", backend=eff_backend, description="Confirm Area key light Z position"),
        _key_press("r", backend=eff_backend, description="Rotate Area key light"),
        _key_press("x", backend=eff_backend, description="Lock Area key light rotation to X axis"),
        _key_type("35", backend=eff_backend, description="Tilt Area key light 35 degrees"),
        _key_press("Return", backend=eff_backend, description="Confirm Area key light rotation"),
        # Point fill light
        _key_press("Shift+a", backend=eff_backend, description="Open Add menu for Point fill light"),
        _key_press("l", backend=eff_backend, description="Select Light submenu"),
        _key_press("p", backend=eff_backend, description="Add Point fill light"),
        _key_press("g", backend=eff_backend, description="Grab Point fill light"),
        _key_press("x", backend=eff_backend, description="Lock Point fill light move to X axis"),
        _key_type("-3.0", backend=eff_backend, description="Offset Point fill light to -3.0 on X"),
        _key_press("Return", backend=eff_backend, description="Confirm Point fill light X position"),
        # Sun rim light
        _key_press("Shift+a", backend=eff_backend, description="Open Add menu for Sun rim light"),
        _key_press("l", backend=eff_backend, description="Select Light submenu"),
        _key_press("s", backend=eff_backend, description="Add Sun rim light"),
        _key_press("r", backend=eff_backend, description="Rotate Sun rim light"),
        _key_press("y", backend=eff_backend, description="Lock Sun rim light rotation to Y axis"),
        _key_type("45", backend=eff_backend, description="Angle Sun rim light 45 degrees"),
        _key_press("Return", backend=eff_backend, description="Confirm Sun rim light rotation"),
    ]
    lighting_and_pose_steps.extend(
        build_smooth_mouse_drag(
            640,
            360,
            780,
            290,
            button="middle",
            backend=eff_backend,
            segments=4,
            description="Smooth middle-mouse camera orbit around composed hero scene",
        )
    )

    # Phase 4: keyframe_animation
    keyframe_animation_steps: list[dict[str, Any]] = [
        _key_press("i", backend=eff_backend, description="Open Insert Keyframe menu at start frame"),
        _key_press("Return", backend=eff_backend, description="Confirm initial keyframe insertion"),
        _key_press("Up", backend=eff_backend, description="Jump forward on timeline"),
        _key_press("Right", backend=eff_backend, description="Step timeline forward one frame"),
        _key_press("r", backend=eff_backend, description="Rotate selected hero/rig on timeline"),
        _key_press("z", backend=eff_backend, description="Lock animation rotation to Z axis"),
        _key_type("45", backend=eff_backend, description="Rotate 45 degrees around Z"),
        _key_press("Return", backend=eff_backend, description="Confirm 45-degree Z rotation"),
        _key_press("i", backend=eff_backend, description="Open Insert Keyframe menu at target frame"),
        _key_press("Return", backend=eff_backend, description="Confirm second keyframe insertion"),
        _key_press("KP_0", backend=eff_backend, description="Switch viewport to active Camera view"),
        _mouse_scroll(
            640,
            360,
            delta_y=120,
            backend=eff_backend,
            description="Zoom Blender 3D viewport for framing check",
        ),
    ]

    # Phase 5: shading_and_render
    render_key = "F12" if eff_frames == 1 else "Control_L+F12"
    render_desc = (
        f"Trigger real GUI {eff_engine} single-frame render (F12)"
        if eff_frames == 1
        else f"Trigger real GUI {eff_engine} animation render ({eff_frames} frames via Ctrl+F12)"
    )
    shading_and_render_steps: list[dict[str, Any]] = [
        _key_press("z", backend=eff_backend, description="Open viewport shading pie menu"),
        _mouse_move(640, 310, backend=eff_backend, description="Smoothly move toward Rendered shading slice"),
        _mouse_move(640, 260, backend=eff_backend, description="Hover Rendered shading pie slice"),
        _mouse_click(
            640,
            260,
            button="left",
            backend=eff_backend,
            description="Select Rendered viewport shading mode",
        ),
        _key_press(render_key, backend=eff_backend, description=render_desc),
        _key_press(
            "Alt+s",
            backend=eff_backend,
            description="Save rendered image via Blender GUI Alt+S shortcut",
        ),
    ]

    phases = (
        ScenePhaseSpec(
            phase="viewport_init",
            description=f"Initialize Blender {BLENDER_TARGET_VERSION} viewport for {eff_scene}",
            expected_visual_effect=(
                "Blender 3D viewport is focused with splash dismissed and default startup objects cleared."
            ),
            steps=tuple(viewport_init_steps),
        ),
        ScenePhaseSpec(
            phase="geometry_build",
            description=f"Build arena ground plane, Hero Suzanne, and Cylinder pillar for {eff_scene}",
            expected_visual_effect=(
                "Scaled arena ground Plane, elevated Hero Suzanne/Monkey, and offset tall Cylinder pillar are visible in the 3D viewport."
            ),
            steps=tuple(geometry_build_steps),
        ),
        ScenePhaseSpec(
            phase="lighting_and_pose",
            description=f"Add 3-point lighting rig (Area, Point, Sun) and orbit camera for {eff_scene}",
            expected_visual_effect=(
                "Three-point lighting rig (Area key, Point fill, Sun rim) is placed and the 3D viewport has orbited smoothly."
            ),
            steps=tuple(lighting_and_pose_steps),
        ),
        ScenePhaseSpec(
            phase="keyframe_animation",
            description=f"Insert start/end rotation keyframes and frame active camera for {eff_scene}",
            expected_visual_effect=(
                "Keyframes are recorded with a 45-degree Z rotation and the viewport is framed in Camera view."
            ),
            steps=tuple(keyframe_animation_steps),
        ),
        ScenePhaseSpec(
            phase="shading_and_render",
            description=(
                f"Switch viewport shading and trigger real GUI {eff_engine} render ({eff_frames} frame(s)) + Alt+S save"
            ),
            expected_visual_effect=(
                f"Blender GUI displays rendered {eff_engine} output for {eff_scene} and opens/completes Alt+S image save."
            ),
            steps=tuple(shading_and_render_steps),
        ),
    )

    for phase_spec in phases:
        enforce_canon_law_1(phase_spec.steps)

    return phases


def compose_blender_scene_steps(
    *,
    render_engine: str = "CYCLES",
    frames: int = 1,
    backend: str = "xdotool_xtest",
    scene_name: str = "battle_arena_hero",
) -> list[dict[str, Any]]:
    """Flatten all hardware-input steps across the 5 Blender scene composition phases."""
    phases = compose_blender_scene_phases(
        render_engine=render_engine,
        frames=frames,
        backend=backend,
        scene_name=scene_name,
    )
    flattened: list[dict[str, Any]] = []
    for phase_spec in phases:
        for step in phase_spec.steps:
            flattened.append(dict(step))
    return flattened


def compose_blender_scene_plan(
    *,
    output_dir: str | Path,
    render_engine: str = "CYCLES",
    frames: int = 1,
    display: int = 99,
    backend: str = "xdotool_xtest",
    scene_name: str = "battle_arena_hero",
    repo_root: Path | None = None,
) -> BlenderScenePlan:
    """Validate inputs and produce a complete Canon Law 1 ``BlenderScenePlan``."""
    from fractalpus.ghost_hands.real_blender_chromium_driver import (
        build_xdotool_command,
        enforce_canon_law_1,
        validate_output_dir,
    )

    eff_display = _validate_display(display)
    eff_frames = _validate_frames(frames)
    eff_engine = _validate_render_engine(render_engine)
    eff_backend = _validate_backend(backend)
    eff_scene = str(scene_name).strip() or "battle_arena_hero"
    validated_dir = validate_output_dir(output_dir, repo_root=repo_root)

    phases = compose_blender_scene_phases(
        render_engine=eff_engine,
        frames=eff_frames,
        backend=eff_backend,
        scene_name=eff_scene,
    )
    all_steps = tuple(dict(step) for phase in phases for step in phase.steps)
    enforce_canon_law_1(all_steps)

    xdotool_commands = tuple(
        build_xdotool_command(step, display=eff_display) for step in all_steps
    )
    enforce_canon_law_1(xdotool_commands)

    return BlenderScenePlan(
        scene_name=eff_scene,
        blender_version=BLENDER_TARGET_VERSION,
        render_engine=eff_engine,
        frames=eff_frames,
        backend=eff_backend,
        display=eff_display,
        output_dir=str(validated_dir),
        phases=phases,
        all_steps=all_steps,
        xdotool_commands=xdotool_commands,
        jev_model_id=HOSTED_JEV_MODEL_ID,
        verification_level="unit_verified",
    )


def verify_scene_phase_with_jev(
    phase_spec: ScenePhaseSpec,
    *,
    jev_verifier: JevVisualEffectVerifier | None = None,
    before_image: bytes | None = None,
    after_image: bytes | None = None,
    mode: str = "plan",
) -> dict[str, Any]:
    """Verify a scene composition phase via hosted Jev or return an honest offline receipt."""
    if jev_verifier is not None:
        state: dict[str, Any] = {
            "phase": phase_spec.phase,
            "description": phase_spec.description,
            "expected_visual_effect": phase_spec.expected_visual_effect,
            "step_count": len(phase_spec.steps),
        }
        if before_image is not None:
            state["before_image"] = before_image
        if after_image is not None:
            state["after_image"] = after_image
        vr = jev_verifier.verify_effect(state, phase_spec.expected_visual_effect)
        return {
            "phase": phase_spec.phase,
            "jev_model_id": HOSTED_JEV_MODEL_ID,
            "verification_status": "verified" if vr.verified else vr.state,
            "verified": bool(vr.verified),
            "hosted_jev_available": bool(vr.hosted_jev_available),
            "receipt": vr.to_dict(),
        }

    offline_status = "unit_local" if mode == "plan" else "unverified_no_key"
    return {
        "phase": phase_spec.phase,
        "jev_model_id": HOSTED_JEV_MODEL_ID,
        "verification_status": offline_status,
        "verified": False,
        "hosted_jev_available": False,
        "receipt": None,
    }


def run_real_blender_scene_composer(
    *,
    output_dir: str | Path,
    render_engine: str = "CYCLES",
    frames: int = 1,
    display: int = 99,
    backend: str = "xdotool_xtest",
    scene_name: str = "battle_arena_hero",
    live: bool = False,
    jev_verifier: JevVisualEffectVerifier | None = None,
    runner: Callable[[list[str], Mapping[str, Any]], Any] | None = None,
    wm_classes: Sequence[str] | str | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Plan, purity-chain, optionally execute, Jev-verify, and persist a scene composer receipt."""
    from fractalpus.ghost_hands.real_blender_chromium_driver import (
        enforce_canon_law_1,
        validate_wm_class,
    )

    plan = compose_blender_scene_plan(
        output_dir=output_dir,
        render_engine=render_engine,
        frames=frames,
        display=display,
        backend=backend,
        scene_name=scene_name,
        repo_root=repo_root,
    )

    validated_wm_classes: list[str] | None = None
    if wm_classes is not None:
        validated_wm_classes = validate_wm_class("blender", wm_classes)

    chain = PurityReceiptChain()
    for step in plan.all_steps:
        chain.record_step(
            action=str(step["action"]),
            backend=str(step.get("backend", plan.backend)),
            x=int(step["x"]) if step.get("x") is not None else (
                int(step["from_x"]) if step.get("from_x") is not None else None
            ),
            y=int(step["y"]) if step.get("y") is not None else (
                int(step["from_y"]) if step.get("from_y") is not None else None
            ),
            text=(
                str(step["text"])
                if step.get("text") is not None
                else (str(step["key"]) if step.get("key") is not None else None)
            ),
            delta_y=int(step["delta_y"]) if step.get("delta_y") is not None else None,
        )
    chain_verified = chain.verify_chain()

    executed_steps_count = 0
    if runner is not None:
        for argv, step in zip(plan.xdotool_commands, plan.all_steps):
            enforce_canon_law_1([argv, step])
            runner(list(argv), dict(step))
            executed_steps_count += 1

    verify_mode = "live" if live else "plan"
    phase_jev_receipts = [
        verify_scene_phase_with_jev(
            phase_spec,
            jev_verifier=jev_verifier,
            mode=verify_mode,
        )
        for phase_spec in plan.phases
    ]

    out_path = Path(plan.output_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    receipt_path = out_path / _RECEIPT_FILENAME

    receipt: dict[str, Any] = {
        "schema_version": SCENE_COMPOSER_SCHEMA_VERSION,
        "timestamp_utc": _utc_now_iso(),
        "scene_name": plan.scene_name,
        "blender_version": plan.blender_version,
        "render_engine": plan.render_engine,
        "frames": plan.frames,
        "backend": plan.backend,
        "display": plan.display,
        "live": bool(live),
        "output_dir": plan.output_dir,
        "wm_classes": validated_wm_classes,
        "verification_level": "unit_verified",
        "jev_model_id": HOSTED_JEV_MODEL_ID,
        "chain_verified": bool(chain_verified),
        "chain_step_count": len(chain),
        "phases": [p.to_dict() for p in plan.phases],
        "phase_jev_receipts": phase_jev_receipts,
        "executed_steps_count": executed_steps_count,
        "receipt_path": str(receipt_path),
    }

    receipt_path.write_text(
        json.dumps(receipt, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return receipt
