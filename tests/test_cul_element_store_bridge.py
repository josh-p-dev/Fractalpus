"""Acceptance and unit tests for CUL ElementStore, NativeBridge, PoolScheduler, and ModalityRouter."""

from __future__ import annotations

import io
import math
import os
import struct
import threading
import time
from typing import Any

import pytest

import fractalpus.cul as cul_pkg
from fractalpus.cul.element_store import ElementStore
from fractalpus.cul.errors import (
    AuthGateError,
    BlockedOriginError,
    BridgeBackpressureError,
    BridgeFrameSizeError,
    BudgetExhaustedError,
    CulError,
    KillSwitchError,
    PermissionDeniedError,
    StaleLocatorError,
    TransientUIError,
    is_budget_error,
    is_terminal_error,
)
from fractalpus.cul.modality_router import (
    CulModalityRouter,
    CulTier,
    make_modality_router_adapters,
)
from fractalpus.cul.native_bridge import (
    MAX_MSG_BYTES,
    NativeBridge,
    decode_frame,
    encode_frame,
    normalize_origin,
)
from fractalpus.cul.pool_scheduler import PoolScheduler
from fractalpus.modality_router import (
    ModalityOutcome,
    ModalityRouteRequest,
    ModalityRouter,
    ModalityTier,
)

ORIGIN = "https://app.example.test"
ALT_ORIGIN = "https://other.example.test"
ROUTE = "/dashboard"


def _echo_handler(frame: bytes) -> bytes:
    """In-memory NativeBridge transport handler that replies with an ok JSON frame."""
    req = decode_frame(io.BytesIO(frame))
    return encode_frame({"id": req["id"], "ok": True, "echo": req["method"]})


def _make_bridge(
    *,
    allowed_origins: tuple[str, ...] = (ORIGIN,),
    max_msg_bytes: int = MAX_MSG_BYTES,
    max_pending: int = 32,
    transport_handler: Any = _echo_handler,
) -> NativeBridge:
    return NativeBridge(
        allowed_origins=allowed_origins,
        max_msg_bytes=max_msg_bytes,
        max_pending=max_pending,
        transport_handler=transport_handler,
    )


def _seed_element(
    store: ElementStore,
    *,
    app_origin: str = ORIGIN,
    route_pattern: str = ROUTE,
    element_key: str = "submit-btn",
    role_tag: str = "button",
    attrs: str = "id=submit data-action=save",
    visible_text: str = "Submit",
    bbox: dict[str, int] | None = None,
    viewport_hash: str = "vp-1",
    locator: dict[str, str] | None = None,
) -> None:
    store.upsert(
        app_origin,
        route_pattern,
        element_key,
        role_tag=role_tag,
        attrs=attrs,
        visible_text=visible_text,
        bbox=bbox if bbox is not None else {"x": 10, "y": 20, "w": 100, "h": 36},
        viewport_hash=viewport_hash,
        locator=locator if locator is not None else {"css": "#submit"},
    )


# ---------------------------------------------------------------------------
# Test 1: 100-Worker WAL Stress
# ---------------------------------------------------------------------------


def test_wal_stress_100_workers(tmp_path) -> None:
    db_path = tmp_path / "elements.db"
    store = ElementStore(db_path)
    try:
        for i in range(5):
            _seed_element(
                store,
                element_key=f"seed-{i}",
                visible_text=f"SeedAction{i} primary",
                attrs=f"data-seed={i}",
            )

        num_workers = 100
        barrier = threading.Barrier(num_workers)
        errors: list[BaseException] = []
        latencies_ms: list[float] = []
        data_lock = threading.Lock()

        def worker(worker_idx: int) -> None:
            local_latencies: list[float] = []
            try:
                barrier.wait(timeout=10.0)
                for w in range(2):
                    store.upsert(
                        ORIGIN,
                        ROUTE,
                        f"w-{worker_idx}-e-{w}",
                        role_tag="button",
                        attrs=f"data-worker={worker_idx}",
                        visible_text=f"WorkerItem{worker_idx} primary",
                        bbox={"x": worker_idx, "y": w, "w": 50, "h": 20},
                        viewport_hash="vp-1",
                        locator={"css": f"#w-{worker_idx}-{w}"},
                    )
                for _ in range(8):
                    t0 = time.perf_counter()
                    hits = store.search(
                        "primary",
                        app_origin=ORIGIN,
                        route_pattern=ROUTE,
                        viewport_hash="vp-1",
                        limit=5,
                    )
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    local_latencies.append(elapsed_ms)
                    assert hits
            except BaseException as exc:  # pragma: no cover - captured for assertion
                with data_lock:
                    errors.append(exc)
            finally:
                with data_lock:
                    latencies_ms.extend(local_latencies)

        threads = [
            threading.Thread(target=worker, args=(i,), name=f"wal-worker-{i}")
            for i in range(num_workers)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30.0)
            assert not t.is_alive(), f"Thread {t.name} timed out"

        assert not errors, f"WAL stress encountered {len(errors)} errors: {errors[:5]}"
        assert len(latencies_ms) == num_workers * 8

        latencies_ms.sort()
        p50_ms = latencies_ms[max(0, math.ceil(0.50 * len(latencies_ms)) - 1)]
        p99_ms = latencies_ms[max(0, math.ceil(0.99 * len(latencies_ms)) - 1)]
        print(
            f"WAL 100-worker concurrent read p50_ms={p50_ms:.3f} "
            f"p99_ms={p99_ms:.3f} (n={len(latencies_ms)}, errors=0)"
        )

        # Steady-state FTS5 BM25F read latency on the same 205-row WAL DB
        # (free of 100-thread CPython GIL / OS scheduler queueing).
        for _ in range(10):
            assert store.search(
                "primary",
                app_origin=ORIGIN,
                route_pattern=ROUTE,
                viewport_hash="vp-1",
                limit=5,
            )

        steady_latencies_ms: list[float] = []
        for _ in range(200):
            t0 = time.perf_counter()
            hits = store.search(
                "primary",
                app_origin=ORIGIN,
                route_pattern=ROUTE,
                viewport_hash="vp-1",
                limit=5,
            )
            steady_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
            assert hits
        steady_latencies_ms.sort()
        steady_p99_ms = steady_latencies_ms[
            max(0, math.ceil(0.99 * len(steady_latencies_ms)) - 1)
        ]
        print(f"WAL steady-state 205-row read p99_ms={steady_p99_ms:.3f} (n=200)")
        is_ci = (
            os.environ.get("CI", "").lower() in ("1", "true", "yes")
            or os.environ.get("GITHUB_ACTIONS", "").lower() in ("1", "true", "yes")
        )
        p99_threshold_ms = 100.0 if is_ci else 15.0
        assert (
            steady_p99_ms < p99_threshold_ms
        ), f"Steady-state read p99 latency {steady_p99_ms:.3f}ms exceeded {p99_threshold_ms}ms"
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Test 2: Viewport & Staleness Invalidation
# ---------------------------------------------------------------------------


