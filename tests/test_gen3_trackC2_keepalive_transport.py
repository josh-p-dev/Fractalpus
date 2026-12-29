"""Behavioral tests for Track C2 keep-alive HTTP/1.1 ConversationService transport (#4087).

Uses a real ``http.server.ThreadingHTTPServer`` bound to ``127.0.0.1`` (ephemeral port 0)
with ``protocol_version = "HTTP/1.1"``, ``Content-Length``, and ``Connection: keep-alive``.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import http.server
import json
from pathlib import Path
import socket
import statistics
import sys
import threading
import time
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import org_bus  # noqa: E402
from fractalpus.bus_cells import _shared, budget_circuit_cell, cs_transport_cell  # noqa: E402


@pytest.fixture(autouse=True)
def _bind_and_isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    prev = _shared.get_org_bus()
    _shared.set_org_bus_module(org_bus)
    ops_dir = tmp_path / "ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))
    monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "test-csrf-trackc2")
    budget_circuit_cell.reset_cs_circuit_registry()
    cs_transport_cell.reset_cs_connection_pool()
    try:
        yield ops_dir
    finally:
        cs_transport_cell.reset_cs_connection_pool()
        budget_circuit_cell.reset_cs_circuit_registry()
        _shared.set_org_bus_module(prev)


class _KeepAliveServerState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.tcp_connections: int = 0
        self.client_addrs: set[tuple[str, int]] = set()
        self.requests: list[dict[str, Any]] = []
        self.mode: str = "ok"  # ok | close_after_one | drop_mid_body | reset_before_headers | http_429 | http_404 | hang_first_n | reset_first_n | hang_always
        self.drop_count: int = 0
        self.retry_after: str = "7"
        self.fail_first_n: int = 0
        self.hang_s: float = 0.5


def _make_handler(state: _KeepAliveServerState):
    class _Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def setup(self) -> None:
            super().setup()
            with state.lock:
                state.tcp_connections += 1
                if isinstance(self.client_address, tuple) and len(self.client_address) >= 2:
                    state.client_addrs.add((str(self.client_address[0]), int(self.client_address[1])))

        def do_POST(self) -> None:  # noqa: N802
            content_len = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(content_len) if content_len > 0 else b""
            body = json.loads(raw.decode("utf-8")) if raw else {}
            with state.lock:
                state.requests.append(
                    {
                        "path": self.path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": body,
                        "client_addr": self.client_address,
                    }
                )
                mode = state.mode
                req_idx = len(state.requests)

            if mode == "http_429":
                payload = json.dumps({"error": "rate limited"}).encode("utf-8")
                self.send_response(429, "Too Many Requests")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Retry-After", state.retry_after)
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(payload)
                self.wfile.flush()
                return

            if mode == "http_404":
                payload = json.dumps({"error": "not found"}).encode("utf-8")
                self.send_response(404, "Not Found")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(payload)
                self.wfile.flush()
                return

            if mode == "drop_mid_body":
                # Claim 200 bytes, send 12 bytes, then abruptly close socket.
                self.send_response(200, "OK")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "200")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(b'{"partial": ')
                self.wfile.flush()
                self.close_connection = True
                try:
                    self.connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                return

            if mode == "reset_before_headers":
                with state.lock:
                    state.drop_count += 1
                self.close_connection = True
                try:
                    self.connection.close()
                except OSError:
                    pass
                return

            if mode == "reset_first_n" and req_idx <= state.fail_first_n:
                with state.lock:
                    state.drop_count += 1
                self.close_connection = True
                try:
                    self.connection.close()
                except OSError:
                    pass
                return

            if mode == "hang_always" or (mode == "hang_first_n" and req_idx <= state.fail_first_n):
                with state.lock:
                    state.drop_count += 1
                time.sleep(state.hang_s)
                self.close_connection = True
                try:
                    self.connection.close()
                except OSError:
                    pass
                return

            payload = json.dumps(
                {
                    "ok": True,
                    "seq": req_idx,
                    "echo": body,
                    "client_port": self.client_address[1],
                }
            ).encode("utf-8")
            self.send_response(200, "OK")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            if mode == "close_after_one":
                self.send_header("Connection", "close")
                self.close_connection = True
            else:
                self.send_header("Connection", "keep-alive")
            self.end_headers()
            self.wfile.write(payload)
            self.wfile.flush()

    return _Handler


@pytest.fixture
def keepalive_server():
    state = _KeepAliveServerState()
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(state))
    server.daemon_threads = True
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, port, state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_loopback_normalization_and_single_tcp_reuse(
    keepalive_server,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _server, port, state = keepalive_server

    # Mix localhost, LOCALHOST, [::1], and 127.0.0.1 across 12 sequential calls.
    addrs = [
        f"localhost:{port}",
        f"LOCALHOST:{port}",
        f"[::1]:{port}",
        f"127.0.0.1:{port}",
    ] * 3

    client_ports: set[int] = set()
    for i, addr in enumerate(addrs):
        monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", addr)
        res = cs_transport_cell.call_cs("Ping", {"i": i}, timeout=5.0)
        assert res["ok"] is True
        assert res["echo"] == {"i": i}
        client_ports.add(res["client_port"])

    assert state.tcp_connections == 1
    assert len(state.client_addrs) == 1
    assert len(client_ports) == 1
    assert len(state.requests) == 12
    assert state.requests[0]["headers"].get("connection", "").lower() == "keep-alive"


def test_normalize_preserves_non_localhost_and_https_scheme() -> None:
    assert cs_transport_cell.normalize_cs_address("localhost:12345") == "127.0.0.1:12345"
    assert cs_transport_cell.normalize_cs_address("LOCALHOST:12345") == "127.0.0.1:12345"
    assert cs_transport_cell.normalize_cs_address("[::1]:12345") == "127.0.0.1:12345"
    assert cs_transport_cell.normalize_cs_address("::1:12345") == "127.0.0.1:12345"
    assert cs_transport_cell.normalize_cs_address("http://localhost:12345") == "http://127.0.0.1:12345"
    assert cs_transport_cell.normalize_cs_address("https://localhost:8443") == "https://127.0.0.1:8443"
    assert cs_transport_cell.normalize_cs_address("https://api.example.com") == "https://api.example.com"
    assert cs_transport_cell.normalize_cs_address("https://api.example.com:9443/rpc") == "https://api.example.com:9443/rpc"
    assert cs_transport_cell.normalize_cs_address("192.0.2.10:7777") == "192.0.2.10:7777"

    scheme, host, port, base_path, _netloc = cs_transport_cell._parse_cs_endpoint("https://api.example.com/v1")
    assert (scheme, host, port, base_path) == ("https", "api.example.com", 443, "/v1")

    scheme2, host2, port2, base_path2, _netloc2 = cs_transport_cell._parse_cs_endpoint("http://LOCALHOST")
    assert (scheme2, host2, port2, base_path2) == ("http", "127.0.0.1", 80, "")


def test_stale_server_closed_idle_connection_recovers_cleanly(
    keepalive_server,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _server, port, state = keepalive_server
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", f"127.0.0.1:{port}")

    # First call populates idle pool.
    res1 = cs_transport_cell.call_cs("Ping", {"step": 1}, timeout=5.0)
    assert res1["ok"] is True
    assert state.tcp_connections == 1

    # Simulate server closing the idle socket while pooled.
    with cs_transport_cell._CS_POOL_LOCK:
        bucket = next(iter(cs_transport_cell._CS_IDLE_POOL.values()))
        pooled_conn = bucket[-1]
        pooled_conn.sock.shutdown(socket.SHUT_RDWR)
        pooled_conn.sock.close()

    # Next call must transparently evict the dead socket and succeed on a fresh connection.
    res2 = cs_transport_cell.call_cs("Ping", {"step": 2}, timeout=5.0)
    assert res2["ok"] is True
    assert res2["echo"] == {"step": 2}
    assert state.tcp_connections == 2


def test_concurrent_calls_thread_safe_zero_corruption(
    keepalive_server,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _server, port, state = keepalive_server
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", f"localhost:{port}")

    def _worker(tid: int) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for idx in range(5):
            r = cs_transport_cell.call_cs("Echo", {"tid": tid, "idx": idx}, timeout=5.0)
            assert r["ok"] is True
            assert r["echo"] == {"tid": tid, "idx": idx}
            out.append(r)
        return out

    with ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(_worker, range(16)))

    total = sum(len(chunk) for chunk in results)
    assert total == 80
    assert len(state.requests) == 80


def test_fresh_connection_refused_triggers_credential_refresh_retry(
    keepalive_server,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _server, port, state = keepalive_server

    # Pick a closed ephemeral port.
    tmp_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    tmp_sock.bind(("127.0.0.1", 0))
    dead_port = tmp_sock.getsockname()[1]
    tmp_sock.close()

    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", f"127.0.0.1:{dead_port}")
    refresh_calls: list[tuple[str, str]] = []

    def _fake_refresh(old_addr: str, old_csrf: str, ops_dir=None):
        refresh_calls.append((old_addr, old_csrf))
        return f"127.0.0.1:{port}", "refreshed-csrf"

    monkeypatch.setattr(cs_transport_cell, "refresh_cs_credentials", _fake_refresh)
    res = cs_transport_cell.call_cs("Ping", {"retry": True}, timeout=5.0)
    assert res["ok"] is True
    assert len(refresh_calls) == 1
    assert state.requests[-1]["headers"].get("x-antigravity-csrf-token") == "refreshed-csrf"


def test_fresh_mid_response_drop_no_double_delivery(
    keepalive_server,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _server, port, state = keepalive_server
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", f"127.0.0.1:{port}")
    state.mode = "drop_mid_body"

    refresh_calls: list[Any] = []
    monkeypatch.setattr(
        cs_transport_cell,
        "refresh_cs_credentials",
        lambda old_addr, old_csrf, ops_dir=None: (refresh_calls.append(1) or (old_addr, old_csrf)),
    )

    with pytest.raises(Exception) as exc_info:
        cs_transport_cell.call_cs(
            "SendMessage",
            {"conversationId": "11111111-1111-4111-8111-111111111111", "message": [{"text": "once"}]},
            timeout=5.0,
        )

    assert getattr(exc_info.value, "uncertain_delivery", False) is True
    assert len(state.requests) == 1
    assert refresh_calls == []


def test_fresh_reset_before_headers_no_double_delivery(
    keepalive_server,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _server, port, state = keepalive_server
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", f"127.0.0.1:{port}")
    state.mode = "reset_before_headers"

    with pytest.raises(Exception) as exc_info:
        cs_transport_cell.call_cs(
            "SendMessage",
            {"conversationId": "11111111-1111-4111-8111-111111111111", "message": [{"text": "once"}]},
            timeout=5.0,
        )

    assert getattr(exc_info.value, "uncertain_delivery", False) is True
    assert len(state.requests) == 1


def test_http_429_records_backpressure_and_retry_after(
    keepalive_server,
    monkeypatch: pytest.MonkeyPatch,
    _bind_and_isolate: Path,
) -> None:
    _server, port, state = keepalive_server
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", f"127.0.0.1:{port}")
    state.mode = "http_429"
    state.retry_after = "9"

    recorded: list[dict[str, Any]] = []
    monkeypatch.setattr(
        org_bus,
        "record_cs_backpressure",
        lambda **kw: recorded.append(kw) or kw,
    )

    with pytest.raises(cs_transport_cell.ConversationServiceError) as exc_info:
        cs_transport_cell.call_cs("Ping", {}, timeout=5.0)

    assert exc_info.value.status_code == 429
    assert exc_info.value.retry_after_s == 9.0
    assert len(recorded) == 1
    assert recorded[0]["status_code"] == 429
    assert recorded[0]["retry_after_s"] == 9.0


def test_http_404_releases_circuit_without_tripping(
    keepalive_server,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _server, port, state = keepalive_server
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", f"127.0.0.1:{port}")
    state.mode = "http_404"

    for _ in range(5):
        with pytest.raises(cs_transport_cell.ConversationServiceError) as exc_info:
            cs_transport_cell.call_cs("SendMessage", {"conversationId": "11111111-1111-4111-8111-111111111111"}, timeout=5.0)
        assert exc_info.value.status_code == 404

    registry = org_bus.get_cs_circuit_registry()
    if registry is not None:
        snap = registry.snapshot(org_bus._CS_CIRCUIT_NAME)
        assert str(snap.state).lower() != "open"
        assert getattr(snap, "consecutive_failures", 0) == 0


def test_close_cs_connection_pool_cleans_up_idle_sockets(
    keepalive_server,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _server, port, _state = keepalive_server
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", f"127.0.0.1:{port}")

    res = cs_transport_cell.call_cs("Ping", {"pool": "cleanup"}, timeout=5.0)
    assert res["ok"] is True

    closed_count = cs_transport_cell.close_cs_connection_pool()
    assert closed_count == 1
    assert cs_transport_cell.close_cs_connection_pool() == 0


def test_sequential_keepalive_latency_benchmark(
    keepalive_server,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _server, port, state = keepalive_server
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", f"127.0.0.1:{port}")

    # Warm up 1st call to separate connect from steady-state keep-alive calls if desired,
    # or include all 20 to verify connection count == 1 across the full batch.
    latencies_ms: list[float] = []
    t_start = time.perf_counter()
    for i in range(20):
        t0 = time.perf_counter()
        res = cs_transport_cell.call_cs("Ping", {"bench": i}, timeout=5.0)
        t1 = time.perf_counter()
        assert res["ok"] is True
        latencies_ms.append((t1 - t0) * 1000.0)
    total_ms = (time.perf_counter() - t_start) * 1000.0

    sorted_ms = sorted(latencies_ms)
    mean_ms = statistics.mean(sorted_ms)
    p50_ms = sorted_ms[len(sorted_ms) // 2]
    p95_idx = min(len(sorted_ms) - 1, int(round(0.95 * (len(sorted_ms) - 1))))
    p95_ms = sorted_ms[p95_idx]

    print(
        f"\n[TrackC2 Benchmark] 20 sequential keep-alive calls on 127.0.0.1:{port}: "
        f"total={total_ms:.2f}ms mean={mean_ms:.2f}ms p50={p50_ms:.2f}ms "
        f"p95={p95_ms:.2f}ms tcp_conns={state.tcp_connections}"
    )
    assert state.tcp_connections == 1
    assert len(state.requests) == 20


def test_idempotent_methods_allowlist_excludes_mutations() -> None:
    for safe in (
        "UpdateConversation",
        "GetConversation",
        "ListConversations",
        "GetAllCascadeTrajectories",
        "GetCascadeTrajectory",
        "GetUserStatus",
        "Ping",
    ):
        assert safe in cs_transport_cell._IDEMPOTENT_CS_METHODS

    for unsafe in (
        "SendMessage",
        "CreateConversation",
        "StartCascade",
        "SendUserCascadeMessage",
    ):
        assert unsafe not in cs_transport_cell._IDEMPOTENT_CS_METHODS


def test_idempotent_update_conversation_retries_on_transient_timeout(
    keepalive_server,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _server, port, state = keepalive_server
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", f"127.0.0.1:{port}")
    state.mode = "hang_first_n"
    state.fail_first_n = 1
    state.hang_s = 0.6

    res = cs_transport_cell.call_cs(
        "UpdateConversation",
        {"conversationId": "11111111-1111-4111-8111-111111111111", "title": "[SHIFT-ENDED]"},
        timeout=0.15,
    )
    assert res["ok"] is True
    assert state.drop_count == 1
    assert len(state.requests) == 2


def test_idempotent_get_conversation_retries_on_transient_reset(
    keepalive_server,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _server, port, state = keepalive_server
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", f"127.0.0.1:{port}")
    state.mode = "reset_first_n"
    state.fail_first_n = 1

    res = cs_transport_cell.call_cs(
        "GetConversation",
        {"conversationId": "11111111-1111-4111-8111-111111111111"},
        timeout=2.0,
    )
    assert res["ok"] is True
    assert state.drop_count == 1
    assert len(state.requests) == 2


def test_non_idempotent_send_message_never_retries_on_timeout(
    keepalive_server,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _server, port, state = keepalive_server
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", f"127.0.0.1:{port}")
    state.mode = "hang_always"
    state.hang_s = 0.6

    with pytest.raises(TimeoutError) as exc_info:
        cs_transport_cell.call_cs(
            "SendMessage",
            {"conversationId": "11111111-1111-4111-8111-111111111111", "message": [{"text": "once"}]},
            timeout=0.15,
        )

    assert getattr(exc_info.value, "uncertain_delivery", False) is True
    assert len(state.requests) == 1


def test_idempotent_retry_budget_exhaustion_records_circuit_failure(
    keepalive_server,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _server, port, state = keepalive_server
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", f"127.0.0.1:{port}")
    state.mode = "reset_before_headers"

    recorded_failures: list[Any] = []
    registry = org_bus.get_cs_circuit_registry()
    if registry is not None:
        orig_record_failure = registry.record_failure

        def _spy_failure(*args: Any, **kwargs: Any):
            recorded_failures.append((args, kwargs))
            return orig_record_failure(*args, **kwargs)

        monkeypatch.setattr(registry, "record_failure", _spy_failure)

    with pytest.raises((ConnectionResetError, TimeoutError, OSError)) as exc_info:
        cs_transport_cell.call_cs(
            "UpdateConversation",
            {"conversationId": "11111111-1111-4111-8111-111111111111"},
            timeout=2.0,
        )

    # 1 initial attempt + 2 bounded retries = 3 total attempts
    assert len(state.requests) == 3
    assert getattr(exc_info.value, "uncertain_delivery", False) is True
    if registry is not None:
        assert len(recorded_failures) == 1
