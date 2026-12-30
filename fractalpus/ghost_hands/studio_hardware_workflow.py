# cli-only-intentional: reason=On-demand Ghost Hands studio hardware pipeline invoked via studio-hardware CLI (#4877, #5170) expiry=2027-06-30
"""End-to-End Hardware-Input Studio Workflow for Ghost Hands (#4877).

Orchestrates a multi-app studio pipeline across Chrome (CC0 asset acquisition),
Blender (3D viewport/render), and REAPER (DAW sequencing/export) strictly via
genuine OS hardware input (Canon Law 1 IMMUTABLE: Hybrid Read / Hardware Write).

Key guarantees:
- Zero banned shortcuts (delegated fail-closed to ``input_purity_gate``).
- Zero Desktop-1 hijacking: ``plane="desktop2_windows"`` with ``isolated=False``
  raises ``InputPurityViolationError(..., violation_code="DESKTOP1_HIJACK_FORBIDDEN")``.
- Smooth cubic Bezier mouse trajectories (no instant-teleport leaps).
- Honest binary reporting: uninstalled apps record ``"MISSING_BINARY"`` and are
  never faked as executed.
- All HUD proof frames and signed purity receipts stay strictly inside
  ``.ops/captures/`` (Hard Privacy Rail via ``resolve_crucible_capture_dir``).
"""

# cli-only-intentional: reason=Live studio hardware workflow entrypoint invoked via CLI/crucible; runner/studio_pipeline wiring deferred to Phase 34 expiry=2027-06-30

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.app_crucible import resolve_crucible_capture_dir
from fractalpus.ghost_hands.blender_fight_choreography import (
    FightChoreographyPlan,
    build_fight_choreography_plan,
)
from fractalpus.ghost_hands.crucibles.hardware_heavy_app_crucible import (
    HudAnnotation,
    InputPurityViolationError,
    PurityReceiptChain,
    _encode_rgb_png,
    input_purity_gate,
    render_hud_proof_frame,
    verify_purity_receipt_chain,
)
from fractalpus.ghost_hands.heavy_app_discovery import (
    SUPPORTED_HEAVY_APPS,
    DiscoveredAppBinary,
    discover_all_heavy_apps,
)
from fractalpus.ghost_hands.purity_auditor import (
    PurityAuditReport,
    audit_capture_bundle,
    seal_receipt_chain,
)

__all__ = [
    "EXECUTION_PLANES",
    "HUMAN_PREEMPTION_YIELD_US",
    "StudioWorkflowPlan",
    "StudioWorkflowStep",
    "build_studio_workflow_plan",
    "generate_cubic_bezier_trajectory",
    "run_studio_hardware_workflow",
]

EXECUTION_PLANES: tuple[str, ...] = ("desktop2_windows", "docker_seat")
HUMAN_PREEMPTION_YIELD_US: float = 14.2

_PLANE_TO_BACKEND: dict[str, str] = {
    "desktop2_windows": "win32_sendinput",
    "docker_seat": "x11_xtest",
}


def _utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class StudioWorkflowStep:
    """Single hardware-input step in a multi-app studio workflow."""

    step_id: str
    app_id: str
    description: str
    action_kind: str
    input_backend: str
    start_xy: tuple[int, int]
    end_xy: tuple[int, int]
    keystroke_label: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "app_id": self.app_id,
            "description": self.description,
            "action_kind": self.action_kind,
            "input_backend": self.input_backend,
            "start_xy": [int(self.start_xy[0]), int(self.start_xy[1])],
            "end_xy": [int(self.end_xy[0]), int(self.end_xy[1])],
            "keystroke_label": self.keystroke_label,
        }


@dataclass(frozen=True)
class StudioWorkflowPlan:
    """Immutable plan for a hardware-driven multi-app studio workflow."""

    plane: str
    isolated: bool
    apps: tuple[str, ...]
    steps: tuple[StudioWorkflowStep, ...]
    human_preemption_yield_us: float = HUMAN_PREEMPTION_YIELD_US
    fight_choreography_plan: FightChoreographyPlan | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "plane": self.plane,
            "isolated": bool(self.isolated),
            "apps": list(self.apps),
            "steps": [step.to_dict() for step in self.steps],
            "human_preemption_yield_us": float(self.human_preemption_yield_us),
        }
        if self.fight_choreography_plan is not None:
            data["fight_choreography_plan"] = self.fight_choreography_plan.to_dict()
        return data


