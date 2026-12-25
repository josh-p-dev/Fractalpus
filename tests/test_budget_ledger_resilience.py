"""Falsifiable acceptance tests for BudgetLedger and CircuitRegistry."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import multiprocessing
from pathlib import Path
import random
import sqlite3
import threading
import time
from typing import Any

import pytest

from fractalpus.budget import (
    BudgetLedger,
    InsufficientBudgetError,
    ReservationNotFoundError,
    ReservationStateError,
)
from fractalpus.infra import (
    CircuitConfig,
    CircuitOpenError,
    CircuitRegistry,
    CircuitState,
    ErrorClass,
    classify_error,
)


class _FakeClock:
    """Thread-safe controllable monotonic clock for deterministic tests."""

    def __init__(self, start: float = 1000.0) -> None:
        self._lock = threading.Lock()
        self._now = float(start)

    def __call__(self) -> float:
        with self._lock:
            return self._now

    def advance(self, seconds: float) -> float:
        with self._lock:
            self._now += float(seconds)
            return self._now


class _HttpStatusError(Exception):
    """Minimal exception carrying HTTP status and optional retry-after hint."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retry_after_s: float | None = None,
    ) -> None:
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code
        if retry_after_s is not None:
            self.retry_after_s = retry_after_s


class _ResponseObj:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


class _WrappedResponseError(Exception):
    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(message)
        self.response = _ResponseObj(status_code)


class _CustomBaseException(BaseException):
    """Non-Exception BaseException used to verify probe release without outcome."""


def _race_worker(
    db_path: str,
    scope_key: str,
    agent_id: str,
    amount: float,
    lease_ttl_s: float,
    barrier: Any,
    out_queue: Any,
) -> None:
    """Module-level picklable worker for Windows-safe spawn multiprocessing."""
    try:
        with BudgetLedger(db_path) as ledger:
            try:
                barrier.wait(timeout=60.0)
            except threading.BrokenBarrierError as exc:
                out_queue.put(("error", f"BrokenBarrierError: {exc}", agent_id))
                return
            try:
                handle = ledger.reserve(agent_id, scope_key, amount, lease_ttl_s=lease_ttl_s)
                out_queue.put(("ok", handle.reservation_id, agent_id))
            except InsufficientBudgetError:
                out_queue.put(("insufficient", "", agent_id))
            except sqlite3.OperationalError as exc:
                out_queue.put(("sqlite_error", repr(exc), agent_id))
            except BaseException as exc:  # pragma: no cover - defensive report
                out_queue.put(("error", f"{type(exc).__name__}: {exc}", agent_id))
    except BaseException as exc:  # pragma: no cover - defensive report
        out_queue.put(("error", f"open_failed {type(exc).__name__}: {exc}", agent_id))


def _make_half_open_registry(
    *,
    name: str = "provider-a",
    half_open_max_calls: int = 1,
    failure_threshold: int = 1,
    timeout_s: float = 10.0,
) -> tuple[CircuitRegistry, _FakeClock]:
    clock = _FakeClock()
    registry = CircuitRegistry(clock=clock, rng=random.Random(0))
    registry.register(
        name,
        CircuitConfig(
            failure_threshold=failure_threshold,
            timeout_s=timeout_s,
            half_open_max_calls=half_open_max_calls,
            success_threshold=1,
        ),
    )
    for _ in range(failure_threshold):
        registry.record_failure(name, ErrorClass.TRANSIENT)
    assert registry.state(name) is CircuitState.OPEN
    clock.advance(timeout_s + 0.01)
    return registry, clock


# ---------------------------------------------------------------------------
# (1) 100-Process Race Test
# ---------------------------------------------------------------------------


def test_100_process_race_respects_cap_without_busy_errors(tmp_path: Path) -> None:
    db_path = tmp_path / "race_ledger.db"
    scope = "team:race"
    n_workers = 100
    per_worker_usd = 0.02
    cap_usd = 1.00

    with BudgetLedger(db_path) as ledger:
        ledger.set_cap(scope, cap_usd)

    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(n_workers)
    out_queue = ctx.Queue()

    procs = [
        ctx.Process(
            target=_race_worker,
            args=(str(db_path), scope, f"agent-{i}", per_worker_usd, 120.0, barrier, out_queue),
            name=f"budget-race-{i}",
        )
        for i in range(n_workers)
    ]

    try:
        for proc in procs:
            proc.start()
        for proc in procs:
            proc.join(timeout=90.0)
            if proc.is_alive():
                proc.terminate()
                proc.join(timeout=5.0)
                pytest.fail(f"Worker process {proc.name} did not exit within timeout")
    finally:
        for proc in procs:
            if proc.is_alive():
                proc.terminate()
                proc.join(timeout=2.0)

    exit_codes = [proc.exitcode for proc in procs]
    assert all(code == 0 for code in exit_codes), f"Non-zero worker exit codes: {exit_codes}"

    results: list[tuple[str, str, str]] = []
    for _ in range(n_workers):
        results.append(out_queue.get(timeout=5.0))
    out_queue.close()
    out_queue.join_thread()

    ok_ids = [payload for status, payload, _ in results if status == "ok"]
    insufficient = [agent for status, _, agent in results if status == "insufficient"]
    sqlite_errors = [payload for status, payload, _ in results if status == "sqlite_error"]
    other_errors = [payload for status, payload, _ in results if status == "error"]

    assert sqlite_errors == [], f"Unexpected SQLite busy/operational errors: {sqlite_errors}"
    assert other_errors == [], f"Unexpected worker errors: {other_errors}"
    assert len(ok_ids) + len(insufficient) == n_workers
    assert len(ok_ids) >= 1
    assert len(insufficient) >= 1

    with BudgetLedger(db_path) as ledger:
        snap = ledger.snapshot(scope)
        assert snap.spent_usd + snap.active_reserved_usd == pytest.approx(cap_usd, abs=1e-9)
        assert snap.available_usd == pytest.approx(0.0, abs=1e-9)

        for res_id in ok_ids:
            ledger.commit(res_id, per_worker_usd)

        assert ledger.current_spend(scope) == pytest.approx(cap_usd, abs=1e-9)
        assert ledger.active_reserved(scope) == pytest.approx(0.0, abs=1e-9)


