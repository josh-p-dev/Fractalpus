"""Behavioral and adversarial tests for SmartScript circuit-breaker half-open recovery probes."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.smartscripts.breaker_half_open_probe import (
    HalfOpenProbeReceipt,
    probe_breaker_half_open_recovery,
)
from fractalpus.smartscripts.breakers import (
    CircuitBreakerPolicy,
    SmartScriptCircuitBreaker,
)


def _open_breaker(cooldown_s: float = 30.0, opened_at_s: float = 100.0) -> SmartScriptCircuitBreaker:
    policy = CircuitBreakerPolicy(
        failure_threshold=1,
        cooldown_s=cooldown_s,
        half_open_success_threshold=1,
        demotion_open_cycles=5,
    )
    breaker = SmartScriptCircuitBreaker("bp2-test-skill", policy=policy)
    breaker.record_failure("upstream_timeout", now_s=opened_at_s)
    assert breaker.state == "open"
    return breaker


def test_recovery_transition_open_to_half_open_to_closed(tmp_path: Path) -> None:
    breaker = _open_breaker(cooldown_s=30.0, opened_at_s=100.0)
    state_file = tmp_path / "breaker_state.json"
    calls = 0

    def healthy_probe() -> bool:
        nonlocal calls
        calls += 1
        return True

    receipt = probe_breaker_half_open_recovery(
        breaker,
        healthy_probe,
        now_s=131.0,
        state_path=state_file,
    )

    assert isinstance(receipt, HalfOpenProbeReceipt)
    assert receipt.breaker_id == "bp2-test-skill"
    assert receipt.previous_state == "open"
    assert receipt.state == "closed"
    assert receipt.probe_executed is True
    assert receipt.recovered is True
    assert receipt.error is None
    assert calls == 1
    assert breaker.state == "closed"
    assert breaker.consecutive_failures == 0
    assert breaker.open_cycles == 0

    recent_states = [(t.from_state, t.to_state) for t in breaker.transitions[-2:]]
    assert recent_states == [("open", "half_open"), ("half_open", "closed")]

    persisted = json.loads(state_file.read_text(encoding="utf-8"))
    assert persisted["state"] == "closed"
    assert persisted["skill_id"] == "bp2-test-skill"


def test_flapping_probe_failure_retrips_open_with_escalated_backoff(tmp_path: Path) -> None:
    breaker = _open_breaker(cooldown_s=30.0, opened_at_s=100.0)
    state_file = tmp_path / "breaker_state.json"

    def failing_probe() -> bool:
        raise RuntimeError("dependency still unhealthy")

    receipt = breaker.probe_half_open_recovery(
        failing_probe,
        now_s=135.0,
        backoff_factor=2.5,
        max_cooldown_seconds=300.0,
        state_path=state_file,
    )

    assert receipt.previous_state == "open"
    assert receipt.state == "open"
    assert receipt.probe_executed is True
    assert receipt.recovered is False
    assert receipt.cooldown_seconds == 30.0
    assert receipt.next_cooldown_seconds == 75.0
    assert "RuntimeError" in (receipt.error or "")
    assert breaker.state == "open"
    assert breaker.policy.cooldown_s == 75.0
    assert breaker.opened_at_s == 135.0

    recent_states = [(t.from_state, t.to_state) for t in breaker.transitions[-2:]]
    assert recent_states == [("open", "half_open"), ("half_open", "open")]

    persisted = json.loads(state_file.read_text(encoding="utf-8"))
    assert persisted["state"] == "open"
    assert persisted["policy"]["cooldown_s"] == 75.0


def test_probe_rejected_before_cooldown_expiry_without_executing_callable() -> None:
    breaker = _open_breaker(cooldown_s=60.0, opened_at_s=200.0)
    executed = False

    def should_not_run() -> bool:
        nonlocal executed
        executed = True
        return True

    receipt = probe_breaker_half_open_recovery(breaker, should_not_run, now_s=259.9)

    assert receipt.previous_state == "open"
    assert receipt.state == "open"
    assert receipt.probe_executed is False
    assert receipt.recovered is False
    assert receipt.cooldown_seconds == 60.0
    assert receipt.next_cooldown_seconds == 60.0
    assert receipt.error == "cooldown_not_elapsed"
    assert executed is False
    assert breaker.state == "open"
