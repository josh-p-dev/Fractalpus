"""Behavioral tests for SING-43A (#10051): lock contention cure & atomic JSONL spooling."""

from __future__ import annotations

import json
import os
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path

import pytest

from fractalpus.roles.outcomes import (
    CAPABILITY_LEDGER_REL_PATH,
    OUTCOMES_REL_PATH,
    SPECIALIZATION_OUTCOMES_REL_PATH,
    RoleOutcomeV1,
    load_role_outcomes,
    record_role_outcome,
)
from fractalpus.storage_io import (
    ProcessFileLock,
    drain_jsonl_spools,
    file_lock,
    locked_append_jsonl,
    locked_read_jsonl,
    normalize_lock_path,
    spool_files_for,
)


def _process_append_worker(args: tuple[str, int, int]) -> list[int]:
    ledger_str, worker_idx, count = args
    ledger_path = Path(ledger_str)
    emitted: list[int] = []
    for i in range(count):
        seq = worker_idx * 1000 + i
        locked_append_jsonl(
            ledger_path,
            {"seq": seq, "worker": worker_idx, "pid": os.getpid()},
            lock_budget_s=0.03,
            spool_on_timeout=True,
        )
        emitted.append(seq)
    return emitted


def _process_outcome_worker(args: tuple[str, int, int]) -> list[str]:
    repo_str, worker_idx, count = args
    cids: list[str] = []
    for i in range(count):
        cid = f"proc-{worker_idx}-item-{i}"
        record_role_outcome(
            repo_str,
            RoleOutcomeV1(
                role_id="builder",
                cid=cid,
                shift_id=f"shift-{worker_idx}-{i}",
                verified_pass=False,
                effective=False,
                metadata={"outcome_verified": False, "five_state": "UNVERIFIED_RETIREMENT_ONLY"},
            ),
            emit_capability_ledger=True,
            trigger_auto_evolve=False,
        )
        cids.append(cid)
    return cids


def test_spool_fallback_when_lock_held_and_drain_on_read(tmp_path: Path) -> None:
    ledger = tmp_path / "capability_ledger.jsonl"
    records = [{"id": f"rec-{i}", "value": i} for i in range(6)]

    start = time.monotonic()
    with file_lock(ledger, timeout_s=2.0):
        for rec in records:
            locked_append_jsonl(ledger, rec, lock_budget_s=0.02, spool_on_timeout=True)
    elapsed = time.monotonic() - start

    assert elapsed < 1.0, f"spooled appends stalled too long: {elapsed:.3f}s"
    spools = spool_files_for(ledger)
    assert len(spools) == len(records)
    for sp in spools:
        assert sp.parent == ledger.parent
        assert sp.name.startswith("capability_ledger.spool.")
        assert sp.name.endswith(".jsonl")

    loaded = locked_read_jsonl(ledger)
    assert {r["id"] for r in loaded} == {r["id"] for r in records}
    assert len(loaded) == len(records)
    assert spool_files_for(ledger) == []


def test_locked_append_strict_mode_raises_timeout_when_disabled(tmp_path: Path) -> None:
    ledger = tmp_path / "strict.jsonl"
    with file_lock(ledger, timeout_s=2.0), pytest.raises(TimeoutError):
        locked_append_jsonl(
            ledger,
            {"id": "blocked"},
            timeout_s=0.04,
            spool_on_timeout=False,
        )
    assert spool_files_for(ledger) == []
    assert not ledger.exists()


def test_multithreaded_contention_zero_timeouts_and_full_preservation(
    tmp_path: Path,
) -> None:
    ledger = tmp_path / "capability_ledger.jsonl"
    total_threads = 12
    per_thread = 15
    expected_seqs = {t * 1000 + i for t in range(total_threads) for i in range(per_thread)}

    def _writer(tid: int) -> None:
        for i in range(per_thread):
            locked_append_jsonl(
                ledger,
                {"seq": tid * 1000 + i, "tid": tid},
                lock_budget_s=0.02,
                spool_on_timeout=True,
            )

    start = time.monotonic()
    with ThreadPoolExecutor(max_workers=total_threads) as pool:
        list(pool.map(_writer, range(total_threads)))
    elapsed = time.monotonic() - start

    assert elapsed < 5.0
    drained = drain_jsonl_spools(ledger)
    assert drained >= 0
    rows = locked_read_jsonl(ledger)
    seqs = [int(r["seq"]) for r in rows]
    assert len(seqs) == len(expected_seqs)
    assert set(seqs) == expected_seqs
    assert spool_files_for(ledger) == []


def test_multiprocess_append_and_outcome_contention_preservation(tmp_path: Path) -> None:
    ledger = tmp_path / "mp_ledger.jsonl"
    workers = 4
    per_worker = 8
    expected_seqs = {w * 1000 + i for w in range(workers) for i in range(per_worker)}

    with ProcessPoolExecutor(max_workers=workers) as pool:
        results = list(
            pool.map(
                _process_append_worker,
                [(str(ledger), w, per_worker) for w in range(workers)],
            )
        )
    assert sum(len(r) for r in results) == len(expected_seqs)
    rows = locked_read_jsonl(ledger)
    assert {int(r["seq"]) for r in rows} == expected_seqs
    assert len(rows) == len(expected_seqs)
    assert spool_files_for(ledger) == []

    repo = tmp_path / "repo"
    (repo / ".ops").mkdir(parents=True, exist_ok=True)
    expected_cids = {f"proc-{w}-item-{i}" for w in range(workers) for i in range(per_worker)}
    with ProcessPoolExecutor(max_workers=workers) as pool:
        cid_batches = list(
            pool.map(
                _process_outcome_worker,
                [(str(repo), w, per_worker) for w in range(workers)],
            )
        )
    assert sum(len(b) for b in cid_batches) == len(expected_cids)

    cap_rows = locked_read_jsonl(repo / CAPABILITY_LEDGER_REL_PATH)
    out_rows = locked_read_jsonl(repo / OUTCOMES_REL_PATH)
    spec_rows = locked_read_jsonl(repo / SPECIALIZATION_OUTCOMES_REL_PATH)
    assert {r["cid"] for r in cap_rows} == expected_cids
    assert {r["cid"] for r in out_rows} == expected_cids
    assert {r["cid"] for r in spec_rows} == expected_cids
    assert len(cap_rows) == len(expected_cids)
    assert len(out_rows) == len(expected_cids)
    assert len(spec_rows) == len(expected_cids)