# ---------------------------------------------------------------------------
# (2) Single-Count Invariant (incl. Window Rollovers, Duplicate Commit, Deltas)
# ---------------------------------------------------------------------------


def test_single_count_invariant_single_window(tmp_path: Path) -> None:
    db_path = tmp_path / "single_window.db"
    scope = "team:single"

    with BudgetLedger(db_path, default_cap_usd=10.0) as ledger:
        for i in range(20):
            handle = ledger.reserve(f"agent-{i}", scope, 0.05)
            receipt = ledger.commit(handle.reservation_id, 0.05)
            assert receipt.overage_usd == pytest.approx(0.0, abs=1e-9)
            assert receipt.refund_usd == pytest.approx(0.0, abs=1e-9)

        assert ledger.current_spend(scope) == pytest.approx(1.00, abs=1e-9)
        assert ledger.active_reserved(scope) == pytest.approx(0.0, abs=1e-9)


def test_single_count_invariant_across_window_rollovers(tmp_path: Path) -> None:
    db_path = tmp_path / "window_rollover.db"
    scope = "team:windowed"

    with BudgetLedger(db_path) as ledger:
        ledger.set_cap(scope, 1.00, window_seconds=10.0)

        t_win1 = 100.0
        for i in range(10):
            handle = ledger.reserve(f"agent-w1-{i}", scope, 0.05, now=t_win1)
            ledger.commit(handle.reservation_id, 0.05, now=t_win1)

        t_win2 = 110.0
        for i in range(10):
            handle = ledger.reserve(f"agent-w2-{i}", scope, 0.05, now=t_win2)
            ledger.commit(handle.reservation_id, 0.05, now=t_win2)

        assert ledger.current_spend(scope, now=t_win1) == pytest.approx(0.50, abs=1e-9)
        assert ledger.current_spend(scope, now=t_win2) == pytest.approx(0.50, abs=1e-9)
        assert ledger.current_spend(scope, now=120.0) == pytest.approx(0.0, abs=1e-9)
        assert ledger.current_spend(scope, include_all_windows=True) == pytest.approx(
            1.00, abs=1e-9
        )


def test_duplicate_commit_rejected_without_double_counting(tmp_path: Path) -> None:
    db_path = tmp_path / "dup_commit.db"
    scope = "team:dup"

    with BudgetLedger(db_path, default_cap_usd=1.00) as ledger:
        handle = ledger.reserve("agent-1", scope, 0.25)
        ledger.commit(handle.reservation_id, 0.25)

        with pytest.raises(ReservationStateError):
            ledger.commit(handle.reservation_id, 0.25)

        assert ledger.current_spend(scope) == pytest.approx(0.25, abs=1e-9)
        assert ledger.active_reserved(scope) == pytest.approx(0.0, abs=1e-9)


def test_commit_overage_and_refund_deltas(tmp_path: Path) -> None:
    db_path = tmp_path / "deltas.db"
    scope = "team:deltas"

    with BudgetLedger(db_path, default_cap_usd=2.00) as ledger:
        h_refund = ledger.reserve("agent-1", scope, 0.40)
        r_refund = ledger.commit(h_refund.reservation_id, 0.15)
        assert r_refund.estimated_usd == pytest.approx(0.40, abs=1e-9)
        assert r_refund.actual_usd == pytest.approx(0.15, abs=1e-9)
        assert r_refund.refund_usd == pytest.approx(0.25, abs=1e-9)
        assert r_refund.overage_usd == pytest.approx(0.0, abs=1e-9)
        assert r_refund.spent_usd_after == pytest.approx(0.15, abs=1e-9)

        h_over = ledger.reserve("agent-2", scope, 0.20)
        r_over = ledger.commit(h_over.reservation_id, 0.35)
        assert r_over.estimated_usd == pytest.approx(0.20, abs=1e-9)
        assert r_over.actual_usd == pytest.approx(0.35, abs=1e-9)
        assert r_over.overage_usd == pytest.approx(0.15, abs=1e-9)
        assert r_over.refund_usd == pytest.approx(0.0, abs=1e-9)
        assert r_over.spent_usd_after == pytest.approx(0.50, abs=1e-9)

        assert ledger.current_spend(scope) == pytest.approx(0.50, abs=1e-9)


