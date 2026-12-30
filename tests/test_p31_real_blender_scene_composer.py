"""Behavioral tests for real_blender_scene_composer and its driver integration.

Verifies:
1. Multi-step scene plan generation across all 5 SCENE_PHASES, backend
   validation, geometry/transform/keyframe/render shortcuts, and smooth
   non-teleporting mouse drags.
2. Fail-closed Canon Law 1, Anti-Tkinter WM_CLASS, and Hard Privacy Rail gates.
3. End-to-end integration through real_blender_chromium_driver.
4. Honest provenance and hosted-Jev receipt schema (offline fallback and
   injected JevVisualEffectVerifier).
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID
from fractalpus.ghost_hands.input_purity_gate import InputPurityViolation
from fractalpus.ghost_hands.jev_verifier import (
    JevVisualEffectVerifier,
    VisualVerificationReceipt,
)
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError
from fractalpus.ghost_hands.real_blender_chromium_driver import (
    AntiTkinterViolationError,
    build_blender_workflow_steps,
    enforce_canon_law_1,
    plan_real_blender_chromium_run,
    run_real_blender_chromium_driver,
)
from fractalpus.ghost_hands.real_blender_scene_composer import (
    SCENE_COMPOSER_SCHEMA_VERSION,
    SCENE_PHASES,
    BlenderScenePlan,
    ScenePhaseSpec,
    build_smooth_mouse_drag,
    compose_blender_scene_phases,
    compose_blender_scene_plan,
    compose_blender_scene_steps,
    run_real_blender_scene_composer,
    verify_scene_phase_with_jev,
)

EXPECTED_PHASES = (
    "viewport_init",
    "geometry_build",
    "lighting_and_pose",
    "keyframe_animation",
    "shading_and_render",
)


class _StubJevVerifier:
    """Minimal injectable verifier returning a real VisualVerificationReceipt."""

    def __init__(self, *, verified: bool = True) -> None:
        self.calls: list[dict[str, Any]] = []
        self._verified = verified

    def verify_effect(
        self,
        state: Any,
        expected_effect: str,
        **kwargs: Any,
    ) -> VisualVerificationReceipt:
        self.calls.append(
            {"state": state, "expected_effect": expected_effect, "kwargs": kwargs}
        )
        return VisualVerificationReceipt(
            verified=self._verified,
            state="verified" if self._verified else "rejected",
            status="ok",
            model_id=HOSTED_JEV_MODEL_ID,
            execution_kind="hosted_jev",
            hosted_jev_available=True,
            confidence=0.95 if self._verified else 0.15,
        )


def _step_keys(steps: list[dict[str, Any]]) -> list[str]:
    keys: list[str] = []
    for step in steps:
        if step.get("action") == "key_press" and step.get("key"):
            keys.append(str(step["key"]))
        elif step.get("action") == "key_type" and step.get("text"):
            keys.append(str(step["text"]))
    return keys


# ---------------------------------------------------------------------------
# 1. Multi-step scene plan generation
# ---------------------------------------------------------------------------


def test_scene_phases_all_five_present_and_non_empty() -> None:
    assert tuple(SCENE_PHASES) == EXPECTED_PHASES

    phases = compose_blender_scene_phases(
        render_engine="CYCLES",
        frames=1,
        backend="xdotool_xtest",
        scene_name="battle_arena_hero",
    )
    assert len(phases) == len(EXPECTED_PHASES)
    phase_names = tuple(p.phase if isinstance(p, ScenePhaseSpec) else p["phase"] for p in phases)
    assert phase_names == EXPECTED_PHASES

    for phase in phases:
        assert isinstance(phase, ScenePhaseSpec)
        assert len(phase.steps) > 0, f"Phase {phase.phase} must emit at least one step"


@pytest.mark.parametrize("backend", ["xdotool_xtest", "uinput"])
def test_composer_supports_valid_hardware_backends(backend: str) -> None:
    steps = compose_blender_scene_steps(
        render_engine="CYCLES",
        frames=1,
        backend=backend,
        scene_name="battle_arena_hero",
    )
    assert len(steps) > 10
    assert all(step.get("backend") == backend for step in steps)


@pytest.mark.parametrize("bad_backend", ["pyautogui", "cdp", "bpy", "wm_settext", ""])
def test_composer_rejects_invalid_backends(bad_backend: str) -> None:
    with pytest.raises((ValueError, InputPurityViolation)):
        compose_blender_scene_steps(backend=bad_backend)


def test_composer_emits_geometry_transforms_keyframes_and_single_frame_render() -> None:
    steps = compose_blender_scene_steps(
        render_engine="CYCLES",
        frames=1,
        backend="xdotool_xtest",
    )
    keys = _step_keys(steps)

    assert "Shift+a" in keys
    assert any(k == "g" for k in keys)
    assert any(k == "s" for k in keys)
    assert any(k == "r" for k in keys)
    assert any(k == "i" for k in keys)
    assert "F12" in keys
    assert "Control_L+F12" not in keys


def test_composer_emits_animation_render_shortcut_for_multi_frame() -> None:
    steps = compose_blender_scene_steps(
        render_engine="CYCLES",
        frames=24,
        backend="xdotool_xtest",
    )
    keys = _step_keys(steps)

    assert "Control_L+F12" in keys


def test_shading_and_render_dismisses_z_pie_menu_with_solid_or_material_preview() -> None:
    phases = compose_blender_scene_phases(
        render_engine="CYCLES",
        frames=1,
        backend="xdotool_xtest",
    )
    shading_phase = next(p for p in phases if p.phase == "shading_and_render")
    key_steps = [
        str(s["key"])
        for s in shading_phase.steps
        if s.get("action") == "key_press" and s.get("key")
    ]
    assert "z" in key_steps
    z_idx = key_steps.index("z")
    assert z_idx + 1 < len(key_steps)
    assert key_steps[z_idx + 1] in {"6", "2"}, (
        f"Expected Solid ('6') or Material Preview ('2') immediately after 'z' to dismiss "
        f"the Z Shading pie menu, got {key_steps}"
    )


def test_smooth_mouse_drag_emits_intermediate_waypoints_before_drag() -> None:
    from_x, from_y = 200, 300
    to_x, to_y = 600, 500
    steps = build_smooth_mouse_drag(
        from_x,
        from_y,
        to_x,
        to_y,
        button="middle",
        backend="xdotool_xtest",
        segments=4,
        description="Smooth orbit drag",
    )

    actions = [s["action"] for s in steps]
    assert "mouse_drag" in actions
    drag_idx = actions.index("mouse_drag")
    pre_drag_moves = [s for s in steps[:drag_idx] if s["action"] == "mouse_move"]

    # Intermediate waypoints strictly between start and end coordinates
    intermediate = [
        s
        for s in pre_drag_moves
        if (from_x < int(s["x"]) < to_x) and (from_y < int(s["y"]) < to_y)
    ]
    assert len(intermediate) >= 2, (
        f"Expected at least 2 strictly intermediate mouse_move waypoints before drag, got {pre_drag_moves}"
    )


# ---------------------------------------------------------------------------
# 2. Fail-closed Canon Law 1 & Hard Privacy Rail gates
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "forbidden_payload",
    [
        "bpy",
        "import bpy",
        "blender --background scene.blend",
        "blender -b scene.blend",
        "blender --python render.py",
        "WM_SETTEXT",
    ],
)
def test_enforce_canon_law_1_rejects_banned_shortcuts(forbidden_payload: str) -> None:
    with pytest.raises(InputPurityViolation):
        enforce_canon_law_1([forbidden_payload])


def test_run_composer_rejects_tkinter_wm_class(tmp_path: Path) -> None:
    with pytest.raises(AntiTkinterViolationError):
        run_real_blender_scene_composer(
            output_dir=tmp_path / "tk_rejected",
            live=False,
            wm_classes=["Tk"],
        )


def test_compose_plan_rejects_tracked_repo_output_dir() -> None:
    repo_root = Path.cwd()
    bad_dir = repo_root / "fractalpus" / "bad_out"
    with pytest.raises(PrivatePathViolationError):
        compose_blender_scene_plan(
            output_dir=bad_dir,
            repo_root=repo_root,
        )


# ---------------------------------------------------------------------------
# 3. Integration through real_blender_chromium_driver
# ---------------------------------------------------------------------------


def test_driver_build_blender_workflow_steps_uses_multi_step_composer() -> None:
    steps = build_blender_workflow_steps(
        render_engine="CYCLES",
        frames=1,
        backend="xdotool_xtest",
    )
    assert len(steps) > 10
    keys = _step_keys(steps)
    assert "Shift+a" in keys
    assert "F12" in keys
    assert "Alt+s" in keys


def test_driver_plan_includes_scene_composer_metadata_and_all_phases(tmp_path: Path) -> None:
    plan = plan_real_blender_chromium_run(output_dir=tmp_path / "plan")
    assert "scene_composer" in plan
    sc = plan["scene_composer"]
    assert sc["jev_model_id"] == HOSTED_JEV_MODEL_ID
    phase_names = tuple(
        p["phase"] if isinstance(p, dict) else p.phase for p in sc["phases"]
    )
    assert phase_names == EXPECTED_PHASES


def test_driver_run_invokes_injected_runner_and_verifies_chain(tmp_path: Path) -> None:
    recorded: list[list[str]] = []

    def recorded_runner(
        argv: list[str],
        step: Any,
    ) -> subprocess.CompletedProcess[str]:
        recorded.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    receipt = run_real_blender_chromium_driver(
        output_dir=tmp_path / "run",
        live=False,
        runner=recorded_runner,
    )

    assert len(recorded) > 0
    assert any(cmd and cmd[0] == "xdotool" for cmd in recorded)
    assert receipt["chain_verified"] is True
    assert receipt["verification_level"] == "unit_verified"


# ---------------------------------------------------------------------------
# 4. Honest provenance & hosted-Jev receipt schema
# ---------------------------------------------------------------------------


def test_plan_and_receipt_use_canonical_hosted_jev_model_id(tmp_path: Path) -> None:
    plan = compose_blender_scene_plan(output_dir=tmp_path / "plan_out")
    assert isinstance(plan, BlenderScenePlan)
    assert plan.to_dict()["schema_version"] == SCENE_COMPOSER_SCHEMA_VERSION
    assert plan.jev_model_id == HOSTED_JEV_MODEL_ID

    receipt = run_real_blender_scene_composer(
        output_dir=tmp_path / "run_out",
        live=False,
        jev_verifier=None,
    )
    assert receipt["jev_model_id"] == HOSTED_JEV_MODEL_ID


def test_verify_scene_phase_offline_fallback_is_honest() -> None:
    phases = compose_blender_scene_phases()
    result = verify_scene_phase_with_jev(
        phases[0],
        jev_verifier=None,
        mode="plan",
    )
    assert result["verification_status"] == "unit_local"
    assert result["verified"] is False
    assert result["hosted_jev_available"] is False


def test_run_composer_with_injected_jev_verifier_produces_per_phase_receipts(
    tmp_path: Path,
) -> None:
    stub_verifier = _StubJevVerifier(verified=True)
    receipt = run_real_blender_scene_composer(
        output_dir=tmp_path / "jev_verified_run",
        live=False,
        jev_verifier=stub_verifier,  # type: ignore[arg-type]
    )

    phase_receipts = receipt["phase_jev_receipts"]
    assert len(phase_receipts) == len(EXPECTED_PHASES)
    assert len(stub_verifier.calls) == len(EXPECTED_PHASES)
    for pr in phase_receipts:
        assert pr["verified"] is True
        assert pr["hosted_jev_available"] is True
        assert pr["jev_model_id"] == HOSTED_JEV_MODEL_ID or pr.get("model") == HOSTED_JEV_MODEL_ID


def test_verify_scene_phase_with_real_jev_verifier_ask_pack_fn() -> None:
    """Verify integration with a real JevVisualEffectVerifier using an injected ask_pack_fn."""

    def _fake_ask_pack(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "answers": {
                "effect_occurred": 0.96,
                "effect_choice": "effect_confirmed",
                "effect_choice_rev": "effect_confirmed",
                "effect_score": {
                    "score": 0.95,
                    "score_mad_confidence": 0.85,
                },
            }
        }

    verifier = JevVisualEffectVerifier(
        model=HOSTED_JEV_MODEL_ID,
        ask_pack_fn=_fake_ask_pack,
    )
    phases = compose_blender_scene_phases()
    result = verify_scene_phase_with_jev(
        phases[0],
        jev_verifier=verifier,
        mode="plan",
    )
    assert result["verified"] is True
    assert result["hosted_jev_available"] is True


def test_live_driver_executes_scene_composer_steps_and_x11grab_without_bpy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fractalpus.ghost_hands import real_blender_chromium_driver as drv

    out_dir = tmp_path / "live_composer_proof"
    executed: list[list[str]] = []

    monkeypatch.setattr(drv.shutil, "which", lambda _name: "docker")
    monkeypatch.setattr(drv, "get_host_cursor_pos", lambda: (320, 240))

    def fake_run(
        argv: list[str],
        *,
        env: dict[str, str] | None = None,
        timeout_s: float = 30.0,
    ) -> subprocess.CompletedProcess[str]:
        executed.append(list(argv))
        joined = " ".join(argv)
        if "WM_CLASS" in joined:
            if "fractalpus-real-browser-" in joined:
                return subprocess.CompletedProcess(
                    argv, 0, stdout='WM_CLASS(STRING) = "chromium", "Chromium"\n', stderr=""
                )
            return subprocess.CompletedProcess(
                argv, 0, stdout='WM_CLASS(STRING) = "Blender", "Blender"\n', stderr=""
            )
        if "ffmpeg" in argv and "x11grab" in argv:
            (out_dir / Path(argv[-1]).name).write_bytes(b"\x89PNG\r\n\x1a\nFRAME")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(drv, "_run_subprocess_checked", fake_run)

    receipt = run_real_blender_chromium_driver(output_dir=out_dir, live=True)
    assert receipt["verification_level"] == "live_verified"
    assert receipt["executed_steps_count"] > 10

    all_joined = "\n".join(" ".join(cmd) for cmd in executed)
    assert "bpy" not in all_joined
    assert "--background" not in all_joined
    assert "Shift+a" in all_joined
    assert "/workspace/out/blender_before.png" in all_joined
    assert "/workspace/out/blender_after.png" in all_joined
    assert "/workspace/out/blender_final.png" in all_joined
