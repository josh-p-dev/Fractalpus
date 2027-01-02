"""Behavioral regression tests for SW-3 (#5799) ledger effectiveness fixes.

Covers:
1. Idempotent / no-op ``_run_post_retire_hooks`` and pre-execution ``cmd_retire``
   do not emit spurious ``success=False, retired_cids=[]`` receipts.
2. Direct ``_run_retire_smartscript_and_s2_hooks(..., retired_cids=[], dry_run=False)``
   tags ``outcome="noop"`` so ``summarize_capability_ledger`` suppresses it, while
   ``failed=True`` records ``outcome="failed"`` and IS counted.
3. Legacy ``bus_retire`` / ``retire-and-prune`` empty-``retired_cids`` receipts
   without ``outcome="failed"`` or ``error`` are suppressed as no-ops.
4. Full-file JSONL reads retain older 100%-effective records beyond 256 KB
   (zero ``_TAIL_MAX_BYTES`` truncation cliff), and warm-path cache stays <50ms
   and invalidates on append.
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from fractalpus.bus import retire as retire_mod
from fractalpus.smartscripts.ledger_bridge import summarize_capability_ledger


def _read_jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_post_retire_noop_emits_no_receipt_and_failure_is_recorded(
    tmp_path: Path, monkeypatch
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)

    monkeypatch.setattr(
        retire_mod,
        "run_post_retire_hooks",
        lambda **kwargs: {"ok": True},
    )
    monkeypatch.setattr(
        retire_mod,
        "_record_closed_loop_retire_outcomes",
        lambda **kwargs: {},
    )

    retire_mod._run_post_retire_hooks(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        retired_cids=[],
        dry_run=False,
    )
    receipts_path = ops_dir / "smartscripts" / "exec_receipts.jsonl"
    assert _read_jsonl(receipts_path) == []

    # Real retirement failure MUST still be emitted and counted.
    monkeypatch.setattr(
        retire_mod,
        "run_post_retire_hooks",
        lambda **kwargs: {"ok": False, "errors": ["boom"]},
    )
    retire_mod._run_post_retire_hooks(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        retired_cids=[],
        dry_run=False,
    )
    rows = _read_jsonl(receipts_path)
    assert len(rows) == 1
    assert rows[0]["success"] is False
    assert rows[0]["outcome"] == "failed"

    summary = summarize_capability_ledger(tmp_path)
    assert summary["per_skill"]["retire-and-prune"]["invoked"] == 1
    assert summary["per_skill"]["retire-and-prune"]["effective"] == 0


def test_cmd_retire_does_not_emit_pre_execution_receipt(
    tmp_path: Path, monkeypatch
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    monkeypatch.setattr(retire_mod, "run_cmd_retire", lambda args, **kwargs: 0)

    args = argparse.Namespace(
        repo_root=str(tmp_path),
        ops_dir=str(ops_dir),
        handoff="",
        message="",
        dry_run=False,
    )
    assert retire_mod.cmd_retire(args) == 0
    receipts_path = ops_dir / "smartscripts" / "exec_receipts.jsonl"
    assert _read_jsonl(receipts_path) == []


def test_direct_noop_and_legacy_bus_retire_receipts_suppressed(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    receipts_path = ops_dir / "smartscripts" / "exec_receipts.jsonl"
    receipts_path.parent.mkdir(parents=True, exist_ok=True)

    retire_mod._run_retire_smartscript_and_s2_hooks(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        retired_cids=[],
        dry_run=False,
    )
    rows = _read_jsonl(receipts_path)
    assert len(rows) == 1
    assert rows[0]["outcome"] == "noop"

    # Append a legacy pre-fix spurious bus_retire receipt without outcome="noop"
    # and a real live successful receipt.
    legacy = {
        "ts_utc": "2026-01-01T00:00:00Z",
        "skill_id": "retire-and-prune",
        "execution_id": "rp-legacy-noop",
        "success": False,
        "execution_mode": "live",
        "provenance": "live_execution",
        "tokens_saved_est": 0,
        "source": "bus_retire",
        "retired_cids": [],
        "dry_run": False,
    }
    good = {
        "ts_utc": "2026-01-01T00:01:00Z",
        "skill_id": "retire-and-prune",
        "execution_id": "rp-good-1",
        "success": True,
        "verified": True,
        "execution_mode": "live",
        "provenance": "live_execution",
        "tokens_saved_est": 120,
        "source": "bus_retire",
        "retired_cids": ["cid-1"],
        "dry_run": False,
    }
    with receipts_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(legacy) + "\n")
        fh.write(json.dumps(good) + "\n")

    summary = summarize_capability_ledger(tmp_path)
    assert summary["noop_rows_suppressed"] == 2
    assert summary["per_skill"]["retire-and-prune"]["invoked"] == 1
    assert summary["per_skill"]["retire-and-prune"]["effective"] == 1


def test_ledger_over_1mb_retains_old_effective_records_and_warm_cache_fast(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    ledger_path = ops_dir / "capability_ledger.jsonl"

    old_entry = {
        "ts_utc": "2026-01-01T00:00:00Z",
        "capability_id": "cli_cell_early",
        "state": "effective",
        "execution_id": "exec-early-1",
        "provenance": "live_execution",
        "detail": {"success": True, "verified": True, "execution_mode": "live"},
    }
    filler_entry = {
        "ts_utc": "2026-01-02T00:00:00Z",
        "capability_id": "cli_cell_filler",
        "state": "invoked",
        "execution_id": "exec-filler-0",
        "provenance": "live_execution",
        "detail": {"execution_mode": "live", "pad": "x" * 200},
    }
    with ledger_path.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps(old_entry) + "\n")
        for idx in range(4200):
            row = dict(filler_entry)
            row["execution_id"] = f"exec-filler-{idx}"
            fh.write(json.dumps(row) + "\n")

    assert ledger_path.stat().st_size > 1_000_000

    cold = summarize_capability_ledger(tmp_path)
    assert cold["per_skill"]["cli_cell_early"]["effective"] == 1
    assert cold["per_skill"]["cli_cell_filler"]["invoked"] == 4200

    t0 = time.perf_counter()
    warm = summarize_capability_ledger(tmp_path)
    warm_ms = (time.perf_counter() - t0) * 1000.0
    assert warm["per_skill"]["cli_cell_early"]["effective"] == 1
    assert warm_ms < 50.0

    # Appending must invalidate cache.
    new_entry = {
        "ts_utc": "2026-01-03T00:00:00Z",
        "capability_id": "cli_cell_early",
        "state": "effective",
        "execution_id": "exec-early-2",
        "provenance": "live_execution",
        "detail": {"success": True, "verified": True, "execution_mode": "live"},
    }
    with ledger_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(new_entry) + "\n")

    refreshed = summarize_capability_ledger(tmp_path)
    assert refreshed["per_skill"]["cli_cell_early"]["effective"] == 2
