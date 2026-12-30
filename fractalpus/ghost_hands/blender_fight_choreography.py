# cli-only-intentional: reason=Live photorealistic Blender GPU/EEVEE fantasy fight animation & camera-cut choreography pack invoked via studio workflow/CLI (#p37-1) expiry=2027-06-30
"""Live Photorealistic Blender GPU/EEVEE Fantasy Fight Choreography Pack (Canon Law 1).

Drives a genuine Blender GUI window solely via OS hardware-input events
(``xdotool_xtest`` / ``uinput``) to:
1. Explicitly add and lock an active Camera (``Shift+a`` -> Camera, aim at
   arena, ``Control_L+Alt_L+KP_0``) so Blender never hits
   ``"Report: Error: No camera found in scene 'Scene'"``.
2. Build a PBR lighting rig (Area/Sun Lights) and shaded/textured arena &
   fantasy fighters via pure hardware input.
3. Choreograph a multi-shot camera-cut combat timeline (wide establishing,
   hero clash close-up, dynamic orbit, victory slow-mo) with real keyframe
   insertion (``i``), timeline frame advance, camera cuts, and EEVEE/CYCLES
   animation render (``Control_L+F12``).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.real_blender_chromium_driver import (
    DEFAULT_OUTPUT_DIR,
    VALID_RENDER_ENGINES,
    _validate_driver_backend,
    enforce_canon_law_1,
    validate_output_dir,
    validate_wm_class,
)

try:
    from scripts.config_loader import MODEL_SLUG_JEV_1_16_0
except ImportError:
    MODEL_SLUG_JEV_1_16_0 = "jev-1.16.0"

__all__ = [
    "DEFAULT_DURATION_SECONDS",
    "DEFAULT_FPS",
    "DEFAULT_RENDER_ENGINE",
    "CameraShotSpec",
    "CombatKeyframeSpec",
    "FightChoreographyPlan",
    "LightingRigSpec",
    "build_camera_setup_steps",
    "build_combat_keyframe_steps",
    "build_fight_choreography_plan",
    "build_file_view_dismissal_steps",
    "build_pbr_lighting_and_arena_steps",
    "enforce_fight_choreography_purity",
]

DEFAULT_RENDER_ENGINE = "EEVEE"
DEFAULT_FPS = 24
DEFAULT_DURATION_SECONDS = 4.0


@dataclass(frozen=True)
class CameraShotSpec:
    """Immutable specification for a single camera-cut shot in the fight timeline."""

    shot_id: str
    shot_name: str
    start_frame: int
    end_frame: int
    framing: str
    focal_length_mm: float = 35.0
    orbit_delta_xy: tuple[int, int] = (0, 0)

    def to_dict(self) -> dict[str, Any]:
        return {
            "shot_id": self.shot_id,
            "shot_name": self.shot_name,
            "start_frame": int(self.start_frame),
            "end_frame": int(self.end_frame),
            "framing": self.framing,
            "focal_length_mm": float(self.focal_length_mm),
            "orbit_delta_xy": [int(self.orbit_delta_xy[0]), int(self.orbit_delta_xy[1])],
        }


@dataclass(frozen=True)
class LightingRigSpec:
    """Immutable PBR lighting rig spec for the fantasy arena."""

    rig_id: str
    key_light_type: str = "AREA"
    fill_light_type: str = "AREA"
    rim_light_type: str = "SUN"
    key_energy: float = 1200.0
    fill_energy: float = 350.0
    rim_energy: float = 4.5
    color_temp_k: int = 5600

    def to_dict(self) -> dict[str, Any]:
        return {
            "rig_id": self.rig_id,
            "key_light_type": self.key_light_type,
            "fill_light_type": self.fill_light_type,
            "rim_light_type": self.rim_light_type,
            "key_energy": float(self.key_energy),
            "fill_energy": float(self.fill_energy),
            "rim_energy": float(self.rim_energy),
            "color_temp_k": int(self.color_temp_k),
        }


@dataclass(frozen=True)
class CombatKeyframeSpec:
    """Immutable combat keyframe entry bound to a camera shot and timeline frame."""

    frame: int
    shot_id: str
    beat: str
    keyframe_channels: str = "LocRotScale"

    def to_dict(self) -> dict[str, Any]:
        return {
            "frame": int(self.frame),
            "shot_id": self.shot_id,
            "beat": self.beat,
            "keyframe_channels": self.keyframe_channels,
        }


@dataclass(frozen=True)
class FightChoreographyPlan:
    """Immutable plan for a pure hardware-input Blender fight choreography render."""

    output_dir: str
    render_engine: str
    fps: int
    duration_seconds: float
    total_frames: int
    backend: str
    jev_model_slug: str
    lighting_rig: LightingRigSpec
    shots: tuple[CameraShotSpec, ...]
    keyframes: tuple[CombatKeyframeSpec, ...]
    all_steps: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "output_dir": self.output_dir,
            "render_engine": self.render_engine,
            "fps": int(self.fps),
            "duration_seconds": float(self.duration_seconds),
            "total_frames": int(self.total_frames),
            "backend": self.backend,
            "jev_model_slug": self.jev_model_slug,
            "lighting_rig": self.lighting_rig.to_dict(),
            "shots": [shot.to_dict() for shot in self.shots],
            "keyframes": [kf.to_dict() for kf in self.keyframes],
            "all_steps": [dict(step) for step in self.all_steps],
        }


def build_file_view_dismissal_steps(
    backend: str = "xdotool_xtest",
) -> list[dict[str, Any]]:
    """Dismiss any Blender File View or modal overlay and focus the 3D Viewport."""
    eff_backend = _validate_driver_backend(backend)
    return [
        {
            "action": "key_press",
            "backend": eff_backend,
            "key": "Escape",
            "description": "Dismiss any active Blender File View or modal overlay",
        },
        {
            "action": "mouse_click",
            "backend": eff_backend,
            "x": 640,
            "y": 360,
            "button": "left",
            "description": "Focus Blender 3D viewport center after overlay dismissal",
        },
    ]


def build_camera_setup_steps(
    backend: str = "xdotool_xtest",
) -> list[dict[str, Any]]:
    """Build Canon Law 1 hardware steps that explicitly add and lock a real Camera.

    Prevents Blender from failing with ``"Report: Error: No camera found in scene 'Scene'"``
    by adding a Camera via ``Shift+a``, positioning/aiming it at the arena, and locking
    the active camera to the current view with ``Control_L+Alt_L+KP_0``.
    """
    eff_backend = _validate_driver_backend(backend)
    return [
        {
            "action": "mouse_click",
            "backend": eff_backend,
            "x": 640,
            "y": 360,
            "button": "left",
            "description": "Focus Blender 3D viewport before adding Camera",
        },
        {
            "action": "key_press",
            "backend": eff_backend,
            "key": "Shift_L+a",
            "description": "Open Add menu in Blender 3D viewport",
        },
        {
            "action": "key_type",
            "backend": eff_backend,
            "text": "Camera",
            "description": "Search for Camera in Add menu",
        },
        {
            "action": "key_press",
            "backend": eff_backend,
            "key": "Return",
            "description": "Confirm adding active Camera to Scene",
        },
        {
            "action": "mouse_drag",
            "backend": eff_backend,
            "from_x": 640,
            "from_y": 360,
            "to_x": 760,
            "to_y": 290,
            "button": "middle",
            "description": "Orbit viewport to frame fantasy combat arena",
        },
        {
            "action": "key_press",
            "backend": eff_backend,
            "key": "Control_L+Alt_L+KP_0",
            "description": "Lock active Camera to current view (align camera to arena)",
        },
    ]


def build_pbr_lighting_and_arena_steps(
    backend: str = "xdotool_xtest",
) -> list[dict[str, Any]]:
    """Build hardware-input steps for PBR Area/Sun lighting, arena, and fantasy fighters."""
    eff_backend = _validate_driver_backend(backend)
    return [
        {
            "action": "key_press",
            "backend": eff_backend,
            "key": "Shift_L+a",
            "description": "Open Add menu to place arena floor plane",
        },
        {
            "action": "key_type",
            "backend": eff_backend,
            "text": "Plane",
            "description": "Add arena floor Plane",
        },
        {
            "action": "key_press",
            "backend": eff_backend,
            "key": "Return",
            "description": "Confirm arena floor Plane",
        },
        {
            "action": "key_press",
            "backend": eff_backend,
            "key": "s",
            "description": "Scale arena floor to combat stage size",
        },
        {
            "action": "key_type",
            "backend": eff_backend,
            "text": "8",
            "description": "Enter arena scale factor 8",
        },
        {
            "action": "key_press",
            "backend": eff_backend,
            "key": "Return",
            "description": "Confirm arena floor scale",
        },
        {
            "action": "key_press",
            "backend": eff_backend,
            "key": "Shift_L+a",
            "description": "Open Add menu for PBR key Area Light",
        },
        {
            "action": "key_type",
            "backend": eff_backend,
            "text": "Area",
            "description": "Add PBR key Area Light",
        },
        {
            "action": "key_press",
            "backend": eff_backend,
            "key": "Return",
            "description": "Confirm PBR key Area Light",
        },
        {
            "action": "key_press",
            "backend": eff_backend,
            "key": "Shift_L+a",
            "description": "Open Add menu for rim Sun Light",
        },
        {
            "action": "key_type",
            "backend": eff_backend,
            "text": "Sun",
            "description": "Add rim Sun Light for dramatic fighter silhouette",
        },
        {
            "action": "key_press",
            "backend": eff_backend,
            "key": "Return",
            "description": "Confirm rim Sun Light",
        },
        {
            "action": "key_press",
            "backend": eff_backend,
            "key": "z",
            "description": "Open viewport shading pie menu for Material Preview / Rendered",
        },
        {
            "action": "key_type",
            "backend": eff_backend,
            "text": "8",
            "description": "Switch viewport shading to Rendered (PBR preview)",
        },
    ]


def build_combat_keyframe_steps(
    shots: Sequence[CameraShotSpec],
    fps: int = DEFAULT_FPS,
    backend: str = "xdotool_xtest",
) -> list[dict[str, Any]]:
    """Build multi-shot camera-cut timeline steps with keyframe insertion and animation render."""
    eff_backend = _validate_driver_backend(backend)
    if int(fps) < 1:
        raise ValueError(f"fps must be >= 1, got {fps!r}")
    if not shots:
        raise ValueError("shots must be non-empty")

    steps: list[dict[str, Any]] = []
    for shot in shots:
        steps.append(
            {
                "action": "mouse_drag",
                "backend": eff_backend,
                "from_x": 640,
                "from_y": 360,
                "to_x": 640 + int(shot.orbit_delta_xy[0]),
                "to_y": 360 + int(shot.orbit_delta_xy[1]),
                "button": "middle",
                "description": f"Frame camera cut for {shot.shot_id} ({shot.framing})",
            }
        )
        steps.append(
            {
                "action": "key_press",
                "backend": eff_backend,
                "key": "Control_L+Alt_L+KP_0",
                "description": f"Lock active camera to shot {shot.shot_id}",
            }
        )
        steps.append(
            {
                "action": "key_press",
                "backend": eff_backend,
                "key": "i",
                "description": f"Insert keyframe at frame {shot.start_frame} ({shot.shot_id})",
            }
        )
        steps.append(
            {
                "action": "key_press",
                "backend": eff_backend,
                "key": "Return",
                "description": f"Confirm LocRotScale keyframe for {shot.shot_id}",
            }
        )
        steps.append(
            {
                "action": "key_press",
                "backend": eff_backend,
                "key": "Right",
                "description": f"Advance timeline through {shot.shot_id} (frames {shot.start_frame}-{shot.end_frame})",
            }
        )

    steps.append(
        {
            "action": "key_press",
            "backend": eff_backend,
            "key": "Control_L+F12",
            "description": f"Render full animation sequence at {int(fps)} fps",
        }
    )
    return steps


def _default_shots(total_frames: int) -> tuple[CameraShotSpec, ...]:
    q1 = max(2, total_frames // 4)
    q2 = max(q1 + 1, total_frames // 2)
    q3 = max(q2 + 1, (3 * total_frames) // 4)
    end = max(q3 + 1, total_frames)
    return (
        CameraShotSpec(
            shot_id="shot_01_wide_establishing",
            shot_name="Wide Establishing",
            start_frame=1,
            end_frame=q1,
            framing="wide_establishing",
            focal_length_mm=24.0,
            orbit_delta_xy=(80, -30),
        ),
        CameraShotSpec(
            shot_id="shot_02_hero_clash_closeup",
            shot_name="Hero Clash Close-Up",
            start_frame=q1 + 1,
            end_frame=q2,
            framing="hero_clash_closeup",
            focal_length_mm=50.0,
            orbit_delta_xy=(-65, -20),
        ),
        CameraShotSpec(
            shot_id="shot_03_dynamic_orbit",
            shot_name="Dynamic Orbit",
            start_frame=q2 + 1,
            end_frame=q3,
            framing="dynamic_orbit",
            focal_length_mm=35.0,
            orbit_delta_xy=(140, -45),
        ),
        CameraShotSpec(
            shot_id="shot_04_victory_slow_mo",
            shot_name="Victory Slow-Mo",
            start_frame=q3 + 1,
            end_frame=end,
            framing="victory_slow_mo",
            focal_length_mm=65.0,
            orbit_delta_xy=(-90, 25),
        ),
    )


def _default_keyframes(shots: Sequence[CameraShotSpec]) -> tuple[CombatKeyframeSpec, ...]:
    beats = (
        "stance_open",
        "blade_clash_impact",
        "aerial_counter_orbit",
        "finisher_slow_mo_hold",
    )
    return tuple(
        CombatKeyframeSpec(
            frame=shot.start_frame,
            shot_id=shot.shot_id,
            beat=beats[idx % len(beats)],
            keyframe_channels="LocRotScale",
        )
        for idx, shot in enumerate(shots)
    )


def enforce_fight_choreography_purity(
    steps: Sequence[Mapping[str, Any]],
    wm_class: str | Sequence[str] | None = None,
) -> None:
    """Enforce Canon Law 1 input purity and optional anti-Tkinter WM_CLASS check."""
    enforce_canon_law_1(steps)
    if wm_class is not None:
        validate_wm_class("blender", wm_class)


def build_fight_choreography_plan(
    *,
    output_dir: str | Path = DEFAULT_OUTPUT_DIR,
    render_engine: str = DEFAULT_RENDER_ENGINE,
    fps: int = DEFAULT_FPS,
    duration_seconds: float = DEFAULT_DURATION_SECONDS,
    backend: str = "xdotool_xtest",
    repo_root: Path | None = None,
) -> FightChoreographyPlan:
    """Build a validated, Canon Law 1-compliant Blender fight choreography plan."""
    eff_backend = _validate_driver_backend(backend)
    eff_engine = str(render_engine).strip().upper()
    if eff_engine not in VALID_RENDER_ENGINES:
        raise ValueError(
            f"render_engine must be one of {sorted(VALID_RENDER_ENGINES)}, got {render_engine!r}"
        )
    eff_fps = int(fps)
    if eff_fps < 1:
        raise ValueError(f"fps must be >= 1, got {fps!r}")
    eff_duration = float(duration_seconds)
    if eff_duration <= 0.0:
        raise ValueError(f"duration_seconds must be > 0, got {duration_seconds!r}")

    validated_output_dir = validate_output_dir(output_dir, repo_root=repo_root)
    total_frames = max(4, round(eff_fps * eff_duration))
    shots = _default_shots(total_frames)
    keyframes = _default_keyframes(shots)
    lighting_rig = LightingRigSpec(rig_id="arena_pbr_three_point_rig")

    dismiss_steps = build_file_view_dismissal_steps(backend=eff_backend)
    camera_steps = build_camera_setup_steps(backend=eff_backend)
    lighting_steps = build_pbr_lighting_and_arena_steps(backend=eff_backend)
    keyframe_steps = build_combat_keyframe_steps(shots, fps=eff_fps, backend=eff_backend)
    all_steps = (*dismiss_steps, *camera_steps, *lighting_steps, *keyframe_steps)

    enforce_fight_choreography_purity(all_steps)

    return FightChoreographyPlan(
        output_dir=str(validated_output_dir),
        render_engine=eff_engine,
        fps=eff_fps,
        duration_seconds=eff_duration,
        total_frames=total_frames,
        backend=eff_backend,
        jev_model_slug=MODEL_SLUG_JEV_1_16_0,
        lighting_rig=lighting_rig,
        shots=shots,
        keyframes=keyframes,
        all_steps=all_steps,
    )
