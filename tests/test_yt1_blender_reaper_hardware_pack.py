"""Tests for YT-1 (#7659): 4-Gear Blender/REAPER Hardware Pack."""

from __future__ import annotations

from pathlib import Path

import pytest

from fractalpus.ghost_hands.blender_reaper_hardware_pack import (
    ALLOWED_HARDWARE_ACTIONS,
    FORBIDDEN_STUDIO_BYPASSES,
    StudioStep,
    StudioWorkflowPack,
    build_blender_staging_pack,
    build_reaper_scoring_pack,
    run_studio_hardware_pack,
    validate_studio_step_purity,
)
from fractalpus.ghost_hands.closed_loop_agent import (
    CLOSED_LOOP_HARD_WALLS,
    CanonLawViolationError,
    ClosedLoopAgent,
    ObservationFrame,
    decode_png_rgb,
    encode_png_rgb,
)


def _solid_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    return encode_png_rgb(width, height, bytes(rgb) * (width * height))


class TestCanonLaw1Purity:
    @pytest.mark.parametrize("action_type", sorted(ALLOWED_HARDWARE_ACTIONS))
    def test_allowed_hardware_actions_pass(self, action_type: str) -> None:
        step = StudioStep(
            step_id="s-ok",
            app="dcc_3d",
            action_type=action_type,
            intent="Perform genuine hardware input",
        )
        validate_studio_step_purity(step)

    @pytest.mark.parametrize("bypass", FORBIDDEN_STUDIO_BYPASSES)
    def test_forbidden_bypasses_rejected(self, bypass: str) -> None:
        step = StudioStep(
            step_id="s-bad",
            app="daw_audio",
            action_type="mouse_click",
            intent="Attempt software shortcut",
            command=bypass,
        )
        with pytest.raises(CanonLawViolationError):
            validate_studio_step_purity(step)

    def test_non_hardware_action_type_rejected(self) -> None:
        step = StudioStep(
            step_id="s-nonhw",
            app="dcc_3d",
            action_type="execute_python_script",
            intent="Run script directly",
        )
        with pytest.raises(CanonLawViolationError):
            validate_studio_step_purity(step)

    def test_unsupported_app_rejected(self) -> None:
        step = StudioStep(
            step_id="s-app",
            app="unknown_app",
            action_type="mouse_click",
            intent="Click viewport",
        )
        with pytest.raises(CanonLawViolationError):
            validate_studio_step_purity(step)


class TestHardWallsAndPrivacy:
    @pytest.mark.parametrize("wall", CLOSED_LOOP_HARD_WALLS)
    def test_hard_wall_pauses_immediately(self, wall: str) -> None:
        step = StudioStep(
            step_id="s-wall",
            app="dcc_3d",
            action_type="mouse_click",
            intent="Click dialog",
            wall_signals=(wall,),
        )
        pack = StudioWorkflowPack(
            pack_id="wall-pack",
            app="dcc_3d",
            title="Wall Test",
            steps=(step,),
        )
        dispatched = False

        def _exec(_s: StudioStep, _o: ObservationFrame) -> dict[str, object]:
            nonlocal dispatched
            dispatched = True
            return {"ok": True, "hardware_write": True}

        res = run_studio_hardware_pack(
            pack,
            executor=_exec,
            observer=lambda: ObservationFrame(window_title="Blender"),
        )
        assert not res.success
        assert res.paused
        assert res.wall_triggered == wall
        assert not dispatched
        assert res.execution_kind == "local_zero_cost"
        assert res.total_cost_usd == 0.0

    def test_secret_deliverable_path_paused(self) -> None:
        pack = build_blender_staging_pack(
            "demo",
            output_path="secrets/.ssh/id_rsa",
        )
        res = run_studio_hardware_pack(
            pack,
            executor=lambda _s, _o: {"ok": True, "hardware_write": True},
            observer=lambda: ObservationFrame(window_title="Blender"),
        )
        assert not res.success
        assert res.paused
        assert res.wall_triggered == "secret_keystore_or_private_key_access"


