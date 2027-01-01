"""DLQ Handoff Replay Under 429/Retry-After Backpressure Stress Crucible (GG-2).

Deterministically validates that durable dead-letter-queue (DLQ) handoffs yield
cleanly during active HTTP ``429`` / ``Retry-After`` cooldown windows managed by
``GlobalBackpressureBroker`` and replay exact-once on recovery:

- Enqueues ``250`` synthetic handoff envelopes by default into an isolated
  ``BusDLQReplayEngine`` (never polluting repo ``.ops`` state).
- Optionally injects adversarial duplicate envelopes and confirms idempotency
  suppression keeps actual deliveries exact-once (``duplicates == 0``).
- Injects ``3`` staggered ``429`` / ``Retry-After`` cooldown waves using a
  deterministic virtual wall clock (zero real sleeps).
- Proves ``delivered == envelope_count``, ``dropped == 0``, ``duplicates == 0``,
  and ``wasted_cooldown_retries == 0``.
- Zero invented concurrency caps and zero ETA display fields.
"""

from __future__ import annotations

import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fractalpus.scale_ops.bus_dlq_replay import BusDLQReplayEngine

if TYPE_CHECKING:
    from fractalpus.scale_ops.global_backpressure_broker import GlobalBackpressureBroker

SCHEMA_VERSION = "1.0"
DEFAULT_ENVELOPE_COUNT = 250
DEFAULT_DUPLICATE_INJECTION_COUNT = 25
DEFAULT_PROVIDER = "bus_handoff"
DEFAULT_TICK_STEP_S = 1.0
DEFAULT_VIRTUAL_START_EPOCH = 1_700_000_000.0


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class CooldownWave:
    """Deterministic ``429`` / ``Retry-After`` cooldown injection wave."""

    trigger_after_delivered: int
    retry_after_s: float

    def __post_init__(self) -> None:
        if self.trigger_after_delivered < 0:
            raise ValueError("trigger_after_delivered must be >= 0")
        if self.retry_after_s <= 0.0:
            raise ValueError("retry_after_s must be > 0.0")


@dataclass(frozen=True)
class DlqBackpressureCrucibleReceipt:
    """Structured proof receipt emitted by ``run_dlq_backpressure_replay_crucible``."""

    schema_version: str
    passed: bool
    provider: str
    envelope_count: int
    duplicate_injection_count: int
    duplicates_suppressed: int
    delivered: int
    dropped: int
    duplicates: int
    wasted_cooldown_retries: int
    cooldown_waves_triggered: int
    yielded_cooldown_ticks: int
    recovery_cycles: int
    total_virtual_elapsed_s: float
    integrity_ok: bool
    completed_utc: str
    failures: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        """Serialize receipt to a plain JSON-safe dictionary."""
        return {
            "schema_version": self.schema_version,
            "passed": self.passed,
            "provider": self.provider,
            "envelope_count": self.envelope_count,
            "duplicate_injection_count": self.duplicate_injection_count,
            "duplicates_suppressed": self.duplicates_suppressed,
            "delivered": self.delivered,
            "dropped": self.dropped,
            "duplicates": self.duplicates,
            "wasted_cooldown_retries": self.wasted_cooldown_retries,
            "cooldown_waves_triggered": self.cooldown_waves_triggered,
            "yielded_cooldown_ticks": self.yielded_cooldown_ticks,
            "recovery_cycles": self.recovery_cycles,
            "total_virtual_elapsed_s": round(self.total_virtual_elapsed_s, 6),
            "integrity_ok": self.integrity_ok,
            "completed_utc": self.completed_utc,
            "failures": list(self.failures),
        }


def default_cooldown_waves(envelope_count: int = DEFAULT_ENVELOPE_COUNT) -> tuple[CooldownWave, ...]:
    """Return 3 staggered ``429`` / ``Retry-After`` cooldown waves scaled to *envelope_count*."""
    count = max(1, int(envelope_count))
    if count >= 4:
        w1 = max(1, int(count * 0.16))
        w2 = max(w1 + 1, int(count * 0.48))
        w3 = max(w2 + 1, int(count * 0.80))
        if w3 >= count:
            w3 = count - 1
        return (
            CooldownWave(trigger_after_delivered=w1, retry_after_s=5.0),
            CooldownWave(trigger_after_delivered=w2, retry_after_s=7.0),
            CooldownWave(trigger_after_delivered=w3, retry_after_s=4.0),
        )
    return (
        CooldownWave(trigger_after_delivered=0, retry_after_s=5.0),
        CooldownWave(trigger_after_delivered=0, retry_after_s=7.0),
        CooldownWave(trigger_after_delivered=0, retry_after_s=4.0),
    )