def test_viewport_hash_invalidation(tmp_path) -> None:
    store = ElementStore(tmp_path / "viewport.db")
    scheduler = PoolScheduler(tmp_path / "sched.db", paid_budget_usd=0.0)
    bridge = _make_bridge()
    try:
        _seed_element(store, viewport_hash="vp-old", visible_text="ConfirmOrder")

        valid_rec = store.get(ORIGIN, ROUTE, "submit-btn", viewport_hash="vp-old")
        assert valid_rec is not None
        assert valid_rec.bbox is not None

        invalid_rec = store.get(ORIGIN, ROUTE, "submit-btn", viewport_hash="vp-new")
        assert invalid_rec is not None
        assert invalid_rec.bbox is None

        assert (
            store.lookup_tier0(
                "ConfirmOrder",
                app_origin=ORIGIN,
                route_pattern=ROUTE,
                viewport_hash="vp-new",
            )
            is None
        )

        tier0_invocations = 0

        def tier0_exec(hit: Any, params: dict[str, Any]) -> dict[str, Any]:
            nonlocal tier0_invocations
            tier0_invocations += 1
            return {"via": "tier0"}

        def a11y_exec(
            query: str,
            origin: str,
            route: str,
            viewport_hash: str,
            params: dict[str, Any],
        ) -> dict[str, Any]:
            return {"via": "a11y", "query": query}

        router = CulModalityRouter(
            store,
            bridge,
            scheduler,
            tier0_executor=tier0_exec,
            a11y_handler=a11y_exec,
        )
        result = router.route(
            "ConfirmOrder",
            app_origin=ORIGIN,
            route_pattern=ROUTE,
            viewport_hash="vp-new",
        )
        assert result.success is True
        assert result.selected_tier == CulTier.A11Y_TREE
        assert result.stats.tier0_calls == 0
        assert result.stats.cache_skipped is True
        assert tier0_invocations == 0
    finally:
        bridge.close()
        scheduler.close()
        store.close()


