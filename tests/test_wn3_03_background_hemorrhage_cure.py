"""Behavioral and throughput tests for WN3-03 background hemorrhage cure.

Covers:
- O(delta) IncrementalLedgerReader tailing, (size, mtime_ns) memoization,
  truncation/rotation/in-place rewrite recovery, partial trailing lines, and
  read_delta() semantics.
- ContentHashMemoizer caching and invalidation.
- LedgerWriteCoalescer batching, deduplication window collapsing, Bucket-A
  synchronous fail-closed bypass, context-manager exit flush, and concurrent
  multi-thread append integrity.
- IdempotentReservationGuard suppression of expired reservation storms while
  re-raising unrelated exceptions fail-closed.
- resolve_ephemeral_db_dir env override, path-traversal sanitization, and
  repo-local fallback.
- resolve_git_common_dir & ensure_git_info_exclude for standard repos and
  linked git worktrees.
- atomic_write_json atomic persistence without leftover temp files.
- Cellular CLI discovery and live JSON dispatch for `hemorrhage-audit`
  (`profile`, `relocate-check`, `benchmark`).
"""

from __future__ import annotations

import argparse
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import discover_commands, get_command_spec, register_all_commands
from fractalpus.infra import hotloop_coalescer as hc


class ReservationNotFoundError(LookupError):
    """Expired reservation exception matching guard name heuristic."""


class UnrelatedStorageError(RuntimeError):
    """Non-ignorable error that must propagate fail-closed."""


def _run_cli(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any]]:
    """Invoke the discovered `hemorrhage-audit` command via argparse."""
    discover_commands()
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    register_all_commands(subparsers)
    args = parser.parse_args(argv)
    exit_code = int(args.func(args))
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    return exit_code, payload


def _make_standard_repo(root: Path) -> Path:
    (root / ".git" / "info").mkdir(parents=True, exist_ok=True)
    return root


def _make_linked_worktree(tmp_path: Path) -> tuple[Path, Path]:
    """Create a synthetic main git dir and a linked worktree pointing to it."""
    common_git_dir = tmp_path / "main_repo" / ".git"
    (common_git_dir / "info").mkdir(parents=True, exist_ok=True)
    wt_git_dir = common_git_dir / "worktrees" / "wt-test"
    wt_git_dir.mkdir(parents=True, exist_ok=True)
    (wt_git_dir / "commondir").write_text("../..\n", encoding="utf-8")

    wt_root = tmp_path / "linked_wt"
    wt_root.mkdir(parents=True, exist_ok=True)
    (wt_root / ".git").write_text(f"gitdir: {wt_git_dir}\n", encoding="utf-8")
    return wt_root, common_git_dir


def test_incremental_reader_o_delta_tail_reads(tmp_path: Path) -> None:
    ledger = tmp_path / "telemetry.jsonl"
    reader = hc.IncrementalLedgerReader(ledger)
    expected: list[dict[str, Any]] = []

    batches = 20
    per_batch = 5
    for batch_idx in range(batches):
        lines: list[str] = []
        for item_idx in range(per_batch):
            rec = {
                "seq": batch_idx * per_batch + item_idx,
                "batch": batch_idx,
                "payload": f"event-{batch_idx}-{item_idx}-" + ("x" * 64),
            }
            expected.append(rec)
            lines.append(json.dumps(rec))
        with ledger.open("a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        # Ensure distinct mtime_ns on coarse filesystem clocks when appending.
        now_ns = time.time_ns() + (batch_idx + 1) * 1_000_000
        os.utime(ledger, ns=(now_ns, now_ns))

        records = reader.read_records()
        assert len(records) == len(expected)

    total_file_bytes = ledger.stat().st_size
    telemetry = reader.telemetry()
    assert records == expected
    # Each incremental read verifies at most prefix_hash_bytes to catch rotation/rewrite.
    assert telemetry.bytes_read >= total_file_bytes
    assert telemetry.bytes_read <= total_file_bytes + (batches - 1) * hc.DEFAULT_PREFIX_HASH_BYTES
    assert telemetry.bytes_skipped > telemetry.bytes_read
    assert telemetry.incremental_reads >= 1
    assert telemetry.records_parsed == batches * per_batch


def test_unchanged_file_memoization_and_content_hash_cache(tmp_path: Path) -> None:
    ledger = tmp_path / "memo.jsonl"
    rows = [{"id": i, "msg": "stable"} for i in range(10)]
    ledger.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    reader = hc.IncrementalLedgerReader(ledger)
    first = reader.read_records()
    t1 = reader.telemetry()
    assert first == rows
    assert t1.bytes_read == ledger.stat().st_size

    second = reader.read_records()
    third = reader.read_records()
    t3 = reader.telemetry()
    assert second == rows
    assert third == rows
    assert t3.bytes_read == t1.bytes_read
    assert t3.cache_hits >= 2
    assert t3.bytes_skipped >= 2 * ledger.stat().st_size

    load_calls = 0

    def loader(path: Path) -> list[dict[str, Any]]:
        nonlocal load_calls
        load_calls += 1
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]

    memo = hc.ContentHashMemoizer(prefix_hash_bytes=hc.DEFAULT_PREFIX_HASH_BYTES)
    val1, hit1 = memo.get_or_load(ledger, loader)
    val2, hit2 = memo.get_or_load(ledger, loader)
    assert val1 == rows and hit1 is False
    assert val2 == rows and hit2 is True
    assert load_calls == 1
    stats = memo.stats()
    assert stats["cache_hits"] == 1
    assert stats["cache_misses"] == 1

    memo.invalidate(ledger)
    val3, hit3 = memo.get_or_load(ledger, loader)
    assert val3 == rows and hit3 is False
    assert load_calls == 2


