"""Behavioral tests for P64 Autonomous CI Healer, Hotloop Coalescer, and Resilience."""

from __future__ import annotations

import json
import random
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ci.autonomous_ci_healer import (
    classify_ci_failure,
    discover_crystallized_ci_smartscripts,
    run_ci_self_heal_tick,
    run_fast_gate_precheck,
    validate_repair_safety,
)
from fractalpus.infra.hotloop_coalescer import (
    LedgerWriteCoalescer,
    coalesce_transient_events,
)
from fractalpus.infra.resilience import (
    CircuitConfig,
    CircuitOpenError,
    CircuitRegistry,
    CircuitState,
    ErrorClass,
    compute_backoff_delay,
    run_with_resilience,
)


class _FakeClock:
    """Deterministic monotonic clock for testing time-based windows and timeouts."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class _HttpStatusError(RuntimeError):
    """Minimal exception carrying an HTTP status code and optional Retry-After."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int,
        retry_after_s: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        if retry_after_s is not None:
            self.retry_after_s = retry_after_s


# ---------------------------------------------------------------------------
# 1. CI Failure Classification & Healing Flows
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("log_text", "expected_family"),
    [
        (
            "fractalpus/ci/demo.py:12:1: F401 `os` imported but unused\nFound 1 error (ruff).",
            "lint_format",
        ),
        (
            "verify_organ_wiring failed: unwired module fractalpus/ci/orphan.py missing caller",
            "organ_wiring",
        ),
        (
            "ModuleNotFoundError: No module named 'missing_dep'\nrequirements.txt lockfile mismatch",
            "dependency_lock",
        ),
        (
            "HTTP 503 Service Unavailable: upstream runner temporarily unavailable after TimeoutError",
            "flaky_infra",
        ),
        (
            "FAILED tests/test_math.py::test_sum - AssertionError: assert 3 == 4\npytest exited 1",
            "unit_regression",
        ),
    ],
)
def test_classify_ci_failure_all_families(
    tmp_path: Path, log_text: str, expected_family: str
) -> None:
    result = classify_ci_failure(
        log_text,
        repo_root=tmp_path,
        target_paths=("fractalpus/ci/demo.py",),
        dry_run=True,
    )
    assert result.cause_family == expected_family
    assert result.confidence > 0.5
    assert result.safety_ok is True
    assert len(result.proposed_steps) >= 1


def test_fail_closed_safety_gate_rejects_forbidden_paths_and_unsafe_commands(
    tmp_path: Path,
) -> None:
    for forbidden in (".env", "config/.env.local", ".git/config"):
        ok, reason = validate_repair_safety([forbidden], ["ruff check fractalpus/ci"])
        assert ok is False
        assert "forbidden" in reason.lower()

    for unsafe_cmd in ("git push --force origin main", "git commit --no-verify -m x"):
        ok, reason = validate_repair_safety(["fractalpus/ci/demo.py"], [unsafe_cmd])
        assert ok is False
        assert "unsafe" in reason.lower()

    called = False

    def _runner(_cmd: Any, _cwd: Path) -> tuple[int, str, str]:
        nonlocal called
        called = True
        return 0, "ok", ""

    gate = run_fast_gate_precheck(
        tmp_path,
        target_paths=[".env"],
        proposed_steps=["git push --force"],
        command_runner=_runner,
    )
    assert gate.ok is False
    assert gate.safety_ok is False
    assert gate.checks == ()
    assert called is False


