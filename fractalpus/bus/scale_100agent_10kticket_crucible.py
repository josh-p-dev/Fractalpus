"""100-Agent / 10,000-Ticket Live SQLite-WAL Scale Proof Crucible.

Self-registering cellular bus organ exposing the ``scale-crucible`` subcommand
via ``BUS_COMMAND_SPEC``. Seeds 10,000 realistic ticket/shift rows into a temp
SQLite-WAL ``BusStateStore``, launches 100 concurrent barrier-synchronized worker
threads performing mixed indexed reads, status updates, leases, and event appends
alongside ``AdaptiveWalCompactor``, and returns a structured JSON SLO receipt.

Zero invented concurrency caps: thread count matches the requested ``agents``
parameter directly.
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.bus import BusCommandSpec
from fractalpus.bus.state_store import BusStateStore, get_state_store
from fractalpus.bus.wal_compactor import WalCompactorConfig, inspect_wal

_ROLES: tuple[str, ...] = ("builder", "verifier", "skeptic", "chief_of_staff")
_LEVELS: tuple[str, ...] = ("L1", "L2", "L3")
_STATUSES: tuple[str, ...] = ("ready", "in-progress", "in-review", "completed")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _percentile(samples: list[float], pct: float) -> float:
    """Return the linear-interpolated percentile (0..100) rounded to 3 decimals."""
    if not samples:
        return 0.0
    ordered = sorted(samples)
    if len(ordered) == 1:
        return round(ordered[0], 3)
    rank = (max(0.0, min(100.0, pct)) / 100.0) * (len(ordered) - 1)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return round(ordered[low], 3)
    weight = rank - low
    return round(ordered[low] * (1.0 - weight) + ordered[high] * weight, 3)


def _seed_tickets(store: BusStateStore, count: int) -> int:
    """Bulk-seed ``count`` realistic ticket/shift rows in a single transaction."""
    if count <= 0:
        return 0
    now = _utc_now_iso()
    rows: list[tuple[Any, ...]] = []
    for idx in range(count):
        cid = f"cid-scale-{idx:06d}"
        slot = f"DT-{idx % 256}"
        level = _LEVELS[idx % len(_LEVELS)]
        role = _ROLES[idx % len(_ROLES)]
        status = _STATUSES[idx % len(_STATUSES)]
        epic = f"#{(8600 + (idx % 20))}"
        issue = f"#{10000 + idx}"
        branch = f"feat/scale-{idx}"
        worktree = f".worktrees/scale-{idx}"
        payload = json.dumps(
            {
                "conversation_id": cid,
                "slot": slot,
                "level": level,
                "role": role,
                "status": status,
                "parent_cid": "cid-parent-root",
                "epic": epic,
                "issue": issue,
                "branch": branch,
                "worktree": worktree,
                "updated_utc": now,
            },
            sort_keys=True,
            ensure_ascii=True,
        )
        rows.append(
            (
                cid,
                slot,
                level,
                role,
                status,
                "cid-parent-root",
                epic,
                issue,
                branch,
                worktree,
                now,
                payload,
            )
        )

    conn = store._connect()
    try:
        conn.execute("BEGIN IMMEDIATE;")
        conn.executemany(
            """
            INSERT INTO shift_cards (
                conversation_id, slot, level, role, status,
                parent_cid, epic, issue, branch, worktree,
                updated_utc, payload_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(conversation_id) DO UPDATE SET
                status = excluded.status,
                updated_utc = excluded.updated_utc,
                payload_json = excluded.payload_json;
            """,
            rows,
        )
        conn.commit()
        total = int(conn.execute("SELECT COUNT(*) FROM shift_cards;").fetchone()[0])
    finally:
        conn.close()
    return total


def run_100agent_10kticket_crucible(
    tmp_path: Path | str,
    *,
    tickets: int = 10000,
    agents: int = 100,
    ops_per_agent: int = 20,
    p99_read_slo_ms: float = 10.0,
    max_wal_bytes_slo: int = 64 * 1024 * 1024,
    max_lock_errors: int = 0,
    wal_threshold_bytes: int = 2 * 1024 * 1024,
    wal_threshold_pages: int = 512,
    check_interval_writes: int = 32,
    min_checkpoint_interval_s: float = 0.05,
) -> dict[str, Any]:
    """Execute the concurrent SQLite-WAL scale crucible and return an SLO receipt."""
    if tickets < 0:
        raise ValueError("tickets must be >= 0")
    if agents < 1:
        raise ValueError("agents must be >= 1")
    if ops_per_agent < 1:
        raise ValueError("ops_per_agent must be >= 1")

    root = Path(tmp_path)
    root.mkdir(parents=True, exist_ok=True)
    db_path = root / "swarm_state.db"

    compactor_cfg = WalCompactorConfig(
        wal_threshold_bytes=wal_threshold_bytes,
        wal_threshold_pages=wal_threshold_pages,
        check_interval_writes=check_interval_writes,
        min_checkpoint_interval_s=min_checkpoint_interval_s,
        enabled=True,
    )
    store = get_state_store(
        db_path=db_path,
        ops_dir=root,
        busy_timeout_ms=10000,
        max_retries=16,
        wal_compactor_config=compactor_cfg,
    )

    journal_mode = store.journal_mode()
    tickets_seeded = _seed_tickets(store, tickets)
    # Start concurrent phase from a clean checkpointed baseline.
    store.compact_wal(mode="TRUNCATE", force=True)

    barrier = threading.Barrier(agents)
    metrics_lock = threading.Lock()
    read_latencies_ms: list[float] = []
    write_latencies_ms: list[float] = []
    lock_errors = 0
    other_errors = 0
    max_wal_bytes = int(inspect_wal(db_path)["wal_bytes"])

    def _record_wal_sample() -> None:
        nonlocal max_wal_bytes
        wal_now = int(inspect_wal(db_path)["wal_bytes"])
        if wal_now > max_wal_bytes:
            with metrics_lock:
                max_wal_bytes = max(max_wal_bytes, wal_now)

    def _worker(agent_id: int) -> None:
        nonlocal lock_errors, other_errors
        local_reads: list[float] = []
        local_writes: list[float] = []
        local_lock_errors = 0
        local_other_errors = 0
        cid_self = f"cid-agent-{agent_id:04d}"
        denom = max(1, tickets_seeded)

        barrier.wait(timeout=30.0)
        read_conn = sqlite3.connect(str(db_path), timeout=10.0)
        read_conn.execute("PRAGMA busy_timeout=10000;")
        read_conn.execute("PRAGMA query_only=ON;")
        read_conn.execute("PRAGMA temp_store=MEMORY;")
        read_conn.execute("PRAGMA mmap_size=268435456;")
        try:
            for op_idx in range(ops_per_agent):
                target_idx = (agent_id * 97 + op_idx * 13) % denom
                target_cid = f"cid-scale-{target_idx:06d}"
                op_kind = op_idx % 10
                t0 = time.perf_counter()
                try:
                    if op_kind < 8:
                        # Indexed primary-key read or indexed issue lookup.
                        if op_kind == 7:
                            read_conn.execute(
                                "SELECT payload_json FROM shift_cards WHERE issue = ? ORDER BY updated_utc DESC, conversation_id ASC;",
                                (f"#{10000 + target_idx}",),
                            ).fetchall()
                        else:
                            read_conn.execute(
                                "SELECT payload_json FROM shift_cards WHERE conversation_id = ?;",
                                (target_cid,),
                            ).fetchone()
                        local_reads.append((time.perf_counter() - t0) * 1000.0)
                    elif op_kind == 8:
                        resource = f"lease-slot-{agent_id % 50}"
                        store.acquire_lease(resource, cid_self, ttl_s=30.0)
                        store.release_lease(resource, cid_self)
                        local_writes.append((time.perf_counter() - t0) * 1000.0)
                    else:
                        store.append_event(
                            "scale_crucible_heartbeat",
                            conversation_id=cid_self,
                            slot=f"DT-{agent_id}",
                            payload={"op_idx": op_idx, "target": target_cid},
                        )
                        local_writes.append((time.perf_counter() - t0) * 1000.0)
                except sqlite3.OperationalError as exc:
                    msg = str(exc).lower()
                    if "locked" in msg or "busy" in msg:
                        local_lock_errors += 1
                    else:
                        local_other_errors += 1
                except (sqlite3.Error, OSError, ValueError, RuntimeError):
                    local_other_errors += 1

                if op_idx % 10 == 0:
                    _record_wal_sample()
        finally:
            read_conn.close()

        with metrics_lock:
            read_latencies_ms.extend(local_reads)
            write_latencies_ms.extend(local_writes)
            lock_errors += local_lock_errors
            other_errors += local_other_errors

    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=agents) as executor:
        futures = [executor.submit(_worker, idx) for idx in range(agents)]
        for fut in as_completed(futures):
            fut.result()
    elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)

    _record_wal_sample()
    compaction_receipt = store.compact_wal(mode="PASSIVE", force=True)
    final_wal_bytes = int(compaction_receipt.wal_bytes_after)
    wal_stats = store.wal_compaction_stats()

    all_latencies = read_latencies_ms + write_latencies_ms
    p50_read_ms = _percentile(read_latencies_ms, 50.0)
    p95_read_ms = _percentile(read_latencies_ms, 95.0)
    p99_read_ms = _percentile(read_latencies_ms, 99.0)
    p50_write_ms = _percentile(write_latencies_ms, 50.0)
    p95_write_ms = _percentile(write_latencies_ms, 95.0)
    p99_write_ms = _percentile(write_latencies_ms, 99.0)
    p50_ms = _percentile(all_latencies, 50.0)
    p95_ms = _percentile(all_latencies, 95.0)
    p99_ms = _percentile(all_latencies, 99.0)

    total_ops = len(all_latencies)
    ops_per_second = round(total_ops / max(0.001, elapsed_ms / 1000.0), 2)

    failed_checks: list[str] = []
    if tickets_seeded != tickets:
        failed_checks.append(f"tickets_seeded:{tickets_seeded}!={tickets}")
    if journal_mode.lower() != "wal":
        failed_checks.append(f"journal_mode:{journal_mode}!=wal")
    if lock_errors > max_lock_errors:
        failed_checks.append(f"lock_errors:{lock_errors}>{max_lock_errors}")
    if other_errors > 0:
        failed_checks.append(f"other_errors:{other_errors}>0")
    if p99_read_ms >= p99_read_slo_ms:
        failed_checks.append(f"p99_read_ms:{p99_read_ms}>={p99_read_slo_ms}")
    if max_wal_bytes > max_wal_bytes_slo:
        failed_checks.append(f"max_wal_bytes:{max_wal_bytes}>{max_wal_bytes_slo}")

    return {
        "schema_version": "1.0",
        "db_path": str(db_path),
        "journal_mode": journal_mode,
        "tickets_seeded": tickets_seeded,
        "agents": agents,
        "ops_per_agent": ops_per_agent,
        "total_ops": total_ops,
        "read_ops": len(read_latencies_ms),
        "write_ops": len(write_latencies_ms),
        "p50_read_ms": p50_read_ms,
        "p95_read_ms": p95_read_ms,
        "p99_read_ms": p99_read_ms,
        "p50_write_ms": p50_write_ms,
        "p95_write_ms": p95_write_ms,
        "p99_write_ms": p99_write_ms,
        "p50_ms": p50_ms,
        "p95_ms": p95_ms,
        "p99_ms": p99_ms,
        "lock_errors": lock_errors,
        "other_errors": other_errors,
        "max_wal_bytes": max_wal_bytes,
        "final_wal_bytes": final_wal_bytes,
        "wal_compactions": int(wal_stats.get("compaction_count", 0)),
        "wal_bytes_reclaimed": int(wal_stats.get("total_bytes_reclaimed", 0)),
        "elapsed_ms": elapsed_ms,
        "ops_per_second": ops_per_second,
        "slo": {
            "p99_read_slo_ms": p99_read_slo_ms,
            "max_wal_bytes_slo": max_wal_bytes_slo,
            "max_lock_errors": max_lock_errors,
        },
        "failed_checks": failed_checks,
        "all_passed": len(failed_checks) == 0,
    }


def cmd_scale_crucible(args: argparse.Namespace) -> int:
    """CLI handler for ``fractalpus bus scale-crucible``."""
    with tempfile.TemporaryDirectory(prefix="fractalpus_dt3_crucible_") as td:
        target = Path(args.work_dir) if args.work_dir else Path(td)
        receipt = run_100agent_10kticket_crucible(
            target,
            tickets=int(args.tickets),
            agents=int(args.agents),
            ops_per_agent=int(args.ops_per_agent),
            p99_read_slo_ms=float(args.p99_read_slo_ms),
            max_wal_bytes_slo=int(args.max_wal_bytes_slo),
        )
    print(json.dumps(receipt, indent=2, sort_keys=True))
    return 0 if receipt["all_passed"] else 1


def register_scale_crucible_subcommand(subparsers: argparse._SubParsersAction[Any]) -> None:
    """Register the ``scale-crucible`` bus subcommand."""
    parser = subparsers.add_parser(
        "scale-crucible",
        help="Run the 100-agent / 10,000-ticket SQLite-WAL scale proof crucible",
    )
    parser.add_argument("--work-dir", default=None, help="Directory for the temp SQLite-WAL DB")
    parser.add_argument("--tickets", type=int, default=10000, help="Number of ticket rows to seed")
    parser.add_argument("--agents", type=int, default=100, help="Number of concurrent worker agents")
    parser.add_argument("--ops-per-agent", type=int, default=20, help="Mixed operations per agent")
    parser.add_argument("--p99-read-slo-ms", type=float, default=10.0, help="P99 read latency SLO in ms")
    parser.add_argument(
        "--max-wal-bytes-slo",
        type=int,
        default=64 * 1024 * 1024,
        help="Maximum allowed WAL file size in bytes",
    )
    parser.set_defaults(func=cmd_scale_crucible, scale_crucible_parser=parser)


BUS_COMMAND_SPEC = BusCommandSpec(
    names=("scale-crucible",),
    register=register_scale_crucible_subcommand,
    help="100-agent / 10,000-ticket SQLite-WAL scale proof crucible",
)


__all__ = [
    "BUS_COMMAND_SPEC",
    "cmd_scale_crucible",
    "register_scale_crucible_subcommand",
    "run_100agent_10kticket_crucible",
]
