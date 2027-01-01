"""Thread-safe per-endpoint dead-endpoint circuit breaker.

Prevents Windows WSAECONNREFUSED (10061) and POSIX ECONNREFUSED retry storms
against dead endpoints using configurable failure thresholds, exponential
cooldown backoff, half-open single-probe recovery, and stale-entry eviction.

Pure Python 3.10+ stdlib only, LF line endings, zero import-time side effects.
"""
from __future__ import annotations

import errno
import re
import threading
import time
import urllib.error
from typing import Any

__all__ = [
    "DeadEndpointCircuitBreaker",
    "get_default_breaker",
    "is_connection_refused_error",
]

_REFUSED_ERRNOS = frozenset({
    errno.ECONNREFUSED,
    10061,  # Windows WSAECONNREFUSED
    111,    # Linux ECONNREFUSED
    61,     # macOS/BSD ECONNREFUSED
})

_CONN_REFUSED_TEXT_RE = re.compile(
    r"(?i)(?:winerror\s*10061|\b10061\b|\beconnrefused\b|connectionrefusederror|connection\s+refused)"
)


def is_connection_refused_error(exc_or_text: Any) -> bool:
    """Return True if *exc_or_text* indicates a connection-refused error."""
    seen: set[int] = set()

    def _check(item: Any) -> bool:
        if item is None:
            return False
        obj_id = id(item)
        if obj_id in seen:
            return False
        seen.add(obj_id)

        if isinstance(item, ConnectionRefusedError):
            return True
        if isinstance(item, OSError) and (
            getattr(item, "winerror", None) == 10061
            or getattr(item, "errno", None) in _REFUSED_ERRNOS
        ):
            return True
        if isinstance(item, urllib.error.URLError) and _check(item.reason):
            return True
        if isinstance(item, BaseException):
            if _CONN_REFUSED_TEXT_RE.search(str(item)):
                return True
            if _check(item.__cause__):
                return True
            return bool(_check(item.__context__))
        if isinstance(item, dict):
            return _check(item.get("error")) or _check(item.get("reason"))
        if isinstance(item, str):
            return bool(_CONN_REFUSED_TEXT_RE.search(item))
        return False

    return _check(exc_or_text)


