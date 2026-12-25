from __future__ import annotations

import builtins
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.cul_pool import (
    BACKEND_HEADLESS_BROWSER_CDP,
    BACKEND_LOCAL_DESKTOP_EXCLUSIVE,
    BACKEND_VIRTUAL_DISPLAY_CONTAINER,
    BackendHandle,
    CulPoolError,
    CulSessionPool,
    ExclusiveLeaseContentionError,
    FencingViolationError,
    HeadlessBrowserCdpDriver,
    IsolationViolationError,
    KillSwitchTrippedError,
    LocalDesktopExclusiveDriver,
    PoolCapacityError,
    SessionLease,
    VirtualDisplayContainerDriver,
)

REQUIRED_TELEMETRY_KEYS = {
    "timestamp_utc",
    "session_id",
    "agent_id",
    "backend",
    "fencing_token",
    "action_kind",
    "latency_ms",
    "abstained",
    "kill_switch_checked",
    "isolation_verified",
    "revoked",
    "error",
}


class _FakeClock:
    def __init__(self, initial: float = 100.0) -> None:
        self._now = float(initial)
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self._now

    def advance(self, seconds: float) -> float:
        with self._lock:
            self._now += seconds
            return self._now


class _TrackingDriver:
    """Thin wrapper around a real driver to verify handle closure on teardown."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.allocated: list[BackendHandle] = []
        self.closed_count = 0
        self._lock = threading.Lock()

    @property
    def name(self) -> str:
        return self._inner.name

    @property
    def max_concurrency(self) -> int:
        return self._inner.max_concurrency

    @property
    def physical_cursor_shared(self) -> bool:
        return self._inner.physical_cursor_shared

    def allocate(self, session_id: str, agent_id: str) -> BackendHandle:
        handle = self._inner.allocate(session_id, agent_id)
        with self._lock:
            self.allocated.append(handle)
        return handle

    def execute(
        self,
        handle: BackendHandle,
        action_kind: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._inner.execute(handle, action_kind, payload)

    def close_handle(self, handle: BackendHandle) -> None:
        self._inner.close_handle(handle)
        with self._lock:
            self.closed_count += 1


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [json.loads(line) for line in lines]


def _make_pool(
    tmp_path: Path,
    *,
    drivers: list[Any] | None = None,
    default_ttl_sec: float = 30.0,
    clock_monotonic: Any = None,
    allow_simulated: bool = True,
) -> tuple[CulSessionPool, Path, Path]:
    kill_switch_path = tmp_path / "cul_kill_switch"
    telemetry_path = tmp_path / "cul_pool_telemetry.jsonl"
    pool = CulSessionPool(
        drivers=drivers,
        kill_switch_path=kill_switch_path,
        telemetry_path=telemetry_path,
        default_ttl_sec=default_ttl_sec,
        clock_monotonic=clock_monotonic,
        allow_simulated=allow_simulated,
    )
    return pool, kill_switch_path, telemetry_path


def test_120_concurrent_isolated_leases(tmp_path: Path) -> None:
    pool, _, telemetry_path = _make_pool(tmp_path)
    total = 120
    acquire_barrier = threading.Barrier(total)
    hold_barrier = threading.Barrier(total)
    results_lock = threading.Lock()
    leases: list[SessionLease] = []
    isolation_flags: list[bool] = []
    errors: list[BaseException] = []

    def worker(idx: int) -> None:
        backend = (
            BACKEND_HEADLESS_BROWSER_CDP
            if idx < 60
            else BACKEND_VIRTUAL_DISPLAY_CONTAINER
        )
        try:
            acquire_barrier.wait(timeout=15.0)
            lease = pool.acquire(agent_id=f"agent-{idx:03d}", preferred_backend=backend)
            with results_lock:
                leases.append(lease)
            hold_barrier.wait(timeout=15.0)
            action = pool.execute_action(
                lease.session_id,
                lease.fencing_token,
                "click",
                {"x": idx, "y": idx},
                abstain=False,
            )
            with results_lock:
                isolation_flags.append(action.isolation_verified)
            pool.release(lease.session_id, lease.fencing_token)
        except BaseException as exc:
            with results_lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(total)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30.0)

    assert not errors, f"Unexpected worker errors: {errors!r}"
    assert len(leases) == total
    assert len({lease.session_id for lease in leases}) == total
    assert len({lease.display_endpoint for lease in leases}) == total
    assert all(flag is True for flag in isolation_flags)

    status = pool.status()
    assert status["peak_concurrency"] >= 100
    assert status["active_leases"] == 0
    assert status["non_abstained_actions"] == total
    assert status["healthy"] is True
    assert len(_read_jsonl(telemetry_path)) >= total
    pool.close()


def test_local_desktop_exclusive_strict_max_concurrency_one(tmp_path: Path) -> None:
    assert issubclass(ExclusiveLeaseContentionError, PoolCapacityError)

    with pytest.raises(ValueError):
        LocalDesktopExclusiveDriver(max_concurrency=2)

    pool, _, _ = _make_pool(tmp_path)
    try:
        lease1 = pool.acquire(
            agent_id="desktop-agent-1",
            preferred_backend=BACKEND_LOCAL_DESKTOP_EXCLUSIVE,
        )
        assert lease1.backend == BACKEND_LOCAL_DESKTOP_EXCLUSIVE

        with pytest.raises(ExclusiveLeaseContentionError):
            pool.acquire(
                agent_id="desktop-agent-2",
                preferred_backend=BACKEND_LOCAL_DESKTOP_EXCLUSIVE,
                wait_timeout_sec=0.05,
            )

        status = pool.status()
        assert status["contention_wait_ms"]["count"] >= 1
        assert status["contention_wait_ms"]["max"] >= 0.0

        pool.release(lease1.session_id, lease1.fencing_token)

        lease2 = pool.acquire(
            agent_id="desktop-agent-2",
            preferred_backend=BACKEND_LOCAL_DESKTOP_EXCLUSIVE,
        )
        assert lease2.fencing_token > lease1.fencing_token
        pool.release(lease2.session_id, lease2.fencing_token)
    finally:
        pool.close()


def test_fencing_token_monotonicity_and_stale_rejection(tmp_path: Path) -> None:
    clock = _FakeClock(1000.0)
    pool, _, _ = _make_pool(tmp_path, default_ttl_sec=10.0, clock_monotonic=clock)
    try:
        l1 = pool.acquire(agent_id="a1", preferred_backend=BACKEND_HEADLESS_BROWSER_CDP)
        l2 = pool.acquire(agent_id="a2", preferred_backend=BACKEND_VIRTUAL_DISPLAY_CONTAINER)
        l3 = pool.acquire(agent_id="a3", preferred_backend=BACKEND_HEADLESS_BROWSER_CDP)

        assert l1.fencing_token < l2.fencing_token < l3.fencing_token

        # Wrong fencing token rejected across mutating calls
        wrong_token = l1.fencing_token + 9999
        with pytest.raises(FencingViolationError):
            pool.execute_action(l1.session_id, wrong_token, "noop")
        with pytest.raises(FencingViolationError):
            pool.renew(l1.session_id, wrong_token)
        with pytest.raises(FencingViolationError):
            pool.release(l1.session_id, wrong_token)

        # Released lease token rejected
        pool.release(l1.session_id, l1.fencing_token)
        with pytest.raises(FencingViolationError):
            pool.execute_action(l1.session_id, l1.fencing_token, "noop")
        with pytest.raises(FencingViolationError):
            pool.renew(l1.session_id, l1.fencing_token)
        with pytest.raises(FencingViolationError):
            pool.release(l1.session_id, l1.fencing_token)

        # Expired lease reclaimed via fake monotonic clock; stale token rejected
        clock.advance(11.0)
        with pytest.raises(FencingViolationError):
            pool.execute_action(l2.session_id, l2.fencing_token, "noop")
        with pytest.raises(FencingViolationError):
            pool.renew(l2.session_id, l2.fencing_token)
        with pytest.raises(FencingViolationError):
            pool.release(l2.session_id, l2.fencing_token)

        # Active lease revoked by kill switch emits receipt and blocks subsequent calls
        l4 = pool.acquire(agent_id="a4", preferred_backend=BACKEND_HEADLESS_BROWSER_CDP)
        revoked_count = pool.trigger_kill_switch(reason="fencing_revoke_check")
        assert revoked_count >= 1
        with pytest.raises(KillSwitchTrippedError):
            pool.execute_action(l4.session_id, l4.fencing_token, "noop")
        with pytest.raises(KillSwitchTrippedError):
            pool.renew(l4.session_id, l4.fencing_token)
        with pytest.raises(KillSwitchTrippedError):
            pool.acquire(agent_id="a5", preferred_backend=BACKEND_HEADLESS_BROWSER_CDP)
    finally:
        pool.close()


def test_kill_switch_trigger_revokes_105_sessions(tmp_path: Path) -> None:
    pool, kill_switch_path, telemetry_path = _make_pool(tmp_path)
    try:
        leases = [
            pool.acquire(
                agent_id=f"agent-{i:03d}",
                preferred_backend=(
                    BACKEND_HEADLESS_BROWSER_CDP
                    if i < 55
                    else BACKEND_VIRTUAL_DISPLAY_CONTAINER
                ),
            )
            for i in range(105)
        ]

        revoked = pool.trigger_kill_switch(reason="test_emergency_stop")
        assert revoked == 105
        assert kill_switch_path.exists()

        status = pool.status()
        assert status["active_leases"] == 0
        assert status["kill_switch_active"] is True
        assert status["healthy"] is False
        assert status["revoked_leases_total"] == 105

        rows = _read_jsonl(telemetry_path)
        revoke_rows = [
            r
            for r in rows
            if r.get("revoked") is True
            and r.get("action_kind") == "lease_revoke"
            and r.get("error") == "test_emergency_stop"
        ]
        expected_pairs = {(lease.session_id, lease.fencing_token) for lease in leases}
        actual_pairs = [(r.get("session_id"), r.get("fencing_token")) for r in revoke_rows]
        assert len(actual_pairs) == len(expected_pairs)
        assert len(actual_pairs) == len(set(actual_pairs))
        assert set(actual_pairs) == expected_pairs

        sample = leases[0]
        with pytest.raises(KillSwitchTrippedError):
            pool.acquire(agent_id="post-kill", preferred_backend=BACKEND_HEADLESS_BROWSER_CDP)
        with pytest.raises(KillSwitchTrippedError):
            pool.execute_action(sample.session_id, sample.fencing_token, "click")
        with pytest.raises(KillSwitchTrippedError):
            pool.renew(sample.session_id, sample.fencing_token)
    finally:
        pool.close()


def test_kill_switch_external_file_revokes_105_sessions(tmp_path: Path) -> None:
    pool, kill_switch_path, telemetry_path = _make_pool(tmp_path)
    try:
        leases = [
            pool.acquire(
                agent_id=f"ext-agent-{i:03d}",
                preferred_backend=(
                    BACKEND_HEADLESS_BROWSER_CDP
                    if i < 55
                    else BACKEND_VIRTUAL_DISPLAY_CONTAINER
                ),
            )
            for i in range(105)
        ]

        kill_switch_path.write_text("external_stop\n", encoding="utf-8")

        status = pool.status()
        assert status["kill_switch_active"] is True
        assert status["active_leases"] == 0
        assert status["healthy"] is False
        assert status["revoked_leases_total"] == 105

        rows = _read_jsonl(telemetry_path)
        revoke_rows = [
            r
            for r in rows
            if r.get("revoked") is True and r.get("action_kind") == "lease_revoke"
        ]
        expected_pairs = {(lease.session_id, lease.fencing_token) for lease in leases}
        actual_pairs = [(r.get("session_id"), r.get("fencing_token")) for r in revoke_rows]
        assert len(actual_pairs) == len(expected_pairs)
        assert len(actual_pairs) == len(set(actual_pairs))
        assert set(actual_pairs) == expected_pairs

        with pytest.raises(KillSwitchTrippedError):
            pool.acquire(agent_id="blocked", preferred_backend=BACKEND_HEADLESS_BROWSER_CDP)
    finally:
        pool.close()


def test_honest_telemetry_counters_and_jsonl_schema(tmp_path: Path) -> None:
    pool, _, telemetry_path = _make_pool(tmp_path)
    try:
        lease = pool.acquire(agent_id="honest-agent", preferred_backend=BACKEND_HEADLESS_BROWSER_CDP)

        pool.execute_action(lease.session_id, lease.fencing_token, "observe", abstain=True)
        pool.execute_action(lease.session_id, lease.fencing_token, "observe", abstain=True)

        status_abstained = pool.status()
        assert status_abstained["total_actions"] == 2
        assert status_abstained["non_abstained_actions"] == 0
        assert status_abstained["abstained_actions"] == 2
        assert status_abstained["effective_action_rate"] == 0.0
        assert status_abstained["healthy"] is False

        pool.execute_action(lease.session_id, lease.fencing_token, "click", {"x": 10, "y": 20}, abstain=False)

        status_active = pool.status()
        assert status_active["total_actions"] == 3
        assert status_active["non_abstained_actions"] == 1
        assert status_active["effective_action_rate"] > 0.0
        assert status_active["healthy"] is True

        rows = _read_jsonl(telemetry_path)
        assert len(rows) == status_active["total_actions"]
        for row in rows:
            missing = REQUIRED_TELEMETRY_KEYS - set(row.keys())
            assert not missing, f"Missing telemetry keys: {sorted(missing)}"

        pool.release(lease.session_id, lease.fencing_token)
    finally:
        pool.close()


def test_context_manager_clean_teardown_no_leaked_handles(tmp_path: Path) -> None:
    cdp_driver = _TrackingDriver(HeadlessBrowserCdpDriver(allow_simulated=True))
    vdisp_driver = _TrackingDriver(VirtualDisplayContainerDriver(allow_simulated=True))
    local_driver = _TrackingDriver(LocalDesktopExclusiveDriver(allow_simulated=True))

    kill_switch_path = tmp_path / "cul_kill_switch"
    telemetry_path = tmp_path / "cul_pool_telemetry.jsonl"

    with CulSessionPool(
        drivers=[cdp_driver, vdisp_driver, local_driver],
        kill_switch_path=kill_switch_path,
        telemetry_path=telemetry_path,
        allow_simulated=True,
    ) as pool:
        pool.acquire(agent_id="ctx-cdp-1", preferred_backend=BACKEND_HEADLESS_BROWSER_CDP)
        pool.acquire(agent_id="ctx-cdp-2", preferred_backend=BACKEND_HEADLESS_BROWSER_CDP)
        pool.acquire(agent_id="ctx-vdisp-1", preferred_backend=BACKEND_VIRTUAL_DISPLAY_CONTAINER)
        pool.acquire(agent_id="ctx-local-1", preferred_backend=BACKEND_LOCAL_DESKTOP_EXCLUSIVE)
        assert pool.status()["active_leases"] == 4

    assert pool.status()["active_leases"] == 0
    for drv in (cdp_driver, vdisp_driver, local_driver):
        assert len(drv.allocated) >= 1
        assert drv.closed_count == len(drv.allocated)
        assert all(handle.closed is True for handle in drv.allocated)


def test_two_pools_contest_local_desktop_exclusive(tmp_path: Path) -> None:
    pool1, _, _ = _make_pool(tmp_path / "pool1")
    pool2, _, _ = _make_pool(tmp_path / "pool2")
    try:
        lease1 = pool1.acquire(
            agent_id="pool1-agent",
            preferred_backend=BACKEND_LOCAL_DESKTOP_EXCLUSIVE,
        )
        with pytest.raises(ExclusiveLeaseContentionError):
            pool2.acquire(
                agent_id="pool2-agent",
                preferred_backend=BACKEND_LOCAL_DESKTOP_EXCLUSIVE,
                wait_timeout_sec=0.05,
            )

        pool1.release(lease1.session_id, lease1.fencing_token)

        lease2 = pool2.acquire(
            agent_id="pool2-agent",
            preferred_backend=BACKEND_LOCAL_DESKTOP_EXCLUSIVE,
            wait_timeout_sec=0.05,
        )
        assert lease2.backend == BACKEND_LOCAL_DESKTOP_EXCLUSIVE
        pool2.release(lease2.session_id, lease2.fencing_token)
    finally:
        pool1.close()
        pool2.close()


def test_telemetry_oserror_during_revocation_buffers_pending_receipts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pool, _, telemetry_path = _make_pool(tmp_path)
    try:
        num_leases = 5
        for i in range(num_leases):
            pool.acquire(
                agent_id=f"oserror-agent-{i}",
                preferred_backend=(
                    BACKEND_HEADLESS_BROWSER_CDP
                    if i < 3
                    else BACKEND_VIRTUAL_DISPLAY_CONTAINER
                ),
            )

        real_path_open = Path.open
        real_builtin_open = builtins.open
        target = str(telemetry_path.resolve())

        def _is_telemetry(file: Any) -> bool:
            try:
                return str(Path(file).resolve()) == target
            except (TypeError, ValueError):
                return False

        def _failing_path_open(self: Path, *args: Any, **kwargs: Any) -> Any:
            if _is_telemetry(self):
                raise OSError("disk full")
            return real_path_open(self, *args, **kwargs)

        def _failing_builtin_open(file: Any, *args: Any, **kwargs: Any) -> Any:
            if _is_telemetry(file):
                raise OSError("disk full")
            return real_builtin_open(file, *args, **kwargs)

        monkeypatch.setattr(Path, "open", _failing_path_open)
        monkeypatch.setattr(builtins, "open", _failing_builtin_open)

        revoked = pool.trigger_kill_switch(reason="disk_full_test")
        assert revoked == num_leases

        status = pool.status()
        assert status["active_leases"] == 0
        assert status["kill_switch_active"] is True
        assert len(pool._pending_receipts) == num_leases
    finally:
        pool.close()


def test_throwing_driver_marks_unhealthy_with_zero_effective_action_rate(
    tmp_path: Path,
) -> None:
    class _ThrowingDriver(_TrackingDriver):
        def execute(
            self,
            handle: BackendHandle,
            action_kind: str,
            payload: dict[str, Any] | None = None,
        ) -> dict[str, Any]:
            raise RuntimeError("boom")

    throwing_driver = _ThrowingDriver(HeadlessBrowserCdpDriver())
    pool, _, _ = _make_pool(tmp_path, drivers=[throwing_driver])
    try:
        lease = pool.acquire(
            agent_id="throwing-agent",
            preferred_backend=BACKEND_HEADLESS_BROWSER_CDP,
        )
        with pytest.raises(RuntimeError, match="boom"):
            pool.execute_action(
                lease.session_id,
                lease.fencing_token,
                "click",
                {"x": 1, "y": 2},
                abstain=False,
            )

        status = pool.status()
        assert status["failed_actions"] == 1
        assert status["non_abstained_actions"] == 0
        assert status["effective_action_rate"] == 0.0
        assert status["healthy"] is False
        assert status["health_reason"] == "no_successful_actions"
    finally:
        pool.close()


def test_reentrant_kill_switch_inside_allocate_closes_handle(tmp_path: Path) -> None:
    pool_holder: list[CulSessionPool] = []

    class _ReentrantKillDriver(_TrackingDriver):
        def allocate(self, session_id: str, agent_id: str) -> BackendHandle:
            pool_holder[0].trigger_kill_switch(reason="reentrant")
            return super().allocate(session_id, agent_id)

    driver = _ReentrantKillDriver(HeadlessBrowserCdpDriver())
    pool, _, _ = _make_pool(tmp_path, drivers=[driver])
    pool_holder.append(pool)
    try:
        with pytest.raises(KillSwitchTrippedError):
            pool.acquire(
                agent_id="reentrant-agent",
                preferred_backend=BACKEND_HEADLESS_BROWSER_CDP,
            )

        assert len(driver.allocated) == 1
        assert driver.allocated[0].closed is True
        assert pool.status()["active_leases"] == 0
    finally:
        pool.close()


def test_strict_fencing_token_type_rejects_bool_and_float(tmp_path: Path) -> None:
    pool, _, _ = _make_pool(tmp_path)
    try:
        lease = pool.acquire(
            agent_id="type-check-agent",
            preferred_backend=BACKEND_HEADLESS_BROWSER_CDP,
        )
        assert lease.fencing_token == 1

        for bad_token in (True, 1.0):
            with pytest.raises(FencingViolationError):
                pool.execute_action(lease.session_id, bad_token, "noop")  # type: ignore[arg-type]
            with pytest.raises(FencingViolationError):
                pool.renew(lease.session_id, bad_token)  # type: ignore[arg-type]
            with pytest.raises(FencingViolationError):
                pool.release(lease.session_id, bad_token)  # type: ignore[arg-type]

        pool.release(lease.session_id, lease.fencing_token)
    finally:
        pool.close()


def test_local_desktop_exclusive_prompt_expiry_wakeup(tmp_path: Path) -> None:
    pool, _, _ = _make_pool(tmp_path)
    try:
        lease1 = pool.acquire(
            agent_id="short-ttl-holder",
            preferred_backend=BACKEND_LOCAL_DESKTOP_EXCLUSIVE,
            ttl_sec=0.02,
        )

        waiter_result: list[SessionLease] = []
        waiter_errors: list[BaseException] = []
        elapsed_holder: list[float] = []

        def waiter() -> None:
            t0 = time.monotonic()
            try:
                lease2 = pool.acquire(
                    agent_id="prompt-waiter",
                    preferred_backend=BACKEND_LOCAL_DESKTOP_EXCLUSIVE,
                    wait_timeout_sec=0.25,
                )
                elapsed_holder.append(time.monotonic() - t0)
                waiter_result.append(lease2)
            except BaseException as exc:
                elapsed_holder.append(time.monotonic() - t0)
                waiter_errors.append(exc)

        thread = threading.Thread(target=waiter)
        thread.start()
        thread.join(timeout=1.0)

        assert not thread.is_alive(), "Waiter thread did not finish in time"
        assert not waiter_errors, f"Unexpected waiter error: {waiter_errors!r}"
        assert len(waiter_result) == 1
        assert waiter_result[0].fencing_token > lease1.fencing_token
        if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
            assert elapsed_holder[0] < 0.15, f"Waiter woke up too slowly: {elapsed_holder[0]:.4f}s"

        pool.release(waiter_result[0].session_id, waiter_result[0].fencing_token)
    finally:
        pool.close()


def test_incompatible_injected_desktop_driver_rejected(tmp_path: Path) -> None:
    class _BadDesktopDriver:
        def __init__(
            self,
            *,
            max_concurrency: int = 1,
            is_exclusive: bool = True,
            physical_cursor_shared: bool = True,
        ) -> None:
            self._max_concurrency = max_concurrency
            self._is_exclusive = is_exclusive
            self._physical_cursor_shared = physical_cursor_shared

        @property
        def name(self) -> str:
            return BACKEND_LOCAL_DESKTOP_EXCLUSIVE

        @property
        def max_concurrency(self) -> int:
            return self._max_concurrency

        @property
        def physical_cursor_shared(self) -> bool:
            return self._physical_cursor_shared

        @property
        def is_exclusive(self) -> bool:
            return self._is_exclusive

        def allocate(self, session_id: str, agent_id: str) -> BackendHandle:
            return BackendHandle(session_id, self.name, "local://host-desktop/exclusive")

        def execute(
            self,
            handle: BackendHandle,
            action_kind: str,
            payload: dict[str, Any] | None = None,
        ) -> dict[str, Any]:
            return {"status": "ok"}

        def close_handle(self, handle: BackendHandle) -> None:
            handle.closed = True

    with pytest.raises(ValueError, match="max_concurrency"):
        CulSessionPool(
            drivers=[_BadDesktopDriver(max_concurrency=2)],
            kill_switch_path=tmp_path / "ks1",
            telemetry_path=tmp_path / "tel1.jsonl",
        )
    with pytest.raises(ValueError, match="is_exclusive"):
        CulSessionPool(
            drivers=[_BadDesktopDriver(is_exclusive=False)],
            kill_switch_path=tmp_path / "ks2",
            telemetry_path=tmp_path / "tel2.jsonl",
        )
    with pytest.raises(ValueError, match="physical_cursor_shared"):
        CulSessionPool(
            drivers=[_BadDesktopDriver(physical_cursor_shared=False)],
            kill_switch_path=tmp_path / "ks3",
            telemetry_path=tmp_path / "tel3.jsonl",
        )


def test_cross_process_host_desktop_exclusive_lock(tmp_path: Path) -> None:
    import subprocess
    import sys

    lock_path = tmp_path / "shared_host_desktop.lock"
    ready_file = tmp_path / "child_ready.flag"
    release_file = tmp_path / "child_release.flag"

    child_code = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from fractalpus.cul_pool import CulSessionPool, BACKEND_LOCAL_DESKTOP_EXCLUSIVE\n"
        "lock_path, ready_file, release_file, ks, tel = sys.argv[1:6]\n"
        "pool = CulSessionPool(kill_switch_path=ks, telemetry_path=tel, host_desktop_lock_path=lock_path)\n"
        "lease = pool.acquire(agent_id='child', preferred_backend=BACKEND_LOCAL_DESKTOP_EXCLUSIVE)\n"
        "Path(ready_file).write_text('ok', encoding='utf-8')\n"
        "while not Path(release_file).exists():\n"
        "    time.sleep(0.01)\n"
        "pool.release(lease.session_id, lease.fencing_token)\n"
        "pool.close()\n"
    )
    proc = subprocess.Popen(
        [
            sys.executable,
            "-B",
            "-c",
            child_code,
            str(lock_path),
            str(ready_file),
            str(release_file),
            str(tmp_path / "child_ks"),
            str(tmp_path / "child_tel.jsonl"),
        ],
    )
    parent_pool = CulSessionPool(
        kill_switch_path=tmp_path / "parent_ks",
        telemetry_path=tmp_path / "parent_tel.jsonl",
        host_desktop_lock_path=lock_path,
    )
    try:
        deadline = time.monotonic() + 10.0
        while not ready_file.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready_file.exists(), "Child process did not acquire host desktop lock in time"

        with pytest.raises(ExclusiveLeaseContentionError):
            parent_pool.acquire(
                agent_id="parent",
                preferred_backend=BACKEND_LOCAL_DESKTOP_EXCLUSIVE,
                wait_timeout_sec=0.05,
            )

        release_file.write_text("go", encoding="utf-8")
        proc.wait(timeout=10.0)
        assert proc.returncode == 0

        lease = parent_pool.acquire(
            agent_id="parent-after-release",
            preferred_backend=BACKEND_LOCAL_DESKTOP_EXCLUSIVE,
            wait_timeout_sec=0.2,
        )
        parent_pool.release(lease.session_id, lease.fencing_token)
    finally:
        release_file.write_text("go", encoding="utf-8")
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)
        parent_pool.close()


def test_kill_switch_pending_receipts_flush_and_sentinel_failure_still_revokes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pool, kill_switch_path, telemetry_path = _make_pool(tmp_path)
    try:
        leases = [
            pool.acquire(
                agent_id=f"retry-agent-{i}",
                preferred_backend=BACKEND_HEADLESS_BROWSER_CDP,
            )
            for i in range(4)
        ]

        real_path_open = Path.open
        tel_target = str(telemetry_path.resolve())
        fail_tel = True

        def _maybe_fail_open(self: Path, *args: Any, **kwargs: Any) -> Any:
            if fail_tel and str(self.resolve()) == tel_target:
                raise OSError("transient disk error")
            return real_path_open(self, *args, **kwargs)

        def _fail_sentinel(reason: str) -> None:
            raise OSError("sentinel unwritable")

        monkeypatch.setattr(Path, "open", _maybe_fail_open)
        monkeypatch.setattr(pool, "_write_kill_switch_file_atomic", _fail_sentinel)

        with pytest.raises(OSError, match="sentinel unwritable"):
            pool.trigger_kill_switch(reason="atomic_test")

        # All leases MUST still be revoked in memory despite sentinel + telemetry failures.
        status_during_fault = pool.status()
        assert status_during_fault["active_leases"] == 0
        assert status_during_fault["kill_switch_active"] is True
        assert status_during_fault["pending_receipts_count"] == 4
        assert status_during_fault["receipt_write_errors"] >= 1
        assert "sentinel unwritable" in (
            status_during_fault["kill_switch_persistence_error"] or ""
        )

        # Clear transient telemetry failure and verify retry flush persists exact unique receipts.
        fail_tel = False
        status_recovered = pool.status()
        assert status_recovered["pending_receipts_count"] == 0
        rows = _read_jsonl(telemetry_path)
        expected_pairs = {(lease.session_id, lease.fencing_token) for lease in leases}
        actual_pairs = [(r.get("session_id"), r.get("fencing_token")) for r in rows]
        assert len(actual_pairs) == len(expected_pairs)
        assert set(actual_pairs) == expected_pairs
        assert not kill_switch_path.exists()
    finally:
        pool.close()


def test_hung_driver_execute_does_not_block_kill_switch(tmp_path: Path) -> None:
    started = threading.Event()
    unblock = threading.Event()

    class _HungDriver(_TrackingDriver):
        def execute(
            self,
            handle: BackendHandle,
            action_kind: str,
            payload: dict[str, Any] | None = None,
        ) -> dict[str, Any]:
            started.set()
            unblock.wait(timeout=5.0)
            return super().execute(handle, action_kind, payload)

    driver = _HungDriver(HeadlessBrowserCdpDriver(allow_simulated=True))
    pool, _, _ = _make_pool(tmp_path, drivers=[driver])
    try:
        lease = pool.acquire(
            agent_id="hung-agent",
            preferred_backend=BACKEND_HEADLESS_BROWSER_CDP,
        )
        worker_errors: list[BaseException] = []

        def _run_action() -> None:
            try:
                pool.execute_action(
                    lease.session_id, lease.fencing_token, "slow_click", abstain=False
                )
            except BaseException as exc:
                worker_errors.append(exc)

        t = threading.Thread(target=_run_action)
        t.start()
        assert started.wait(timeout=5.0)

        t0 = time.monotonic()
        revoked = pool.trigger_kill_switch(reason="emergency_while_hung")
        elapsed = time.monotonic() - t0
        assert revoked == 1
        assert elapsed < 5.0, f"trigger_kill_switch blocked on hung driver: {elapsed:.3f}s"
        if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
            assert elapsed < 0.5, f"trigger_kill_switch blocked on hung driver: {elapsed:.3f}s"
        assert pool.status()["active_leases"] == 0

        unblock.set()
        t.join(timeout=5.0)
        assert not t.is_alive()
        # Handle was closed by kill-switch while driver was in-flight, so the inner
        # driver rejects execution after unblocking rather than silently succeeding.
        assert len(worker_errors) == 1
        assert "closed handle" in str(worker_errors[0])
    finally:
        unblock.set()
        pool.close()


def test_isolation_violation_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pool, _, _ = _make_pool(tmp_path)
    try:
        lease = pool.acquire(
            agent_id="iso-agent",
            preferred_backend=BACKEND_HEADLESS_BROWSER_CDP,
        )
        monkeypatch.setattr(pool, "_check_isolation_locked", lambda _entry: False)

        with pytest.raises(IsolationViolationError):
            pool.execute_action(lease.session_id, lease.fencing_token, "click", abstain=False)

        status = pool.status()
        assert status["attempted_actions"] == 1
        assert status["failed_actions"] == 1
        assert status["succeeded_actions"] == 0
        assert status["non_abstained_actions"] == 0
        assert status["healthy"] is False
    finally:
        pool.close()


def test_builtin_drivers_mark_simulated_and_honest_counters(tmp_path: Path) -> None:
    pool, _, telemetry_path = _make_pool(tmp_path)
    try:
        lease = pool.acquire(
            agent_id="sim-agent",
            preferred_backend=BACKEND_HEADLESS_BROWSER_CDP,
        )
        res = pool.execute_action(
            lease.session_id, lease.fencing_token, "click", {"x": 1, "y": 2}, abstain=False
        )
        assert res.simulated is True
        status = pool.status()
        assert status["attempted_actions"] == 1
        assert status["succeeded_actions"] == 1
        assert status["non_abstained_actions"] == 1
        assert status["simulated_actions"] == 1
        assert status["failed_actions"] == 0
        assert status["healthy"] is True

        rows = _read_jsonl(telemetry_path)
        assert len(rows) == 1
        assert rows[0]["simulated"] is True
        pool.release(lease.session_id, lease.fencing_token)
    finally:
        pool.close()


def test_default_pool_and_drivers_fail_closed_for_simulated(tmp_path: Path) -> None:
    # Default CulSessionPool (allow_simulated=False) fails closed on execute_action
    pool = CulSessionPool(
        kill_switch_path=tmp_path / "ks_default",
        telemetry_path=tmp_path / "tel_default.jsonl",
    )
    try:
        lease = pool.acquire(
            agent_id="default-sim-agent",
            preferred_backend=BACKEND_HEADLESS_BROWSER_CDP,
        )
        with pytest.raises(CulPoolError, match="simulated"):
            pool.execute_action(
                lease.session_id, lease.fencing_token, "click", {"x": 1, "y": 2}
            )
        status = pool.status()
        assert status["failed_actions"] == 1
        assert status["succeeded_actions"] == 0
        pool.release(lease.session_id, lease.fencing_token)
    finally:
        pool.close()

    # Standalone default drivers fail closed when allow_simulated=False
    for drv in (
        HeadlessBrowserCdpDriver(),
        VirtualDisplayContainerDriver(),
        LocalDesktopExclusiveDriver(),
    ):
        handle = drv.allocate("sess-1", "agent-1")
        with pytest.raises(CulPoolError, match="simulated"):
            drv.execute(handle, "click", {"x": 1, "y": 2})

    # Injected custom driver returning simulated=True is rejected when allow_simulated=False
    class _SimCustomDriver:
        @property
        def name(self) -> str:
            return "custom_sim"

        @property
        def max_concurrency(self) -> int:
            return 2

        @property
        def physical_cursor_shared(self) -> bool:
            return False

        def allocate(self, session_id: str, agent_id: str) -> BackendHandle:
            return BackendHandle(session_id, self.name, f"custom://{session_id}")

        def execute(
            self,
            handle: BackendHandle,
            action_kind: str,
            payload: dict[str, Any] | None = None,
        ) -> dict[str, Any]:
            return {"status": "ok", "simulated": True}

        def close_handle(self, handle: BackendHandle) -> None:
            handle.closed = True

    custom_pool = CulSessionPool(
        drivers=[_SimCustomDriver()],
        kill_switch_path=tmp_path / "ks_custom",
        telemetry_path=tmp_path / "tel_custom.jsonl",
        allow_simulated=False,
    )
    try:
        lease = custom_pool.acquire(agent_id="custom-agent", preferred_backend="custom_sim")
        with pytest.raises(CulPoolError, match="[Ss]imulated"):
            custom_pool.execute_action(
                lease.session_id, lease.fencing_token, "click", {"x": 1, "y": 2}
            )
        status = custom_pool.status()
        assert status["failed_actions"] == 1
        assert status["succeeded_actions"] == 0
        custom_pool.release(lease.session_id, lease.fencing_token)
    finally:
        custom_pool.close()
