"""Dead-endpoint circuit breaker and comms push helper.

Pure Python 3.10+ stdlib only, LF line endings, zero import-time side effects.
"""
from __future__ import annotations

import socket
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from fractalpus.comms.dead_endpoint_breaker import (
    DeadEndpointCircuitBreaker,
    get_default_breaker,
    is_connection_refused_error,
)

__all__ = [
    "DeadEndpointCircuitBreaker",
    "comms_push",
    "get_default_breaker",
    "is_connection_refused_error",
]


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
                "circuit_opened": bool(state.get("is_open", True)),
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