def test_invalid_state_transitions_and_missing_reservation(tmp_path: Path) -> None:
    db_path = tmp_path / "invalid_states.db"
    scope = "team:states"

    with BudgetLedger(db_path, default_cap_usd=1.00) as ledger:
        with pytest.raises(ReservationNotFoundError):
            ledger.commit("does-not-exist", 0.10)
        with pytest.raises(ReservationNotFoundError):
            ledger.rollback("does-not-exist")

        h_rb = ledger.reserve("agent-1", scope, 0.10)
        assert ledger.rollback(h_rb.reservation_id, reason="cancelled") is True
        with pytest.raises(ReservationStateError):
            ledger.commit(h_rb.reservation_id, 0.10)

        h_cm = ledger.reserve("agent-2", scope, 0.10)
        ledger.commit(h_cm.reservation_id, 0.10)
        with pytest.raises(ReservationStateError):
            ledger.rollback(h_cm.reservation_id)


# ---------------------------------------------------------------------------
# (3) Lease Reaping & Context Manager Auto-Rollback
# ---------------------------------------------------------------------------


def test_abandoned_leases_reaped_and_balance_recovered(tmp_path: Path) -> None:
    db_path = tmp_path / "reap.db"
    scope = "team:reap"

    with BudgetLedger(db_path, default_cap_usd=1.00) as ledger:
        for i in range(5):
            ledger.reserve(f"abandoned-{i}", scope, 0.20, lease_ttl_s=0.1)

        with pytest.raises(InsufficientBudgetError):
            ledger.reserve("overflow", scope, 0.01, lease_ttl_s=1.0)

        time.sleep(0.2)
        reaped = ledger.reap_expired(scope)
        assert reaped == 5

        snap = ledger.snapshot(scope)
        assert snap.active_reserved_usd == pytest.approx(0.0, abs=1e-9)
        assert snap.spent_usd == pytest.approx(0.0, abs=1e-9)
        assert snap.available_usd == pytest.approx(1.00, abs=1e-9)

        recovered = ledger.reserve("fresh-agent", scope, 1.00, lease_ttl_s=10.0)
        assert recovered.estimated_usd == pytest.approx(1.00, abs=1e-9)


def test_sync_lease_auto_rollback_on_uncommitted_and_exception_exit(tmp_path: Path) -> None:
    db_path = tmp_path / "sync_lease.db"
    scope = "team:sync_lease"

    with BudgetLedger(db_path, default_cap_usd=1.00) as ledger:
        with ledger.sync_lease("agent-1", scope, 0.50):
            assert ledger.active_reserved(scope) == pytest.approx(0.50, abs=1e-9)
        assert ledger.active_reserved(scope) == pytest.approx(0.0, abs=1e-9)
        assert ledger.current_spend(scope) == pytest.approx(0.0, abs=1e-9)

        with pytest.raises(RuntimeError, match="boom"):
            with ledger.sync_lease("agent-2", scope, 0.50):
                assert ledger.active_reserved(scope) == pytest.approx(0.50, abs=1e-9)
                raise RuntimeError("boom")
        assert ledger.active_reserved(scope) == pytest.approx(0.0, abs=1e-9)
        assert ledger.current_spend(scope) == pytest.approx(0.0, abs=1e-9)

        with ledger.sync_lease("agent-3", scope, 0.30) as ctx:
            ctx.commit(0.25)
        assert ledger.active_reserved(scope) == pytest.approx(0.0, abs=1e-9)
        assert ledger.current_spend(scope) == pytest.approx(0.25, abs=1e-9)


def test_async_lease_auto_rollback_on_uncommitted_and_exception_exit(tmp_path: Path) -> None:
    db_path = tmp_path / "async_lease.db"
    scope = "team:async_lease"

    async def _run() -> None:
        with BudgetLedger(db_path, default_cap_usd=1.00) as ledger:
            async with ledger.lease("agent-1", scope, 0.50):
                assert ledger.active_reserved(scope) == pytest.approx(0.50, abs=1e-9)
            assert ledger.active_reserved(scope) == pytest.approx(0.0, abs=1e-9)
            assert ledger.current_spend(scope) == pytest.approx(0.0, abs=1e-9)

            with pytest.raises(RuntimeError, match="async boom"):
                async with ledger.lease("agent-2", scope, 0.50):
                    assert ledger.active_reserved(scope) == pytest.approx(0.50, abs=1e-9)
                    raise RuntimeError("async boom")
            assert ledger.active_reserved(scope) == pytest.approx(0.0, abs=1e-9)

            with pytest.raises(asyncio.CancelledError):
                async with ledger.lease("agent-3", scope, 0.50):
                    raise asyncio.CancelledError()
            assert ledger.active_reserved(scope) == pytest.approx(0.0, abs=1e-9)

            async with ledger.lease("agent-4", scope, 0.40) as ctx:
                ctx.commit(0.35)
            assert ledger.active_reserved(scope) == pytest.approx(0.0, abs=1e-9)
            assert ledger.current_spend(scope) == pytest.approx(0.35, abs=1e-9)

    asyncio.run(_run())


