"""Live multi-process bus-directory scale stress crucible.

Exercises real ``fractalpus.bus.directory`` and
``fractalpus.bus.directory_snapshot_cache`` APIs across concurrent OS child
processes spawned via ``sys.executable -c`` so the crucible runs reliably on
Windows without ``multiprocessing`` spawn/pickling edge cases.
"""

from __future__ import annotations

import concurrent.futures
import json
import math
import os
import pathlib
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from typing import Any

from fractalpus.bus.directory import (
    list_bus_directory,
    load_forwarding_aliases,
    read_shift_card_cached,
)
from fractalpus.bus.directory_snapshot_cache import (
    invalidate_directory,
    invalidate_path,
)
from fractalpus.crucibles.bus_storm_resilience_crucible import (
    StormResilienceReport,
    run_bus_storm_resilience_crucible,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_WRITER_SCRIPT = r"""
import json, os, pathlib, sys, tempfile, time

repo_root = sys.argv[1]
shifts_dir = pathlib.Path(sys.argv[2])
worker_id = int(sys.argv[3])
mutations = int(sys.argv[4])

if repo_root and repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from fractalpus.bus.directory import read_shift_card_cached, register_forwarding_alias
from fractalpus.bus.directory_snapshot_cache import invalidate_directory, invalidate_path

def atomic_write(path: pathlib.Path, payload: dict) -> None:
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(payload, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        for attempt in range(20):
            try:
                os.replace(tmp_name, path)
                break
            except PermissionError:
                if attempt == 19:
                    raise
                time.sleep(0.005 * (attempt + 1))
    except BaseException:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        raise

card_path = shifts_dir / f"shift_w{worker_id}.json"
latencies = []
errors = []
corruption = 0
ops = 0

for seq in range(1, mutations + 1):
    t0 = time.perf_counter()
    try:
        payload = {
            "cid": f"writer-{worker_id}",
            "writer_id": worker_id,
            "version": seq,
            "pid": os.getpid(),
        }
        atomic_write(card_path, payload)
        invalidate_path(card_path)
        invalidate_directory(shifts_dir)
        verified = read_shift_card_cached(card_path)
        if not isinstance(verified, dict) or verified.get("version") != seq or verified.get("writer_id") != worker_id:
            corruption += 1
            errors.append(f"writer {worker_id} seq {seq}: readback mismatch {verified!r}")
        if worker_id == 0:
            register_forwarding_alias(shifts_dir, f"alias_old_{seq}", f"alias_new_{seq}")
        ops += 1
    except Exception as exc:
        errors.append(f"writer {worker_id} seq {seq}: {type(exc).__name__}: {exc}")
    latencies.append((time.perf_counter() - t0) * 1000.0)

print(json.dumps({
    "ok": not errors and corruption == 0,
    "worker_id": worker_id,
    "role": "writer",
    "ops": ops,
    "corruption_count": corruption,
    "latencies_ms": latencies,
    "errors": errors,
}))
"""

_READER_SCRIPT = r"""
import json, pathlib, sys, time

repo_root = sys.argv[1]
shifts_dir = pathlib.Path(sys.argv[2])
worker_id = int(sys.argv[3])
reads = int(sys.argv[4])

if repo_root and repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from fractalpus.bus.directory import (
    list_bus_directory,
    load_forwarding_aliases,
    read_shift_card_cached,
)

latencies = []
errors = []
corruption = 0
ops = 0

for seq in range(1, reads + 1):
    t0 = time.perf_counter()
    try:
        listing = list_bus_directory(shifts_dir)
        if not isinstance(listing, dict) or not listing.get("ok"):
            corruption += 1
            errors.append(f"reader {worker_id} seq {seq}: bad listing {listing!r}")
        entries = listing.get("entries", []) if isinstance(listing, dict) else []
        for name in entries:
            if not isinstance(name, str):
                continue
            card = read_shift_card_cached(shifts_dir / name)
            if card is not None and not isinstance(card, dict):
                corruption += 1
                errors.append(f"reader {worker_id} seq {seq}: non-dict card {name}")
        aliases = load_forwarding_aliases(shifts_dir)
        if not isinstance(aliases, dict):
            corruption += 1
            errors.append(f"reader {worker_id} seq {seq}: non-dict aliases")
        ops += 1
    except Exception as exc:
        corruption += 1
        errors.append(f"reader {worker_id} seq {seq}: {type(exc).__name__}: {exc}")
    latencies.append((time.perf_counter() - t0) * 1000.0)

print(json.dumps({
    "ok": not errors and corruption == 0,
    "worker_id": worker_id,
    "role": "reader",
    "ops": ops,
    "corruption_count": corruption,
    "latencies_ms": latencies,
    "errors": errors,
}))
"""


@dataclass
class BusScaleDirectoryCrucibleResult:
    """Structured result for the multi-process bus-directory scale crucible."""

    total_operations: int
    writer_processes: int
    reader_processes: int
    mutations_per_worker: int
    reads_per_worker: int
    corruption_count: int
    lost_updates_count: int
    p50_ms: float
    p95_ms: float
    max_ms: float
    ops_per_sec: float
    elapsed_ms: float
    passed: bool
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the crucible result to a JSON-compatible dictionary."""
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


def _spawn_worker(
    script: str,
    repo_root: str,
    shifts_dir: pathlib.Path,
    worker_id: int,
    iterations: int,
    role: str,
) -> dict[str, Any]:
    cmd = [sys.executable, "-c", script, repo_root, str(shifts_dir), str(worker_id), str(iterations)]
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
            "ok": False,
            "role": role,
            "worker_id": worker_id,
            "ops": 0,
            "corruption_count": 0,
            "latencies_ms": [],
            "errors": [f"{role} {worker_id}: subprocess failed: {type(exc).__name__}: {exc}"],
        }
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-400:]
        return {
            "ok": False,
            "role": role,
            "worker_id": worker_id,
            "ops": 0,
            "corruption_count": 0,
            "latencies_ms": [],
            "errors": [f"{role} {worker_id}: exit={proc.returncode} {detail}"],
        }
    raw = (proc.stdout or "").strip().splitlines()
    if not raw:
        return {
            "ok": False,
            "role": role,
            "worker_id": worker_id,
            "ops": 0,
            "corruption_count": 0,
            "latencies_ms": [],
            "errors": [f"{role} {worker_id}: empty stdout"],
        }
    try:
        return json.loads(raw[-1])
    except ValueError as exc:
        return {
            "ok": False,
            "role": role,
            "worker_id": worker_id,
            "ops": 0,
            "corruption_count": 1,
            "latencies_ms": [],
            "errors": [f"{role} {worker_id}: invalid worker JSON: {exc}"],
        }


def _execute_in_dir(
    shifts_dir: pathlib.Path,
    *,
    eff_writers: int,
    eff_readers: int,
    mutations_per_worker: int,
    reads_per_worker: int,
) -> BusScaleDirectoryCrucibleResult:
    shifts_dir.mkdir(parents=True, exist_ok=True)
    repo_root = str(pathlib.Path(__file__).resolve().parents[2])

    errors: list[str] = []
    latencies: list[float] = []
    corruption_count = 0
    lost_updates_count = 0
    total_ops = 0

    t_start = time.perf_counter()
    total_workers = eff_writers + eff_readers
    with concurrent.futures.ThreadPoolExecutor(max_workers=total_workers) as pool:
        futures: list[concurrent.futures.Future[dict[str, Any]]] = []
        for wid in range(eff_writers):
            futures.append(
                pool.submit(
                    _spawn_worker,
                    _WRITER_SCRIPT,
                    repo_root,
                    shifts_dir,
                    wid,
                    mutations_per_worker,
                    "writer",
                )
            )
        for rid in range(eff_readers):
            futures.append(
                pool.submit(
                    _spawn_worker,
                    _READER_SCRIPT,
                    repo_root,
                    shifts_dir,
                    rid,
                    reads_per_worker,
                    "reader",
                )
            )
        for fut in concurrent.futures.as_completed(futures):
            report = fut.result()
            total_ops += int(report.get("ops", 0))
            corruption_count += int(report.get("corruption_count", 0))
            for lat in report.get("latencies_ms", []):
                if isinstance(lat, (int, float)):
                    latencies.append(float(lat))
            for err in report.get("errors", []):
                errors.append(str(err))

    # Parent durability & consistency verification.
    invalidate_directory(shifts_dir)
    final_listing = list_bus_directory(shifts_dir)
    listed_entries = set(final_listing.get("entries", [])) if isinstance(final_listing, dict) else set()

    for wid in range(eff_writers):
        card_name = f"shift_w{wid}.json"
        card_path = shifts_dir / card_name
        invalidate_path(card_path)
        if card_name not in listed_entries:
            lost_updates_count += 1
            errors.append(f"missing shift card in final listing: {card_name}")
            continue
        try:
            card = read_shift_card_cached(card_path, force_refresh=True)
        except (OSError, ValueError, TypeError) as exc:
            corruption_count += 1
            errors.append(f"corrupt shift card {card_name}: {type(exc).__name__}: {exc}")
            continue
        if not isinstance(card, dict):
            corruption_count += 1
            errors.append(f"non-dict shift card {card_name}")
        elif card.get("writer_id") != wid or card.get("version") != mutations_per_worker:
            lost_updates_count += 1
            errors.append(
                f"lost update in {card_name}: expected writer={wid} version={mutations_per_worker}, got {card!r}"
            )

    try:
        aliases = load_forwarding_aliases(shifts_dir, strict=True)
    except (OSError, ValueError, TypeError) as exc:
        corruption_count += 1
        errors.append(f"corrupt forwarding aliases: {type(exc).__name__}: {exc}")
        aliases = {}

    for seq in range(1, mutations_per_worker + 1):
        old_key = f"alias_old_{seq}"
        expected_val = f"alias_new_{seq}"
        if aliases.get(old_key) != expected_val:
            lost_updates_count += 1
            errors.append(f"missing alias {old_key!r} -> {expected_val!r} (got {aliases.get(old_key)!r})")

    elapsed_ms = (time.perf_counter() - t_start) * 1000.0
    latencies.sort()
    p50_ms = _percentile(latencies, 50.0)
    p95_ms = _percentile(latencies, 95.0)
    max_ms = float(latencies[-1]) if latencies else 0.0
    ops_per_sec = (total_ops / (elapsed_ms / 1000.0)) if elapsed_ms > 0 else 0.0
    passed = corruption_count == 0 and lost_updates_count == 0 and not errors

    return BusScaleDirectoryCrucibleResult(
        total_operations=total_ops,
        writer_processes=eff_writers,
        reader_processes=eff_readers,
        mutations_per_worker=mutations_per_worker,
        reads_per_worker=reads_per_worker,
        corruption_count=corruption_count,
        lost_updates_count=lost_updates_count,
        p50_ms=round(p50_ms, 3),
        p95_ms=round(p95_ms, 3),
        max_ms=round(max_ms, 3),
        ops_per_sec=round(ops_per_sec, 3),
        elapsed_ms=round(elapsed_ms, 3),
        passed=passed,
        errors=errors,
    )


def run_bus_scale_directory_crucible(
    *,
    writer_processes: int | None = None,
    reader_processes: int | None = None,
    mutations_per_worker: int = 8,
    reads_per_worker: int = 12,
    work_dir: pathlib.Path | str | None = None,
) -> BusScaleDirectoryCrucibleResult:
    """Run the concurrent multi-process bus-directory scale stress crucible."""
    cpu = os.cpu_count() or 2
    eff_writers = int(writer_processes) if writer_processes is not None else max(2, cpu // 2)
    eff_readers = int(reader_processes) if reader_processes is not None else max(2, cpu // 2)
    eff_mutations = int(mutations_per_worker)
    eff_reads = int(reads_per_worker)

    if eff_writers < 1:
        raise ValueError(f"writer_processes must be >= 1, got {eff_writers}")
    if eff_readers < 1:
        raise ValueError(f"reader_processes must be >= 1, got {eff_readers}")
    if eff_mutations < 1:
        raise ValueError(f"mutations_per_worker must be >= 1, got {eff_mutations}")
    if eff_reads < 1:
        raise ValueError(f"reads_per_worker must be >= 1, got {eff_reads}")

    if work_dir is not None:
        return _execute_in_dir(
            pathlib.Path(work_dir),
            eff_writers=eff_writers,
            eff_readers=eff_readers,
            mutations_per_worker=eff_mutations,
            reads_per_worker=eff_reads,
        )

    with tempfile.TemporaryDirectory(prefix="bus_scale_crucible_") as tmp:
        return _execute_in_dir(
            pathlib.Path(tmp) / "shifts",
            eff_writers=eff_writers,
            eff_readers=eff_readers,
            mutations_per_worker=eff_mutations,
            reads_per_worker=eff_reads,
        )


def run_scale_and_storm_crucible(
    *,
    writer_processes: int | None = None,
    reader_processes: int | None = None,
    mutations_per_worker: int = 8,
    reads_per_worker: int = 12,
    storm_workers: int | None = None,
    storm_ops_per_worker: int = 8,
    storm_multiprocess: bool = False,
    work_dir: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    """Run both the bus-directory scale crucible and the storm resilience crucible."""
    scale_result = run_bus_scale_directory_crucible(
        writer_processes=writer_processes,
        reader_processes=reader_processes,
        mutations_per_worker=mutations_per_worker,
        reads_per_worker=reads_per_worker,
        work_dir=work_dir,
    )
    storm_report: StormResilienceReport = run_bus_storm_resilience_crucible(
        workers=storm_workers,
        ops_per_worker=storm_ops_per_worker,
        multiprocess=storm_multiprocess,
        work_dir=work_dir,
    )
    return {
        "ok": bool(scale_result.passed and storm_report.ok),
        "scale": scale_result.to_dict(),
        "storm": storm_report.to_dict(),
    }


__all__ = [
    "BusScaleDirectoryCrucibleResult",
    "run_bus_scale_directory_crucible",
    "run_scale_and_storm_crucible",
]
