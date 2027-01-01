"""Behavior-focused unit tests for ExclusiveResourceQueue."""

from __future__ import annotations

import ast
import itertools
import pathlib
import threading
import time

from fractalpus.runtime.exclusive_resource_queue import (
    ExclusiveJobSpec,
    ExclusiveResourceQueue,
    JobReceipt,
    JobStatus,
)


def test_strict_mutual_exclusion() -> None:
    """Never more than one exclusive-resource writer executes at a time."""
    active = 0
    max_active = 0
    guard = threading.Lock()

    def make_run(idx: int):
        def _run(payload: object) -> int:
            nonlocal active, max_active
            with guard:
                active += 1
                max_active = max(max_active, active)
            try:
                time.sleep(0.015)
                return idx
            finally:
                with guard:
                    active -= 1

        return _run

    with ExclusiveResourceQueue() as queue:
        handles = [
            queue.submit(ExclusiveJobSpec(job_id=f"job-{i}", run_fn=make_run(i)))
            for i in range(6)
        ]
        results = [h.result(timeout=5.0) for h in handles]

    assert sorted(results) == list(range(6))
    assert max_active == 1


def test_parallel_prep_overlaps_exclusive_execution() -> None:
    """Off-resource prep for job B executes concurrently while job A runs exclusively."""
    job_a_running = threading.Event()
    job_b_prep_during_a = threading.Event()
    release_a = threading.Event()

    def run_a(_payload: object) -> str:
        job_a_running.set()
        assert release_a.wait(timeout=5.0), "Job B prep never overlapped Job A"
        return "a"

    def prep_b() -> str:
        assert job_a_running.wait(timeout=5.0)
        job_b_prep_during_a.set()
        release_a.set()
        return "prepared-b"

    def run_b(payload: object) -> str:
        return f"ran-{payload}"

    with ExclusiveResourceQueue() as queue:
        ha = queue.submit(ExclusiveJobSpec(job_id="a", run_fn=run_a))
        hb = queue.submit(ExclusiveJobSpec(job_id="b", prepare_fn=prep_b, run_fn=run_b))
        assert ha.result(timeout=5.0) == "a"
        assert hb.result(timeout=5.0) == "ran-prepared-b"

    assert job_b_prep_during_a.is_set()


def test_zero_gap_handoff_for_prestaged_jobs() -> None:
    """Pre-staged ready jobs transition with minimal handoff gap."""
    intervals: list[tuple[float, float]] = []

    def _run(_payload: object) -> None:
        start = time.monotonic()
        time.sleep(0.01)
        intervals.append((start, time.monotonic()))

    with ExclusiveResourceQueue(autostart=False) as queue:
        for i in range(4):
            queue.submit(ExclusiveJobSpec(job_id=f"pre-{i}", run_fn=_run))
        # autostart=False inside __enter__ calls start() immediately on enter;
        # wait for all 4 jobs to complete.
        receipts = queue.wait_all(timeout=5.0)

    assert len(receipts) == 4
    assert all(r.status == JobStatus.COMPLETED for r in receipts)
    for (_, end_prev), (start_next, _) in itertools.pairwise(intervals):
        gap = start_next - end_prev
        assert gap < 0.05, f"Unexpected idle handoff gap: {gap:.4f}s"


