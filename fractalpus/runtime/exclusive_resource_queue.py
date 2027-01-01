"""Serialized single-writer exclusive-resource job queue and off-resource prep scheduler.

Allows multiple parallel off-resource preparation tasks (exploration, validation,
artifact staging) to execute concurrently while feeding prepared jobs into a single
serialized exclusive-resource runner with:
- Zero-gap lookahead handoff between ready prepared jobs
- Priority ordering with aging-based FIFO starvation prevention
- Deterministic ``try/finally`` lease acquisition, error isolation, and cleanup
- Real backpressure governed by caller-supplied headroom/readiness callbacks
  (no invented concurrency caps)
- Structured telemetry receipts with zero hardcoded usernames or machine-local paths
"""

from __future__ import annotations

import heapq
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from enum import Enum
from types import TracebackType
from typing import Any, Self


class JobStatus(str, Enum):
    """Lifecycle states for a job in :class:`ExclusiveResourceQueue`."""

    PENDING = "pending"
    PREPARING = "preparing"
    READY = "ready"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    PREP_FAILED = "prep_failed"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class JobReceipt:
    """Structured telemetry record emitted when a job reaches a terminal state."""

    job_id: str
    priority: int
    status: JobStatus
    prep_duration_s: float
    wait_duration_s: float
    run_duration_s: float
    cleanup_ok: bool
    cleanup_error: str | None
    error: str | None
    submitted_at: float
    ready_at: float | None
    started_at: float | None
    finished_at: float
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class ExclusiveJobSpec:
    """Specification for a job with optional parallel off-resource prep."""

    job_id: str
    run_fn: Callable[[Any], Any]
    prepare_fn: Callable[[], Any] | None = None
    cleanup_fn: Callable[[Any, BaseException | None], None] | None = None
    priority: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)


class JobHandle:
    """Handle returned by :meth:`ExclusiveResourceQueue.submit`."""

    def __init__(self, job_id: str, queue: ExclusiveResourceQueue) -> None:
        self.job_id = job_id
        self._queue = queue
        self._done = threading.Event()
        self._receipt: JobReceipt | None = None
        self._result: Any = None

    def _resolve(self, receipt: JobReceipt, result: Any = None) -> None:
        self._receipt = receipt
        self._result = result
        self._done.set()

    def result(self, timeout: float | None = None) -> Any:
        """Wait for completion and return the job's return value (or None)."""
        if not self._done.wait(timeout=timeout):
            raise TimeoutError(f"Timed out waiting for job {self.job_id!r}")
        return self._result

    def receipt(self, timeout: float | None = None) -> JobReceipt:
        """Wait for completion and return its :class:`JobReceipt`."""
        if not self._done.wait(timeout=timeout):
            raise TimeoutError(f"Timed out waiting for receipt of job {self.job_id!r}")
        assert self._receipt is not None
        return self._receipt

    def done(self) -> bool:
        return self._done.is_set()

    def cancel(self) -> bool:
        return self._queue.cancel(self.job_id)


@dataclass
class _JobState:
    spec: ExclusiveJobSpec
    handle: JobHandle
    seq: int
    submitted_at: float
    status: JobStatus = JobStatus.PENDING
    cancelled: bool = False
    payload: Any = None
    ready_at: float | None = None
    prep_duration_s: float = 0.0
    prep_future: Future[Any] | None = None
    finished: bool = False


