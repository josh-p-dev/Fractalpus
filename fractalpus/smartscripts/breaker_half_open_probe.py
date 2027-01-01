"""Half-open auto-recovery probe for SmartScript circuit breakers.

Enforces single-probe recovery without blind timer auto-reset:
- Breakers never auto-close solely on wall-clock expiration.
- Before cooldown expiry, probes are rejected without executing the target callable.
- Once cooldown elapses, a single probe runs in ``half_open`` state:
  - Success transitions ``open -> half_open -> closed`` and restores cooldown.
  - Failure or exception immediately re-trips ``half_open -> open`` with escalated backoff.
- Optional state persistence uses ``fractalpus.fs_atomic.atomic_write_json``.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fractalpus.fs_atomic import atomic_write_json

if TYPE_CHECKING:
    from fractalpus.smartscripts.breakers import SmartScriptCircuitBreaker

__all__ = [
    "DEFAULT_BACKOFF_FACTOR",
    "DEFAULT_MAX_COOLDOWN_SECONDS",
    "HalfOpenProbeReceipt",
    "probe_breaker_half_open_recovery",
]

DEFAULT_BACKOFF_FACTOR = 2.0
DEFAULT_MAX_COOLDOWN_SECONDS = 3600.0


def _utc_iso(ts: float) -> str:
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _finite_ts(ts: float | None) -> float:
    if ts is None:
        return time.time()
    val = float(ts)
    return val if math.isfinite(val) else time.time()


def _safe_cooldown(value: float, fallback: float = 0.0) -> float:
    val = float(value)
    if not math.isfinite(val) or val < 0.0:
        return fallback
    return val


@dataclass(frozen=True)
class HalfOpenProbeReceipt:
    """Immutable receipt emitted by ``probe_breaker_half_open_recovery``."""

    breaker_id: str
    state: str
    previous_state: str
    probe_executed: bool
    recovered: bool
    cooldown_seconds: float
    next_cooldown_seconds: float
    error: str | None
    checked_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "breaker_id": self.breaker_id,
            "state": self.state,
            "previous_state": self.previous_state,
            "probe_executed": self.probe_executed,
            "recovered": self.recovered,
            "cooldown_seconds": self.cooldown_seconds,
            "next_cooldown_seconds": self.next_cooldown_seconds,
            "error": self.error,
            "checked_at": self.checked_at,
        }


def _persist_state(breaker: SmartScriptCircuitBreaker, state_path: Path | str | None) -> None:
    if state_path is None:
        return
    atomic_write_json(Path(state_path), breaker.snapshot())


def probe_breaker_half_open_recovery(
    breaker: SmartScriptCircuitBreaker,
    probe_fn: Callable[[], Any],
    *,
    now_s: float | None = None,
    backoff_factor: float = DEFAULT_BACKOFF_FACTOR,
    max_cooldown_seconds: float = DEFAULT_MAX_COOLDOWN_SECONDS,
    state_path: Path | str | None = None,
) -> HalfOpenProbeReceipt:
    """Attempt a single half-open recovery probe for ``breaker``.

    Never auto-closes a breaker solely because wall-clock cooldown elapsed;
    ``probe_fn`` must execute and succeed (return truthy or ``None`` without raising).
    """
    now = _finite_ts(now_s)
    checked_at = _utc_iso(now)
    previous_state = str(breaker.state)
    current_cooldown = _safe_cooldown(getattr(breaker.policy, "cooldown_s", 0.0))
    factor = float(backoff_factor)
    if not math.isfinite(factor) or factor < 1.0:
        factor = DEFAULT_BACKOFF_FACTOR
    max_cd = max(
        _safe_cooldown(max_cooldown_seconds, DEFAULT_MAX_COOLDOWN_SECONDS),
        current_cooldown,
    )

    if previous_state == "closed":
        receipt = HalfOpenProbeReceipt(
            breaker_id=breaker.skill_id,
            state="closed",
            previous_state=previous_state,
            probe_executed=False,
            recovered=False,
            cooldown_seconds=current_cooldown,
            next_cooldown_seconds=current_cooldown,
            error=None,
            checked_at=checked_at,
        )
        _persist_state(breaker, state_path)
        return receipt

    if previous_state == "demoted":
        receipt = HalfOpenProbeReceipt(
            breaker_id=breaker.skill_id,
            state="demoted",
            previous_state=previous_state,
            probe_executed=False,
            recovered=False,
            cooldown_seconds=current_cooldown,
            next_cooldown_seconds=current_cooldown,
            error="breaker_demoted",
            checked_at=checked_at,
        )
        _persist_state(breaker, state_path)
        return receipt

    if previous_state == "open":
        raw_cooldown = float(breaker.policy.cooldown_s)
        if math.isnan(raw_cooldown):
            receipt = HalfOpenProbeReceipt(
                breaker_id=breaker.skill_id,
                state="open",
                previous_state=previous_state,
                probe_executed=False,
                recovered=False,
                cooldown_seconds=current_cooldown,
                next_cooldown_seconds=current_cooldown,
                error="cooldown_not_elapsed",
                checked_at=checked_at,
            )
            _persist_state(breaker, state_path)
            return receipt

        opened_at = breaker.opened_at_s
        if opened_at is not None and math.isfinite(float(opened_at)):
            opened_at_f = float(opened_at)
            if now < opened_at_f:
                breaker.opened_at_s = now
                opened_at_f = now
            if (now - opened_at_f) < current_cooldown:
                receipt = HalfOpenProbeReceipt(
                    breaker_id=breaker.skill_id,
                    state="open",
                    previous_state=previous_state,
                    probe_executed=False,
                    recovered=False,
                    cooldown_seconds=current_cooldown,
                    next_cooldown_seconds=current_cooldown,
                    error="cooldown_not_elapsed",
                    checked_at=checked_at,
                )
                _persist_state(breaker, state_path)
                return receipt

        breaker.half_open_successes = 0
        breaker._record_transition("half_open", "half_open_probe_started", now_s=now)

    elif previous_state != "half_open":
        receipt = HalfOpenProbeReceipt(
            breaker_id=breaker.skill_id,
            state=previous_state,
            previous_state=previous_state,
            probe_executed=False,
            recovered=False,
            cooldown_seconds=current_cooldown,
            next_cooldown_seconds=current_cooldown,
            error=f"invalid_state:{previous_state}",
            checked_at=checked_at,
        )
        _persist_state(breaker, state_path)
        return receipt

    # Execute exactly one probe in half_open state.
    error_msg: str | None = None
    probe_ok = False
    try:
        outcome = probe_fn()
        if outcome is False:
            error_msg = "probe_returned_false"
            probe_ok = False
        else:
            probe_ok = True
    except Exception as exc:  # noqa: BLE001 - convert probe exceptions to re-trip
        error_msg = f"{type(exc).__name__}: {exc}"
        probe_ok = False

    if probe_ok:
        breaker.half_open_successes += 1
        breaker.consecutive_failures = 0
        breaker.open_cycles = 0
        breaker.half_open_successes = 0
        breaker.opened_at_s = None
        breaker.last_failure_reason = None
        breaker._record_transition("closed", "half_open_probe_succeeded", now_s=now)
        receipt = HalfOpenProbeReceipt(
            breaker_id=breaker.skill_id,
            state="closed",
            previous_state=previous_state,
            probe_executed=True,
            recovered=True,
            cooldown_seconds=current_cooldown,
            next_cooldown_seconds=current_cooldown,
            error=None,
            checked_at=checked_at,
        )
        _persist_state(breaker, state_path)
        return receipt

    # Probe failed: immediately re-trip half_open -> open with escalated backoff.
    next_cooldown = min(max_cd, current_cooldown * factor) if current_cooldown > 0.0 else min(max_cd, factor)
    breaker.consecutive_failures += 1
    breaker.open_cycles += 1
    breaker.half_open_successes = 0
    breaker.opened_at_s = now
    breaker.last_failure_reason = error_msg or "half_open_probe_failed"
    breaker.policy.cooldown_s = next_cooldown
    breaker._record_transition("open", breaker.last_failure_reason, now_s=now)
    receipt = HalfOpenProbeReceipt(
        breaker_id=breaker.skill_id,
        state="open",
        previous_state=previous_state,
        probe_executed=True,
        recovered=False,
        cooldown_seconds=current_cooldown,
        next_cooldown_seconds=next_cooldown,
        error=error_msg or "half_open_probe_failed",
        checked_at=checked_at,
    )
    _persist_state(breaker, state_path)
    return receipt