def test_staleness_demotion_after_two_failures(tmp_path) -> None:
    store = ElementStore(tmp_path / "stale.db", max_fail_count=2)
    scheduler = PoolScheduler(tmp_path / "sched.db", paid_budget_usd=0.0)
    bridge = _make_bridge()
    try:
        _seed_element(store, viewport_hash="vp-1", visible_text="DeleteDraft")

        def failing_tier0(hit: Any, params: dict[str, Any]) -> dict[str, Any]:
            raise StaleLocatorError("locator detached")

        def a11y_exec(
            query: str,
            origin: str,
            route: str,
            viewport_hash: str,
            params: dict[str, Any],
        ) -> dict[str, Any]:
            return {"via": "a11y", "query": query}

        router = CulModalityRouter(
            store,
            bridge,
            scheduler,
            tier0_executor=failing_tier0,
            a11y_handler=a11y_exec,
        )

        # Two consecutive StaleLocatorErrors trigger demotion.
        res1 = router.route("DeleteDraft", app_origin=ORIGIN, route_pattern=ROUTE, viewport_hash="vp-1")
        assert res1.success is True
        assert res1.selected_tier == CulTier.A11Y_TREE
        rec1 = store.get(ORIGIN, ROUTE, "submit-btn")
        assert rec1 is not None and rec1.fail_count == 1 and rec1.demoted is False

        res2 = router.route("DeleteDraft", app_origin=ORIGIN, route_pattern=ROUTE, viewport_hash="vp-1")
        assert res2.success is True
        assert res2.selected_tier == CulTier.A11Y_TREE
        rec2 = store.get(ORIGIN, ROUTE, "submit-btn")
        assert rec2 is not None and rec2.fail_count == 2 and rec2.demoted is True

        # Next call skips Tier-0 cache completely because the record is demoted.
        res3 = router.route("DeleteDraft", app_origin=ORIGIN, route_pattern=ROUTE, viewport_hash="vp-1")
        assert res3.success is True
        assert res3.selected_tier == CulTier.A11Y_TREE
        assert res3.stats.tier0_calls == 0
        assert res3.stats.cache_skipped is True
        assert store.lookup_tier0("DeleteDraft", app_origin=ORIGIN, route_pattern=ROUTE, viewport_hash="vp-1") is None

        # record_success resets fail_count and demoted, and increments use_count.
        use_count = store.record_success(ORIGIN, ROUTE, "submit-btn")
        assert use_count == 1
        rec_reset = store.get(ORIGIN, ROUTE, "submit-btn")
        assert rec_reset is not None
        assert rec_reset.fail_count == 0
        assert rec_reset.demoted is False
        assert rec_reset.use_count == 1

        # Also verify direct store.record_failure() demotes at threshold 2.
        assert store.record_failure(ORIGIN, ROUTE, "submit-btn") == 1
        assert store.record_failure(ORIGIN, ROUTE, "submit-btn") == 2
        rec_direct = store.get(ORIGIN, ROUTE, "submit-btn")
        assert rec_direct is not None and rec_direct.demoted is True
    finally:
        bridge.close()
        scheduler.close()
        store.close()


# ---------------------------------------------------------------------------
# Test 3: Bridge Framing & Backpressure
# ---------------------------------------------------------------------------


def test_bridge_frame_roundtrip_and_header() -> None:
    payload = {"id": 7, "method": "dom.query", "params": {"selector": "#ok"}}
    frame = encode_frame(payload)
    header_len = struct.unpack("<I", frame[:4])[0]
    assert header_len == len(frame) - 4

    decoded = decode_frame(io.BytesIO(frame))
    assert decoded == payload


def test_bridge_frame_size_limits() -> None:
    oversized = {"blob": "x" * (MAX_MSG_BYTES + 1)}
    with pytest.raises(BridgeFrameSizeError):
        encode_frame(oversized)

    oversized_header = struct.pack("<I", MAX_MSG_BYTES + 1) + b"{}"
    with pytest.raises(BridgeFrameSizeError):
        decode_frame(io.BytesIO(oversized_header))

    def huge_response_handler(frame: bytes) -> bytes:
        return struct.pack("<I", MAX_MSG_BYTES + 10) + b"{}"

    bridge = _make_bridge(transport_handler=huge_response_handler)
    try:
        with pytest.raises(BridgeFrameSizeError):
            bridge.call("dom.ping", {}, origin=ORIGIN)
        assert bridge.pending == 0
    finally:
        bridge.close()


def test_bridge_backpressure_32_concurrent() -> None:
    entered = threading.Barrier(32)
    release = threading.Event()
    results: list[dict[str, Any]] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def blocking_handler(frame: bytes) -> bytes:
        req = decode_frame(io.BytesIO(frame))
        if req["params"].get("hold"):
            entered.wait(timeout=10.0)
            release.wait(timeout=10.0)
        return encode_frame({"id": req["id"], "ok": True})

    bridge = _make_bridge(max_pending=32, transport_handler=blocking_handler)
    try:
        def run_call(idx: int) -> None:
            try:
                res = bridge.call("dom.hold", {"hold": True, "idx": idx}, origin=ORIGIN)
                with lock:
                    results.append(res)
            except BaseException as exc:  # pragma: no cover
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=run_call, args=(i,)) for i in range(32)]
        for t in threads:
            t.start()

        # Wait until all 32 slots are occupied inside the transport handler.
        deadline = time.monotonic() + 10.0
        while bridge.pending < 32 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert bridge.pending == 32

        # 33rd call fails fast with BridgeBackpressureError.
        with pytest.raises(BridgeBackpressureError):
            bridge.call("dom.overflow", {"hold": False}, origin=ORIGIN)

        # Release all 32 held calls.
        release.set()
        for t in threads:
            t.join(timeout=10.0)
            assert not t.is_alive()

        assert not errors
        assert len(results) == len(threads)
        assert bridge.pending == 0

        # Subsequent call succeeds cleanly.
        after = bridge.call("dom.after", {"hold": False}, origin=ORIGIN)
        assert after["ok"] is True
        assert bridge.pending == 0
    finally:
        release.set()
        bridge.close()