def test_reader_handles_truncation_rotation_and_inplace_rewrite(tmp_path: Path) -> None:
    ledger = tmp_path / "rotate.jsonl"
    initial = [{"gen": 1, "id": i, "pad": "a" * 80} for i in range(15)]
    ledger.write_text("\n".join(json.dumps(r) for r in initial) + "\n", encoding="utf-8")

    reader = hc.IncrementalLedgerReader(ledger)
    assert reader.read_records() == initial

    # Case 1: Truncation / smaller rotated file.
    rotated = [{"gen": 2, "id": 0}, {"gen": 2, "id": 1}]
    ledger.write_text("\n".join(json.dumps(r) for r in rotated) + "\n", encoding="utf-8")
    t_rot = time.time_ns() + 10_000_000
    os.utime(ledger, ns=(t_rot, t_rot))
    assert reader.read_records() == rotated
    assert reader.telemetry().resets >= 1

    resets_after_trunc = reader.telemetry().resets

    # Case 2: In-place rewrite with equal byte length and changed content prefix.
    rewritten_a = [{"gen": 3, "tag": "alpha-001", "val": 100}]
    rewritten_b = [{"gen": 3, "tag": "omega-999", "val": 200}]
    payload_a = json.dumps(rewritten_a[0]) + "\n"
    payload_b = json.dumps(rewritten_b[0]) + "\n"
    assert len(payload_a) == len(payload_b)

    ledger.write_text(payload_a, encoding="utf-8")
    t_a = t_rot + 10_000_000
    os.utime(ledger, ns=(t_a, t_a))
    assert reader.read_records() == rewritten_a

    resets_before_inplace = reader.telemetry().resets
    ledger.write_text(payload_b, encoding="utf-8")
    t_b = t_a + 10_000_000
    os.utime(ledger, ns=(t_b, t_b))
    assert reader.read_records() == rewritten_b
    assert reader.telemetry().resets >= resets_before_inplace + 1
    assert resets_before_inplace >= resets_after_trunc


def test_reader_handles_partial_trailing_line_without_duplication(tmp_path: Path) -> None:
    ledger = tmp_path / "partial.jsonl"
    rec1 = {"id": 1, "status": "complete"}
    rec2 = {"id": 2, "status": "split-across-writes"}
    rec2_text = json.dumps(rec2)
    split_at = len(rec2_text) // 2

    ledger.write_text(json.dumps(rec1) + "\n" + rec2_text[:split_at], encoding="utf-8")
    reader = hc.IncrementalLedgerReader(ledger)
    first = reader.read_records()
    assert first == [rec1]

    # Finish the partial line and add a trailing newline.
    with ledger.open("a", encoding="utf-8") as fh:
        fh.write(rec2_text[split_at:] + "\n")
    now_ns = time.time_ns() + 15_000_000
    os.utime(ledger, ns=(now_ns, now_ns))

    second = reader.read_records()
    assert second == [rec1, rec2]

    # Re-reading again must not duplicate or lose rec2.
    assert reader.read_records() == [rec1, rec2]