def test_rollback_is_idempotent(tmp_path: Path) -> None:
    db_path = tmp_path / "idempotent_rollback.db"
    scope = "team:idemp"

    with BudgetLedger(db_path, default_cap_usd=1.00) as ledger:
        handle = ledger.reserve("agent-1", scope, 0.25)
        assert ledger.rollback(handle.reservation_id, reason="first") is True
        assert ledger.rollback(handle.reservation_id, reason="second") is False

        exp_handle = ledger.reserve("agent-2", scope, 0.25, lease_ttl_s=0.05)
        time.sleep(0.1)
        assert ledger.reap_expired(scope) == 1
        assert ledger.rollback(exp_handle.reservation_id, reason="after-expiry") is False


# ---------------------------------------------------------------------------
# (4) 429 Non-Permanent Recovery, Single Timeout & Classification / Presets
# ---------------------------------------------------------------------------


def test_rate_limit_429_exponential_backoff_auto_recovery_and_key_isolation() -> None:
    clock = _FakeClock()
    registry = CircuitRegistry(clock=clock, rng=random.Random(42))
    breaker = registry.register(
        "llm",
        CircuitConfig(
            failure_threshold=5,
            timeout_s=30.0,
            rate_limit_base_backoff_s=2.0,
            rate_limit_max_backoff_s=10.0,
            rate_limit_jitter_ratio=0.2,
        ),
    )

    # First 429 without Retry-After -> cooldown in [2.0, 2.4]
    breaker.record_failure(ErrorClass.RATE_LIMIT, key="key-a")
    assert breaker.is_permanently_failed(key="key-a") is False
    assert breaker.state() is CircuitState.CLOSED

    with pytest.raises(CircuitOpenError) as exc1:
        breaker.acquire(key="key-a")
    assert exc1.value.permanently_failed is False
    assert 2.0 <= exc1.value.retry_after_s <= 2.4

    # Other key is completely isolated
    other_permit = breaker.acquire(key="key-b")
    breaker.record_success(key="key-b", permit=other_permit)

    # Second 429 escalates exponentially -> raw=4.0, jittered in [4.0, 4.8]
    breaker.record_failure(ErrorClass.RATE_LIMIT, key="key-a")
    with pytest.raises(CircuitOpenError) as exc2:
        breaker.acquire(key="key-a")
    assert exc2.value.permanently_failed is False
    assert 4.0 <= exc2.value.retry_after_s <= 4.8
    assert exc2.value.retry_after_s > exc1.value.retry_after_s

    # Explicit Retry-After larger than backoff is honored
    breaker.record_failure(ErrorClass.RATE_LIMIT, key="key-a", retry_after_s=15.0)
    with pytest.raises(CircuitOpenError) as exc3:
        breaker.acquire(key="key-a")
    assert exc3.value.permanently_failed is False
    assert exc3.value.retry_after_s == pytest.approx(15.0, abs=1e-9)

    # Auto-recovers once cooldown elapses
    clock.advance(15.01)
    recovered = breaker.acquire(key="key-a")
    breaker.record_success(key="key-a", permit=recovered)
    assert breaker.is_permanently_failed(key="key-a") is False

    # Circuit-level (no key) 429 also auto-recovers without permanent failure
    breaker.record_failure(ErrorClass.RATE_LIMIT)
    assert breaker.is_permanently_failed() is False
    with pytest.raises(CircuitOpenError) as exc_global:
        breaker.acquire()
    assert exc_global.value.permanently_failed is False
    clock.advance(exc_global.value.retry_after_s + 0.01)
    global_permit = breaker.acquire()
    breaker.record_success(permit=global_permit)


def test_single_transient_timeout_keeps_breaker_closed() -> None:
    clock = _FakeClock()
    registry = CircuitRegistry(clock=clock)
    breaker = registry.register("tool", CircuitConfig(failure_threshold=5, timeout_s=30.0))

    with pytest.raises(TimeoutError):
        breaker.call(lambda: (_ for _ in ()).throw(TimeoutError("single timeout")))

    snap = breaker.snapshot()
    assert snap.state is CircuitState.CLOSED
    assert snap.consecutive_failures == 1
    assert snap.permanently_failed is False

    for _ in range(4):
        breaker.record_failure(ErrorClass.TRANSIENT)
    assert breaker.state() is CircuitState.OPEN
    assert breaker.is_permanently_failed() is False


def test_permanent_error_quarantines_key_immediately() -> None:
    clock = _FakeClock()
    registry = CircuitRegistry(clock=clock)
    breaker = registry.register("llm", CircuitConfig.for_provider())

    breaker.record_failure(ErrorClass.PERMANENT, key="bad-key")
    assert breaker.is_permanently_failed(key="bad-key") is True
    assert breaker.is_permanently_failed(key="good-key") is False

    with pytest.raises(CircuitOpenError) as exc_info:
        breaker.acquire(key="bad-key")
    assert exc_info.value.permanently_failed is True

    # Healthy key remains unaffected
    permit = breaker.acquire(key="good-key")
    breaker.record_success(key="good-key", permit=permit)

    # Explicit reset clears quarantine on bad-key
    breaker.reset(key="bad-key")
    assert breaker.is_permanently_failed(key="bad-key") is False
    breaker.record_success(key="bad-key", permit=breaker.acquire(key="bad-key"))