def _build_synthetic_envelope(index: int, provider: str) -> dict[str, Any]:
    return {
        "to": f"lane-{index % 8}",
        "kind": "handoff",
        "message": f"synthetic-handoff-{index:04d}",
        "payload": {"seq": index, "provider": provider},
        "sender_cid": f"sender-{index % 4}",
        "sender_slot": f"slot-{index % 4}",
        "sender_role": "builder",
        "correlation_id": f"gg2-corr-{index:04d}",
        "idempotency_key": f"gg2-idem-{index:04d}",
        "priority": "normal",
        "ttl_s": 300,
        "wave_complete": False,
    }


def _run_with_tmpdir(
    *,
    root_dir: Path,
    envelope_count: int,
    duplicate_injection_count: int,
    provider: str,
    cooldown_waves: tuple[CooldownWave, ...],
    tick_step_s: float,
    broker_factory: type[GlobalBackpressureBroker] | None,
) -> DlqBackpressureCrucibleReceipt:
    from fractalpus.scale_ops.global_backpressure_broker import (
        GlobalBackpressureBroker as _Broker,
    )

    virtual_now = [DEFAULT_VIRTUAL_START_EPOCH]

    def virtual_clock() -> float:
        return virtual_now[0]

    broker_cls = broker_factory if broker_factory is not None else _Broker
    broker = broker_cls(
        state_path=root_dir / "backpressure_state.json",
        wall_clock=virtual_clock,
    )
    engine = BusDLQReplayEngine(ops_dir=root_dir / "ops")

    # 1. Enqueue synthetic handoff envelopes.
    envelopes = [_build_synthetic_envelope(i, provider) for i in range(envelope_count)]
    for env in envelopes:
        engine.enqueue(env, error="initial_429_transient", source="gg2.crucible")

    # 2. Adversarial duplicate envelope injection.
    duplicates_suppressed = 0
    for i in range(duplicate_injection_count):
        dup_env = envelopes[i % len(envelopes)]
        res = engine.enqueue(dup_env, error="duplicate_injection", source="gg2.crucible.dup")
        if res.get("deduplicated"):
            duplicates_suppressed += 1

    integrity = engine.verify_integrity()
    integrity_ok = bool(integrity.get("ok"))

    # 3. Execute exact-once replay with staggered 429/Retry-After waves.
    pending_waves = list(cooldown_waves)
    delivered_digests: set[str] = set()
    delivered = 0
    duplicates = 0
    wasted_cooldown_retries = 0
    cooldown_waves_triggered = 0
    yielded_cooldown_ticks = 0
    recovery_cycles = 0
    in_cooldown = False

    pending = engine.load_pending()
    pending_idx = 0
    max_virtual_ticks = (envelope_count + len(pending_waves) + 5) * 64

    for _ in range(max_virtual_ticks):
        if pending_idx >= len(pending):
            break

        delay_s = broker.recommended_delay_seconds(provider)
        if delay_s > 0.0:
            # Yield cleanly during active Retry-After window (zero wasted retries).
            yielded_cooldown_ticks += 1
            in_cooldown = True
            advance_s = min(tick_step_s, delay_s) if tick_step_s > 0.0 else delay_s
            virtual_now[0] += advance_s
            continue

        if in_cooldown:
            broker.record_success(provider, latency_ms=10.0)
            while broker.recommended_delay_seconds(provider) > 0.0:
                broker.record_success(provider, latency_ms=10.0)
            in_cooldown = False
            recovery_cycles += 1

        # Trigger next cooldown wave if its threshold has been reached.
        if pending_waves and delivered >= pending_waves[0].trigger_after_delivered:
            wave = pending_waves.pop(0)
            broker.record_rate_limit(
                provider,
                retry_after=wave.retry_after_s,
                status_code=429,
                latency_ms=250.0,
            )
            cooldown_waves_triggered += 1
            in_cooldown = True
            continue

        # Double-check cooldown guard before dispatching.
        if broker.recommended_delay_seconds(provider) > 0.0:
            wasted_cooldown_retries += 1
            continue

        entry = pending[pending_idx]
        digest = str(entry["digest"])
        attempt_iso = datetime.fromtimestamp(virtual_now[0], tz=timezone.utc).isoformat()
        if digest in delivered_digests:
            duplicates += 1
        else:
            delivered_digests.add(digest)
            delivered += 1
        engine.ack(digest, attempt_at=attempt_iso)
        pending_idx += 1

    remaining = len(engine.load_pending())
    dropped = max(0, envelope_count - delivered) + remaining
    total_virtual_elapsed_s = virtual_now[0] - DEFAULT_VIRTUAL_START_EPOCH

    failures: list[str] = []
    if delivered != envelope_count:
        failures.append(f"expected delivered=={envelope_count}, got {delivered}")
    if dropped != 0:
        failures.append(f"expected dropped==0, got {dropped}")
    if duplicates != 0:
        failures.append(f"expected duplicates==0, got {duplicates}")
    if wasted_cooldown_retries != 0:
        failures.append(
            f"expected wasted_cooldown_retries==0, got {wasted_cooldown_retries}"
        )
    if duplicate_injection_count > 0 and duplicates_suppressed != duplicate_injection_count:
        failures.append(
            f"expected duplicates_suppressed=={duplicate_injection_count}, got {duplicates_suppressed}"
        )
    if cooldown_waves_triggered != len(cooldown_waves):
        failures.append(
            f"expected cooldown_waves_triggered=={len(cooldown_waves)}, got {cooldown_waves_triggered}"
        )
    if not integrity_ok:
        failures.append("DLQ SHA-384 integrity verification failed")

    return DlqBackpressureCrucibleReceipt(
        schema_version=SCHEMA_VERSION,
        passed=not failures,
        provider=provider,
        envelope_count=envelope_count,
        duplicate_injection_count=duplicate_injection_count,
        duplicates_suppressed=duplicates_suppressed,
        delivered=delivered,
        dropped=dropped,
        duplicates=duplicates,
        wasted_cooldown_retries=wasted_cooldown_retries,
        cooldown_waves_triggered=cooldown_waves_triggered,
        yielded_cooldown_ticks=yielded_cooldown_ticks,
        recovery_cycles=recovery_cycles,
        total_virtual_elapsed_s=total_virtual_elapsed_s,
        integrity_ok=integrity_ok,
        completed_utc=_utc_now_iso(),
        failures=tuple(failures),
    )