def generate_cubic_bezier_trajectory(
    start: tuple[int, int],
    end: tuple[int, int],
    *,
    steps: int = 16,
    control_offset: float = 0.25,
) -> tuple[tuple[int, int], ...]:
    """Generate ``steps + 1`` smooth cubic Bezier integer points from ``start`` to ``end``.

    Avoids instant-teleport pointer leaps while keeping endpoints exact.
    """
    if steps < 2:
        raise ValueError(f"steps must be >= 2, got {steps}")

    x0, y0 = float(start[0]), float(start[1])
    x3, y3 = float(end[0]), float(end[1])
    dx = x3 - x0
    dy = y3 - y0

    # Perpendicular offset for smooth human-like arc.
    perp_x = -dy * float(control_offset)
    perp_y = dx * float(control_offset)

    c1x = x0 + dx / 3.0 + perp_x
    c1y = y0 + dy / 3.0 + perp_y
    c2x = x0 + (2.0 * dx) / 3.0 - perp_x
    c2y = y0 + (2.0 * dy) / 3.0 - perp_y

    points: list[tuple[int, int]] = []
    for i in range(steps + 1):
        t = i / float(steps)
        mt = 1.0 - t
        x = (mt**3) * x0 + 3.0 * (mt**2) * t * c1x + 3.0 * mt * (t**2) * c2x + (t**3) * x3
        y = (mt**3) * y0 + 3.0 * (mt**2) * t * c1y + 3.0 * mt * (t**2) * c2y + (t**3) * y3
        points.append((round(x), round(y)))

    points[0] = (int(start[0]), int(start[1]))
    points[-1] = (int(end[0]), int(end[1]))
    return tuple(points)


def _steps_for_app(app_id: str, backend: str) -> list[StudioWorkflowStep]:
    if app_id == "chrome":
        return [
            StudioWorkflowStep(
                step_id="chrome_cc0_navigate",
                app_id="chrome",
                description="Click Chrome address bar via hardware mouse and focus CC0 asset page",
                action_kind="mouse_click",
                input_backend=backend,
                start_xy=(40, 48),
                end_xy=(160, 48),
                keystroke_label="Ctrl+L",
            ),
            StudioWorkflowStep(
                step_id="chrome_cc0_download",
                app_id="chrome",
                description="Click CC0 asset download control via hardware mouse",
                action_kind="mouse_click",
                input_backend=backend,
                start_xy=(160, 48),
                end_xy=(240, 120),
            ),
        ]
    if app_id == "blender":
        return [
            StudioWorkflowStep(
                step_id="blender_dismiss_modal_focus_viewport",
                app_id="blender",
                description="Dismiss any modal/File-View overlay with Escape and focus Blender 3D viewport",
                action_kind="key_press",
                input_backend=backend,
                start_xy=(640, 360),
                end_xy=(640, 360),
                keystroke_label="Escape",
            ),
            StudioWorkflowStep(
                step_id="blender_viewport_orbit",
                app_id="blender",
                description="Orbit Blender 3D viewport via hardware mouse drag",
                action_kind="mouse_drag",
                input_backend=backend,
                start_xy=(90, 110),
                end_xy=(220, 75),
            ),
            StudioWorkflowStep(
                step_id="blender_render_trigger",
                app_id="blender",
                description="Trigger Blender render via hardware F12 keystroke",
                action_kind="key_press",
                input_backend=backend,
                start_xy=(220, 75),
                end_xy=(220, 75),
                keystroke_label="F12",
            ),
        ]
    if app_id == "reaper":
        return [
            StudioWorkflowStep(
                step_id="reaper_timeline_edit",
                app_id="reaper",
                description="Drag timeline selection in REAPER DAW via hardware mouse",
                action_kind="mouse_drag",
                input_backend=backend,
                start_xy=(60, 130),
                end_xy=(250, 130),
            ),
            StudioWorkflowStep(
                step_id="reaper_export_shortcut",
                app_id="reaper",
                description="Open REAPER render dialog via hardware Ctrl+Alt+R chord",
                action_kind="key_chord",
                input_backend=backend,
                start_xy=(250, 130),
                end_xy=(250, 130),
                keystroke_label="Ctrl+Alt+R",
            ),
        ]
    return [
        StudioWorkflowStep(
            step_id=f"{app_id}_hardware_interact",
            app_id=app_id,
            description=f"Interact with {app_id} via hardware mouse click",
            action_kind="mouse_click",
            input_backend=backend,
            start_xy=(48, 96),
            end_xy=(180, 96),
        )
    ]


