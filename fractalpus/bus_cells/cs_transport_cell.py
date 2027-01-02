"""ConversationService HTTP transport, backpressure state, and SendMessage wrapper."""

from __future__ import annotations

import atexit
import errno
import http.client
import io
import ipaddress
import math
import select
import socket
import ssl
import threading
import urllib.parse
from collections import deque
from contextlib import suppress

from fractalpus.effective_work import PLUMBING_CS_METHODS

from ._cs_endpoint_store import (
    clear_published_endpoint_cache,
    load_fresh_cs_endpoint,  # noqa: F401
    publish_cs_endpoint,
    refresh_cs_credentials,
    resolve_cs_credentials,
)
from ._shared import (
    Any,
    ErrorClass,
    _atomic_write_json,
    _manifest_file_lock,
    classify_error,
    datetime,
    get_org_bus,
    json,
    os,
    pathlib,
    re,
    time,
    timezone,
    urllib,
)

_PLUMBING_CS_METHODS = PLUMBING_CS_METHODS

_IDEMPOTENT_CS_METHODS: frozenset[str] = frozenset({
    "UpdateConversation",
    "GetConversation",
    "ListConversations",
    "GetAllCascadeTrajectories",
    "GetCascadeTrajectory",
    "GetUserStatus",
    "Ping",
})
_IDEMPOTENT_RETRY_BACKOFFS: tuple[float, ...] = (0.05, 0.15)
_IDEMPOTENT_TRANSIENT_EXCS = (
    TimeoutError,
    socket.timeout,
    ConnectionResetError,
    http.client.RemoteDisconnected,
)

_ORIG_URLOPEN = urllib.request.urlopen

_CS_POOL_LOCK = threading.Lock()
_CS_IDLE_POOL: dict[tuple[str, str, int, str], deque[http.client.HTTPConnection]] = {}


def _parse_cs_endpoint(addr: str) -> tuple[str, str, int, str, str]:
    """Parse bare host[:port] or full http(s):// URL and normalize loopback hosts.

    Returns ``(scheme, host, port, base_path, netloc)`` where ``localhost``,
    ``::1``, and ``[::1]`` (case-insensitive) are normalized to ``127.0.0.1``.
    Non-localhost hostnames, schemes (``http`` vs ``https``), and explicit/default
    ports are preserved.
    """
    raw = str(addr or "").strip()
    if not raw:
        raise ValueError("Empty ConversationService endpoint address.")

    if "://" in raw:
        parsed = urllib.parse.urlsplit(raw)
        scheme = (parsed.scheme or "http").lower()
        if scheme not in ("http", "https"):
            raise ValueError(f"Unsupported ConversationService scheme: {scheme!r}")
        raw_host = parsed.hostname or ""
        explicit_port = parsed.port
        base_path = parsed.path or ""
    else:
        candidate = raw
        if not candidate.startswith("[") and candidate.count(":") > 1:
            try:
                ipaddress.ip_address(candidate)
                candidate = f"[{candidate}]"
            except ValueError:
                host_part, port_part = candidate.rsplit(":", 1)
                if port_part.isdigit():
                    try:
                        ipaddress.ip_address(host_part)
                        candidate = f"[{host_part}]:{port_part}"
                    except ValueError:
                        pass
        parsed = urllib.parse.urlsplit(f"http://{candidate}")
        scheme = "http"
        raw_host = parsed.hostname or ""
        explicit_port = parsed.port
        base_path = parsed.path or ""

    if not raw_host:
        raise ValueError(f"Invalid ConversationService endpoint address: {addr!r}")

    lower_host = raw_host.strip("[]").lower()
    if lower_host in ("localhost", "::1"):
        host = "127.0.0.1"
    else:
        host = raw_host.strip("[]")

    default_port = 443 if scheme == "https" else 80
    port = int(explicit_port) if explicit_port is not None else default_port

    host_for_url = f"[{host}]" if ":" in host else host
    if explicit_port is not None:
        netloc = f"{host_for_url}:{port}"
    else:
        netloc = host_for_url

    return scheme, host, port, base_path, netloc


def normalize_cs_address(addr: str) -> str:
    """Normalize a ConversationService address or URL for loopback keep-alive reuse."""
    raw = str(addr or "").strip()
    scheme, _host, _port, base_path, netloc = _parse_cs_endpoint(raw)
    if "://" in raw:
        return f"{scheme}://{netloc}{base_path}"
    return f"{netloc}{base_path}"