@pytest.mark.parametrize(
    "bad_origin",
    [
        "https://evil.example.test",
        "file:///etc/passwd",
        "ftp://example.test",
        "javascript:alert(1)",
        "https://user:pass@app.example.test",
        "https://user@app.example.test",
        "",
    ],
)
def test_bridge_origin_allowlist_and_malformed_schemes(bad_origin: str) -> None:
    bridge = _make_bridge(allowed_origins=(ORIGIN,))
    try:
        with pytest.raises(BlockedOriginError):
            bridge.call("dom.ping", {}, origin=bad_origin)
    finally:
        bridge.close()


def test_normalize_origin_canonical_form() -> None:
    assert normalize_origin("HTTPS://APP.EXAMPLE.TEST:443") == "https://app.example.test"
    assert normalize_origin("http://localhost:80") == "http://localhost"
    assert normalize_origin("http://localhost:8080") == "http://localhost:8080"


# ---------------------------------------------------------------------------
# Test 4: Fail-Closed Terminal Errors
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "exc_cls",
    [AuthGateError, BlockedOriginError, PermissionDeniedError, KillSwitchError],
)
def test_fail_closed_terminal_errors_in_router(tmp_path, exc_cls: type[CulError]) -> None:
    store = ElementStore(tmp_path / "term.db")
    scheduler = PoolScheduler(tmp_path / "sched.db", paid_budget_usd=1.0)
    bridge = _make_bridge()
    try:
        vision_calls = 0

        def a11y_fail(
            query: str,
            origin: str,
            route: str,
            viewport_hash: str,
            params: dict[str, Any],
        ) -> Any:
            raise exc_cls(f"{exc_cls.__name__} triggered")

        def vision_handler(
            query: str,
            origin: str,
            route: str,
            viewport_hash: str,
            params: dict[str, Any],
        ) -> Any:
            nonlocal vision_calls
            vision_calls += 1
            return {"via": "vision"}

        router = CulModalityRouter(
            store,
            bridge,
            scheduler,
            a11y_handler=a11y_fail,
            vision_handler=vision_handler,
        )
        with pytest.raises(exc_cls) as exc_info:
            router.route(
                "ProtectedButton",
                app_origin=ORIGIN,
                route_pattern=ROUTE,
                viewport_hash="vp-1",
            )

        assert is_terminal_error(exc_info.value) is True
        stats = router.last_stats
        assert stats is not None
        assert stats.tier3_calls == 0
        assert stats.retries == 0
        assert stats.escalations == 0
        assert stats.terminal_error == exc_cls.__name__
        assert vision_calls == 0
    finally:
        bridge.close()
        scheduler.close()
        store.close()


@pytest.mark.parametrize(
    "exc_cls",
    [AuthGateError, BlockedOriginError, PermissionDeniedError, KillSwitchError],
)
def test_terminal_error_does_not_charge_budget_or_trip_circuit(
    tmp_path, exc_cls: type[CulError]
) -> None:
    scheduler = PoolScheduler(
        tmp_path / "sched.db",
        paid_budget_usd=0.10,
        circuit_breaker_threshold=2,
    )
    try:
        for _ in range(3):
            with pytest.raises(exc_cls):
                scheduler.execute(
                    "w-1",
                    ORIGIN,
                    3,
                    lambda: (_ for _ in ()).throw(exc_cls("halt")),
                    estimated_cost_usd=0.05,
                )

        assert scheduler.remaining_paid_budget_usd == pytest.approx(0.10)
        assert scheduler.circuit_state(ORIGIN) == "CLOSED"
        assert scheduler.stats()["terminal_errors"] == 3
    finally:
        scheduler.close()


def test_kill_switch_halts_immediately(tmp_path) -> None:
    store = ElementStore(tmp_path / "ks.db")
    scheduler = PoolScheduler(
        tmp_path / "sched.db",
        paid_budget_usd=1.0,
        kill_switch=lambda: True,
    )
    bridge = _make_bridge()
    try:
        router = CulModalityRouter(
            store,
            bridge,
            scheduler,
            a11y_handler=lambda q, o, r, v, p: {"via": "a11y"},
            vision_handler=lambda q, o, r, v, p: {"via": "vision"},
        )
        with pytest.raises(KillSwitchError):
            router.route("Any", app_origin=ORIGIN, route_pattern=ROUTE, viewport_hash="vp-1")

        stats = router.last_stats
        assert stats is not None
        assert stats.tier3_calls == 0
        assert stats.retries == 0
        assert stats.escalations == 0
        assert stats.terminal_error == "KillSwitchError"
    finally:
        bridge.close()
        scheduler.close()
        store.close()