def test_deterministic_cleanup_on_run_and_prep_failure_and_cancel() -> None:
    """Cleanup runs on job failure, prep failure, and cancellation."""
    cleaned: list[tuple[str, bool]] = []
    emitted: list[JobReceipt] = []

    def _hook(job_id: str, _payload: object, exc: BaseException | None) -> None:
        cleaned.append((job_id, exc is not None))

    def _fail_run(_payload: object) -> None:
        raise RuntimeError("boom-run")

    def _fail_prep() -> None:
        raise ValueError("boom-prep")

    blocker = threading.Event()
    in_blocker = threading.Event()

    def _block(_payload: object) -> str:
        in_blocker.set()
        blocker.wait(timeout=5.0)
        return "ok"

    with ExclusiveResourceQueue(cleanup_hook=_hook, telemetry_sink=emitted.append) as queue:
        h_block = queue.submit(ExclusiveJobSpec(job_id="blocker", run_fn=_block))
        assert in_blocker.wait(timeout=5.0)

        h_fail = queue.submit(ExclusiveJobSpec(job_id="fail-run", run_fn=_fail_run))
        h_prep = queue.submit(ExclusiveJobSpec(job_id="fail-prep", prepare_fn=_fail_prep, run_fn=lambda _: None))
        h_cancel = queue.submit(ExclusiveJobSpec(job_id="cancel-me", run_fn=lambda _: "never"))
        cancelled = h_cancel.cancel()

        blocker.set()
        receipts = queue.wait_all(timeout=5.0)

    assert cancelled is True
    assert h_block.receipt().status == JobStatus.COMPLETED
    assert h_fail.receipt().status == JobStatus.FAILED
    assert h_fail.receipt().cleanup_ok is True
    assert "boom-run" in (h_fail.receipt().error or "")
    assert h_prep.receipt().status == JobStatus.PREP_FAILED
    assert h_prep.receipt().cleanup_ok is True
    assert "boom-prep" in (h_prep.receipt().error or "")
    assert h_cancel.receipt().status == JobStatus.CANCELLED
    assert len(receipts) == 4
    assert len(emitted) == 4
    assert ("fail-run", True) in cleaned
    assert ("fail-prep", True) in cleaned
    assert ("cancel-me", False) in cleaned


def test_aging_prevents_starvation() -> None:
    """A long-waiting low-priority job is promoted above newly arriving higher-priority jobs."""
    order: list[str] = []

    def _make_run(name: str):
        def _run(_payload: object) -> None:
            order.append(name)

        return _run

    with ExclusiveResourceQueue(
        autostart=False,
        aging_interval_s=0.02,
        aging_boost_per_interval=10.0,
    ) as queue:
        # Submit low-priority job earlier, let it age while runner hasn't started yet.
        queue.submit(ExclusiveJobSpec(job_id="low-old", priority=0, run_fn=_make_run("low-old")))
        time.sleep(0.06)
        queue.submit(ExclusiveJobSpec(job_id="high-new", priority=10, run_fn=_make_run("high-new")))
        queue.wait_all(timeout=5.0)

    assert order[0] == "low-old"
    assert order[1] == "high-new"


def test_backpressure_defers_dispatch_until_clear() -> None:
    """When backpressure_fn returns True, runner waits without dropping jobs."""
    pressure = True
    checks = 0

    def _bp() -> bool:
        nonlocal checks
        checks += 1
        return pressure

    with ExclusiveResourceQueue(backpressure_fn=_bp, backpressure_poll_s=0.01) as queue:
        h = queue.submit(ExclusiveJobSpec(job_id="bp-job", run_fn=lambda _: "done"))
        time.sleep(0.04)
        assert not h.done()
        pressure = False
        assert h.result(timeout=5.0) == "done"

    assert checks >= 2


def test_no_invented_cap_constants() -> None:
    """Ensure module contains zero INVENTED_CAP constant names."""
    src_path = pathlib.Path(__file__).resolve().parents[1] / "fractalpus" / "runtime" / "exclusive_resource_queue.py"
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    banned_prefixes = ("HARD_CAP_", "MAX_WORKERS", "MAX_TABS", "CLAMP_")
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id.startswith(banned_prefixes):
            raise AssertionError(f"Found banned INVENTED_CAP identifier: {node.id}")


def test_host_governor_queue_status_cli(capsys) -> None:
    """host-governor --queue-status --json wires and reports ExclusiveResourceQueue readiness."""
    import json

    from fractalpus.commands import host_governor_cmd

    rc = host_governor_cmd.main(["--queue-status", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["organ"] == "exclusive_resource_queue"
    assert payload["status"] == "ready"
    assert payload["receipt_count"] == 0