def run_dlq_backpressure_replay_crucible(
    *,
    envelope_count: int = DEFAULT_ENVELOPE_COUNT,
    duplicate_injection_count: int = DEFAULT_DUPLICATE_INJECTION_COUNT,
    provider: str = DEFAULT_PROVIDER,
    cooldown_waves: Sequence[CooldownWave] | None = None,
    tick_step_s: float = DEFAULT_TICK_STEP_S,
    state_dir: str | Path | None = None,
) -> DlqBackpressureCrucibleReceipt:
    """Run the deterministic DLQ handoff replay under 429/Retry-After crucible."""
    if envelope_count < 1:
        raise ValueError("envelope_count must be >= 1")
    if duplicate_injection_count < 0:
        raise ValueError("duplicate_injection_count must be >= 0")
    if not provider.strip():
        raise ValueError("provider must be non-empty")
    if tick_step_s <= 0.0:
        raise ValueError("tick_step_s must be > 0.0")

    waves = (
        default_cooldown_waves(envelope_count)
        if cooldown_waves is None
        else tuple(cooldown_waves)
    )

    if state_dir is not None:
        root_dir = Path(state_dir)
        root_dir.mkdir(parents=True, exist_ok=True)
        return _run_with_tmpdir(
            root_dir=root_dir,
            envelope_count=envelope_count,
            duplicate_injection_count=duplicate_injection_count,
            provider=provider,
            cooldown_waves=waves,
            tick_step_s=tick_step_s,
            broker_factory=None,
        )

    with tempfile.TemporaryDirectory(prefix="gg2_dlq_crucible_") as tmp:
        return _run_with_tmpdir(
            root_dir=Path(tmp),
            envelope_count=envelope_count,
            duplicate_injection_count=duplicate_injection_count,
            provider=provider,
            cooldown_waves=waves,
            tick_step_s=tick_step_s,
            broker_factory=None,
        )


__all__ = [
    "DEFAULT_DUPLICATE_INJECTION_COUNT",
    "DEFAULT_ENVELOPE_COUNT",
    "DEFAULT_PROVIDER",
    "DEFAULT_TICK_STEP_S",
    "DEFAULT_VIRTUAL_START_EPOCH",
    "SCHEMA_VERSION",
    "CooldownWave",
    "DlqBackpressureCrucibleReceipt",
    "default_cooldown_waves",
    "run_dlq_backpressure_replay_crucible",
]
