"""Behavioral tests for XH-3 Universal Hardware-Input Choreographer (#7396)."""

from __future__ import annotations

import pytest

from fractalpus.ghost_hands import (
    STAGE_B_ISSUE,
    STAGE_B_PAUSED,
    ChoreographyStatus,
    ChoreographyStep,
    HardwareChoreographer,
    HardwareInputKind,
    PerceptualFrame,
    StageBPausedError,
    check_hardware_input_purity,
    compute_perceptual_delta,
)


def test_stage_b_remains_paused() -> None:
    assert STAGE_B_PAUSED is True
    assert STAGE_B_ISSUE == "#5610"

    def observe() -> PerceptualFrame:
        return PerceptualFrame(payload=b"frame-0")

    def dispatch(_step: ChoreographyStep) -> None:
        return None

    with pytest.raises(StageBPausedError):
        HardwareChoreographer(observe, dispatch, stage="stage_b")

    with pytest.raises(StageBPausedError):
        HardwareChoreographer(observe, dispatch, auto_launch_stage_b=True)

    choreographer = HardwareChoreographer(observe, dispatch)
    receipt = choreographer.execute_step(
        ChoreographyStep(step_id="b1", kind=HardwareInputKind.MOUSE_CLICK, stage="stage_b")
    )
    assert receipt.status is ChoreographyStatus.STAGE_B_PAUSED
    assert receipt.attempts == 0


@pytest.mark.parametrize(
    ("command", "expected_rule"),
    [
        ("import bpy; bpy.ops.render.render()", "bpy"),
        ("blender --background scene.blend", "blender_background"),
        ("fluidsynth -ni song.mid", "fluidsynth"),
        ("reaper -renderproject mix.rpp", "reaper_renderproject"),
        ("curl -sSL https://example.com/file", "curl"),
        ("python -c 'import urllib.request'", "urllib"),
        ("cdp Runtime.evaluate('document.title')", "runtime_evaluate"),
        ("SendMessage WM_SETTEXT hello", "wm_settext"),
        ("use osc_bypass driver", "private_osc_rpc_bypass"),
    ],
)
def test_canon_law_1_rejects_banned_shortcuts(command: str, expected_rule: str) -> None:
    dispatched: list[str] = []
    choreographer = HardwareChoreographer(
        observe=lambda: PerceptualFrame(payload=b"frame-0"),
        dispatch=lambda step: dispatched.append(step.step_id),
    )
    step = ChoreographyStep(
        step_id=f"reject-{expected_rule}",
        kind=HardwareInputKind.MOUSE_CLICK,
        command=command,
    )
    receipt = choreographer.execute_step(step)
    assert receipt.status is ChoreographyStatus.REJECTED_BYPASS
    assert expected_rule in receipt.matched_rules
    assert receipt.attempts == 0
    assert dispatched == []


def test_invalid_hardware_kind_rejected() -> None:
    violations = check_hardware_input_purity(kind="dom_eval")
    assert violations == ("invalid_hardware_kind:dom_eval",)


def test_perceptual_delta_verified_after_action() -> None:
    frames = [
        PerceptualFrame(payload=b"initial-screen-pixels-0000"),
        PerceptualFrame(payload=b"updated-screen-pixels-1111"),
    ]
    idx = 0

    def observe() -> PerceptualFrame:
        nonlocal idx
        frame = frames[min(idx, len(frames) - 1)]
        idx += 1
        return frame

    dispatched: list[str] = []
    choreographer = HardwareChoreographer(
        observe=observe,
        dispatch=lambda step: dispatched.append(step.step_id),
    )
    report = choreographer.run(
        [ChoreographyStep(step_id="click-ok", kind=HardwareInputKind.MOUSE_CLICK, max_attempts=2)]
    )
    assert report.ok is True
    assert report.status is ChoreographyStatus.VERIFIED
    assert report.stage_b_paused is True
    assert len(report.receipts) == 1
    assert report.receipts[0].attempts == 1
    assert report.receipts[0].delta is not None
    assert report.receipts[0].delta.passed is True
    assert report.receipts[0].delta.hash_changed is True
    assert dispatched == ["click-ok"]


def test_no_delta_retries_then_aborts_with_receipt() -> None:
    dispatched: list[str] = []
    choreographer = HardwareChoreographer(
        observe=lambda: PerceptualFrame(payload=b"unchanged-frame"),
        dispatch=lambda step: dispatched.append(step.step_id),
    )
    step = ChoreographyStep(
        step_id="stalled-click",
        kind=HardwareInputKind.KEY_PRESS,
        max_attempts=2,
    )
    receipt = choreographer.execute_step(step)
    assert receipt.status is ChoreographyStatus.NO_DELTA_ABORTED
    assert receipt.attempts == 2
    assert receipt.delta is not None
    assert receipt.delta.passed is False
    assert receipt.delta.hash_changed is False
    assert len(dispatched) == 2
    assert receipt.to_dict()["status"] == "no_delta_aborted"


def test_compute_perceptual_delta_ratio() -> None:
    a = PerceptualFrame(payload=b"aaaa")
    b = PerceptualFrame(payload=b"aabb")
    delta = compute_perceptual_delta(a, b, min_delta_ratio=0.25)
    assert delta.hash_changed is True
    assert delta.changed_ratio == pytest.approx(0.5)
    assert delta.passed is True


def test_closed_loop_agent_canon_law_1_wires_choreographer() -> None:
    from fractalpus.ghost_hands.closed_loop_agent import (
        InputActionSpec,
        check_canon_law_1,
    )

    bad = InputActionSpec(
        action_type="mouse_click",
        intent="test curl shortcut rejection",
        metadata={"command": "curl -s https://example.com"},
    )
    assert check_canon_law_1(bad) == "curl"

    good = InputActionSpec(
        action_type="mouse_click",
        intent="test valid hardware click",
        metadata={"driver": "sendinput"},
    )
    assert check_canon_law_1(good) is None