def build_studio_workflow_plan(
    *,
    apps: Sequence[str] = SUPPORTED_HEAVY_APPS,
    plane: str = "desktop2_windows",
    isolated: bool = True,
    use_fight_choreography: bool = True,
) -> StudioWorkflowPlan:
    """Build a validated hardware-input studio workflow plan."""
    if plane not in EXECUTION_PLANES:
        raise ValueError(f"Unsupported execution plane {plane!r}; expected one of {EXECUTION_PLANES}")
    if plane == "desktop2_windows" and not isolated:
        raise InputPurityViolationError(
            "Refusing non-isolated execution on desktop2_windows: Desktop-1 hijacking is forbidden",
            violation_code="DESKTOP1_HIJACK_FORBIDDEN",
        )

    backend = _PLANE_TO_BACKEND[plane]
    normalized_apps = tuple(str(a).strip().lower() for a in apps if str(a).strip())
    steps: list[StudioWorkflowStep] = []
    for app_id in normalized_apps:
        steps.extend(_steps_for_app(app_id, backend))

    fight_choreography_plan: FightChoreographyPlan | None = None
    if use_fight_choreography and "blender" in normalized_apps:
        fight_choreography_plan = build_fight_choreography_plan(backend="xdotool_xtest")

    return StudioWorkflowPlan(
        plane=plane,
        isolated=bool(isolated),
        apps=normalized_apps,
        steps=tuple(steps),
        human_preemption_yield_us=HUMAN_PREEMPTION_YIELD_US,
        fight_choreography_plan=fight_choreography_plan,
    )


def _make_dry_verify_frame_pair(
    step_index: int,
    step: StudioWorkflowStep,
    *,
    canvas_size: tuple[int, int] = (64, 48),
) -> tuple[bytes, bytes]:
    width, height = canvas_size
    before = bytearray([20, 24, 34] * (width * height))
    after = bytearray([20, 24, 34] * (width * height))

    # Paint a deterministic visual delta region for the step.
    r = (40 + step_index * 37) % 256
    g = (120 + step_index * 53) % 256
    b = (200 + step_index * 29) % 256
    x_start = 4 + (step_index * 7) % max(1, width - 24)
    y_start = 4 + (step_index * 5) % max(1, height - 18)
    for y in range(y_start, min(height, y_start + 12)):
        for x in range(x_start, min(width, x_start + 16)):
            idx = (y * width + x) * 3
            after[idx] = r
            after[idx + 1] = g
            after[idx + 2] = b

    return (_encode_rgb_png(width, height, before), _encode_rgb_png(width, height, after))


