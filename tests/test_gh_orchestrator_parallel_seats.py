"""Behavioral tests for UP-2 (#6844): parallel multi-seat orchestration and per-seat Tier B isolation."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands import closed_loop_agent, orchestrator, perception


def _solid_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    r, g, b = rgb
    return perception.encode_png(width, height, bytes([r, g, b, 255]) * (width * height))


def _make_obs(
    rgb: tuple[int, int, int],
    *,
    button_name: str = "click",
) -> closed_loop_agent.ObservationFrame:
    return closed_loop_agent.ObservationFrame(
        frame_png=_solid_png(16, 16, rgb),
        uia_elements=({"role": "button", "name": button_name, "bbox": (2, 2, 12, 12)},),
    )


def test_parallel_seats_tier_b_pause_does_not_stall_siblings(tmp_path: Path) -> None:
    """When seat-a hits a Tier B hard wall, seat-b and seat-c execute concurrently and succeed."""
    orch = orchestrator.GhostHandsOrchestrator(
        orchestrator.OrchestratorConfig(
            repo_root=str(tmp_path),
            world_state_storage_dir=str(tmp_path / "ws"),
        )
    )
    sibling_barrier = threading.Barrier(2, timeout=5.0)
    executed_agents: list[str] = []
    lock = threading.Lock()

    def actuator_factory(agent_id: str) -> Any:
        def _act(spec: closed_loop_agent.InputActionSpec, target_info: dict[str, Any]) -> dict[str, Any]:
            if agent_id in {"seat-b", "seat-c"}:
                sibling_barrier.wait()
            with lock:
                executed_agents.append(agent_id)
            return {"ok": True, "action": spec.action_type, "backend": "os_hardware"}

        return _act

    tasks = [
        {
            "seat_id": "seat-a",
            "agent_id": "seat-a",
            "intent": "solve captcha challenge",
            "action_type": "click",
            "target": "https://example.com/challenge",
            "surface": "browser",
            "observation": _make_obs((10, 10, 10)),
            "post_observation": _make_obs((20, 20, 20)),
        },
        {
            "seat_id": "seat-b",
            "agent_id": "seat-b",
            "intent": "click",
            "action_type": "click",
            "target": "http://localhost:8080/panel",
            "surface": "desktop",
            "observation": _make_obs((30, 30, 30)),
            "post_observation": _make_obs((200, 30, 30)),
        },
        {
            "seat_id": "seat-c",
            "agent_id": "seat-c",
            "intent": "click",
            "action_type": "click",
            "target": "http://localhost:8080/toolbar",
            "surface": "desktop",
            "observation": _make_obs((40, 40, 40)),
            "post_observation": _make_obs((40, 210, 40)),
        },
    ]

    report = orch.run_multi_agent_task(tasks, actuator_factory=actuator_factory)

    assert report.task_count == 3
    assert report.paused_count == 1
    assert report.succeeded_count == 2
    assert report.failed_count == 0
    assert report.ok is True

    # Deterministic input-order results
    assert report.results[0]["seat_id"] == "seat-a"
    assert report.results[0]["paused"] is True
    assert report.results[0]["hard_wall_id"] == "captcha_or_turnstile"
    assert report.results[1]["seat_id"] == "seat-b"
    assert report.results[1]["paused"] is False
    assert report.results[1]["success"] is True
    assert report.results[2]["seat_id"] == "seat-c"
    assert report.results[2]["paused"] is False
    assert report.results[2]["success"] is True

    assert set(executed_agents) == {"seat-b", "seat-c"}
    assert "seat-a" not in executed_agents

    # Per-seat state isolation
    state_a = orch.get_seat_pause_state("seat-a")
    assert state_a is not None
    assert state_a.status == "paused"
    assert state_a.hard_wall_id == "captcha_or_turnstile"
    assert orch.get_seat_pause_state("seat-b") is None
    assert orch.get_seat_pause_state("seat-c") is None

    # Per-seat counter isolation
    assert orch.safety_gate.get_seat_counts("seat-a") == {
        "tier_a_allowed": 0,
        "tier_b_paused": 1,
        "blocked": 0,
    }
    assert orch.safety_gate.get_seat_counts("seat-b") == {
        "tier_a_allowed": 1,
        "tier_b_paused": 0,
        "blocked": 0,
    }
    assert orch.safety_gate.get_seat_counts("seat-c") == {
        "tier_a_allowed": 1,
        "tier_b_paused": 0,
        "blocked": 0,
    }
    summary = orch.safety_gate.summary()
    assert summary["paused_seats"] == ["seat-a"]
    assert summary["aborted_seats"] == []


def test_seat_local_pause_halts_only_remaining_tasks_on_that_seat(tmp_path: Path) -> None:
    """A Tier B pause on seat-a halts seat-a's second task while seat-b still completes."""
    orch = orchestrator.GhostHandsOrchestrator(
        orchestrator.OrchestratorConfig(
            repo_root=str(tmp_path),
            world_state_storage_dir=str(tmp_path / "ws"),
        )
    )

    def actuator_factory(agent_id: str) -> Any:
        def _act(spec: closed_loop_agent.InputActionSpec, target_info: dict[str, Any]) -> dict[str, Any]:
            return {"ok": True, "action": spec.action_type, "backend": "os_hardware"}

        return _act

    tasks = [
        {
            "seat_id": "seat-a",
            "agent_id": "seat-a",
            "intent": "checkout payment",
            "action_type": "click",
            "target": "https://shop.example/checkout",
            "surface": "browser",
            "observation": _make_obs((10, 10, 10)),
        },
        {
            "seat_id": "seat-a",
            "agent_id": "seat-a",
            "intent": "click",
            "action_type": "click",
            "target": "http://localhost:8080/after",
            "surface": "desktop",
            "observation": _make_obs((10, 10, 10)),
            "post_observation": _make_obs((200, 200, 200)),
        },
        {
            "seat_id": "seat-b",
            "agent_id": "seat-b",
            "intent": "click",
            "action_type": "click",
            "target": "http://localhost:8080/ok",
            "surface": "desktop",
            "observation": _make_obs((10, 10, 10)),
            "post_observation": _make_obs((200, 200, 200)),
        },
    ]

    report = orch.run_multi_agent_task(tasks, actuator_factory=actuator_factory)

    assert report.paused_count == 2
    assert report.succeeded_count == 1
    assert report.results[0]["paused"] is True
    assert report.results[0]["hard_wall_id"] == "outbound_financial_spend"
    assert report.results[1]["paused"] is True
    assert report.results[1]["seat_id"] == "seat-a"
    assert report.results[2]["success"] is True
    assert report.results[2]["seat_id"] == "seat-b"


