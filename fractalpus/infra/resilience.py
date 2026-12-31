"""Circuit breaker and error-classification primitives (pure stdlib).

Provides a thread-safe, async-safe :class:`CircuitRegistry` and bound
:class:`CircuitBreaker` handles with strict separation between:

- ``TRANSIENT`` failures (timeouts, connection errors, 408, 5xx): open the
  circuit after ``failure_threshold`` consecutive failures and recover via
  ``HALF_OPEN`` probes. Never mark a circuit or key permanently failed.
- ``RATE_LIMIT`` failures (HTTP 429, explicit rate-limit errors): apply
  exponential backoff with jitter (honoring ``retry_after_s`` when larger)
  and auto-recover once the cooldown expires. Never mark permanently failed.
- ``PERMANENT`` failures (401/402/403, invalid credentials, billing/quota
  exhaustion): quarantine the specific key (or whole circuit if no key is
  given) until explicitly :meth:`CircuitRegistry.reset`.
"""

from __future__ import annotations

import asyncio
import math
import random
import re
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, TypeVar

_T = TypeVar("_T")

_RATE_LIMIT_RE = re.compile(r"\b429\b")
_RATE_LIMIT_PHRASES = (
    "rate limit",
    "rate_limit",
    "too many requests",
    "throttl",
    "retry-after",
    "retry_after",
)
_PERMANENT_PHRASES = (
    "insufficient_quota",
    "billing",
    "account suspended",
    "invalid api key",
    "unauthorized",
    "forbidden",
    "payment required",
)


class ErrorClass(str, Enum):
    """Classification of an observed failure for breaker accounting."""

    TRANSIENT = "transient"
    RATE_LIMIT = "rate_limit"
    PERMANENT = "permanent"


class CircuitState(str, Enum):
    """Lifecycle state of a circuit breaker."""

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitOpenError(Exception):
    """Raised when a call permit cannot be granted by a circuit breaker."""

    def __init__(
        self,
        name: str,
        state: CircuitState,
        *,
        key: str | None = None,
        retry_after_s: float = 0.0,
        permanently_failed: bool = False,
        reason: str = "",
    ) -> None:
        self.name = name
        self.state = state
        self.key = key
        self.retry_after_s = max(0.0, float(retry_after_s))
        self.permanently_failed = bool(permanently_failed)
        self.reason = reason

        parts = [f"circuit '{name}' is {state.value}"]
        if key is not None:
            parts.append(f"key='{key}'")
        if reason:
            parts.append(reason)
        if self.permanently_failed:
            parts.append("permanently_failed=True")
        elif self.retry_after_s > 0.0:
            parts.append(f"retry_after_s={self.retry_after_s:.3f}")
        super().__init__(", ".join(parts))


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_finite_number(value: object) -> bool:
    return _is_number(value) and math.isfinite(float(value))


@dataclass(frozen=True)
class CircuitConfig:
    """Immutable configuration for a circuit breaker."""

    failure_threshold: int = 5
    timeout_s: float = 30.0
    half_open_max_calls: int = 1
    success_threshold: int = 1
    permanent_threshold: int | None = None
    rate_limit_base_backoff_s: float = 1.0
    rate_limit_max_backoff_s: float = 60.0
    rate_limit_jitter_ratio: float = 0.2

    def __post_init__(self) -> None:
        if not _is_int(self.failure_threshold) or self.failure_threshold < 1:
            raise ValueError(
                f"failure_threshold must be an integer >= 1, got {self.failure_threshold!r}"
            )
        if not _is_finite_number(self.timeout_s) or float(self.timeout_s) < 0.0:
            raise ValueError(f"timeout_s must be finite and >= 0, got {self.timeout_s!r}")
        if not _is_int(self.half_open_max_calls) or self.half_open_max_calls < 1:
            raise ValueError(
                f"half_open_max_calls must be an integer >= 1, got {self.half_open_max_calls!r}"
            )
        if not _is_int(self.success_threshold) or self.success_threshold < 1:
            raise ValueError(
                f"success_threshold must be an integer >= 1, got {self.success_threshold!r}"
            )
        if self.permanent_threshold is not None and (
            not _is_int(self.permanent_threshold) or self.permanent_threshold < 1
        ):
            raise ValueError(
                f"permanent_threshold must be None or an integer >= 1, got {self.permanent_threshold!r}"
            )
        if (
            not _is_finite_number(self.rate_limit_base_backoff_s)
            or float(self.rate_limit_base_backoff_s) < 0.0
        ):
            raise ValueError(
                f"rate_limit_base_backoff_s must be finite and >= 0, got {self.rate_limit_base_backoff_s!r}"
            )
        if (
            not _is_finite_number(self.rate_limit_max_backoff_s)
            or float(self.rate_limit_max_backoff_s) < 0.0
        ):
            raise ValueError(
                f"rate_limit_max_backoff_s must be finite and >= 0, got {self.rate_limit_max_backoff_s!r}"
            )
        if not _is_finite_number(self.rate_limit_jitter_ratio) or not (
            0.0 <= float(self.rate_limit_jitter_ratio) <= 1.0
        ):
            raise ValueError(
                f"rate_limit_jitter_ratio must be finite and in [0.0, 1.0], got {self.rate_limit_jitter_ratio!r}"
            )

    @classmethod
    def for_provider(
        cls,
        timeout_s: float = 300.0,
        half_open_max_calls: int = 1,
        permanent_threshold: int | None = 10,
        failure_threshold: int = 5,
        **kwargs: Any,
    ) -> CircuitConfig:
        """Preset tuned for external API / model providers."""
        return cls(
            failure_threshold=failure_threshold,
            timeout_s=timeout_s,
            half_open_max_calls=half_open_max_calls,
            permanent_threshold=permanent_threshold,
            **kwargs,
        )

    @classmethod
    def for_operation(
        cls,
        timeout_s: float = 30.0,
        half_open_max_calls: int = 3,
        permanent_threshold: int | None = None,
        failure_threshold: int = 5,
        **kwargs: Any,
    ) -> CircuitConfig:
        """Preset tuned for shorter local or internal operations."""
        return cls(
            failure_threshold=failure_threshold,
            timeout_s=timeout_s,
            half_open_max_calls=half_open_max_calls,
            permanent_threshold=permanent_threshold,
            **kwargs,
        )