def test_end_to_end_ci_self_heal_tick_coalesces_and_crystallizes(
    tmp_path: Path,
) -> None:
    store_dir = tmp_path / "smartscripts"
    receipt_path = tmp_path / "heal_receipts.jsonl"
    commands_seen: list[list[str]] = []

    def _passing_runner(cmd: Any, _cwd: Path) -> tuple[int, str, str]:
        commands_seen.append(list(cmd))
        return 0, "all checks passed", ""

    clock = _FakeClock(500.0)
    registry = CircuitRegistry(clock=clock)
    coalescer = LedgerWriteCoalescer(
        receipt_path,
        dedup_window_s=5.0,
        fsync=True,
        auto_atexit=False,
        clock=clock,
    )

    duplicate_log = "fractalpus/ci/sample.py:4:1: F401 unused import (ruff)"
    pending = [
        {
            "log_text": duplicate_log,
            "target_paths": ["fractalpus/ci/sample.py"],
            "ts_monotonic": 500.0,
        },
        {
            "log_text": duplicate_log,
            "target_paths": ["fractalpus/ci/sample.py"],
            "ts_monotonic": 501.0,
        },
    ]

    try:
        report = run_ci_self_heal_tick(
            tmp_path,
            store_dir=store_dir,
            pending_failures=pending,
            command_runner=_passing_runner,
            coalesce_window_s=5.0,
            circuit_registry=registry,
            circuit_name="ci_self_heal_e2e",
            heal_coalescer=coalescer,
        )
    finally:
        coalescer.close()

    assert report.fast_path is False
    assert report.processed_count == 1
    assert len(commands_seen) >= 1
    assert report.fast_gates[0]["ok"] is True
    assert all(c["timed_out"] is False for c in report.fast_gates[0]["checks"])
    assert report.crystallized_count == 1

    discovered = discover_crystallized_ci_smartscripts(store_dir)
    assert len(discovered) == 1
    assert discovered[0] == report.crystallized_skills[0]

    assert receipt_path.is_file()
    lines = [
        json.loads(line)
        for line in receipt_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(lines) >= 1
    assert lines[-1]["processed_count"] == 1
    assert lines[-1]["crystallized_count"] == 1


# ---------------------------------------------------------------------------
# 2. Hotloop Burst Coalescing
# ---------------------------------------------------------------------------


def test_ledger_write_coalescer_dedup_window_and_expiry_with_clock(
    tmp_path: Path,
) -> None:
    ledger = tmp_path / "events.jsonl"
    clock = _FakeClock(100.0)
    coalescer = LedgerWriteCoalescer(
        ledger,
        flush_interval_s=10.0,
        max_batch_size=64,
        dedup_window_s=5.0,
        fsync=False,
        auto_atexit=False,
        clock=clock,
    )
    try:
        r1 = coalescer.append({"event": "ci_flake", "seq": 1}, dedup_key="flake-1")
        clock.advance(1.0)
        r2 = coalescer.append({"event": "ci_flake", "seq": 2}, dedup_key="flake-1")
        clock.advance(1.0)
        r3 = coalescer.append({"event": "ci_flake", "seq": 3}, dedup_key="flake-1")

        assert r1["status"] == "buffered"
        assert r2["status"] == "deduplicated"
        assert r3["status"] == "deduplicated"
        assert coalescer.flush(force=False) == 0

        clock.advance(4.0)  # total elapsed = 6.0 >= 5.0
        flushed = coalescer.flush(force=False)
        assert flushed == 1

        stats = coalescer.stats()
        assert stats.accepted_events == 3
        assert stats.deduplicated_events == 2
        assert stats.physical_flushes == 1
    finally:
        coalescer.close()

    records = [
        json.loads(line)
        for line in ledger.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(records) == 1
    assert records[0]["dedup_key"] == "flake-1"
    assert records[0]["coalesced_count"] == 3


def test_ledger_write_coalescer_burst_backpressure_preserves_dedup(
    tmp_path: Path,
) -> None:
    ledger = tmp_path / "burst.jsonl"
    clock = _FakeClock(200.0)
    coalescer = LedgerWriteCoalescer(
        ledger,
        flush_interval_s=60.0,
        max_batch_size=3,
        dedup_window_s=5.0,
        fsync=False,
        auto_atexit=False,
        clock=clock,
    )
    try:
        # 2 expired entries + 2 active entries triggers backpressure at max_batch_size=3.
        coalescer.append({"k": "old-1"}, dedup_key="old-1")
        coalescer.append({"k": "old-2"}, dedup_key="old-2")
        clock.advance(6.0)
        coalescer.append({"k": "active-1"}, dedup_key="active-1")
        # Duplicate of active-1 must still dedup rather than being force-flushed early.
        dup = coalescer.append({"k": "active-1"}, dedup_key="active-1")
        assert dup["status"] == "deduplicated"
        coalescer.flush(force=True)
    finally:
        coalescer.close()

    records = [
        json.loads(line)
        for line in ledger.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    by_key = {rec["dedup_key"]: rec for rec in records}
    assert {"old-1", "old-2", "active-1"}.issubset(by_key.keys())
    assert len(records) == 3
    assert by_key["active-1"]["coalesced_count"] == 2


def test_ledger_write_coalescer_bucket_a_sync_bypass(tmp_path: Path) -> None:
    ledger = tmp_path / "bucket_a.jsonl"
    clock = _FakeClock(300.0)
    coalescer = LedgerWriteCoalescer(
        ledger,
        flush_interval_s=60.0,
        max_batch_size=100,
        dedup_window_s=10.0,
        fsync=False,
        auto_atexit=False,
        clock=clock,
    )
    try:
        res_sync = coalescer.append({"kind": "lease_grant"}, sync=True)
        res_crit = coalescer.append({"kind": "safety_halt"}, critical=True)
        assert res_sync["bypassed_buffer"] is True
        assert res_crit["bypassed_buffer"] is True
        assert coalescer.stats().sync_bypasses == 2

        # Durable immediately without calling flush()
        records = [
            json.loads(line)
            for line in ledger.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert [r["kind"] for r in records] == ["lease_grant", "safety_halt"]
    finally:
        coalescer.close()


def test_coalesce_transient_events_windows_and_counts() -> None:
    events = [
        {"kind": "timeout", "target": "a", "ts_monotonic": 10.0},
        {"kind": "timeout", "target": "a", "ts_monotonic": 12.0},
        {"kind": "timeout", "target": "b", "ts_monotonic": 12.5},
        {"kind": "timeout", "target": "a", "ts_monotonic": 16.0},
    ]
    coalesced = coalesce_transient_events(
        events,
        key_fn=lambda e: f"{e['kind']}:{e['target']}",
        window_s=5.0,
    )
    assert len(coalesced) == 3
    first_a = coalesced[0]
    assert first_a["dedup_key"] == "timeout:a"
    assert first_a["coalesced_count"] == 2
    assert "first_seen_utc" in first_a and "last_seen_utc" in first_a

    only_b = coalesced[1]
    assert only_b["dedup_key"] == "timeout:b"
    assert only_b["coalesced_count"] == 1

    second_a = coalesced[2]
    assert second_a["dedup_key"] == "timeout:a"
    assert second_a["coalesced_count"] == 1


# ---------------------------------------------------------------------------
# 3. Resilience Engine
# ---------------------------------------------------------------------------


def test_compute_backoff_delay_exponential_jitter_and_retry_after() -> None:
    rng = random.Random(42)
    d1 = compute_backoff_delay(1, base_s=1.0, max_s=30.0, jitter_ratio=0.2, rng=rng)
    d2 = compute_backoff_delay(2, base_s=1.0, max_s=30.0, jitter_ratio=0.2, rng=rng)
    d3 = compute_backoff_delay(3, base_s=1.0, max_s=30.0, jitter_ratio=0.2, rng=rng)

    assert 1.0 <= d1 <= 1.2
    assert 2.0 <= d2 <= 2.4
    assert 4.0 <= d3 <= 4.8
    assert d1 < d2 < d3

    # Retry-After larger than computed backoff must be honored.
    d_retry = compute_backoff_delay(
        1, base_s=1.0, max_s=30.0, jitter_ratio=0.2, retry_after_s=12.5, rng=rng
    )
    assert d_retry == pytest.approx(12.5)


def test_circuit_breaker_lifecycle_transitions() -> None:
    clock = _FakeClock(1000.0)
    registry = CircuitRegistry(clock=clock)
    breaker = registry.register(
        "ci_runner",
        CircuitConfig(
            failure_threshold=2,
            timeout_s=10.0,
            half_open_max_calls=2,
            success_threshold=2,
        ),
    )

    assert breaker.snapshot().state is CircuitState.CLOSED

    # 2 transient failures -> OPEN
    p1 = breaker.acquire()
    breaker.record_failure(ErrorClass.TRANSIENT, permit=p1)
    assert breaker.snapshot().state is CircuitState.CLOSED

    p2 = breaker.acquire()
    breaker.record_failure(ErrorClass.TRANSIENT, permit=p2)
    assert breaker.snapshot().state is CircuitState.OPEN

    with pytest.raises(CircuitOpenError) as exc_info:
        breaker.acquire()
    assert exc_info.value.state is CircuitState.OPEN
    assert exc_info.value.permanently_failed is False

    # Advance past timeout_s -> HALF_OPEN; probe failure -> OPEN again
    clock.advance(10.0)
    probe_fail = breaker.acquire()
    assert probe_fail.is_half_open_probe is True
    assert breaker.snapshot().state is CircuitState.HALF_OPEN
    breaker.record_failure(ErrorClass.TRANSIENT, permit=probe_fail)
    assert breaker.snapshot().state is CircuitState.OPEN

    # Advance past timeout_s again -> HALF_OPEN; 2 probe successes -> CLOSED
    clock.advance(10.0)
    s1 = breaker.acquire()
    breaker.record_success(permit=s1)
    assert breaker.snapshot().state is CircuitState.HALF_OPEN

    s2 = breaker.acquire()
    breaker.record_success(permit=s2)
    assert breaker.snapshot().state is CircuitState.CLOSED


def test_rate_limit_cooldown_auto_recovers_and_never_permanent() -> None:
    clock = _FakeClock(2000.0)
    registry = CircuitRegistry(clock=clock, rng=random.Random(7))
    breaker = registry.register(
        "api_lane",
        CircuitConfig(
            failure_threshold=3,
            timeout_s=30.0,
            rate_limit_base_backoff_s=1.0,
            rate_limit_max_backoff_s=60.0,
        ),
    )

    permit = breaker.acquire(key="worker-a")
    breaker.record_failure(
        ErrorClass.RATE_LIMIT, key="worker-a", retry_after_s=15.0, permit=permit
    )

    with pytest.raises(CircuitOpenError) as exc_info:
        breaker.acquire(key="worker-a")
    assert exc_info.value.permanently_failed is False
    assert exc_info.value.retry_after_s >= 14.0

    clock.advance(16.0)
    recovered = breaker.acquire(key="worker-a")
    breaker.record_success(key="worker-a", permit=recovered)
    snap = breaker.snapshot()
    assert snap.permanently_failed is False
    assert snap.state is CircuitState.CLOSED


def test_permanent_failure_quarantines_until_reset() -> None:
    clock = _FakeClock(3000.0)
    registry = CircuitRegistry(clock=clock)
    breaker = registry.register("auth_lane", CircuitConfig(failure_threshold=3))

    p = breaker.acquire(key="bad-cred")
    breaker.record_failure(ErrorClass.PERMANENT, key="bad-cred", permit=p)

    with pytest.raises(CircuitOpenError) as exc_info:
        breaker.acquire(key="bad-cred")
    assert exc_info.value.permanently_failed is True

    # Other keys remain unaffected
    other = breaker.acquire(key="healthy-cred")
    breaker.record_success(key="healthy-cred", permit=other)

    # Explicit reset clears quarantine
    registry.reset("auth_lane", key="bad-cred")
    restored = breaker.acquire(key="bad-cred")
    breaker.record_success(key="bad-cred", permit=restored)


def test_run_with_resilience_retries_transient_and_fails_closed_on_permanent() -> None:
    clock = _FakeClock(4000.0)
    registry = CircuitRegistry(clock=clock, rng=random.Random(11))
    breaker = registry.register(
        "retry_lane",
        CircuitConfig(
            failure_threshold=5,
            rate_limit_base_backoff_s=0.5,
            rate_limit_max_backoff_s=10.0,
        ),
    )

    sleeps: list[float] = []
    attempts = 0

    def _flaky_op() -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise TimeoutError("transient socket timeout")
        if attempts == 2:
            raise _HttpStatusError("429 too many requests", status_code=429, retry_after_s=2.0)
        return "recovered"

    def _fake_sleep(delay: float) -> None:
        sleeps.append(delay)
        clock.advance(delay)

    result = run_with_resilience(
        breaker,
        _flaky_op,
        key="op-1",
        max_attempts=4,
        sleep_fn=_fake_sleep,
    )
    assert result == "recovered"
    assert attempts == 3
    assert len(sleeps) == 2
    assert sleeps[1] >= 2.0

    perm_sleeps: list[float] = []
    perm_attempts = 0

    def _perm_op() -> str:
        nonlocal perm_attempts
        perm_attempts += 1
        raise _HttpStatusError("403 forbidden", status_code=403)

    with pytest.raises(_HttpStatusError):
        run_with_resilience(
            breaker,
            _perm_op,
            key="op-perm",
            max_attempts=4,
            sleep_fn=perm_sleeps.append,
        )
    assert perm_attempts == 1
    assert perm_sleeps == []


# ---------------------------------------------------------------------------
# 4. Timeout Fail-Closed Behavior ([scar-1b7282b02121])
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "timeout_exc",
    [
        subprocess.TimeoutExpired(cmd=["ruff", "check"], timeout=5.0),
        TimeoutError("subprocess timed out"),
    ],
)
def test_fast_gate_precheck_fails_closed_on_timeout(
    tmp_path: Path, timeout_exc: Exception
) -> None:
    def _timeout_runner(_cmd: Any, _cwd: Path) -> tuple[int, str, str]:
        raise timeout_exc

    result = run_fast_gate_precheck(
        tmp_path,
        target_paths=["fractalpus/ci/demo.py"],
        command_runner=_timeout_runner,
        timeout_s=5.0,
    )
    assert result.ok is False
    assert result.safety_ok is True
    assert len(result.checks) == 1
    check = result.checks[0]
    assert check["ok"] is False
    assert check["timed_out"] is True
    assert check["returncode"] == 124


def test_ci_self_heal_tick_timeout_never_crystallizes_and_opens_circuit(
    tmp_path: Path,
) -> None:
    store_dir = tmp_path / "smartscripts"
    clock = _FakeClock(5000.0)
    registry = CircuitRegistry(clock=clock)
    cfg = CircuitConfig(failure_threshold=2, timeout_s=60.0)
    calls = 0

    def _always_timeout(_cmd: Any, _cwd: Path) -> tuple[int, str, str]:
        nonlocal calls
        calls += 1
        raise subprocess.TimeoutExpired(cmd=["ruff", "check"], timeout=2.0)

    pending = [
        {
            "dedup_key": "item-1",
            "log_text": "fractalpus/ci/a.py:1:1: F401 unused import (ruff)",
            "target_paths": ["fractalpus/ci/a.py"],
        },
        {
            "dedup_key": "item-2",
            "log_text": "fractalpus/ci/b.py:1:1: F401 unused import (ruff)",
            "target_paths": ["fractalpus/ci/b.py"],
        },
        {
            "dedup_key": "item-3",
            "log_text": "fractalpus/ci/c.py:1:1: F401 unused import (ruff)",
            "target_paths": ["fractalpus/ci/c.py"],
        },
    ]

    report = run_ci_self_heal_tick(
        tmp_path,
        store_dir=store_dir,
        pending_failures=pending,
        command_runner=_always_timeout,
        coalesce_window_s=5.0,
        circuit_registry=registry,
        circuit_name="ci_timeout_circuit",
        circuit_config=cfg,
        timeout_s=2.0,
    )

    assert report.crystallized_count == 0
    assert discover_crystallized_ci_smartscripts(store_dir) == []
    assert calls == 2
    assert len(report.fast_gates) == 3

    for idx in (0, 1):
        gate = report.fast_gates[idx]
        assert gate["ok"] is False
        assert gate["checks"][0]["timed_out"] is True
        assert gate["checks"][0]["returncode"] == 124

    deferred = report.fast_gates[2]
    assert deferred["ok"] is False
    assert deferred["circuit_state"] == CircuitState.OPEN.value
    assert deferred["retry_after_s"] > 0.0
