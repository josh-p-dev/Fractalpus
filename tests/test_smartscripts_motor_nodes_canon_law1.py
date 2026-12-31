"""Behavioral contract tests for Canon Law 1 on Ghost Hands Motor Nodes (#6906)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from fractalpus.smartscripts.ghost_hands_motor_nodes import (
    DeoptPolicy,
    DeoptPolicyRequiredError,
    InputPurityViolationError,
    execute_motor_node,
    hw_click,
    hw_drag,
    hw_hotkey,
    hw_move,
    hw_scroll,
    hw_type,
    input_purity_gate,
)


class _RecordingDriver:
    def __init__(self, response: Mapping[str, Any] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._response = dict(response or {"dispatched": True})

    def dispatch(self, action: str, params: Mapping[str, Any]) -> Mapping[str, Any]:
        self.calls.append((action, dict(params)))
        return dict(self._response)


def _policy() -> DeoptPolicy:
    return DeoptPolicy(
        on_visual_mismatch="deopt",
        on_modal_interruption="deopt",
        on_human_preemption="deopt",
        min_pixel_delta=0.01,
        vision_confidence_threshold=0.75,
        escalation_target="vision_s2",
        enabled=True,
    )


@pytest.mark.parametrize(
    "bad_spec",
    [
        {"action": "hw_click", "bpy": "bpy.ops.mesh.primitive_cube_add()"},
        {"action": "hw_click", "params": {"note": "reaper -renderproject foo.rpp"}},
        {"action": "hw_click", "params": {"note": "blender --background --python x.py"}},
        {"action": "hw_type", "params": {"text": "WM_SETTEXT bypass"}},
        {"action": "hw_click", "wm_settext": True},
        {"action": "hw_click", "params": {"note": "Runtime.evaluate('document.click()')"}},
        {"action": "hw_click", "params": {"note": "curl https://example.com/file.zip"}},
        {"action": "hw_click", "params": {"note": "urllib.request.urlretrieve('x')"}},
        {"action": "hw_click", "params": {"note": "subprocess.run(['ls'])"}},
        {"action": "hw_click", "api_shortcut": "/v1/click"},
        {"action": "dom_click", "params": {}},
    ],
)
def test_purity_gate_rejects_canon_law1_hollowing_shortcuts(bad_spec: Mapping[str, Any]) -> None:
    with pytest.raises(InputPurityViolationError):
        input_purity_gate(bad_spec)


def test_all_six_hardware_motor_nodes_execute_through_driver() -> None:
    policy = _policy()
    driver = _RecordingDriver()
    nodes = [
        hw_move(10, 20, deopt_policy=policy),
        hw_click(10, 20, button="left", clicks=1, deopt_policy=policy),
        hw_drag(10, 20, 100, 120, button="left", deopt_policy=policy),
        hw_scroll(50, 60, dx=0, dy=-3, deopt_policy=policy),
        hw_type("hello", interval_ms=5, deopt_policy=policy),
        hw_hotkey(["ctrl", "s"], deopt_policy=policy),
    ]
    for node in nodes:
        receipt = execute_motor_node(node, driver=driver)
        assert receipt.ok is True
        assert receipt.status == "ok"
        assert receipt.deoptimized is False
        assert receipt.tier_b_paused is False
    assert [action for action, _ in driver.calls] == [
        "hw_move",
        "hw_click",
        "hw_drag",
        "hw_scroll",
        "hw_type",
        "hw_hotkey",
    ]


def test_tier_b_pause_propagates_from_driver_receipt() -> None:
    node = hw_click(100, 200, deopt_policy=_policy())
    driver = _RecordingDriver(response={"status": "tier_b_paused", "tier_b_paused": True})
    receipt = execute_motor_node(node, driver=driver)
    assert receipt.ok is False
    assert receipt.status == "tier_b_paused"
    assert receipt.tier_b_paused is True
    assert receipt.deoptimized is True
    assert receipt.deopt_reason == "tier_b_pause"
    assert receipt.escalation_target == "vision_s2"


def test_tier_b_pause_propagates_from_post_check() -> None:
    node = hw_click(100, 200, deopt_policy=_policy())
    driver = _RecordingDriver()
    receipt = execute_motor_node(
        node,
        driver=driver,
        post_check=lambda _n, _r: {"tier_b_paused": True, "pixel_delta": 0.5},
    )
    assert receipt.ok is False
    assert receipt.status == "tier_b_paused"
    assert receipt.tier_b_paused is True
    assert receipt.deoptimized is True
    assert receipt.deopt_reason == "tier_b_pause"


def test_fail_closed_validation_on_coords_modifiers_and_deopt_policy() -> None:
    policy = _policy()
    with pytest.raises(DeoptPolicyRequiredError):
        hw_click(1, 2, deopt_policy=None)
    with pytest.raises(TypeError):
        hw_move(True, 10, deopt_policy=policy)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        hw_move(float("nan"), 10, deopt_policy=policy)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        hw_click(1, 2, button="invalid", deopt_policy=policy)
    with pytest.raises(ValueError):
        hw_click(1, 2, clicks=0, deopt_policy=policy)
    with pytest.raises(ValueError):
        hw_hotkey([], deopt_policy=policy)
    with pytest.raises(ValueError):
        hw_hotkey(["ctrl", ""], deopt_policy=policy)
    with pytest.raises(TypeError):
        hw_hotkey(["ctrl", 123], deopt_policy=policy)  # type: ignore[list-item]
    with pytest.raises(ValueError):
        hw_hotkey(["ctrl\n", "c"], deopt_policy=policy)