def test_circuit_config_presets_and_classify_error_mappings() -> None:
    provider_cfg = CircuitConfig.for_provider()
    assert provider_cfg.timeout_s == 300.0
    assert provider_cfg.half_open_max_calls == 1
    assert provider_cfg.permanent_threshold == 10
    assert provider_cfg.failure_threshold == 5

    op_cfg = CircuitConfig.for_operation()
    assert op_cfg.timeout_s == 30.0
    assert op_cfg.half_open_max_calls == 3
    assert op_cfg.permanent_threshold is None
    assert op_cfg.failure_threshold == 5

    assert classify_error(status_code=429) is ErrorClass.RATE_LIMIT
    assert classify_error(_HttpStatusError("throttled", status_code=429)) is ErrorClass.RATE_LIMIT
    assert classify_error(_WrappedResponseError("slow down", 429)) is ErrorClass.RATE_LIMIT
    assert classify_error(RuntimeError("HTTP 429 Too Many Requests")) is ErrorClass.RATE_LIMIT
    assert (
        classify_error(RuntimeError("429 insufficient_quota rate limit"))
        is ErrorClass.RATE_LIMIT
    )

    for perm_code in (401, 402, 403):
        assert classify_error(status_code=perm_code) is ErrorClass.PERMANENT
    assert classify_error(RuntimeError("Invalid API key provided")) is ErrorClass.PERMANENT
    assert classify_error(RuntimeError("billing account suspended")) is ErrorClass.PERMANENT

    for trans_code in (408, 500, 502, 503, 504):
        assert classify_error(status_code=trans_code) is ErrorClass.TRANSIENT
    assert classify_error(TimeoutError("timed out")) is ErrorClass.TRANSIENT
    assert classify_error(asyncio.TimeoutError("async timeout")) is ErrorClass.TRANSIENT
    assert classify_error(ConnectionError("reset by peer")) is ErrorClass.TRANSIENT


# ---------------------------------------------------------------------------
# (5) Half-Open Probe Cap (100 Concurrent Callers)
# ---------------------------------------------------------------------------


def test_half_open_probe_cap_100_threads() -> None:
    name = "probe-threads"
    registry, _ = _make_half_open_registry(name=name, half_open_max_calls=1)

    n_callers = 100
    start_barrier = threading.Barrier(n_callers)
    release_probe = threading.Event()
    probe_entered = threading.Event()

    def _worker() -> str:
        start_barrier.wait(timeout=10.0)
        try:
            with registry.guard(name):
                probe_entered.set()
                release_probe.wait(timeout=10.0)
                return "admitted"
        except CircuitOpenError as exc:
            assert exc.state is CircuitState.HALF_OPEN
            return "rejected"

    with ThreadPoolExecutor(max_workers=n_callers) as pool:
        futures = [pool.submit(_worker) for _ in range(n_callers)]
        assert probe_entered.wait(timeout=10.0)
        # Allow the other 99 threads to hit acquire() while probe is held open.
        time.sleep(0.05)
        release_probe.set()
        outcomes = [f.result(timeout=10.0) for f in futures]

    assert outcomes.count("admitted") == 1
    assert outcomes.count("rejected") == 99
    assert registry.state(name) is CircuitState.CLOSED
    assert registry.snapshot(name).half_open_in_flight == 0


def test_half_open_probe_cap_100_async_callers() -> None:
    name = "probe-async"
    registry, _ = _make_half_open_registry(name=name, half_open_max_calls=1)

    async def _run() -> list[str]:
        release_probe = asyncio.Event()
        probe_entered = asyncio.Event()

        async def _caller() -> str:
            try:
                async with registry.aguard(name):
                    probe_entered.set()
                    await release_probe.wait()
                    return "admitted"
            except CircuitOpenError as exc:
                assert exc.state is CircuitState.HALF_OPEN
                return "rejected"

        tasks = [asyncio.create_task(_caller()) for _ in range(100)]
        await asyncio.wait_for(probe_entered.wait(), timeout=5.0)
        await asyncio.sleep(0)
        release_probe.set()
        return await asyncio.gather(*tasks)

    outcomes = asyncio.run(_run())
    assert outcomes.count("admitted") == 1
    assert outcomes.count("rejected") == 99
    assert registry.state(name) is CircuitState.CLOSED
    assert registry.snapshot(name).half_open_in_flight == 0