def test_per_seat_resume_and_abort_isolation(tmp_path: Path) -> None:
    """Resuming or aborting one seat never mutates sibling seat state."""
    orch = orchestrator.GhostHandsOrchestrator(
        orchestrator.OrchestratorConfig(
            repo_root=str(tmp_path),
            world_state_storage_dir=str(tmp_path / "ws"),
        )
    )

    d_a = orch.safety_gate.evaluate(
        "login",
        "https://example.com/login",
        surface="browser",
        seat_id="seat-a",
    )
    d_b = orch.safety_gate.evaluate(
        "checkout",
        "https://example.com/pay",
        surface="browser",
        seat_id="seat-b",
    )
    assert d_a.allowed is False
    assert d_b.allowed is False
    assert orch.get_seat_pause_state("seat-a").status == "paused"  # type: ignore[union-attr]
    assert orch.get_seat_pause_state("seat-b").status == "paused"  # type: ignore[union-attr]

    # Resume only seat-a; seat-b remains paused
    orch.resume_seat("seat-a")
    assert orch.get_seat_pause_state("seat-a").status == "resumed"  # type: ignore[union-attr]
    assert orch.get_seat_pause_state("seat-b").status == "paused"  # type: ignore[union-attr]

    # Abort only seat-a; seat-a is blocked, seat-c runs freely
    orch.abort_seat("seat-a", reason="user cancelled seat-a")
    aborted_decision = orch.safety_gate.evaluate(
        "click",
        "http://localhost:8080/home",
        surface="desktop",
        seat_id="seat-a",
    )
    assert aborted_decision.allowed is False
    assert aborted_decision.rule_id == "SEAT_ABORTED"
    assert orch.get_seat_pause_state("seat-a").status == "aborted"  # type: ignore[union-attr]

    sibling_decision = orch.safety_gate.evaluate(
        "click",
        "http://localhost:8080/home",
        surface="desktop",
        seat_id="seat-c",
    )
    assert sibling_decision.allowed is True
    assert orch.get_seat_pause_state("seat-b").status == "paused"  # type: ignore[union-attr]
    summary = orch.safety_gate.summary()
    assert summary["paused_seats"] == ["seat-b"]
    assert summary["aborted_seats"] == ["seat-a"]
