"""Autopilot sub-second tick latency guard and slow-subsystem circuit breaker.

Provides wall-clock per-subsystem monotonic budgets, bounded daemon-thread
isolation so a hung subsystem cannot block siblings, per-subsystem circuit
breakers (CLOSED -> OPEN -> HALF_OPEN -> CLOSED/OPEN) with exponential backoff,
rolling latency telemetry, and post-restart stale-tick detection.
"""

from __future__ import annotations

import json
import math
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_BUDGET_MS = 500.0
DEFAULT_STALE_THRESHOLD_MS = 60_000.0
DEFAULT_FAILURE_THRESHOLD = 3
DEFAULT_COOLDOWN_S = 10.0
DEFAULT_MAX_COOLDOWN_S = 300.0
DEFAULT_HISTORY_SIZE = 100
DEFAULT_STATUS_RELPATH = Path(".ops") / "autopilot_daemon.json"

CIRCUIT_CLOSED = "CLOSED"
CIRCUIT_OPEN = "OPEN"
CIRCUIT_HALF_OPEN = "HALF_OPEN"

CLASS_OK = "ok"
CLASS_SLOW_LIVE = "slow_live"
CLASS_TIMEOUT = "timeout"
CLASS_ERROR = "error"
CLASS_STALE_POST_RESTART = "stale_post_restart"
CLASS_SKIPPED_CIRCUIT_OPEN = "skipped_circuit_open"


@dataclass(frozen=True)
class TickExecutionResult:
    """Outcome of a single guarded subsystem tick."""

    subsystem: str
    ok: bool
    elapsed_ms: float
    budget_ms: float
    classification: str
    circuit_state: str
    skipped_circuit_open: bool = False
    timed_out: bool = False
    error: str | None = None
    value: Any = None
    cooldown_remaining_s: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SubsystemTelemetry:
    """Rolling latency and circuit-breaker telemetry for one subsystem."""

    subsystem: str
    budget_ms: float
    p50_ms: float
    max_ms: float
    last_ms: float
    sample_count: int
    breach_count: int
    stale_count: int
    circuit_state: str
    cooldown_remaining_s: float
    last_classification: str
    consecutive_failures: int
    backoff_level: int
    p95_ms: float = 0.0
    p99_ms: float = 0.0
    jitter_ms: float = 0.0
    breach_rate: float = 0.0
    consecutive_breaches: int = 0
    anomaly_flags: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class _SubsystemState:
    samples: deque[float] = field(default_factory=lambda: deque(maxlen=DEFAULT_HISTORY_SIZE))
    breach_count: int = 0
    stale_count: int = 0
    consecutive_failures: int = 0
    consecutive_breaches: int = 0
    circuit_state: str = CIRCUIT_CLOSED
    opened_at: float | None = None
    backoff_level: int = 0
    last_ms: float = 0.0
    last_classification: str = CLASS_OK


def _percentile(samples: deque[float], quantile: float) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    if len(ordered) == 1:
        return round(ordered[0], 3)
    pos = max(0.0, min(1.0, quantile)) * (len(ordered) - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return round(ordered[lo], 3)
    frac = pos - lo
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * frac, 3)


def _percentile_50(samples: deque[float]) -> float:
    return _percentile(samples, 0.5)


def _jitter_ms(samples: deque[float]) -> float:
    """Mean absolute consecutive delta across recorded monotonic samples."""
    if len(samples) < 2:
        return 0.0
    it = iter(samples)
    prev = next(it)
    total = 0.0
    count = 0
    for val in it:
        total += abs(val - prev)
        prev = val
        count += 1
    return round(total / count, 3) if count else 0.0


def _compute_anomaly_flags(
    *,
    budget_ms: float,
    samples: deque[float],
    jitter_ms: float,
    breach_rate: float,
    consecutive_breaches: int,
    stale_count: int,
    last_classification: str,
    circuit_state: str,
) -> list[str]:
    flags: list[str] = []
    if last_classification in (CLASS_SLOW_LIVE, CLASS_TIMEOUT) or breach_rate > 0.0:
        flags.append("budget_breach")
    if consecutive_breaches >= 2:
        flags.append("consecutive_breach")
    if len(samples) >= 2 and budget_ms > 0.0 and jitter_ms > budget_ms * 0.25:
        flags.append("high_jitter")
    if last_classification == CLASS_STALE_POST_RESTART or stale_count > 0:
        flags.append("stale_post_restart")
    if circuit_state == CIRCUIT_OPEN:
        flags.append("circuit_open")
    elif circuit_state == CIRCUIT_HALF_OPEN:
        flags.append("circuit_half_open")
    return flags