def test_half_open_probe_cap_100_mixed_sync_and_async() -> None:
    name = "probe-mixed"
    registry, _ = _make_half_open_registry(name=name, half_open_max_calls=1)

    sync_count = 50
    async_count = 50
    gate = threading.Event()
    release_probe = threading.Event()
    probe_entered = threading.Event()

    def _sync_worker() -> str:
        gate.wait(timeout=10.0)
        try:
            with registry.guard(name):
                probe_entered.set()
                release_probe.wait(timeout=10.0)
                return "admitted"
        except CircuitOpenError as exc:
            assert exc.state is CircuitState.HALF_OPEN
            return "rejected"

    def _run_async_batch() -> list[str]:
        async def _batch() -> list[str]:
            async def _caller() -> str:
                try:
                    async with registry.aguard(name):
                        probe_entered.set()
                        while not release_probe.is_set():
                            await asyncio.sleep(0.002)
                        return "admitted"
                except CircuitOpenError as exc:
                    assert exc.state is CircuitState.HALF_OPEN
                    return "rejected"

            gate.wait(timeout=10.0)
            tasks = [asyncio.create_task(_caller()) for _ in range(async_count)]
            return await asyncio.gather(*tasks)

        return asyncio.run(_batch())

    with ThreadPoolExecutor(max_workers=sync_count + 1) as pool:
        sync_futures = [pool.submit(_sync_worker) for _ in range(sync_count)]
        async_future = pool.submit(_run_async_batch)
        time.sleep(0.05)
        gate.set()
        assert probe_entered.wait(timeout=10.0)
        time.sleep(0.05)
        release_probe.set()

        outcomes = [f.result(timeout=10.0) for f in sync_futures]
        outcomes.extend(async_future.result(timeout=10.0))

    assert len(outcomes) == sync_count + async_count
    assert outcomes.count("admitted") == 1
    assert outcomes.count("rejected") == 99
    assert registry.state(name) is CircuitState.CLOSED
    assert registry.snapshot(name).half_open_in_flight == 0


def test_half_open_probe_slot_released_on_cancel_and_exception() -> None:
    name = "probe-release"
    registry, clock = _make_half_open_registry(name=name, half_open_max_calls=1, timeout_s=10.0)

    # CancelledError in async aguard releases slot without closing or re-opening
    async def _cancel_probe() -> None:
        with pytest.raises(asyncio.CancelledError):
            async with registry.aguard(name):
                raise asyncio.CancelledError()

    asyncio.run(_cancel_probe())
    snap_after_cancel = registry.snapshot(name)
    assert snap_after_cancel.state is CircuitState.HALF_OPEN
    assert snap_after_cancel.half_open_in_flight == 0

    # Custom BaseException in sync guard releases slot without outcome
    with pytest.raises(_CustomBaseException):
        with registry.guard(name):
            raise _CustomBaseException("abort")
    snap_after_base_exc = registry.snapshot(name)
    assert snap_after_base_exc.state is CircuitState.HALF_OPEN
    assert snap_after_base_exc.half_open_in_flight == 0

    # Standard Exception inside half-open probe records failure and re-opens cleanly
    with pytest.raises(TimeoutError):
        with registry.guard(name):
            raise TimeoutError("probe failed")
    snap_after_fail = registry.snapshot(name)
    assert snap_after_fail.state is CircuitState.OPEN
    assert snap_after_fail.half_open_in_flight == 0

    # After another cooldown, a fresh probe can close the circuit
    clock.advance(10.01)
    with registry.guard(name):
        pass
    assert registry.state(name) is CircuitState.CLOSED
    assert registry.snapshot(name).half_open_in_flight == 0


# ---------------------------------------------------------------------------
# (6) Regression Tests: BudgetLedger & CircuitRegistry Hardening
# ---------------------------------------------------------------------------


def test_persisted_cap_cannot_be_raised_by_override(tmp_path: Path) -> None:
    db_path = tmp_path / "cap_override.db"
    with BudgetLedger(db_path) as ledger:
        ledger.set_cap("s", 1.0)
        with pytest.raises(InsufficientBudgetError):
            ledger.reserve("agent-1", "s", 2.0, cap_usd=2.0)
        # Lowering override is still enforced
        with pytest.raises(InsufficientBudgetError):
            ledger.reserve("agent-1", "s", 0.6, cap_usd=0.5)
        handle = ledger.reserve("agent-1", "s", 0.5, cap_usd=0.5)
        assert handle.estimated_usd == pytest.approx(0.5)


def test_expired_lease_commit_fails_atomically_without_prior_reap(tmp_path: Path) -> None:
    db_path = tmp_path / "expired_commit.db"
    with BudgetLedger(db_path) as ledger:
        ledger.set_cap("s", 10.0)
        handle = ledger.reserve("agent-1", "s", 2.5, lease_ttl_s=10.0, now=100.0)
        with pytest.raises(ReservationStateError):
            ledger.commit(handle.reservation_id, 2.5, now=110.0)
        assert ledger.current_spend("s", now=110.0) == 0.0
        assert ledger.active_reserved("s", now=110.0) == 0.0
        # State was atomically persisted as EXPIRED, so rollback returns False
        assert ledger.rollback(handle.reservation_id) is False


def test_live_reservation_crossing_window_rollover_before_commit(tmp_path: Path) -> None:
    db_path = tmp_path / "window_rollover.db"
    with BudgetLedger(db_path) as ledger:
        ledger.set_cap("s", 10.0, window_seconds=10.0)
        handle = ledger.reserve("agent-1", "s", 3.0, lease_ttl_s=5.0, now=9.0)
        assert handle.window_id == "w:0"
        receipt = ledger.commit(handle.reservation_id, 2.0, now=10.0)
        assert receipt.window_id == "w:0"
        assert ledger.current_spend("s", now=10.0) == 0.0
        assert ledger.current_spend("s", now=9.0) == pytest.approx(2.0)
        assert ledger.current_spend("s", include_all_windows=True) == pytest.approx(2.0)


