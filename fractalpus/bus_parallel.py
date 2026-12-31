"""Pure-stdlib parallel RPC helpers for Fractalpus bus operations.

Compatible with ``python -I`` (isolated mode, Python 3.10+ stdlib only).
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass
import sys
import time
from typing import Any, Callable, Generic, Iterable, TypeVar

T = TypeVar("T")
R = TypeVar("R")


@dataclass(frozen=True, slots=True)
class RpcResult(Generic[R]):
    """Structured outcome for a single parallel RPC invocation."""

    index: int
    item: Any
    ok: bool
    value: R | None = None
    error: str | None = None
    timed_out: bool = False
    elapsed_s: float = 0.0


def parallel_map_rpc(
    items: Iterable[T],
    fn: Callable[[T], R],
    max_workers: int | None = None,
    timeout_s: float = 30.0,
    *,
    retries: int = 0,
    retry_backoff_s: float = 0.5,
) -> list[RpcResult[R]]:
    """Execute ``fn(item)`` concurrently while preserving input order.

    Never drops partial results: per-item exceptions and timeouts are captured
    into ``RpcResult`` entries at their original index.

    When ``retries > 0``, items that fail with a timeout (``timed_out=True``
    or ``TimeoutError``) are retried up to ``retries`` times, sleeping
    ``retry_backoff_s * attempt`` (1-indexed) seconds before each retry round.
    Non-timeout exceptions are never retried.
    """
    item_list = list(items)
    if not item_list:
        return []

    max_retries = max(0, retries)
    results: list[RpcResult[R] | None] = [None] * len(item_list)
    pending_indices = list(range(len(item_list)))

    def _run_one(item: T) -> tuple[R, float]:
        t0 = time.perf_counter()
        val = fn(item)
        return val, time.perf_counter() - t0

    for attempt in range(max_retries + 1):
        if attempt > 0:
            delay_s = retry_backoff_s * attempt
            if delay_s > 0:
                time.sleep(delay_s)

        workers = (
            max(1, len(pending_indices))
            if max_workers is None
            else max(1, min(max_workers, len(pending_indices)))
        )
        start_round = time.perf_counter()
        next_pending: list[int] = []

        executor = ThreadPoolExecutor(max_workers=workers)
        try:
            future_to_idx = {
                executor.submit(_run_one, item_list[idx]): (idx, item_list[idx])
                for idx in pending_indices
            }
            done, not_done = wait(future_to_idx.keys(), timeout=timeout_s)

            for fut in done:
                idx, item = future_to_idx[fut]
                try:
                    val, elapsed = fut.result()
                    results[idx] = RpcResult(
                        index=idx,
                        item=item,
                        ok=True,
                        value=val,
                        elapsed_s=elapsed,
                    )
                except Exception as exc:  # noqa: BLE001
                    is_timeout = isinstance(exc, TimeoutError)
                    results[idx] = RpcResult(
                        index=idx,
                        item=item,
                        ok=False,
                        error=f"{type(exc).__name__}: {exc}",
                        timed_out=is_timeout,
                        elapsed_s=time.perf_counter() - start_round,
                    )
                    if is_timeout:
                        next_pending.append(idx)

            for fut in not_done:
                idx, item = future_to_idx[fut]
                fut.cancel()
                results[idx] = RpcResult(
                    index=idx,
                    item=item,
                    ok=False,
                    error=f"TimeoutError: exceeded {timeout_s}s",
                    timed_out=True,
                    elapsed_s=time.perf_counter() - start_round,
                )
                next_pending.append(idx)
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

        if not next_pending or attempt >= max_retries:
            break
        pending_indices = sorted(next_pending)

    return [r for r in results if r is not None]


def parallel_retire_tree(
    cids: Iterable[str],
    retire_fn: Callable[[str], R],
    *,
    max_workers: int | None = None,
    timeout_s: float = 30.0,
    retries: int = 1,
    retry_backoff_s: float = 0.5,
) -> list[RpcResult[R]]:
    """Concurrently retire a tree of conversation IDs, preserving order.

    Defaults to 1 automatic backoff retry on timeout for deep subtrees.
    """
    return parallel_map_rpc(
        cids,
        retire_fn,
        max_workers=max_workers,
        timeout_s=timeout_s,
        retries=retries,
        retry_backoff_s=retry_backoff_s,
    )


def parallel_fetch_status(
    items: Iterable[T],
    fetch_fn: Callable[[T], R],
    *,
    max_workers: int | None = None,
    timeout_s: float = 10.0,
) -> list[RpcResult[R]]:
    """Concurrently fetch status records, tuned for ``bus status --tree``."""
    return parallel_map_rpc(items, fetch_fn, max_workers=max_workers, timeout_s=timeout_s)


def parallel_launch_slots(
    slots: Iterable[T],
    launch_fn: Callable[[T], R],
    *,
    max_workers: int | None = None,
    timeout_s: float = 30.0,
) -> list[RpcResult[R]]:
    """Concurrently launch conversation slots, preserving input order."""
    return parallel_map_rpc(slots, launch_fn, max_workers=max_workers, timeout_s=timeout_s)


def _run_self_test() -> int:
    # 1. Deterministic ordering despite inverse completion times
    delays = [0.06, 0.04, 0.02, 0.01]

    def _ordered_fn(idx: int) -> int:
        time.sleep(delays[idx])
        return idx * 10

    ordered = parallel_map_rpc([0, 1, 2, 3], _ordered_fn, max_workers=4, timeout_s=2.0)
    assert [r.index for r in ordered] == [0, 1, 2, 3], f"bad indices: {ordered}"
    assert [r.value for r in ordered] == [0, 10, 20, 30], f"bad values: {ordered}"
    assert all(r.ok for r in ordered), f"expected all ok: {ordered}"

    # 2. Per-item error and timeout capture without dropping partial results
    def _mixed_fn(kind: str) -> str:
        if kind == "ok":
            return "done"
        if kind == "err":
            raise ValueError("boom")
        if kind == "slow":
            time.sleep(0.4)
            return "late"
        return kind

    mixed = parallel_map_rpc(["ok", "err", "slow"], _mixed_fn, max_workers=3, timeout_s=0.08)
    assert len(mixed) == 3, f"expected 3 results, got {len(mixed)}"
    assert mixed[0].ok and mixed[0].value == "done", f"unexpected ok slot: {mixed[0]}"
    assert (not mixed[1].ok) and (not mixed[1].timed_out) and "ValueError: boom" in (mixed[1].error or ""), (
        f"unexpected err slot: {mixed[1]}"
    )
    assert (not mixed[2].ok) and mixed[2].timed_out, f"unexpected timeout slot: {mixed[2]}"

    # 3. Tree retire & slot launch wrappers
    retired = parallel_retire_tree(["cid-1", "cid-2"], lambda c: f"retired:{c}", max_workers=2)
    assert [r.value for r in retired] == ["retired:cid-1", "retired:cid-2"]
    launched = parallel_launch_slots(["slot-a", "slot-b"], lambda s: f"launched:{s}", max_workers=2)
    assert [r.value for r in launched] == ["launched:slot-a", "launched:slot-b"]

    # 4. Mocked 22x 150ms RPC benchmark (>= 4x speedup: 3.3s serial -> < 0.6s parallel)
    n_calls = 22
    rpc_delay_s = 0.15
    serial_s = n_calls * rpc_delay_s

    def _mock_rpc(i: int) -> int:
        time.sleep(rpc_delay_s)
        return i

    t0 = time.perf_counter()
    bench = parallel_map_rpc(range(n_calls), _mock_rpc, max_workers=8, timeout_s=5.0)
    parallel_s = time.perf_counter() - t0
    speedup = serial_s / parallel_s if parallel_s > 0 else float("inf")

    assert len(bench) == n_calls and all(r.ok for r in bench), "benchmark RPCs failed"
    assert parallel_s < 0.8, f"parallel_s={parallel_s:.3f}s >= 0.8s"
    assert speedup >= 4.0, f"speedup={speedup:.2f}x < 4.0x"

    print(
        f"bus_parallel self-test PASS: "
        f"ordered=4/4 mixed=3/3 wrappers=2/2 "
        f"bench={n_calls}x{int(rpc_delay_s * 1000)}ms "
        f"serial={serial_s:.2f}s parallel={parallel_s:.3f}s speedup={speedup:.2f}x"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Parallel RPC helpers for Fractalpus bus.")
    parser.add_argument("--self-test", action="store_true", help="Run built-in unit and benchmark checks.")
    args = parser.parse_args(argv)
    if args.self_test:
        return _run_self_test()
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