class DeadEndpointCircuitBreaker:
    """Thread-safe per-endpoint TTL circuit breaker for dead endpoints.

    When an endpoint accumulates *failure_threshold* consecutive failures,
    the circuit opens for an exponentially growing cooldown window bounded
    by *max_ttl_s*. Once ``now >= open_until``, a single half-open probe is
    allowed; success clears the state, while failure re-opens the circuit
    with increased backoff. Expired stale entries are evicted automatically
    and on demand via :meth:`evict_stale`.
    """

    def __init__(
        self,
        *,
        failure_threshold: int = 1,
        base_ttl_s: float = 30.0,
        max_ttl_s: float | None = None,
        stale_after_s: float | None = None,
    ) -> None:
        self._failure_threshold = max(1, int(failure_threshold))
        self._base_ttl_s = max(0.0, float(base_ttl_s))
        self._max_ttl_s = None if max_ttl_s is None else max(0.0, float(max_ttl_s))
        self._stale_after_s = (
            None if stale_after_s is None else max(0.0, float(stale_after_s))
        )
        self._lock = threading.Lock()
        self._states: dict[str, dict[str, Any]] = {}

    def _compute_ttl_s(self, open_count: int) -> float:
        exponent = min(max(open_count - 1, 0), 6)
        ttl_s = self._base_ttl_s * (2 ** exponent)
        if self._max_ttl_s is not None:
            ttl_s = min(ttl_s, self._max_ttl_s)
        return ttl_s

    def _stale_cutoff_s(self, state: dict[str, Any]) -> float:
        if self._stale_after_s is not None:
            return self._stale_after_s
        ttl_s = float(state.get("ttl_s") or 0.0)
        base = self._max_ttl_s if self._max_ttl_s is not None else max(ttl_s, self._base_ttl_s)
        return max(base * 2.0, 1.0)

    def _evict_stale_locked(self, current: float) -> int:
        to_remove: list[str] = []
        for endpoint, state in self._states.items():
            open_until = float(state.get("open_until") or 0.0)
            last_failure_at = float(state.get("last_failure_at") or 0.0)
            is_open = bool(state.get("is_open"))
            cutoff = self._stale_cutoff_s(state)
            if is_open:
                if current >= open_until + cutoff:
                    to_remove.append(endpoint)
            elif current >= last_failure_at + cutoff:
                to_remove.append(endpoint)
        for endpoint in to_remove:
            del self._states[endpoint]
        return len(to_remove)

    def evict_stale(self, now: float | None = None) -> int:
        """Evict expired stale endpoint entries and return the count removed."""
        current = time.monotonic() if now is None else float(now)
        with self._lock:
            return self._evict_stale_locked(current)

    def is_open(self, endpoint: str, now: float | None = None) -> bool:
        """Return True when the circuit for *endpoint* is currently open."""
        current = time.monotonic() if now is None else float(now)
        with self._lock:
            self._evict_stale_locked(current)
            state = self._states.get(endpoint)
            if state is None or not state.get("is_open"):
                return False
            return current < float(state["open_until"])

    def record_failure(
        self,
        endpoint: str,
        error: Any = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Record a failure for *endpoint*, opening once *failure_threshold* is reached."""
        current = time.monotonic() if now is None else float(now)
        error_text = "" if error is None else str(error)
        with self._lock:
            self._evict_stale_locked(current)
            prev = self._states.get(endpoint)
            prev_failures = int(prev["failures"]) if prev is not None else 0
            prev_open_count = int(prev.get("open_count", 0)) if prev is not None else 0
            was_open = bool(prev.get("is_open")) if prev is not None else False
            failures = prev_failures + 1

            should_open = was_open or failures >= self._failure_threshold
            if should_open:
                open_count = prev_open_count + 1
                ttl_s = self._compute_ttl_s(open_count)
                open_until = current + ttl_s
            else:
                open_count = prev_open_count
                ttl_s = 0.0
                open_until = 0.0

            state: dict[str, Any] = {
                "endpoint": endpoint,
                "failures": failures,
                "open_count": open_count,
                "is_open": should_open,
                "last_failure_at": current,
                "ttl_s": ttl_s,
                "open_until": open_until,
                "last_error": error_text,
            }
            self._states[endpoint] = state
            return dict(state)

    def record_success(self, endpoint: str) -> None:
        """Clear circuit breaker state after a successful push to *endpoint*."""
        with self._lock:
            self._states.pop(endpoint, None)

    def refresh_endpoint(self, endpoint: str) -> None:
        """Reset circuit breaker state when *endpoint* re-registers."""
        with self._lock:
            self._states.pop(endpoint, None)

    def get_state(self, endpoint: str) -> dict[str, Any] | None:
        """Return a snapshot of the breaker state for *endpoint*, or None."""
        with self._lock:
            state = self._states.get(endpoint)
            return dict(state) if state is not None else None

    def tracked_endpoints(self) -> tuple[str, ...]:
        """Return a snapshot tuple of currently tracked endpoint keys."""
        with self._lock:
            return tuple(self._states.keys())


_DEFAULT_BREAKER_LOCK = threading.Lock()
_DEFAULT_BREAKER: DeadEndpointCircuitBreaker | None = None


def get_default_breaker() -> DeadEndpointCircuitBreaker:
    """Return the process-wide default DeadEndpointCircuitBreaker singleton."""
    global _DEFAULT_BREAKER
    if _DEFAULT_BREAKER is None:
        with _DEFAULT_BREAKER_LOCK:
            if _DEFAULT_BREAKER is None:
                _DEFAULT_BREAKER = DeadEndpointCircuitBreaker()
    return _DEFAULT_BREAKER