def test_router_non_allowlisted_origin_fails_closed(tmp_path) -> None:
    store = ElementStore(tmp_path / "origin.db")
    scheduler = PoolScheduler(tmp_path / "sched.db", paid_budget_usd=1.0)
    bridge = _make_bridge(allowed_origins=(ORIGIN,))
    try:
        router = CulModalityRouter(
            store,
            bridge,
            scheduler,
            a11y_handler=lambda q, o, r, v, p: {"via": "a11y"},
            vision_handler=lambda q, o, r, v, p: {"via": "vision"},
        )
        with pytest.raises(BlockedOriginError):
            router.route(
                "Login",
                app_origin="https://blocked.example.test",
                route_pattern="/login",
                viewport_hash="vp-1",
            )

        stats = router.last_stats
        assert stats is not None
        assert stats.tier3_calls == 0
        assert stats.retries == 0
        assert stats.escalations == 0
        assert stats.terminal_error == "BlockedOriginError"
    finally:
        bridge.close()
        scheduler.close()
        store.close()


# ---------------------------------------------------------------------------
# Test 5: Free-Tier Budget Isolation
# ---------------------------------------------------------------------------


def test_free_tier_budget_isolation(tmp_path) -> None:
    store = ElementStore(tmp_path / "budget.db")
    bridge = _make_bridge()
    scheduler_zero = PoolScheduler(tmp_path / "sched_zero.db", paid_budget_usd=0.0)
    scheduler_paid = PoolScheduler(tmp_path / "sched_paid.db", paid_budget_usd=0.05)
    try:
        _seed_element(store, viewport_hash="vp-1", visible_text="CachedBtn")

        # Tier 0 succeeds at $0.00
        r0 = CulModalityRouter(
            store,
            bridge,
            scheduler_zero,
            tier0_executor=lambda hit, p: {"tier": 0},
        )
        res0 = r0.route("CachedBtn", app_origin=ORIGIN, route_pattern=ROUTE, viewport_hash="vp-1")
        assert res0.success is True
        assert res0.selected_tier == CulTier.CACHED_LOCATOR
        assert res0.stats.tier3_calls == 0

        # Tier 1 succeeds at $0.00
        r1 = CulModalityRouter(
            store,
            bridge,
            scheduler_zero,
            a11y_handler=lambda q, o, r, v, p: {"tier": 1},
        )
        res1 = r1.route("UncachedA11y", app_origin=ORIGIN, route_pattern=ROUTE, viewport_hash="vp-1")
        assert res1.success is True
        assert res1.selected_tier == CulTier.A11Y_TREE
        assert res1.stats.tier3_calls == 0

        # Tier 2 succeeds at $0.00
        def _miss_a11y(q: str, o: str, r: str, v: str, p: dict[str, Any]) -> Any:
            raise TransientUIError("a11y miss")

        def _miss_dom(q: str, o: str, r: str, v: str, p: dict[str, Any]) -> Any:
            raise TransientUIError("dom miss")

        r2 = CulModalityRouter(
            store,
            bridge,
            scheduler_zero,
            a11y_handler=_miss_a11y,
            dom_handler=lambda q, o, r, v, p: {"tier": 2},
        )
        res2 = r2.route("UncachedDom", app_origin=ORIGIN, route_pattern=ROUTE, viewport_hash="vp-1")
        assert res2.success is True
        assert res2.selected_tier == CulTier.STRUCTURED_DOM
        assert res2.stats.tier3_calls == 0

        # Escalating past Tier 2 into Tier 3 at $0.00 raises BudgetExhaustedError
        vision_calls = 0

        def vision_ok(q: str, o: str, r: str, v: str, p: dict[str, Any]) -> dict[str, Any]:
            nonlocal vision_calls
            vision_calls += 1
            return {"tier": 3}

        r_blocked = CulModalityRouter(
            store,
            bridge,
            scheduler_zero,
            a11y_handler=_miss_a11y,
            dom_handler=_miss_dom,
            vision_handler=vision_ok,
            tier3_estimated_cost_usd=0.02,
        )
        with pytest.raises(BudgetExhaustedError) as exc_info:
            r_blocked.route("NeedsVision", app_origin=ORIGIN, route_pattern=ROUTE, viewport_hash="vp-1")
        assert is_budget_error(exc_info.value) is True
        assert r_blocked.last_stats is not None
        assert r_blocked.last_stats.tier3_calls == 0
        assert vision_calls == 0

        # With $0.05 budget and $0.02 per call, Tier 3 succeeds twice and fails on 3rd.
        r_paid = CulModalityRouter(
            store,
            bridge,
            scheduler_paid,
            a11y_handler=_miss_a11y,
            dom_handler=_miss_dom,
            vision_handler=vision_ok,
            tier3_estimated_cost_usd=0.02,
        )
        assert r_paid.route("V1", app_origin=ORIGIN, route_pattern=ROUTE, viewport_hash="vp-1").success is True
        assert r_paid.route("V2", app_origin=ORIGIN, route_pattern=ROUTE, viewport_hash="vp-1").success is True
        assert scheduler_paid.remaining_paid_budget_usd == pytest.approx(0.01)

        with pytest.raises(BudgetExhaustedError):
            r_paid.route("V3", app_origin=ORIGIN, route_pattern=ROUTE, viewport_hash="vp-1")
        assert vision_calls == 2
    finally:
        bridge.close()
        scheduler_zero.close()
        scheduler_paid.close()
        store.close()


# ---------------------------------------------------------------------------
# Additional Unit Tests
# ---------------------------------------------------------------------------


