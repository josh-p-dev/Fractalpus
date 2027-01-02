"""Parallel Bus Dispatch Storm & Lock-Contention Resilience Crucible.

Exercises concurrent multi-threaded (and optionally multi-process) bus directory
mutations, shift-card atomic writes, cache invalidations, and lock contention
against real ``fractalpus.bus.directory`` and
``fractalpus.bus.directory_snapshot_cache`` APIs.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import math
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

from fractalpus.bus.directory import (
    list_bus_directory,
    load_forwarding_aliases,
    read_shift_card_cached,
    register_forwarding_alias,
)
from fractalpus.bus.directory_snapshot_cache import (
    invalidate_directory,
    invalidate_path,
)
from fractalpus.fs_atomic import is_transient_fs_error
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


@dataclass
class StormResilienceReport:
    """Deterministic JSON-serializable report for the bus storm resilience crucible."""

    ok: bool
    verification_tier: str
    mode: str
    workers: int
    ops_per_worker: int
    total_operations: int
    p50_ms: float
    p95_ms: float
    p99_ms: float
    max_ms: float
    ops_per_sec: float
    elapsed_ms: float
    lock_retry_count: int
    error_count: int
    corruption_count: int
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the report to a JSON-compatible dictionary."""
        return asdict(self)


def _percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    rank = (pct / 100.0) * (len(sorted_values) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return float(sorted_values[lo])
    frac = rank - lo
    return float(sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * frac)


def compute_envelope_sha384(envelope: dict[str, Any]) -> str:
    """Compute a deterministic SHA-384 hex digest over a canonical JSON envelope."""
    canonical = json.dumps(envelope, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha384(canonical).hexdigest()


def atomic_write_json_with_retry(
    path: pathlib.Path,
    payload: dict[str, Any],
    *,
    retry_attempts: int = 20,
    base_delay_s: float = 0.005,
) -> int:
    """Atomically write JSON to ``path`` and return the number of lock retries."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    retries = 0
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(payload, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        attempts = max(1, int(retry_attempts))
        for attempt in range(attempts):
            try:
                os.replace(tmp_name, path)
                break
            except OSError as exc:
                if not is_transient_fs_error(exc) or attempt >= attempts - 1:
                    raise
                retries += 1
                time.sleep(base_delay_s * (attempt + 1))
    except BaseException:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        raise
    return retries


def validate_shift_card_readback(
    observed: Any,
    *,
    expected_worker_id: int,
    expected_seq: int,
) -> str | None:
    """Validate a shift-card readback and return an error message if torn/corrupted."""
    if not isinstance(observed, dict):
        return f"non-dict readback for worker={expected_worker_id} seq={expected_seq}: {observed!r}"
    if observed.get("worker_id") != expected_worker_id:
        return (
            f"worker_id mismatch: expected {expected_worker_id}, "
            f"got {observed.get('worker_id')!r} (seq={expected_seq})"
        )
    if observed.get("seq") != expected_seq:
        return (
            f"seq mismatch for worker={expected_worker_id}: expected {expected_seq}, "
            f"got {observed.get('seq')!r}"
        )
    return None


def _run_threaded_worker(
    shifts_dir: pathlib.Path,
    worker_id: int,
    ops_per_worker: int,
    barrier: threading.Barrier,
    readback_validator: Callable[[Any, int, int], str | None] | None,
) -> dict[str, Any]:
    card_path = shifts_dir / f"storm_w{worker_id}.json"
    latencies: list[float] = []
    errors: list[str] = []
    lock_retries = 0
    corruption = 0
    ops = 0

    barrier.wait(timeout=30.0)
    for seq in range(1, ops_per_worker + 1):
        t0 = time.perf_counter()
        try:
            payload = {
                "cid": f"storm-{worker_id}",
                "worker_id": worker_id,
                "seq": seq,
                "pid": os.getpid(),
                "tid": threading.get_ident(),
            }
            lock_retries += atomic_write_json_with_retry(card_path, payload)
            invalidate_path(card_path)
            invalidate_directory(shifts_dir)
            verified = read_shift_card_cached(card_path)
            if readback_validator is not None:
                mismatch = readback_validator(verified, worker_id, seq)
            else:
                mismatch = validate_shift_card_readback(
                    verified,
                    expected_worker_id=worker_id,
                    expected_seq=seq,
                )
            if mismatch is not None:
                corruption += 1
                errors.append(f"worker {worker_id} seq {seq}: {mismatch}")
            listing = list_bus_directory(shifts_dir)
            if not isinstance(listing, dict) or not listing.get("ok"):
                corruption += 1
                errors.append(f"worker {worker_id} seq {seq}: invalid listing {listing!r}")
            register_forwarding_alias(
                shifts_dir,
                f"storm_old_{worker_id}_{seq}",
                f"storm_new_{worker_id}_{seq}",
            )
            aliases = load_forwarding_aliases(shifts_dir)
            if not isinstance(aliases, dict):
                corruption += 1
                errors.append(f"worker {worker_id} seq {seq}: non-dict aliases")
            ops += 1
        except Exception as exc:  # noqa: BLE001
            errors.append(f"worker {worker_id} seq {seq}: {type(exc).__name__}: {exc}")
        latencies.append((time.perf_counter() - t0) * 1000.0)

    return {
        "worker_id": worker_id,
        "ops": ops,
        "lock_retry_count": lock_retries,
        "corruption_count": corruption,
        "latencies_ms": latencies,
        "errors": errors,
    }


_MP_WORKER_SCRIPT = r"""
import json, os, pathlib, sys, tempfile, time

repo_root = sys.argv[1]
shifts_dir = pathlib.Path(sys.argv[2])
worker_id = int(sys.argv[3])
ops_per_worker = int(sys.argv[4])

if repo_root and repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from fractalpus.bus.directory import (
    list_bus_directory,
    load_forwarding_aliases,
    read_shift_card_cached,
    register_forwarding_alias,
)
from fractalpus.bus.directory_snapshot_cache import invalidate_directory, invalidate_path
from fractalpus.crucibles.bus_storm_resilience_crucible import (
    atomic_write_json_with_retry,
    validate_shift_card_readback,
)

card_path = shifts_dir / f"storm_w{worker_id}.json"
latencies = []
errors = []
lock_retries = 0
corruption = 0
ops = 0

for seq in range(1, ops_per_worker + 1):
    t0 = time.perf_counter()
    try:
        payload = {
            "cid": f"storm-{worker_id}",
            "worker_id": worker_id,
            "seq": seq,
            "pid": os.getpid(),
        }
        lock_retries += atomic_write_json_with_retry(card_path, payload)
        invalidate_path(card_path)
        invalidate_directory(shifts_dir)
        verified = read_shift_card_cached(card_path)
        mismatch = validate_shift_card_readback(
            verified,
            expected_worker_id=worker_id,
            expected_seq=seq,
        )
        if mismatch is not None:
            corruption += 1
            errors.append(f"worker {worker_id} seq {seq}: {mismatch}")
        listing = list_bus_directory(shifts_dir)
        if not isinstance(listing, dict) or not listing.get("ok"):
            corruption += 1
            errors.append(f"worker {worker_id} seq {seq}: invalid listing {listing!r}")
        register_forwarding_alias(
            shifts_dir,
            f"storm_old_{worker_id}_{seq}",
            f"storm_new_{worker_id}_{seq}",
        )
        aliases = load_forwarding_aliases(shifts_dir)
        if not isinstance(aliases, dict):
            corruption += 1
            errors.append(f"worker {worker_id} seq {seq}: non-dict aliases")
        ops += 1
    except Exception as exc:
        errors.append(f"worker {worker_id} seq {seq}: {type(exc).__name__}: {exc}")
    latencies.append((time.perf_counter() - t0) * 1000.0)

print(json.dumps({
    "worker_id": worker_id,
    "ops": ops,
    "lock_retry_count": lock_retries,
    "corruption_count": corruption,
    "latencies_ms": latencies,
    "errors": errors,
}))
"""


def _spawn_multiprocess_worker(
    repo_root: str,
    shifts_dir: pathlib.Path,
    worker_id: int,
    ops_per_worker: int,
) -> dict[str, Any]:
    cmd = [
        sys.executable,
        "-c",
        _MP_WORKER_SCRIPT,
        repo_root,
        str(shifts_dir),
        str(worker_id),
        str(ops_per_worker),
    ]
    try:
        proc = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            timeout=120.0,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "worker_id": worker_id,
            "ops": 0,
            "lock_retry_count": 0,
            "corruption_count": 0,
            "latencies_ms": [],
            "errors": [f"worker {worker_id}: subprocess failed: {type(exc).__name__}: {exc}"],
        }
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-400:]
        return {
            "worker_id": worker_id,
            "ops": 0,
            "lock_retry_count": 0,
            "corruption_count": 0,
            "latencies_ms": [],
            "errors": [f"worker {worker_id}: exit={proc.returncode} {detail}"],
        }
    lines = (proc.stdout or "").strip().splitlines()
    if not lines:
        return {
            "worker_id": worker_id,
            "ops": 0,
            "lock_retry_count": 0,
            "corruption_count": 0,
            "latencies_ms": [],
            "errors": [f"worker {worker_id}: empty stdout"],
        }
    try:
        return json.loads(lines[-1])
    except ValueError as exc:
        return {
            "worker_id": worker_id,
            "ops": 0,
            "lock_retry_count": 0,
            "corruption_count": 1,
            "latencies_ms": [],
            "errors": [f"worker {worker_id}: invalid worker JSON: {exc}"],
        }


def _execute_storm(
    shifts_dir: pathlib.Path,
    *,
    workers: int,
    ops_per_worker: int,
    multiprocess: bool,
    readback_validator: Callable[[Any, int, int], str | None] | None,
) -> StormResilienceReport:
    shifts_dir.mkdir(parents=True, exist_ok=True)
    repo_root = str(pathlib.Path(__file__).resolve().parents[2])
    latencies: list[float] = []
    errors: list[str] = []
    total_ops = 0
    lock_retry_count = 0
    corruption_count = 0

    t_start = time.perf_counter()
    if multiprocess:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                pool.submit(_spawn_multiprocess_worker, repo_root, shifts_dir, wid, ops_per_worker)
                for wid in range(workers)
            ]
            for fut in concurrent.futures.as_completed(futures):
                report = fut.result()
                total_ops += int(report.get("ops", 0))
                lock_retry_count += int(report.get("lock_retry_count", 0))
                corruption_count += int(report.get("corruption_count", 0))
                latencies.extend(
                    float(v) for v in report.get("latencies_ms", []) if isinstance(v, (int, float))
                )
                errors.extend(str(e) for e in report.get("errors", []))
        mode = "multiprocess"
        verification_tier = "live_verified"
    else:
        barrier = threading.Barrier(workers)
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                pool.submit(
                    _run_threaded_worker,
                    shifts_dir,
                    wid,
                    ops_per_worker,
                    barrier,
                    readback_validator,
                )
                for wid in range(workers)
            ]
            for fut in concurrent.futures.as_completed(futures):
                report = fut.result()
                total_ops += int(report.get("ops", 0))
                lock_retry_count += int(report.get("lock_retry_count", 0))
                corruption_count += int(report.get("corruption_count", 0))
                latencies.extend(
                    float(v) for v in report.get("latencies_ms", []) if isinstance(v, (int, float))
                )
                errors.extend(str(e) for e in report.get("errors", []))
        mode = "threaded"
        verification_tier = "unit_verified"

    elapsed_ms = (time.perf_counter() - t_start) * 1000.0
    latencies.sort()
    p50_ms = _percentile(latencies, 50.0)
    p95_ms = _percentile(latencies, 95.0)
    p99_ms = _percentile(latencies, 99.0)
    max_ms = float(latencies[-1]) if latencies else 0.0
    ops_per_sec = (total_ops / (elapsed_ms / 1000.0)) if elapsed_ms > 0 else 0.0
    error_count = len(errors)
    ok = corruption_count == 0 and error_count == 0

    return StormResilienceReport(
        ok=ok,
        verification_tier=verification_tier,
        mode=mode,
        workers=workers,
        ops_per_worker=ops_per_worker,
        total_operations=total_ops,
        p50_ms=round(p50_ms, 3),
        p95_ms=round(p95_ms, 3),
        p99_ms=round(p99_ms, 3),
        max_ms=round(max_ms, 3),
        ops_per_sec=round(ops_per_sec, 3),
        elapsed_ms=round(elapsed_ms, 3),
        lock_retry_count=lock_retry_count,
        error_count=error_count,
        corruption_count=corruption_count,
        errors=errors,
    )


def run_bus_storm_resilience_crucible(
    *,
    workers: int | None = None,
    ops_per_worker: int = 8,
    multiprocess: bool = False,
    work_dir: pathlib.Path | str | None = None,
    readback_validator: Callable[[Any, int, int], str | None] | None = None,
) -> StormResilienceReport:
    """Run the parallel bus dispatch storm and lock-contention resilience crucible."""
    cpu = os.cpu_count() or 2
    eff_workers = int(workers) if workers is not None else max(2, cpu // 2)
    eff_ops = int(ops_per_worker)

    if eff_workers < 1:
        raise ValueError(f"workers must be >= 1, got {eff_workers}")
    if eff_ops < 1:
        raise ValueError(f"ops_per_worker must be >= 1, got {eff_ops}")

    if work_dir is not None:
        return _execute_storm(
            pathlib.Path(work_dir),
            workers=eff_workers,
            ops_per_worker=eff_ops,
            multiprocess=multiprocess,
            readback_validator=readback_validator,
        )

    with tempfile.TemporaryDirectory(prefix="bus_storm_crucible_") as tmp:
        return _execute_storm(
            pathlib.Path(tmp) / "shifts",
            workers=eff_workers,
            ops_per_worker=eff_ops,
            multiprocess=multiprocess,
            readback_validator=readback_validator,
        )


def run_100k_storm_soak(
    *,
    message_count: int = 100_000,
    lanes: int = 8,
    inject_drop_indices: Sequence[int] | None = None,
    inject_causal_inversion_indices: Sequence[int] | None = None,
    inject_tamper_indices: Sequence[int] | None = None,
    measure_memory: bool = False,
) -> Any:
    """Delegate to the 100K-message bus storm & SHA-384 soak crucible."""
    from fractalpus.crucibles.bus_100k_storm_soak_crucible import (
        run_bus_100k_storm_soak_crucible,
    )

    return run_bus_100k_storm_soak_crucible(
        message_count=message_count,
        lanes=lanes,
        inject_drop_indices=inject_drop_indices,
        inject_causal_inversion_indices=inject_causal_inversion_indices,
        inject_tamper_indices=inject_tamper_indices,
        measure_memory=measure_memory,
    )


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint outputting a JSON ``StormResilienceReport``."""
    parser = argparse.ArgumentParser(
        prog="bus_storm_resilience_crucible",
        description="Run the Parallel Bus Dispatch Storm & Lock-Contention Resilience Crucible.",
    )
    parser.add_argument("--workers", type=int, default=None, help="Concurrent worker count.")
    parser.add_argument("--ops-per-worker", type=int, default=8, help="Operations per worker.")
    parser.add_argument(
        "--multiprocess",
        action="store_true",
        help="Run workers in real child OS processes (live_verified tier).",
    )
    parser.add_argument("--work-dir", type=str, default=None, help="Optional bus directory path.")
    args = parser.parse_args(argv)

    report = run_bus_storm_resilience_crucible(
        workers=args.workers,
        ops_per_worker=args.ops_per_worker,
        multiprocess=args.multiprocess,
        work_dir=args.work_dir,
    )
    print(json.dumps(report.to_dict(), sort_keys=True))
    return 0 if report.ok else 1


__all__ = [
    "StormResilienceReport",
    "atomic_write_json_with_retry",
    "compute_envelope_sha384",
    "main",
    "run_100k_storm_soak",
    "run_bus_storm_resilience_crucible",
    "validate_shift_card_readback",
]


if __name__ == "__main__":
    raise SystemExit(main())
