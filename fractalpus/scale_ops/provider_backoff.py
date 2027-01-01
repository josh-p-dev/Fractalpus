"""Per-provider jittered exponential backoff respecting HTTP ``Retry-After``.

Backoff state is strictly isolated per normalized provider name so that HTTP 429
bursts on one provider never delay calls to another. A ``threading.Lock`` guards
only quick dictionary/state transitions and is never held while sleeping or
executing user callbacks.
"""

from __future__ import annotations

import math
import random
import sqlite3
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, TypeVar

from fractalpus.scale_ops.global_backpressure_broker import (
    GlobalBackpressureBroker,
    is_secondary_rate_limit_403,
)

T = TypeVar("T")

DEFAULT_PROVIDERS: tuple[str, ...] = (
    "github",
    "openrouter",
    "jev",
    "antigravity_cs",
)


def _normalize_provider(provider: str) -> str:
    return provider.strip().lower()


def parse_retry_after(
    value: str | float | None,
    *,
    now_wall: float | None = None,
) -> float | None:
    """Parse an HTTP ``Retry-After`` header value into delay seconds.

    Supports:
    - Numeric delta-seconds (``int``/``float`` or numeric strings such as
      ``"30"`` or ``"1.5"``). Negative values are clamped to ``0.0``; ``NaN``
      and infinities return ``None``.
    - HTTP-date formats parsed via :func:`email.utils.parsedate_to_datetime`,
      computed relative to ``now_wall`` (defaults to ``time.time()``) and
      clamped to ``>= 0.0``.
    """
    if value is None or isinstance(value, bool):
        return None

    if isinstance(value, (int, float)):
        seconds = float(value)
        if not math.isfinite(seconds):
            return None
        return max(0.0, seconds)

    if not isinstance(value, str):
        return None

    text = value.strip()
    if not text:
        return None

    try:
        seconds = float(text)
    except ValueError:
        pass
    else:
        if not math.isfinite(seconds):
            return None
        return max(0.0, seconds)

    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None

    if dt is None:
        return None

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)

    reference = time.time() if now_wall is None else float(now_wall)
    ref_dt = datetime.fromtimestamp(reference, tz=timezone.utc)
    delta = (dt - ref_dt).total_seconds()
    if not math.isfinite(delta):
        return None
    return max(0.0, delta)


def _default_is_rate_limit_error(exc: BaseException) -> bool:
    for attr in ("status_code", "code", "status"):
        status = getattr(exc, attr, None)
        if status == 429:
            return True
        if is_secondary_rate_limit_403(
            status,
            headers=getattr(exc, "headers", None),
            body=str(exc),
        ):
            return True
    message = str(exc).lower()
    return "429" in message or "rate limit" in message


def _default_retry_after_extractor(exc: BaseException) -> str | int | float | None:
    direct = getattr(exc, "retry_after", None)
    if direct is not None:
        return direct
    headers = getattr(exc, "headers", None)
    if isinstance(headers, Mapping):
        if "Retry-After" in headers:
            return headers["Retry-After"]
        if "retry-after" in headers:
            return headers["retry-after"]
        for key, val in headers.items():
            if isinstance(key, str) and key.lower() == "retry-after":
                return val
    return None