def test_bm25f_column_weights_ordering(tmp_path) -> None:
    store = ElementStore(tmp_path / "bm25.db")
    try:
        token = "targettoken"
        store.upsert(
            ORIGIN, ROUTE, "in-text",
            role_tag="generic", attrs="class=plain", visible_text=token,
            viewport_hash="vp-1",
        )
        store.upsert(
            ORIGIN, ROUTE, "in-attrs",
            role_tag="generic", attrs=f"name={token}", visible_text="plain",
            viewport_hash="vp-1",
        )
        store.upsert(
            ORIGIN, ROUTE, "in-role",
            role_tag=token, attrs="class=plain", visible_text="plain",
            viewport_hash="vp-1",
        )

        hits = store.search(token, app_origin=ORIGIN, route_pattern=ROUTE, limit=5)
        assert [h.record.element_key for h in hits] == ["in-role", "in-attrs", "in-text"]
        assert hits[0].bm25_score > hits[1].bm25_score > hits[2].bm25_score
    finally:
        store.close()


def test_clarity_gate_sqrt_gap_top2(tmp_path) -> None:
    store = ElementStore(tmp_path / "clarity.db")
    try:
        # Single hit -> clarity 1.0
        store.upsert(
            ORIGIN, ROUTE, "solo",
            role_tag="button", attrs="", visible_text="UniqueSoloToken",
            viewport_hash="vp-1",
        )
        solo_hits = store.search("UniqueSoloToken", app_origin=ORIGIN, route_pattern=ROUTE)
        assert len(solo_hits) == 1
        assert solo_hits[0].gap_top2 == pytest.approx(1.0)
        assert solo_hits[0].clarity_score == pytest.approx(1.0)

        # Exact tie -> clarity 0.0
        store.upsert(
            ORIGIN, ROUTE, "tie-a",
            role_tag="button", attrs="kind=dup", visible_text="TieToken",
            viewport_hash="vp-1",
        )
        store.upsert(
            ORIGIN, ROUTE, "tie-b",
            role_tag="button", attrs="kind=dup", visible_text="TieToken",
            viewport_hash="vp-1",
        )
        tie_hits = store.search("TieToken", app_origin=ORIGIN, route_pattern=ROUTE)
        assert len(tie_hits) >= 2
        assert tie_hits[0].gap_top2 == pytest.approx(0.0)
        assert tie_hits[0].clarity_score == pytest.approx(0.0)

        # Distinct scores -> sqrt((s1 - s2) / s1)
        store.upsert(
            ORIGIN, ROUTE, "strong",
            role_tag="DistinctToken", attrs="", visible_text="x",
            viewport_hash="vp-1",
        )
        store.upsert(
            ORIGIN, ROUTE, "weak",
            role_tag="div", attrs="", visible_text="DistinctToken",
            viewport_hash="vp-1",
        )
        dist_hits = store.search("DistinctToken", app_origin=ORIGIN, route_pattern=ROUTE)
        assert len(dist_hits) >= 2
        s1, s2 = dist_hits[0].bm25_score, dist_hits[1].bm25_score
        expected = math.sqrt((s1 - s2) / s1)
        assert dist_hits[0].clarity_score == pytest.approx(expected)
    finally:
        store.close()


def test_circuit_breaker_lifecycle(tmp_path) -> None:
    scheduler = PoolScheduler(
        tmp_path / "cb.db",
        circuit_breaker_threshold=2,
        circuit_breaker_cooldown_sec=0.05,
    )
    try:
        assert scheduler.circuit_state(ORIGIN) == "CLOSED"
        assert scheduler.check_circuit(ORIGIN) == "CLOSED"

        assert scheduler.record_app_failure(ORIGIN) == "CLOSED"
        assert scheduler.record_app_failure(ORIGIN) == "OPEN"

        with pytest.raises(CulError) as exc_info:
            scheduler.check_circuit(ORIGIN)
        assert exc_info.value.code == "CIRCUIT_OPEN"

        time.sleep(0.06)
        assert scheduler.check_circuit(ORIGIN) == "HALF_OPEN"

        # Failure in HALF_OPEN returns to OPEN
        assert scheduler.record_app_failure(ORIGIN) == "OPEN"
        time.sleep(0.06)
        assert scheduler.check_circuit(ORIGIN) == "HALF_OPEN"

        # Success in HALF_OPEN closes circuit
        scheduler.record_app_success(ORIGIN)
        assert scheduler.circuit_state(ORIGIN) == "CLOSED"
        assert scheduler.check_circuit(ORIGIN) == "CLOSED"
    finally:
        scheduler.close()


