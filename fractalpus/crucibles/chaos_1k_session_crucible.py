"""1,000-session concurrent chaos crucible.

Exercises real filesystem locking, atomic JSON state writes (UTF-8 without BOM),
crash/compaction recovery, thread-safe registry retirement, and tracemalloc
memory-delta verification under ThreadPoolExecutor concurrency.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import tempfile
import threading
import time
import tracemalloc
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.crucibles.board_10k_chaos_crucible import (
    run_board_10k_chaos_crucible,
    summarize_board_10k_receipt,
)

CRUCIBLE_SCHEMA_VERSION = "1.0"
UTF8_BOM = b"\xef\xbb\xbf"


def _utc_now_iso() -> str:
    return (
        dt.datetime.now(dt.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _write_json_utf8_no_bom(path: Path, payload: dict[str, Any]) -> None:
    tmp_path = path.with_suffix(f"{path.suffix}.tmp")
    encoded = (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    with tmp_path.open("wb") as handle:
        handle.write(encoded)
    os.replace(tmp_path, path)


def _create_lock_atomic(lock_path: Path, owner: str) -> None:
    fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    try:
        os.write(fd, owner.encode("utf-8"))
    finally:
        os.close(fd)


@dataclass(frozen=True)
class Chaos1KSessionReceipt:
    """Receipt summarizing a 1K-session concurrent chaos crucible run."""

    schema_version: str
    session_count: int
    sessions_completed: int
    sessions_recovered: int
    orphaned_locks: int
    utf8_bom_files: int
    memory_delta_bytes: int
    memory_peak_bytes: int
    memory_delta_bounded: bool
    active_registry_size: int
    duration_ms: float
    concurrency: int
    passed: bool
    utc_timestamp: str
    failures: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "session_count": self.session_count,
            "sessions_completed": self.sessions_completed,
            "sessions_recovered": self.sessions_recovered,
            "orphaned_locks": self.orphaned_locks,
            "utf8_bom_files": self.utf8_bom_files,
            "memory_delta_bytes": self.memory_delta_bytes,
            "memory_peak_bytes": self.memory_peak_bytes,
            "memory_delta_bounded": self.memory_delta_bounded,
            "active_registry_size": self.active_registry_size,
            "duration_ms": self.duration_ms,
            "concurrency": self.concurrency,
            "passed": self.passed,
            "utc_timestamp": self.utc_timestamp,
            "failures": list(self.failures),
        }


def verify_crucible_state(
    root: Path,
    *,
    session_count: int,
    sessions_completed: int,
    sessions_recovered: int,
    memory_delta_bytes: int,
    memory_peak_bytes: int,
    active_registry_size: int,
    duration_ms: float,
    concurrency: int,
    max_memory_delta_bytes: int | None = None,
) -> Chaos1KSessionReceipt:
    """Inspect filesystem and memory telemetry to produce a fail-closed receipt."""
    orphaned_locks = 0
    utf8_bom_files = 0

    if root.exists():
        for path in root.rglob("*.lock"):
            if path.is_file():
                orphaned_locks += 1
        for path in root.rglob("*.json"):
            if path.is_file():
                with path.open("rb") as handle:
                    prefix = handle.read(len(UTF8_BOM))
                if prefix == UTF8_BOM:
                    utf8_bom_files += 1

    threshold = (
        int(max_memory_delta_bytes)
        if max_memory_delta_bytes is not None
        else max(4 * 1024 * 1024, int(session_count) * 4096)
    )
    memory_delta_bounded = active_registry_size == 0 and memory_delta_bytes <= threshold

    failures: list[str] = []
    if sessions_completed != session_count:
        failures.append(
            f"sessions_completed ({sessions_completed}) != session_count ({session_count})"
        )
    if orphaned_locks > 0:
        failures.append(f"orphaned_locks detected: {orphaned_locks}")
    if utf8_bom_files > 0:
        failures.append(f"utf8_bom_files detected: {utf8_bom_files}")
    if not memory_delta_bounded:
        failures.append(
            f"memory_delta_bounded check failed "
            f"(active_registry_size={active_registry_size}, "
            f"memory_delta_bytes={memory_delta_bytes}, threshold={threshold})"
        )

    return Chaos1KSessionReceipt(
        schema_version=CRUCIBLE_SCHEMA_VERSION,
        session_count=session_count,
        sessions_completed=sessions_completed,
        sessions_recovered=sessions_recovered,
        orphaned_locks=orphaned_locks,
        utf8_bom_files=utf8_bom_files,
        memory_delta_bytes=memory_delta_bytes,
        memory_peak_bytes=memory_peak_bytes,
        memory_delta_bounded=memory_delta_bounded,
        active_registry_size=active_registry_size,
        duration_ms=round(duration_ms, 3),
        concurrency=concurrency,
        passed=not failures,
        utc_timestamp=_utc_now_iso(),
        failures=tuple(failures),
    )


def _execute_session(
    root: Path,
    session_index: int,
    active_registry: dict[str, dict[str, Any]],
    registry_lock: threading.Lock,
) -> bool:
    """Run one session lifecycle: create -> crash/compact -> recover -> retire.

    Returns True if the session experienced a fault/compaction and recovered.
    """
    session_id = f"session-{session_index:04d}"
    session_dir = root / session_id
    session_dir.mkdir(parents=True, exist_ok=True)

    lock_path = session_dir / "state.lock"
    stale_lock_path = session_dir / "state.lock.lock"
    state_path = session_dir / "state.json"
    done_path = session_dir / "DONE.json"

    _create_lock_atomic(lock_path, session_id)
    with registry_lock:
        active_registry[session_id] = {"index": session_index, "phase": "created"}

    recovered = False
    try:
        state_payload: dict[str, Any] = {
            "session_id": session_id,
            "index": session_index,
            "phase": "active",
            "events": ["created"],
        }
        _write_json_utf8_no_bom(state_path, state_payload)

        # Crash / compaction fault injection.
        needs_crash_recovery = session_index % 3 == 0
        needs_compaction = session_index % 5 == 0
        if needs_crash_recovery:
            _create_lock_atomic(stale_lock_path, f"{session_id}:stale")
            recovered = True
        if needs_compaction:
            state_payload["phase"] = "compacted"
            state_payload["events"] = ["compacted"]
            _write_json_utf8_no_bom(state_path, state_payload)
            recovered = True

        # Recovery phase: clean stale .lock.lock, rewrite state.json, emit DONE.json.
        if stale_lock_path.exists():
            stale_lock_path.unlink()
        state_payload["phase"] = "recovered" if recovered else "completed"
        state_payload["events"].append("verified")
        _write_json_utf8_no_bom(state_path, state_payload)
        _write_json_utf8_no_bom(
            done_path,
            {
                "session_id": session_id,
                "status": "DONE",
                "recovered": recovered,
            },
        )
    finally:
        # Retire phase: unlink primary lock and remove from active registry.
        if lock_path.exists():
            lock_path.unlink()
        with registry_lock:
            active_registry.pop(session_id, None)

    return recovered


def run_chaos_1k_session_crucible(
    *,
    session_count: int = 1000,
    concurrency: int | None = None,
    root_dir: Path | None = None,
    keep_root: bool = False,
    max_memory_delta_bytes: int | None = None,
) -> Chaos1KSessionReceipt:
    """Execute the 1K-session concurrent chaos crucible and return its receipt."""
    if session_count < 0:
        raise ValueError("session_count must be >= 0")

    effective_concurrency = (
        max(1, (os.cpu_count() or 2) * 2)
        if concurrency is None
        else max(1, int(concurrency))
    )

    owns_root = root_dir is None
    if owns_root:
        workspace_root = Path(tempfile.mkdtemp(prefix="fractalpus_chaos_1k_"))
    else:
        workspace_root = Path(root_dir)
        workspace_root.mkdir(parents=True, exist_ok=True)

    active_registry: dict[str, dict[str, Any]] = {}
    registry_lock = threading.Lock()
    sessions_completed = 0
    sessions_recovered = 0

    started_tracing = not tracemalloc.is_tracing()
    if started_tracing:
        tracemalloc.start()
    else:
        tracemalloc.reset_peak()
    mem_before, _ = tracemalloc.get_traced_memory()
    start_time = time.perf_counter()

    try:
        if session_count > 0:
            with ThreadPoolExecutor(max_workers=effective_concurrency) as executor:
                futures = [
                    executor.submit(
                        _execute_session,
                        workspace_root,
                        idx,
                        active_registry,
                        registry_lock,
                    )
                    for idx in range(session_count)
                ]
                for future in as_completed(futures):
                    was_recovered = future.result()
                    sessions_completed += 1
                    if was_recovered:
                        sessions_recovered += 1

        duration_ms = (time.perf_counter() - start_time) * 1000.0
        mem_after, mem_peak = tracemalloc.get_traced_memory()
        memory_delta_bytes = max(0, mem_after - mem_before)
        active_registry_size = len(active_registry)

        return verify_crucible_state(
            workspace_root,
            session_count=session_count,
            sessions_completed=sessions_completed,
            sessions_recovered=sessions_recovered,
            memory_delta_bytes=memory_delta_bytes,
            memory_peak_bytes=mem_peak,
            active_registry_size=active_registry_size,
            duration_ms=duration_ms,
            concurrency=effective_concurrency,
            max_memory_delta_bytes=max_memory_delta_bytes,
        )
    finally:
        if started_tracing:
            tracemalloc.stop()
        if owns_root and not keep_root and workspace_root.exists():
            shutil.rmtree(workspace_root, ignore_errors=True)


def run_board_10k_summary(*, ticket_count: int = 10_000) -> dict[str, Any]:
    """Run the 10K-ticket board chaos crucible and return its summary and receipt."""
    receipt = run_board_10k_chaos_crucible(ticket_count=ticket_count)
    return {
        "summary": summarize_board_10k_receipt(receipt),
        "receipt": receipt.to_dict(),
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.crucibles.chaos_1k_session_crucible",
        description="Run the 1,000-session concurrent chaos crucible.",
    )
    parser.add_argument(
        "--sessions",
        type=int,
        default=1000,
        help="Number of concurrent sessions to execute (default: 1000).",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=None,
        help="Thread pool concurrency (default: max(1, (os.cpu_count() or 2) * 2)).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit the crucible receipt as JSON to stdout.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    receipt = run_chaos_1k_session_crucible(
        session_count=args.sessions,
        concurrency=args.concurrency,
    )
    if args.json:
        print(json.dumps(receipt.to_dict(), indent=2, sort_keys=True))
    else:
        status = "PASS" if receipt.passed else "FAIL"
        print(
            f"1K-Session Chaos Crucible: {status} "
            f"(completed={receipt.sessions_completed}/{receipt.session_count}, "
            f"recovered={receipt.sessions_recovered}, "
            f"orphaned_locks={receipt.orphaned_locks}, "
            f"utf8_bom_files={receipt.utf8_bom_files}, "
            f"memory_delta_bytes={receipt.memory_delta_bytes}, "
            f"duration_ms={receipt.duration_ms:.1f})"
        )
        for failure in receipt.failures:
            print(f"  - failure: {failure}")
    return 0 if receipt.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