def _pool_key(scheme: str, host: str, port: int) -> tuple[str, str, int, str]:
    ssl_mode = "tls_default" if scheme == "https" else "plain"
    return (scheme, host, int(port), ssl_mode)


def _safe_close_conn(conn: http.client.HTTPConnection | None) -> None:
    if conn is None:
        return
    with suppress(Exception):
        conn.close()


def _is_idle_socket_alive(conn: http.client.HTTPConnection) -> bool:
    """Non-blocking probe to evict peer-closed or desynced idle sockets before send."""
    sock = getattr(conn, "sock", None)
    if sock is None:
        return False
    try:
        readable, _, errored = select.select([sock], [], [sock], 0)
    except (OSError, ValueError):
        return False
    if errored:
        return False
    if not readable:
        return True
    prev_timeout: float | None = None
    try:
        prev_timeout = sock.gettimeout()
        sock.settimeout(0.0)
        sock.recv(1, socket.MSG_PEEK)
        # Either EOF (b"") or unexpected unread bytes on an idle socket: evict it.
        return False
    except BlockingIOError:
        return True
    except OSError:
        return False
    finally:
        if prev_timeout is not None:
            try:
                sock.settimeout(prev_timeout)
            except OSError:
                pass


def _should_keep_alive(resp: http.client.HTTPResponse) -> bool:
    if getattr(resp, "will_close", False):
        return False
    conn_hdr = resp.getheader("Connection") or ""
    tokens = {tok.strip().lower() for tok in conn_hdr.split(",") if tok.strip()}
    return "close" not in tokens


def _make_cs_connection(scheme: str, host: str, port: int, timeout: float) -> http.client.HTTPConnection:
    if scheme == "https":
        return http.client.HTTPSConnection(
            host,
            port,
            timeout=timeout,
            context=ssl.create_default_context(),
        )
    return http.client.HTTPConnection(host, port, timeout=timeout)


def _borrow_cs_connection(
    scheme: str,
    host: str,
    port: int,
    timeout: float,
) -> tuple[http.client.HTTPConnection, bool]:
    key = _pool_key(scheme, host, port)
    while True:
        with _CS_POOL_LOCK:
            bucket = _CS_IDLE_POOL.get(key)
            conn = bucket.pop() if bucket else None
        if conn is None:
            return _make_cs_connection(scheme, host, port, timeout), False
        if not _is_idle_socket_alive(conn):
            _safe_close_conn(conn)
            continue
        conn.timeout = timeout
        sock = getattr(conn, "sock", None)
        if sock is not None:
            try:
                sock.settimeout(timeout)
            except OSError:
                _safe_close_conn(conn)
                continue
        return conn, True


def _return_cs_connection(
    scheme: str,
    host: str,
    port: int,
    conn: http.client.HTTPConnection,
) -> None:
    if getattr(conn, "sock", None) is None:
        _safe_close_conn(conn)
        return
    key = _pool_key(scheme, host, port)
    with _CS_POOL_LOCK:
        bucket = _CS_IDLE_POOL.get(key)
        if bucket is None:
            bucket = deque()
            _CS_IDLE_POOL[key] = bucket
        bucket.append(conn)


def _evict_cs_pool_endpoint(scheme: str, host: str, port: int) -> int:
    """Close and discard idle pooled connections for a specific ``(scheme, host, port)``."""
    key = _pool_key(scheme, host, port)
    conns: list[http.client.HTTPConnection] = []
    with _CS_POOL_LOCK:
        bucket = _CS_IDLE_POOL.pop(key, None)
        if bucket is not None:
            while bucket:
                conns.append(bucket.pop())
    for conn in conns:
        _safe_close_conn(conn)
    return len(conns)


def _invalidate_and_rediscover_cs_endpoint(
    failed_addr: str,
    failed_csrf: str,
    *,
    ops_dir: pathlib.Path | str | None = None,
) -> tuple[str, str]:
    """Invalidate cached endpoint memoization and re-discover a strictly fresher endpoint."""
    with suppress(Exception):
        clear_published_endpoint_cache()
    fresh_addr, fresh_csrf = refresh_cs_credentials(failed_addr, failed_csrf, ops_dir=ops_dir)
    if fresh_addr and fresh_csrf and (fresh_addr != failed_addr or fresh_csrf != failed_csrf):
        return fresh_addr, fresh_csrf
    return "", ""


