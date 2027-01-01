"""Tests for ET-3 Global 429/Retry-After Adaptive Backpressure Broker."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.scale_ops.global_backpressure_broker import (
    GlobalBackpressureBroker,
    is_secondary_rate_limit_403,
)
from fractalpus.scale_ops.provider_backoff import ProviderBackoffManager


class _FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _RateLimitError(RuntimeError):
    def __init__(self, message: str, *, status_code: int = 429, headers: dict[str, str] | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.headers = headers or {}


def test_cross_instance_429_retry_after_and_bomless_json(tmp_path: Path) -> None:
    state_path = tmp_path / "backpressure_state.json"
    clock = _FakeClock()
    broker_a = GlobalBackpressureBroker(state_path=state_path, wall_clock=clock)
    broker_b = GlobalBackpressureBroker(state_path=state_path, wall_clock=clock)

    state = broker_a.record_response(
        "github",
        429,
        headers={"Retry-After": "5"},
    )
    assert state.consecutive_429s == 1
    assert state.retry_after_s == 5.0
    assert state.cooldown_until_utc

    raw_bytes = state_path.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf")
    parsed = json.loads(raw_bytes.decode("utf-8"))
    record = parsed["providers"]["github"]
    assert record["cooldown_until_utc"] == state.cooldown_until_utc
    assert record["retry_after_s"] == 5.0
    assert record["consecutive_429s"] == 1
    assert "ewma_latency_ms" in record

    # Sibling broker immediately advises waiting ~5s.
    assert broker_b.recommended_delay_seconds("github") == 5.0

    # Advancing clock shrinks remaining cooldown smoothly.
    clock.advance(2.0)
    assert broker_b.recommended_delay_seconds("github") == 5.0

    # Healthy 200 responses decay pacing delay strictly to 0.0ms.
    for _ in range(25):
        broker_b.record_response("github", 200, latency_ms=50.0)
    assert broker_a.recommended_delay_ms("github") == 0.0
    assert broker_a.get_state("github").pacing_delay_ms == 0.0
    assert broker_a.get_state("github").consecutive_429s == 0


def test_secondary_403_rate_limit_triggers_shared_cooldown(tmp_path: Path) -> None:
    state_path = tmp_path / "backpressure_state.json"
    clock = _FakeClock()
    broker_a = GlobalBackpressureBroker(state_path=state_path, wall_clock=clock)
    broker_b = GlobalBackpressureBroker(state_path=state_path, wall_clock=clock)

    assert is_secondary_rate_limit_403(403, body="You have exceeded a secondary rate limit.")
    assert is_secondary_rate_limit_403(403, headers={"X-RateLimit-Remaining": "0"})
    assert not is_secondary_rate_limit_403(403, body="Forbidden: missing scope")
    assert not is_secondary_rate_limit_403(200, body="secondary rate limit")

    state = broker_a.record_response(
        "github",
        403,
        headers={"Retry-After": "3"},
        body="You have exceeded a secondary rate limit.",
    )
    assert state.consecutive_429s == 1
    assert state.retry_after_s == 3.0
    assert broker_b.recommended_delay_seconds("github") == 3.0


def test_per_provider_isolation(tmp_path: Path) -> None:
    state_path = tmp_path / "backpressure_state.json"
    clock = _FakeClock()
    broker = GlobalBackpressureBroker(state_path=state_path, wall_clock=clock)

    broker.record_response("github", 429, headers={"Retry-After": "10"})
    assert broker.recommended_delay_seconds("github") == 10.0
    assert broker.recommended_delay_seconds("openrouter") == 0.0
    assert broker.recommended_delay_ms("openrouter") == 0.0


def test_ewma_latency_spike_and_decay_to_zero(tmp_path: Path) -> None:
    state_path = tmp_path / "backpressure_state.json"
    clock = _FakeClock()
    broker = GlobalBackpressureBroker(
        state_path=state_path,
        wall_clock=clock,
        latency_spike_threshold_ms=500.0,
        latency_pacing_factor=0.5,
        ewma_alpha=0.5,
    )

    spike_state = broker.record_response("openrouter", 200, latency_ms=1500.0)
    assert spike_state.ewma_latency_ms == 1500.0
    assert spike_state.pacing_delay_ms > 0.0
    assert broker.recommended_delay_ms("openrouter") > 0.0

    for _ in range(30):
        broker.record_response("openrouter", 200, latency_ms=40.0)

    final_state = broker.get_state("openrouter")
    assert final_state.ewma_latency_ms < 500.0
    assert final_state.pacing_delay_ms == 0.0
    assert broker.recommended_delay_ms("openrouter") == 0.0


def test_provider_backoff_manager_shared_broker_wiring(tmp_path: Path) -> None:
    state_path = tmp_path / "backpressure_state.json"
    clock = _FakeClock()
    sleeps_a: list[float] = []
    sleeps_b: list[float] = []

    def _sleep_b(seconds: float) -> None:
        sleeps_b.append(seconds)
        clock.advance(seconds)

    mgr_a = ProviderBackoffManager(
        clock=clock,
        wall_clock=clock,
        sleep_fn=sleeps_a.append,
        jitter_ratio=0.0,
        backpressure_state_path=state_path,
    )
    mgr_b = ProviderBackoffManager(
        clock=clock,
        wall_clock=clock,
        sleep_fn=_sleep_b,
        jitter_ratio=0.0,
        backpressure_state_path=state_path,
    )

    mgr_a.record_rate_limit("github", retry_after="4")
    assert mgr_b.next_delay_seconds("github") == 4.0
    assert mgr_b.next_delay_seconds("openrouter") == 0.0

    attempts = {"n": 0}

    def flaky_call() -> str:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise _RateLimitError(
                "secondary rate limit",
                status_code=403,
                headers={"Retry-After": "2"},
            )
        return "ok"

    result, receipt = mgr_b.execute_with_backoff("openrouter", flaky_call, max_attempts=3)
    assert result == "ok"
    assert receipt.succeeded is True
    assert receipt.attempts == 2
    assert receipt.retry_after_used is True
    assert sleeps_b == [2.0]
