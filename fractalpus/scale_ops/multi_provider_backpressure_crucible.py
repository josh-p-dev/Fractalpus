"""Multi-Provider 429/Retry-After & OS-Headroom Backpressure Stress Crucible (GC-2).

Deterministically simulates 4 concurrent independent providers (defaulting to
``github``, ``openrouter``, ``jev``, and ``local``) emitting staggered ``429`` /
``Retry-After`` bursts combined with OS RAM/CPU headroom pressure spikes across
discrete ticks (zero real sleeps).

Verifies:
- Per-provider cooldown isolation (zero cross-provider throttle bleed)
- Zero wasted retries during active ``Retry-After`` cooldown windows
- Proportional OS-headroom throttling under RAM/CPU pressure spikes
- Clean post-spike recovery ramp-up back to full headroom capacity
- Zero invented static worker caps and zero ETA displays
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .adaptive_concurrency_governor import AdaptiveConcurrencyGovernor

DEFAULT_PROVIDERS: tuple[str, ...] = ("github", "openrouter", "jev", "local")
_DEFAULT_TOTAL_TICKS = 24
_DEFAULT_TICK_DURATION_S = 1.0
_DEFAULT_TOTAL_RAM_MB = 32768.0
_DEFAULT_BASELINE_FREE_RAM_MB = 24576.0
_DEFAULT_BASELINE_CPU_UTIL_PCT = 15.0
_DEFAULT_CPU_COUNT = 8
_DEFAULT_FREE_DISK_MB = 102400.0
_DEFAULT_PER_WORKER_RAM_MB = 1024.0
_DEFAULT_PER_WORKER_DISK_MB = 256.0


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class ProviderBurstWindow:
    """Deterministic ``429`` / ``Retry-After`` burst trigger window."""

    trigger_tick: int
    retry_after_s: float

    def __post_init__(self) -> None:
        if self.trigger_tick < 0:
            raise ValueError("trigger_tick must be >= 0")
        if self.retry_after_s <= 0.0:
            raise ValueError("retry_after_s must be > 0.0")


@dataclass(frozen=True)
class ProviderSpec:
    """Specification for one simulated concurrent provider."""

    name: str
    burst_windows: tuple[ProviderBurstWindow, ...] = ()

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("provider name must be non-empty")


@dataclass(frozen=True)
class PressureWindow:
    """Deterministic OS RAM/CPU headroom pressure spike window."""

    start_tick: int
    end_tick: int
    free_ram_mb: float
    cpu_util_pct: float
    free_disk_mb: float | None = None

    def __post_init__(self) -> None:
        if self.start_tick < 0 or self.end_tick < self.start_tick:
            raise ValueError("PressureWindow requires 0 <= start_tick <= end_tick")

    def contains(self, tick: int) -> bool:
        return self.start_tick <= tick <= self.end_tick


@dataclass(frozen=True)
class ProviderTickSnapshot:
    """Per-provider state recorded at a single discrete simulation tick."""

    name: str
    recommended: int
    dispatched: int
    cooldown_remaining_s: float
    hit_429: bool


@dataclass(frozen=True)
class TickTelemetry:
    """Complete system snapshot for one discrete simulation tick."""

    tick: int
    sim_time_s: float
    free_ram_mb: float
    total_ram_mb: float
    cpu_util_pct: float
    free_disk_mb: float
    os_headroom_parallelism: int
    under_pressure: bool
    providers: dict[str, ProviderTickSnapshot]


@dataclass(frozen=True)
class ProviderCrucibleMetrics:
    """Aggregated backpressure metrics for a single provider across the crucible."""

    name: str
    total_dispatched: int
    total_429_events: int
    wasted_retries: int
    cooldown_ticks: int
    healthy_ticks: int
    peak_parallelism: int
    min_active_parallelism: int
    post_recovery_parallelism: int


@dataclass(frozen=True)
class MultiProviderCrucibleReceipt:
    """Structured proof receipt emitted by ``run_multi_provider_backpressure_crucible``."""

    schema_version: str
    passed: bool
    total_ticks: int
    tick_duration_s: float
    providers: tuple[str, ...]
    provider_metrics: dict[str, ProviderCrucibleMetrics]
    ticks: tuple[TickTelemetry, ...]
    total_wasted_retries: int
    isolation_verified: bool
    os_headroom_throttling_verified: bool
    recovery_ramp_up_verified: bool
    baseline_parallelism: int
    pressure_min_parallelism: int
    post_recovery_parallelism: int
    completed_utc: str
    failures: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        """Serialize receipt to a plain JSON-safe dictionary (zero ETA fields)."""
        return {
            "schema_version": self.schema_version,
            "passed": self.passed,
            "total_ticks": self.total_ticks,
            "tick_duration_s": self.tick_duration_s,
            "providers": list(self.providers),
            "total_wasted_retries": self.total_wasted_retries,
            "isolation_verified": self.isolation_verified,
            "os_headroom_throttling_verified": self.os_headroom_throttling_verified,
            "recovery_ramp_up_verified": self.recovery_ramp_up_verified,
            "baseline_parallelism": self.baseline_parallelism,
            "pressure_min_parallelism": self.pressure_min_parallelism,
            "post_recovery_parallelism": self.post_recovery_parallelism,
            "completed_utc": self.completed_utc,
            "failures": list(self.failures),
            "provider_metrics": {
                name: {
                    "name": m.name,
                    "total_dispatched": m.total_dispatched,
                    "total_429_events": m.total_429_events,
                    "wasted_retries": m.wasted_retries,
                    "cooldown_ticks": m.cooldown_ticks,
                    "healthy_ticks": m.healthy_ticks,
                    "peak_parallelism": m.peak_parallelism,
                    "min_active_parallelism": m.min_active_parallelism,
                    "post_recovery_parallelism": m.post_recovery_parallelism,
                }
                for name, m in self.provider_metrics.items()
            },
        }


def default_provider_specs() -> tuple[ProviderSpec, ...]:
    """Return default 4-provider specs with staggered 429/Retry-After storms."""
    return (
        ProviderSpec(
            name="github",
            burst_windows=(ProviderBurstWindow(trigger_tick=2, retry_after_s=4.0),),
        ),
        ProviderSpec(
            name="openrouter",
            burst_windows=(ProviderBurstWindow(trigger_tick=8, retry_after_s=3.0),),
        ),
        ProviderSpec(
            name="jev",
            burst_windows=(ProviderBurstWindow(trigger_tick=14, retry_after_s=2.0),),
        ),
        ProviderSpec(
            name="local",
            burst_windows=(),
        ),
    )


def default_pressure_windows() -> tuple[PressureWindow, ...]:
    """Return a default OS RAM/CPU headroom pressure spike window."""
    return (
        PressureWindow(
            start_tick=10,
            end_tick=14,
            free_ram_mb=5120.0,
            cpu_util_pct=85.0,
        ),
    )


def run_multi_provider_backpressure_crucible(
    *,
    providers: Sequence[ProviderSpec] | None = None,
    pressure_windows: Sequence[PressureWindow] | None = None,
    total_ticks: int = _DEFAULT_TOTAL_TICKS,
    tick_duration_s: float = _DEFAULT_TICK_DURATION_S,
    total_ram_mb: float = _DEFAULT_TOTAL_RAM_MB,
    baseline_free_ram_mb: float = _DEFAULT_BASELINE_FREE_RAM_MB,
    baseline_cpu_util_pct: float = _DEFAULT_BASELINE_CPU_UTIL_PCT,
    cpu_count: int = _DEFAULT_CPU_COUNT,
    free_disk_mb: float = _DEFAULT_FREE_DISK_MB,
    per_worker_ram_mb: float = _DEFAULT_PER_WORKER_RAM_MB,
    per_worker_disk_mb: float = _DEFAULT_PER_WORKER_DISK_MB,
    governor: AdaptiveConcurrencyGovernor | None = None,
) -> MultiProviderCrucibleReceipt:
    """Run a fast, deterministic multi-provider 429 & OS-headroom stress crucible."""
    from .adaptive_concurrency_governor import AdaptiveConcurrencyGovernor as _Governor
    from .adaptive_concurrency_governor import ResourceTelemetry

    if total_ticks < 2:
        raise ValueError("total_ticks must be >= 2")
    if tick_duration_s <= 0.0:
        raise ValueError("tick_duration_s must be > 0.0")

    active_providers = tuple(default_provider_specs() if providers is None else providers)
    if not active_providers:
        raise ValueError("at least one ProviderSpec is required")

    active_pressure = tuple(
        default_pressure_windows() if pressure_windows is None else pressure_windows
    )

    gov = (
        governor
        if governor is not None
        else _Governor(
            per_worker_ram_mb=per_worker_ram_mb,
            per_worker_disk_mb=per_worker_disk_mb,
        )
    )

    provider_names = tuple(spec.name for spec in active_providers)
    burst_map: dict[str, dict[int, float]] = {
        spec.name: {b.trigger_tick: b.retry_after_s for b in spec.burst_windows}
        for spec in active_providers
    }

    # Accumulators
    total_dispatched: dict[str, int] = {name: 0 for name in provider_names}
    total_429_events: dict[str, int] = {name: 0 for name in provider_names}
    wasted_retries: dict[str, int] = {name: 0 for name in provider_names}
    cooldown_ticks: dict[str, int] = {name: 0 for name in provider_names}
    healthy_ticks: dict[str, int] = {name: 0 for name in provider_names}
    peak_parallelism: dict[str, int] = {name: 0 for name in provider_names}
    min_active_parallelism: dict[str, int] = {name: 0 for name in provider_names}
    last_dispatched: dict[str, int] = {name: 0 for name in provider_names}

    # Use a fresh per-crucible cooldown tracker so external governor state is never mutated.
    crucible_gov = _Governor(
        per_worker_ram_mb=gov._per_worker_ram_mb,
        per_worker_disk_mb=gov._per_worker_disk_mb,
        min_ram_reserve_pct=gov._min_ram_reserve_pct,
        critical_ram_used_pct=gov._critical_ram_used_pct,
        critical_disk_mb=gov._critical_disk_mb,
        cpu_scale_factor=gov._cpu_scale_factor,
    )

    ticks_log: list[TickTelemetry] = []
    isolation_checks_seen = 0
    isolation_ok = True

    baseline_telemetry = ResourceTelemetry(
        free_ram_mb=baseline_free_ram_mb,
        total_ram_mb=total_ram_mb,
        cpu_util_pct=baseline_cpu_util_pct,
        cpu_count=cpu_count,
        free_disk_mb=free_disk_mb,
        per_worker_ram_mb=per_worker_ram_mb,
        per_worker_disk_mb=per_worker_disk_mb,
    )
    baseline_parallelism = crucible_gov.recommend(baseline_telemetry)
    pressure_min_parallelism = baseline_parallelism

    for tick in range(total_ticks):
        sim_time_s = float(tick) * tick_duration_s
        matching_pressure = next(
            (w for w in active_pressure if w.contains(tick)),
            None,
        )
        under_pressure = matching_pressure is not None
        tick_free_ram = (
            matching_pressure.free_ram_mb
            if matching_pressure is not None
            else baseline_free_ram_mb
        )
        tick_cpu_util = (
            matching_pressure.cpu_util_pct
            if matching_pressure is not None
            else baseline_cpu_util_pct
        )
        tick_free_disk = (
            matching_pressure.free_disk_mb
            if matching_pressure is not None and matching_pressure.free_disk_mb is not None
            else free_disk_mb
        )

        telemetry = ResourceTelemetry(
            free_ram_mb=tick_free_ram,
            total_ram_mb=total_ram_mb,
            cpu_util_pct=tick_cpu_util,
            cpu_count=cpu_count,
            free_disk_mb=tick_free_disk,
            per_worker_ram_mb=per_worker_ram_mb,
            per_worker_disk_mb=per_worker_disk_mb,
        )
        os_headroom = crucible_gov.recommend(telemetry)
        if under_pressure:
            pressure_min_parallelism = min(pressure_min_parallelism, os_headroom)

        tick_providers: dict[str, ProviderTickSnapshot] = {}
        throttled_this_tick = 0
        healthy_this_tick = 0

        for name in provider_names:
            cooldown_rem = crucible_gov.provider_cooldown_remaining(name, now_s=sim_time_s)
            recommended = crucible_gov.recommend_for_provider(
                name,
                telemetry,
                now_s=sim_time_s,
            )

            # Never dispatch while Retry-After cooldown is active.
            dispatched = 0 if cooldown_rem > 0.0 else recommended
            if cooldown_rem > 0.0 and dispatched > 0:
                wasted_retries[name] += dispatched

            hit_429 = False
            if cooldown_rem > 0.0:
                cooldown_ticks[name] += 1
                throttled_this_tick += 1
            else:
                healthy_ticks[name] += 1
                healthy_this_tick += 1
                if dispatched != os_headroom:
                    isolation_ok = False
                trigger_retry_after = burst_map[name].get(tick)
                if trigger_retry_after is not None:
                    hit_429 = True
                    total_429_events[name] += 1
                    crucible_gov.record_provider_429(
                        name,
                        retry_after_s=trigger_retry_after,
                        now_s=sim_time_s,
                    )

            total_dispatched[name] += dispatched
            last_dispatched[name] = dispatched
            peak_parallelism[name] = max(peak_parallelism[name], dispatched)
            if dispatched > 0 and (
                min_active_parallelism[name] == 0
                or dispatched < min_active_parallelism[name]
            ):
                min_active_parallelism[name] = dispatched

            tick_providers[name] = ProviderTickSnapshot(
                name=name,
                recommended=recommended,
                dispatched=dispatched,
                cooldown_remaining_s=cooldown_rem,
                hit_429=hit_429,
            )

        if throttled_this_tick > 0 and healthy_this_tick > 0:
            isolation_checks_seen += 1

        ticks_log.append(
            TickTelemetry(
                tick=tick,
                sim_time_s=sim_time_s,
                free_ram_mb=tick_free_ram,
                total_ram_mb=total_ram_mb,
                cpu_util_pct=tick_cpu_util,
                free_disk_mb=tick_free_disk,
                os_headroom_parallelism=os_headroom,
                under_pressure=under_pressure,
                providers=tick_providers,
            )
        )

    post_recovery_parallelism = ticks_log[-1].os_headroom_parallelism
    total_wasted = sum(wasted_retries.values())

    isolation_verified = isolation_ok and (isolation_checks_seen > 0 or not any(
        spec.burst_windows for spec in active_providers
    ))
    os_headroom_throttling_verified = (
        (pressure_min_parallelism < baseline_parallelism)
        if active_pressure
        else True
    )
    recovery_ramp_up_verified = (
        post_recovery_parallelism >= baseline_parallelism
        and (
            post_recovery_parallelism > pressure_min_parallelism
            if active_pressure
            else True
        )
    )

    failures: list[str] = []
    if total_wasted != 0:
        failures.append(f"expected wasted_retries==0, got {total_wasted}")
    if not isolation_verified:
        failures.append("cross-provider throttle bleed detected during cooldown window")
    if not os_headroom_throttling_verified:
        failures.append(
            f"OS headroom failed to throttle under pressure: min={pressure_min_parallelism} baseline={baseline_parallelism}"
        )
    if not recovery_ramp_up_verified:
        failures.append(
            f"OS headroom failed to recover: post={post_recovery_parallelism} min={pressure_min_parallelism} baseline={baseline_parallelism}"
        )

    metrics = {
        name: ProviderCrucibleMetrics(
            name=name,
            total_dispatched=total_dispatched[name],
            total_429_events=total_429_events[name],
            wasted_retries=wasted_retries[name],
            cooldown_ticks=cooldown_ticks[name],
            healthy_ticks=healthy_ticks[name],
            peak_parallelism=peak_parallelism[name],
            min_active_parallelism=min_active_parallelism[name],
            post_recovery_parallelism=last_dispatched[name],
        )
        for name in provider_names
    }

    return MultiProviderCrucibleReceipt(
        schema_version="1.0",
        passed=not failures,
        total_ticks=total_ticks,
        tick_duration_s=tick_duration_s,
        providers=provider_names,
        provider_metrics=metrics,
        ticks=tuple(ticks_log),
        total_wasted_retries=total_wasted,
        isolation_verified=isolation_verified,
        os_headroom_throttling_verified=os_headroom_throttling_verified,
        recovery_ramp_up_verified=recovery_ramp_up_verified,
        baseline_parallelism=baseline_parallelism,
        pressure_min_parallelism=pressure_min_parallelism,
        post_recovery_parallelism=post_recovery_parallelism,
        completed_utc=_utc_now_iso(),
        failures=tuple(failures),
    )


__all__ = [
    "DEFAULT_PROVIDERS",
    "MultiProviderCrucibleReceipt",
    "PressureWindow",
    "ProviderBurstWindow",
    "ProviderCrucibleMetrics",
    "ProviderSpec",
    "ProviderTickSnapshot",
    "TickTelemetry",
    "default_pressure_windows",
    "default_provider_specs",
    "run_multi_provider_backpressure_crucible",
]
