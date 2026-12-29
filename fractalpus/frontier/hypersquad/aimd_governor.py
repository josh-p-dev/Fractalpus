"""Zero-Invented-Cap AIMD Backpressure Governor, 1..5-Turn Mind Lifecycle, and 1,000-Mind Benchmark."""

from __future__ import annotations

import time
import tracemalloc
from collections.abc import Callable
from dataclasses import dataclass, field


@dataclass(frozen=True)
class ResourceTelemetry:
    """Live resource and HTTP backpressure telemetry fed into the AIMD governor."""

    ram_available_ratio: float
    cpu_load_ratio: float
    http_429: bool = False
    retry_after_seconds: float = 0.0
    timestamp: float | None = None


@dataclass(frozen=True)
class AIMDDecision:
    """Structured concurrency decision emitted by the AIMD governor."""

    previous_concurrency: int
    new_concurrency: int
    action: str
    reason: str
    cooldown_until: float
    in_cooldown: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "previous_concurrency": self.previous_concurrency,
            "new_concurrency": self.new_concurrency,
            "action": self.action,
            "reason": self.reason,
            "cooldown_until": self.cooldown_until,
            "in_cooldown": self.in_cooldown,
        }


class AIMDBackpressureGovernor:
    """Uncapped AIMD concurrency governor driven strictly by RAM/CPU headroom and 429/Retry-After.

    There is intentionally NO arbitrary upper ceiling. Concurrency grows additively while
    RAM and CPU headroom remain healthy, halves multiplicatively on HTTP 429 or resource
    pressure, and honors Retry-After cooldown windows before resuming additive growth.
    """

    def __init__(
        self,
        *,
        initial_concurrency: int = 4,
        additive_step: int = 2,
        ram_pressure_floor: float = 0.15,
        cpu_pressure_ceiling: float = 0.85,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if initial_concurrency < 1:
            raise ValueError("initial_concurrency must be >= 1")
        if additive_step < 1:
            raise ValueError("additive_step must be >= 1")
        self._concurrency: int = int(initial_concurrency)
        self._additive_step: int = int(additive_step)
        self._ram_pressure_floor: float = float(ram_pressure_floor)
        self._cpu_pressure_ceiling: float = float(cpu_pressure_ceiling)
        self._clock: Callable[[], float] = clock or time.monotonic
        self._cooldown_until: float = 0.0
        self._history: list[AIMDDecision] = []

    @property
    def concurrency(self) -> int:
        return self._concurrency

    @property
    def cooldown_until(self) -> float:
        return self._cooldown_until

    @property
    def history(self) -> tuple[AIMDDecision, ...]:
        return tuple(self._history)

    def step(self, telemetry: ResourceTelemetry) -> AIMDDecision:
        """Advance the AIMD governor by one telemetry observation."""
        now = float(telemetry.timestamp) if telemetry.timestamp is not None else float(self._clock())
        prev = self._concurrency

        if telemetry.http_429:
            halved = max(1, prev // 2)
            self._concurrency = halved
            retry_after = max(0.0, float(telemetry.retry_after_seconds))
            if retry_after > 0.0:
                self._cooldown_until = max(self._cooldown_until, now + retry_after)
            decision = AIMDDecision(
                previous_concurrency=prev,
                new_concurrency=self._concurrency,
                action="multiplicative_decrease",
                reason="http_429_backpressure",
                cooldown_until=self._cooldown_until,
                in_cooldown=now < self._cooldown_until,
            )
            self._history.append(decision)
            return decision

        ram_pressured = telemetry.ram_available_ratio < self._ram_pressure_floor
        cpu_pressured = telemetry.cpu_load_ratio > self._cpu_pressure_ceiling
        if ram_pressured or cpu_pressured:
            halved = max(1, prev // 2)
            self._concurrency = halved
            reason = (
                "ram_and_cpu_pressure"
                if (ram_pressured and cpu_pressured)
                else ("ram_pressure" if ram_pressured else "cpu_pressure")
            )
            decision = AIMDDecision(
                previous_concurrency=prev,
                new_concurrency=self._concurrency,
                action="multiplicative_decrease",
                reason=reason,
                cooldown_until=self._cooldown_until,
                in_cooldown=now < self._cooldown_until,
            )
            self._history.append(decision)
            return decision

        if now < self._cooldown_until:
            decision = AIMDDecision(
                previous_concurrency=prev,
                new_concurrency=prev,
                action="hold_cooldown",
                reason="retry_after_cooldown_active",
                cooldown_until=self._cooldown_until,
                in_cooldown=True,
            )
            self._history.append(decision)
            return decision

        self._concurrency = prev + self._additive_step
        decision = AIMDDecision(
            previous_concurrency=prev,
            new_concurrency=self._concurrency,
            action="additive_increase",
            reason="healthy_ram_cpu_headroom",
            cooldown_until=self._cooldown_until,
            in_cooldown=False,
        )
        self._history.append(decision)
        return decision


@dataclass
class EphemeralMind:
    """Single short-lived mind with a strict 1..5-turn auto-dissolution budget."""

    mind_id: str
    role: str
    max_turns: int
    turns_used: int = 0
    dissolved: bool = False
    handle_open: bool = True
    dissolution_reason: str = ""
    outputs: list[str] = field(default_factory=list)


class MindLifecycleManager:
    """Manages ephemeral minds with strict 1..5 turn budgets and zero-leak auto-dissolution."""

    MIN_TURNS: int = 1
    MAX_TURNS: int = 5

    def __init__(self) -> None:
        self._active: dict[str, EphemeralMind] = {}
        self._total_spawned: int = 0
        self._total_dissolved: int = 0
        self._peak_active: int = 0
        self._open_handles: set[str] = set()

    def spawn(self, mind_id: str, *, role: str = "ephemeral", max_turns: int = 3) -> EphemeralMind:
        if not isinstance(max_turns, int) or isinstance(max_turns, bool):
            raise TypeError("max_turns must be an integer in 1..5")
        if max_turns < self.MIN_TURNS or max_turns > self.MAX_TURNS:
            raise ValueError(
                f"max_turns={max_turns} violates strict 1..5 ephemeral mind turn budget"
            )
        if mind_id in self._active:
            raise ValueError(f"mind_id {mind_id!r} is already active")
        mind = EphemeralMind(mind_id=mind_id, role=role, max_turns=max_turns)
        self._active[mind_id] = mind
        self._open_handles.add(mind_id)
        self._total_spawned += 1
        self._peak_active = max(self._peak_active, len(self._active))
        return mind

    def advance_turn(
        self,
        mind_id: str,
        *,
        output: str = "",
        completed: bool = False,
    ) -> EphemeralMind:
        mind = self._active.get(mind_id)
        if mind is None:
            raise KeyError(f"mind_id {mind_id!r} is not active or already dissolved")
        mind.turns_used += 1
        if output:
            mind.outputs.append(output)
        if completed:
            self.dissolve(mind_id, reason="completed")
        elif mind.turns_used >= mind.max_turns:
            self.dissolve(mind_id, reason="max_turns_reached")
        return mind

    def dissolve(self, mind_id: str, *, reason: str = "manual_dissolve") -> EphemeralMind:
        mind = self._active.pop(mind_id, None)
        if mind is None:
            raise KeyError(f"mind_id {mind_id!r} is not active")
        mind.dissolved = True
        mind.handle_open = False
        mind.dissolution_reason = reason
        mind.outputs.clear()
        self._open_handles.discard(mind_id)
        self._total_dissolved += 1
        return mind

    def stats(self) -> dict[str, int]:
        return {
            "active_minds": len(self._active),
            "total_spawned": self._total_spawned,
            "total_dissolved": self._total_dissolved,
            "peak_active_minds": self._peak_active,
            "leaked_handles": len(self._open_handles),
        }


@dataclass(frozen=True)
class BenchmarkReceipt:
    """Receipt from running the real 1,000-ephemeral-mind memory-bounded benchmark."""

    total_spawned: int
    total_dissolved: int
    leaked_handles: int
    peak_active_minds: int
    final_concurrency: int
    elapsed_seconds: float
    current_memory_bytes: int
    peak_memory_bytes: int
    max_turns_enforced: int

    def to_dict(self) -> dict[str, object]:
        return {
            "total_spawned": self.total_spawned,
            "total_dissolved": self.total_dissolved,
            "leaked_handles": self.leaked_handles,
            "peak_active_minds": self.peak_active_minds,
            "final_concurrency": self.final_concurrency,
            "elapsed_seconds": round(self.elapsed_seconds, 6),
            "current_memory_bytes": self.current_memory_bytes,
            "peak_memory_bytes": self.peak_memory_bytes,
            "max_turns_enforced": self.max_turns_enforced,
        }


def run_1000_mind_benchmark(
    *,
    total_minds: int = 1000,
    initial_concurrency: int = 8,
    additive_step: int = 4,
) -> BenchmarkReceipt:
    """Execute a real 1,000-ephemeral-mind workload governed by AIMD and 1..5-turn auto-dissolution."""
    if total_minds < 1:
        raise ValueError("total_minds must be >= 1")

    governor = AIMDBackpressureGovernor(
        initial_concurrency=initial_concurrency,
        additive_step=additive_step,
    )
    lifecycle = MindLifecycleManager()

    was_tracing = tracemalloc.is_tracing()
    if not was_tracing:
        tracemalloc.start()
    tracemalloc.reset_peak()

    start_ts = time.perf_counter()
    spawned = 0
    wave_idx = 0

    while spawned < total_minds:
        batch_size = min(governor.concurrency, total_minds - spawned)
        wave_ids: list[tuple[str, int]] = []
        for offset in range(batch_size):
            idx = spawned + offset
            max_turns = (idx % MindLifecycleManager.MAX_TURNS) + 1
            mind_id = f"mind-{idx:04d}"
            lifecycle.spawn(mind_id, role="hypersquad-worker", max_turns=max_turns)
            wave_ids.append((mind_id, max_turns))

        for mind_id, max_turns in wave_ids:
            for turn in range(1, max_turns + 1):
                lifecycle.advance_turn(
                    mind_id,
                    output=f"{mind_id}:t{turn}",
                    completed=(turn == max_turns),
                )

        spawned += batch_size
        wave_idx += 1
        # Simulate realistic periodic backpressure so AIMD exercises both increase and decrease.
        simulated_429 = (wave_idx % 10) == 0
        governor.step(
            ResourceTelemetry(
                ram_available_ratio=0.65,
                cpu_load_ratio=0.35,
                http_429=simulated_429,
                retry_after_seconds=0.0,
            )
        )

    elapsed = time.perf_counter() - start_ts
    current_mem, peak_mem = tracemalloc.get_traced_memory()
    if not was_tracing:
        tracemalloc.stop()

    stats = lifecycle.stats()
    return BenchmarkReceipt(
        total_spawned=stats["total_spawned"],
        total_dissolved=stats["total_dissolved"],
        leaked_handles=stats["leaked_handles"],
        peak_active_minds=stats["peak_active_minds"],
        final_concurrency=governor.concurrency,
        elapsed_seconds=elapsed,
        current_memory_bytes=int(current_mem),
        peak_memory_bytes=int(peak_mem),
        max_turns_enforced=MindLifecycleManager.MAX_TURNS,
    )