def test_tier3_semaphore_isolation_no_head_of_line_blocking(tmp_path) -> None:
    scheduler = PoolScheduler(
        tmp_path / "iso.db",
        tier0_2_slots=100,
        tier3_vision_slots=2,
        paid_budget_usd=1.0,
    )
    try:
        held = threading.Barrier(2)
        release = threading.Event()

        def slow_vision() -> str:
            held.wait(timeout=5.0)
            release.wait(timeout=5.0)
            return "vision-done"

        t1 = threading.Thread(
            target=lambda: scheduler.execute("v1", ORIGIN, 3, slow_vision, estimated_cost_usd=0.01)
        )
        t2 = threading.Thread(
            target=lambda: scheduler.execute("v2", ORIGIN, 3, slow_vision, estimated_cost_usd=0.01)
        )
        t1.start()
        t2.start()

        deadline = time.monotonic() + 5.0
        while scheduler.stats()["tier3_in_use"] < 2 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert scheduler.stats()["tier3_in_use"] == 2

        # Tier 0-2 calls complete promptly despite saturated Tier-3 pool.
        t0 = time.perf_counter()
        for tier in (0, 1, 2):
            assert scheduler.execute(f"fast-{tier}", ORIGIN, tier, lambda t=tier: t) == tier
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
            assert elapsed_ms < 500.0

        release.set()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)
        assert not t1.is_alive() and not t2.is_alive()
    finally:
        release.set()
        scheduler.close()


def test_modality_router_adapters_bridge(tmp_path) -> None:
    store = ElementStore(tmp_path / "bridge_adapters.db")
    scheduler = PoolScheduler(tmp_path / "sched.db", paid_budget_usd=1.0)
    bridge = _make_bridge()
    try:
        _seed_element(store, viewport_hash="vp-1", visible_text="CachedSubmit")
        tier0_calls = 0
        vision_calls = 0
        raise_auth_for_action = "AuthAction"

        def tier0_exec(hit: Any, params: dict[str, Any]) -> dict[str, Any]:
            nonlocal tier0_calls
            tier0_calls += 1
            return {"ok": True, "tier": 0}

        def a11y_exec(
            query: str,
            origin: str,
            route: str,
            viewport_hash: str,
            params: dict[str, Any],
        ) -> Any:
            if query == raise_auth_for_action:
                raise AuthGateError("auth required")
            raise TransientUIError("a11y miss")

        def dom_exec(
            query: str,
            origin: str,
            route: str,
            viewport_hash: str,
            params: dict[str, Any],
        ) -> Any:
            raise TransientUIError("dom miss")

        def vision_exec(
            query: str,
            origin: str,
            route: str,
            viewport_hash: str,
            params: dict[str, Any],
        ) -> dict[str, Any]:
            nonlocal vision_calls
            vision_calls += 1
            return {"ok": True, "tier": 3, "query": query}

        cul_router = CulModalityRouter(
            store,
            bridge,
            scheduler,
            tier0_executor=tier0_exec,
            a11y_handler=a11y_exec,
            dom_handler=dom_exec,
            vision_handler=vision_exec,
            tier3_estimated_cost_usd=0.02,
        )
        adapters = make_modality_router_adapters(
            cul_router,
            default_origin=ORIGIN,
            default_route_pattern=ROUTE,
            default_viewport_hash="vp-1",
        )
        router = ModalityRouter(adapters=adapters)

        # 1) Tier 0-2 hit via BROWSER_DOM_UIA with cost_units == 0.0 and no Tier-3 call
        receipt_hit = router.route(ModalityRouteRequest(task_id="t-hit", action="CachedSubmit"))
        assert receipt_hit.success is True
        assert receipt_hit.modality_selected == ModalityTier.BROWSER_DOM_UIA.value
        assert receipt_hit.cost_units == 0.0
        assert vision_calls == 0

        # 2) Escalation from BROWSER_DOM_UIA to CUL_DIRTY_TILE_VISION without double-calling Tier 0
        tier0_before = tier0_calls
        receipt_esc = router.route(ModalityRouteRequest(task_id="t-esc", action="OnlyVision"))
        assert receipt_esc.success is True
        assert receipt_esc.modality_selected == ModalityTier.CUL_DIRTY_TILE_VISION.value
        assert vision_calls == 1
        assert tier0_calls == tier0_before

        # 3) Terminal error in BROWSER_DOM_UIA latches for task_id and blocks Tier 3
        receipt_auth = router.route(ModalityRouteRequest(task_id="t-term", action=raise_auth_for_action))
        assert receipt_auth.success is False
        assert vision_calls == 1  # unchanged!

        # No latch leak to a different task_id
        receipt_other = router.route(ModalityRouteRequest(task_id="t-other", action="OnlyVision"))
        assert receipt_other.success is True
        assert receipt_other.modality_selected == ModalityTier.CUL_DIRTY_TILE_VISION.value
        assert vision_calls == 2
    finally:
        bridge.close()
        scheduler.close()
        store.close()


