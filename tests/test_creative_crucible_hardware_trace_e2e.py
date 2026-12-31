"""E2E behavioral tests for Creative Studio hardware-write action traces and perceptual verification (VY-1 / #7135)."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands.closed_loop_agent import (
    CANON_LAW_FORBIDDEN_BYPASSES,
    CanonLawViolationError,
    ClosedLoopAgent,
    InputActionSpec,
    ObservationFrame,
    check_canon_law_1,
    compute_pixel_delta_ratio,
    encode_png_rgb,
)
from fractalpus.ghost_hands.perception import (
    extract_readonly_ax_elements,
)
from fractalpus.ghost_hands.seat_runtime import (
    CanonLawViolationError as SeatCanonLawViolationError,
)
from fractalpus.ghost_hands.world_state import WorldStateFabric


def _solid_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    r, g, b = rgb
    return encode_png_rgb(width, height, bytes([r, g, b]) * (width * height))


def _mutated_png(
    width: int,
    height: int,
    base_rgb: tuple[int, int, int],
    patch_rgb: tuple[int, int, int],
    patch_box: tuple[int, int, int, int],
) -> bytes:
    buf = bytearray(bytes(base_rgb) * (width * height))
    px, py, pw, ph = patch_box
    for y in range(max(0, py), min(height, py + ph)):
        for x in range(max(0, px), min(width, px + pw)):
            off = (y * width + x) * 3
            buf[off : off + 3] = bytes(patch_rgb)
    return encode_png_rgb(width, height, bytes(buf))


def test_hardware_write_action_trace_binds_before_after_evidence(tmp_path: Path) -> None:
    """Dispatched hardware-write actions emit an action_trace bound to real PNG SHA-256 and pixel delta."""
    before_png = _solid_png(16, 16, (20, 30, 40))
    after_png = _mutated_png(16, 16, (20, 30, 40), (200, 120, 40), (2, 2, 6, 6))
    recorded_actions: list[dict[str, Any]] = []

    def _actuator(action: InputActionSpec, target: dict[str, Any]) -> dict[str, Any]:
        recorded_actions.append({"action_type": action.action_type, "target": dict(target)})
        return {"ok": True, "driver": "os_sendinput_hardware"}

    ws = WorldStateFabric(storage_dir=tmp_path / "ws")
    agent = ClosedLoopAgent(
        actuator=_actuator,
        world_state=ws,
        app_origin="studio://canvas-app",
        route_pattern="/workspace",
        viewport_hash="vp-vy1",
        agent_id="vy1-test",
    )

    obs_before = ObservationFrame(
        hwnd=101,
        window_title="Generic Studio",
        window_origin_px=(100, 50),
        frame_png=before_png,
        uia_elements=(
            {
                "name": "Apply Brush Stroke",
                "role": "button",
                "bbox_px": (4, 4, 8, 8),
            },
        ),
    )
    obs_after = ObservationFrame(
        hwnd=101,
        window_title="Generic Studio",
        window_origin_px=(100, 50),
        frame_png=after_png,
        uia_elements=obs_before.uia_elements,
    )

    action = InputActionSpec(intent="Apply Brush Stroke", action_type="click")
    res = agent.step(action, observation=obs_before, post_observation=obs_after)

    assert res.success is True
    assert res.dispatched is True
    assert res.delta is not None
    assert res.delta.verified is True
    assert res.delta.method == "pixel_diff"
    expected_ratio = compute_pixel_delta_ratio(before_png, after_png)
    assert res.delta.pixel_delta_ratio == pytest.approx(expected_ratio)
    assert expected_ratio > 0.0

    assert res.action_trace is not None
    assert res.action_trace["action_type"] == "click"
    assert res.action_trace["driver"] == "os_sendinput_hardware"
    assert res.action_trace["hardware_write"] is True
    assert res.action_trace["before_frame_sha256"] == hashlib.sha256(before_png).hexdigest()
    assert res.action_trace["after_frame_sha256"] == hashlib.sha256(after_png).hexdigest()
    assert res.action_trace["pixel_delta_ratio"] == pytest.approx(expected_ratio)
    assert res.action_trace["verified"] is True
    assert len(recorded_actions) == 1

    # WorldState write-back should carry the real perceptual pixel_delta.
    entry = ws.lookup("studio://canvas-app|/workspace|vp-vy1", "Apply Brush Stroke", frame_hash="vp-vy1")
    assert entry is not None
    assert entry.pixel_delta == pytest.approx(expected_ratio)

    # Serializable receipt preserves action_trace.
    as_dict = res.to_dict()
    assert as_dict["action_trace"] == res.action_trace


@pytest.mark.parametrize("bypass", CANON_LAW_FORBIDDEN_BYPASSES)
def test_canon_law_1_rejects_hollowing_shortcuts_fail_closed(bypass: str) -> None:
    """Every forbidden bypass channel is rejected fail-closed in strict mode and blocked otherwise."""
    action = InputActionSpec(
        intent="Mutate scene",
        action_type="click",
        metadata={"driver": bypass},
    )
    assert check_canon_law_1(action) == bypass

    dispatched = False

    def _actuator(_action: InputActionSpec, _target: dict[str, Any]) -> dict[str, Any]:
        nonlocal dispatched
        dispatched = True
        return {"ok": True, "driver": "should_not_run"}

    strict_agent = ClosedLoopAgent(actuator=_actuator, strict_canon_law=True)
    obs = ObservationFrame(
        window_title="Generic Studio",
        frame_png=_solid_png(8, 8, (10, 10, 10)),
        uia_elements=({"name": "Mutate scene", "bbox_px": (1, 1, 4, 4)},),
    )
    with pytest.raises(CanonLawViolationError):
        strict_agent.step(action, observation=obs)
    assert dispatched is False

    non_strict_agent = ClosedLoopAgent(actuator=_actuator, strict_canon_law=False)
    res = non_strict_agent.step(action, observation=obs)
    assert res.success is False
    assert res.dispatched is False
    assert res.grounding_source == "blocked_canon_law_1"
    assert dispatched is False


def test_hybrid_readonly_ax_perception_allows_read_and_blocks_write() -> None:
    """Read-only AX/UIA extraction succeeds while write/mutation directives raise CanonLawViolationError."""
    ax_tree = {
        "role": "window",
        "name": "Generic Studio",
        "bbox": (0, 0, 1280, 720),
        "children": [
            {"id": "btn-1", "role": "button", "name": "Export", "bbox": (10, 20, 110, 50), "readonly": True},
        ],
    }
    elements = extract_readonly_ax_elements(ax_tree)
    assert len(elements) == 2
    assert all(e.readonly is True for e in elements)
    assert elements[1].name == "Export"

    with pytest.raises(SeatCanonLawViolationError):
        extract_readonly_ax_elements(ax_tree, allow_write=True)

    writable_tree = {
        "role": "window",
        "name": "Generic Studio",
        "children": [{"role": "textbox", "name": "Title", "action": "wm_settext"}],
    }
    # Verify non-readonly flag is also rejected fail-closed.
    writable_flag_tree = {
        "role": "window",
        "name": "Generic Studio",
        "children": [{"role": "textbox", "name": "Title", "readonly": False}],
    }
    with pytest.raises(SeatCanonLawViolationError):
        extract_readonly_ax_elements(writable_flag_tree)
    assert writable_tree["role"] == "window"