def test_persisted_global_window_not_overridden_by_client_default(tmp_path: Path) -> None:
    db_path = tmp_path / "global_window.db"
    with BudgetLedger(db_path, window_seconds=None) as client_a:
        client_a.set_cap("s", 5.0)
    with BudgetLedger(db_path, window_seconds=10.0) as client_b:
        h1 = client_b.reserve("agent-1", "s", 2.0, lease_ttl_s=200.0, now=0.0)
        h2 = client_b.reserve("agent-2", "s", 2.0, lease_ttl_s=200.0, now=100.0)
        assert h1.window_id == "global"
        assert h2.window_id == "global"
        with pytest.raises(InsufficientBudgetError):
            client_b.reserve("agent-3", "s", 1.5, now=100.0)


def test_exact_decimal_cap_rejects_tiny_overspend(tmp_path: Path) -> None:
    db_path = tmp_path / "exact_cap.db"
    with BudgetLedger(db_path) as ledger:
        ledger.set_cap("s", 1.0)
        ledger.reserve("agent-1", "s", 1.0)
        with pytest.raises(InsufficientBudgetError):
            ledger.reserve("agent-2", "s", 1e-12)


def test_time_sampled_after_lock_in_write_txn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "time_after_lock.db"
    events: list[str] = []
    with BudgetLedger(db_path) as ledger:
        ledger.set_cap("s", 10.0)
        orig_run = ledger._run_write_txn

        def _spy_run_write_txn(fn):  # type: ignore[no-untyped-def]
            def _wrapped(conn):  # type: ignore[no-untyped-def]
                events.append("txn_acquired")
                return fn(conn)

            return orig_run(_wrapped)

        def _spy_time() -> float:
            events.append("time_sampled")
            return 100.0

        monkeypatch.setattr(ledger, "_run_write_txn", _spy_run_write_txn)
        monkeypatch.setattr("fractalpus.budget.ledger.time.time", _spy_time)

        handle = ledger.reserve("agent-1", "s", 1.0, lease_ttl_s=10.0)
        assert events[0] == "txn_acquired"
        assert "time_sampled" in events
        assert events.index("txn_acquired") < events.index("time_sampled")
        assert handle.expires_at == pytest.approx(110.0)


def test_async_lease_cancelled_during_acquire_rolls_back_orphan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "async_cancel_orphan.db"

    async def _run() -> None:
        entered_reserve = threading.Event()
        allow_reserve_finish = threading.Event()
        with BudgetLedger(db_path) as ledger:
            ledger.set_cap("s", 10.0)
            orig_reserve = ledger.reserve

            def _blocking_reserve(*args, **kwargs):  # type: ignore[no-untyped-def]
                entered_reserve.set()
                allow_reserve_finish.wait(timeout=5.0)
                return orig_reserve(*args, **kwargs)

            monkeypatch.setattr(ledger, "reserve", _blocking_reserve)

            async def _enter_lease() -> None:
                async with ledger.lease("agent-1", "s", 2.0):
                    pass

            task = asyncio.create_task(_enter_lease())
            assert await asyncio.to_thread(entered_reserve.wait, 5.0)
            task.cancel()
            allow_reserve_finish.set()
            with pytest.raises(asyncio.CancelledError):
                await task

            assert ledger.active_reserved("s") == 0.0

    asyncio.run(_run())


def test_keyed_acquire_enforces_circuit_wide_429_cooldown() -> None:
    clock = _FakeClock()
    registry = CircuitRegistry(clock=clock)
    breaker = registry.register("llm", CircuitConfig.for_provider())

    breaker.record_failure(ErrorClass.RATE_LIMIT, key=None, retry_after_s=30.0)
    with pytest.raises(CircuitOpenError) as exc_info:
        breaker.acquire(key="key-a")
    assert exc_info.value.reason == "circuit rate-limited"
    assert exc_info.value.retry_after_s > 0.0


def test_stale_success_does_not_clear_newer_429_cooldown_and_shorter_429_does_not_shorten_deadline() -> None:
    clock = _FakeClock()
    registry = CircuitRegistry(clock=clock)
    breaker = registry.register("llm", CircuitConfig.for_provider())

    # Circuit-level cooldown
    p1 = breaker.acquire()
    breaker.record_failure(ErrorClass.RATE_LIMIT, retry_after_s=60.0)
    # Stale success from gen 0 must NOT clear gen 1 cooldown
    breaker.record_success(permit=p1)
    with pytest.raises(CircuitOpenError) as exc1:
        breaker.acquire()
    assert exc1.value.retry_after_s == pytest.approx(60.0, abs=1e-6)
    # Shorter 429 must NOT shorten existing deadline
    breaker.record_failure(ErrorClass.RATE_LIMIT, retry_after_s=5.0)
    with pytest.raises(CircuitOpenError) as exc2:
        breaker.acquire()
    assert exc2.value.retry_after_s == pytest.approx(60.0, abs=1e-6)

    # Advance past circuit cooldown, repeat for keyed cooldown
    clock.advance(61.0)
    pk1 = breaker.acquire(key="k1")
    breaker.record_failure(ErrorClass.RATE_LIMIT, key="k1", retry_after_s=60.0)
    breaker.record_success(key="k1", permit=pk1)
    with pytest.raises(CircuitOpenError) as kexc1:
        breaker.acquire(key="k1")
    assert kexc1.value.retry_after_s == pytest.approx(60.0, abs=1e-6)
    breaker.record_failure(ErrorClass.RATE_LIMIT, key="k1", retry_after_s=5.0)
    with pytest.raises(CircuitOpenError) as kexc2:
        breaker.acquire(key="k1")
    assert kexc2.value.retry_after_s == pytest.approx(60.0, abs=1e-6)