def test_stale_lockfile_recovery_dead_pid_and_aged_mtime(tmp_path: Path) -> None:
    target = tmp_path / "capability_ledger.jsonl"
    lock_path = normalize_lock_path(target)

    # Dead PID lockfile should be reclaimed immediately even with fresh mtime.
    lock_path.write_text(f"99999999:{time.time()}\n", encoding="utf-8")
    start = time.monotonic()
    with ProcessFileLock(lock_path, timeout_s=1.0, stale_s=60.0):
        assert lock_path.exists()
    assert time.monotonic() - start < 0.5

    # Aged mtime lockfile with current PID should be reclaimed as stale.
    lock_path.write_text(f"{os.getpid()}:{time.time() - 120.0}\n", encoding="utf-8")
    old_ts = time.time() - 120.0
    os.utime(lock_path, (old_ts, old_ts))
    start = time.monotonic()
    with ProcessFileLock(lock_path, timeout_s=1.0, stale_s=1.0):
        assert lock_path.exists()
    assert time.monotonic() - start < 0.5


def test_atomic_spool_merge_integrity_and_temp_file_isolation(tmp_path: Path) -> None:
    ledger = tmp_path / "capability_ledger.jsonl"
    # Primary file intentionally lacks trailing newline.
    ledger.write_text('{"id": "existing"}', encoding="utf-8")

    # Partial/in-flight temp file must NEVER be picked up or merged.
    tmp_file = tmp_path / ".capability_ledger.spooltmp.123.456.0.deadbeef.tmp"
    tmp_file.write_text('{"id": "half-written', encoding="utf-8")

    # Complete atomic spool file with two valid lines and one blank line.
    spool_a = tmp_path / "capability_ledger.spool.101.1000.0.aaaa1111.jsonl"
    spool_a.write_text(
        json.dumps({"id": "s1"}) + "\n\n" + json.dumps({"id": "s2"}) + "\n",
        encoding="utf-8",
    )
    # Second spool file with a corrupted line mixed with a valid line.
    spool_b = tmp_path / "capability_ledger.spool.102.1001.0.bbbb2222.jsonl"
    spool_b.write_text(
        '{bad json line\n' + json.dumps({"id": "s3"}) + "\n",
        encoding="utf-8",
    )

    assert spool_files_for(ledger) == [spool_a, spool_b]
    merged = drain_jsonl_spools(ledger)
    assert merged == 3
    assert spool_files_for(ledger) == []
    assert tmp_file.exists(), "in-flight spooltemp file should never be touched by drain"

    raw_lines = [ln for ln in ledger.read_text(encoding="utf-8").splitlines() if ln.strip()]
    parsed = [json.loads(ln) for ln in raw_lines]
    assert {r["id"] for r in parsed} == {"existing", "s1", "s2", "s3"}
    assert len(parsed) == 4


def test_record_role_outcome_fast_under_held_capability_ledger_lock(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    ledger = repo / CAPABILITY_LEDGER_REL_PATH
    ledger.parent.mkdir(parents=True, exist_ok=True)

    expected_cids = {f"held-{i}" for i in range(5)}
    start = time.monotonic()
    with file_lock(ledger, timeout_s=2.0):
        for cid in sorted(expected_cids):
            res = record_role_outcome(
                repo,
                RoleOutcomeV1(
                    role_id="builder",
                    cid=cid,
                    shift_id=f"s-{cid}",
                    verified_pass=False,
                    effective=False,
                    metadata={"outcome_verified": False, "five_state": "UNVERIFIED_RETIREMENT_ONLY"},
                ),
                emit_capability_ledger=True,
                trigger_auto_evolve=False,
            )
            assert res["recorded"] is True
    elapsed = time.monotonic() - start

    assert elapsed < 1.0, f"record_role_outcome stalled under held lock: {elapsed:.3f}s"
    assert len(spool_files_for(ledger)) == len(expected_cids)

    cap_rows = locked_read_jsonl(ledger)
    assert {r["cid"] for r in cap_rows} == expected_cids
    assert spool_files_for(ledger) == []


def test_load_role_outcomes_drains_when_primary_missing(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    outcomes_path = repo / OUTCOMES_REL_PATH
    outcomes_path.parent.mkdir(parents=True, exist_ok=True)

    with file_lock(outcomes_path, timeout_s=2.0):
        locked_append_jsonl(
            outcomes_path,
            RoleOutcomeV1(role_id="scout", cid="only-spooled-1").to_dict(),
            lock_budget_s=0.02,
            spool_on_timeout=True,
        )
    assert not outcomes_path.exists()
    assert len(spool_files_for(outcomes_path)) == 1

    loaded = load_role_outcomes(repo, role_id="scout")
    assert [r.cid for r in loaded] == ["only-spooled-1"]
    assert outcomes_path.exists()
    assert spool_files_for(outcomes_path) == []