def classify_latency(
    elapsed_ms: float,
    *,
    budget_ms: float = DEFAULT_BUDGET_MS,
    stale_threshold_ms: float = DEFAULT_STALE_THRESHOLD_MS,
) -> str:
    """Classify a tick latency measurement."""
    if not math.isfinite(elapsed_ms) or elapsed_ms < 0:
        return CLASS_STALE_POST_RESTART
    if not math.isfinite(budget_ms) or budget_ms < 0:
        return CLASS_STALE_POST_RESTART
    if elapsed_ms >= stale_threshold_ms:
        return CLASS_STALE_POST_RESTART
    if elapsed_ms > budget_ms:
        return CLASS_SLOW_LIVE
    return CLASS_OK


class TickLatencyGuard:
    """Guards autopilot subsystem ticks with monotonic budgets and circuit breakers."""

    def __init__(
        self,
        *,
        default_budget_ms: float = DEFAULT_BUDGET_MS,
        subsystem_budgets: dict[str, float] | None = None,
        failure_threshold: int = DEFAULT_FAILURE_THRESHOLD,
        cooldown_s: float = DEFAULT_COOLDOWN_S,
        max_cooldown_s: float = DEFAULT_MAX_COOLDOWN_S,
        stale_threshold_ms: float = DEFAULT_STALE_THRESHOLD_MS,
        history_size: int = DEFAULT_HISTORY_SIZE,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.default_budget_ms = float(default_budget_ms)
        if not math.isfinite(self.default_budget_ms) or self.default_budget_ms <= 0.0:
            raise ValueError("default_budget_ms must be a finite float > 0.0")
        self.subsystem_budgets: dict[str, float] = {}
        for k, v in (subsystem_budgets or {}).items():
            budget = float(v)
            if not math.isfinite(budget) or budget <= 0.0:
                raise ValueError(f"subsystem_budgets[{k!r}] must be a finite float > 0.0")
            self.subsystem_budgets[k] = budget
        self.failure_threshold = max(1, int(failure_threshold))
        raw_cooldown = float(cooldown_s)
        if not math.isfinite(raw_cooldown) or raw_cooldown < 0.0:
            raise ValueError("cooldown_s must be a finite float >= 0.0")
        self.cooldown_s = raw_cooldown
        raw_max_cooldown = float(max_cooldown_s)
        if not math.isfinite(raw_max_cooldown) or raw_max_cooldown < 0.0:
            raise ValueError("max_cooldown_s must be a finite float >= 0.0")
        self.max_cooldown_s = max(self.cooldown_s, raw_max_cooldown)
        raw_stale = float(stale_threshold_ms)
        if not math.isfinite(raw_stale) or raw_stale <= 0.0:
            raise ValueError("stale_threshold_ms must be a finite float > 0.0")
        self.stale_threshold_ms = max(self.default_budget_ms, raw_stale)
        self.history_size = max(1, int(history_size))
        self._clock = clock
        self._lock = threading.Lock()
        self._states: dict[str, _SubsystemState] = {}

    def budget_for(self, subsystem: str) -> float:
        return self.subsystem_budgets.get(subsystem, self.default_budget_ms)

    def _get_state(self, subsystem: str) -> _SubsystemState:
        state = self._states.get(subsystem)
        if state is None:
            state = _SubsystemState(samples=deque(maxlen=self.history_size))
            self._states[subsystem] = state
        return state

    def _effective_cooldown_s(self, state: _SubsystemState) -> float:
        if state.backoff_level <= 0:
            return self.cooldown_s
        return min(self.max_cooldown_s, self.cooldown_s * (2 ** (state.backoff_level - 1)))

    def _cooldown_remaining_s(self, state: _SubsystemState, now: float) -> float:
        if state.circuit_state != CIRCUIT_OPEN or state.opened_at is None:
            return 0.0
        remaining = self._effective_cooldown_s(state) - (now - state.opened_at)
        return max(0.0, remaining)

    def _record_failure(self, state: _SubsystemState, now: float, *, count_breach: bool) -> None:
        if count_breach:
            state.breach_count += 1
            state.consecutive_breaches += 1
        state.consecutive_failures += 1
        if state.circuit_state == CIRCUIT_HALF_OPEN:
            state.circuit_state = CIRCUIT_OPEN
            state.opened_at = now
            state.backoff_level += 1
        elif (
            state.circuit_state == CIRCUIT_CLOSED
            and state.consecutive_failures >= self.failure_threshold
        ):
            state.circuit_state = CIRCUIT_OPEN
            state.opened_at = now
            state.backoff_level = max(1, state.backoff_level + 1)

    def _record_success(self, state: _SubsystemState) -> None:
        state.consecutive_failures = 0
        state.consecutive_breaches = 0
        if state.circuit_state in (CIRCUIT_HALF_OPEN, CIRCUIT_OPEN):
            state.circuit_state = CIRCUIT_CLOSED
            state.opened_at = None
            state.backoff_level = 0

    def run_tick(
        self,
        subsystem: str,
        fn: Callable[..., Any],
        *args: Any,
        budget_ms: float | None = None,
        **kwargs: Any,
    ) -> TickExecutionResult:
        """Execute a subsystem tick inside a bounded daemon thread with circuit breaking."""
        effective_budget_ms = self.budget_for(subsystem) if budget_ms is None else float(budget_ms)
        if not math.isfinite(effective_budget_ms) or effective_budget_ms <= 0.0:
            raise ValueError("budget_ms must be a finite float > 0.0")
        now = self._clock()

        with self._lock:
            state = self._get_state(subsystem)
            if state.circuit_state == CIRCUIT_OPEN:
                remaining = self._cooldown_remaining_s(state, now)
                if remaining > 0.0:
                    state.last_classification = CLASS_SKIPPED_CIRCUIT_OPEN
                    return TickExecutionResult(
                        subsystem=subsystem,
                        ok=False,
                        elapsed_ms=0.0,
                        budget_ms=effective_budget_ms,
                        classification=CLASS_SKIPPED_CIRCUIT_OPEN,
                        circuit_state=CIRCUIT_OPEN,
                        skipped_circuit_open=True,
                        cooldown_remaining_s=round(remaining, 3),
                    )
                state.circuit_state = CIRCUIT_HALF_OPEN

        outcome: dict[str, Any] = {}

        def _runner() -> None:
            try:
                outcome["value"] = fn(*args, **kwargs)
            except BaseException as exc:  # noqa: BLE001
                outcome["error"] = exc

        start = self._clock()
        worker = threading.Thread(
            target=_runner,
            name=f"autopilot-tick-{subsystem}",
            daemon=True,
        )
        worker.start()
        worker.join(timeout=max(0.0, effective_budget_ms / 1000.0))
        elapsed_ms = (self._clock() - start) * 1000.0
        finished_at = self._clock()

        timed_out = worker.is_alive()
        exc = outcome.get("error")

        with self._lock:
            state = self._get_state(subsystem)
            state.last_ms = round(elapsed_ms, 3)

            if timed_out:
                state.samples.append(elapsed_ms)
                state.last_classification = CLASS_TIMEOUT
                self._record_failure(state, finished_at, count_breach=True)
                return TickExecutionResult(
                    subsystem=subsystem,
                    ok=False,
                    elapsed_ms=round(elapsed_ms, 3),
                    budget_ms=effective_budget_ms,
                    classification=CLASS_TIMEOUT,
                    circuit_state=state.circuit_state,
                    timed_out=True,
                    error=f"Exceeded budget of {effective_budget_ms:.1f} ms",
                    cooldown_remaining_s=round(self._cooldown_remaining_s(state, finished_at), 3),
                )

            if exc is not None:
                state.samples.append(elapsed_ms)
                state.last_classification = CLASS_ERROR
                self._record_failure(state, finished_at, count_breach=False)
                return TickExecutionResult(
                    subsystem=subsystem,
                    ok=False,
                    elapsed_ms=round(elapsed_ms, 3),
                    budget_ms=effective_budget_ms,
                    classification=CLASS_ERROR,
                    circuit_state=state.circuit_state,
                    error=f"{type(exc).__name__}: {exc}",
                    cooldown_remaining_s=round(self._cooldown_remaining_s(state, finished_at), 3),
                )

            classification = classify_latency(
                elapsed_ms,
                budget_ms=effective_budget_ms,
                stale_threshold_ms=self.stale_threshold_ms,
            )
            state.last_classification = classification

            if classification == CLASS_STALE_POST_RESTART:
                state.stale_count += 1
                return TickExecutionResult(
                    subsystem=subsystem,
                    ok=False,
                    elapsed_ms=round(elapsed_ms, 3),
                    budget_ms=effective_budget_ms,
                    classification=CLASS_STALE_POST_RESTART,
                    circuit_state=state.circuit_state,
                    value=outcome.get("value"),
                    cooldown_remaining_s=round(self._cooldown_remaining_s(state, finished_at), 3),
                )

            state.samples.append(elapsed_ms)
            if classification == CLASS_SLOW_LIVE:
                self._record_failure(state, finished_at, count_breach=True)
                return TickExecutionResult(
                    subsystem=subsystem,
                    ok=False,
                    elapsed_ms=round(elapsed_ms, 3),
                    budget_ms=effective_budget_ms,
                    classification=CLASS_SLOW_LIVE,
                    circuit_state=state.circuit_state,
                    value=outcome.get("value"),
                    cooldown_remaining_s=round(self._cooldown_remaining_s(state, finished_at), 3),
                )

            self._record_success(state)
            return TickExecutionResult(
                subsystem=subsystem,
                ok=True,
                elapsed_ms=round(elapsed_ms, 3),
                budget_ms=effective_budget_ms,
                classification=CLASS_OK,
                circuit_state=state.circuit_state,
                value=outcome.get("value"),
                cooldown_remaining_s=0.0,
            )

    def run_fast_prefilter(
        self,
        subsystem: str,
        payload: dict[str, Any],
        *,
        prefer_native: bool = True,
        binary_path: str | Path | None = None,
        budget_ms: float | None = None,
    ) -> TickExecutionResult:
        """Dispatch a supported autopilot fast-tick prefilter through ``run_tick``."""
        from fractalpus.autopilot.heartbeat_cells import fast_ticks

        if subsystem == "heartbeat":
            fn: Callable[..., dict[str, Any]] = fast_ticks.fast_heartbeat_check
            kwargs: dict[str, Any] = {
                "elapsed_ms": payload.get("elapsed_ms", 0.0),
                "budget_ms": payload.get("budget_ms", DEFAULT_BUDGET_MS),
                "stale_threshold_ms": payload.get(
                    "stale_threshold_ms", DEFAULT_STALE_THRESHOLD_MS
                ),
                "consecutive_failures": payload.get("consecutive_failures", 0),
                "failure_threshold": payload.get(
                    "failure_threshold", DEFAULT_FAILURE_THRESHOLD
                ),
                "active_lanes": payload.get("active_lanes", 0),
                "stalled_lanes": payload.get("stalled_lanes", 0),
                "prefer_native": prefer_native,
                "binary_path": binary_path,
            }
        elif subsystem == "disk_worktree_watchdog":
            fn = fast_ticks.fast_disk_worktree_check
            kwargs = {
                "free_gb": payload.get("free_gb", 0.0),
                "worktrees": payload.get("worktrees", []),
                "min_free_gb": payload.get("min_free_gb", 10.0),
                "prefer_native": prefer_native,
                "binary_path": binary_path,
            }
        elif subsystem == "smartscript_crystallizer":
            fn = fast_ticks.fast_smartscript_crystallizer_prefilter
            kwargs = {
                "candidates": payload.get("candidates", []),
                "min_repeats": payload.get("min_repeats", 2),
                "prefer_native": prefer_native,
                "binary_path": binary_path,
            }
        else:
            raise ValueError(f"Unsupported fast prefilter subsystem: {subsystem!r}")

        return self.run_tick(subsystem, lambda: fn(**kwargs), budget_ms=budget_ms)

    def record_observed_latency(
        self,
        subsystem: str,
        elapsed_ms: float,
        *,
        budget_ms: float | None = None,
        stale_threshold_ms: float | None = None,
    ) -> str:
        """Record an externally observed tick latency (e.g. from persisted telemetry)."""
        eff_budget = self.budget_for(subsystem) if budget_ms is None else float(budget_ms)
        if not math.isfinite(eff_budget) or eff_budget <= 0.0:
            raise ValueError("budget_ms must be a finite float > 0.0")
        eff_stale = self.stale_threshold_ms if stale_threshold_ms is None else float(stale_threshold_ms)
        if not math.isfinite(eff_stale) or eff_stale <= 0.0:
            raise ValueError("stale_threshold_ms must be a finite float > 0.0")
        classification = classify_latency(
            elapsed_ms,
            budget_ms=eff_budget,
            stale_threshold_ms=eff_stale,
        )
        now = self._clock()
        with self._lock:
            state = self._get_state(subsystem)
            if math.isfinite(elapsed_ms) and elapsed_ms >= 0.0:
                state.last_ms = round(elapsed_ms, 3)
            state.last_classification = classification
            if classification == CLASS_STALE_POST_RESTART:
                state.stale_count += 1
            else:
                state.samples.append(elapsed_ms)
                if classification == CLASS_SLOW_LIVE:
                    self._record_failure(state, now, count_breach=True)
                else:
                    self._record_success(state)
        return classification

    def telemetry(self, subsystem: str) -> SubsystemTelemetry:
        now = self._clock()
        with self._lock:
            state = self._get_state(subsystem)
            samples = state.samples
            budget_ms = self.budget_for(subsystem)
            jitter_ms = _jitter_ms(samples)
            breach_rate = (
                round(sum(1 for s in samples if s > budget_ms) / len(samples), 4)
                if samples
                else 0.0
            )
            anomaly_flags = _compute_anomaly_flags(
                budget_ms=budget_ms,
                samples=samples,
                jitter_ms=jitter_ms,
                breach_rate=breach_rate,
                consecutive_breaches=state.consecutive_breaches,
                stale_count=state.stale_count,
                last_classification=state.last_classification,
                circuit_state=state.circuit_state,
            )
            return SubsystemTelemetry(
                subsystem=subsystem,
                budget_ms=budget_ms,
                p50_ms=_percentile(samples, 0.5),
                max_ms=round(max(samples), 3) if samples else 0.0,
                last_ms=state.last_ms,
                sample_count=len(samples),
                breach_count=state.breach_count,
                stale_count=state.stale_count,
                circuit_state=state.circuit_state,
                cooldown_remaining_s=round(self._cooldown_remaining_s(state, now), 3),
                last_classification=state.last_classification,
                consecutive_failures=state.consecutive_failures,
                backoff_level=state.backoff_level,
                p95_ms=_percentile(samples, 0.95),
                p99_ms=_percentile(samples, 0.99),
                jitter_ms=jitter_ms,
                breach_rate=breach_rate,
                consecutive_breaches=state.consecutive_breaches,
                anomaly_flags=anomaly_flags,
            )

    def all_telemetry(self) -> dict[str, SubsystemTelemetry]:
        with self._lock:
            names = sorted(self._states)
        return {name: self.telemetry(name) for name in names}

    def reset(self, subsystem: str | None = None) -> None:
        with self._lock:
            if subsystem is None:
                self._states.clear()
            else:
                self._states.pop(subsystem, None)


def _extract_numeric(data: dict[str, Any], *keys: str) -> float | None:
    for key in keys:
        value = data.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            parsed = float(value)
            if math.isfinite(parsed):
                return parsed
    return None


def _parse_int_counter(
    entry: dict[str, Any],
    key: str,
    subsystem_name: str,
    issues: list[str],
) -> tuple[int, bool]:
    """Safely parse a non-negative integer counter from telemetry."""
    if key not in entry or entry[key] is None:
        return 0, False
    raw = entry[key]
    if isinstance(raw, bool):
        issues.append(f"subsystem {subsystem_name} has malformed {key}: {raw!r}")
        return 0, True
    if isinstance(raw, int):
        return raw, False
    if isinstance(raw, float):
        if math.isfinite(raw) and raw.is_integer():
            return int(raw), False
        issues.append(f"subsystem {subsystem_name} has malformed {key}: {raw!r}")
        return 0, True
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return 0, False
        try:
            return int(stripped), False
        except ValueError:
            issues.append(f"subsystem {subsystem_name} has malformed {key}: {raw!r}")
            return 0, True
    issues.append(f"subsystem {subsystem_name} has malformed {key}: {raw!r}")
    return 0, True


def inspect_autopilot_health(
    repo_dir: str | Path,
    status_path: str | Path | None = None,
    guard: TickLatencyGuard | None = None,
    stale_threshold_ms: float = DEFAULT_STALE_THRESHOLD_MS,
    budget_ms: float = DEFAULT_BUDGET_MS,
) -> dict[str, Any]:
    """Inspect persisted autopilot daemon telemetry and live guard state."""
    root = Path(repo_dir).resolve()
    resolved_status = (
        Path(status_path).resolve()
        if status_path is not None
        else (root / DEFAULT_STATUS_RELPATH).resolve()
    )

    issues: list[str] = []
    status_file_found = resolved_status.is_file()
    observed_tick_ms: float | None = None
    tick_classification = CLASS_OK
    subsystems: dict[str, dict[str, Any]] = {}
    telemetry_malformed = False

    if status_file_found:
        try:
            raw = json.loads(resolved_status.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            issues.append(f"Failed to read status file: {exc}")
            raw = None
            telemetry_malformed = True

        if raw is not None and not isinstance(raw, dict):
            issues.append(
                f"Malformed status file root: expected object, got {type(raw).__name__}"
            )
            telemetry_malformed = True
        elif isinstance(raw, dict):
            observed_tick_ms = _extract_numeric(raw, "tick_latency_ms", "last_tick_latency_ms")
            if observed_tick_ms is not None:
                tick_classification = classify_latency(
                    observed_tick_ms,
                    budget_ms=budget_ms,
                    stale_threshold_ms=stale_threshold_ms,
                )
                if tick_classification == CLASS_STALE_POST_RESTART:
                    issues.append(
                        f"daemon tick_latency_ms={observed_tick_ms:.1f} classified as "
                        f"{CLASS_STALE_POST_RESTART} (threshold={stale_threshold_ms:.1f}ms)"
                    )
                elif tick_classification == CLASS_SLOW_LIVE:
                    issues.append(
                        f"daemon tick_latency_ms={observed_tick_ms:.1f} classified as "
                        f"{CLASS_SLOW_LIVE} (budget={budget_ms:.1f}ms)"
                    )

            if "subsystems" in raw and raw["subsystems"] is not None:
                raw_subsystems = raw.get("subsystems")
                if not isinstance(raw_subsystems, dict):
                    issues.append(
                        "Malformed subsystems telemetry: expected object, "
                        f"got {type(raw_subsystems).__name__}"
                    )
                    telemetry_malformed = True
                else:
                    for name, entry in sorted(raw_subsystems.items()):
                        if not isinstance(entry, dict):
                            issues.append(
                                f"Malformed subsystem entry {name!r}: expected object, "
                                f"got {type(entry).__name__}"
                            )
                            telemetry_malformed = True
                            continue
                        sub_name = str(name)
                        sub_ms = _extract_numeric(
                            entry, "last_ms", "tick_latency_ms", "latency_ms"
                        )
                        sub_budget = _extract_numeric(entry, "budget_ms") or budget_ms
                        sub_class = (
                            classify_latency(
                                sub_ms,
                                budget_ms=sub_budget,
                                stale_threshold_ms=stale_threshold_ms,
                            )
                            if sub_ms is not None
                            else str(entry.get("last_classification", CLASS_OK))
                        )
                        sub_circuit = str(entry.get("circuit_state", CIRCUIT_CLOSED))
                        sample_count, bad_sample = _parse_int_counter(
                            entry, "sample_count", sub_name, issues
                        )
                        breach_count, bad_breach = _parse_int_counter(
                            entry, "breach_count", sub_name, issues
                        )
                        stale_count, bad_stale = _parse_int_counter(
                            entry, "stale_count", sub_name, issues
                        )
                        if bad_sample or bad_breach or bad_stale:
                            telemetry_malformed = True
                        subsystems[sub_name] = {
                            "subsystem": sub_name,
                            "budget_ms": sub_budget,
                            "last_ms": sub_ms if sub_ms is not None else 0.0,
                            "p50_ms": _extract_numeric(entry, "p50_ms") or 0.0,
                            "max_ms": _extract_numeric(entry, "max_ms") or 0.0,
                            "sample_count": sample_count,
                            "breach_count": breach_count,
                            "stale_count": stale_count,
                            "circuit_state": sub_circuit,
                            "cooldown_remaining_s": (
                                _extract_numeric(entry, "cooldown_remaining_s") or 0.0
                            ),
                            "last_classification": sub_class,
                        }

    if guard is not None:
        for name, tel in guard.all_telemetry().items():
            subsystems[name] = tel.to_dict()

    has_tripped = any(
        entry.get("circuit_state") == CIRCUIT_OPEN for entry in subsystems.values()
    )
    has_stale = tick_classification == CLASS_STALE_POST_RESTART or any(
        entry.get("last_classification") == CLASS_STALE_POST_RESTART
        or int(entry.get("stale_count", 0) or 0) > 0
        for entry in subsystems.values()
    )
    has_degraded = (
        telemetry_malformed
        or tick_classification in (CLASS_SLOW_LIVE, CLASS_TIMEOUT, CLASS_ERROR)
        or any(
            entry.get("circuit_state") == CIRCUIT_HALF_OPEN
            or entry.get("last_classification") in (CLASS_SLOW_LIVE, CLASS_TIMEOUT, CLASS_ERROR)
            for entry in subsystems.values()
        )
    )

    for name, entry in subsystems.items():
        if entry.get("circuit_state") == CIRCUIT_OPEN:
            issues.append(f"subsystem {name} circuit is {CIRCUIT_OPEN}")
        elif entry.get("last_classification") == CLASS_STALE_POST_RESTART:
            issues.append(f"subsystem {name} last tick classified as {CLASS_STALE_POST_RESTART}")
        elif entry.get("last_classification") in (CLASS_SLOW_LIVE, CLASS_TIMEOUT, CLASS_ERROR):
            issues.append(f"subsystem {name} last tick classified as {entry['last_classification']}")

    if has_tripped:
        overall_status = "tripped"
    elif has_stale:
        overall_status = "stale"
    elif has_degraded:
        overall_status = "degraded"
    else:
        overall_status = "healthy"

    return {
        "status": overall_status,
        "healthy": overall_status == "healthy",
        "repo_dir": str(root),
        "status_path": str(resolved_status),
        "status_file_found": status_file_found,
        "budget_ms": float(budget_ms),
        "stale_threshold_ms": float(stale_threshold_ms),
        "observed_tick_latency_ms": observed_tick_ms,
        "tick_classification": tick_classification,
        "subsystems": subsystems,
        "issues": issues,
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


def format_health_report_text(report: dict[str, Any]) -> str:
    """Format an autopilot health report as concise plain text."""
    lines = [
        f"Autopilot Health: {str(report.get('status', 'unknown')).upper()}",
        f"Status File: {report.get('status_path', '')} (found={report.get('status_file_found', False)})",
        (
            f"Budget: {report.get('budget_ms', DEFAULT_BUDGET_MS):.1f} ms | "
            f"Stale Threshold: {report.get('stale_threshold_ms', DEFAULT_STALE_THRESHOLD_MS):.1f} ms"
        ),
    ]
    observed = report.get("observed_tick_latency_ms")
    if observed is not None:
        lines.append(
            f"Observed Tick Latency: {observed:.1f} ms ({report.get('tick_classification', 'unknown')})"
        )
    subsystems = report.get("subsystems") or {}
    if subsystems:
        lines.append("Subsystems:")
        for name in sorted(subsystems):
            entry = subsystems[name]
            lines.append(
                f"  - {name}: state={entry.get('circuit_state', CIRCUIT_CLOSED)} "
                f"last={entry.get('last_ms', 0.0):.1f}ms "
                f"p50={entry.get('p50_ms', 0.0):.1f}ms "
                f"max={entry.get('max_ms', 0.0):.1f}ms "
                f"class={entry.get('last_classification', CLASS_OK)} "
                f"breaches={entry.get('breach_count', 0)} "
                f"stale={entry.get('stale_count', 0)}"
            )
    issues = report.get("issues") or []
    if issues:
        lines.append("Issues:")
        for issue in issues:
            lines.append(f"  - {issue}")
    return "\n".join(lines)