def test_throwing_classifier_releases_half_open_slot() -> None:
    name = "throwing-classifier"
    registry, _ = _make_half_open_registry(name=name, half_open_max_calls=1)

    def _boom_classifier(_exc: BaseException) -> ErrorClass:
        raise RuntimeError("classifier boom")

    # call
    with pytest.raises(RuntimeError, match="classifier boom"):
        registry.call(
            name,
            lambda: (_ for _ in ()).throw(ValueError("op fail")),
            classifier=_boom_classifier,
        )
    assert registry.snapshot(name).half_open_in_flight == 0

    # acall
    async def _op_async() -> None:
        raise ValueError("async op fail")

    with pytest.raises(RuntimeError, match="classifier boom"):
        asyncio.run(registry.acall(name, _op_async, classifier=_boom_classifier))
    assert registry.snapshot(name).half_open_in_flight == 0

    # guard
    with pytest.raises(RuntimeError, match="classifier boom"):
        with registry.guard(name, classifier=_boom_classifier):
            raise ValueError("guard fail")
    assert registry.snapshot(name).half_open_in_flight == 0

    # aguard
    async def _run_aguard() -> None:
        with pytest.raises(RuntimeError, match="classifier boom"):
            async with registry.aguard(name, classifier=_boom_classifier):
                raise ValueError("aguard fail")

    asyncio.run(_run_aguard())
    assert registry.snapshot(name).half_open_in_flight == 0

    # Subsequent acquire succeeds because the slot was released
    permit = registry.acquire(name)
    registry.record_success(name, permit=permit)
    assert registry.state(name) is CircuitState.CLOSED


def test_permit_replay_rejected_with_success_threshold_2() -> None:
    name = "permit-replay"
    registry, clock = _make_half_open_registry(name=name, half_open_max_calls=2)
    registry.register(
        name,
        CircuitConfig(
            failure_threshold=1,
            timeout_s=10.0,
            half_open_max_calls=2,
            success_threshold=2,
        ),
    )
    # Re-open and advance to HALF_OPEN with success_threshold=2
    registry.record_failure(name, ErrorClass.TRANSIENT)
    clock.advance(10.1)

    p1 = registry.acquire(name)
    assert registry.state(name) is CircuitState.HALF_OPEN
    registry.record_success(name, permit=p1)
    assert registry.state(name) is CircuitState.HALF_OPEN
    assert registry.snapshot(name).half_open_in_flight == 0

    # Replaying p1 must be ignored
    registry.record_success(name, permit=p1)
    assert registry.state(name) is CircuitState.HALF_OPEN
    assert registry.snapshot(name).half_open_in_flight == 0

    # Only a second distinct permit closes the circuit
    p2 = registry.acquire(name)
    registry.record_success(name, permit=p2)
    assert registry.state(name) is CircuitState.CLOSED


def test_circuit_config_rejects_nan_inf_and_negative_values() -> None:
    for bad in (float("nan"), float("inf"), float("-inf"), -1.0):
        with pytest.raises(ValueError):
            CircuitConfig(timeout_s=bad)
        with pytest.raises(ValueError):
            CircuitConfig(rate_limit_base_backoff_s=bad)
        with pytest.raises(ValueError):
            CircuitConfig(rate_limit_max_backoff_s=bad)
        with pytest.raises(ValueError):
            CircuitConfig(rate_limit_jitter_ratio=bad)

    clock = _FakeClock()
    registry = CircuitRegistry(clock=clock)
    breaker = registry.register(
        "nan-retry",
        CircuitConfig(
            rate_limit_base_backoff_s=2.0,
            rate_limit_max_backoff_s=10.0,
            rate_limit_jitter_ratio=0.0,
        ),
    )
    breaker.record_failure(ErrorClass.RATE_LIMIT, retry_after_s=float("nan"))
    with pytest.raises(CircuitOpenError) as exc1:
        breaker.acquire()
    assert exc1.value.retry_after_s == pytest.approx(2.0, abs=1e-6)

    clock.advance(3.0)
    breaker.record_failure(ErrorClass.RATE_LIMIT, retry_after_s=-1.0)
    with pytest.raises(CircuitOpenError) as exc2:
        breaker.acquire()
    assert exc2.value.retry_after_s == pytest.approx(4.0, abs=1e-6)


def test_rate_limit_backoff_saturates_without_overflow_error() -> None:
    clock = _FakeClock()
    registry = CircuitRegistry(clock=clock)
    breaker = registry.register(
        "overflow-check",
        CircuitConfig(
            rate_limit_base_backoff_s=1.0,
            rate_limit_max_backoff_s=60.0,
            rate_limit_jitter_ratio=0.0,
        ),
    )
    for _ in range(1030):
        breaker.record_failure(ErrorClass.RATE_LIMIT)
    with pytest.raises(CircuitOpenError) as exc_info:
        breaker.acquire()
    assert exc_info.value.retry_after_s == pytest.approx(60.0, abs=1e-6)