class TestFourGearExecution:
    def test_s0_to_s1_to_s2_to_s25_with_redaction_and_delta(self, tmp_path: Path) -> None:
        before_png = _solid_png(16, 16, (255, 255, 255))
        after_png = _solid_png(16, 16, (30, 120, 220))
        frames = iter(
            [
                ObservationFrame(window_title="Blender 4.2", frame_png=before_png),
                ObservationFrame(window_title="Blender 4.2", frame_png=after_png),
            ]
        )
        artifact = tmp_path / "scene.blend"
        seen_redacted: list[bytes] = []
        planner_called = False

        def _vision(_step: StudioStep, png_bytes: bytes) -> dict[str, object]:
            seen_redacted.append(png_bytes)
            return {"ok": False, "escalate_to_s2": True, "cost_usd": 0.0005, "reason": "ambiguous_ui"}

        def _planner(_step: StudioStep, _ctx: object) -> dict[str, object]:
            nonlocal planner_called
            planner_called = True
            return {"ok": True, "cost_usd": 0.0021, "reason": "recovered_sequence"}

        def _exec(_step: StudioStep, _obs: ObservationFrame) -> dict[str, object]:
            artifact.write_bytes(b"blend-payload")
            return {"ok": True, "hardware_write": True}

        step = StudioStep(
            step_id="s-4gear",
            app="dcc_3d",
            action_type="mouse_click",
            intent="Confirm viewport staging",
            expected_window_substring="blender",
            expected_artifact_path=str(artifact),
            sensitive_regions=((0, 0, 4, 4),),
        )
        pack = StudioWorkflowPack(
            pack_id="p-4gear",
            app="dcc_3d",
            title="4-Gear Demo",
            steps=(step,),
            deliverable_path=str(artifact),
        )
        res = run_studio_hardware_pack(
            pack,
            executor=_exec,
            observer=lambda: next(frames),
            vision_hook=_vision,
            planner_hook=_planner,
        )

        assert res.success
        assert not res.paused
        assert planner_called
        assert res.execution_kind == "hosted_api"
        assert res.total_cost_usd == pytest.approx(0.0026)

        step_res = res.step_results[0]
        assert step_res.pixel_delta_ratio == pytest.approx(1.0)
        assert step_res.artifact_verified
        assert step_res.redacted_region_count == 1
        assert [g.gear for g in step_res.gears] == ["S0", "S1", "S2", "S2.5"]
        assert step_res.gears[0].execution_kind == "local_zero_cost"
        assert step_res.gears[1].execution_kind == "hosted_api"
        assert step_res.gears[2].execution_kind == "hosted_api"
        assert step_res.gears[3].execution_kind == "local_zero_cost"

        # Verify sensitive region (0, 0) was redacted to #000000 before vision hook.
        assert len(seen_redacted) == 1
        _w, _h, rgb = decode_png_rgb(seen_redacted[0])
        assert rgb[:3] == b"\x00\x00\x00"

    def test_fails_closed_on_blank_delta(self) -> None:
        same_png = _solid_png(8, 8, (10, 10, 10))
        step = StudioStep(
            step_id="s-blank",
            app="daw_audio",
            action_type="key_combo",
            intent="Insert track",
            text="Ctrl+T",
            expected_window_substring="daw_audio",
        )
        pack = StudioWorkflowPack(
            pack_id="p-blank",
            app="daw_audio",
            title="Blank Delta",
            steps=(step,),
        )
        res = run_studio_hardware_pack(
            pack,
            executor=lambda _s, _o: {"ok": True, "hardware_write": True},
            observer=lambda: ObservationFrame(window_title="DAW_AUDIO", frame_png=same_png),
        )
        assert not res.success
        assert not res.paused
        assert res.reason == "unverified_blank_delta"
        assert res.step_results[0].pixel_delta_ratio == 0.0

    def test_closed_loop_agent_delegation_and_builders(self) -> None:
        blender_pack = build_blender_staging_pack("hero")
        reaper_pack = build_reaper_scoring_pack("theme")
        assert blender_pack.app == "dcc_3d"
        assert reaper_pack.app == "daw_audio"
        for step in blender_pack.steps + reaper_pack.steps:
            validate_studio_step_purity(step)

        before_png = _solid_png(8, 8, (0, 0, 0))
        after_png = _solid_png(8, 8, (255, 255, 255))
        toggle = {"n": 0}

        def _obs() -> ObservationFrame:
            toggle["n"] += 1
            png = before_png if toggle["n"] % 2 == 1 else after_png
            return ObservationFrame(window_title="DAW_AUDIO v7", frame_png=png)

        agent = ClosedLoopAgent(observer=_obs)
        res = agent.run_studio_hardware_pack(
            reaper_pack,
            executor=lambda _s, _o: {"ok": True, "hardware_write": True},
        )
        assert res.success
        assert len(res.step_results) == len(reaper_pack.steps)
        assert res.execution_kind == "local_zero_cost"
        assert res.total_cost_usd == 0.0