def _extract_status_code(exc: BaseException) -> int | None:
    """Extract an integer HTTP status code from common exception attributes."""
    for attr in ("status_code", "status", "code"):
        val = getattr(exc, attr, None)
        if _is_int(val):
            return int(val)
    response = getattr(exc, "response", None)
    if response is not None:
        val = getattr(response, "status_code", None)
        if _is_int(val):
            return int(val)
    return None


def _parse_retry_after_value(val: object) -> float | None:
    if _is_finite_number(val) and float(val) >= 0.0:
        return float(val)
    if isinstance(val, str) and val.strip():
        raw = val.strip()
        try:
            num = float(raw)
            if math.isfinite(num) and num >= 0.0:
                return num
        except ValueError:
            pass
        try:
            from email.utils import parsedate_to_datetime
            dt = parsedate_to_datetime(raw)
            if dt is not None:
                return max(0.0, dt.timestamp() - time.time())
        except Exception:  # noqa: BLE001, S110
            pass
    return None


def _extract_retry_after(exc: BaseException) -> float | None:
    """Extract a numeric retry-after hint in seconds from an exception."""
    for attr in ("retry_after_s", "retry_after"):
        parsed = _parse_retry_after_value(getattr(exc, attr, None))
        if parsed is not None:
            return parsed
    for container in (exc, getattr(exc, "response", None)):
        headers = getattr(container, "headers", None)
        if headers is not None and hasattr(headers, "get"):
            for key in ("Retry-After", "retry-after"):
                parsed = _parse_retry_after_value(headers.get(key))
                if parsed is not None:
                    return parsed
    return None


_ORGAN_ID = "fractalpus.infra.resilience"
_CONSUMER_ID = "fractalpus.bus_cells.cs_transport_cell"


