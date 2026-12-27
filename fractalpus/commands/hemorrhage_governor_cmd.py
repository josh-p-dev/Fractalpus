"""Cellular CLI command: ``fractalpus hemorrhage-audit``.

Audits, relocates, and benchmarks JSONL hot-loop I/O and ephemeral DB placement
using ``fractalpus.infra.hotloop_coalescer``.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.infra.hotloop_coalescer import (
    DEFAULT_EXCLUDE_PATTERNS,
    IncrementalLedgerReader,
    LedgerWriteCoalescer,
    build_decision_envelope,
    emit_hemorrhage_decision_effect,
    ensure_git_info_exclude,
    resolve_ephemeral_db_dir,
)

_MEDIUM_RISK_BYTES = 100 * 1024  # 100 KB
_HIGH_RISK_BYTES = 1024 * 1024  # 1 MB
_DB_DIR_NAMES = frozenset({"blood_db", "local_db"})
_DB_FILE_SUFFIXES = (".db", ".sqlite", ".sqlite3", ".db-wal", ".db-shm")


def _classify_risk(size_bytes: int) -> str:
    if size_bytes >= _HIGH_RISK_BYTES:
        return "high"
    if size_bytes >= _MEDIUM_RISK_BYTES:
        return "medium"
    return "low"


def _dir_size_bytes(directory: Path) -> int:
    total = 0
    for child in directory.rglob("*"):
        try:
            if child.is_file():
                total += child.stat().st_size
        except OSError:
            continue
    return total


def _emit_decision_effect_safe(
    *,
    action: str,
    before: dict[str, Any],
    after: dict[str, Any],
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    provenance: str = "live_execution",
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        return emit_hemorrhage_decision_effect(
            action=action,
            before=before,
            after=after,
            receipt_id=receipt_id,
            effective=effective,
            crashed=crashed,
            provenance=provenance,
            detail=detail,
        )
    except Exception:
        return None


def _collect_profile_ledgers(ops_dir: Path, ledger: Path | None) -> list[Path]:
    if ledger is not None:
        if not ledger.exists() or not ledger.is_file():
            raise FileNotFoundError(f"Ledger file not found: {ledger}")
        return [ledger]
    if not ops_dir.exists() or not ops_dir.is_dir():
        return []
    found: list[Path] = []
    seen: set[Path] = set()
    for entry in sorted(ops_dir.iterdir(), key=lambda p: p.name):
        if entry.is_file() and entry.suffix == ".jsonl":
            resolved = entry.resolve()
            if resolved not in seen:
                seen.add(resolved)
                found.append(entry)
        elif entry.is_dir():
            try:
                children = sorted(entry.iterdir(), key=lambda p: p.name)
            except OSError:
                continue
            for child in children:
                if child.is_file() and child.suffix == ".jsonl":
                    resolved = child.resolve()
                    if resolved not in seen:
                        seen.add(resolved)
                        found.append(child)
    return found


def _run_profile(args: argparse.Namespace) -> int:
    ops_dir = Path(args.ops_dir)
    ledger_arg = Path(args.ledger) if getattr(args, "ledger", None) else None
    targets = _collect_profile_ledgers(ops_dir, ledger_arg)

    ledgers: list[dict[str, Any]] = []
    total_bytes = 0
    total_records = 0

    for target in targets:
        size_bytes = target.stat().st_size
        reader = IncrementalLedgerReader(target)
        records = reader.read_records()
        t1 = reader.telemetry()
        _ = reader.read_records()
        t2 = reader.telemetry()

        bytes_read_pass1 = t1.bytes_read
        bytes_skipped_pass2 = max(0, t2.bytes_skipped - t1.bytes_skipped)
        cache_hits = t2.cache_hits
        line_count = len(records)
        risk = _classify_risk(size_bytes)

        total_bytes += size_bytes
        total_records += line_count
        ledgers.append(
            {
                "path": str(target),
                "size_bytes": size_bytes,
                "line_count": line_count,
                "bytes_read_pass1": bytes_read_pass1,
                "bytes_skipped_pass2": bytes_skipped_pass2,
                "cache_hits": cache_hits,
                "hot_loop_risk": risk,
            }
        )

    receipt_id = f"hemorrhage-profile-{uuid.uuid4().hex[:12]}"
    before_state = {
        "ledger_count": len(ledgers),
        "total_bytes": total_bytes,
        "total_records": total_records,
    }
    after_state = {
        "ledger_count": len(ledgers),
        "total_bytes_skipped_pass2": sum(item["bytes_skipped_pass2"] for item in ledgers),
        "total_cache_hits": sum(item["cache_hits"] for item in ledgers),
    }
    profile_effective = bool(ledgers)
    decision_contract, decision_effect = build_decision_envelope(
        action="profile",
        before=before_state,
        after=after_state,
        receipt_id=receipt_id,
        effective=profile_effective,
        provenance="live_execution",
    )
    _emit_decision_effect_safe(
        action="profile",
        before=before_state,
        after=after_state,
        receipt_id=receipt_id,
        effective=profile_effective,
        crashed=False,
        provenance="live_execution",
    )

    payload: dict[str, Any] = {
        "subcommand": "profile",
        "ops_dir": str(ops_dir),
        "ledger_count": len(ledgers),
        "total_bytes": total_bytes,
        "total_records": total_records,
        "ledgers": ledgers,
        "decision_contract": decision_contract,
        "decision_effect": decision_effect,
    }
    if getattr(args, "json_out", False):
        print(json.dumps(payload, indent=2))
    else:
        print(
            f"hemorrhage-audit profile ledgers={len(ledgers)} "
            f"total_bytes={total_bytes} total_records={total_records}"
        )
        for item in ledgers:
            print(
                f"  - {item['path']} size={item['size_bytes']}B "
                f"records={item['line_count']} risk={item['hot_loop_risk']} "
                f"skipped_pass2={item['bytes_skipped_pass2']}B cache_hits={item['cache_hits']}"
            )
    return 0


def _scan_in_tree_dbs(ops_dir: Path) -> tuple[list[dict[str, Any]], int]:
    if not ops_dir.exists() or not ops_dir.is_dir():
        return [], 0

    findings: list[dict[str, Any]] = []
    matched_dirs: list[Path] = []
    total_bytes = 0

    for entry in sorted(ops_dir.rglob("*"), key=lambda p: str(p)):
        if any(parent in matched_dirs for parent in entry.parents):
            continue
        if entry.is_dir() and entry.name in _DB_DIR_NAMES:
            size = _dir_size_bytes(entry)
            matched_dirs.append(entry)
            total_bytes += size
            findings.append(
                {
                    "path": str(entry),
                    "kind": "dir",
                    "size_bytes": size,
                }
            )
        elif entry.is_file() and entry.name.lower().endswith(_DB_FILE_SUFFIXES):
            try:
                size = entry.stat().st_size
            except OSError:
                size = 0
            total_bytes += size
            findings.append(
                {
                    "path": str(entry),
                    "kind": "file",
                    "size_bytes": size,
                }
            )

    return findings, total_bytes


def _run_relocate_check(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    if not repo_root.exists() or not repo_root.is_dir():
        raise ValueError(f"Repository root directory not found: {repo_root}")

    db_name = str(args.db_name)
    ops_dir = repo_root / ".ops"
    in_tree_db_findings, in_tree_db_bytes = _scan_in_tree_dbs(ops_dir)
    resolution = resolve_ephemeral_db_dir(repo_root, db_name=db_name)
    git_exclude = ensure_git_info_exclude(
        repo_root,
        patterns=DEFAULT_EXCLUDE_PATTERNS,
        apply=bool(args.apply_exclude),
    )

    receipt_id = f"hemorrhage-relocate-{uuid.uuid4().hex[:12]}"
    before_state = {
        "in_tree_db_count": len(in_tree_db_findings),
        "in_tree_db_bytes": in_tree_db_bytes,
    }
    after_state = {
        "resolved_outside_repo": bool(resolution.outside_repo),
        "resolution_source": resolution.source,
        "git_exclude_protected": bool(git_exclude.protected),
        "added_patterns": list(git_exclude.added_patterns),
    }
    relocate_effective = bool(git_exclude.added_patterns)
    decision_contract, decision_effect = build_decision_envelope(
        action="relocate-check",
        before=before_state,
        after=after_state,
        receipt_id=receipt_id,
        effective=relocate_effective,
        provenance="live_execution",
    )
    _emit_decision_effect_safe(
        action="relocate-check",
        before=before_state,
        after=after_state,
        receipt_id=receipt_id,
        effective=relocate_effective,
        crashed=False,
        provenance="live_execution",
    )

    payload: dict[str, Any] = {
        "subcommand": "relocate-check",
        "repo_root": str(repo_root),
        "db_name": db_name,
        "in_tree_db_findings": in_tree_db_findings,
        "in_tree_db_bytes": in_tree_db_bytes,
        "resolution": resolution.to_dict(),
        "git_exclude": git_exclude.to_dict(),
        "decision_contract": decision_contract,
        "decision_effect": decision_effect,
    }
    if getattr(args, "json_out", False):
        print(json.dumps(payload, indent=2))
    else:
        print(
            f"hemorrhage-audit relocate-check findings={len(in_tree_db_findings)} "
            f"bytes={in_tree_db_bytes} outside_repo={resolution.outside_repo} "
            f"exclude_protected={git_exclude.protected}"
        )
        print(f"  resolved_path={resolution.resolved_path} source={resolution.source}")
        if git_exclude.missing_patterns:
            print(f"  missing_exclude_patterns={list(git_exclude.missing_patterns)}")
    return 0


def _naive_reread(path: Path) -> tuple[int, int]:
    raw = path.read_bytes()
    count = 0
    for line in raw.decode("utf-8").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        json.loads(stripped)
        count += 1
    return len(raw), count


def _run_benchmark(args: argparse.Namespace) -> int:
    entries = int(args.entries)
    queries = int(args.queries)
    if entries < 1:
        raise ValueError("--entries must be >= 1")
    if queries < 1:
        raise ValueError("--queries must be >= 1")

    base_batch = entries // queries
    remainder = entries % queries

    with tempfile.TemporaryDirectory(prefix="fractalpus_hemorrhage_bench_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        read_ledger = tmp_path / "bench_read.jsonl"
        read_ledger.touch()

        reader = IncrementalLedgerReader(read_ledger)
        naive_bytes_read = 0
        naive_read_ms = 0.0
        incremental_read_ms = 0.0
        expected_total = 0
        last_naive_count = 0
        last_inc_count = 0
        seq = 0

        for q in range(queries):
            batch_size = base_batch + (1 if q < remainder else 0)
            if batch_size > 0:
                lines = [
                    json.dumps(
                        {
                            "seq": seq + offset,
                            "batch": q,
                            "event": "telemetry",
                            "payload": f"sample-payload-{seq + offset}",
                        }
                    )
                    for offset in range(batch_size)
                ]
                with read_ledger.open("a", encoding="utf-8") as fh:
                    fh.write("\n".join(lines) + "\n")
                seq += batch_size
                expected_total += batch_size

            # Pass 1 (after batch append) + Pass 2 (unchanged query exercising cache hits)
            for _ in range(2):
                t0 = time.perf_counter()
                n_bytes, n_count = _naive_reread(read_ledger)
                naive_read_ms += (time.perf_counter() - t0) * 1000.0
                naive_bytes_read += n_bytes
                last_naive_count = n_count

                t1 = time.perf_counter()
                inc_records = reader.read_records()
                incremental_read_ms += (time.perf_counter() - t1) * 1000.0
                last_inc_count = len(inc_records)

        if last_naive_count != expected_total or last_inc_count != expected_total:
            raise RuntimeError(
                f"Read benchmark count mismatch: expected={expected_total} "
                f"naive={last_naive_count} incremental={last_inc_count}"
            )

        tel = reader.telemetry()
        incremental_bytes_read = tel.bytes_read
        bytes_skipped = tel.bytes_skipped
        cache_hits = tel.cache_hits
        bytes_saved = max(0, naive_bytes_read - incremental_bytes_read)
        byte_reduction_ratio = round(naive_bytes_read / max(1, incremental_bytes_read), 2)
        speedup_ratio = (
            round(naive_read_ms / incremental_read_ms, 2)
            if incremental_read_ms > 0.0
            else 0.0
        )

        # Write benchmark
        batch_file = tmp_path / "bench_write.jsonl"
        max_batch_size = max(32, entries // 4)
        dedup_window = max(1, min(8, entries))
        with LedgerWriteCoalescer(
            batch_file,
            max_batch_size=max_batch_size,
            flush_interval_s=10.0,
            dedup_window_s=0.0,
            fsync=True,
            auto_atexit=False,
        ) as coalescer:
            for idx in range(entries):
                coalescer.append(
                    {
                        "seq": idx,
                        "event": "telemetry",
                        "metric": idx % 10,
                    },
                    bucket="bucket_b",
                    sync=False,
                    critical=False,
                    dedup_key=f"bench-{idx % dedup_window}",
                )
        write_stats = coalescer.stats()
        written_records = IncrementalLedgerReader(batch_file).read_records()
        expected_written = write_stats.accepted_events - write_stats.deduplicated_events
        if len(written_records) != expected_written:
            raise RuntimeError(
                f"Write benchmark count mismatch: expected={expected_written} "
                f"read_back={len(written_records)}"
            )

        uncoalesced_flushes = entries
        coalesced_flushes = write_stats.physical_flushes
        write_reduction_ratio = round(uncoalesced_flushes / max(1, coalesced_flushes), 2)

    read_benchmark: dict[str, Any] = {
        "entries": expected_total,
        "queries": queries,
        "total_reads": queries * 2,
        "naive_bytes_read": naive_bytes_read,
        "incremental_bytes_read": incremental_bytes_read,
        "bytes_skipped": bytes_skipped,
        "bytes_saved": bytes_saved,
        "cache_hits": cache_hits,
        "byte_reduction_ratio": byte_reduction_ratio,
        "naive_read_ms": round(naive_read_ms, 3),
        "incremental_read_ms": round(incremental_read_ms, 3),
        "speedup_ratio": speedup_ratio,
        "records_verified": last_inc_count,
    }
    write_benchmark: dict[str, Any] = {
        "entries": entries,
        "max_batch_size": max_batch_size,
        "uncoalesced_flushes": uncoalesced_flushes,
        "coalesced_flushes": coalesced_flushes,
        "write_reduction_ratio": write_reduction_ratio,
        "accepted_events": write_stats.accepted_events,
        "deduplicated_events": write_stats.deduplicated_events,
        "bytes_written": write_stats.bytes_written,
        "records_verified": len(written_records),
    }

    receipt_id = f"hemorrhage-bench-{uuid.uuid4().hex[:12]}"
    before_state = {
        "naive_bytes_read": naive_bytes_read,
        "uncoalesced_flushes": uncoalesced_flushes,
    }
    after_state = {
        "incremental_bytes_read": incremental_bytes_read,
        "coalesced_flushes": coalesced_flushes,
        "bytes_saved": bytes_saved,
        "byte_reduction_ratio": byte_reduction_ratio,
        "write_reduction_ratio": write_reduction_ratio,
    }
    decision_contract, decision_effect = build_decision_envelope(
        action="benchmark",
        before=before_state,
        after=after_state,
        receipt_id=receipt_id,
        effective=False,
        provenance="synthetic_test",
    )
    _emit_decision_effect_safe(
        action="benchmark",
        before=before_state,
        after=after_state,
        receipt_id=receipt_id,
        effective=False,
        crashed=False,
        provenance="synthetic_test",
    )

    payload: dict[str, Any] = {
        "subcommand": "benchmark",
        "entries": entries,
        "queries": queries,
        "read_benchmark": read_benchmark,
        "write_benchmark": write_benchmark,
        "bytes_saved": bytes_saved,
        "speedup_ratio": speedup_ratio,
        "decision_contract": decision_contract,
        "decision_effect": decision_effect,
    }
    if getattr(args, "json_out", False):
        print(json.dumps(payload, indent=2))
    else:
        print(
            f"hemorrhage-audit benchmark entries={entries} queries={queries} "
            f"bytes_saved={bytes_saved} byte_reduction={byte_reduction_ratio}x "
            f"speedup={speedup_ratio}x write_reduction={write_reduction_ratio}x"
        )
    return 0


def cmd_hemorrhage_audit(args: argparse.Namespace) -> int:
    sub = getattr(args, "hemorrhage_audit_subcommand", None)
    try:
        if sub == "profile":
            return _run_profile(args)
        if sub == "relocate-check":
            return _run_relocate_check(args)
        if sub == "benchmark":
            return _run_benchmark(args)
    except Exception as exc:
        print(f"hemorrhage-audit error: {exc}", file=sys.stderr)
        return 2
    print("Specify a subcommand: profile | relocate-check | benchmark", file=sys.stderr)
    return 2


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "hemorrhage-audit",
        help="Audit, relocate, and benchmark JSONL hot-loop I/O and ephemeral DB placement.",
    )
    sub = p.add_subparsers(dest="hemorrhage_audit_subcommand")

    p_prof = sub.add_parser("profile", help="Profile JSONL ledgers for hot-loop read risk.")
    p_prof.add_argument("--ops-dir", default=".ops", help="Ops directory to scan for JSONL ledgers.")
    p_prof.add_argument("--ledger", default=None, help="Optional single JSONL ledger file to profile.")
    p_prof.add_argument("--json", dest="json_out", action="store_true", help="Emit JSON output.")
    p_prof.set_defaults(func=cmd_hemorrhage_audit)

    p_rel = sub.add_parser(
        "relocate-check",
        help="Check in-tree DB footprint, ephemeral DB target, and .git/info/exclude protection.",
    )
    p_rel.add_argument("--repo-root", default=".", help="Repository root path.")
    p_rel.add_argument("--db-name", default="blood_db", help="Ephemeral database directory name.")
    p_rel.add_argument(
        "--apply-exclude",
        action="store_true",
        help="Apply missing ignore patterns to .git/info/exclude.",
    )
    p_rel.add_argument("--json", dest="json_out", action="store_true", help="Emit JSON output.")
    p_rel.set_defaults(func=cmd_hemorrhage_audit)

    p_bench = sub.add_parser(
        "benchmark",
        help="Benchmark incremental reads and coalesced writes against naive full-file I/O.",
    )
    p_bench.add_argument("--entries", type=int, default=200, help="Number of JSONL entries (>= 1).")
    p_bench.add_argument("--queries", type=int, default=10, help="Number of batch query steps (>= 1).")
    p_bench.add_argument("--json", dest="json_out", action="store_true", help="Emit JSON output.")
    p_bench.set_defaults(func=cmd_hemorrhage_audit)

    p.set_defaults(func=cmd_hemorrhage_audit)
    return p


COMMAND_SPEC = CommandSpec(
    name="hemorrhage-audit",
    help="Audit, relocate, and benchmark JSONL hot-loop I/O and ephemeral DB placement.",
    register_parser=register_parser,
    handler=cmd_hemorrhage_audit,
    group="infra",
)
