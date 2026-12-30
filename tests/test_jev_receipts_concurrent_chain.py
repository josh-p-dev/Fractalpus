"""Concurrent multi-thread and multi-process hash-chain tests for jev_receipts."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from pathlib import Path

from fractalpus import jev_receipts
from fractalpus.jev_receipt_lock import ensure_locked_receipt_writer
from fractalpus.specialization.jev_scorer import (
    RECEIPTS_FILENAME,
    _append_receipt_jsonl,
)


def test_multithread_concurrent_appends_preserve_hash_chain(tmp_path: Path) -> None:
    """8 threads x 15 appends across append_receipt + jev_scorer._append_receipt_jsonl."""
    ops_dir = tmp_path / ".ops"
    ledger = ops_dir / RECEIPTS_FILENAME
    n_threads = 8
    per_thread = 15
    barrier = threading.Barrier(n_threads)
    errors: list[BaseException] = []

    def worker(tid: int) -> None:
        try:
            barrier.wait(timeout=5.0)
            for idx in range(per_thread):
                rec = {
                    "caller_scope": f"thread-{tid}",
                    "status": "ok",
                    "decision": f"item-{tid}-{idx}",
                }
                if (tid + idx) % 2 == 0:
                    jev_receipts.append_receipt(rec, path=ledger)
                else:
                    _append_receipt_jsonl(ops_dir, rec)
        except (OSError, RuntimeError, TimeoutError, ValueError, AssertionError) as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30.0)

    assert not errors, f"Worker thread errors: {errors}"
    res = jev_receipts.verify_receipt_chain(ledger)
    assert res["ok"] is True, res
    assert res["errors"] == []
    assert res["count"] == n_threads * per_thread


def test_multiprocess_concurrent_appends_zero_forks(tmp_path: Path) -> None:
    """4 real Python subprocesses x 15 appends hitting the same ledger concurrently."""
    ledger = tmp_path / "jev_receipts.jsonl"
    n_procs = 4
    per_proc = 15
    worker_code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from fractalpus.jev_receipts import append_receipt\n"
        "from fractalpus.specialization.jev_scorer import _append_receipt_jsonl\n"
        "ledger = Path(sys.argv[1])\n"
        "pid = sys.argv[2]\n"
        "count = int(sys.argv[3])\n"
        "ops_dir = ledger.parent\n"
        "for i in range(count):\n"
        "    rec = {'caller_scope': f'proc-{pid}', 'status': 'ok', 'decision': f'p{pid}-{i}'}\n"
        "    if i % 3 == 0:\n"
        "        _append_receipt_jsonl(ops_dir, rec)\n"
        "    else:\n"
        "        append_receipt(rec, path=ledger)\n"
    )

    procs = [
        subprocess.Popen(
            [sys.executable, "-c", worker_code, str(ledger), str(p), str(per_proc)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for p in range(n_procs)
    ]

    for p_idx, proc in enumerate(procs):
        out, err = proc.communicate(timeout=60)
        assert proc.returncode == 0, f"Subprocess {p_idx} failed: {err or out}"

    res = jev_receipts.verify_receipt_chain(ledger)
    assert res["ok"] is True, res
    assert res["errors"] == []
    assert res["count"] == n_procs * per_proc


def test_ensure_locked_receipt_writer_is_reentrant_no_deadlock(tmp_path: Path) -> None:
    """Wrapping jev_receipts with ensure_locked_receipt_writer must never deadlock."""
    ledger = tmp_path / "reentrant.jsonl"
    assert ensure_locked_receipt_writer(jev_receipts) is True
    rec1 = jev_receipts.append_receipt(
        {"caller_scope": "reentrant-test", "status": "ok", "decision": "one"},
        path=ledger,
    )
    rec2 = jev_receipts.append_receipt(
        {"caller_scope": "reentrant-test", "status": "ok", "decision": "two"},
        path=ledger,
    )
    assert rec2["prev_receipt_sha256"] == rec1["receipt_sha256"]
    res = jev_receipts.verify_receipt_chain(ledger)
    assert res["ok"] is True, res
    assert res["errors"] == []
    assert res["count"] == 2


def test_jev_scorer_append_receipt_jsonl_emits_valid_hash_chain(tmp_path: Path) -> None:
    """jev_scorer._append_receipt_jsonl writes schema_version + valid SHA-256 chain."""
    ops_dir = tmp_path / ".ops"
    ledger = ops_dir / RECEIPTS_FILENAME

    _append_receipt_jsonl(
        ops_dir,
        {"caller_scope": "jev_scorer", "status": "ok", "decision": "first"},
    )
    _append_receipt_jsonl(
        ops_dir,
        {"caller_scope": "jev_scorer", "status": "ok", "decision": "second"},
    )

    lines = [
        json.loads(line)
        for line in ledger.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(lines) == 2
    for entry in lines:
        assert entry["schema_version"] == jev_receipts.SCHEMA_VERSION
        assert isinstance(entry["prev_receipt_sha256"], str) and len(entry["prev_receipt_sha256"]) == 64
        assert isinstance(entry["receipt_sha256"], str) and len(entry["receipt_sha256"]) == 64
    assert lines[0]["prev_receipt_sha256"] == jev_receipts.GENESIS_PREV_SHA256
    assert lines[1]["prev_receipt_sha256"] == lines[0]["receipt_sha256"]

    res = jev_receipts.verify_receipt_chain(ledger)
    assert res["ok"] is True, res
    assert res["errors"] == []
    assert res["count"] == 2
