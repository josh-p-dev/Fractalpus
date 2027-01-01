"""WN-3 (#7262): Canon Law 1 hardening tests for Ghost Hands orchestrator & perception."""

from __future__ import annotations

import pytest

from fractalpus.ghost_hands import closed_loop_agent, orchestrator, perception
from fractalpus.ghost_hands.seat_runtime import CanonLawViolationError


def _make_blank_png(width: int = 8, height: int = 8) -> bytes:
    return perception.encode_png(width, height, b"\x10\x20\x30\xff" * (width * height), channels=4)


def test_perception_extract_readonly_ax_allows_pure_readonly_tree() -> None:
    tree = {
        "role": "window",
        "name": "Editor",
        "bbox": [0, 0, 800, 600],
        "children": [
            {
                "role": "button",
                "name": "Save",
                "bbox": {"x1": 10, "y1": 20, "x2": 90, "y2": 50},
                "actions": ["read", "inspect"],
            }
        ],
    }
    elements = perception.extract_readonly_ax_elements(tree)
    assert len(elements) == 2
    assert all(elem.readonly is True for elem in elements)


@pytest.mark.parametrize(
    "bad_action",
    ["write", "wm_settext", "runtime_evaluate", "cdp_eval", "bpy", "fluidsynth", "osc_send"],
)
def test_perception_extract_readonly_ax_rejects_forbidden_action(bad_action: str) -> None:
    tree = {"role": "button", "name": "Run", "action": bad_action}
    with pytest.raises(CanonLawViolationError):
        perception.extract_readonly_ax_elements(tree)


def test_perception_extract_readonly_ax_rejects_forbidden_action_in_actions_list() -> None:
    tree = {"role": "button", "name": "Run", "actions": ["inspect", "wm_settext"]}
    with pytest.raises(CanonLawViolationError):
        perception.extract_readonly_ax_elements(tree)


def test_perception_extract_readonly_ax_rejects_write_flags() -> None:
    with pytest.raises(CanonLawViolationError):
        perception.extract_readonly_ax_elements({"role": "window"}, allow_write=True)
    with pytest.raises(CanonLawViolationError):
        perception.extract_readonly_ax_elements({"role": "window"}, mutate=True)
    with pytest.raises(CanonLawViolationError):
        perception.extract_readonly_ax_elements({"role": "window", "readonly": False})


@pytest.mark.parametrize(
    "hollow_action",
    ["bpy", "fluidsynth", "reaper_renderproject", "wm_settext", "cdp_eval", "runtime_evaluate"],
)
def test_orchestrator_refuses_hollowing_action_types(tmp_path, hollow_action: str) -> None:
    called = False

    def actuator_factory(_agent_id: str):
        def _act(_spec, _ctx):
            nonlocal called
            called = True
            return {"ok": True}

        return _act

    orch = orchestrator.GhostHandsOrchestrator(
        orchestrator.OrchestratorConfig(repo_root=str(tmp_path))
    )
    report = orch.run_multi_agent_task(
        [
            {
                "seat_id": "seat-a",
                "agent_id": "agent-a",
                "intent": f"attempt {hollow_action}",
                "action_type": hollow_action,
            }
        ],
        actuator_factory=actuator_factory,
    )
    assert called is False
    assert report.ok is False
    assert report.failed_count == 1
    assert report.succeeded_count == 0
    assert report.results[0]["rule_id"] == "CANON_LAW_1_HOLLOWING_REFUSED"
    assert report.results[0]["hard_wall_id"] == "CANON_LAW_1"


def test_orchestrator_refuses_hollowing_metadata_flags(tmp_path) -> None:
    orch = orchestrator.GhostHandsOrchestrator(
        orchestrator.OrchestratorConfig(repo_root=str(tmp_path))
    )
    report = orch.run_multi_agent_task(
        [
            {
                "seat_id": "seat-m",
                "agent_id": "agent-m",
                "intent": "click button",
                "action_type": "click",
                "metadata": {"use_bpy": True},
            }
        ]
    )
    assert report.ok is False
    assert report.failed_count == 1
    assert report.results[0]["rule_id"] == "CANON_LAW_1_HOLLOWING_REFUSED"


def test_orchestrator_isolates_runtime_exception_without_breaking_sibling_seat(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    png = _make_blank_png()
    obs = closed_loop_agent.ObservationFrame(frame_png=png)
    post = closed_loop_agent.ObservationFrame(
        frame_png=perception.encode_png(8, 8, b"\x90\x20\x30\xff" * 64, channels=4),
    )

    def observer_factory(agent_id: str):
        def _obs():
            if agent_id == "agent-bad":
                raise RuntimeError("boom observer failure")
            return obs

        return _obs

    def actuator_factory(_agent_id: str):
        def _act(_spec, _ctx):
            return {"ok": True}

        return _act

    orch = orchestrator.GhostHandsOrchestrator(
        orchestrator.OrchestratorConfig(repo_root=str(tmp_path))
    )
    allowed = type(
        "_Allowed",
        (),
        {
            "allowed": True,
            "kill_switch_engaged": False,
            "hard_wall_id": "",
            "tier": "tier_a_autonomous",
            "rule_id": "",
            "reason": "",
        },
    )()
    monkeypatch.setattr(orch.safety_gate, "evaluate", lambda *args, **kwargs: allowed)
    report = orch.run_multi_agent_task(
        [
            {
                "seat_id": "seat-bad",
                "agent_id": "agent-bad",
                "intent": "observe fail",
                "action_type": "click",
            },
            {
                "seat_id": "seat-good",
                "agent_id": "agent-good",
                "intent": "click ok",
                "action_type": "click",
                "observation": obs,
                "post_observation": post,
            },
        ],
        observer_factory=observer_factory,
        actuator_factory=actuator_factory,
    )
    assert report.ok is False
    assert report.failed_count >= 1
    assert report.results[0]["rule_id"] == "EXECUTION_ERROR"
    assert report.results[0]["error_type"] == "RuntimeError"
    assert "boom observer failure" in report.results[0]["error"]
    assert report.results[1]["seat_id"] == "seat-good"
    assert report.results[1].get("rule_id") != "EXECUTION_ERROR"


def test_headroom_budget_has_no_invented_cap_keys() -> None:
    budget = orchestrator.compute_headroom_budget()
    assert budget["scaling_policy"] == "live_os_headroom_only"
    assert budget["recommended_concurrency"] >= 1
    for key in budget:
        upper = key.upper()
        assert "HARD_CAP" not in upper
        assert "MAX_WORKERS" not in upper
        assert "MAX_TABS" not in upper


def test_orchestrator_status_preserves_readonly_perception(tmp_path) -> None:
    snap = orchestrator.status(repo_root=str(tmp_path))
    assert snap["ok"] is True
    assert snap["perception_status"]["readonly_ax_enforced"] is True