def test_coalescer_batches_500_plus_appends_into_minimal_flushes(tmp_path: Path) -> None:
    ledger = tmp_path / "coalesced.jsonl"
    total = 550
    with hc.LedgerWriteCoalescer(
        ledger,
        flush_interval_s=30.0,
        max_batch_size=128,
        dedup_window_s=0.0,
        fsync=False,
        auto_atexit=False,
    ) as coalescer:
        for i in range(total):
            coalescer.append({"seq": i, "kind": "telemetry"})
        stats = coalescer.stats()

    final_stats = coalescer.stats()
    assert final_stats.accepted_events == total
    assert final_stats.physical_flushes <= 20
    assert final_stats.physical_flushes < total
    assert final_stats.coalesced_writes == total
    assert stats.physical_flushes <= final_stats.physical_flushes

    records = hc.IncrementalLedgerReader(ledger).read_records()
    assert len(records) == total
    assert [r["seq"] for r in records] == list(range(total))


def test_coalescer_dedup_window_collapses_spam_warnings(tmp_path: Path) -> None:
    ledger = tmp_path / "dedup.jsonl"
    spam_count = 500
    with hc.LedgerWriteCoalescer(
        ledger,
        flush_interval_s=30.0,
        max_batch_size=1024,
        dedup_window_s=60.0,
        fsync=False,
        auto_atexit=False,
    ) as coalescer:
        for i in range(spam_count):
            coalescer.append(
                {
                    "source": "speciation_engine",
                    "level": "warning",
                    "msg": "duplicate speciation warning",
                    "iter": i,
                },
                dedup_key="speciation_engine:warning:dup",
            )

    stats = coalescer.stats()
    assert stats.accepted_events == spam_count
    assert stats.deduplicated_events == spam_count - 1
    assert stats.physical_flushes <= 5

    records = hc.IncrementalLedgerReader(ledger).read_records()
    assert len(records) >= 1
    assert len(records) <= 5
    total_coalesced = sum(int(r.get("coalesced_count", 1)) for r in records)
    assert total_coalesced == spam_count


def test_bucket_a_sync_bypass_and_fail_closed(tmp_path: Path) -> None:
    ledger = tmp_path / "bucket_a.jsonl"
    coalescer = hc.LedgerWriteCoalescer(
        ledger,
        flush_interval_s=60.0,
        max_batch_size=1024,
        fsync=True,
        auto_atexit=False,
    )
    try:
        coalescer.append({"seq": 1, "kind": "buffered"}, bucket="bucket_b")
        coalescer.append({"seq": 2, "kind": "critical-flag"}, critical=True)
        coalescer.append({"seq": 3, "kind": "sync-flag"}, sync=True)
        coalescer.append({"seq": 4, "kind": "bucket-a"}, bucket="bucket_a")

        # Bucket-A records must already be durable BEFORE flush/close.
        on_disk = hc.IncrementalLedgerReader(ledger).read_records()
        assert [r["seq"] for r in on_disk] == [2, 3, 4]
        assert coalescer.stats().sync_bypasses == 3
    finally:
        coalescer.close()

    after_close = hc.IncrementalLedgerReader(ledger).read_records()
    assert {r["seq"] for r in after_close} == {1, 2, 3, 4}

    # Unwritable target (existing directory) must fail closed on Bucket-A.
    dir_target = tmp_path / "not_a_file"
    dir_target.mkdir()
    failing = hc.LedgerWriteCoalescer(dir_target, fsync=False, auto_atexit=False)
    with pytest.raises((hc.BucketABypassError, OSError)):
        failing.append({"seq": 99}, bucket="bucket_a", sync=True)
    assert failing.stats().sync_errors >= 1


def test_coalescer_context_manager_exit_flushes_buffer(tmp_path: Path) -> None:
    ledger = tmp_path / "ctx.jsonl"
    expected_count = 37
    with hc.LedgerWriteCoalescer(
        ledger,
        flush_interval_s=60.0,
        max_batch_size=1024,
        fsync=False,
        auto_atexit=False,
    ) as coalescer:
        for i in range(expected_count):
            coalescer.append({"id": i})
        assert not ledger.exists() or ledger.stat().st_size == 0

    assert ledger.exists()
    records = hc.IncrementalLedgerReader(ledger).read_records()
    assert len(records) == expected_count
    assert [r["id"] for r in records] == list(range(expected_count))


