"""Tests for BH-2C (#9478) autonomous .ops/ auto-compaction engine."""

from __future__ import annotations

import json
import os
from pathlib import Path

from fractalpus.commands.cli_cells.doctor_fix_cell import (
    format_doctor_fix_human,
    run_doctor_fix,
)
from fractalpus.commands.cli_cells.ops_gc_cmd_cell import passthrough_dispatch
from fractalpus.scale_ops.ops_auto_compactor import (
    OpsAutoCompactConfig,
    run_ops_auto_compact,
)
from fractalpus.scale_ops.ops_bloat_gc import SECONDS_PER_DAY


def _touch_with_age(path: Path, content: bytes, now_ts: float, age_days: float) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    mtime = now_ts - age_days * SECONDS_PER_DAY
    os.utime(path, (mtime, mtime))
    return path


def test_prunes_stale_bloat_and_emits_sha384_receipt(tmp_path: Path) -> None:
    now_ts = 1_800_000_000.0
    ops = tmp_path / ".ops"

    stale_any = _touch_with_age(ops / "misc" / "bin.stale.old", b"stale1", now_ts, 3.0)
    stale_exact = _touch_with_age(ops / "deep" / "worker.stale", b"stale2", now_ts, 3.0)
    exorcism_old = _touch_with_age(ops / "exorcism" / "report_old.json", b"{}", now_ts, 10.0)
    exorcism_fresh = _touch_with_age(ops / "exorcism" / "report_fresh.json", b"{}", now_ts, 1.0)
    cursor_old = _touch_with_age(ops / "bus_inbox" / "lane_cursor.json", b"{}", now_ts, 5.0)
    offset_old = _touch_with_age(ops / "bus_inbox" / "rx.offset.dat", b"123", now_ts, 5.0)
    wheel_dir_old = _touch_with_age(ops / "wheel_cache" / "pkg-1.whl", b"whl", now_ts, 10.0)
    wheel_root_old = _touch_with_age(ops / "temp_pkg.whl", b"whl2", now_ts, 10.0)

    receipt_file = ops / "compact_receipt.json"
    cfg = OpsAutoCompactConfig(dry_run=False, now=now_ts, repo_root=tmp_path)
    receipt = run_ops_auto_compact(ops, config=cfg, receipt_path=receipt_file)

    assert receipt.ok is True
    assert len(receipt.sha384) == 96
    assert receipt.sha384 == receipt.compute_sha384()
    assert receipt.bloat_gc_receipt is not None
    assert receipt_file.is_file()

    saved = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert saved["sha384"] == receipt.sha384

    for gone in (stale_any, stale_exact, exorcism_old, cursor_old, offset_old, wheel_dir_old, wheel_root_old):
        assert not gone.exists(), f"Expected expired artifact to be pruned: {gone}"
    assert exorcism_fresh.exists()


def test_active_shift_immunity_zero_deletion(tmp_path: Path) -> None:
    now_ts = 1_800_000_000.0
    ops = tmp_path / ".ops"

    protected = [
        _touch_with_age(ops / "MISSION.json", b'{"status":"active"}', now_ts, 90.0),
        _touch_with_age(ops / "SHIFT_HANDOFF.md", b"# handoff", now_ts, 90.0),
        _touch_with_age(ops / "SHIFT_HANDOFF.json", b"{}", now_ts, 90.0),
        _touch_with_age(ops / "CURRENT.md", b"# current", now_ts, 90.0),
        _touch_with_age(ops / "fractalpus.json", b"{}", now_ts, 90.0),
        _touch_with_age(ops / "locks" / "active.lock", b"lock", now_ts, 90.0),
        _touch_with_age(ops / "runner.pid", b"1234", now_ts, 90.0),
        _touch_with_age(ops / "leases" / "bus.lease.json", b"{}", now_ts, 90.0),
        _touch_with_age(ops / "bus_leases" / "node.stale", b"keep", now_ts, 90.0),
        _touch_with_age(ops / "bus" / "leases" / "live.json", b"{}", now_ts, 90.0),
        _touch_with_age(ops / "shifts" / "s1" / "old.stale.json", b"{}", now_ts, 90.0),
    ]

    cfg = OpsAutoCompactConfig(dry_run=False, now=now_ts, repo_root=tmp_path)
    receipt = run_ops_auto_compact(ops, config=cfg)

    assert receipt.ok is True
    for p in protected:
        assert p.exists(), f"Protected active-shift file must never be deleted: {p}"


def test_dry_run_does_not_delete_and_matches_apply_candidates(tmp_path: Path) -> None:
    now_ts = 1_800_000_000.0
    ops = tmp_path / ".ops"
    target = _touch_with_age(ops / "exorcism" / "stale.json", b'{"a":1}', now_ts, 30.0)

    dry = run_ops_auto_compact(ops, config=OpsAutoCompactConfig(dry_run=True, now=now_ts, repo_root=tmp_path))
    assert target.exists()
    assert dry.dry_run is True
    assert dry.reclaimed_count >= 1
    assert len(dry.sha384) == 96

    applied = run_ops_auto_compact(ops, config=OpsAutoCompactConfig(dry_run=False, now=now_ts, repo_root=tmp_path))
    assert not target.exists()
    assert applied.dry_run is False
    assert applied.reclaimed_count >= 1


def test_ops_gc_cli_wires_auto_compactor(tmp_path: Path, capsys) -> None:
    ops = tmp_path / ".ops"
    now_ts = 1_800_000_000.0
    _touch_with_age(ops / "exorcism" / "old.json", b"{}", now_ts - 10 * SECONDS_PER_DAY, 0.0)

    rc = passthrough_dispatch(
        [
            "ops-gc",
            "--ops-dir",
            str(ops),
            "--repo-root",
            str(tmp_path),
            "--exorcism-ttl-days",
            "1",
            "--cursor-ttl-days",
            "1",
            "--wheel-cache-ttl-days",
            "1",
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert len(payload["sha384"]) == 96
    assert "bloat_gc_receipt" in payload


def test_doctor_fix_wires_auto_compactor(tmp_path: Path, monkeypatch) -> None:
    from fractalpus.commands.cli_cells import doctor_fix_cell
    from fractalpus.doctor_repair import RepairReceipt

    def _fake_repair(repo_dir: Path, *, dry_run: bool = False, yes: bool = False) -> RepairReceipt:
        return RepairReceipt(
            repo_root=str(repo_dir),
            dry_run=dry_run,
            healthy=True,
            before_fault_count=0,
            after_fault_count=0,
        )

    monkeypatch.setattr(doctor_fix_cell, "run_self_repair", _fake_repair)
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
    receipt = run_doctor_fix(tmp_path, dry_run=True, yes=True)
    assert "ops_auto_compaction" in receipt
    assert len(receipt["ops_auto_compaction"]["sha384"]) == 96
    human = format_doctor_fix_human(receipt)
    assert "ops-auto-compact" in human
