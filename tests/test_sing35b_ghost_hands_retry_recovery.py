"""Unmocked behavioral tests for SING-35B (#9885): Ghost Hands retry escalation & recovery.

Uses real PNG frames (encode_png_rgb / encode_png), real pixel-delta computation,
and real filesystem atomic checkpoints under tmp_path. Zero mock tautologies.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands.action_retry_recovery import (
    CANON_LAW_FORBIDDEN_BYPASSES,
    CHECKPOINT_SCHEMA_VERSION,
    CLOSED_LOOP_HARD_WALLS,
    SessionCheckpointV1,
    assert_hardware_only_action,
    detect_interruption,
    execute_with_retry_escalation,
    load_session_checkpoint,
    recover_transient_interruption,
    resume_step_index,
    save_session_checkpoint,
    should_escalate_zero_delta,
)
from fractalpus.ghost_hands.closed_loop_agent import (
    CanonLawViolationError,
    ClosedLoopAgent,
    InputActionSpec,
    ObservationFrame,
    compute_pixel_delta_ratio,
    encode_png_rgb,
)
from fractalpus.ghost_hands.perception import (
    detect_focus_loss_signal,
    encode_png,
    is_zero_pixel_delta,
)


def _solid_rgb_png(
    width: int = 16,
    height: int = 16,
    rgb: tuple[int, int, int] = (20, 30, 40),
) -> bytes:
    return encode_png_rgb(width, height, bytes(rgb) * (width * height))


def _solid_rgba_png(
    width: int = 16,
    height: int = 16,
    rgba: tuple[int, int, int, int] = (20, 30, 40, 255),
) -> bytes:
    return encode_png(width, height, bytes(rgba) * (width * height), channels=4)


def _button_obs(
    png: bytes,
    *,
    hwnd: int = 1001,
    title: str = "Studio Workspace",
    label: str = "Export",
    uia_snapshot: dict[str, Any] | None = None,
) -> ObservationFrame:
    return ObservationFrame(
        hwnd=hwnd,
        window_title=title,
        window_origin_px=(50, 60),
        frame_png=png,
        uia_snapshot=dict(uia_snapshot or {}),
        uia_elements=(
            {
                "name": label,
                "role": "button",
                "bbox_px": (2, 2, 6, 6),
            },
        ),
    )


def test_zero_delta_escalates_deterministically_gear0_to_gear1_to_gear2() -> None:
    idle_png = _solid_rgb_png(rgb=(10, 10, 10))
    changed_png = _solid_rgb_png(rgb=(240, 120, 30))
    real_ratio = compute_pixel_delta_ratio(idle_png, changed_png)
    assert real_ratio == pytest.approx(1.0)
    assert should_escalate_zero_delta(0.0) is True
    assert should_escalate_zero_delta(real_ratio, threshold=0.1) is False

    seen_gears: list[str] = []

    def execute_gear(
        gear: str,
        _action: InputActionSpec,
        _obs: ObservationFrame,
    ) -> dict[str, Any]:
        seen_gears.append(gear)
        if gear == "gear_0":
            return {
                "execution_kind": "local_zero_cost",
                "pixel_delta_ratio": compute_pixel_delta_ratio(idle_png, idle_png),
                "grounding_source": "uia",
                "cost_usd": 0.0,
                "dispatched": True,
            }
        if gear == "gear_1":
            return {
                "execution_kind": "hosted_api",
                "pixel_delta_ratio": compute_pixel_delta_ratio(idle_png, idle_png),
                "grounding_source": "jev_vision",
                "cost_usd": 0.0004,
                "dispatched": True,
            }
        return {
            "execution_kind": "hosted_api",
            "pixel_delta_ratio": compute_pixel_delta_ratio(idle_png, changed_png),
            "grounding_source": "vlm_planner",
            "cost_usd": 0.0025,
            "dispatched": True,
        }

    res = execute_with_retry_escalation(
        InputActionSpec(intent="Click Export", action_type="mouse_click"),
        observation=_button_obs(idle_png),
        execute_gear=execute_gear,
    )

    assert seen_gears == ["gear_0", "gear_1", "gear_2"]
    assert res.success is True
    assert res.paused is False
    assert res.gear_used == "gear_2"
    assert res.escalated_from == "gear_1"
    assert res.execution_kind == "hosted_api"
    assert res.pixel_delta_ratio == pytest.approx(1.0)
    assert len(res.attempts) == 3

    a0, a1, a2 = res.attempts
    assert a0.gear_used == "gear_0"
    assert a0.execution_kind == "local_zero_cost"
    assert a0.escalated_from is None
    assert a0.delta_verified is False

    assert a1.gear_used == "gear_1"
    assert a1.execution_kind == "hosted_api"
    assert a1.escalated_from == "gear_0"
    assert a1.recovery_reason == "zero_delta_from_gear_0"
    assert a1.delta_verified is False

    assert a2.gear_used == "gear_2"
    assert a2.execution_kind == "hosted_api"
    assert a2.escalated_from == "gear_1"
    assert a2.recovery_reason == "zero_delta_from_gear_1"
    assert a2.delta_verified is True


def test_closed_loop_agent_escalates_gear0_gear1_gear2_on_real_zero_delta() -> None:
    png_idle = _solid_rgb_png(rgb=(15, 25, 35))
    png_success = _solid_rgb_png(rgb=(220, 180, 60))
    frames = iter(
        [
            _button_obs(png_idle),  # initial observe (attempt 1 pre)
            _button_obs(png_idle),  # attempt 1 post -> 0.0 delta (gear 0)
            _button_obs(png_idle),  # attempt 2 pre (gear 1)
            _button_obs(png_idle),  # attempt 2 post -> 0.0 delta (gear 1)
            _button_obs(png_idle),  # attempt 3 pre (gear 2)
            _button_obs(png_success),  # attempt 3 post -> 1.0 delta (gear 2)
        ]
    )
    dispatched_sources: list[str] = []

    def actuator(_action: InputActionSpec, target: dict[str, Any]) -> dict[str, Any]:
        dispatched_sources.append(str(target.get("source")))
        return {"ok": True, "driver": "hardware_mouse_click"}

    agent = ClosedLoopAgent(
        observer=lambda: next(frames),
        actuator=actuator,
        max_retries=3,
        jev_vision_fn=lambda _png, _intent, _obs: {"bbox_px": (2, 2, 6, 6), "cost_usd": 0.0004},
        vlm_planner_fn=lambda _png, _intent, _obs: {"bbox_px": (2, 2, 6, 6), "cost_usd": 0.0025},
    )

    res = agent.step(InputActionSpec(intent="Export", action_type="mouse_click"))
    assert res.success is True
    assert res.gear == 2
    assert res.attempts == 3
    assert res.escalated_from == "gear_1"
    assert dispatched_sources == ["uia", "jev_vision", "vlm_planner"]
    assert [r["gear_used"] for r in res.retry_history] == ["gear_0", "gear_1", "gear_2"]
    assert res.retry_history[0]["pixel_delta_ratio"] == pytest.approx(0.0)
    assert res.retry_history[1]["pixel_delta_ratio"] == pytest.approx(0.0)
    assert res.retry_history[2]["pixel_delta_ratio"] == pytest.approx(1.0)
    assert res.retry_history[2]["delta_verified"] is True


def test_transient_popup_recovery_uses_hardware_click_and_resumes_step() -> None:
    popup_png = _solid_rgb_png(rgb=(50, 50, 50))
    clean_png = _solid_rgb_png(rgb=(100, 120, 140))
    done_png = _solid_rgb_png(rgb=(20, 200, 90))

    popup_obs = ObservationFrame(
        hwnd=1001,
        window_title="Update Available",
        window_origin_px=(10, 20),
        frame_png=popup_png,
        uia_snapshot={"is_modal": True, "title": "Update Available"},
        uia_elements=(
            {"name": "Close", "role": "button", "bbox_px": (12, 1, 3, 3)},
        ),
    )
    clean_obs = _button_obs(clean_png, label="Render")
    done_obs = _button_obs(done_png, label="Render")

    frames = iter([popup_obs, clean_obs, done_obs])
    actions_sent: list[InputActionSpec] = []

    def actuator(action: InputActionSpec, _target: dict[str, Any]) -> dict[str, Any]:
        actions_sent.append(action)
        return {"ok": True, "driver": "hardware_mouse_click"}

    agent = ClosedLoopAgent(
        observer=lambda: next(frames),
        actuator=actuator,
        strict_canon_law=True,
    )
    res = agent.step(InputActionSpec(intent="Render", action_type="mouse_click"))
    assert res.success is True
    assert res.popup_recovered is True
    assert len(actions_sent) == 2
    assert "Dismiss popup" in actions_sent[0].intent
    assert actions_sent[1].intent == "Render"


def test_transient_focus_loss_detection_and_hardware_refocus() -> None:
    unfocused_png = _solid_rgb_png(rgb=(30, 30, 30))
    focused_png = _solid_rgb_png(rgb=(120, 180, 220))
    unfocused_obs = _button_obs(
        unfocused_png,
        hwnd=2002,
        title="Other App",
        uia_snapshot={"focus_lost": True},
    )
    focused_obs = _button_obs(
        focused_png,
        hwnd=1001,
        title="Studio Workspace",
        uia_snapshot={"is_focused": True},
    )

    interruption = detect_interruption(
        unfocused_obs,
        expected_hwnd=1001,
        expected_title="Studio Workspace",
    )
    assert interruption.detected is True
    assert interruption.kind == "focus_loss"

    dispatched: list[tuple[InputActionSpec, dict[str, Any]]] = []
    outcome = recover_transient_interruption(
        unfocused_obs,
        actuator=lambda a, t: (dispatched.append((a, t)) or {"ok": True}),
        observer=lambda: focused_obs,
        expected_hwnd=1001,
        expected_title="Studio Workspace",
    )
    assert outcome.recovered is True
    assert outcome.action_dispatched is True
    assert outcome.pixel_delta_ratio == pytest.approx(1.0)
    assert outcome.recovery_action_type == "mouse_click"
    assert len(dispatched) == 1
    assert dispatched[0][1]["source"] == "focus_recovery"


def test_atomic_session_checkpoint_save_load_and_resume(tmp_path: Path) -> None:
    ckpt_path = tmp_path / "session_ckpt.json"
    assert load_session_checkpoint(ckpt_path) is None
    assert resume_step_index(None) == 0

    state = SessionCheckpointV1(
        session_id="sess-sing35b",
        goal="Export scene",
        step_index=1,
        current_gear="gear_1",
        completed_step_receipts=({"step": 0, "success": True},),
        retry_history=({"attempt_index": 1, "gear_used": "gear_0", "delta_verified": False},),
        pending_action={"intent": "Export", "action_type": "mouse_click"},
    )
    saved = save_session_checkpoint(ckpt_path, state)
    assert saved == ckpt_path
    loaded = load_session_checkpoint(ckpt_path)
    assert loaded is not None
    assert loaded.schema_version == CHECKPOINT_SCHEMA_VERSION
    assert loaded.session_id == "sess-sing35b"
    assert loaded.step_index == 1
    assert loaded.current_gear == "gear_1"
    assert resume_step_index(loaded) == 1

    # Corrupt checkpoint fails honestly to None.
    corrupt_path = tmp_path / "corrupt.json"
    corrupt_path.write_text("{not-valid-json", encoding="utf-8")
    assert load_session_checkpoint(corrupt_path) is None

    # End-to-end resume via ClosedLoopAgent.run_steps skips already completed step 0.
    run_ckpt = tmp_path / "run_ckpt.json"
    executed: list[str] = []
    png_a = _solid_rgb_png(rgb=(10, 20, 30))
    png_b = _solid_rgb_png(rgb=(200, 100, 50))
    frame_toggle = {"n": 0}

    def obs_fn() -> ObservationFrame:
        frame_toggle["n"] += 1
        return _button_obs(png_a if frame_toggle["n"] % 2 == 1 else png_b, label="Step")

    def act_fn(action: InputActionSpec, _target: dict[str, Any]) -> dict[str, Any]:
        executed.append(action.intent)
        return {"ok": True, "driver": "hardware_mouse_click"}

    actions = [
        InputActionSpec(intent="Step One", action_type="mouse_click"),
        InputActionSpec(intent="Step Two", action_type="mouse_click"),
        InputActionSpec(intent="Step Three", action_type="mouse_click"),
    ]
    # Seed checkpoint after step 0 completed.
    save_session_checkpoint(
        run_ckpt,
        SessionCheckpointV1(
            session_id="resume-sess",
            goal="Three steps",
            step_index=1,
            current_gear="gear_0",
            completed_step_receipts=({"intent": "Step One", "success": True},),
        ),
    )
    agent = ClosedLoopAgent(
        observer=obs_fn,
        actuator=act_fn,
        checkpoint_path=run_ckpt,
        session_id="resume-sess",
    )
    results = agent.run_steps(actions, goal="Three steps", resume=True)
    assert len(results) == 2
    assert executed == ["Step Two", "Step Three"]
    final_data = json.loads(run_ckpt.read_text(encoding="utf-8"))
    assert final_data["step_index"] == 3
    assert final_data["pending_action"] is None


@pytest.mark.parametrize("bypass", CANON_LAW_FORBIDDEN_BYPASSES)
def test_canon_law_1_fails_closed_on_all_forbidden_bypasses(bypass: str) -> None:
    action = InputActionSpec(intent="Run shortcut", metadata={"driver": bypass})
    with pytest.raises(CanonLawViolationError):
        assert_hardware_only_action(action)

    with pytest.raises(CanonLawViolationError):
        execute_with_retry_escalation(
            action,
            observation=_button_obs(_solid_rgb_png()),
            execute_gear=lambda _g, _a, _o: {"pixel_delta_ratio": 1.0, "verified": True},
        )


@pytest.mark.parametrize("wall", CLOSED_LOOP_HARD_WALLS)
def test_all_five_hard_walls_halt_immediately_even_during_popup_and_retry(wall: str) -> None:
    wall_obs = ObservationFrame(
        hwnd=1001,
        window_title=f"Dialog: {wall}",
        frame_png=_solid_rgb_png(rgb=(40, 40, 40)),
        uia_snapshot={"is_modal": True, "title": wall},
        uia_elements=({"name": "Close", "role": "button", "bbox_px": (1, 1, 4, 4)},),
    )
    act_called = False

    def act(_a: InputActionSpec, _t: dict[str, Any]) -> dict[str, Any]:
        nonlocal act_called
        act_called = True
        return {"ok": True}

    rec = recover_transient_interruption(wall_obs, actuator=act)
    assert rec.recovered is False
    assert rec.blocked_by_hard_wall is True
    assert rec.wall_triggered == wall
    assert act_called is False

    esc = execute_with_retry_escalation(
        InputActionSpec(intent="Proceed"),
        observation=wall_obs,
        execute_gear=lambda _g, _a, _o: {"pixel_delta_ratio": 1.0, "verified": True},
        actuator=act,
    )
    assert esc.success is False
    assert esc.paused is True
    assert esc.wall_triggered == wall
    assert esc.attempts == ()
    assert act_called is False


def test_perception_helpers_real_png_zero_delta_and_focus_loss() -> None:
    before = _solid_rgba_png(rgba=(10, 20, 30, 255))
    same = _solid_rgba_png(rgba=(10, 20, 30, 255))
    after = _solid_rgba_png(rgba=(10, 20, 250, 255))

    is_zero_same, ratio_same = is_zero_pixel_delta(before, same)
    assert is_zero_same is True
    assert ratio_same == pytest.approx(0.0)

    is_zero_after, ratio_after = is_zero_pixel_delta(before, after, min_changed_ratio=0.5)
    assert is_zero_after is False
    assert ratio_after == pytest.approx(1.0)

    lost, reason = detect_focus_loss_signal(
        {"is_focused": True},
        expected_hwnd=10,
        observed_hwnd=20,
    )
    assert lost is True
    assert "hwnd_mismatch" in reason