def close_cs_connection_pool() -> int:
    """Close and discard all idle pooled ConversationService connections."""
    conns: list[http.client.HTTPConnection] = []
    with _CS_POOL_LOCK:
        for bucket in _CS_IDLE_POOL.values():
            while bucket:
                conns.append(bucket.pop())
        _CS_IDLE_POOL.clear()
    for conn in conns:
        _safe_close_conn(conn)
    return len(conns)


def reset_cs_connection_pool() -> int:
    """Alias for ``close_cs_connection_pool`` for test isolation."""
    return close_cs_connection_pool()


atexit.register(close_cs_connection_pool)


def _emit_cell_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool | None = None,
    plumbing: bool = False,
    execution_mode: str = "live",
    ops_dir: pathlib.Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:  # noqa: BLE001 - optional telemetry must never alter delivery
        return None
    organ_id = "fractalpus.bus_cells.cs_transport_cell"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    eff_detail: dict[str, Any] = {"action": action, **(detail or {})}
    if plumbing:
        effective = False
        is_crashed = False
        eff_detail["plumbing"] = True
        eff_detail["operational_credit"] = 0.0
    else:
        is_crashed = (not effective) if crashed is None else bool(crashed)
    effectiveness_state = "outcome_verified" if effective else "executed"
    eff_detail["execution_mode"] = execution_mode
    eff_detail["effectiveness_state"] = effectiveness_state
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "execution_mode": execution_mode,
        "effectiveness_state": effectiveness_state,
        "crash_count": 1 if is_crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"bus_cells:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail=eff_detail,
            ops_dir=eff_ops,
        )
    except Exception:  # noqa: BLE001 - optional telemetry must never alter delivery
        return None