def test_modality_router_adapters_budget_exceeded(tmp_path) -> None:
    store = ElementStore(tmp_path / "bridge_budget.db")
    scheduler = PoolScheduler(tmp_path / "sched_zero.db", paid_budget_usd=0.0)
    bridge = _make_bridge()
    try:
        def _miss_a11y(q: str, o: str, r: str, v: str, p: dict[str, Any]) -> Any:
            raise TransientUIError("a11y miss")

        def _miss_dom(q: str, o: str, r: str, v: str, p: dict[str, Any]) -> Any:
            raise TransientUIError("dom miss")

        cul_router = CulModalityRouter(
            store,
            bridge,
            scheduler,
            a11y_handler=_miss_a11y,
            dom_handler=_miss_dom,
            vision_handler=lambda q, o, r, v, p: {"ok": True},
            tier3_estimated_cost_usd=0.02,
        )
        adapters = make_modality_router_adapters(
            cul_router,
            default_origin=ORIGIN,
            default_route_pattern=ROUTE,
            default_viewport_hash="vp-1",
        )
        router = ModalityRouter(adapters=adapters)
        receipt = router.route(ModalityRouteRequest(task_id="t-zero", action="NeedsVision"))
        assert receipt.success is False
        vision_steps = [
            step for step in receipt.escalation_chain
            if step["tier"] == ModalityTier.CUL_DIRTY_TILE_VISION.value
        ]
        assert len(vision_steps) == 1
        assert vision_steps[0]["outcome"] == ModalityOutcome.BUDGET_EXCEEDED.value
    finally:
        bridge.close()
        scheduler.close()
        store.close()


def test_tier3_vision_tier0_writeback_persists_and_hits_cache(tmp_path) -> None:
    store = ElementStore(tmp_path / "writeback.db")
    scheduler = PoolScheduler(tmp_path / "sched_wb.db", paid_budget_usd=1.0)
    bridge = _make_bridge()
    try:
        vision_calls = 0

        def _miss_a11y(q: str, o: str, r: str, v: str, p: dict[str, Any]) -> Any:
            raise TransientUIError("a11y miss")

        def _miss_dom(q: str, o: str, r: str, v: str, p: dict[str, Any]) -> Any:
            raise TransientUIError("dom miss")

        def _vision_hit(q: str, o: str, r: str, v: str, p: dict[str, Any]) -> dict[str, Any]:
            nonlocal vision_calls
            vision_calls += 1
            return {
                "bbox": [12, 24, 120, 48],
                "label": "SaveChanges",
                "confidence": 0.94,
                "tier0_writeback": True,
                "locator": "#save-changes",
            }

        router = CulModalityRouter(
            store,
            bridge,
            scheduler,
            a11y_handler=_miss_a11y,
            dom_handler=_miss_dom,
            vision_handler=_vision_hit,
            tier3_estimated_cost_usd=0.02,
        )

        res1 = router.route(
            "SaveChanges",
            app_origin=ORIGIN,
            route_pattern=ROUTE,
            viewport_hash="vp-wb",
        )
        assert res1.success is True
        assert res1.selected_tier == CulTier.VISION_FALLBACK
        assert vision_calls == 1

        rec = store.get(ORIGIN, ROUTE, "SaveChanges", viewport_hash="vp-wb")
        assert rec is not None
        assert rec.visible_text == "SaveChanges"
        assert rec.role_tag == "visual_target"
        assert rec.bbox == [12, 24, 120, 48]
        assert rec.locator == "#save-changes"
        assert '"confidence": 0.94' in rec.attrs
        assert '"source": "tier3_vision"' in rec.attrs

        hit = store.lookup_tier0(
            "SaveChanges",
            app_origin=ORIGIN,
            route_pattern=ROUTE,
            viewport_hash="vp-wb",
        )
        assert hit is not None
        assert hit.record.element_key == "SaveChanges"

        # Next route call hits Tier-0 cache directly without invoking Tier-3 vision again.
        res2 = router.route(
            "SaveChanges",
            app_origin=ORIGIN,
            route_pattern=ROUTE,
            viewport_hash="vp-wb",
        )
        assert res2.success is True
        assert res2.selected_tier == CulTier.CACHED_LOCATOR
        assert res2.stats.tier0_calls == 1
        assert res2.stats.tier3_calls == 0
        assert vision_calls == 1
    finally:
        bridge.close()
        scheduler.close()
        store.close()


def test_cul_package_reexports() -> None:
    expected = {
        "CulError",
        "RetryableUIError",
        "StaleLocatorError",
        "TransientUIError",
        "TerminalUIError",
        "AuthGateError",
        "BlockedOriginError",
        "PermissionDeniedError",
        "KillSwitchError",
        "BudgetExhaustedError",
        "BridgeError",
        "BridgeFrameSizeError",
        "BridgeBackpressureError",
        "is_terminal_error",
        "is_retryable_error",
        "is_budget_error",
        "ElementRecord",
        "ElementSearchHit",
        "ElementStore",
        "MAX_MSG_BYTES",
        "DEFAULT_MAX_PENDING",
        "normalize_origin",
        "encode_frame",
        "decode_frame",
        "NativeBridge",
        "TierLease",
        "PoolScheduler",
        "CulTier",
        "CulRouteStats",
        "CulRouteResult",
        "CulModalityRouter",
        "make_modality_router_adapters",
    }
    exported = set(cul_pkg.__all__)
    missing = expected - exported
    assert not missing, f"Missing re-exports in fractalpus.cul.__all__: {sorted(missing)}"
    for name in expected:
        assert hasattr(cul_pkg, name), f"fractalpus.cul missing attribute {name}"
