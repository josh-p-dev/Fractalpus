"""Dead-endpoint circuit breaker and comms push helper.

Pure Python 3.10+ stdlib only, LF line endings, zero import-time side effects.
"""
from __future__ import annotations

import errno
import socket
import threading
import time
import urllib.error
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

__all__ = [
    "DeadEndpointCircuitBreaker",
    "comms_push",
    "get_default_breaker",
    "is_connection_refused_error",
]

_REFUSED_ERRNOS = frozenset({
    errno.ECONNREFUSED,
    10061,  # Windows WSAECONNREFUSED
    111,    # Linux ECONNREFUSED
    61,     # macOS/BSD ECONNREFUSED
})

_REFUSED_TEXT_MARKERS = (
    "winerror 10061",
    "econnrefused",
    "connectionrefusederror",
)


def is_connection_refused_error(exc_or_text: Any) -> bool:
    """Return True if *exc_or_text* represents a connection-refused error."""
    if exc_or_text is None:
        return False
    if isinstance(exc_or_text, ConnectionRefusedError):
        return True
    if isinstance(exc_or_text, urllib.error.URLError):
        reason = getattr(exc_or_text, "reason", None)
        if reason is not None and is_connection_refused_error(reason):
            return True
    if isinstance(exc_or_text, OSError):
        if getattr(exc_or_text, "winerror", None) == 10061:
            return True
        if getattr(exc_or_text, "errno", None) in _REFUSED_ERRNOS:
            return True
    text = str(exc_or_text).lower()
    return any(marker in text for marker in _REFUSED_TEXT_MARKERS)


class DeadEndpointCircuitBreaker:
    """Thread-safe per-endpoint TTL circuit breaker for dead endpoints."""

    def __init__(
        self,
        *,
        base_ttl_s: float = 30.0,
        max_ttl_s: float | None = None,
    ) -> None:
        self._base_ttl_s = max(0.0, float(base_ttl_s))
        self._max_ttl_s = None if max_ttl_s is None else max(0.0, float(max_ttl_s))
        self._lock = threading.Lock()
        self._states: dict[str, dict[str, Any]] = {}

    def _compute_ttl_s(self, failures: int) -> float:
        exponent = min(max(failures - 1, 0), 6)
        ttl_s = self._base_ttl_s * (2 ** exponent)
        if self._max_ttl_s is not None:
            ttl_s = min(ttl_s, self._max_ttl_s)
        return ttl_s

    def is_open(self, endpoint: str, now: float | None = None) -> bool:
        """Return True when the circuit for *endpoint* is currently open."""
        current = time.monotonic() if now is None else float(now)
        with self._lock:
            state = self._states.get(endpoint)
            if state is None:
                return False
            return current < float(state["open_until"])

    def record_failure(
        self,
        endpoint: str,
        error: Any = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Record a failure for *endpoint*, opening the circuit immediately on the 1st failure."""
        current = time.monotonic() if now is None else float(now)
        error_text = "" if error is None else str(error)
        with self._lock:
            prev = self._states.get(endpoint)
            failures = int(prev["failures"]) + 1 if prev is not None else 1
            ttl_s = self._compute_ttl_s(failures)
            state: dict[str, Any] = {
                "endpoint": endpoint,
                "failures": failures,
                "last_failure_at": current,
                "ttl_s": ttl_s,
                "open_until": current + ttl_s,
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


def _parse_endpoint_host_port(endpoint: str) -> tuple[str, int]:
    """Parse (host, port) from http://, https://, tcp://, or host:port endpoints."""
    raw = str(endpoint).strip()
    if "://" in raw:
        parsed = urlsplit(raw)
        host = parsed.hostname
        if not host:
            raise ValueError(f"Invalid endpoint host: {endpoint!r}")
        if parsed.port is not None:
            return host, parsed.port
        if parsed.scheme == "https":
            return host, 443
        if parsed.scheme == "http":
            return host, 80
        raise ValueError(f"Missing endpoint port: {endpoint!r}")
    parsed = urlsplit(f"//{raw}")
    host = parsed.hostname
    if not host or parsed.port is None:
        raise ValueError(f"Invalid host:port endpoint: {endpoint!r}")
    return host, parsed.port


def _default_tcp_dial(endpoint: str, timeout_s: float) -> None:
    host, port = _parse_endpoint_host_port(endpoint)
    with socket.create_connection((host, port), timeout=timeout_s):
        return


def comms_push(
    endpoint: str,
    payload: Any = None,
    *,
    dial_fn: Callable[[str, Any], Any] | None = None,
    breaker: DeadEndpointCircuitBreaker | None = None,
    timeout_s: float = 2.0,
    now: float | None = None,
) -> dict[str, Any]:
    """Push *payload* to *endpoint* guarded by a dead-endpoint circuit breaker."""
    active_breaker = get_default_breaker() if breaker is None else breaker
    if active_breaker.is_open(endpoint, now=now):
        state = active_breaker.get_state(endpoint) or {}
        return {
            "ok": False,
            "status": "circuit_open",
            "endpoint": endpoint,
            "dialed": False,
            "circuit_open": True,
            "error": "circuit_open_dead_endpoint",
            "failures": state.get("failures", 0),
            "open_until": state.get("open_until"),
        }

    try:
        if dial_fn is not None:
            dial_result = dial_fn(endpoint, payload)
        else:
            _default_tcp_dial(endpoint, timeout_s=timeout_s)
            dial_result = None
    except Exception as exc:  # noqa: BLE001
        if is_connection_refused_error(exc):
            state = active_breaker.record_failure(endpoint, error=exc, now=now)
            return {
                "ok": False,
                "status": "connection_refused",
                "endpoint": endpoint,
                "circuit_opened": True,
                "dialed": True,
                "error": str(exc),
                "failures": state["failures"],
                "open_until": state["open_until"],
            }
        return {
            "ok": False,
            "status": "error",
            "endpoint": endpoint,
            "circuit_opened": False,
            "dialed": True,
            "error": str(exc),
        }

    active_breaker.record_success(endpoint)
    result: dict[str, Any] = {
        "ok": True,
        "status": "sent",
        "endpoint": endpoint,
        "dialed": True,
    }
    if dial_result is not None:
        result["result"] = dial_result
    return result