class ExclusiveResourceQueue:
    """Parallel off-resource prep + serialized single-writer exclusive runner."""

    def __init__(
        self,
        *,
        owner_check_fn: Callable[[], bool] | None = None,
        cleanup_hook: Callable[[str, Any, BaseException | None], None] | None = None,
        telemetry_sink: Callable[[JobReceipt], None] | None = None,
        backpressure_fn: Callable[[], bool] | None = None,
        aging_interval_s: float = 1.0,
        aging_boost_per_interval: float = 1.0,
        backpressure_poll_s: float = 0.01,
        prep_executor: ThreadPoolExecutor | None = None,
        autostart: bool = True,
    ) -> None:
        if aging_interval_s <= 0:
            raise ValueError("aging_interval_s must be positive")
        if backpressure_poll_s <= 0:
            raise ValueError("backpressure_poll_s must be positive")

        self._owner_check_fn = owner_check_fn
        self._cleanup_hook = cleanup_hook
        self._telemetry_sink = telemetry_sink
        self._backpressure_fn = backpressure_fn
        self._aging_interval_s = aging_interval_s
        self._aging_boost_per_interval = aging_boost_per_interval
        self._backpressure_poll_s = backpressure_poll_s

        self._owns_executor = prep_executor is None
        self._prep_executor = (
            prep_executor if prep_executor is not None else ThreadPoolExecutor(thread_name_prefix="erq-prep")
        )

        self._cond = threading.Condition()
        self._exclusive_lock = threading.Lock()
        self._jobs: dict[str, _JobState] = {}
        self._ready_list: list[_JobState] = []
        self._receipts: list[JobReceipt] = []
        self._seq = 0
        self._stopping = False
        self._runner_thread: threading.Thread | None = None

        if autostart:
            self.start()

    def start(self) -> None:
        """Start the single-writer exclusive-resource runner thread."""
        with self._cond:
            if self._runner_thread is not None and self._runner_thread.is_alive():
                return
            self._stopping = False
            self._runner_thread = threading.Thread(
                target=self._runner_loop,
                name="erq-exclusive-runner",
                daemon=True,
            )
            self._runner_thread.start()

    def stop(self, *, wait: bool = True, timeout: float | None = None) -> None:
        """Signal the runner to stop after draining (or immediately if not waiting)."""
        with self._cond:
            self._stopping = True
            self._cond.notify_all()
            thread = self._runner_thread
        if wait and thread is not None:
            thread.join(timeout=timeout)
        if self._owns_executor:
            self._prep_executor.shutdown(wait=wait)

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.stop(wait=True)

    def submit(self, spec: ExclusiveJobSpec) -> JobHandle:
        """Submit a job. Its ``prepare_fn`` starts immediately off-resource."""
        now = time.monotonic()
        with self._cond:
            if spec.job_id in self._jobs:
                raise ValueError(f"Duplicate job_id: {spec.job_id!r}")
            handle = JobHandle(spec.job_id, self)
            self._seq += 1
            state = _JobState(
                spec=spec,
                handle=handle,
                seq=self._seq,
                submitted_at=now,
                status=JobStatus.PREPARING if spec.prepare_fn is not None else JobStatus.READY,
            )
            self._jobs[spec.job_id] = state

            if spec.prepare_fn is None:
                state.ready_at = now
                self._ready_list.append(state)
                self._cond.notify_all()
                return handle

            state.prep_future = self._prep_executor.submit(self._run_prep, state)
            return handle

    def cancel(self, job_id: str) -> bool:
        """Request cancellation of a pending/preparing/ready job."""
        state_to_finalize: _JobState | None = None
        with self._cond:
            state = self._jobs.get(job_id)
            if state is None or state.finished or state.status == JobStatus.RUNNING:
                return False
            state.cancelled = True
            if state.status == JobStatus.READY:
                try:
                    self._ready_list.remove(state)
                except ValueError:
                    pass
                state_to_finalize = state
                self._cond.notify_all()
            elif state.prep_future is not None:
                state.prep_future.cancel()
        if state_to_finalize is not None:
            self._finalize_cancelled(state_to_finalize)
        return True

    def receipts(self) -> list[JobReceipt]:
        """Return a snapshot of all emitted :class:`JobReceipt` records."""
        with self._cond:
            return list(self._receipts)

    def wait_all(self, timeout: float | None = None) -> list[JobReceipt]:
        """Wait until all currently submitted jobs reach a terminal state."""
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cond:
            while any(not j.finished for j in self._jobs.values()):
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise TimeoutError("Timed out waiting for ExclusiveResourceQueue jobs")
                self._cond.wait(timeout=remaining)
            return list(self._receipts)

    def _run_prep(self, state: _JobState) -> None:
        prep_start = time.monotonic()
        try:
            with self._cond:
                if state.cancelled:
                    self._finalize_cancelled_locked(state, prep_duration_s=0.0)
                    return
            payload = state.spec.prepare_fn()  # type: ignore[misc]
            prep_duration = time.monotonic() - prep_start
            finalize_cancelled = False
            with self._cond:
                state.prep_duration_s = prep_duration
                state.payload = payload
                if state.cancelled:
                    finalize_cancelled = True
                else:
                    state.ready_at = time.monotonic()
                    state.status = JobStatus.READY
                    self._ready_list.append(state)
                    self._cond.notify_all()
            if finalize_cancelled:
                self._finalize_cancelled(state)
        except BaseException as exc:  # noqa: BLE001
            prep_duration = time.monotonic() - prep_start
            cleanup_ok, cleanup_error = self._invoke_cleanup(state, exc)
            now = time.monotonic()
            receipt = JobReceipt(
                job_id=state.spec.job_id,
                priority=state.spec.priority,
                status=JobStatus.PREP_FAILED,
                prep_duration_s=prep_duration,
                wait_duration_s=0.0,
                run_duration_s=0.0,
                cleanup_ok=cleanup_ok,
                cleanup_error=cleanup_error,
                error=f"{type(exc).__name__}: {exc}",
                submitted_at=state.submitted_at,
                ready_at=None,
                started_at=None,
                finished_at=now,
                metadata=dict(state.spec.metadata),
            )
            self._emit_receipt(state, receipt, None)

    def _pop_next_ready_locked(self, now: float) -> _JobState | None:
        if not self._ready_list:
            return None
        # Compute aging-adjusted effective priority to prevent starvation.
        heap: list[tuple[float, int, int, _JobState]] = []
        for idx, state in enumerate(self._ready_list):
            waited = max(0.0, now - (state.ready_at or state.submitted_at))
            effective = state.spec.priority + (waited / self._aging_interval_s) * self._aging_boost_per_interval
            # Min-heap on (-effective, seq) -> highest effective priority, then FIFO.
            heapq.heappush(heap, (-effective, state.seq, idx, state))
        _, _, chosen_idx, chosen = heapq.heappop(heap)
        self._ready_list.pop(chosen_idx)
        return chosen

    def _runner_loop(self) -> None:
        while True:
            state: _JobState | None = None
            with self._cond:
                while not self._ready_list and not self._stopping:
                    self._cond.wait()
                if not self._ready_list and self._stopping:
                    return
                if self._backpressure_fn is not None and self._backpressure_fn():
                    self._cond.wait(timeout=self._backpressure_poll_s)
                    continue
                if self._owner_check_fn is not None and not self._owner_check_fn():
                    self._cond.wait(timeout=self._backpressure_poll_s)
                    continue
                state = self._pop_next_ready_locked(time.monotonic())
                if state is None:
                    continue
                if state.cancelled:
                    finalize = True
                else:
                    finalize = False
                    state.status = JobStatus.RUNNING
            if finalize:
                self._finalize_cancelled(state)
                continue
            self._execute_exclusive(state)

    def _execute_exclusive(self, state: _JobState) -> None:
        started_at = time.monotonic()
        wait_duration = max(0.0, started_at - (state.ready_at or state.submitted_at))
        status = JobStatus.COMPLETED
        error: str | None = None
        run_exc: BaseException | None = None
        result: Any = None
        cleanup_ok = True
        cleanup_error: str | None = None

        with self._exclusive_lock:
            try:
                result = state.spec.run_fn(state.payload)
            except BaseException as exc:  # noqa: BLE001
                run_exc = exc
                status = JobStatus.FAILED
                error = f"{type(exc).__name__}: {exc}"
            finally:
                cleanup_ok, cleanup_error = self._invoke_cleanup(state, run_exc)

        finished_at = time.monotonic()
        run_duration = max(0.0, finished_at - started_at)
        receipt = JobReceipt(
            job_id=state.spec.job_id,
            priority=state.spec.priority,
            status=status,
            prep_duration_s=state.prep_duration_s,
            wait_duration_s=wait_duration,
            run_duration_s=run_duration,
            cleanup_ok=cleanup_ok,
            cleanup_error=cleanup_error,
            error=error,
            submitted_at=state.submitted_at,
            ready_at=state.ready_at,
            started_at=started_at,
            finished_at=finished_at,
            metadata=dict(state.spec.metadata),
        )
        self._emit_receipt(state, receipt, result)

    def _invoke_cleanup(self, state: _JobState, exc: BaseException | None) -> tuple[bool, str | None]:
        errors: list[str] = []
        if state.spec.cleanup_fn is not None:
            try:
                state.spec.cleanup_fn(state.payload, exc)
            except BaseException as c_exc:  # noqa: BLE001
                errors.append(f"cleanup_fn: {type(c_exc).__name__}: {c_exc}")
        if self._cleanup_hook is not None:
            try:
                self._cleanup_hook(state.spec.job_id, state.payload, exc)
            except BaseException as h_exc:  # noqa: BLE001
                errors.append(f"cleanup_hook: {type(h_exc).__name__}: {h_exc}")
        if errors:
            return False, "; ".join(errors)
        return True, None

    def _finalize_cancelled_locked(self, state: _JobState, *, prep_duration_s: float) -> None:
        now = time.monotonic()
        receipt = JobReceipt(
            job_id=state.spec.job_id,
            priority=state.spec.priority,
            status=JobStatus.CANCELLED,
            prep_duration_s=prep_duration_s,
            wait_duration_s=0.0,
            run_duration_s=0.0,
            cleanup_ok=True,
            cleanup_error=None,
            error=None,
            submitted_at=state.submitted_at,
            ready_at=state.ready_at,
            started_at=None,
            finished_at=now,
            metadata=dict(state.spec.metadata),
        )
        state.status = JobStatus.CANCELLED
        state.finished = True
        self._receipts.append(receipt)
        state.handle._resolve(receipt, None)
        self._cond.notify_all()
        if self._telemetry_sink is not None:
            self._telemetry_sink(receipt)

    def _finalize_cancelled(self, state: _JobState) -> None:
        cleanup_ok, cleanup_error = self._invoke_cleanup(state, None)
        now = time.monotonic()
        receipt = JobReceipt(
            job_id=state.spec.job_id,
            priority=state.spec.priority,
            status=JobStatus.CANCELLED,
            prep_duration_s=state.prep_duration_s,
            wait_duration_s=max(0.0, now - (state.ready_at or state.submitted_at)),
            run_duration_s=0.0,
            cleanup_ok=cleanup_ok,
            cleanup_error=cleanup_error,
            error=None,
            submitted_at=state.submitted_at,
            ready_at=state.ready_at,
            started_at=None,
            finished_at=now,
            metadata=dict(state.spec.metadata),
        )
        self._emit_receipt(state, receipt, None)

    def _emit_receipt(self, state: _JobState, receipt: JobReceipt, result: Any) -> None:
        with self._cond:
            if state.finished:
                return
            state.status = receipt.status
            state.finished = True
            self._receipts.append(receipt)
            state.handle._resolve(receipt, result)
            self._cond.notify_all()
        if self._telemetry_sink is not None:
            self._telemetry_sink(receipt)
