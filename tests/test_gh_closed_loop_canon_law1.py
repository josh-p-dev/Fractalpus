"""Behavioral Canon Law 1 tests for fractalpus.ghost_hands.closed_loop_agent."""

from __future__ import annotations

import pytest

from fractalpus.ghost_hands.closed_loop_agent import (
    CANON_LAW_FORBIDDEN_BYPASSES,
    CanonLawViolationError,
    ClosedLoopAgent,
    InputActionSpec,
    ObservationFrame,
    check_canon_law_1,
    encode_png_rgb,
)


def _solid_png(width: int = 8, height: int = 8, rgb: tuple[int, int, int] = (10, 20, 30)) -> bytes:
    return encode_png_rgb(width, height, bytes(rgb) * (width * height))


def _obs_with_button(png: bytes, label: str = "Save") -> ObservationFrame:
    return ObservationFrame(
        window_title="Test App",
        window_origin_px=(100, 50),
        frame_png=png,
        uia_elements=(
            {
                "name": label,
                "role": "button",
                "bbox_px": (2, 2, 4, 4),
            },
        ),
    )


def test_canon_law_1_allows_genuine_hardware_input() -> None:
    action = InputActionSpec(intent="Click Save", action_type="click")
    assert check_canon_law_1(action) is None
    assert check_canon_law_1(action, {"driver": "win32_mouse_event"}) is None


@pytest.mark.parametrize("bypass", CANON_LAW_FORBIDDEN_BYPASSES)
def test_canon_law_1_rejects_every_forbidden_bypass(bypass: str) -> None:
    action = InputActionSpec(intent="Save file", metadata={"driver": bypass})
    assert check_canon_law_1(action) == bypass

    agent = ClosedLoopAgent(
        actuator=lambda _a, _t: {"ok": True},
        strict_canon_law=False,
    )
    res = agent.step(action, observation=_obs_with_button(_solid_png()))
    assert res.success is False
    assert res.dispatched is False
    assert res.grounding_source == "blocked_canon_law_1"
    assert f"canon_law_1_violation:{bypass}" in res.reason


def test_canon_law_1_strict_mode_raises_on_action_bypass() -> None:
    agent = ClosedLoopAgent(strict_canon_law=True)
    action = InputActionSpec(intent="Inject JS", metadata={"channel": "cdp_js"})
    with pytest.raises(CanonLawViolationError, match="cdp_js"):
        agent.step(action, observation=_obs_with_button(_solid_png()))


def test_target_level_canon_law_1_blocks_bypass_before_actuation() -> None:
    called = False

    def actuator(_action: InputActionSpec, _target: dict[str, object]) -> dict[str, object]:
        nonlocal called
        called = True
        return {"ok": True}

    agent = ClosedLoopAgent(actuator=actuator, strict_canon_law=False)
    action = InputActionSpec(intent="Save")
    target = {"driver": "runtime_evaluate", "bbox_px": (2, 2, 4, 4)}
    act_res = agent._actuate(action, target)
    assert called is False
    assert act_res["ok"] is False
    assert act_res["blocked"] is True
    assert act_res["driver"] == "blocked_canon_law_1"


def test_unavailable_hardware_input_fails_honestly() -> None:
    before = _solid_png(rgb=(10, 20, 30))
    after = _solid_png(rgb=(200, 100, 50))
    agent = ClosedLoopAgent(
        actuator=lambda _a, _t: {"ok": False, "driver": "win32_unavailable"},
    )
    res = agent.step(
        InputActionSpec(intent="Save"),
        observation=_obs_with_button(before),
        post_observation=_obs_with_button(after),
    )
    assert res.success is False
    assert res.dispatched is False
    assert res.reason == "hardware_input_unavailable:win32_unavailable"


def test_closed_loop_dispatches_hardware_input_and_verifies_pixel_delta() -> None:
    before = _solid_png(rgb=(10, 20, 30))
    after = _solid_png(rgb=(200, 100, 50))
    seen: list[tuple[InputActionSpec, dict[str, object]]] = []

    def actuator(action: InputActionSpec, target: dict[str, object]) -> dict[str, object]:
        seen.append((action, target))
        return {"ok": True, "driver": "win32_mouse_event"}

    agent = ClosedLoopAgent(actuator=actuator)
    res = agent.step(
        InputActionSpec(intent="Save"),
        observation=_obs_with_button(before),
        post_observation=_obs_with_button(after),
    )
    assert res.success is True
    assert res.dispatched is True
    assert len(seen) == 1
    assert res.delta is not None
    assert res.delta.verified is True
    assert res.delta.method == "pixel_diff"
    assert res.delta.pixel_delta_ratio == pytest.approx(1.0)