def test_coalescer_concurrent_multithread_append_safety(tmp_path: Path) -> None:
    ledger = tmp_path / "concurrent.jsonl"
    num_threads = 8
    per_thread = 50
    expected_total = num_threads * per_thread
    barrier = threading.Barrier(num_threads)

    with hc.LedgerWriteCoalescer(
        ledger,
        flush_interval_s=30.0,
        max_batch_size=64,
        fsync=False,
        auto_atexit=False,
    ) as coalescer:
        def worker(tid: int) -> None:
            barrier.wait()
            for idx in range(per_thread):
                coalescer.append({"tid": tid, "idx": idx, "marker": f"t{tid}-i{idx}"})

        with ThreadPoolExecutor(max_workers=num_threads) as pool:
            futures = [pool.submit(worker, tid) for tid in range(num_threads)]
            for fut in futures:
                fut.result()

    raw_lines = [line for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(raw_lines) == expected_total
    parsed = [json.loads(line) for line in raw_lines]
    markers = {(r["tid"], r["idx"]) for r in parsed}
    assert len(markers) == expected_total


def test_idempotent_reservation_guard_suppresses_storms_and_reraises_unknown() -> None:
    guard = hc.IdempotentReservationGuard(suppress_window_s=60.0)

    def ok_release(res_id: str) -> str:
        return f"released:{res_id}"

    ok, result, status = guard.safe_release(ok_release, "res-ok")
    assert (ok, result, status) == (True, "released:res-ok", "released")

    def missing_release(res_id: str) -> None:
        raise ReservationNotFoundError(f"missing {res_id}")

    statuses: list[str] = []
    for _ in range(505):
        ok_m, res_m, st_m = guard.safe_release(
            missing_release,
            "res-expired",
            not_found_types=(ReservationNotFoundError,),
        )
        assert ok_m is False
        assert res_m is None
        statuses.append(st_m)

    assert statuses[0] == "not_found_recorded"
    assert statuses[1:] == ["suppressed_duplicate"] * 504

    def boom(_res_id: str) -> None:
        raise UnrelatedStorageError("disk corruption")

    with pytest.raises(UnrelatedStorageError, match="disk corruption"):
        guard.safe_release(boom, "res-boom", not_found_types=(ReservationNotFoundError,))

    summary = guard.summary()
    assert summary["released_count"] == 1
    assert summary["not_found_count"] == 505
    assert summary["suppressed_count"] == 504
    assert summary["unique_missing_count"] == 1
    assert summary["total_calls"] == 507


def test_resolve_ephemeral_db_dir_env_override_sanitization_and_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    external_runtime = tmp_path / "external_runtime"

    res_env = hc.resolve_ephemeral_db_dir(
        repo_root,
        db_name="../evil/blood_db",
        env={hc.OPS_RUNTIME_DIR_ENV: str(external_runtime)},
    )
    assert res_env.source == "env_override"
    assert res_env.outside_repo is True
    assert res_env.fallback_used is False
    resolved_env_path = Path(res_env.resolved_path).resolve()
    assert resolved_env_path.is_relative_to(external_runtime.resolve())
    assert ".." not in resolved_env_path.parts

    # Fallback case: unset env and no spillover volume.
    import fractalpus.infra.volume_pool as volume_pool

    monkeypatch.setattr(
        volume_pool,
        "select_best_volume",
        lambda *_args, **_kwargs: {
            "spilled_over": False,
            "selected_writable_base": str(repo_root),
            "reason": "primary_has_headroom",
        },
    )
    res_fb = hc.resolve_ephemeral_db_dir(repo_root, db_name="blood_db", env={})
    assert res_fb.source == "repo_local_fallback"
    assert res_fb.fallback_used is True
    assert res_fb.outside_repo is False
    assert res_fb.volume_reason == "primary_has_headroom"
    assert Path(res_fb.resolved_path).resolve() == (repo_root / ".ops" / "local_db" / "blood_db").resolve()


def test_ensure_git_info_exclude_standard_repo_and_linked_worktree(tmp_path: Path) -> None:
    # Standard repo.
    std_repo = _make_standard_repo(tmp_path / "std_repo")
    common_dir, is_wt = hc.resolve_git_common_dir(std_repo)
    assert is_wt is False
    assert common_dir.resolve() == (std_repo / ".git").resolve()

    audit_1 = hc.ensure_git_info_exclude(std_repo, apply=True)
    assert audit_1.is_worktree is False
    assert audit_1.protected is True
    assert audit_1.applied is True
    assert set(audit_1.added_patterns) == set(hc.DEFAULT_EXCLUDE_PATTERNS)

    audit_2 = hc.ensure_git_info_exclude(std_repo, apply=True)
    assert audit_2.protected is True
    assert audit_2.added_patterns == ()
    assert audit_2.missing_patterns == ()

    # Linked worktree.
    wt_root, wt_common_git = _make_linked_worktree(tmp_path)
    resolved_common, wt_flag = hc.resolve_git_common_dir(wt_root)
    assert wt_flag is True
    assert resolved_common.resolve() == wt_common_git.resolve()

    wt_audit_1 = hc.ensure_git_info_exclude(wt_root, apply=True)
    assert wt_audit_1.is_worktree is True
    assert wt_audit_1.protected is True
    assert Path(wt_audit_1.exclude_file).resolve() == (wt_common_git / "info" / "exclude").resolve()
    assert set(wt_audit_1.added_patterns) == set(hc.DEFAULT_EXCLUDE_PATTERNS)

    wt_audit_2 = hc.ensure_git_info_exclude(wt_root, apply=True)
    assert wt_audit_2.protected is True
    assert wt_audit_2.added_patterns == ()

    # Parent `.ops/` rule covers child `.ops/...` patterns without duplicate appends.
    parent_repo = _make_standard_repo(tmp_path / "parent_exclude_repo")
    exclude_file = parent_repo / ".git" / "info" / "exclude"
    exclude_file.write_text(".ops/\n", encoding="utf-8")
    parent_audit = hc.ensure_git_info_exclude(parent_repo, apply=True)
    assert parent_audit.protected is True
    assert parent_audit.missing_patterns == ()
    assert parent_audit.added_patterns == ()
    assert exclude_file.read_text(encoding="utf-8").strip() == ".ops/"


def test_cli_cell_discovery_hemorrhage_audit() -> None:
    specs = discover_commands()
    assert "hemorrhage-audit" in specs
    spec = get_command_spec("hemorrhage-audit")
    assert spec is not None
    assert spec.name == "hemorrhage-audit"
    assert spec.register_parser is not None
    assert spec.handler is not None


def test_cli_profile_json_emits_decision_envelope_and_metrics(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    ledger = ops_dir / "events.jsonl"
    rows = [{"id": i, "payload": "p" * 40} for i in range(25)]
    ledger.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    code, payload = _run_cli(
        ["hemorrhage-audit", "profile", "--ops-dir", str(ops_dir), "--json"],
        capsys,
    )
    assert code == 0
    assert payload["subcommand"] == "profile"
    assert payload["ledger_count"] == 1
    assert payload["total_records"] == 25
    assert payload["total_bytes"] == ledger.stat().st_size
    assert payload["decision_contract"]["schema_version"] == "DecisionContractV1"
    assert payload["decision_effect"]["schema_version"] == "DecisionEffectV1"


def test_cli_relocate_check_json_detects_in_tree_db_and_excludes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _make_standard_repo(tmp_path / "repo_bloat")
    blood_db = repo / ".ops" / "blood_db"
    blood_db.mkdir(parents=True)
    (blood_db / "state.sqlite3").write_bytes(b"x" * 2048)

    code, payload = _run_cli(
        [
            "hemorrhage-audit",
            "relocate-check",
            "--repo-root",
            str(repo),
            "--apply-exclude",
            "--json",
        ],
        capsys,
    )
    assert code == 0
    assert payload["subcommand"] == "relocate-check"
    assert payload["in_tree_db_bytes"] >= 2048
    assert payload["git_exclude"]["protected"] is True
    assert payload["decision_contract"]["schema_version"] == "DecisionContractV1"
    assert payload["decision_effect"]["schema_version"] == "DecisionEffectV1"


def test_cli_benchmark_json_proves_real_reduction(capsys: pytest.CaptureFixture[str]) -> None:
    code, payload = _run_cli(
        ["hemorrhage-audit", "benchmark", "--entries", "200", "--queries", "10", "--json"],
        capsys,
    )
    assert code == 0
    assert payload["subcommand"] == "benchmark"
    assert payload["bytes_saved"] > 0
    read_bm = payload["read_benchmark"]
    write_bm = payload["write_benchmark"]
    assert read_bm["byte_reduction_ratio"] > 1.0 or payload["speedup_ratio"] > 1.0
    assert write_bm["coalesced_flushes"] < write_bm["uncoalesced_flushes"]
    assert payload["decision_contract"]["schema_version"] == "DecisionContractV1"
    assert payload["decision_effect"]["schema_version"] == "DecisionEffectV1"


def test_incremental_reader_read_delta_returns_only_new_records(tmp_path: Path) -> None:
    ledger = tmp_path / "delta.jsonl"
    r1 = [{"id": 1}, {"id": 2}]
    r2 = [{"id": 3}, {"id": 4}, {"id": 5}]
    ledger.write_text("\n".join(json.dumps(r) for r in r1) + "\n", encoding="utf-8")

    reader = hc.IncrementalLedgerReader(ledger)
    assert reader.read_delta() == r1
    assert reader.read_delta() == []

    with ledger.open("a", encoding="utf-8") as fh:
        fh.write("\n".join(json.dumps(r) for r in r2) + "\n")
    now_ns = time.time_ns() + 10_000_000
    os.utime(ledger, ns=(now_ns, now_ns))

    assert reader.read_delta() == r2
    assert reader.read_delta() == []
    assert reader.read_records() == r1 + r2


def test_atomic_write_json_persists_cleanly_without_temp_leftovers(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "state.json"
    data = {"schema": "1.0", "ok": True, "counts": [1, 2, 3]}
    written = hc.atomic_write_json(target, data)
    assert written == target
    assert json.loads(target.read_text(encoding="utf-8")) == data
    siblings = list(target.parent.iterdir())
    assert siblings == [target]


def test_failed_flush_retains_pending_events_for_retry(tmp_path: Path) -> None:
    ledger = tmp_path / "retry_flush.jsonl"
    normal_events = [{"seq": i, "kind": "normal"} for i in range(4)]
    dedup_key = "speciation_engine:retry-warn"
    dedup_repeats = 2
    expected_pending_count = len(normal_events) + 1

    coalescer = hc.LedgerWriteCoalescer(
        ledger,
        flush_interval_s=60.0,
        max_batch_size=1024,
        dedup_window_s=60.0,
        fsync=False,
        auto_atexit=False,
    )
    try:
        for event in normal_events:
            coalescer.append(event)
        for idx in range(dedup_repeats):
            coalescer.append(
                {"seq": 100 + idx, "kind": "dedup_warn"},
                dedup_key=dedup_key,
            )

        # Induce a real OS-level write failure (PermissionError on Windows / IsADirectoryError on POSIX).
        ledger.mkdir()
        with pytest.raises(OSError):
            coalescer.flush(force=True)

        assert coalescer.stats().buffered_events == expected_pending_count
        assert coalescer.stats().physical_flushes == 0

        ledger.rmdir()
        flushed_count = coalescer.flush(force=True)
        assert flushed_count == expected_pending_count
        assert coalescer.stats().buffered_events == 0
    finally:
        if ledger.is_dir():
            ledger.rmdir()
        coalescer.close()

    records = hc.IncrementalLedgerReader(ledger).read_records()
    assert len(records) == expected_pending_count
    normal_on_disk = [r for r in records if r.get("kind") == "normal"]
    dedup_on_disk = [r for r in records if r.get("dedup_key") == dedup_key]
    assert [r["seq"] for r in normal_on_disk] == [r["seq"] for r in normal_events]
    expected_dedup_entries = 1
    assert len(dedup_on_disk) == expected_dedup_entries
    assert dedup_on_disk[0]["coalesced_count"] == dedup_repeats


def test_same_size_tail_rewrite_past_prefix_returns_updated_record(tmp_path: Path) -> None:
    ledger = tmp_path / "tail_rewrite.jsonl"
    prefix_rows = [{"seq": i, "pad": "p" * 120} for i in range(20)]
    old_payload = "a" * 100
    new_payload = "b" * 100
    prefix_text = "\n".join(json.dumps(r) for r in prefix_rows) + "\n"
    assert len(prefix_text.encode("utf-8")) > hc.DEFAULT_PREFIX_HASH_BYTES

    old_tail = json.dumps({"seq": 999, "payload": old_payload}) + "\n"
    new_tail = json.dumps({"seq": 999, "payload": new_payload}) + "\n"
    assert len(old_tail.encode("utf-8")) == len(new_tail.encode("utf-8"))

    ledger.write_text(prefix_text + old_tail, encoding="utf-8")
    initial_size = ledger.stat().st_size

    reader = hc.IncrementalLedgerReader(ledger)
    first_records = reader.read_records()
    assert first_records[-1]["payload"] == old_payload
    resets_before = reader.telemetry().resets
    st_before = ledger.stat()

    ledger.write_text(prefix_text + new_tail, encoding="utf-8")
    assert ledger.stat().st_size == initial_size
    os.utime(ledger, ns=(st_before.st_atime_ns, st_before.st_mtime_ns + 1_000_000_000))

    second_records = reader.read_records()
    assert reader.telemetry().resets >= resets_before + 1
    assert second_records[-1]["payload"] == new_payload


def test_empty_profile_and_synthetic_benchmark_emit_invoked_not_effective(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    missing_ops = tmp_path / "missing_ops"
    empty_ops = tmp_path / "empty_ops"
    empty_ops.mkdir()

    for ops_dir in (missing_ops, empty_ops):
        code, payload = _run_cli(
            ["hemorrhage-audit", "profile", "--ops-dir", str(ops_dir), "--json"],
            capsys,
        )
        assert code == 0
        effect = payload["decision_effect"]
        assert effect["claimed_state"] == "INVOKED"
        assert effect["behavioral_delta"]["changed"] is False
        assert effect["provenance"] == "live_execution"

    bench_code, bench_payload = _run_cli(
        ["hemorrhage-audit", "benchmark", "--entries", "50", "--queries", "5", "--json"],
        capsys,
    )
    assert bench_code == 0
    bench_effect = bench_payload["decision_effect"]
    assert bench_effect["claimed_state"] == "INVOKED"
    assert bench_effect["behavioral_delta"]["changed"] is False
    assert bench_effect["provenance"] == "synthetic_test"

    _contract, guard_effect = hc.build_decision_envelope(
        action="synthetic-check",
        before={"count": 0},
        after={"count": 1},
        receipt_id="test-synthetic-guard",
        effective=True,
        provenance="synthetic_test",
    )
    assert guard_effect["claimed_state"] == "INVOKED"
    assert guard_effect["behavioral_delta"]["changed"] is False
    assert guard_effect["provenance"] == "synthetic_test"


def test_append_after_close_raises_for_normal_and_bucket_a(tmp_path: Path) -> None:
    ledger = tmp_path / "closed.jsonl"
    coalescer = hc.LedgerWriteCoalescer(
        ledger,
        flush_interval_s=60.0,
        max_batch_size=1024,
        fsync=False,
        auto_atexit=False,
    )
    coalescer.append({"ok": 1})
    coalescer.close()
    accepted_before = coalescer.stats().accepted_events

    with pytest.raises(RuntimeError):
        coalescer.append({"x": 1})
    with pytest.raises(RuntimeError):
        coalescer.append({"x": 2}, bucket="bucket_a", sync=True)

    assert coalescer.stats().accepted_events == accepted_before


def test_read_delta_unchanged_and_incremental_avoids_full_list_copy(tmp_path: Path) -> None:
    ledger = tmp_path / "delta_no_copy.jsonl"
    initial_rows = [{"id": i} for i in range(4)]
    appended_rows = [{"id": 4}, {"id": 5}]
    ledger.write_text("\n".join(json.dumps(r) for r in initial_rows) + "\n", encoding="utf-8")

    class _NoReadRecordsSpy(hc.IncrementalLedgerReader):
        def __init__(self, path: Path) -> None:
            super().__init__(path)
            self.read_records_calls = 0

        def read_records(self) -> list[dict[str, Any]]:
            self.read_records_calls += 1
            return super().read_records()

    reader = _NoReadRecordsSpy(ledger)
    assert reader.read_delta() == initial_rows
    t_after_initial = reader.telemetry()

    assert reader.read_delta() == []
    t_after_unchanged = reader.telemetry()
    assert t_after_unchanged.cache_hits == t_after_initial.cache_hits + 1
    assert t_after_unchanged.bytes_read == t_after_initial.bytes_read

    st_before = ledger.stat()
    with ledger.open("a", encoding="utf-8") as fh:
        fh.write("\n".join(json.dumps(r) for r in appended_rows) + "\n")
    os.utime(ledger, ns=(st_before.st_atime_ns, st_before.st_mtime_ns + 1_000_000_000))

    assert reader.read_delta() == appended_rows
    expected_read_records_calls = 0
    assert reader.read_records_calls == expected_read_records_calls