class ConversationServiceError(RuntimeError):
    """HTTP error from ConversationService preserving status_code and retry_after_s."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retry_after_s: float | None = None,
        method: str = "",
        body: str = "",
        endpoint_refreshed: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after_s = retry_after_s
        self.method = method
        self.body = body
        self.endpoint_refreshed = bool(endpoint_refreshed)


def _cs_backpressure_path(ops_dir: pathlib.Path | str | None = None) -> pathlib.Path:
    base = pathlib.Path(ops_dir) if ops_dir is not None else pathlib.Path(".ops")
    return base / "cs_backpressure.json"


def record_cs_backpressure(
    *,
    status_code: int,
    retry_after_s: float | None = None,
    ops_dir: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    """Persist shared cooldown/backpressure state in `.ops/cs_backpressure.json`."""
    bp_path = _cs_backpressure_path(ops_dir)
    bp_path.parent.mkdir(parents=True, exist_ok=True)
    cooldown = max(1.0, float(retry_after_s)) if retry_after_s is not None else (60.0 if status_code == 402 else 15.0)
    now = time.time()
    state = {
        "status_code": int(status_code),
        "retry_after_s": cooldown,
        "cooldown_until_epoch": now + cooldown,
        "updated_utc": datetime.now(timezone.utc).isoformat(),
    }
    with _manifest_file_lock(bp_path.with_suffix(".lock")):
        _atomic_write_json(bp_path, state)
    _emit_cell_decision_effect(
        action="record_cs_backpressure",
        consumer_id="org_bus.backpressure_consumer",
        activation_mechanism="scripts/org_bus.py:record_cs_backpressure",
        before="no_cooldown",
        after=f"cooldown:{cooldown}s:http_{status_code}",
        receipt_id=f"bp:{status_code}:{int(now)}",
        effective=True,
        ops_dir=bp_path.parent,
    )
    return state


def check_cs_backpressure(*, ops_dir: pathlib.Path | str | None = None) -> float:
    """Return remaining cooldown seconds if `.ops/cs_backpressure.json` is active, else 0.0."""
    bp_path = _cs_backpressure_path(ops_dir)
    if not bp_path.is_file():
        return 0.0
    try:
        with _manifest_file_lock(bp_path.with_suffix(".lock")):
            data = json.loads(bp_path.read_text(encoding="utf-8-sig"))
        until = float(data.get("cooldown_until_epoch") or 0.0)
        return max(0.0, until - time.time())
    except Exception:  # noqa: BLE001 - an unreadable cooldown must remain fail-open
        return 0.0


def _is_definite_pre_delivery_error(exc: BaseException) -> bool:
    """Return True strictly on connection-establishment failures or explicit auth rejection.

    Never classifies response-read errors (IncompleteRead, TimeoutError, EHOSTUNREACH/ENETUNREACH
    after connect, ConnectionResetError, BrokenPipeError) as retryable pre-delivery failures.
    """
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in (401, 403)
    if isinstance(exc, http.client.IncompleteRead):
        return False
    if isinstance(exc, (ConnectionRefusedError, socket.gaierror)):
        return True
    if isinstance(exc, OSError):
        err_no = getattr(exc, "errno", None)
        winerr = getattr(exc, "winerror", None)
        if err_no == errno.ECONNREFUSED or winerr == 10061:
            return True
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, BaseException) and reason is not exc:
            return _is_definite_pre_delivery_error(reason)
    return False


def _is_conn_refused(exc: BaseException) -> bool:
    try:
        from fractalpus.comms.router import is_connection_refused_error

        return bool(is_connection_refused_error(exc))
    except Exception:  # noqa: BLE001 - optional circuit breaker must remain fail-open
        return False


def _is_circuit_open(endpoint_key: str, *, ops_dir: pathlib.Path | str | None = None) -> bool:
    try:
        from fractalpus.comms.router import is_endpoint_circuit_open

        return bool(is_endpoint_circuit_open(endpoint_key, ops_dir=ops_dir))
    except Exception:  # noqa: BLE001 - optional circuit breaker must remain fail-open
        return False


def _record_refusal(
    endpoint_key: str,
    *,
    ops_dir: pathlib.Path | str | None = None,
    reason: str = "connection_refused",
) -> None:
    with suppress(Exception):
        from fractalpus.comms.router import record_endpoint_refusal

        record_endpoint_refusal(endpoint_key, ops_dir=ops_dir, reason=reason)


def _clear_circuit(endpoint_key: str, *, ops_dir: pathlib.Path | str | None = None) -> None:
    with suppress(Exception):
        from fractalpus.comms.router import clear_endpoint_circuit

        clear_endpoint_circuit(endpoint_key, ops_dir=ops_dir)


def _verify_retry_target_cid(method: str, payload: dict[str, Any]) -> bool:
    """Verify target conversationId is present and valid UUID before retrying a CID-scoped RPC."""
    if method != "SendMessage" and "conversationId" not in payload:
        return True
    target_cid = str(payload.get("conversationId") or "").strip()
    if not target_cid:
        return False
    return bool(_UUID_RE.match(target_cid))


def _default_cs_timeout(method: str) -> float:
    try:
        seconds = float(os.environ.get("FRACTALPUS_CS_TIMEOUT_SECONDS", ""))
    except ValueError:
        seconds = 0.0
    if math.isfinite(seconds) and seconds > 0:
        return seconds
    return 120.0 if method == "CreateConversation" else 60.0


def call_cs(
    method: str,
    payload: dict[str, Any],
    *,
    timeout: float | None = None,
    ops_dir: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    addr, csrf = resolve_cs_credentials(ops_dir=ops_dir)
    if not addr or not csrf:
        raise RuntimeError("ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN missing in environment.")

    def _build_headers(target_csrf: str) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": target_csrf,
            "Connection": "keep-alive",
        }

    def _build_req(target_url: str, target_csrf: str, body_bytes: bytes) -> urllib.request.Request:
        return urllib.request.Request(
            target_url,
            data=body_bytes,
            headers=_build_headers(target_csrf),
            method="POST",
        )

    eff_timeout = max(0.1, _default_cs_timeout(method) if timeout is None else float(timeout))
    body_bytes = json.dumps(payload).encode("utf-8")
    ob = get_org_bus()
    cs_circuit_name = ob._CS_CIRCUIT_NAME
    registry = ob.get_cs_circuit_registry()
    use_monkeypatched_urlopen = urllib.request.urlopen is not _ORIG_URLOPEN
    refreshed_once = False
    idempotent_retries_used = 0
    is_idempotent = method in _IDEMPOTENT_CS_METHODS
    while True:
        scheme, host, port, base_path, netloc = _parse_cs_endpoint(addr)
        rpc_path = f"{base_path.rstrip('/')}/product.v1.ConversationService/{method}"
        url = f"{scheme}://{netloc}{rpc_path}"
        headers = _build_headers(csrf)
        permit = registry.acquire(cs_circuit_name, key=method) if registry is not None else None
        outcome_recorded = False
        response_received = False
        try:
            if use_monkeypatched_urlopen:
                req = _build_req(url, csrf, body_bytes)
                with urllib.request.urlopen(req, timeout=eff_timeout) as resp:
                    response_received = True
                    parsed = json.loads(resp.read().decode("utf-8"))
            else:
                allow_stale_retry = True
                while True:
                    conn, reused = _borrow_cs_connection(scheme, host, port, eff_timeout)
                    try:
                        conn.request("POST", rpc_path, body=body_bytes, headers=headers)
                        resp = conn.getresponse()
                    except (
                        http.client.RemoteDisconnected,
                        BrokenPipeError,
                        ConnectionResetError,
                    ):
                        _safe_close_conn(conn)
                        if reused and allow_stale_retry and not response_received:
                            allow_stale_retry = False
                            continue
                        raise
                    except Exception:
                        _safe_close_conn(conn)
                        raise
                    break

                response_received = True
                try:
                    raw_body = resp.read()
                except Exception:
                    _safe_close_conn(conn)
                    raise
                status = int(resp.status)
                keep_alive = _should_keep_alive(resp)
                resp_headers = resp.headers
                resp_reason = resp.reason or ""
                if keep_alive:
                    _return_cs_connection(scheme, host, port, conn)
                else:
                    _safe_close_conn(conn)
                if status >= 400:
                    raise urllib.error.HTTPError(
                        url=url,
                        code=status,
                        msg=resp_reason,
                        hdrs=resp_headers,
                        fp=io.BytesIO(raw_body),
                    )
                parsed = json.loads(raw_body.decode("utf-8"))
            if registry is not None:
                registry.record_success(cs_circuit_name, key=method, permit=permit)
                outcome_recorded = True
            publish_cs_endpoint(addr, csrf, ops_dir=ops_dir)
            _clear_circuit(addr, ops_dir=ops_dir)
            is_plumbing = method in _PLUMBING_CS_METHODS
            _emit_cell_decision_effect(
                action="call_cs",
                consumer_id="org_bus.cs_rpc_consumer",
                activation_mechanism="scripts/org_bus.py:call_cs",
                before=f"rpc_pending:{method}",
                after=f"rpc_ok:{method}",
                receipt_id=f"cs:{method}",
                effective=not is_plumbing,
                crashed=False,
                plumbing=is_plumbing,
                detail={
                    "method": method,
                    **({"plumbing": True, "operational_credit": 0.0} if is_plumbing else {}),
                },
            )
            return parsed
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                _evict_cs_pool_endpoint(scheme, host, port)
                if (
                    not refreshed_once
                    and method == "SendMessage"
                    and _verify_retry_target_cid(method, payload)
                ):
                    fresh_addr, fresh_csrf = _invalidate_and_rediscover_cs_endpoint(
                        addr, csrf, ops_dir=ops_dir
                    )
                    if fresh_addr and fresh_csrf:
                        if registry is not None and permit is not None:
                            registry.release_without_outcome(permit)
                            outcome_recorded = True
                        addr, csrf = fresh_addr, fresh_csrf
                        refreshed_once = True
                        continue
            if (
                not refreshed_once
                and exc.code in (401, 403)
                and _verify_retry_target_cid(method, payload)
            ):
                fresh_addr, fresh_csrf = refresh_cs_credentials(addr, csrf, ops_dir=ops_dir)
                if fresh_addr and fresh_csrf and (fresh_addr != addr or fresh_csrf != csrf):
                    if registry is not None and permit is not None:
                        registry.release_without_outcome(permit)
                        outcome_recorded = True
                    addr, csrf = fresh_addr, fresh_csrf
                    refreshed_once = True
                    continue
            if registry is not None and classify_error is not None:
                if exc.code == 404:
                    # Expected entity-level 404 (e.g., SendMessage target gone) must not trip
                    # the shared ConversationService circuit breaker.
                    if permit is not None:
                        registry.release_without_outcome(permit)
                        outcome_recorded = True
                else:
                    retry_after_s = ob._parse_retry_after_header(exc)
                    if exc.code in (429, 402):
                        ob.record_cs_backpressure(status_code=exc.code, retry_after_s=retry_after_s)
                    err_class = classify_error(exc, status_code=exc.code)
                    registry.record_failure(
                        cs_circuit_name,
                        err_class,
                        key=method,
                        retry_after_s=retry_after_s,
                        permit=permit,
                    )
                    outcome_recorded = True
            else:
                retry_after_s = ob._parse_retry_after_header(exc)
                if exc.code in (429, 402):
                    ob.record_cs_backpressure(status_code=exc.code, retry_after_s=retry_after_s)
            body = exc.read().decode("utf-8", errors="replace")
            _emit_cell_decision_effect(
                action="call_cs",
                consumer_id="org_bus.cs_rpc_consumer",
                activation_mechanism="scripts/org_bus.py:call_cs",
                before=f"rpc_pending:{method}",
                after=f"rpc_http_{exc.code}:{method}",
                receipt_id=f"cs:{method}:http_{exc.code}",
                effective=False,
                detail={"http_status": int(exc.code)},
            )
            raise ConversationServiceError(
                f"ConversationService/{method} HTTP {exc.code}: {body}",
                status_code=exc.code,
                retry_after_s=ob._parse_retry_after_header(exc),
                method=method,
                body=body,
                endpoint_refreshed=(refreshed_once if exc.code == 404 else False),
            ) from exc
        except (TimeoutError, urllib.error.URLError, http.client.IncompleteRead, http.client.HTTPException, OSError) as exc:
            definite_pre_delivery = (not response_received) and _is_definite_pre_delivery_error(exc)
            if (
                definite_pre_delivery
                and not refreshed_once
                and _verify_retry_target_cid(method, payload)
            ):
                fresh_addr, fresh_csrf = refresh_cs_credentials(addr, csrf, ops_dir=ops_dir)
                if fresh_addr and fresh_csrf and (fresh_addr != addr or fresh_csrf != csrf):
                    if registry is not None and permit is not None:
                        registry.release_without_outcome(permit)
                        outcome_recorded = True
                    addr, csrf = fresh_addr, fresh_csrf
                    refreshed_once = True
                    continue
            if (
                is_idempotent
                and isinstance(exc, _IDEMPOTENT_TRANSIENT_EXCS)
                and idempotent_retries_used < len(_IDEMPOTENT_RETRY_BACKOFFS)
            ):
                delay_s = _IDEMPOTENT_RETRY_BACKOFFS[idempotent_retries_used]
                idempotent_retries_used += 1
                if registry is not None and permit is not None:
                    registry.release_without_outcome(permit)
                    outcome_recorded = True
                time.sleep(delay_s)
                continue
            if not definite_pre_delivery:
                with suppress(Exception):
                    exc.uncertain_delivery = True
            if registry is not None and ErrorClass is not None:
                registry.record_failure(
                    cs_circuit_name,
                    ErrorClass.TRANSIENT,
                    key=method,
                    permit=permit,
                )
                outcome_recorded = True
            conn_refused = _is_conn_refused(exc)
            if conn_refused:
                _record_refusal(addr, ops_dir=ops_dir, reason="connection_refused")
            detail: dict[str, Any] = {
                "error_type": type(exc).__name__,
                "uncertain_delivery": not definite_pre_delivery,
            }
            if conn_refused:
                detail["circuit_open"] = True
                detail["reason"] = "connection_refused"
            _emit_cell_decision_effect(
                action="call_cs",
                consumer_id="org_bus.cs_rpc_consumer",
                activation_mechanism="scripts/org_bus.py:call_cs",
                before=f"rpc_pending:{method}",
                after=f"rpc_error:{type(exc).__name__}:{method}",
                receipt_id=f"cs:{method}:err",
                effective=False,
                crashed=False if conn_refused else None,
                detail=detail,
            )
            raise
        finally:
            if registry is not None and permit is not None and not outcome_recorded:
                registry.release_without_outcome(permit)


_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def _warn_non_uuid_cid(cid: str, *, context: str = "") -> str | None:
    clean = str(cid or "").strip()
    if not clean or _UUID_RE.match(clean):
        return None
    ctx = f" ({context})" if context else ""
    return (
        f"WARNING: non-UUID conversation_id target {clean!r}{ctx}; "
        "slot names are not valid ConversationService UUIDs."
    )


def send_conversation_message(
    cid: str,
    text: str,
    *,
    timeout: float = 5.0,
    inbox_dir: pathlib.Path | str | None = None,
    ops_dir: pathlib.Path | str | None = None,
    allow_file_inbox: bool = True,
) -> dict[str, Any]:
    """Send a single message to an active conversation via ConversationService.

    On HTTP 404 (host RPC endpoint missing):
    - When ``allow_file_inbox=True`` (default), persists the message to the durable
      file inbox and returns a structured receipt with ``sent=False``,
      ``transport='durable_inbox'``, ``http_status=404``, ``fallback_used=True``,
      and ``queued=True``.
    - When ``allow_file_inbox=False``, returns a crisp JSON diagnostic with
      ``sent=False``, ``http_status=404``, ``diagnostic``, and ``hint`` without
      writing to the file inbox.
    Any other exception is re-raised.
    """
    ob = get_org_bus()
    clean_cid = str(cid or "").strip()
    if not clean_cid:
        raise ValueError("conversation_id must be a non-empty string.")
    if not ob._is_nonempty_str(text):
        raise ValueError("message text must be a non-empty string.")
    _warn_non_uuid_cid(clean_cid, context="send_conversation_message")
    if _is_circuit_open(clean_cid, ops_dir=ops_dir):
        if allow_file_inbox:
            sentinel_path = ob.write_durable_inbox_sentinel(
                clean_cid,
                text,
                error="circuit_open_dead_endpoint",
                http_status=None,
                inbox_dir=inbox_dir,
            )
            _emit_cell_decision_effect(
                action="send_conversation_message",
                consumer_id="org_bus.message_delivery_consumer",
                activation_mechanism="scripts/org_bus.py:send_conversation_message",
                before="unsent",
                after="delivered:durable_inbox",
                receipt_id=f"msg:{clean_cid}:circuit_open_durable_inbox",
                effective=True,
                crashed=False,
                ops_dir=ops_dir,
                detail={"circuit_open": True, "fallback": "durable_inbox"},
            )
            return {
                "conversation_id": clean_cid,
                "sent": False,
                "transport": "durable_inbox",
                "delivery_mode": "durable_inbox_fallback",
                "fallback_used": True,
                "queued": True,
                "circuit_open": True,
                "reason": "circuit_open_dead_endpoint",
                "error": None,
                "diagnostic": (
                    "Dead-endpoint circuit breaker is open; skipped ConversationService.SendMessage "
                    "and spooled directly to durable file inbox."
                ),
                "inbox_path": str(sentinel_path),
                "response": {},
            }
        _emit_cell_decision_effect(
            action="send_conversation_message",
            consumer_id="org_bus.message_delivery_consumer",
            activation_mechanism="scripts/org_bus.py:send_conversation_message",
            before="unsent",
            after="skipped:circuit_open",
            receipt_id=f"msg:{clean_cid}:circuit_open_skipped",
            effective=False,
            crashed=False,
            ops_dir=ops_dir,
            detail={"circuit_open": True, "fallback": "skipped"},
        )
        return {
            "conversation_id": clean_cid,
            "sent": False,
            "transport": "circuit_open",
            "delivery_mode": "circuit_open",
            "fallback_used": False,
            "queued": False,
            "circuit_open": True,
            "reason": "circuit_open_dead_endpoint",
            "error": None,
            "diagnostic": (
                "Dead-endpoint circuit breaker is open; skipped ConversationService.SendMessage."
            ),
            "response": {},
        }
    try:
        call_kwargs: dict[str, Any] = {"timeout": timeout}
        if ops_dir is not None:
            call_kwargs["ops_dir"] = ops_dir
        resp = ob.call_cs(
            "SendMessage",
            {
                "conversationId": clean_cid,
                "message": [{"text": str(text)}],
            },
            **call_kwargs,
        )
    except Exception as exc:
        err_text = str(exc)
        if _is_conn_refused(exc):
            _record_refusal(clean_cid, ops_dir=ops_dir, reason="connection_refused")
            if allow_file_inbox:
                sentinel_path = ob.write_durable_inbox_sentinel(
                    clean_cid,
                    text,
                    error=err_text,
                    http_status=None,
                    inbox_dir=inbox_dir,
                )
                _emit_cell_decision_effect(
                    action="send_conversation_message",
                    consumer_id="org_bus.message_delivery_consumer",
                    activation_mechanism="scripts/org_bus.py:send_conversation_message",
                    before="unsent",
                    after="delivered:durable_inbox",
                    receipt_id=f"msg:{clean_cid}:connection_refused_durable_inbox",
                    effective=True,
                    crashed=False,
                    ops_dir=ops_dir,
                    detail={"circuit_open": True, "reason": "connection_refused"},
                )
                return {
                    "conversation_id": clean_cid,
                    "sent": False,
                    "transport": "durable_inbox",
                    "delivery_mode": "durable_inbox_fallback",
                    "fallback_used": True,
                    "queued": True,
                    "circuit_open": True,
                    "reason": "connection_refused",
                    "error": err_text,
                    "diagnostic": (
                        "ConversationService.SendMessage hit connection refused; "
                        "opened dead-endpoint circuit breaker and spooled to durable file inbox."
                    ),
                    "inbox_path": str(sentinel_path),
                    "response": {},
                }
            _emit_cell_decision_effect(
                action="send_conversation_message",
                consumer_id="org_bus.message_delivery_consumer",
                activation_mechanism="scripts/org_bus.py:send_conversation_message",
                before="unsent",
                after="skipped:connection_refused",
                receipt_id=f"msg:{clean_cid}:connection_refused_skipped",
                effective=False,
                crashed=False,
                ops_dir=ops_dir,
                detail={"circuit_open": True, "reason": "connection_refused"},
            )
            return {
                "conversation_id": clean_cid,
                "sent": False,
                "transport": "circuit_open",
                "delivery_mode": "circuit_open",
                "fallback_used": False,
                "queued": False,
                "circuit_open": True,
                "reason": "connection_refused",
                "error": err_text,
                "diagnostic": (
                    "ConversationService.SendMessage hit connection refused; "
                    "opened dead-endpoint circuit breaker."
                ),
                "response": {},
            }
        if (
            ob._parse_http_status(err_text) == 404
            or getattr(exc, "code", None) == 404
            or getattr(exc, "status_code", None) == 404
        ):
            endpoint_refreshed = bool(getattr(exc, "endpoint_refreshed", False))
            if allow_file_inbox:
                sentinel_path = ob.write_durable_inbox_sentinel(
                    clean_cid,
                    text,
                    error=err_text,
                    http_status=404,
                    inbox_dir=inbox_dir,
                )
                _emit_cell_decision_effect(
                    action="send_conversation_message",
                    consumer_id="org_bus.message_delivery_consumer",
                    activation_mechanism="scripts/org_bus.py:send_conversation_message",
                    before="unsent",
                    after="delivered:durable_inbox",
                    receipt_id=f"msg:{clean_cid}:durable_inbox",
                    effective=True,
                )
                return {
                    "conversation_id": clean_cid,
                    "sent": False,
                    "transport": "durable_inbox",
                    "delivery_mode": "durable_inbox_fallback",
                    "http_status": 404,
                    "fallback_used": True,
                    "queued": True,
                    "endpoint_refreshed": endpoint_refreshed,
                    "error": err_text,
                    "diagnostic": (
                        "ConversationService.SendMessage returned HTTP 404 (host RPC endpoint unavailable); "
                        "queued in durable file inbox."
                    ),
                    "hint": (
                        "Use the built-in send_message tool for live coordinator-to-worker messaging, "
                        "or pass --no-file-inbox to fail fast without queuing."
                    ),
                    "inbox_path": str(sentinel_path),
                    "response": {},
                }
            _emit_cell_decision_effect(
                action="send_conversation_message",
                consumer_id="org_bus.message_delivery_consumer",
                activation_mechanism="scripts/org_bus.py:send_conversation_message",
                before="unsent",
                after="failed:http_404",
                receipt_id=f"msg:{clean_cid}:http_404",
                effective=False,
            )
            return {
                "conversation_id": clean_cid,
                "sent": False,
                "transport": "rpc:SendMessage",
                "delivery_mode": "failed_http_404",
                "http_status": 404,
                "fallback_used": False,
                "queued": False,
                "endpoint_refreshed": endpoint_refreshed,
                "error": err_text,
                "diagnostic": (
                    "ConversationService.SendMessage returned HTTP 404 (host RPC endpoint unavailable)."
                ),
                "hint": (
                    "Use the built-in send_message tool for live coordinator-to-worker messaging, "
                    "or pass --file-inbox if durable file-inbox fallback is explicitly desired."
                ),
                "response": {},
            }
        raise
    _clear_circuit(clean_cid, ops_dir=ops_dir)
    _emit_cell_decision_effect(
        action="send_conversation_message",
        consumer_id="org_bus.message_delivery_consumer",
        activation_mechanism="scripts/org_bus.py:send_conversation_message",
        before="unsent",
        after="delivered:rpc:SendMessage",
        receipt_id=f"msg:{clean_cid}:rpc:SendMessage",
        effective=True,
    )
    return {
        "conversation_id": clean_cid,
        "sent": True,
        "transport": "rpc:SendMessage",
        "delivery_mode": "rpc_live",
        "http_status": 200,
        "fallback_used": False,
        "queued": False,
        "error": None,
        "response": resp,
    }