@dataclass(frozen=True)
class BackoffReceipt:
    """Audit receipt returned by :meth:`ProviderBackoffManager.execute_with_backoff`."""

    provider: str
    attempts: int
    succeeded: bool
    total_sleep_seconds: float
    sleeps: tuple[float, ...]
    retry_after_used: bool
    last_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize this receipt to a JSON-friendly dictionary."""
        return {
            "provider": self.provider,
            "attempts": self.attempts,
            "succeeded": self.succeeded,
            "total_sleep_seconds": self.total_sleep_seconds,
            "sleeps": list(self.sleeps),
            "retry_after_used": self.retry_after_used,
            "last_error": self.last_error,
        }


@dataclass
class _ProviderState:
    consecutive_failures: int = 0
    next_allowed_at: float = 0.0


class ProviderBackoffManager:
    """Thread-safe, per-provider exponential backoff manager with jitter."""

    def __init__(
        self,
        *,
        base_delay_seconds: float = 1.0,
        max_delay_seconds: float = 60.0,
        jitter_ratio: float = 0.2,
        clock: Callable[[], float] | None = None,
        wall_clock: Callable[[], float] | None = None,
        rng: random.Random | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        lease_dir: str | Path | None = None,
        env: Mapping[str, str] | None = None,
        sync_shared: bool | None = None,
        backpressure_broker: GlobalBackpressureBroker | None = None,
        backpressure_state_path: str | Path | None = None,
    ) -> None:
        self._base_delay_seconds = max(0.0, float(base_delay_seconds))
        self._max_delay_seconds = max(self._base_delay_seconds, float(max_delay_seconds))
        self._jitter_ratio = max(0.0, float(jitter_ratio))
        self._clock: Callable[[], float] = clock if clock is not None else time.monotonic
        self._wall_clock: Callable[[], float] = wall_clock if wall_clock is not None else time.time
        self._rng: random.Random = rng if rng is not None else random.Random()
        self._sleep_fn: Callable[[float], None] = sleep_fn if sleep_fn is not None else time.sleep
        self._lease_dir = lease_dir
        self._env = env
        self._sync_shared = (
            lease_dir is not None if sync_shared is None else bool(sync_shared)
        )
        if backpressure_broker is not None:
            self._backpressure_broker: GlobalBackpressureBroker | None = backpressure_broker
        elif backpressure_state_path is not None:
            self._backpressure_broker = GlobalBackpressureBroker(
                state_path=backpressure_state_path,
                wall_clock=self._wall_clock,
            )
        else:
            self._backpressure_broker = None
        self._lock = threading.Lock()
        self._states: dict[str, _ProviderState] = {}

    def parse_retry_after(
        self,
        value: str | float | None,
        *,
        now_wall: float | None = None,
    ) -> float | None:
        """Parse an HTTP ``Retry-After`` value using this manager's wall clock."""
        ref = self._wall_clock() if now_wall is None else now_wall
        return parse_retry_after(value, now_wall=ref)

    def _compute_exponential_delay(self, consecutive_failures: int) -> float:
        exponent = max(0, consecutive_failures - 1)
        raw: float | None = None
        try:
            from fractalpus.scale_ops.native_backoff_bridge import (
                compute_backoff_window,
            )

            window = compute_backoff_window(
                consecutive_failures=consecutive_failures,
                base_delay_seconds=self._base_delay_seconds,
                max_delay_seconds=self._max_delay_seconds,
                http_429=True,
            )
            delay_val = window.get("delay_seconds") if isinstance(window, Mapping) else None
            if isinstance(delay_val, (int, float)) and not isinstance(delay_val, bool):
                candidate = float(delay_val)
                if math.isfinite(candidate):
                    raw = max(0.0, min(self._max_delay_seconds, candidate))
        except (ImportError, OSError, RuntimeError, TypeError, ValueError):
            raw = None
        if raw is None:
            raw = min(self._max_delay_seconds, self._base_delay_seconds * (2.0**exponent))
        if self._jitter_ratio <= 0.0 or raw <= 0.0:
            return raw
        spread = raw * self._jitter_ratio
        jittered = raw + self._rng.uniform(-spread, spread)
        return max(0.0, min(self._max_delay_seconds, jittered))

    def record_rate_limit(
        self,
        provider: str,
        retry_after: str | float | None = None,
    ) -> float:
        """Record a rate-limit event for ``provider`` and return the chosen delay."""
        key = _normalize_provider(provider)
        parsed_retry_after = self.parse_retry_after(retry_after)
        with self._lock:
            state = self._states.get(key)
            if state is None:
                state = _ProviderState()
                self._states[key] = state
            state.consecutive_failures += 1
            if parsed_retry_after is not None:
                delay = parsed_retry_after
            else:
                delay = self._compute_exponential_delay(state.consecutive_failures)
            state.next_allowed_at = self._clock() + delay
        if self._backpressure_broker is not None:
            try:
                self._backpressure_broker.record_rate_limit(
                    key,
                    retry_after=retry_after,
                )
            except OSError:
                pass
        if self._sync_shared:
            try:
                from fractalpus.bus.machine_pressure_broker import (
                    record_provider_cooldown,
                )

                record_provider_cooldown(
                    key,
                    delay,
                    lease_dir=self._lease_dir,
                    env=self._env,
                    now_epoch=self._wall_clock(),
                )
            except (ImportError, OSError, sqlite3.Error):
                pass
        return delay

    def record_success(self, provider: str) -> None:
        """Reset rate-limit state for ``provider`` after a successful call."""
        key = _normalize_provider(provider)
        with self._lock:
            state = self._states.get(key)
            if state is not None:
                state.consecutive_failures = 0
                state.next_allowed_at = 0.0
        if self._backpressure_broker is not None:
            try:
                self._backpressure_broker.record_success(key)
            except OSError:
                pass
        if self._sync_shared:
            try:
                from fractalpus.bus.machine_pressure_broker import (
                    clear_provider_cooldown,
                )

                clear_provider_cooldown(
                    key,
                    lease_dir=self._lease_dir,
                    env=self._env,
                )
            except (ImportError, OSError, sqlite3.Error):
                pass

    def get_shared_cooldown(self, provider: str) -> dict[str, Any]:
        """Return the shared cross-process cooldown record for ``provider``."""
        key = _normalize_provider(provider)
        try:
            from fractalpus.bus.machine_pressure_broker import (
                get_provider_cooldown,
            )

            return get_provider_cooldown(
                key,
                lease_dir=self._lease_dir,
                env=self._env,
                now_epoch=self._wall_clock(),
            )
        except (ImportError, OSError, sqlite3.Error):
            return {
                "provider": key,
                "active": False,
                "retry_after_until_epoch": 0.0,
                "retry_after_until_utc": "",
                "retry_after_seconds": 0.0,
                "recent_429_count": 0,
                "updated_utc": "",
            }

    def get_retry_after_until_utc(self, provider: str) -> str | None:
        """Return ISO-8601 UTC timestamp for when ``provider`` cooldown expires."""
        cooldown = self.get_shared_cooldown(provider)
        until_utc = str(cooldown.get("retry_after_until_utc", "")).strip()
        if cooldown.get("active") and until_utc:
            return until_utc
        remaining = self.next_delay_seconds(provider)
        if remaining > 0.0:
            return datetime.fromtimestamp(
                self._wall_clock() + remaining,
                tz=timezone.utc,
            ).isoformat()
        return None

    def next_delay_seconds(self, provider: str) -> float:
        """Return remaining wait seconds for ``provider`` (``0.0`` if clear)."""
        key = _normalize_provider(provider)
        with self._lock:
            state = self._states.get(key)
            local_remaining = (
                0.0 if state is None else max(0.0, state.next_allowed_at - self._clock())
            )
        broker_remaining = 0.0
        if self._backpressure_broker is not None:
            try:
                broker_remaining = max(
                    0.0,
                    self._backpressure_broker.recommended_delay_seconds(key),
                )
            except OSError:
                broker_remaining = 0.0
        if not self._sync_shared:
            return max(local_remaining, broker_remaining)
        shared_remaining = 0.0
        try:
            from fractalpus.bus.machine_pressure_broker import (
                get_provider_cooldown,
            )

            cooldown = get_provider_cooldown(
                key,
                lease_dir=self._lease_dir,
                env=self._env,
                now_epoch=self._wall_clock(),
            )
            shared_remaining = max(0.0, float(cooldown.get("retry_after_seconds", 0.0)))
        except (ImportError, OSError, sqlite3.Error):
            shared_remaining = 0.0
        return max(local_remaining, broker_remaining, shared_remaining)

    def execute_with_backoff(
        self,
        provider: str,
        fn: Callable[[], T],
        *,
        max_attempts: int = 5,
        retry_after_extractor: Callable[[BaseException], str | int | float | None] | None = None,
        is_rate_limit_error: Callable[[BaseException], bool] | None = None,
    ) -> tuple[T, BackoffReceipt]:
        """Execute ``fn`` with per-provider retry/backoff on rate-limit errors.

        Neither ``sleep_fn`` nor ``fn`` is ever called while holding the lock.
        Non-rate-limit exceptions are immediately re-raised.
        """
        if max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")

        key = _normalize_provider(provider)
        check_rate_limit = (
            is_rate_limit_error
            if is_rate_limit_error is not None
            else _default_is_rate_limit_error
        )
        extract_retry_after = (
            retry_after_extractor
            if retry_after_extractor is not None
            else _default_retry_after_extractor
        )

        sleeps: list[float] = []
        retry_after_used = False
        last_error: str | None = None

        for attempt in range(1, max_attempts + 1):
            pending_wait = self.next_delay_seconds(key)
            if pending_wait > 0.0:
                self._sleep_fn(pending_wait)
                sleeps.append(pending_wait)

            try:
                result = fn()
            except BaseException as exc:
                if not check_rate_limit(exc):
                    raise
                last_error = str(exc)
                raw_retry_after = extract_retry_after(exc)
                parsed_retry_after = self.parse_retry_after(raw_retry_after)
                if parsed_retry_after is not None:
                    retry_after_used = True
                delay = self.record_rate_limit(key, retry_after=raw_retry_after)
                if attempt >= max_attempts:
                    raise
                if delay > 0.0:
                    self._sleep_fn(delay)
                    sleeps.append(delay)
            else:
                self.record_success(key)
                receipt = BackoffReceipt(
                    provider=key,
                    attempts=attempt,
                    succeeded=True,
                    total_sleep_seconds=sum(sleeps),
                    sleeps=tuple(sleeps),
                    retry_after_used=retry_after_used,
                    last_error=last_error,
                )
                return result, receipt

        raise RuntimeError(f"Unreachable backoff state for provider {key!r}")


ProviderBackoff = ProviderBackoffManager

__all__ = [
    "DEFAULT_PROVIDERS",
    "BackoffReceipt",
    "ProviderBackoff",
    "ProviderBackoffManager",
    "parse_retry_after",
]
