"""Fail-closed edge tests for ghost_hands_motor_nodes and cross_app_composer."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from fractalpus.smartscripts.cross_app_composer import (
    CrossAppSmartScriptComposer,
    compose_cross_app_smartscript,
)
from fractalpus.smartscripts.ghost_hands_motor_nodes import (
    DeoptPolicy,
    DeoptPolicyRequiredError,
    HardwareMotorNode,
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


@dataclass(frozen=True)
class _FakeApp:
    app_id: str
    display_name: str
    domain: str
    channels: tuple[str, ...]


@dataclass(frozen=True)
class _FakeRegistry:
    apps: tuple[_FakeApp, ...]


class TestDeoptPolicyEdges:
    def test_valid_policy(self) -> None:
        policy = DeoptPolicy(min_pixel_delta=0.05, vision_confidence_threshold=0.8)
        assert policy.enabled is True
        assert policy.to_dag_dict()["min_pixel_delta"] == 0.05

    @pytest.mark.parametrize("bad_delta", [float("nan"), float("inf"), float("-inf"), -0.1, True, "0.1"])
    def test_rejects_invalid_min_pixel_delta(self, bad_delta: object) -> None:
        with pytest.raises(DeoptPolicyRequiredError):
            DeoptPolicy(min_pixel_delta=bad_delta)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_conf", [float("nan"), float("inf"), float("-inf"), -0.01, 1.01, False, "0.5"])
    def test_rejects_invalid_vision_confidence_threshold(self, bad_conf: object) -> None:
        with pytest.raises(DeoptPolicyRequiredError):
            DeoptPolicy(vision_confidence_threshold=bad_conf)  # type: ignore[arg-type]

    def test_rejects_disabled_policy(self) -> None:
        with pytest.raises(DeoptPolicyRequiredError):
            DeoptPolicy(enabled=False)


class TestMotorNodeValidationEdges:
    def _policy(self) -> DeoptPolicy:
        return DeoptPolicy()

    def test_happy_path_builders_and_execute(self) -> None:
        policy = self._policy()
        nodes = [
            hw_move(10, 20, duration_ms=50, deopt_policy=policy),
            hw_click(10, 20, button="left", clicks=2, deopt_policy=policy),
            hw_drag(0, 0, 100, 100, duration_ms=100, deopt_policy=policy),
            hw_scroll(10, 20, dx=0, dy=-3, deopt_policy=policy),
            hw_type("hello", interval_ms=10, deopt_policy=policy),
            hw_hotkey(["ctrl", "s"], deopt_policy=policy),
        ]
        for node in nodes:
            receipt = execute_motor_node(node)
            assert receipt.ok is True
            assert receipt.status == "ok"
            assert receipt.deoptimized is False

    @pytest.mark.parametrize("bad_coord", [float("nan"), float("inf"), float("-inf"), True, False, "10", None])
    def test_rejects_invalid_coordinates(self, bad_coord: object) -> None:
        policy = self._policy()
        with pytest.raises((TypeError, ValueError)):
            hw_move(bad_coord, 0, deopt_policy=policy)  # type: ignore[arg-type]
        with pytest.raises((TypeError, ValueError)):
            hw_click(0, bad_coord, deopt_policy=policy)  # type: ignore[arg-type]
        with pytest.raises((TypeError, ValueError)):
            hw_drag(bad_coord, 0, 1, 1, deopt_policy=policy)  # type: ignore[arg-type]
        with pytest.raises((TypeError, ValueError)):
            hw_scroll(0, bad_coord, deopt_policy=policy)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_dur", [float("nan"), float("inf"), float("-inf"), -1, True, "5"])
    def test_rejects_invalid_durations(self, bad_dur: object) -> None:
        policy = self._policy()
        with pytest.raises((TypeError, ValueError)):
            hw_move(0, 0, duration_ms=bad_dur, deopt_policy=policy)  # type: ignore[arg-type]
        with pytest.raises((TypeError, ValueError)):
            hw_drag(0, 0, 1, 1, duration_ms=bad_dur, deopt_policy=policy)  # type: ignore[arg-type]
        with pytest.raises((TypeError, ValueError)):
            hw_type("hi", interval_ms=bad_dur, deopt_policy=policy)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_clicks", [0, -1, True, 1.5, "1"])
    def test_rejects_invalid_clicks(self, bad_clicks: object) -> None:
        with pytest.raises(ValueError):
            hw_click(10, 10, clicks=bad_clicks, deopt_policy=self._policy())  # type: ignore[arg-type]

    def test_rejects_empty_channel(self) -> None:
        with pytest.raises(ValueError):
            HardwareMotorNode(
                node_id="n1",
                action="hw_click",
                params={"x": 1, "y": 2},
                deopt_policy=self._policy(),
                channel="   ",
            )

    def test_purity_gate_rejects_unknown_action_and_bypass(self) -> None:
        with pytest.raises(InputPurityViolationError):
            input_purity_gate({"action": "magic_api_click"})
        with pytest.raises(InputPurityViolationError):
            input_purity_gate({"action": "hw_click", "subprocess": "ls"})
        with pytest.raises(InputPurityViolationError):
            input_purity_gate(123)  # type: ignore[arg-type]

    def test_post_check_deopts_on_non_finite_metrics(self) -> None:
        node = hw_click(5, 5, deopt_policy=self._policy())
        r_delta = execute_motor_node(node, post_check=lambda _n, _r: {"pixel_delta": float("nan")})
        assert r_delta.ok is False
        assert r_delta.deoptimized is True
        assert r_delta.deopt_reason == "visual_mismatch"

        r_conf = execute_motor_node(node, post_check=lambda _n, _r: {"vision_confidence": float("inf")})
        assert r_conf.ok is False
        assert r_conf.deoptimized is True
        assert r_conf.deopt_reason == "visual_mismatch"


class TestCrossAppComposerEdges:
    def _registry(self) -> _FakeRegistry:
        return _FakeRegistry(
            apps=(
                _FakeApp(
                    app_id="editor_app",
                    display_name="Editor App",
                    domain="creative",
                    channels=("uia",),
                ),
                _FakeApp(
                    app_id="browser_app",
                    display_name="Browser App",
                    domain="browser",
                    channels=("cdp",),
                ),
            )
        )

    def test_happy_path_compose(self) -> None:
        receipt = compose_cross_app_smartscript(
            "editor and preview in browser",
            registry=self._registry(),
            plan_id="plan_valid_01",
        )
        assert receipt.plan.plan_id == "plan_valid_01"
        assert len(receipt.lanes) == 2
        assert len(receipt.handoffs) == 1

    @pytest.mark.parametrize("bad_plan_id", ["", "   ", 123])
    def test_rejects_invalid_plan_id(self, bad_plan_id: object) -> None:
        composer = CrossAppSmartScriptComposer(registry=self._registry())
        with pytest.raises(ValueError):
            composer.compose("edit asset", plan_id=bad_plan_id)  # type: ignore[arg-type]

    def test_rejects_malformed_app_descriptors(self) -> None:
        bad_missing_name = _FakeRegistry(
            apps=(_FakeApp(app_id="a1", display_name="  ", domain="d", channels=("uia",)),)
        )
        with pytest.raises(ValueError):
            compose_cross_app_smartscript("do work", registry=bad_missing_name)

        bad_channels = _FakeRegistry(
            apps=(_FakeApp(app_id="a1", display_name="App", domain="d", channels="uia"),)  # type: ignore[arg-type]
        )
        with pytest.raises(TypeError):
            compose_cross_app_smartscript("do work", registry=bad_channels)

    def test_rejects_duplicate_app_ids(self) -> None:
        dup = _FakeRegistry(
            apps=(
                _FakeApp(app_id="same", display_name="One", domain="d", channels=("uia",)),
                _FakeApp(app_id="same", display_name="Two", domain="d", channels=("uia",)),
            )
        )
        with pytest.raises(ValueError):
            compose_cross_app_smartscript("do work", registry=dup)
