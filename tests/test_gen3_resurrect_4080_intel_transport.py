"""Behavioral proof suite for #4080-1 (#4125): OpenRouter Singleflight, SHA-256 Disk Cache,
402/429 Provider Isolation (SS-10), and Zero-Cap sort=price :floor Transport."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
import time
from typing import Any

import pytest

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    OPENROUTER_DEEPSEEK_V41_1214_MODEL,
)
from fractalpus.intel import (
    QUALITY_FAILURE,
    TRANSPORT_402,
    TRANSPORT_429,
    CognitiveTriad,
    IntelCache,
    OpenRouterClient,
    ProviderHealthTracker,
    classify_transport_outcome,
    compute_cache_key,
    parse_retry_after,
    select_provider_route,
)
from fractalpus.intel.provider_router import why_recommended_deepseek_v41_1214


class _ThreadedLoopbackOpenRouter:
    """Real multi-threaded loopback HTTP server recording every upstream request."""

    def __init__(self, responder: Any) -> None:
        self._responder = responder
        self._lock = threading.Lock()
        self.requests: list[dict[str, Any]] = []
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length).decode("utf-8", errors="replace")
                parsed = json.loads(raw_body) if raw_body else {}
                with outer._lock:
                    seq = len(outer.requests) + 1
                    record = {
                        "seq": seq,
                        "path": self.path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": parsed,
                        "raw_body": raw_body,
                    }
                    outer.requests.append(record)
                result = outer._responder(record, seq)
                if len(result) == 3:
                    status, payload, extra_headers = result
                else:
                    status, payload = result
                    extra_headers = {}
                encoded = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                for hk, hv in extra_headers.items():
                    self.send_header(hk, hv)
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}/api/v1/chat/completions"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _ThreadedLoopbackOpenRouter:
        self._thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5.0)


def _ok_reply(
    content: str,
    *,
    model: str = OPENROUTER_DEEPSEEK_V41_1214_MODEL,
    in_tok: int = 200,
    out_tok: int = 40,
) -> tuple[int, dict[str, Any]]:
    return (
        200,
        {
            "id": "gen-4080-test",
            "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}}],
            "usage": {"prompt_tokens": in_tok, "completion_tokens": out_tok},
        },
    )


def _fake_api_key(tag: str) -> str:
    return "sk-" + "or-test-4080-" + tag + "-999999"


# ---------------------------------------------------------------------------
# 1. Singleflight Coalescing (Concurrent Threads + Error Propagation + Lock)
# ---------------------------------------------------------------------------


def test_singleflight_coalesces_16_concurrent_callers_to_one_upstream_http_call(
    tmp_path: Path,
) -> None:
    def slow_ok(req: dict[str, Any], seq: int) -> tuple[int, dict[str, Any]]:
        time.sleep(0.08)
        return _ok_reply(f"singleflight-reply-{seq}", model=req["body"]["model"])

    n_callers = 16
    barrier = threading.Barrier(n_callers)

    with _ThreadedLoopbackOpenRouter(slow_ok) as srv:
        client = OpenRouterClient(
            api_key=_fake_api_key("sf16"),
            endpoint=srv.url,
            cache_path=tmp_path / "sf_cache.sqlite",
            allow_registry_fallback=False,
        )

        def worker(_idx: int) -> Any:
            barrier.wait(timeout=5.0)
            return client.ask_text("identical concurrent prompt")

        with ThreadPoolExecutor(max_workers=n_callers) as pool:
            results = list(pool.map(worker, range(n_callers)))

    assert len(srv.requests) == 1
    assert all(r.ok for r in results)
    assert all(r.text == "singleflight-reply-1" for r in results)
    leaders = [r for r in results if not r.coalesced]
    waiters = [r for r in results if r.coalesced]
    assert len(leaders) == 1
    assert len(waiters) == n_callers - 1
    assert all(w.estimated_cost_usd == 0.0 for w in waiters)
    summary = client.usage_summary()
    assert summary["singleflight_coalesced"] == n_callers - 1


def test_singleflight_leader_error_propagates_cleanly_without_deadlocking_waiters(
    tmp_path: Path,
) -> None:
    def failing_upstream(_req: dict[str, Any], _seq: int) -> tuple[int, dict[str, Any]]:
        time.sleep(0.05)
        return (503, {"error": {"message": "upstream overloaded"}})

    n_callers = 12
    barrier = threading.Barrier(n_callers)

    with _ThreadedLoopbackOpenRouter(failing_upstream) as srv:
        client = OpenRouterClient(
            api_key=_fake_api_key("sf_err"),
            endpoint=srv.url,
            cache_path=tmp_path / "sf_err.sqlite",
            allow_registry_fallback=False,
            fail_open=False,
            max_retries=0,
        )

        def worker(_idx: int) -> str:
            barrier.wait(timeout=5.0)
            try:
                client.ask_text("failing concurrent prompt")
                return "unexpected_ok"
            except Exception as exc:
                return type(exc).__name__

        with ThreadPoolExecutor(max_workers=n_callers) as pool:
            outcomes = list(pool.map(worker, range(n_callers)))

    assert len(srv.requests) == 1
    assert len(outcomes) == n_callers
    assert all(o != "unexpected_ok" for o in outcomes)


def test_cross_process_lock_waits_for_peer_disk_cache_without_upstream_call(
    tmp_path: Path,
) -> None:
    cache_dir = tmp_path / "shared_sha256_cache"
    cache = IntelCache(cache_dir)

    with _ThreadedLoopbackOpenRouter(lambda req, seq: _ok_reply("should-not-hit-network")) as srv:
        client = OpenRouterClient(
            api_key=_fake_api_key("xproc"),
            endpoint=srv.url,
            cache_path=cache_dir,
            allow_registry_fallback=False,
        )
        expected_payload = {
            "model": OPENROUTER_DEEPSEEK_V41_1214_MODEL,
            "messages": [{"role": "user", "content": "cross process prompt"}],
            "temperature": 0.2,
            "provider": {"sort": "price", "allow_fallbacks": True},
        }
        cache_key = compute_cache_key(expected_payload)
        lock_file = cache.try_acquire_lock(cache_key)
        assert lock_file is not None

        def peer_process_writer() -> None:
            time.sleep(0.08)
            cache.put(
                cache_key,
                model=OPENROUTER_DEEPSEEK_V41_1214_MODEL,
                response_text="from-peer-process-cache",
                input_tokens=50,
                output_tokens=15,
            )
            cache.release_lock(lock_file)

        peer = threading.Thread(target=peer_process_writer, daemon=True)
        peer.start()
        res = client.ask_text("cross process prompt")
        peer.join(timeout=5.0)

    assert len(srv.requests) == 0
    assert res.ok is True
    assert res.cache_hit is True
    assert res.text == "from-peer-process-cache"


# ---------------------------------------------------------------------------
# 2. SHA-256 Disk Cache Persistence, Windows Atomic Safety & Bucket-A Hygiene
# ---------------------------------------------------------------------------


def test_deterministic_cache_key_ignores_ephemeral_fields_and_secrets() -> None:
    base = {
        "model": OPENROUTER_DEEPSEEK_V41_1214_MODEL,
        "messages": [{"role": "user", "content": "summarize diff"}],
        "provider": {"sort": "price", "allow_fallbacks": True},
        "temperature": 0.0,
        "seed": 42,
    }
    with_ephemeral = {
        **base,
        "timestamp": 1735432100.5,
        "request_id": "req-abc-123",
        "trace_id": "trace-xyz-999",
        "api_key": _fake_api_key("never_hashed"),
        "nonce": "random-1",
    }
    different_seed = {**base, "seed": 43}
    different_sort = {**base, "provider": {"sort": "throughput", "allow_fallbacks": True}}

    assert compute_cache_key(base) == compute_cache_key(with_ephemeral)
    assert compute_cache_key(base) != compute_cache_key(different_seed)
    assert compute_cache_key(base) != compute_cache_key(different_sort)


def test_disk_cache_persists_across_fresh_client_instances_and_strips_secrets(
    tmp_path: Path,
) -> None:
    secret_key = _fake_api_key("hygiene_check")
    leaked_token = "sk-" + "live-secret-token-" + "88887777"
    cache_path = tmp_path / "persist_cache.sqlite"

    with _ThreadedLoopbackOpenRouter(
        lambda req, seq: _ok_reply(f"answer with {leaked_token}", model=req["body"]["model"])
    ) as srv:
        client1 = OpenRouterClient(
            api_key=secret_key,
            endpoint=srv.url,
            cache_path=cache_path,
            allow_registry_fallback=False,
        )
        r1 = client1.ask_text("persist across clients", seed=7)
        assert r1.ok is True and r1.cache_hit is False
        assert len(srv.requests) == 1

        # Brand new OpenRouterClient instance pointing at the same cache path
        client2 = OpenRouterClient(
            api_key=secret_key,
            endpoint=srv.url,
            cache_path=cache_path,
            allow_registry_fallback=False,
        )
        r2 = client2.ask_text("persist across clients", seed=7)
        assert r2.ok is True and r2.cache_hit is True
        assert len(srv.requests) == 1

    # Verify atomic SHA-256 disk files exist and never leak raw secrets
    disk_dir = tmp_path / "persist_cache_sha256"
    json_files = list(disk_dir.glob("*.json"))
    assert len(json_files) == 1
    raw_disk = json_files[0].read_text(encoding="utf-8")
    assert secret_key not in raw_disk
    assert leaked_token not in raw_disk
    assert "[REDACTED_API_KEY]" in raw_disk


def test_atomic_disk_cache_survives_concurrent_writers_without_winerror32_or_corruption(
    tmp_path: Path,
) -> None:
    cache = IntelCache(tmp_path / "atomic_stress")
    key = compute_cache_key({"prompt": "concurrent-atomic-target"})

    def stress_worker(worker_id: int) -> int:
        ok_reads = 0
        for step in range(15):
            cache.put(
                key,
                model=OPENROUTER_DEEPSEEK_V41_1214_MODEL,
                response_text=f"payload-{worker_id}-{step}",
                input_tokens=10 + step,
                output_tokens=5 + step,
            )
            entry = cache.get(key)
            assert entry is not None
            assert entry["response_text"].startswith("payload-")
            ok_reads += 1
        return ok_reads

    with ThreadPoolExecutor(max_workers=12) as pool:
        counts = list(pool.map(stress_worker, range(12)))

    assert sum(counts) == 12 * 15
    assert list(cache.disk_dir.glob("*.tmp")) == []


# ---------------------------------------------------------------------------
# 3. HTTP 402 vs HTTP 429 Isolation & SS-10 Quality Non-Poisoning
# ---------------------------------------------------------------------------


def test_http_402_credit_exhaustion_fails_fast_without_retries_or_ss10_quality_poisoning(
    tmp_path: Path,
) -> None:
    telemetry: list[tuple[str, dict[str, Any]]] = []
    sleeps: list[float] = []

    with _ThreadedLoopbackOpenRouter(
        lambda _req, _seq: (402, {"error": {"message": "Payment Required: insufficient credits"}})
    ) as srv:
        client = OpenRouterClient(
            api_key=_fake_api_key("402"),
            endpoint=srv.url,
            cache_enabled=False,
            allow_registry_fallback=False,
            max_retries=3,
            telemetry_callback=lambda ev, data: telemetry.append((ev, data)),
            sleep_fn=sleeps.append,
        )
        res = client.ask_text("trigger 402")

    assert res.ok is False
    assert res.error_category == TRANSPORT_402
    assert res.status_code == 402
    assert res.affects_quality_score is False
    assert "402" in (res.error or "")
    # Zero spin-retries on 402
    assert len(srv.requests) == 1
    assert sleeps == []

    # SS-10 invariant: credit exhaustion isolates transport without degrading quality_score
    health = client.provider_health_snapshot("openrouter")
    assert health["credit_exhausted"] is True
    assert health["transport_402_count"] == 1
    assert health["quality_score"] == 1.0
    assert health["quality_failures"] == 0

    err_events = [d for ev, d in telemetry if ev == "llm_error"]
    assert len(err_events) == 1
    assert err_events[0]["error_category"] == TRANSPORT_402
    assert err_events[0]["billing_402"] is True
    assert err_events[0]["affects_quality_score"] is False


def test_http_429_honors_retry_after_delta_and_http_date_with_ss10_isolation(
    tmp_path: Path,
) -> None:
    # Verify Retry-After parser on both delta-seconds and HTTP-date
    assert parse_retry_after("3.5") == pytest.approx(3.5)
    future_epoch = 1_900_000_000.0
    http_date = formatdate(future_epoch + 12.0, usegmt=True)
    assert parse_retry_after(http_date, now_epoch=future_epoch) == pytest.approx(12.0, abs=1.0)

    sleeps: list[float] = []
    telemetry: list[tuple[str, dict[str, Any]]] = []

    def flaky_429(req: dict[str, Any], seq: int) -> tuple[int, dict[str, Any], dict[str, str]]:
        if seq == 1:
            return (
                429,
                {"error": {"message": "Too Many Requests"}},
                {"Retry-After": "2"},
            )
        status, body = _ok_reply("recovered-after-429", model=req["body"]["model"])
        return status, body, {}

    with _ThreadedLoopbackOpenRouter(flaky_429) as srv:
        client = OpenRouterClient(
            api_key=_fake_api_key("429_rec"),
            endpoint=srv.url,
            cache_enabled=False,
            allow_registry_fallback=False,
            max_retries=2,
            sleep_fn=sleeps.append,
            telemetry_callback=lambda ev, data: telemetry.append((ev, data)),
        )
        res = client.ask_text("trigger transient 429")

    assert res.ok is True
    assert res.text == "recovered-after-429"
    assert len(srv.requests) == 2
    assert sleeps == [2.0]

    retry_events = [d for ev, d in telemetry if ev == "llm_retry"]
    assert len(retry_events) == 1
    assert retry_events[0]["error_category"] == TRANSPORT_429
    assert retry_events[0]["retry_after_s"] == pytest.approx(2.0)
    assert retry_events[0]["affects_quality_score"] is False

    health = client.provider_health_snapshot("openrouter")
    assert health["transport_429_count"] == 1
    assert health["quality_score"] == 1.0
    assert health["quality_failures"] == 0


def test_provider_health_tracker_isolates_402_429_from_quality_and_routes_around_unhealthy() -> None:
    now = [1000.0]
    tracker = ProviderHealthTracker(clock=lambda: now[0], base_backoff_s=1.0, max_backoff_s=30.0)

    # 429 on provider-a: AIMD decrease + cooldown, quality untouched
    snap_429 = tracker.record_transport_429("provider-a", retry_after_s=5.0)
    assert snap_429["aimd_factor"] == pytest.approx(0.5)
    assert snap_429["quality_score"] == 1.0
    assert snap_429["quality_failures"] == 0
    assert tracker.is_provider_available("provider-a") is False

    # 402 on provider-b: credit exhausted, quality untouched
    snap_402 = tracker.record_transport_402("provider-b")
    assert snap_402["credit_exhausted"] is True
    assert snap_402["quality_score"] == 1.0
    assert snap_402["quality_failures"] == 0
    assert tracker.is_provider_available("provider-b") is False

    # select_provider_route excludes isolated providers while keeping healthy provider-c selectable
    route = select_provider_route(task_kind="general", health_tracker=tracker)
    assert route["provider"]["sort"] == "price"
    assert route["provider"]["ignore"] == ["provider-a", "provider-b"]
    assert tracker.healthy_providers(["provider-a", "provider-b", "provider-c"]) == ["provider-c"]

    # After 429 cooldown expires, provider-a is available again; provider-b stays 402-isolated
    now[0] += 6.0
    assert tracker.is_provider_available("provider-a") is True
    assert tracker.is_provider_available("provider-b") is False

    # Contrast: true quality_failure DOES reduce quality_score
    tc_q = classify_transport_outcome(quality_error=True)
    assert tc_q.category == QUALITY_FAILURE
    assert tc_q.affects_quality_score is True
    snap_q = tracker.record_quality_failure("provider-c", penalty=0.25)
    assert snap_q["quality_score"] == pytest.approx(0.75)
    assert snap_q["quality_failures"] == 1


def test_ask_json_invalid_json_records_quality_failure_distinct_from_402_429(
    tmp_path: Path,
) -> None:
    with _ThreadedLoopbackOpenRouter(lambda req, seq: _ok_reply("not valid json {{{", model=req["body"]["model"])) as srv:
        client = OpenRouterClient(
            api_key=_fake_api_key("qual"),
            endpoint=srv.url,
            cache_enabled=False,
            allow_registry_fallback=False,
        )
        res = client.ask_json("return json")

    assert res.ok is False
    assert res.error_category == QUALITY_FAILURE
    assert res.affects_quality_score is True
    health = client.provider_health_snapshot("openrouter")
    assert health["quality_failures"] == 1
    assert health["quality_score"] < 1.0


# ---------------------------------------------------------------------------
# 4. Zero Artificial Caps & Canonical provider.sort="price" :floor Defaults
# ---------------------------------------------------------------------------


def test_zero_caps_and_canonical_price_sort_in_outbound_payloads_and_triad(
    tmp_path: Path,
) -> None:
    with _ThreadedLoopbackOpenRouter(
        lambda req, seq: _ok_reply('{"ok": true}', model=req["body"]["model"])
    ) as srv:
        client = OpenRouterClient(
            api_key=_fake_api_key("zerocap"),
            endpoint=srv.url,
            cache_path=tmp_path / "zerocap.sqlite",
            allow_registry_fallback=False,
        )
        assert client.daily_budget_usd is None
        assert client.usage_summary()["uncapped"] is True

        r_text = client.ask_text("plain floor request")
        r_json = client.ask_json("json floor request")
        triad = CognitiveTriad(openrouter_client=client)
        r_triad = triad.run("triad floor request")

    assert r_text.ok and r_json.ok and r_triad.ok
    assert len(srv.requests) == 3
    for rec in srv.requests:
        body = rec["body"]
        assert body["provider"]["sort"] == "price"
        assert body["provider"]["allow_fallbacks"] is True
        assert "max_tokens" not in body
        assert "reasoning" not in body
        assert "max_price" not in body["provider"]

    # Triad uses :floor model suffix by default
    assert srv.requests[2]["body"]["model"].endswith(":floor")
    # SSOT companion S1 model matches budget.ledger HOSTED_JEV_MODEL_ID constant
    assert why_recommended_deepseek_v41_1214()["companion_s1_model"] == HOSTED_JEV_MODEL_ID
