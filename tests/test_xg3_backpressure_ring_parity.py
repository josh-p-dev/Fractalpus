"""Parity and hygiene tests for fractalpus-native/wire_mesh/backpressure_ring.blood."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BLOOD_FILE = REPO_ROOT / "fractalpus-native" / "wire_mesh" / "backpressure_ring.blood"

FORBIDDEN_CAP_TOKENS: tuple[str, ...] = (
    "HARD_CAP_",
    "MAX_WORKERS",
    "MAX_INFLIGHT",
    "MAX_TABS",
)

REQUIRED_PUBLIC_ITEMS: tuple[str, ...] = (
    "pub struct PressureSignal",
    "pub enum BackpressureState",
    "pub struct RingBackpressureState",
    "pub fn initial_state",
    "pub fn evaluate_backpressure",
    "pub fn should_admit",
    "pub fn recommended_delay_ms",
)

REQUIRED_STATES: tuple[str, ...] = ("Steady", "Throttle", "Backoff", "Pause")

_DRIVE_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:\\")
_MAC_HOME_RE = re.compile(r"/Users/[A-Za-z0-9._-]+/")
_LINUX_HOME_RE = re.compile(r"/home/[A-Za-z0-9._-]+/")
_TEST_FN_RE = re.compile(r"pub\s+fn\s+test_[A-Za-z0-9_]*\s*\([^)]*\)\s*->\s*u8")


class BackpressureState(StrEnum):
    """Reference parity enum mirroring wire_mesh.backpressure_ring.BackpressureState."""

    STEADY = "Steady"
    THROTTLE = "Throttle"
    BACKOFF = "Backoff"
    PAUSE = "Pause"


@dataclass(frozen=True)
class PressureSignal:
    """Reference parity signal mirroring wire_mesh.backpressure_ring.PressureSignal."""

    mem_used_ratio: float
    queue_latency_ms: float
    target_latency_ms: float
    retry_after_ms: int
    rate_limited: bool


@dataclass(frozen=True)
class RingBackpressureState:
    """Reference parity state mirroring wire_mesh.backpressure_ring.RingBackpressureState."""

    state: BackpressureState
    throttle_factor: float
    healthy_streak: int
    pressure_streak: int
    last_retry_after_ms: int


def initial_state() -> RingBackpressureState:
    """Return the initial healthy steady state."""
    return RingBackpressureState(
        state=BackpressureState.STEADY,
        throttle_factor=1.0,
        healthy_streak=0,
        pressure_streak=0,
        last_retry_after_ms=0,
    )


def evaluate_backpressure(
    prev: RingBackpressureState,
    signal: PressureSignal,
    mem_high: float,
    mem_low: float,
    recovery_ticks: int,
) -> RingBackpressureState:
    """Evaluate next backpressure state with hysteresis and zero invented caps."""
    if signal.retry_after_ms > 0:
        return RingBackpressureState(
            state=BackpressureState.PAUSE,
            throttle_factor=0.0,
            healthy_streak=0,
            pressure_streak=prev.pressure_streak + 1,
            last_retry_after_ms=signal.retry_after_ms,
        )

    if signal.rate_limited:
        return RingBackpressureState(
            state=BackpressureState.BACKOFF,
            throttle_factor=max(0.1, min(prev.throttle_factor, 0.5) * 0.5),
            healthy_streak=0,
            pressure_streak=prev.pressure_streak + 1,
            last_retry_after_ms=prev.last_retry_after_ms,
        )

    high_latency = signal.target_latency_ms > 0.0 and signal.queue_latency_ms > signal.target_latency_ms
    high_mem = signal.mem_used_ratio >= mem_high
    if high_mem or high_latency:
        next_factor = max(0.25, prev.throttle_factor * 0.75)
        next_state = BackpressureState.BACKOFF if prev.pressure_streak >= 2 else BackpressureState.THROTTLE
        return RingBackpressureState(
            state=next_state,
            throttle_factor=next_factor,
            healthy_streak=0,
            pressure_streak=prev.pressure_streak + 1,
            last_retry_after_ms=0,
        )

    healthy_mem = signal.mem_used_ratio <= mem_low
    healthy_latency = signal.target_latency_ms <= 0.0 or signal.queue_latency_ms <= signal.target_latency_ms
    if healthy_mem and healthy_latency:
        streak = prev.healthy_streak + 1
        if prev.state == BackpressureState.STEADY:
            return RingBackpressureState(
                state=BackpressureState.STEADY,
                throttle_factor=1.0,
                healthy_streak=streak,
                pressure_streak=0,
                last_retry_after_ms=0,
            )
        if streak >= max(1, recovery_ticks):
            step_up = min(1.0, max(0.25, prev.throttle_factor + 0.25))
            if prev.state == BackpressureState.PAUSE:
                next_state = BackpressureState.BACKOFF
            elif prev.state == BackpressureState.BACKOFF:
                next_state = BackpressureState.THROTTLE
            else:
                next_state = BackpressureState.STEADY
                step_up = 1.0
            return RingBackpressureState(
                state=next_state,
                throttle_factor=step_up,
                healthy_streak=0,
                pressure_streak=0,
                last_retry_after_ms=0,
            )
        return RingBackpressureState(
            state=prev.state,
            throttle_factor=prev.throttle_factor,
            healthy_streak=streak,
            pressure_streak=0,
            last_retry_after_ms=prev.last_retry_after_ms,
        )

    return RingBackpressureState(
        state=prev.state,
        throttle_factor=prev.throttle_factor,
        healthy_streak=0,
        pressure_streak=prev.pressure_streak,
        last_retry_after_ms=prev.last_retry_after_ms,
    )


def should_admit(state: RingBackpressureState) -> bool:
    """Return False only when the ring is paused."""
    return state.state != BackpressureState.PAUSE


def recommended_delay_ms(state: RingBackpressureState, signal: PressureSignal) -> int:
    """Compute a delay in ms derived strictly from Retry-After and observed latency."""
    if signal.retry_after_ms > 0:
        return signal.retry_after_ms
    if state.state == BackpressureState.PAUSE:
        return state.last_retry_after_ms
    if state.state == BackpressureState.STEADY:
        return 0
    base = max(signal.queue_latency_ms, signal.target_latency_ms, 0.0)
    return round(base * (1.0 - state.throttle_factor))


def _read_blood_source() -> str:
    assert BLOOD_FILE.is_file(), f"Missing Blood module: {BLOOD_FILE}"
    return BLOOD_FILE.read_text(encoding="utf-8")


def test_blood_file_exists_and_declares_namespace() -> None:
    source = _read_blood_source()
    assert "namespace wire_mesh.backpressure_ring" in source


def test_blood_test_syntax_hygiene() -> None:
    source = _read_blood_source()
    assert "#[test]" not in source
    assert "@test" not in source
    assert _TEST_FN_RE.search(source) is not None, (
        "Expected at least one `pub fn test_*() -> u8` function"
    )


def test_no_invented_caps_or_machine_local_paths() -> None:
    source = _read_blood_source()
    for token in FORBIDDEN_CAP_TOKENS:
        assert token not in source, f"Forbidden invented cap token found: {token}"
    assert _DRIVE_PATH_RE.search(source) is None, "Hardcoded Windows drive path found"
    assert _MAC_HOME_RE.search(source) is None, "Hardcoded macOS home path found"
    assert _LINUX_HOME_RE.search(source) is None, "Hardcoded Linux home path found"


def test_required_public_contracts() -> None:
    source = _read_blood_source()
    for item in REQUIRED_PUBLIC_ITEMS:
        assert item in source, f"Missing required public item: {item}"
    for variant in REQUIRED_STATES:
        assert variant in source, f"Missing BackpressureState variant: {variant}"


def test_reference_parity_transitions_and_hysteresis() -> None:
    state = initial_state()
    assert state.state == BackpressureState.STEADY
    assert should_admit(state) is True

    # High memory triggers Throttle.
    high_mem = PressureSignal(0.92, 10.0, 50.0, 0, False)
    state = evaluate_backpressure(state, high_mem, mem_high=0.85, mem_low=0.65, recovery_ticks=3)
    assert state.state == BackpressureState.THROTTLE
    assert 0.0 < state.throttle_factor < 1.0
    assert should_admit(state) is True
    assert recommended_delay_ms(state, high_mem) >= 0

    # Rate limit triggers Backoff.
    rate_limited = PressureSignal(0.50, 10.0, 50.0, 0, True)
    state = evaluate_backpressure(state, rate_limited, mem_high=0.85, mem_low=0.65, recovery_ticks=3)
    assert state.state == BackpressureState.BACKOFF
    assert should_admit(state) is True

    # Retry-After triggers Pause and blocks admission.
    retry_after = PressureSignal(0.50, 10.0, 50.0, 2500, True)
    state = evaluate_backpressure(state, retry_after, mem_high=0.85, mem_low=0.65, recovery_ticks=3)
    assert state.state == BackpressureState.PAUSE
    assert state.throttle_factor == 0.0
    assert should_admit(state) is False
    assert recommended_delay_ms(state, retry_after) == 2500

    # Hysteresis: two healthy ticks do not yet recover from Pause.
    healthy = PressureSignal(0.40, 10.0, 50.0, 0, False)
    for _ in range(2):
        state = evaluate_backpressure(state, healthy, mem_high=0.85, mem_low=0.65, recovery_ticks=3)
        assert state.state == BackpressureState.PAUSE

    # Third consecutive healthy tick steps Pause -> Backoff.
    state = evaluate_backpressure(state, healthy, mem_high=0.85, mem_low=0.65, recovery_ticks=3)
    assert state.state == BackpressureState.BACKOFF
    assert should_admit(state) is True

    # Smooth step-down through Throttle -> Steady across consecutive healthy ticks.
    for _ in range(3):
        state = evaluate_backpressure(state, healthy, mem_high=0.85, mem_low=0.65, recovery_ticks=3)
    assert state.state == BackpressureState.THROTTLE
    for _ in range(3):
        state = evaluate_backpressure(state, healthy, mem_high=0.85, mem_low=0.65, recovery_ticks=3)
    assert state.state == BackpressureState.STEADY
    assert state.throttle_factor == 1.0
    assert recommended_delay_ms(state, healthy) == 0