def _emit_resilience_decision_effect(
    *,
    action: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    plumbing: bool = False,
    execution_mode: str = "live",
    consumer_id: str = _CONSUMER_ID,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Emit fail-open DecisionContractV1 + DecisionEffectV1 telemetry via lazy import."""
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:  # noqa: BLE001
        return None
    eff_detail: dict[str, Any] = {"action": action, **(detail or {})}
    if plumbing:
        effective = False
        eff_detail["plumbing"] = True
        eff_detail["operational_credit"] = 0.0
    effectiveness_state = "outcome_verified" if effective else "executed"
    eff_detail["execution_mode"] = execution_mode
    eff_detail["effectiveness_state"] = effectiveness_state
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": _ORGAN_ID,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": _ORGAN_ID,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "execution_mode": execution_mode,
        "effectiveness_state": effectiveness_state,
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            _ORGAN_ID,
            phase=f"infra:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail=eff_detail,
            ops_dir=None,
        )
    except Exception:  # noqa: BLE001
        return None


def _classify_error_core(
    exc: BaseException | None = None,
    *,
    status_code: int | None = None,
) -> tuple[ErrorClass, int | None]:
    """Pure classification logic returning ``(ErrorClass, resolved_status_code)``."""
    code: int | None = status_code if _is_int(status_code) else None
    if code is None and exc is not None:
        code = _extract_status_code(exc)

    if code is not None:
        if code == 429:
            return ErrorClass.RATE_LIMIT, code
        if code in (401, 402, 403):
            return ErrorClass.PERMANENT, code
        if code == 408 or 500 <= code < 600:
            return ErrorClass.TRANSIENT, code

    if exc is None:
        return ErrorClass.TRANSIENT, code

    if isinstance(exc, (TimeoutError, asyncio.TimeoutError, ConnectionError)):
        return ErrorClass.TRANSIENT, code

    text = f"{type(exc).__name__} {exc}".lower()

    # Check rate-limit signals (including literal 429) before permanent phrases
    # so transient throttling is never misclassified as permanent.
    if _RATE_LIMIT_RE.search(text) or any(phrase in text for phrase in _RATE_LIMIT_PHRASES):
        return ErrorClass.RATE_LIMIT, code

    if any(phrase in text for phrase in _PERMANENT_PHRASES):
        return ErrorClass.PERMANENT, code

    return ErrorClass.TRANSIENT, code


def classify_error(
    exc: BaseException | None = None,
    *,
    status_code: int | None = None,
) -> ErrorClass:
    """Classify an exception and/or HTTP status code into an :class:`ErrorClass`."""
    result, code = _classify_error_core(exc, status_code=status_code)
    _emit_resilience_decision_effect(
        action="classify_error",
        activation_mechanism="fractalpus.bus_cells.cs_transport_cell:call_cs",
        before="unclassified_error",
        after=f"classified:{result.value}",
        receipt_id=f"classify:{result.value}:{code if code is not None else 'none'}",
        effective=True,
        detail={"error_class": result.value, "status_code": code},
    )
    return result


def _invoke_classifier(
    classifier: Callable[[BaseException], ErrorClass],
    exc: BaseException,
) -> ErrorClass:
    """Invoke ``classifier`` without double-emitting when using default ``classify_error``."""
    if classifier is classify_error:
        result, _ = _classify_error_core(exc)
        return result
    return classifier(exc)


@dataclass(frozen=True)
class CallPermit:
    """Token returned by :meth:`CircuitRegistry.acquire` for outcome reporting."""

    name: str
    key: str | None
    state_at_acquire: CircuitState
    is_half_open_probe: bool
    _probe_id: int | None = field(default=None, repr=False, compare=False)
    _epoch: int = field(default=0, repr=False, compare=False)
    _circuit_rl_gen: int = field(default=0, repr=False, compare=False)
    _key_rl_gen: int = field(default=0, repr=False, compare=False)


@dataclass(frozen=True)
class CircuitSnapshot:
    """Point-in-time read-only view of a circuit breaker's state."""

    name: str
    state: CircuitState
    consecutive_failures: int
    half_open_in_flight: int
    permanently_failed: bool
    cooldown_remaining_s: float
    key_states: dict[str, dict[str, object]]


@dataclass
class _KeyState:
    permanently_failed: bool = False
    rate_limit_streak: int = 0
    cooldown_until: float = 0.0
    rate_limit_generation: int = 0


@dataclass
class _CircuitEntry:
    config: CircuitConfig
    state: CircuitState = CircuitState.CLOSED
    consecutive_failures: int = 0
    opened_at: float = 0.0
    half_open_in_flight: int = 0
    half_open_successes: int = 0
    half_open_epoch: int = 0
    next_probe_id: int = 0
    in_flight_probe_ids: set[int] = field(default_factory=set)
    permanently_failed: bool = False
    rate_limit_streak: int = 0
    rate_limit_cooldown_until: float = 0.0
    rate_limit_generation: int = 0
    keys: dict[str, _KeyState] = field(default_factory=dict)


class CircuitRegistry:
    """Thread-safe registry owning all circuit-breaker state under one lock."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        rng: random.Random | None = None,
    ) -> None:
        self._clock = clock
        self._rng = rng if rng is not None else random.Random()
        self._lock = threading.RLock()
        self._entries: dict[str, _CircuitEntry] = {}

    def _get_or_create_entry_locked(
        self, name: str, config: CircuitConfig | None = None
    ) -> _CircuitEntry:
        entry = self._entries.get(name)
        if entry is None:
            entry = _CircuitEntry(config=config if config is not None else CircuitConfig())
            self._entries[name] = entry
        return entry

    def _release_probe_locked(
        self, entry: _CircuitEntry, permit: CallPermit | None
    ) -> None:
        if (
            permit is None
            or not permit.is_half_open_probe
            or permit._probe_id is None
            or permit._epoch != entry.half_open_epoch
        ):
            return
        if permit._probe_id in entry.in_flight_probe_ids:
            entry.in_flight_probe_ids.remove(permit._probe_id)
            entry.half_open_in_flight = max(0, entry.half_open_in_flight - 1)

    def _validate_and_consume_permit_locked(
        self,
        entry: _CircuitEntry,
        name: str,
        key: str | None,
        permit: CallPermit | None,
    ) -> bool:
        if permit is None:
            return True
        if permit.name != name or permit.key != key:
            return False
        if permit.is_half_open_probe:
            if (
                permit._probe_id is None
                or permit._epoch != entry.half_open_epoch
                or permit._probe_id not in entry.in_flight_probe_ids
            ):
                return False
            entry.in_flight_probe_ids.remove(permit._probe_id)
            entry.half_open_in_flight = max(0, entry.half_open_in_flight - 1)
            return True
        return True

    def _compute_rate_limit_delay(
        self,
        cfg: CircuitConfig,
        streak: int,
        retry_after_s: float | None,
    ) -> float:
        base = float(cfg.rate_limit_base_backoff_s)
        cap = float(cfg.rate_limit_max_backoff_s)
        if base <= 0.0 or cap <= 0.0:
            raw = 0.0
        else:
            # IEEE-754 binary64 exponent overflow guard for math.ldexp (max exponent 1023).
            exponent = min(max(0, streak - 1), 1023)
            try:
                raw = min(cap, math.ldexp(base, exponent))
            except OverflowError:
                raw = cap
        jitter = raw * float(cfg.rate_limit_jitter_ratio) * self._rng.random()
        delay = max(0.0, raw + jitter)
        if retry_after_s is not None and _is_finite_number(retry_after_s):
            hint = float(retry_after_s)
            if hint >= 0.0 and hint > delay:
                delay = hint
        return delay

    def register(self, name: str, config: CircuitConfig) -> CircuitBreaker:
        """Create or update a circuit's config and return its bound handle."""
        with self._lock:
            entry = self._entries.get(name)
            existed = entry is not None
            if entry is None:
                self._entries[name] = _CircuitEntry(config=config)
            else:
                entry.config = config
        _emit_resilience_decision_effect(
            action="register_circuit",
            activation_mechanism="fractalpus.infra.resilience:CircuitRegistry.register",
            before="existing" if existed else "unregistered",
            after=f"registered:{name}",
            receipt_id=f"register:{name}",
            effective=True,
            detail={"circuit": name},
        )
        return CircuitBreaker(self, name)

    def get(self, name: str, config: CircuitConfig | None = None) -> CircuitBreaker:
        """Return a bound handle for ``name``, registering with defaults if absent."""
        with self._lock:
            self._get_or_create_entry_locked(name, config)
        return CircuitBreaker(self, name)

    def acquire(self, name: str, *, key: str | None = None) -> CallPermit:
        """Acquire permission to execute a call, or raise :class:`CircuitOpenError`."""
        permit: CallPermit | None = None
        open_error: CircuitOpenError | None = None
        prev_state = CircuitState.CLOSED
        try:
            with self._lock:
                entry = self._get_or_create_entry_locked(name)
                prev_state = entry.state
                now = self._clock()

                if entry.permanently_failed:
                    raise CircuitOpenError(
                        name=name,
                        state=entry.state,
                        key=key,
                        retry_after_s=0.0,
                        permanently_failed=True,
                        reason="circuit permanently failed",
                    )

                if entry.rate_limit_cooldown_until > 0.0:
                    if now < entry.rate_limit_cooldown_until:
                        raise CircuitOpenError(
                            name=name,
                            state=entry.state,
                            key=key,
                            retry_after_s=entry.rate_limit_cooldown_until - now,
                            permanently_failed=False,
                            reason="circuit rate-limited",
                        )
                    entry.rate_limit_cooldown_until = 0.0

                key_rl_gen = 0
                if key is not None:
                    key_state = entry.keys.get(key)
                    if key_state is not None:
                        key_rl_gen = key_state.rate_limit_generation
                        if key_state.permanently_failed:
                            raise CircuitOpenError(
                                name=name,
                                state=entry.state,
                                key=key,
                                retry_after_s=0.0,
                                permanently_failed=True,
                                reason="key permanently failed",
                            )
                        if key_state.cooldown_until > 0.0:
                            if now < key_state.cooldown_until:
                                raise CircuitOpenError(
                                    name=name,
                                    state=entry.state,
                                    key=key,
                                    retry_after_s=key_state.cooldown_until - now,
                                    permanently_failed=False,
                                    reason="key rate-limited",
                                )
                            key_state.cooldown_until = 0.0

                if entry.state is CircuitState.OPEN:
                    deadline = entry.opened_at + float(entry.config.timeout_s)
                    if now >= deadline:
                        entry.state = CircuitState.HALF_OPEN
                        entry.half_open_in_flight = 0
                        entry.half_open_successes = 0
                        entry.in_flight_probe_ids.clear()
                        entry.half_open_epoch += 1
                    else:
                        raise CircuitOpenError(
                            name=name,
                            state=CircuitState.OPEN,
                            key=key,
                            retry_after_s=max(0.0, deadline - now),
                            permanently_failed=False,
                            reason="circuit open",
                        )

                if entry.state is CircuitState.HALF_OPEN:
                    if entry.half_open_in_flight >= entry.config.half_open_max_calls:
                        raise CircuitOpenError(
                            name=name,
                            state=CircuitState.HALF_OPEN,
                            key=key,
                            retry_after_s=0.0,
                            permanently_failed=False,
                            reason="half-open probe limit reached",
                        )
                    probe_id = entry.next_probe_id
                    entry.next_probe_id += 1
                    entry.in_flight_probe_ids.add(probe_id)
                    entry.half_open_in_flight += 1
                    permit = CallPermit(
                        name=name,
                        key=key,
                        state_at_acquire=CircuitState.HALF_OPEN,
                        is_half_open_probe=True,
                        _probe_id=probe_id,
                        _epoch=entry.half_open_epoch,
                        _circuit_rl_gen=entry.rate_limit_generation,
                        _key_rl_gen=key_rl_gen,
                    )
                else:
                    permit = CallPermit(
                        name=name,
                        key=key,
                        state_at_acquire=CircuitState.CLOSED,
                        is_half_open_probe=False,
                        _probe_id=None,
                        _epoch=entry.half_open_epoch,
                        _circuit_rl_gen=entry.rate_limit_generation,
                        _key_rl_gen=key_rl_gen,
                    )
        except CircuitOpenError as exc:
            open_error = exc

        if open_error is not None:
            _emit_resilience_decision_effect(
                action="acquire_permit",
                activation_mechanism="fractalpus.bus_cells.cs_transport_cell:call_cs",
                before=open_error.state.value,
                after=f"denied:{open_error.reason}",
                receipt_id=f"denied:{name}:{open_error.state.value}",
                effective=False,
                detail={
                    "circuit": name,
                    "key": key,
                    "state": open_error.state.value,
                    "permanently_failed": open_error.permanently_failed,
                    "reason": open_error.reason,
                },
            )
            raise open_error

        assert permit is not None
        transitioned = prev_state is not permit.state_at_acquire
        acquire_detail: dict[str, Any] = {
            "circuit": name,
            "key": key,
            "state": permit.state_at_acquire.value,
            "transitioned": transitioned,
            "plumbing": True,
            "operational_credit": 0.0,
        }
        if not transitioned:
            acquire_detail["outcome"] = "noop"
        _emit_resilience_decision_effect(
            action="acquire_permit",
            activation_mechanism="fractalpus.bus_cells.cs_transport_cell:call_cs",
            before=prev_state.value,
            after=f"permit:{permit.state_at_acquire.value}",
            receipt_id=f"permit:{name}:{permit.state_at_acquire.value}",
            effective=False,
            plumbing=True,
            detail=acquire_detail,
        )
        return permit

    def record_success(
        self,
        name: str,
        *,
        key: str | None = None,
        permit: CallPermit | None = None,
    ) -> None:
        """Record a successful call outcome and release any half-open probe slot."""
        with self._lock:
            entry = self._get_or_create_entry_locked(name)
            prev_state = entry.state
            consumed = self._validate_and_consume_permit_locked(entry, name, key, permit)
            changed = False
            if consumed:
                if entry.consecutive_failures > 0:
                    entry.consecutive_failures = 0
                    changed = True

                if key is not None:
                    key_state = entry.keys.get(key)
                    if key_state is not None and (
                        permit is None or permit._key_rl_gen == key_state.rate_limit_generation
                    ):
                        if key_state.rate_limit_streak > 0 or key_state.cooldown_until > 0.0:
                            changed = True
                        key_state.rate_limit_streak = 0
                        key_state.cooldown_until = 0.0
                else:
                    if permit is None or permit._circuit_rl_gen == entry.rate_limit_generation:
                        if entry.rate_limit_streak > 0 or entry.rate_limit_cooldown_until > 0.0:
                            changed = True
                        entry.rate_limit_streak = 0
                        entry.rate_limit_cooldown_until = 0.0

                if entry.state is CircuitState.HALF_OPEN:
                    matching = permit is None or (
                        permit.is_half_open_probe and permit._epoch == entry.half_open_epoch
                    )
                    if matching:
                        changed = True
                        entry.half_open_successes += 1
                        if entry.half_open_successes >= entry.config.success_threshold:
                            entry.state = CircuitState.CLOSED
                            entry.opened_at = 0.0
                            entry.half_open_in_flight = 0
                            entry.half_open_successes = 0
                            entry.in_flight_probe_ids.clear()
                            entry.half_open_epoch += 1
            new_state = entry.state

        if consumed:
            transitioned = prev_state is not new_state
            success_detail: dict[str, Any] = {
                "circuit": name,
                "key": key,
                "transitioned": transitioned,
            }
            if not changed and not transitioned:
                success_detail["outcome"] = "noop"
            _emit_resilience_decision_effect(
                action="record_success",
                activation_mechanism="fractalpus.bus_cells.cs_transport_cell:call_cs",
                before=prev_state.value,
                after=f"state:{new_state.value}",
                receipt_id=f"success:{name}:{new_state.value}",
                effective=changed,
                detail=success_detail,
            )
        else:
            _emit_resilience_decision_effect(
                action="record_success",
                activation_mechanism="fractalpus.bus_cells.cs_transport_cell:call_cs",
                before=prev_state.value,
                after="ignored_stale_permit",
                receipt_id=f"success_ignored:{name}",
                effective=False,
                detail={"circuit": name, "key": key},
            )

    def record_failure(
        self,
        name: str,
        error_class: ErrorClass,
        *,
        key: str | None = None,
        retry_after_s: float | None = None,
        permit: CallPermit | None = None,
    ) -> None:
        """Record a failed call outcome according to ``error_class``."""
        with self._lock:
            entry = self._get_or_create_entry_locked(name)
            prev_state = entry.state
            consumed = self._validate_and_consume_permit_locked(entry, name, key, permit)
            is_perm = False
            if consumed:
                now = self._clock()

                if error_class is ErrorClass.TRANSIENT:
                    entry.consecutive_failures += 1
                    should_open = False
                    if entry.state is CircuitState.HALF_OPEN:
                        should_open = permit is None or (
                            permit.is_half_open_probe and permit._epoch == entry.half_open_epoch
                        )
                    elif entry.state is CircuitState.CLOSED:
                        should_open = entry.consecutive_failures >= entry.config.failure_threshold

                    if should_open:
                        entry.state = CircuitState.OPEN
                        entry.opened_at = now
                        entry.half_open_in_flight = 0
                        entry.half_open_successes = 0
                        entry.in_flight_probe_ids.clear()
                        entry.half_open_epoch += 1

                elif error_class is ErrorClass.RATE_LIMIT:
                    if key is not None:
                        key_state = entry.keys.get(key)
                        if key_state is None:
                            key_state = _KeyState()
                            entry.keys[key] = key_state
                        key_state.rate_limit_streak += 1
                        key_state.rate_limit_generation += 1
                        delay = self._compute_rate_limit_delay(
                            entry.config, key_state.rate_limit_streak, retry_after_s
                        )
                        key_state.cooldown_until = max(key_state.cooldown_until, now + delay)
                    else:
                        entry.rate_limit_streak += 1
                        entry.rate_limit_generation += 1
                        delay = self._compute_rate_limit_delay(
                            entry.config, entry.rate_limit_streak, retry_after_s
                        )
                        entry.rate_limit_cooldown_until = max(
                            entry.rate_limit_cooldown_until, now + delay
                        )

                elif error_class is ErrorClass.PERMANENT:
                    is_perm = True
                    if key is not None:
                        key_state = entry.keys.get(key)
                        if key_state is None:
                            key_state = _KeyState()
                            entry.keys[key] = key_state
                        key_state.permanently_failed = True
                    else:
                        entry.permanently_failed = True
            new_state = entry.state

        if consumed:
            _emit_resilience_decision_effect(
                action="record_failure",
                activation_mechanism="fractalpus.bus_cells.cs_transport_cell:call_cs",
                before=prev_state.value,
                after=f"state:{new_state.value}:{error_class.value}",
                receipt_id=f"failure:{name}:{error_class.value}:{new_state.value}",
                effective=True,
                detail={
                    "circuit": name,
                    "key": key,
                    "error_class": error_class.value,
                    "transitioned": prev_state is not new_state,
                    "permanently_failed": is_perm,
                },
            )
        else:
            _emit_resilience_decision_effect(
                action="record_failure",
                activation_mechanism="fractalpus.bus_cells.cs_transport_cell:call_cs",
                before=prev_state.value,
                after="ignored_stale_permit",
                receipt_id=f"failure_ignored:{name}",
                effective=False,
                detail={"circuit": name, "key": key},
            )

    def release_without_outcome(self, permit: CallPermit) -> None:
        """Release a half-open probe slot without recording success or failure."""
        with self._lock:
            entry = self._entries.get(permit.name)
            if entry is not None:
                self._release_probe_locked(entry, permit)

    def snapshot(self, name: str) -> CircuitSnapshot:
        """Return a defensive point-in-time snapshot of ``name``."""
        with self._lock:
            entry = self._get_or_create_entry_locked(name)
            now = self._clock()

            open_remaining = 0.0
            if entry.state is CircuitState.OPEN:
                open_remaining = max(0.0, (entry.opened_at + float(entry.config.timeout_s)) - now)

            rl_remaining = 0.0
            if entry.rate_limit_cooldown_until > 0.0:
                rl_remaining = max(0.0, entry.rate_limit_cooldown_until - now)

            cooldown_remaining = max(open_remaining, rl_remaining)

            key_states: dict[str, dict[str, object]] = {}
            for k, ks in entry.keys.items():
                k_remaining = max(0.0, ks.cooldown_until - now) if ks.cooldown_until > 0.0 else 0.0
                key_states[k] = {
                    "permanently_failed": ks.permanently_failed,
                    "rate_limit_streak": ks.rate_limit_streak,
                    "cooldown_remaining_s": k_remaining,
                    "cooldown_until": ks.cooldown_until,
                }

            return CircuitSnapshot(
                name=name,
                state=entry.state,
                consecutive_failures=entry.consecutive_failures,
                half_open_in_flight=entry.half_open_in_flight,
                permanently_failed=entry.permanently_failed,
                cooldown_remaining_s=cooldown_remaining,
                key_states=key_states,
            )

    def is_permanently_failed(self, name: str, *, key: str | None = None) -> bool:
        """Return whether the circuit (or specific ``key``) is permanently failed."""
        with self._lock:
            entry = self._entries.get(name)
            if entry is None:
                return False
            if entry.permanently_failed:
                return True
            if key is not None:
                ks = entry.keys.get(key)
                return ks.permanently_failed if ks is not None else False
            return False

    def state(self, name: str) -> CircuitState:
        """Return the current :class:`CircuitState` of ``name``."""
        with self._lock:
            entry = self._entries.get(name)
            return entry.state if entry is not None else CircuitState.CLOSED

    def reset(self, name: str, *, key: str | None = None) -> None:
        """Reset either a single ``key`` or the entire circuit back to ``CLOSED``."""
        with self._lock:
            entry = self._entries.get(name)
            prev_state = entry.state if entry is not None else None
            changed = False
            if entry is not None:
                if key is not None:
                    changed = entry.keys.pop(key, None) is not None
                else:
                    changed = (
                        entry.state is not CircuitState.CLOSED
                        or entry.consecutive_failures > 0
                        or entry.permanently_failed
                        or entry.rate_limit_streak > 0
                        or entry.rate_limit_cooldown_until > 0.0
                        or entry.half_open_in_flight > 0
                        or entry.half_open_successes > 0
                        or bool(entry.in_flight_probe_ids)
                        or bool(entry.keys)
                    )
                    entry.state = CircuitState.CLOSED
                    entry.consecutive_failures = 0
                    entry.opened_at = 0.0
                    entry.half_open_in_flight = 0
                    entry.half_open_successes = 0
                    entry.in_flight_probe_ids.clear()
                    entry.half_open_epoch += 1
                    entry.permanently_failed = False
                    entry.rate_limit_streak = 0
                    entry.rate_limit_cooldown_until = 0.0
                    entry.rate_limit_generation = 0
                    entry.keys.clear()
        if prev_state is not None:
            _emit_resilience_decision_effect(
                action="reset_circuit",
                activation_mechanism="fractalpus.infra.resilience:CircuitRegistry.reset",
                before=prev_state.value,
                after="reset:key" if key is not None else "reset:closed",
                receipt_id=f"reset:{name}",
                effective=changed,
                detail={"circuit": name, "key": key},
            )
        else:
            _emit_resilience_decision_effect(
                action="reset_circuit",
                activation_mechanism="fractalpus.infra.resilience:CircuitRegistry.reset",
                before="absent",
                after="noop",
                receipt_id=f"reset_noop:{name}",
                effective=False,
                detail={"circuit": name, "key": key},
            )

    def call(
        self,
        name: str,
        fn: Callable[..., _T],
        *args: Any,
        key: str | None = None,
        classifier: Callable[[BaseException], ErrorClass] = classify_error,
        **kwargs: Any,
    ) -> _T:
        """Execute a synchronous callable guarded by circuit ``name``."""
        permit = self.acquire(name, key=key)
        try:
            try:
                result = fn(*args, **kwargs)
            except Exception as exc:
                self.record_failure(
                    name,
                    _invoke_classifier(classifier, exc),
                    key=key,
                    retry_after_s=_extract_retry_after(exc),
                    permit=permit,
                )
                raise
            except BaseException:
                self.release_without_outcome(permit)
                raise
            self.record_success(name, key=key, permit=permit)
            return result
        finally:
            self.release_without_outcome(permit)

    async def acall(
        self,
        name: str,
        fn: Callable[..., Awaitable[_T]],
        *args: Any,
        key: str | None = None,
        classifier: Callable[[BaseException], ErrorClass] = classify_error,
        **kwargs: Any,
    ) -> _T:
        """Execute an async callable guarded by circuit ``name``."""
        permit = self.acquire(name, key=key)
        try:
            try:
                result = await fn(*args, **kwargs)
            except Exception as exc:
                self.record_failure(
                    name,
                    _invoke_classifier(classifier, exc),
                    key=key,
                    retry_after_s=_extract_retry_after(exc),
                    permit=permit,
                )
                raise
            except BaseException:
                self.release_without_outcome(permit)
                raise
            self.record_success(name, key=key, permit=permit)
            return result
        finally:
            self.release_without_outcome(permit)

    @contextmanager
    def guard(
        self,
        name: str,
        *,
        key: str | None = None,
        classifier: Callable[[BaseException], ErrorClass] = classify_error,
    ) -> Iterator[CallPermit]:
        """Synchronous context manager guarding a block with circuit ``name``."""
        permit = self.acquire(name, key=key)
        try:
            try:
                yield permit
            except Exception as exc:
                self.record_failure(
                    name,
                    _invoke_classifier(classifier, exc),
                    key=key,
                    retry_after_s=_extract_retry_after(exc),
                    permit=permit,
                )
                raise
            except BaseException:
                self.release_without_outcome(permit)
                raise
            else:
                self.record_success(name, key=key, permit=permit)
        finally:
            self.release_without_outcome(permit)

    @asynccontextmanager
    async def aguard(
        self,
        name: str,
        *,
        key: str | None = None,
        classifier: Callable[[BaseException], ErrorClass] = classify_error,
    ) -> AsyncIterator[CallPermit]:
        """Async context manager guarding a block with circuit ``name``."""
        permit = self.acquire(name, key=key)
        try:
            try:
                yield permit
            except Exception as exc:
                self.record_failure(
                    name,
                    _invoke_classifier(classifier, exc),
                    key=key,
                    retry_after_s=_extract_retry_after(exc),
                    permit=permit,
                )
                raise
            except BaseException:
                self.release_without_outcome(permit)
                raise
            else:
                self.record_success(name, key=key, permit=permit)
        finally:
            self.release_without_outcome(permit)


class CircuitBreaker:
    """Thin handle delegating all state and locking to its :class:`CircuitRegistry`."""

    def __init__(self, registry: CircuitRegistry, name: str) -> None:
        self._registry = registry
        self._name = name

    @property
    def name(self) -> str:
        return self._name

    @property
    def config(self) -> CircuitConfig:
        with self._registry._lock:
            entry = self._registry._get_or_create_entry_locked(self._name)
            return entry.config

    def acquire(self, *, key: str | None = None) -> CallPermit:
        return self._registry.acquire(self._name, key=key)

    def record_success(
        self,
        *,
        key: str | None = None,
        permit: CallPermit | None = None,
    ) -> None:
        self._registry.record_success(self._name, key=key, permit=permit)

    def record_failure(
        self,
        error_class: ErrorClass,
        *,
        key: str | None = None,
        retry_after_s: float | None = None,
        permit: CallPermit | None = None,
    ) -> None:
        self._registry.record_failure(
            self._name,
            error_class,
            key=key,
            retry_after_s=retry_after_s,
            permit=permit,
        )

    def release_without_outcome(self, permit: CallPermit) -> None:
        self._registry.release_without_outcome(permit)

    def snapshot(self) -> CircuitSnapshot:
        return self._registry.snapshot(self._name)

    def is_permanently_failed(self, *, key: str | None = None) -> bool:
        return self._registry.is_permanently_failed(self._name, key=key)

    def state(self) -> CircuitState:
        return self._registry.state(self._name)

    def reset(self, *, key: str | None = None) -> None:
        self._registry.reset(self._name, key=key)

    def call(
        self,
        fn: Callable[..., _T],
        *args: Any,
        key: str | None = None,
        classifier: Callable[[BaseException], ErrorClass] = classify_error,
        **kwargs: Any,
    ) -> _T:
        return self._registry.call(
            self._name, fn, *args, key=key, classifier=classifier, **kwargs
        )

    async def acall(
        self,
        fn: Callable[..., Awaitable[_T]],
        *args: Any,
        key: str | None = None,
        classifier: Callable[[BaseException], ErrorClass] = classify_error,
        **kwargs: Any,
    ) -> _T:
        return await self._registry.acall(
            self._name, fn, *args, key=key, classifier=classifier, **kwargs
        )

    def guard(
        self,
        *,
        key: str | None = None,
        classifier: Callable[[BaseException], ErrorClass] = classify_error,
    ):
        return self._registry.guard(self._name, key=key, classifier=classifier)

    def aguard(
        self,
        *,
        key: str | None = None,
        classifier: Callable[[BaseException], ErrorClass] = classify_error,
    ):
        return self._registry.aguard(self._name, key=key, classifier=classifier)


def compute_backoff_delay(
    attempt: int,
    *,
    base_s: float = 1.0,
    max_s: float = 60.0,
    jitter_ratio: float = 0.2,
    retry_after_s: float | None = None,
    rng: random.Random | None = None,
) -> float:
    """Compute exponential backoff with bounded jitter, honoring ``retry_after_s``."""
    base = max(0.0, float(base_s))
    cap = max(0.0, float(max_s))
    ratio = min(1.0, max(0.0, float(jitter_ratio)))
    if base <= 0.0 or cap <= 0.0:
        raw = 0.0
    else:
        exponent = min(max(0, int(attempt) - 1), 1023)
        try:
            raw = min(cap, math.ldexp(base, exponent))
        except OverflowError:
            raw = cap
    rand_val = rng.random() if rng is not None else random.random()
    jitter = raw * ratio * rand_val
    delay = max(0.0, raw + jitter)
    if retry_after_s is not None and _is_finite_number(retry_after_s):
        hint = float(retry_after_s)
        if hint >= 0.0 and hint > delay:
            delay = hint
    return delay


def run_with_resilience(
    breaker: CircuitBreaker,
    fn: Callable[[], _T],
    *,
    key: str | None = None,
    max_attempts: int = 3,
    sleep_fn: Callable[[float], None] | None = None,
    classifier: Callable[[BaseException], ErrorClass] = classify_error,
) -> _T:
    """Execute ``fn`` through ``breaker`` with bounded retries and exponential backoff."""
    attempts = max(1, int(max_attempts))
    sleeper = sleep_fn if sleep_fn is not None else time.sleep

    for attempt in range(1, attempts + 1):
        try:
            return breaker.call(fn, key=key, classifier=classifier)
        except CircuitOpenError as exc:
            if exc.permanently_failed or attempt >= attempts:
                raise
            if exc.retry_after_s > 0.0:
                sleeper(exc.retry_after_s)
        except Exception as exc:
            error_class = _invoke_classifier(classifier, exc)
            if error_class is ErrorClass.PERMANENT or attempt >= attempts:
                raise
            cfg = breaker.config
            delay = compute_backoff_delay(
                attempt,
                base_s=cfg.rate_limit_base_backoff_s,
                max_s=cfg.rate_limit_max_backoff_s,
                jitter_ratio=cfg.rate_limit_jitter_ratio,
                retry_after_s=_extract_retry_after(exc),
            )
            if delay > 0.0:
                sleeper(delay)
    raise AssertionError("unreachable")


__all__ = [
    "CallPermit",
    "CircuitBreaker",
    "CircuitConfig",
    "CircuitOpenError",
    "CircuitRegistry",
    "CircuitSnapshot",
    "CircuitState",
    "ErrorClass",
    "classify_error",
    "compute_backoff_delay",
    "run_with_resilience",
]