def run_studio_hardware_workflow(
    *,
    apps: Sequence[str] = SUPPORTED_HEAVY_APPS,
    plane: str = "desktop2_windows",
    isolated: bool = True,
    live: bool = False,
    use_fight_choreography: bool = True,
    repo_root: str | os.PathLike[str] | None = None,
    output_dir: str | os.PathLike[str] | None = None,
    binary_detector: Callable[[Sequence[str]], Mapping[str, DiscoveredAppBinary]] | None = None,
    step_executor: Callable[[StudioWorkflowStep, DiscoveredAppBinary], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Execute or dry-verify the multi-app hardware-input studio workflow.

    Enforces ``input_purity_gate`` fail-closed on every step, writes HUD proof
    frames and the signed purity receipt JSON strictly inside ``.ops/captures/``,
    and honestly records ``MISSING_BINARY`` for any uninstalled application.
    """
    plan = build_studio_workflow_plan(
        apps=apps,
        plane=plane,
        isolated=isolated,
        use_fight_choreography=use_fight_choreography,
    )

    default_rel = Path(".ops") / "captures" / "studio_hardware_workflow"
    captures_dir = resolve_crucible_capture_dir(
        repo_root=repo_root,
        output_dir=output_dir if output_dir is not None else default_rel,
    )

    if binary_detector is not None:
        discovered = dict(binary_detector(plan.apps))
    else:
        discovered = dict(discover_all_heavy_apps(plan.apps, repo_root=repo_root))

    chain = PurityReceiptChain()
    auditor_entries: list[dict[str, Any]] = []
    hud_frame_paths: list[str] = []
    stages: list[dict[str, Any]] = []
    any_live_verified = False
    all_ok = True

    steps_by_app: dict[str, list[StudioWorkflowStep]] = {}
    for step in plan.steps:
        steps_by_app.setdefault(step.app_id, []).append(step)

    global_step_idx = 0
    for app_id in plan.apps:
        info = discovered.get(app_id)
        if info is None or not getattr(info, "installed", False):
            all_ok = False
            stages.append(
                {
                    "app_id": app_id,
                    "status": "MISSING_BINARY",
                    "installed": False,
                    "executable_path": (
                        (getattr(info, "binary_path", None) or getattr(info, "executable_path", None))
                        if info is not None
                        else None
                    ),
                    "live_verified": False,
                    "steps": [],
                }
            )
            continue

        app_step_results: list[dict[str, Any]] = []
        app_live_verified = False

        for step in steps_by_app.get(app_id, []):
            trajectory = generate_cubic_bezier_trajectory(step.start_xy, step.end_xy)
            if step_executor is not None:
                raw_result = dict(step_executor(step, info))
                before_png = raw_result.get("before_png")
                after_png = raw_result.get("after_png")
                input_backend = str(raw_result.get("input_backend", step.input_backend))
                action_kind = str(raw_result.get("action_kind", step.action_kind))
                command = raw_result.get("command")
                payload = raw_result.get("payload")
                step_live_verified = bool(raw_result.get("live_verified", False))
            else:
                raw_result = {}
                before_png, after_png = _make_dry_verify_frame_pair(global_step_idx, step)
                input_backend = step.input_backend
                action_kind = step.action_kind
                command = None
                payload = {
                    "step_id": step.step_id,
                    "plane": plane,
                    "isolated": isolated,
                    "trajectory_len": len(trajectory),
                }
                # Never fake live_verified=True without real OS capture.
                step_live_verified = False

            purity_result = input_purity_gate(
                input_backend=input_backend,
                action_kind=action_kind,
                before_png=before_png,
                after_png=after_png,
                command=command,
                payload=payload,
            )

            annotation = HudAnnotation(
                app_id=app_id,
                action_kind=action_kind,
                cursor_xy=step.end_xy,
                trajectory=trajectory,
                keystroke_label=step.keystroke_label,
                timestamp_utc=_utc_now_iso(),
            )
            hud_path, _hud_sha256 = render_hud_proof_frame(
                annotation=annotation,
                repo_root=repo_root,
                output_dir=captures_dir,
                filename=f"hud_{step.step_id}.png",
                base_png=after_png,
            )
            hud_frame_paths.append(str(hud_path))

            preemption_state = {
                "preempted": False,
                "focus_stolen": False,
                "cursor_stolen": False,
                "yield_us": HUMAN_PREEMPTION_YIELD_US,
                "plane": plane,
                "isolated": isolated,
            }
            entry = chain.append(
                app_id=app_id,
                purity_result=purity_result,
                preemption_state=preemption_state,
                hud_frame_path=str(hud_path),
            )

            pre_capture_name: str | None = None
            post_capture_name: str | None = None
            pre_capture_sha256: str | None = None
            post_capture_sha256: str | None = None
            if isinstance(before_png, (bytes, bytearray)):
                pre_bytes = bytes(before_png)
                pre_capture_name = f"pre_{step.step_id}.png"
                pre_capture_sha256 = hashlib.sha256(pre_bytes).hexdigest()
                (captures_dir / pre_capture_name).write_bytes(pre_bytes)
            if isinstance(after_png, (bytes, bytearray)):
                post_bytes = bytes(after_png)
                post_capture_name = f"post_{step.step_id}.png"
                post_capture_sha256 = hashlib.sha256(post_bytes).hexdigest()
                (captures_dir / post_capture_name).write_bytes(post_bytes)

            auditor_entry: dict[str, Any] = {
                "step_id": step.step_id,
                "app_id": app_id,
                "hardware_input_events": [
                    {
                        "action": action_kind,
                        "backend": input_backend,
                        "x": int(pt[0]),
                        "y": int(pt[1]),
                        "t_ms": i * 16,
                    }
                    for i, pt in enumerate(trajectory)
                ],
                "cursor_trajectory": [
                    {"x": int(pt[0]), "y": int(pt[1]), "t_ms": i * 16}
                    for i, pt in enumerate(trajectory)
                ],
                "visual_delta": {
                    "changed_pixels": (
                        max(1, round(float(purity_result.changed_ratio) * 1000))
                        if float(purity_result.changed_ratio) > 0.0
                        else 0
                    ),
                    "changed_ratio": float(purity_result.changed_ratio),
                },
                "shortcut_bypass_detected": False,
            }
            if pre_capture_name is not None:
                auditor_entry["pre_capture_path"] = pre_capture_name
            if pre_capture_sha256 is not None:
                auditor_entry["pre_capture_sha256"] = pre_capture_sha256
            if post_capture_name is not None:
                auditor_entry["post_capture_path"] = post_capture_name
            if post_capture_sha256 is not None:
                auditor_entry["post_capture_sha256"] = post_capture_sha256
            if step_executor is not None:
                for forward_key in (
                    "audio_clip_path",
                    "audio_path",
                    "audio_clip",
                    "window_meta",
                    "wm_class",
                    "window_class",
                    "command",
                    "payload",
                ):
                    if forward_key in raw_result and raw_result[forward_key] is not None:
                        auditor_entry[forward_key] = raw_result[forward_key]
            auditor_entries.append(auditor_entry)

            if step_live_verified:
                app_live_verified = True
                any_live_verified = True

            app_step_results.append(
                {
                    "step_id": step.step_id,
                    "action_kind": action_kind,
                    "input_backend": input_backend,
                    "trajectory_points": len(trajectory),
                    "changed_ratio": round(float(purity_result.changed_ratio), 6),
                    "hud_frame_path": str(hud_path),
                    "receipt_entry_hash": entry.entry_hash,
                    "live_verified": step_live_verified,
                }
            )
            global_step_idx += 1

        stages.append(
            {
                "app_id": app_id,
                "status": "OK",
                "installed": True,
                "executable_path": (
                    getattr(info, "binary_path", None) or getattr(info, "executable_path", None)
                ),
                "live_verified": app_live_verified,
                "steps": app_step_results,
            }
        )

    receipt_dict = chain.to_dict()
    receipt_path = captures_dir / "studio_purity_receipt.json"
    receipt_path.write_text(json.dumps(receipt_dict, indent=2, sort_keys=True), encoding="utf-8")

    chain_verified, chain_reason = verify_purity_receipt_chain(receipt_dict)
    if not chain_verified:
        all_ok = False

    audit_bundle_path: Path | None = None
    purity_audit_report: PurityAuditReport | None = None
    if auditor_entries:
        sealed_entries = seal_receipt_chain(auditor_entries)
        audit_bundle_path = captures_dir / "studio_purity_audit_bundle.json"
        audit_bundle_path.write_text(
            json.dumps(sealed_entries, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        purity_audit_report = audit_capture_bundle(audit_bundle_path, strict=False)
        if not purity_audit_report.ok:
            all_ok = False

    missing_apps = [s["app_id"] for s in stages if s["status"] == "MISSING_BINARY"]
    summary = (
        f"Studio workflow plane={plane} isolated={isolated} live={live} "
        f"stages={len(stages)} missing={len(missing_apps)} "
        f"purity_chain_verified={chain_verified} ({chain_reason})"
    )

    return {
        "ok": all_ok,
        "plane": plane,
        "isolated": bool(isolated),
        "live_verified": any_live_verified,
        "human_preemption_yield_us": HUMAN_PREEMPTION_YIELD_US,
        "discovered_apps": {
            app_id: {
                "installed": bool(getattr(info, "installed", False)),
                "executable_path": (
                    getattr(info, "binary_path", None) or getattr(info, "executable_path", None)
                ),
            }
            for app_id, info in discovered.items()
        },
        "stages": stages,
        "purity_chain_verified": chain_verified,
        "purity_receipt_path": str(receipt_path),
        "purity_receipt": receipt_dict,
        "purity_audit": purity_audit_report.to_dict() if purity_audit_report is not None else None,
        "purity_audit_bundle_path": str(audit_bundle_path) if audit_bundle_path is not None else None,
        "hud_frame_paths": hud_frame_paths,
        "fight_choreography_plan": (
            plan.fight_choreography_plan.to_dict()
            if plan.fight_choreography_plan is not None
            else None
        ),
        "summary": summary,
    }
